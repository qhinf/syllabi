#!/usr/bin/env python3
"""Store identical files in the built site only once.

Every edition of every syllabus contains its own copy of the theme files
(fonts, scripts, stylesheets), and often the same images and slide assets.
This script finds files with identical content, moves one copy of each to a
shared folder (``_assets/<hash>/<name>``) and rewrites the references in all
HTML and CSS files to point to that shared copy.

Usage: python dedupe.py [options] <site directory>

The script is deliberately conservative, because a file that is loaded by
JavaScript at runtime cannot be found by rewriting HTML and CSS. A group of
identical files is only deduplicated when:

- the file type is in DEDUPE_EXTENSIONS and the file is at least
  ``--min-size`` bytes, and it is not in an excluded folder or on the list of
  excluded file names (eg. files that Sphinx loads from JavaScript);
- the file name does not occur in any JavaScript, JSON, SVG or XML file,
  because such a file could load it at runtime;
- every occurrence of the file name in an HTML or CSS file is part of a
  reference that this script understands (and thus rewrites);
- for JavaScript files: the file does not load other files relative to its own
  location (eg. dynamic ``import("./chunk.js")``);
- for CSS files: all references in the file point to the same (shared) file
  from every copy, so one shared copy works for all of them.

Only copies that are referenced from an HTML or CSS file are removed; a copy
that is not referenced anywhere might be loaded in some other way, so it is
left in place. At least two referenced copies are needed to move a group.

After rewriting, every local reference in the HTML and CSS files is checked
again. If a reference that worked before no longer resolves, the script exits
with an error, so a broken site is not published.
"""
import argparse
import hashlib
import html
import os
import re
import shutil
import sys
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from os import path
from urllib.parse import quote, unquote

# File types that can be moved to the shared assets folder
DEDUPE_EXTENSIONS = {
    # Images
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".avif", ".ico", ".bmp",
    # Fonts
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    # Audio and video
    ".mp4", ".webm", ".ogv", ".mp3", ".ogg", ".wav", ".m4a",
    # Stylesheets and scripts
    ".css", ".js",
}

# Files of these types are scanned for references (HTML, CSS) and rewritten
REWRITE_EXTENSIONS = {".html", ".htm", ".css"}

# Files of these types can load other files at runtime, but are not
# rewritten: file names that occur in them are not deduplicated
SCAN_EXTENSIONS = {".js", ".mjs", ".json", ".svg", ".xml", ".webmanifest"}

# Folders (anywhere in the site) whose files are never moved. Files in
# _downloads are often linked from outside the site, and _sources is loaded by
# the Sphinx search page at runtime.
EXCLUDED_DIRS = {"_sources", "_downloads"}

# Files that Sphinx (or a theme) loads based on a path computed in JavaScript
EXCLUDED_NAMES = {
    "searchindex.js",
    "documentation_options.js",
    "language_data.js",
    "switcher.json",
}

# Attributes in HTML that contain a single URL
URL_ATTRIBUTES = [
    "src", "href", "poster", "data", "action", "background",
    # reveal.js
    "data-src", "data-background", "data-background-image",
    "data-background-video", "data-background-iframe",
    "data-preview-image", "data-preview-video", "data-preview-link",
]
HTML_URL_ATTR_RE = re.compile(
    r"""(?<![\w-])(?:""" + "|".join(re.escape(a) for a in URL_ATTRIBUTES) + r""")\s*=\s*(?:"([^"]*)"|'([^']*)')""",
    re.IGNORECASE,
)
HTML_SRCSET_RE = re.compile(r"""(?<![\w-])srcset\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE)
# Attributes that often contain a file name as text (Sphinx uses the image
# path as alt text), which is harmless
HTML_TEXT_ATTR_RE = re.compile(r"""(?<![\w-])(?:alt|title)\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE)
CSS_URL_RE = re.compile(r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^'")\s][^)\s]*))\s*\)""", re.IGNORECASE)
CSS_IMPORT_RE = re.compile(r"""@import\s+(?:"([^"]*)"|'([^']*)')""", re.IGNORECASE)

# JavaScript that loads files relative to its own location
JS_RELATIVE_LOAD_RE = re.compile(
    r"""import\s*\(\s*["'`]\.{1,2}/"""         # dynamic import("./chunk.js")
    r"""|(?:from|import)\s*["']\.{1,2}/"""     # static import ... from "./x.js"
    r"""|import\.meta"""                        # new URL("x", import.meta.url)
    r"""|currentScript\.src|currentScript\)\.src"""
    r"""|__webpack_require__\.p\b|publicPath"""
)

# Something that looks like a file name, used to find occurrences of file
# names in text
TOKEN_RE = re.compile(r"[A-Za-z0-9_\-.~%+@]+")

EXTERNAL_RE = re.compile(r"^(?:[a-zA-Z][a-zA-Z0-9+.-]*:|//)")


@dataclass
class Ref:
    """A reference to a URL inside a rewritable file."""
    start: int           # Position of the path part in the file text
    end: int
    raw_path: str        # The path part, as written in the file
    target: str | None   # The site-relative path it resolves to, if local
    root_absolute: bool  # Written as /path instead of a relative path


@dataclass
class Group:
    """Files with identical content."""
    digest: str
    size: int
    paths: list[str]
    referenced: list[str] = field(default_factory = list)
    asset_path: str = ""


def file_digest(file_path: str) -> str:
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_text(file_path: str) -> str:
    with open(file_path, "rb") as f:
        return f.read().decode("utf-8", errors = "surrogateescape")


def write_text(file_path: str, text: str):
    with open(file_path, "wb") as f:
        f.write(text.encode("utf-8", errors = "surrogateescape"))


def tokens(text: str):
    for token in TOKEN_RE.findall(text):
        yield token
        if "%" in token:
            yield unquote(token)


def resolve(site: str, rel_file: str, raw_path: str, is_html: bool) -> tuple[str | None, bool]:
    """Resolve the path part of a URL, as written in rel_file, to a
    site-relative path. Returns (path or None if external, root_absolute)."""
    if raw_path == "" or EXTERNAL_RE.match(raw_path):
        return None, False
    value = unquote(html.unescape(raw_path) if is_html else raw_path)
    if value.startswith("/"):
        return path.normpath(value.lstrip("/")), True
    return path.normpath(path.join(path.dirname(rel_file), value)), False


def split_url(value: str) -> tuple[str, int]:
    """Return the path part of a URL and its length (without query and
    fragment)."""
    end = len(value)
    for sep in "?#":
        i = value.find(sep)
        if i != -1:
            end = min(end, i)
    return value[:end], end


def parse_refs(site: str, rel_file: str, text: str) -> tuple[list[Ref], Counter]:
    """Find all references in an HTML or CSS file. Also returns a count of
    the file name tokens that are accounted for by these references (or by
    harmless text attributes)."""
    is_html = path.splitext(rel_file)[1].lower() in (".html", ".htm")
    refs = []
    accounted = Counter()

    def add(value: str, offset: int):
        accounted.update(tokens(value))
        raw_path, length = split_url(value)
        target, root_absolute = resolve(site, rel_file, raw_path, is_html)
        refs.append(Ref(offset, offset + length, raw_path, target, root_absolute))

    def group_value(match: re.Match):
        for i in range(1, (match.re.groups or 0) + 1):
            if match.group(i) is not None:
                return match.group(i), match.start(i)
        return None, None

    if is_html:
        for m in HTML_URL_ATTR_RE.finditer(text):
            value, offset = group_value(m)
            add(value.strip(), offset + (len(value) - len(value.lstrip())))
        for m in HTML_SRCSET_RE.finditer(text):
            value, offset = group_value(m)
            for candidate in re.finditer(r"[^,\s][^\s,]*(?:,(?!\s)[^\s,]*)*", value):
                # The first word of each comma separated item is the URL
                url = candidate.group(0)
                if re.fullmatch(r"\d+(?:\.\d+)?[wx]", url):
                    continue
                add(url, offset + candidate.start())
        for m in HTML_TEXT_ATTR_RE.finditer(text):
            value, _ = group_value(m)
            accounted.update(tokens(value))
    # url() also occurs in style attributes and <style> blocks in HTML
    for m in CSS_URL_RE.finditer(text):
        value, offset = group_value(m)
        if value.startswith("data:"):
            continue
        add(value, offset)
    for m in CSS_IMPORT_RE.finditer(text):
        value, offset = group_value(m)
        add(value, offset)
    return refs, accounted


def target_exists(site: str, target: str) -> bool:
    full = path.join(site, target)
    return path.isfile(full) or path.isfile(path.join(full, "index.html"))


def relative_url(from_file: str, to_file: str) -> str:
    rel = path.relpath(to_file, path.dirname(from_file) or ".")
    return quote(rel.replace(os.sep, "/"), safe = "/@~+-._")


def broken_refs(site: str, files: dict[str, tuple[list[Ref], Counter]]) -> set[tuple[str, str]]:
    broken = set()
    for rel_file, (refs, _) in files.items():
        for ref in refs:
            if ref.target is not None and not target_exists(site, ref.target):
                broken.add((rel_file, ref.raw_path))
    return broken


def main():
    parser = argparse.ArgumentParser(description = __doc__.split("\n\n")[0])
    parser.add_argument("site", help = "the built site (eg. _build)")
    parser.add_argument("--assets-dir", default = "_assets",
                        help = "folder in the site for the shared files (default: _assets)")
    parser.add_argument("--min-size", type = int, default = 1024,
                        help = "only deduplicate files of at least this many bytes (default: 1024)")
    parser.add_argument("--dry-run", action = "store_true",
                        help = "only report what would be deduplicated")
    parser.add_argument("--verbose", "-v", action = "store_true",
                        help = "list the excluded files and the reason")
    args = parser.parse_args()

    site = path.abspath(args.site)
    assets_dir = path.normpath(args.assets_dir)
    if path.exists(path.join(site, assets_dir)):
        sys.exit(f"[dedupe] {assets_dir} already exists in {site}; run this on a fresh build")

    # Walk the site
    all_files: list[str] = []
    total_size = 0
    for dirpath, dirnames, filenames in os.walk(site):
        dirnames.sort()
        for name in sorted(filenames):
            rel = path.relpath(path.join(dirpath, name), site)
            all_files.append(rel)
            total_size += path.getsize(path.join(site, rel))

    # Group candidate files by content
    by_digest: dict[str, list[str]] = defaultdict(list)
    for rel in all_files:
        name = path.basename(rel)
        ext = path.splitext(name)[1].lower()
        if ext not in DEDUPE_EXTENSIONS or name in EXCLUDED_NAMES:
            continue
        if any(part in EXCLUDED_DIRS for part in rel.split(os.sep)[:-1]):
            continue
        if path.getsize(path.join(site, rel)) < args.min_size:
            continue
        by_digest[file_digest(path.join(site, rel))].append(rel)
    groups = {
        digest: Group(digest, path.getsize(path.join(site, paths[0])), paths)
        for digest, paths in by_digest.items() if len(paths) > 1
    }
    excluded: dict[str, str] = {}

    def exclude(digest: str, reason: str):
        if digest in groups:
            excluded[groups[digest].paths[0]] = reason
            del groups[digest]

    def names_of_groups():
        names = defaultdict(set)
        for digest, group in groups.items():
            for p in group.paths:
                names[path.basename(p)].add(digest)
        return names

    # Exclude file names that occur in files that could load them at runtime
    candidate_names = names_of_groups()
    seen_digests = set()
    for rel in all_files:
        if path.splitext(rel)[1].lower() not in SCAN_EXTENSIONS:
            continue
        digest = file_digest(path.join(site, rel))
        if digest in seen_digests:
            continue
        seen_digests.add(digest)
        text = read_text(path.join(site, rel))
        for token in set(tokens(text)):
            if token in candidate_names and token != path.basename(rel):
                for d in candidate_names[token]:
                    exclude(d, f"name occurs in {rel}")

    # Exclude JavaScript that loads files relative to its own location
    for digest, group in list(groups.items()):
        if path.splitext(group.paths[0])[1].lower() == ".js":
            if JS_RELATIVE_LOAD_RE.search(read_text(path.join(site, group.paths[0]))):
                exclude(digest, "loads other files relative to its own location")

    # Parse all HTML and CSS files
    rewritable: dict[str, tuple[list[Ref], Counter]] = {}
    texts: dict[str, str] = {}
    for rel in all_files:
        if path.splitext(rel)[1].lower() in REWRITE_EXTENSIONS:
            text = read_text(path.join(site, rel))
            texts[rel] = text
            rewritable[rel] = parse_refs(site, rel, text)
    broken_before = broken_refs(site, rewritable)

    # Exclude file names that occur in HTML or CSS outside a reference that we
    # understand (eg. in an inline script)
    candidate_names = names_of_groups()
    for rel, (refs, accounted) in rewritable.items():
        total = Counter(t for t in tokens(texts[rel]) if t in candidate_names)
        for name, count in total.items():
            if count > accounted[name]:
                for d in candidate_names[name]:
                    exclude(d, f"name occurs outside a known reference in {rel}")

    # Find which copies are referenced
    path_to_digest = {p: d for d, g in groups.items() for p in g.paths}
    referenced_paths = set()
    for rel, (refs, _) in rewritable.items():
        for ref in refs:
            if ref.target in path_to_digest:
                referenced_paths.add(ref.target)
    for digest, group in list(groups.items()):
        group.referenced = [p for p in group.paths if p in referenced_paths]
        if len(group.referenced) < 2:
            exclude(digest, "fewer than two copies are referenced from HTML or CSS")

    def assign_asset_paths():
        for digest, group in groups.items():
            name = Counter(path.basename(p) for p in group.referenced).most_common(1)[0][0]
            group.asset_path = path.join(assets_dir, digest[:16], name)

    def final_location(rel: str) -> str:
        digest = path_to_digest.get(rel)
        if digest in groups and rel in groups[digest].referenced:
            return groups[digest].asset_path
        return rel

    # A shared CSS file must refer to the same files from every copy
    changed = True
    while changed:
        changed = False
        path_to_digest = {p: d for d, g in groups.items() for p in g.paths}
        assign_asset_paths()
        for digest, group in list(groups.items()):
            if path.splitext(group.paths[0])[1].lower() != ".css":
                continue
            targets_per_copy = []
            for p in group.referenced:
                targets = []
                for ref in rewritable[p][0]:
                    if ref.target is None:
                        targets.append(("external", ref.raw_path))
                    elif not target_exists(site, ref.target):
                        targets.append(("missing", ref.target))
                    else:
                        targets.append(("local", final_location(ref.target)))
                targets_per_copy.append(targets)
            if any(t != targets_per_copy[0] for t in targets_per_copy) \
                    or any(kind == "missing" for kind, _ in targets_per_copy[0]):
                exclude(digest, "refers to different or missing files from different copies")
                changed = True

    path_to_digest = {p: d for d, g in groups.items() for p in g.paths}
    assign_asset_paths()

    # Report
    saved = sum(g.size * (len(g.referenced) - 1) for g in groups.values())
    mb = lambda b: f"{b / 1e6:,.1f} MB"
    print(f"[dedupe] Site size: {mb(total_size)} in {len(all_files)} files")
    print(f"[dedupe] Deduplicating {len(groups)} groups of identical files "
          f"({sum(len(g.referenced) for g in groups.values())} copies), saving {mb(saved)}")
    excluded_size = 0
    for p, reason in excluded.items():
        excluded_size += path.getsize(path.join(site, p)) * (len(by_digest[file_digest(path.join(site, p))]) - 1)
    print(f"[dedupe] Excluded {len(excluded)} groups of identical files ({mb(excluded_size)} of duplicates)")
    if args.verbose:
        for p, reason in sorted(excluded.items()):
            print(f"  {p}: {reason}")
    if args.dry_run:
        return

    # Rewrite the references in HTML and CSS files
    rewrites = 0
    for rel, (refs, _) in rewritable.items():
        new_location = final_location(rel)
        moved = new_location != rel
        if moved and rel != groups[path_to_digest[rel]].referenced[0]:
            continue  # Only one copy of a moved file needs to be written
        text = texts[rel]
        parts = []
        last = 0
        for ref in refs:
            if ref.target is None or not target_exists(site, ref.target):
                continue
            target = final_location(ref.target)
            if target == ref.target and not moved:
                continue
            if ref.root_absolute:
                new_path = "/" + quote(target.replace(os.sep, "/"), safe = "/@~+-._")
            else:
                new_path = relative_url(new_location, target)
                if ref.raw_path.endswith("/") and not new_path.endswith("/"):
                    new_path += "/"
            parts.append(text[last:ref.start])
            parts.append(new_path)
            last = ref.end
            rewrites += 1
        parts.append(text[last:])
        new_text = "".join(parts)
        if moved:
            os.makedirs(path.dirname(path.join(site, new_location)), exist_ok = True)
            write_text(path.join(site, new_location), new_text)
        elif new_text != text:
            write_text(path.join(site, rel), new_text)

    # Move the other shared files, and remove the referenced copies
    for group in groups.values():
        asset = path.join(site, group.asset_path)
        if not path.exists(asset):
            os.makedirs(path.dirname(asset), exist_ok = True)
            shutil.copyfile(path.join(site, group.referenced[0]), asset)
        for p in group.referenced:
            os.remove(path.join(site, p))
    print(f"[dedupe] Rewrote {rewrites} references")

    # Check that no reference was broken
    after = {}
    for dirpath, _, filenames in os.walk(site):
        for name in filenames:
            rel = path.relpath(path.join(dirpath, name), site)
            if path.splitext(rel)[1].lower() in REWRITE_EXTENSIONS:
                after[rel] = parse_refs(site, rel, read_text(path.join(site, rel)))
    broken_after = broken_refs(site, after)
    # Moved CSS files had no broken references (see above), so anything broken
    # in the assets folder is new
    newly_broken = broken_after - broken_before
    if newly_broken:
        for f, r in sorted(newly_broken)[:50]:
            print(f"[dedupe] Broken reference in {f}: {r}", file = sys.stderr)
        sys.exit(f"[dedupe] {len(newly_broken)} references broke during deduplication")

    new_size = sum(path.getsize(path.join(dp, n)) for dp, _, fs in os.walk(site) for n in fs)
    print(f"[dedupe] Site size after deduplication: {mb(new_size)}")


if __name__ == "__main__":
    main()
