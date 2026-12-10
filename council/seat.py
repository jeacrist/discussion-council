"""Seat loop: run_seat, budget and failure policy, RunDeadline, reasoning
log, and finding validation."""

import asyncio
import json
import time
from pathlib import Path

from .tools import (
    GREP_TOOL,
    LIST_DIR_TOOL,
    READ_FILE_TOOL,
    READ_TOOL_NAMES,
    ToolExecutor,
)
from .model import (
    MODEL_TIMEOUT_SECONDS,
    MODEL_TURN_SAFETY_LIMIT,
    ModelClient,
    ModelError,
)

CATALOG_DIR = Path(__file__).resolve().parent.parent / "skills"

DEFAULT_TURN_CAP = 15

# Seat loop: native OpenAI tool calling. The read tools (ticket 03) let a
# seat inspect the target; the tool-call budget and the failure policy
# (ticket 04) keep a seat bounded; parallel seats (05) arrive later.
FINDING_FIELDS = ("severity", "file", "line", "title", "evidence", "recommendation")
FINDING_SEVERITIES = ("high", "medium", "low")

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