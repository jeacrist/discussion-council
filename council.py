#!/usr/bin/env python3
"""council.py — review a target repository from multiple specialist seats.

This ticket (01) implements only the front door: validate the run inputs and
refuse unusable runs before any side effect. The run pipeline (Redis
bootstrap, brief, model loop, teardown) is later tickets.
"""

import argparse
import os
import sys
from pathlib import Path

CATALOG_DIR = Path(__file__).resolve().parent / "skills"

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

DEFAULT_SEATS = ["security", "architecture", "performance"]
DEFAULT_TURN_CAP = 15
DEFAULT_REDIS_TTL = 3600
DEFAULT_OUTPUT_DIR = "runs"


def build_parser():
    parser = argparse.ArgumentParser(
        prog="council.py",
        description="Review a target repository from specialist seats.",
    )
    parser.add_argument(
        "target",
        nargs="?",
        metavar="REPO_PATH",
        help="path to the target repository to review",
    )
    parser.add_argument(
        "--seats",
        default=None,
        help="comma-separated seat names (default: %s)" % ",".join(DEFAULT_SEATS),
    )
    parser.add_argument(
        "--turn-cap",
        type=int,
        default=DEFAULT_TURN_CAP,
        help="maximum tool calls per seat (default: %d)" % DEFAULT_TURN_CAP,
    )
    parser.add_argument(
        "--redis-ttl",
        type=int,
        default=DEFAULT_REDIS_TTL,
        help="Redis key TTL in seconds (default: %d)" % DEFAULT_REDIS_TTL,
    )
    parser.add_argument(
        "--output-dir",
        default=DEFAULT_OUTPUT_DIR,
        help="directory for run output (default: %s)" % DEFAULT_OUTPUT_DIR,
    )
    return parser


def refuse(message):
    """Refuse the run: report the problem on stderr and exit 2."""
    print("council: %s" % message, file=sys.stderr)
    raise SystemExit(2)


def catalog_seats():
    """Seat names available in the specialist catalog (skills/<name>.md)."""
    if not CATALOG_DIR.is_dir():
        return []
    return sorted(p.stem for p in CATALOG_DIR.glob("*.md"))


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
            if b"\x00" in chunk:
                return None
            lines += chunk.count(b"\n")
    return lines


def scan_target(target):
    """Walk the target tree and return (text_file_count, line_count).

    Excludes .git, node_modules, virtualenv, vendor, and dist/build
    directories, and counts only regular text files. Symlinks are skipped so
    the scan cannot read a file outside the target; an unreadable file is
    refused rather than crashing the scan.
    """
    files = 0
    lines = 0
    for root, dirs, names in os.walk(target):
        dirs[:] = [d for d in dirs if d not in EXCLUDED_DIRS]
        for name in names:
            path = os.path.join(root, name)
            if os.path.islink(path) or not os.path.isfile(path):
                continue
            try:
                file_lines = count_text_file(path)
            except OSError as error:
                refuse("target contains an unreadable file: %s (%s)" % (path, error))
            if file_lines is None:
                continue
            files += 1
            lines += file_lines
            if files > MAX_TEXT_FILES:
                return files, lines
    return files, lines


def check_size_cap(target):
    """Refuse (exit 2) a target above the file or line cap, naming the limit."""
    files, lines = scan_target(target)
    if files > MAX_TEXT_FILES:
        refuse(
            "target exceeds file cap: %d text files (limit %d); counting "
            "excludes %s" % (files, MAX_TEXT_FILES, EXCLUDED_NOTE)
        )
    if lines > MAX_LINES:
        refuse(
            "target exceeds line cap: %d lines (limit %d); counting "
            "excludes %s" % (lines, MAX_LINES, EXCLUDED_NOTE)
        )


def resolve_seats(seats_arg):
    """Parse the --seats value into a list of validated seat names.

    Unknown names are refused with a message listing the existing seats.
    """
    available = catalog_seats()
    names = [s.strip() for s in (seats_arg or "").split(",") if s.strip()]
    if not names:
        names = list(DEFAULT_SEATS)
    unknown = [name for name in names if name not in available]
    if unknown:
        refuse(
            "unknown seat(s): %s; existing seats: %s"
            % (", ".join(unknown), ", ".join(available) or "none")
        )
    return names


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.target is None:
        refuse("missing target repository: pass the path to the repo to review "
               "(council.py <repo-path>)")

    if not os.path.exists(args.target):
        refuse("target repository not found: %s does not exist" % args.target)

    if not os.path.isdir(args.target):
        refuse("target is not a directory: %s is a file; council.py reviews "
               "repository directories" % args.target)

    check_size_cap(args.target)

    seats = resolve_seats(args.seats)

    if not os.environ.get("COUNCIL_MODEL_URL"):
        refuse("missing COUNCIL_MODEL_URL: set it to the OpenAI-compatible "
               "model endpoint URL")
    if not os.environ.get("COUNCIL_MODEL"):
        refuse("missing COUNCIL_MODEL: set it to the model name to review with")

    # Everything below this line is later tickets (02+).
    refuse("run pipeline not implemented yet")


if __name__ == "__main__":
    main()