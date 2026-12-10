"""Deterministic brief builder: directory tree, language histogram, README head."""

import os

from .target import (
    MAX_TEXT_FILES,
    MAX_LINES,
    _walk_target,
    _countable_path,
    count_text_file,
)

# Brief shape: deterministic, capped near 4,000 tokens (~16,000 chars).
BRIEF_MAX_CHARS = 16000
BRIEF_TREE_DEPTH = 3
BRIEF_README_LINES = 80
BRIEF_LARGEST_FILES = 20
README_NAMES = ("README.md", "README.rst", "README.txt", "README")
TRUNCATION_MARKER = "\n[brief truncated to fit the token cap]\n"


def _iter_text_files(target):
    """Return ``[(relpath, size_bytes, line_count), ...]`` for every text
    file under the target, sorted for determinism.

    Mirrors the size-cap scan's rules (excluded directories, symlinks and
    binary files skipped) but keeps per-file detail. Unreadable files are
    skipped rather than refused — the front door has already vetted the
    target.
    """
    results = []
    for root, names in _walk_target(target):
        for name in names:
            path = _countable_path(root, name)
            if path is None:
                continue
            try:
                lines = count_text_file(path)
            except OSError:
                continue
            if lines is None:
                continue
            rel = os.path.relpath(path, target).replace(os.sep, "/")
            results.append((rel, os.path.getsize(path), lines))
    return sorted(results)


def _file_tree(files):
    """Nest the relative paths into a tree; leaves (files) are empty dicts."""
    root = {}
    for rel, _size, _lines in files:
        node = root
        for part in rel.split("/"):
            node = node.setdefault(part, {})
    return root


def _render_tree(root, max_depth):
    """Render the tree to lines, capped at ``max_depth`` path components.

    Entries deeper than the cap are omitted; a directory that would exceed
    it gets a ``...`` child so the omission is visible.
    """
    lines = []

    def walk(children, prefix, depth):
        for name in sorted(children):
            node = children[name]
            if node:
                lines.append(prefix + name + "/")
                if depth + 1 > max_depth:
                    lines.append(prefix + "  ...")
                else:
                    walk(node, prefix + "  ", depth + 1)
            else:
                lines.append(prefix + name)

    walk(root, "", 1)
    return lines


def _language_histogram(files):
    """``[(extension, (file_count, line_count)), ...]`` sorted by lines desc."""
    langs = {}
    for rel, _size, lines in files:
        ext = os.path.splitext(rel)[1].lstrip(".").lower() or "(none)"
        count, lang_lines = langs.get(ext, (0, 0))
        langs[ext] = (count + 1, lang_lines + lines)
    return sorted(langs.items(), key=lambda item: (-item[1][1], item[0]))


def _readme_head(target):
    """The first ``BRIEF_README_LINES`` lines of the target's README, or None."""
    for name in README_NAMES:
        path = os.path.join(target, name)
        if os.path.islink(path) or not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                head = handle.readlines()[:BRIEF_README_LINES]
        except OSError:
            continue
        return "".join(head).rstrip("\n")
    return None


def build_brief(target):
    """The deterministic, capped brief every seat receives.

    Pure helper: reads the target tree and renders a fixed-format summary —
    totals with the size-cap result, the depth-limited directory tree, the
    language histogram, the largest text files, and the README head. No
    timestamps, no git metadata; the same tree always produces the same
    text, and the result never exceeds ``BRIEF_MAX_CHARS``.
    """
    files = _iter_text_files(target)
    total_lines = sum(item[2] for item in files)
    within_cap = (
        len(files) <= MAX_TEXT_FILES and total_lines <= MAX_LINES
    )

    sections = [
        "\n".join(
            [
                "# Target brief",
                "",
                "Target repository: %s" % os.path.abspath(target),
                "Files: %d text files, %d lines (cap: %d files, %d lines; %s)"
                % (
                    len(files),
                    total_lines,
                    MAX_TEXT_FILES,
                    MAX_LINES,
                    "within cap" if within_cap else "EXCEEDS cap",
                ),
            ]
        )
    ]

    tree_lines = _render_tree(_file_tree(files), BRIEF_TREE_DEPTH)
    sections.append(
        "## Directory tree (depth %d)\n%s"
        % (BRIEF_TREE_DEPTH, "\n".join(tree_lines) or "(empty)")
    )

    histogram = _language_histogram(files)
    sections.append(
        "## Languages\n%s"
        % (
            "\n".join(
                "  %s: %d lines across %d files" % (ext, lines, count)
                for ext, (count, lines) in histogram
            )
            or "(none)"
        )
    )

    largest = sorted(files, key=lambda item: (-item[1], item[0]))[:BRIEF_LARGEST_FILES]
    sections.append(
        "## Largest files\n%s"
        % (
            "\n".join(
                "  %s (%d bytes)" % (rel, size) for rel, size, _ in largest
            )
            or "(none)"
        )
    )

    readme = _readme_head(target)
    if readme is not None:
        sections.append(
            "## README (first %d lines)\n````\n%s\n````"
            % (BRIEF_README_LINES, readme)
        )

    brief = "\n\n".join(sections) + "\n"
    if len(brief) > BRIEF_MAX_CHARS:
        brief = brief[: BRIEF_MAX_CHARS - len(TRUNCATION_MARKER)] + TRUNCATION_MARKER
    return brief
