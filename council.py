#!/usr/bin/env python3
"""council.py — review a target repository from multiple specialist seats.

Ticket 02 (walking skeleton): a valid run passes the front door, then
bootstraps an ephemeral Redis via podman, records run state under a TTL,
tears everything down, and prints a summary. The seat model loop completes
this ticket.
"""

import argparse
import os
import secrets
import signal
import subprocess
import sys
import time
from pathlib import Path

import redis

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

# Ephemeral Redis lifecycle (ADR 0001): one --rm container per run on a
# random loopback host port, no volume, labeled so runs are findable.
REDIS_IMAGE = "docker.io/library/redis:7-alpine"
REDIS_STARTUP_TIMEOUT = 30  # seconds of PING retries before giving up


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


class BootstrapError(RuntimeError):
    """Redis could not be started, so the run cannot proceed (exit 2)."""


def make_run_id():
    """A run id: ``YYYYMMDD-HHMMSS-<6 hex>``, used for keys and the container."""
    return time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)


def _stderr_first_line(text):
    text = (text or "").strip()
    return text.splitlines()[0] if text else "no error output"


def start_redis(run_id):
    """Start the run's ephemeral Redis container; return ``(client, name)``.

    Per ADR 0001: ``--rm``, a random loopback host port (discovered from
    podman, never assumed), no volume, labeled ``council=1``. Readiness is
    redis-py ``PING`` retries against that port. On any failure the container
    is stopped and a :class:`BootstrapError` is raised.
    """
    name = "council-redis-%s" % run_id
    try:
        proc = subprocess.run(
            [
                "podman", "run", "-d", "--rm",
                "--name", name,
                "--label", "council=1",
                "-p", "127.0.0.1::6379",
                REDIS_IMAGE,
            ],
            capture_output=True, text=True, timeout=120,
        )
    except FileNotFoundError:
        raise BootstrapError(
            "podman not found: council needs podman to run its ephemeral Redis"
        )
    except subprocess.TimeoutExpired:
        raise BootstrapError("timed out starting the Redis container")
    if proc.returncode != 0:
        raise BootstrapError(
            "could not start the Redis container: %s" % _stderr_first_line(proc.stderr)
        )

    try:
        port = _discover_redis_port(name)
        if port is None:
            raise BootstrapError("could not discover the Redis host port")
        client = redis.Redis(host="127.0.0.1", port=port, decode_responses=True)
        deadline = time.monotonic() + REDIS_STARTUP_TIMEOUT
        while True:
            try:
                client.ping()
                return client, name
            except redis.exceptions.RedisError:
                if time.monotonic() >= deadline:
                    raise BootstrapError(
                        "Redis container did not become ready within %d seconds"
                        % REDIS_STARTUP_TIMEOUT
                    )
                time.sleep(0.25)
    except BaseException:
        # Anything between container start and readiness (including a signal)
        # leaves a live container behind; remove it before propagating.
        stop_redis(name)
        raise


def _discover_redis_port(name):
    """The host port podman mapped to the container's 6379, or None."""
    try:
        proc = subprocess.run(
            ["podman", "port", name, "6379/tcp"],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            return int(line.rsplit(":", 1)[1])
        except (IndexError, ValueError):
            continue
    return None


def stop_redis(name):
    """Best-effort forced removal of the run's container; True on success."""
    try:
        proc = subprocess.run(
            ["podman", "rm", "--force", name],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


class RedisState:
    """All Redis state for one run, under the ``council:<run_id>:`` prefix.

    Every write refreshes the key's TTL (the crash net from ADR 0001); a ttl
    of 0 disables expiry. ``delete_all`` removes the run's keys during
    teardown; the container stops right after.
    """

    def __init__(self, client, run_id, ttl=DEFAULT_REDIS_TTL):
        self.client = client
        self.run_id = run_id
        self.prefix = "council:%s:" % run_id
        self.ttl = ttl

    def key(self, field):
        return self.prefix + field

    def _touch(self, key):
        if self.ttl > 0:
            self.client.expire(key, self.ttl)

    def set(self, field, value):
        self.client.set(self.key(field), value)
        self._touch(self.key(field))

    def get(self, field):
        return self.client.get(self.key(field))

    def hset(self, field, mapping):
        self.client.hset(self.key(field), mapping=mapping)
        self._touch(self.key(field))

    def hgetall(self, field):
        return self.client.hgetall(self.key(field))

    def rpush(self, field, value):
        self.client.rpush(self.key(field), value)
        self._touch(self.key(field))

    def lrange(self, field):
        return self.client.lrange(self.key(field), 0, -1)

    def delete_all(self):
        for key in self.client.scan_iter(match=self.prefix + "*"):
            self.client.delete(key)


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
    for root, dirs, names in os.walk(target):
        dirs[:] = sorted(d for d in dirs if d not in EXCLUDED_DIRS)
        for name in sorted(names):
            path = os.path.join(root, name)
            if os.path.islink(path) or not os.path.isfile(path):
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


def run(args):
    """The run pipeline so far: bootstrap Redis, assemble the brief, tear
    down, summarize.

    Returns the process exit code. No seats run yet, so the pipeline always
    ends degraded — no findings, exit 1 — until the seat model loop lands
    in the final stage of this ticket.
    """
    run_id = make_run_id()
    container_name = "council-redis-%s" % run_id
    started = time.monotonic()

    client = None
    state = None
    container_started = False
    torn_down = False

    def cleanup():
        """Delete the run's state keys, then stop the container — in that
        order, so a crash between the two leaves the TTL as the only net."""
        nonlocal torn_down
        if torn_down:
            return
        torn_down = True
        if state is not None:
            try:
                state.delete_all()
            except redis.exceptions.RedisError:
                pass
        if client is not None:
            try:
                client.close()
            except redis.exceptions.RedisError:
                pass
        if container_started:
            if stop_redis(container_name):
                print("council: redis container %s removed" % container_name)
            else:
                print(
                    "council: WARNING could not remove redis container %s"
                    % container_name,
                    file=sys.stderr,
                )

    def on_signal(signum, _frame):
        cleanup()
        raise SystemExit(128 + signum)

    previous_handlers = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        previous_handlers[sig] = signal.signal(sig, on_signal)

    try:
        try:
            client, _name = start_redis(run_id)
            container_started = True
        except BootstrapError as error:
            refuse(str(error))
        state = RedisState(client, run_id, ttl=args.redis_ttl)
        state.set("phase", "bootstrap")

        brief = build_brief(args.target)
        state.set("brief", brief)
        state.set("phase", "brief")

        run_dir = Path(args.output_dir) / run_id
        run_dir.mkdir(parents=True, exist_ok=True)

        print("council: run %s" % run_id)
        print("council: target %s" % args.target)
        print("council: duration %.2fs" % (time.monotonic() - started))
        print("council: seats: none ran")
        print("council: artifacts %s" % run_dir)
        return 1
    finally:
        cleanup()
        for sig, handler in previous_handlers.items():
            signal.signal(sig, handler)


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

    # Ticket 02: the walking skeleton — bootstrap, state, teardown, summary.
    raise SystemExit(run(args))


if __name__ == "__main__":
    main()