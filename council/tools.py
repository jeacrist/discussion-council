"""Read tools: ToolExecutor, read-tool schemas, path refusal, grep timeout."""

import os
import re
import signal
import threading

from .target import (
    EXCLUDED_DIRS,
    EXCLUDED_NOTE,
    _contains_nul,
    _walk_target,
    _countable_path,
)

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