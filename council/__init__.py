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
import signal
import sys
import time
from pathlib import Path

import redis

from .target import (
    EXCLUDED_NOTE,
    MAX_TEXT_FILES,
    MAX_LINES,
    count_text_file,
    _walk_target,
    _countable_path,
)
from .tools import (
    GREP_TOOL,
    LIST_DIR_TOOL,
    READ_FILE_TOOL,
    READ_TOOL_NAMES,
    READ_MAX_LINES,
    READ_MAX_BYTES,
    READ_TRUNCATION_MARKER,
    GREP_MAX_MATCHES,
    GREP_LINE_TEXT_LIMIT,
    GREP_MAX_LINE_BYTES,
    GREP_TIME_BUDGET_SECONDS,
    ToolExecutor,
    ToolPathRefused,
    _GrepTimeout,
    _raise_grep_timeout,
)
from .redis import (
    DEFAULT_REDIS_TTL,
    BootstrapError,
    make_run_id,
    start_redis,
    stop_redis,
    RedisState,
)
from .brief import (
    build_brief,
    BRIEF_MAX_CHARS,
    TRUNCATION_MARKER,
)
from .model import (
    MODEL_MAX_TOKENS,
    MODEL_TIMEOUT_SECONDS,
    MODEL_TURN_SAFETY_LIMIT,
    ModelClient,
    ModelError,
)
from .seat import (
    CATALOG_DIR,
    DEFAULT_TURN_CAP,
    FINDING_FIELDS,
    FINDING_SEVERITIES,
    REPORT_FINDING_TOOL,
    FINISH_ANALYSIS_TOOL,
    SEAT_TOOLS,
    KICKOFF_MESSAGE,
    OUTPUT_RULES,
    TRUNCATION_NOTE,
    BUDGET_NOTE,
    BUDGET_EXHAUSTED_ERROR,
    WALL_CLOCK_ERROR,
    WALL_CLOCK_SKIPPED,
    RunDeadline,
    run_seat,
    _append_reasoning,
    _parse_tool_arguments,
    _report_finding,
    _utc_now,
)

DEFAULT_SEATS = ["security", "architecture", "performance"]
DEFAULT_WALL_CLOCK_SECONDS = 600.0
WALL_CLOCK_ENV = "COUNCIL_WALL_CLOCK_SECONDS"
DEFAULT_OUTPUT_DIR = "runs"

SEVERITY_RANK = {"high": 0, "medium": 1, "low": 2}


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