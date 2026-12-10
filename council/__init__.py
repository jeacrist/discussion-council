#!/usr/bin/env python3
"""council.py — review a target repository from multiple specialist seats.

A valid run passes the front door, then bootstraps an ephemeral Redis via
podman, builds the deterministic brief, runs the selected seats concurrently
as asyncio tasks — each seat's model loop (native tool calling) against the
OpenAI-compatible endpoint — renders the findings files and reasoning logs,
tears everything down, and prints a summary. Each seat is bounded by the
--turn-cap tool-call budget with one forced-finish turn, and the whole run by
the COUNCIL_WALL_CLOCK_SECONDS wall-clock kill switch; a model error, an
ignored forced finish, or a runaway turn fails one seat without aborting the
run. Phase and seat-status changes are published on the run's event channel.
"""

import argparse
import asyncio
import json
import math
import os
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import redis

CATALOG_DIR = Path(__file__).resolve().parent.parent / "skills"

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
DEFAULT_WALL_CLOCK_SECONDS = 600.0
WALL_CLOCK_ENV = "COUNCIL_WALL_CLOCK_SECONDS"
DEFAULT_REDIS_TTL = 3600
DEFAULT_OUTPUT_DIR = "runs"

# Ephemeral Redis lifecycle (ADR 0001): one --rm container per run on a
# random loopback host port, no volume, labeled so runs are findable.
REDIS_IMAGE = "docker.io/library/redis:7-alpine"
REDIS_STARTUP_TIMEOUT = 30  # seconds of PING retries before giving up

# Seat loop: native OpenAI tool calling. The read tools (ticket 03) let a
# seat inspect the target; the tool-call budget and the failure policy
# (ticket 04) keep a seat bounded; parallel seats (05) arrive later.
MODEL_MAX_TOKENS = 4096
MODEL_TIMEOUT_SECONDS = 120
MODEL_PREFLIGHT_TIMEOUT = 5
# Backstop only: the tool-call budget and the wall-clock kill switch should
# stop any runaway seat long before this many model requests.
MODEL_TURN_SAFETY_LIMIT = 50
FINDING_FIELDS = ("severity", "file", "line", "title", "evidence", "recommendation")
FINDING_SEVERITIES = ("high", "medium", "low")
SEVERITY_RANK = {"high": 0, "medium": 1, "low": 2}

LIST_DIR_TOOL = {
    "type": "function",
    "function": {
        "name": "list_dir",
        "description": (
            "List the entries of a directory in the target repository, "
            "sorted by name. Each entry carries its name, its type (file, "
            "dir, or symlink), and the size of files. Refuses paths outside "
            "the target root and junk directories."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": (
                        "directory to list, relative to the target root "
                        "(default: the target root)"
                    ),
                },
            },
            "required": [],
        },
    },
}

READ_FILE_TOOL = {
    "type": "function",
    "function": {
        "name": "read_file",
        "description": (
            "Read one text file from the target repository. Refuses binary "
            "files, junk directories, and paths outside the target root; "
            "oversized reads are truncated with a marker."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "file to read, relative to the target root",
                },
            },
            "required": ["path"],
        },
    },
}

GREP_TOOL = {
    "type": "function",
    "function": {
        "name": "grep",
        "description": (
            "Search the target repository for a regular expression. Each hit "
            "is reported as 'path:line: text', paths relative to the target "
            "root, sorted by file then line; results stop at 100 matches. "
            "Junk directories, binary files, and paths outside the target "
            "root are skipped or refused."
        ),
        "parameters": {
            "type": "object",
            "properties": {
                "pattern": {
                    "type": "string",
                    "description": "regular expression to search for",
                },
                "path": {
                    "type": "string",
                    "description": (
                        "file or directory to search in, relative to the "
                        "target root (default: the target root)"
                    ),
                },
            },
            "required": ["pattern"],
        },
    },
}

REPORT_FINDING_TOOL = {
    "type": "function",
    "function": {
        "name": "report_finding",
        "description": "Report one review finding about the target repository.",
        "parameters": {
            "type": "object",
            "properties": {
                "severity": {
                    "type": "string",
                    "enum": list(FINDING_SEVERITIES),
                    "description": (
                        "high: correctness/security bug or data loss; "
                        "medium: real defect or risk; low: clarity, "
                        "maintainability, polish"
                    ),
                },
                "file": {
                    "type": "string",
                    "description": "path relative to the target root",
                },
                "line": {
                    "type": "integer",
                    "description": "1-based line number",
                },
                "title": {
                    "type": "string",
                    "description": "one-line summary of the finding",
                },
                "evidence": {
                    "type": "string",
                    "description": "the code or observation that supports the finding",
                },
                "recommendation": {
                    "type": "string",
                    "description": "how to fix the finding",
                },
            },
            "required": list(FINDING_FIELDS),
        },
    },
}

FINISH_ANALYSIS_TOOL = {
    "type": "function",
    "function": {
        "name": "finish_analysis",
        "description": "End the seat's analysis. The only normal exit from the loop.",
        "parameters": {"type": "object", "properties": {}, "required": []},
    },
}

SEAT_TOOLS = [
    LIST_DIR_TOOL,
    READ_FILE_TOOL,
    GREP_TOOL,
    REPORT_FINDING_TOOL,
    FINISH_ANALYSIS_TOOL,
]

# Read-tool execution (ticket 03). The executor is a small interface over
# path resolution, guards, and caps, scoped to one target root: it answers
# every call with a JSON result dict and never raises into the seat loop.
READ_TOOL_NAMES = ("list_dir", "read_file", "grep")
READ_MAX_LINES = 2000
READ_MAX_BYTES = 200 * 1024  # 200 KB
READ_TRUNCATION_MARKER = (
    "\n[read truncated: capped at %d lines / %d KB]\n"
    % (READ_MAX_LINES, READ_MAX_BYTES // 1024)
)
GREP_MAX_MATCHES = 100
GREP_LINE_TEXT_LIMIT = 200
GREP_MAX_LINE_BYTES = 8192
GREP_TIME_BUDGET_SECONDS = 2


class ToolPathRefused(Exception):
    """A tool path was refused: outside the target or in an excluded directory."""


class _GrepTimeout(Exception):
    """A grep pattern exceeded its time budget."""


def _raise_grep_timeout(_signum, _frame):
    raise _GrepTimeout()


class ToolExecutor:
    """The read tools, scoped to one target root (ticket 03).

    Interface: ``execute(name, arguments)`` returns a JSON-ready result
    dict — ``{"ok": true, ...}`` or ``{"ok": false, "error": ...}``. Every
    guard (realpath containment, junk directories, binary files) and cap
    sits behind that one method, and the executor never raises into the
    seat loop: a bad request is a tool result the model can correct.
    """

    def __init__(self, target):
        self.root = os.path.realpath(target)

    def execute(self, name, arguments):
        handler = {
            "list_dir": self._list_dir,
            "read_file": self._read_file,
            "grep": self._grep,
        }.get(name)
        if handler is None:
            return {"ok": False, "error": "unknown read tool %r" % (name,)}
        try:
            return handler(arguments)
        except ToolPathRefused as error:
            return {"ok": False, "error": str(error)}
        except (OSError, TypeError, ValueError) as error:
            return {"ok": False, "error": "%s failed: %s" % (name, error)}

    def _resolve(self, given):
        """Resolve a tool-supplied path against the target root.

        Returns ``(real_path, rel_path)``; rel_path uses "/" separators and
        is "." for the target root itself. Both sides go through realpath,
        so ``..`` traversal, absolute paths outside the target, and symlinks
        leaving the root are all refused by one containment check — a
        commonpath comparison, never a string prefix. Paths inside an
        excluded directory (.git, node_modules, virtualenvs, vendor,
        dist/build output) are refused by component, on the resolved path.
        """
        if not isinstance(given, str):
            raise ToolPathRefused("path must be a string; got %r" % (given,))
        real = os.path.realpath(os.path.join(self.root, given))
        try:
            contained = os.path.commonpath([self.root, real]) == self.root
        except ValueError:  # mixed absolute/relative cannot occur on one side
            contained = False
        if not contained:
            raise ToolPathRefused(
                "path %r resolves outside the target root; tool paths must "
                "stay inside it" % (given,)
            )
        rel = os.path.relpath(real, self.root).replace(os.sep, "/")
        for part in rel.split("/"):
            if part in EXCLUDED_DIRS:
                raise ToolPathRefused(
                    "path %r is inside excluded directory %r; excluded "
                    "directories: %s" % (given, part, EXCLUDED_NOTE)
                )
        return real, rel

    def _list_dir(self, arguments):
        real, rel = self._resolve(arguments.get("path", "."))
        if not os.path.isdir(real):
            return {"ok": False, "error": "not a directory: %s" % rel}
        entries = []
        for name in sorted(os.listdir(real)):
            if name in EXCLUDED_DIRS:
                continue
            path = os.path.join(real, name)
            if os.path.islink(path):
                entries.append({"name": name, "type": "symlink"})
            elif os.path.isdir(path):
                entries.append({"name": name, "type": "dir"})
            else:
                try:
                    size = os.path.getsize(path)
                except OSError:
                    size = None
                entries.append({"name": name, "type": "file", "size": size})
        return {"ok": True, "path": rel, "entries": entries}

    def _read_file(self, arguments):
        given = arguments.get("path")
        if given is None:
            return {"ok": False, "error": "missing required argument: path"}
        real, rel = self._resolve(given)
        if not os.path.isfile(real):
            return {"ok": False, "error": "not a file: %s" % rel}
        with open(real, "rb") as handle:
            data = handle.read(READ_MAX_BYTES + 1)
        if _contains_nul(data):
            return {
                "ok": False,
                "error": "refusing binary file (contains NUL bytes): %s" % rel,
            }
        truncated = len(data) > READ_MAX_BYTES
        if truncated:
            # Reserve the marker's bytes so the returned content, marker
            # included, still fits under the byte cap.
            head = READ_MAX_BYTES - len(READ_TRUNCATION_MARKER.encode("utf-8"))
            data = data[:head]
        text = data.decode("utf-8", errors="replace")
        lines = text.splitlines()
        if len(lines) > READ_MAX_LINES:
            text = "\n".join(lines[:READ_MAX_LINES])
            truncated = True
        content = text + READ_TRUNCATION_MARKER if truncated else text
        return {
            "ok": True,
            "path": rel,
            "content": content,
            "lines": len(text.splitlines()),
            "bytes": len(content.encode("utf-8")),
            "truncated": truncated,
        }

    def _grep(self, arguments):
        pattern = arguments.get("pattern")
        if not isinstance(pattern, str) or not pattern:
            return {"ok": False, "error": "missing or empty pattern"}
        try:
            regex = re.compile(pattern)
        except re.error as error:
            return {"ok": False, "error": "invalid pattern: %s" % error}
        real, rel = self._resolve(arguments.get("path", "."))

        if os.path.isfile(real):
            files = [real]
        elif os.path.isdir(real):
            files = []
            for walk_root, names in _walk_target(real):
                for name in names:
                    path = _countable_path(walk_root, name)
                    if path is not None:
                        files.append(path)
        else:
            return {"ok": False, "error": "not found: %s" % rel}

        # Deterministic output: sorted file order, then line order, stopping
        # at the match cap. Files are streamed line by line, with a hard time
        # budget so a catastrophic regex cannot hang the run; the alarm is
        # only available on the main thread.
        files.sort(key=lambda path: os.path.relpath(path, self.root))
        matches = []
        truncated = False
        is_main = threading.current_thread() is threading.main_thread()
        previous_handler = None
        if is_main:
            previous_handler = signal.signal(signal.SIGALRM, _raise_grep_timeout)
            signal.setitimer(signal.ITIMER_REAL, GREP_TIME_BUDGET_SECONDS)
        try:
            for path in files:
                if truncated:
                    break
                try:
                    handle = open(path, "rb")
                except OSError:
                    continue
                with handle:
                    match_rel = os.path.relpath(path, self.root).replace(os.sep, "/")
                    number = 1
                    while True:
                        raw = handle.readline(GREP_MAX_LINE_BYTES)
                        if not raw:
                            break
                        if _contains_nul(raw):
                            break  # binary files are not searched
                        line = raw.decode("utf-8", errors="replace")
                        ended = line.endswith("\n")
                        line = line.rstrip("\r\n")
                        if regex.search(line):
                            matches.append(
                                "%s:%d: %s"
                                % (
                                    match_rel,
                                    number,
                                    line.strip()[:GREP_LINE_TEXT_LIMIT],
                                )
                            )
                            if len(matches) >= GREP_MAX_MATCHES:
                                truncated = True
                                break
                        if ended:
                            number += 1
        except _GrepTimeout:
            return {
                "ok": False,
                "error": "grep pattern exceeded the %d-second time budget"
                % GREP_TIME_BUDGET_SECONDS,
            }
        finally:
            if is_main:
                signal.setitimer(signal.ITIMER_REAL, 0)
                signal.signal(signal.SIGALRM, previous_handler)
        return {
            "ok": True,
            "pattern": pattern,
            "matches": matches,
            "count": len(matches),
            "truncated": truncated,
        }

OUTPUT_RULES = """## Output rules

- You have five tools: `list_dir`, `read_file`, `grep`, `report_finding`,
  and `finish_analysis`.
- Use `list_dir`, `read_file`, and `grep` to inspect the target; their paths
  are relative to the target root.
- Call `report_finding` once per finding. `file` is a path relative to the
  target root; `line` is 1-based.
- Severity: high = correctness/security bug or data loss; medium = real
  defect or risk; low = clarity, maintainability, polish.
- Work from the brief above. Call `finish_analysis` when your review is
  complete; it is the only way to end normally.
"""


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


def scan_target(target):
    """Walk the target tree and return (text_file_count, line_count).

    Excludes .git, node_modules, virtualenv, vendor, and dist/build
    directories, and counts only regular text files. Symlinks are skipped so
    the scan cannot read a file outside the target; an unreadable file is
    refused rather than crashing the scan.
    """
    files = 0
    lines = 0
    for root, names in _walk_target(target):
        for name in names:
            path = _countable_path(root, name)
            if path is None:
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
    of 0 disables expiry. ``publish`` announces phase and seat events on the
    run's pub/sub channel, which has no TTL. ``delete_all`` removes the run's
    keys during teardown; the container stops right after.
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

    def publish(self, event, **payload):
        """Publish one JSON event on the run's event channel.

        The channel (``council:<run_id>:events``) is Redis pub/sub: no key,
        no TTL, nothing to clean up. Events are observability, not state —
        payloads stay small (kind, phase or seat, status, tool calls, error)
        and never carry file contents or reasoning — and a delivery failure
        is swallowed so a broken channel can never fail a seat.
        """
        message = {"event": event}
        message.update(payload)
        try:
            self.client.publish(self.prefix + "events", json.dumps(message))
        except redis.exceptions.RedisError:
            pass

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


# Seat loop (ticket 02). The model talks through native tool calling; a seat
# ends on finish_analysis (the normal exit), a stop turn with no tool calls,
# or a model error (the seat fails and the run continues). Ticket 04 adds
# the tool-call budget: every dispatched tool call counts against
# ``turn_cap``, and at exhaustion the seat gets one forced-finish turn.
KICKOFF_MESSAGE = (
    "Begin your review of the target repository described in the brief. "
    "Use list_dir, read_file, and grep to inspect it as needed; call "
    "report_finding once per finding, then call finish_analysis."
)

TRUNCATION_NOTE = (
    "[Your previous response was truncated by the max_tokens limit and was "
    "not used. Continue your review; call finish_analysis when done.]"
)

# Sent as one user message when the tool-call budget is exhausted: the seat
# may no longer dispatch analysis tool calls, only finish_analysis.
BUDGET_NOTE = (
    "Your tool-call budget (%d calls) is exhausted. No other tools are "
    "available: call finish_analysis now to end your review."
)

BUDGET_EXHAUSTED_ERROR = (
    "tool-call budget exhausted; only finish_analysis is available"
)

# The run's wall-clock kill switch fired: the seat was stopped mid-review.
WALL_CLOCK_ERROR = (
    "wall-clock limit of %g seconds reached; the seat was stopped mid-review"
)
# The deadline expired before this seat could start.
WALL_CLOCK_SKIPPED = (
    "wall-clock limit of %g seconds reached before the seat started"
)


class RunDeadline:
    """The run's wall-clock kill switch: one monotonic deadline.

    Built once at run start, covering model preflight, Redis bootstrap, and
    every seat. It is consulted before every model request and between seats,
    and each request's socket timeout is capped by whatever time remains, so
    an in-flight model call cannot run far past the deadline. Bootstrap and
    teardown have their own bounded timeouts.
    """

    def __init__(self, seconds):
        self.seconds = seconds
        self._expires_at = time.monotonic() + seconds

    def expired(self):
        return time.monotonic() >= self._expires_at

    def remaining(self):
        return max(0.0, self._expires_at - time.monotonic())


class ModelError(RuntimeError):
    """The model endpoint could not be reached or returned an unusable reply."""


class ModelClient:
    """Minimal OpenAI-compatible client: stdlib only, one POST per turn."""

    def __init__(self, base_url, model):
        self.base_url = base_url.rstrip("/")
        self.model = model

    def chat(self, messages, tools=None, timeout=MODEL_TIMEOUT_SECONDS):
        """Send one chat-completion request; return the first choice.

        Transport problems and malformed replies raise ``ModelError``; the
        caller decides what a failed turn means. ``timeout`` bounds the
        request in seconds so a run deadline can shrink it.
        """
        payload = {
            "model": self.model,
            "messages": messages,
            "temperature": 0.0,
            "max_tokens": MODEL_MAX_TOKENS,
        }
        if tools:
            payload["tools"] = tools
        request = urllib.request.Request(
            self.base_url + "/chat/completions",
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(
                request, timeout=timeout
            ) as response:
                data = json.loads(response.read())
        except urllib.error.HTTPError as error:
            snippet = error.read(512).decode("utf-8", "replace").strip()
            raise ModelError(
                "model endpoint returned HTTP %s: %s" % (error.code, snippet)
            )
        except (urllib.error.URLError, OSError, TimeoutError) as error:
            raise ModelError("model endpoint unreachable: %s" % error)
        choices = data.get("choices") if isinstance(data, dict) else None
        if not choices:
            raise ModelError("model response had no choices: %r" % (data,))
        return choices[0]

    def preflight(self):
        """Confirm the endpoint answers before any side effect.

        A 2xx JSON reply passes; everything else raises ``ModelError``. Called
        before Redis starts so an unreachable endpoint is a clean exit 2.
        """
        request = urllib.request.Request(self.base_url + "/models")
        try:
            with urllib.request.urlopen(
                request, timeout=MODEL_PREFLIGHT_TIMEOUT
            ) as response:
                json.loads(response.read())
        except urllib.error.HTTPError as error:
            raise ModelError(
                "model endpoint returned HTTP %s on /models" % error.code
            )
        except ValueError as error:
            raise ModelError("model endpoint returned unusable JSON: %s" % error)
        except (urllib.error.URLError, OSError, TimeoutError) as error:
            raise ModelError("model endpoint unreachable: %s" % error)


def _utc_now():
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _append_reasoning(path, turn, reasoning, note=None):
    """Append one reasoning excerpt to the seat's log; created on first use.

    The log is a local artifact only — reasoning content is never sent back
    to the model.
    """
    header = "--- turn %d%s ---" % (turn, " (%s)" % note if note else "")
    with open(path, "a", encoding="utf-8") as handle:
        handle.write(header + "\n")
        handle.write(reasoning.strip() + "\n\n")


def _parse_tool_arguments(raw):
    """Parse a tool-call arguments string; None when it is not a JSON object."""
    try:
        arguments = json.loads(raw if raw else "{}")
    except (ValueError, TypeError):
        return None
    return arguments if isinstance(arguments, dict) else None


def _report_finding(state, seat, arguments):
    """Validate one report_finding call, store the record, return the result.

    Invalid calls never raise: they return an error tool result so the seat
    loop can continue and the run stays alive.
    """
    missing = [field for field in FINDING_FIELDS if field not in arguments]
    if missing:
        return {"ok": False, "error": "missing finding field(s): %s" % ", ".join(missing)}
    severity = arguments["severity"]
    if severity not in FINDING_SEVERITIES:
        return {
            "ok": False,
            "error": "severity must be one of %s; got %r"
            % (", ".join(FINDING_SEVERITIES), severity),
        }
    line = arguments["line"]
    if isinstance(line, bool):
        line = None
    if isinstance(line, str) and line.strip().isdigit():
        line = int(line.strip())
    if not isinstance(line, int):
        return {"ok": False, "error": "line must be an integer; got %r" % (arguments["line"],)}
    record = {
        "seat": seat,
        "severity": severity,
        "file": arguments["file"],
        "line": line,
        "title": arguments["title"],
        "evidence": arguments["evidence"],
        "recommendation": arguments["recommendation"],
    }
    state.rpush("findings:%s" % seat, json.dumps(record))
    return {"ok": True, "stored": record}


async def run_seat(
    seat, model, state, run_dir, brief, target,
    turn_cap=DEFAULT_TURN_CAP, deadline=None,
):
    """Run one seat's model loop end to end; return its result dict.

    One coroutine per seat, gathered concurrently by :func:`run`. The
    blocking model request is the only thing that leaves the event loop:
    it runs in a worker thread via :func:`asyncio.to_thread`, while tool
    dispatch, Redis writes, and reasoning logs stay on the event loop's
    (main) thread — which is where the grep SIGALRM time budget needs to
    be. Status changes are published on the run's event channel.

    The system prompt is the specialist file plus the brief plus the output
    rules; tool schemas travel in the API ``tools`` field. Read tools are
    executed by a :class:`ToolExecutor` scoped to ``target``. Findings are
    stored under ``findings:<seat>`` and the seat status under
    ``status:<seat>``. A ``ModelError`` fails just this seat.

    The tool-call budget (``turn_cap``) counts every dispatched tool call;
    ``finish_analysis`` is never blocked by it. At exhaustion the seat gets
    one forced-finish turn offering only ``finish_analysis``: answering it
    ends the seat, anything else fails the seat with a clear reason. A
    ``deadline`` (:class:`RunDeadline`) stops the seat wherever it is when
    the wall-clock budget is gone.
    """
    specialist_path = CATALOG_DIR / ("%s.md" % seat)
    try:
        specialist_text = specialist_path.read_text(encoding="utf-8")
    except OSError as error:
        return {
            "seat": seat,
            "status": "failed",
            "tool_calls": 0,
            "findings": [],
            "error": "cannot read specialist file: %s" % error,
        }

    system_prompt = "%s\n\n%s\n\n%s" % (
        specialist_text.strip(),
        brief.strip(),
        OUTPUT_RULES.strip(),
    )
    messages = [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": KICKOFF_MESSAGE},
    ]

    status_field = "status:%s" % seat
    state.hset(
        status_field,
        {
            "status": "running",
            "tool_calls": "0",
            "failed_turns": "0",
            "started_at": _utc_now(),
            "updated_at": _utc_now(),
            "error": "",
        },
    )
    state.publish("seat", seat=seat, status="running", tool_calls=0)

    reasoning_path = run_dir / ("%s.reasoning.log" % seat)
    executor = ToolExecutor(target)
    tool_calls = 0
    failed_turns = 0
    turn_number = 0
    finished = False
    budget_exhausted = False
    error = None

    while not finished and error is None and not budget_exhausted:
        if deadline is not None and deadline.expired():
            error = WALL_CLOCK_ERROR % deadline.seconds
            break
        if turn_number >= MODEL_TURN_SAFETY_LIMIT:
            # A backstop: the tool-call budget should always stop a runaway
            # seat long before this many requests.
            error = (
                "model turn safety limit reached (%d turns); the tool-call "
                "budget should have stopped this seat first"
                % MODEL_TURN_SAFETY_LIMIT
            )
            break
        timeout = MODEL_TIMEOUT_SECONDS
        if deadline is not None:
            remaining = deadline.remaining()
            if remaining <= 0:
                error = WALL_CLOCK_ERROR % deadline.seconds
                break
            timeout = min(MODEL_TIMEOUT_SECONDS, remaining)
        try:
            choice = await asyncio.to_thread(
                model.chat, messages, tools=SEAT_TOOLS, timeout=timeout
            )
        except ModelError as model_error:
            error = str(model_error)
            if deadline is not None and deadline.expired():
                error = WALL_CLOCK_ERROR % deadline.seconds
            break
        turn_number += 1
        message = choice.get("message") or {}
        finish_reason = choice.get("finish_reason")
        reasoning = message.get("reasoning_content")

        if finish_reason == "length":
            # A truncated turn is recorded as a failed turn, never parsed as
            # a result; the seat is told to continue.
            failed_turns += 1
            if reasoning:
                _append_reasoning(
                    reasoning_path,
                    turn_number,
                    reasoning,
                    note="truncated by max_tokens; turn not used",
                )
            messages.append({"role": "user", "content": TRUNCATION_NOTE})
            continue

        # Reasoning is logged locally and stripped before the message is
        # appended to the history — it is never sent back to the model.
        if reasoning:
            _append_reasoning(reasoning_path, turn_number, reasoning)
        messages.append(
            {key: value for key, value in message.items() if key != "reasoning_content"}
        )

        calls = message.get("tool_calls") or []
        if not calls:
            # A prose turn is not a finished seat: a reasoning model can call
            # a tool next turn. End as failed, keeping findings already
            # reported.
            error = "model stopped without finish_analysis"
            break

        for call in calls:
            function = call.get("function") or {}
            name = function.get("name")
            if name == "finish_analysis":
                # The exit is never blocked by the budget.
                tool_calls += 1
                finished = True
                break  # no tool result, no further model request
            if tool_calls >= turn_cap:
                # The budget is exhausted: this call is refused, not
                # dispatched. Later calls in the same turn are refused too,
                # so every tool call in the history still gets a result.
                budget_exhausted = True
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.get("id"),
                        "content": json.dumps(
                            {"ok": False, "error": BUDGET_EXHAUSTED_ERROR}
                        ),
                    }
                )
                continue
            tool_calls += 1
            arguments = _parse_tool_arguments(function.get("arguments"))
            if arguments is None:
                failed_turns += 1
                result = {
                    "ok": False,
                    "error": "malformed tool arguments; expected a JSON object",
                }
            elif name == "report_finding":
                result = _report_finding(state, seat, arguments)
            elif name in READ_TOOL_NAMES:
                result = executor.execute(name, arguments)
            else:
                result = {
                    "ok": False,
                    "error": "unknown tool %r; available tools: %s"
                    % (
                        name,
                        ", ".join(
                            READ_TOOL_NAMES + ("report_finding", "finish_analysis")
                        ),
                    ),
                }
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.get("id"),
                    "content": json.dumps(result),
                }
            )

        if finished or not budget_exhausted:
            continue

        if deadline is not None and deadline.expired():
            error = WALL_CLOCK_ERROR % deadline.seconds
            break

        # One forced-finish turn: the seat may no longer dispatch analysis
        # tool calls, only finish_analysis.
        timeout = MODEL_TIMEOUT_SECONDS
        if deadline is not None:
            remaining = deadline.remaining()
            if remaining <= 0:
                error = WALL_CLOCK_ERROR % deadline.seconds
                break
            timeout = min(MODEL_TIMEOUT_SECONDS, remaining)
        try:
            choice = await asyncio.to_thread(
                model.chat,
                messages + [{"role": "user", "content": BUDGET_NOTE % turn_cap}],
                tools=[FINISH_ANALYSIS_TOOL],
                timeout=timeout,
            )
        except ModelError as model_error:
            error = str(model_error)
            if deadline is not None and deadline.expired():
                error = WALL_CLOCK_ERROR % deadline.seconds
            break
        turn_number += 1
        message = choice.get("message") or {}
        finish_reason = choice.get("finish_reason")
        reasoning = message.get("reasoning_content")
        if reasoning:
            _append_reasoning(
                reasoning_path, turn_number, reasoning, note="forced finish turn"
            )
        calls = message.get("tool_calls") or []
        if finish_reason != "length" and any(
            (call.get("function") or {}).get("name") == "finish_analysis"
            for call in calls
        ):
            tool_calls += 1
            finished = True
        else:
            error = (
                "seat ignored the forced finish after its tool-call budget "
                "(%d calls) was exhausted" % turn_cap
            )
        messages.append(
            {key: value for key, value in message.items() if key != "reasoning_content"}
        )

    final_status = "failed" if error else "done"
    state.hset(
        status_field,
        {
            "status": final_status,
            "tool_calls": str(tool_calls),
            "failed_turns": str(failed_turns),
            "updated_at": _utc_now(),
            "error": error or "",
        },
    )
    final_event = {"seat": seat, "status": final_status, "tool_calls": tool_calls}
    if error:
        final_event["error"] = error
    state.publish("seat", **final_event)

    findings = []
    for raw in state.lrange("findings:%s" % seat):
        try:
            findings.append(json.loads(raw))
        except ValueError:
            continue

    return {
        "seat": seat,
        "status": final_status,
        "tool_calls": tool_calls,
        "failed_turns": failed_turns,
        "findings": findings,
        "error": error,
    }


async def _run_seat_task(
    seat, model, state, run_dir, brief, target, deadline, turn_cap
):
    """One seat as an asyncio task: the wall-clock deadline that has already
    been spent when the task starts is recorded as failed ("before the seat
    started"), never silently skipped; otherwise the seat runs."""
    if deadline is not None and deadline.expired():
        error = WALL_CLOCK_SKIPPED % deadline.seconds
        state.hset(
            "status:%s" % seat,
            {
                "status": "failed",
                "tool_calls": "0",
                "failed_turns": "0",
                "started_at": "",
                "updated_at": _utc_now(),
                "error": error,
            },
        )
        state.publish("seat", seat=seat, status="failed", tool_calls=0, error=error)
        return {
            "seat": seat,
            "status": "failed",
            "tool_calls": 0,
            "failed_turns": 0,
            "findings": [],
            "error": error,
        }
    return await run_seat(
        seat, model, state, run_dir, brief, target,
        turn_cap=turn_cap,
        deadline=deadline,
    )


async def _run_all_seats(
    seats, model, state, run_dir, brief, target, deadline, turn_cap
):
    """Run every seat concurrently; the results keep the seat order.

    A failing seat never cancels the others: each seat task handles its own
    errors and returns a result, and the shared :class:`RunDeadline` bounds
    all of them.
    """
    return list(
        await asyncio.gather(
            *(
                _run_seat_task(
                    seat, model, state, run_dir, brief, target, deadline, turn_cap
                )
                for seat in seats
            )
        )
    )


def render_findings(records, path):
    """Write one seat's findings file, ordered by severity then path:line."""
    ordered = sorted(
        records,
        key=lambda record: (
            SEVERITY_RANK.get(record.get("severity"), len(SEVERITY_RANK)),
            str(record.get("file", "")),
            record.get("line", 0) if isinstance(record.get("line"), int) else 0,
        ),
    )
    lines = ["# Findings", ""]
    if not ordered:
        lines.append("(no findings)")
    for index, record in enumerate(ordered, start=1):
        lines.append(
            "## %d. [%s] %s:%s — %s"
            % (
                index,
                record["severity"],
                record["file"],
                record["line"],
                record["title"],
            )
        )
        lines.append("")
        lines.append("- **Evidence:** %s" % record["evidence"])
        lines.append("- **Recommendation:** %s" % record["recommendation"])
        lines.append("")
    path.write_text("\n".join(lines).rstrip("\n") + "\n", encoding="utf-8")


def _count_severities(records):
    counts = {severity: 0 for severity in FINDING_SEVERITIES}
    for record in records:
        severity = record.get("severity")
        if severity in counts:
            counts[severity] += 1
    return counts


def run(args, seats=None):
    """The run pipeline: bootstrap Redis, assemble the brief, run all seats
    concurrently, render artifacts, tear down, and summarize.

    Returns the process exit code: 0 only when every seat finished (done)
    and reported at least one finding, 1 otherwise (a seat failed, was
    skipped, or reported nothing). Seat failures do not abort the run —
    the remaining seats still execute.
    """
    if seats is None:
        seats = resolve_seats(args.seats)
    run_id = make_run_id()
    container_name = "council-redis-%s" % run_id
    started = time.monotonic()
    deadline = RunDeadline(args.wall_clock_seconds)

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
        model = ModelClient(
            os.environ["COUNCIL_MODEL_URL"], os.environ["COUNCIL_MODEL"]
        )
        try:
            model.preflight()
        except ModelError as error:
            refuse(str(error))

        try:
            client, _name = start_redis(run_id)
            container_started = True
        except BootstrapError as error:
            refuse(str(error))
        state = RedisState(client, run_id, ttl=args.redis_ttl)
        state.set("phase", "bootstrap")
        state.publish("phase", phase="bootstrap")

        brief = build_brief(args.target)
        state.set("brief", brief)
        state.set("phase", "brief")
        state.publish("phase", phase="brief")

        run_dir = Path(args.output_dir) / run_id
        run_dir.mkdir(parents=True, exist_ok=True)

        state.set("phase", "analyze")
        state.publish("phase", phase="analyze")
        results = asyncio.run(
            _run_all_seats(
                seats, model, state, run_dir, brief, args.target,
                deadline, args.turn_cap,
            )
        )
        findings_dir = run_dir / "findings"
        for result in results:
            if result["status"] == "done" or result["findings"]:
                findings_dir.mkdir(exist_ok=True)
                render_findings(
                    result["findings"], findings_dir / ("%s.md" % result["seat"])
                )

        state.set("phase", "teardown")
        state.publish("phase", phase="teardown")

        print("council: run %s" % run_id)
        print("council: target %s" % args.target)
        print("council: duration %.2fs" % (time.monotonic() - started))
        totals = {severity: 0 for severity in FINDING_SEVERITIES}
        total_findings = 0
        for result in results:
            counts = _count_severities(result["findings"])
            for severity in totals:
                totals[severity] += counts[severity]
            total_findings += len(result["findings"])
            if result["status"] == "done":
                line = (
                    "council: seat %s: done %d tool calls, %d high / %d medium "
                    "/ %d low findings"
                    % (
                        result["seat"],
                        result["tool_calls"],
                        counts["high"],
                        counts["medium"],
                        counts["low"],
                    )
                )
                if result.get("failed_turns"):
                    count = result["failed_turns"]
                    line += " (%d failed turn%s)" % (
                        count,
                        "" if count == 1 else "s",
                    )
                print(line)
            else:
                print("council: seat %s: failed: %s" % (result["seat"], result["error"]))
        print(
            "council: findings: %d total (%d high / %d medium / %d low)"
            % (total_findings, totals["high"], totals["medium"], totals["low"])
        )
        print("council: artifacts %s" % run_dir)
        # Exit 0 only when every seat finished (done) AND every seat
        # reported at least one finding; any failed, skipped, or empty seat
        # makes the run exit 1.
        return 0 if all(
            result["status"] == "done" and result["findings"] for result in results
        ) else 1
    finally:
        cleanup()
        for sig, handler in previous_handlers.items():
            signal.signal(sig, handler)


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.turn_cap <= 0:
        refuse("--turn-cap must be a positive integer (the per-seat tool-call "
               "budget); got %d" % args.turn_cap)

    wall_clock_raw = os.environ.get(WALL_CLOCK_ENV, "").strip()
    try:
        wall_clock_seconds = float(
            wall_clock_raw if wall_clock_raw else DEFAULT_WALL_CLOCK_SECONDS
        )
    except ValueError:
        wall_clock_seconds = float("nan")
    if not (math.isfinite(wall_clock_seconds) and wall_clock_seconds > 0):
        refuse("%s must be a positive number of seconds (the run's "
               "wall-clock kill switch); got %r"
               % (WALL_CLOCK_ENV, os.environ.get(WALL_CLOCK_ENV)))
    args.wall_clock_seconds = wall_clock_seconds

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

    # Ticket 02: the walking skeleton — bootstrap, brief, seat loop, teardown.
    raise SystemExit(run(args, seats))


if __name__ == "__main__":
    main()