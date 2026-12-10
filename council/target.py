"""Target filesystem policy: walk helpers, excluded dirs, text test, size caps."""

import os

# Size caps for a reviewable target. Excluded directories keep dependency
# trees and build output out of the count; only regular text files count
# (files containing NUL bytes are treated as binary and skipped).
EXCLUDED_DIRS = {
    ".git", "node_modules", "venv", ".venv", "env",
    "vendor", "dist", "build",
}
EXCLUDED_NOTE = ", ".join(sorted(EXCLUDED_DIRS))
MAX_TEXT_FILES = 1000
MAX_LINES = 50000


def _contains_nul(data):
    """True when a byte string contains a NUL, i.e. looks binary."""
    return b"\x00" in data


def count_text_file(path):
    """Return the line count of a regular file, or None if it is binary.

    A file is binary when its first bytes contain a NUL; chunked reads keep
    large files out of memory entirely.
    """
    lines = 0
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            if _contains_nul(chunk):
                return None
            lines += chunk.count(b"\n")
    return lines


def _walk_target(target):
    """Yield ``(root, sorted_names)`` with excluded directories pruned."""
    for root, dirs, names in os.walk(target):
        dirs[:] = sorted(d for d in dirs if d not in EXCLUDED_DIRS)
        yield root, sorted(names)


def _countable_path(root, name):
    """Return the path of a regular file to count, or None to skip it.

    Symlinks, directories, and special files never count; skipping symlinks
    keeps the scan inside the target.
    """
    path = os.path.join(root, name)
    if os.path.islink(path) or not os.path.isfile(path):
        return None
    return path