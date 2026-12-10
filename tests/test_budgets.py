"""Budget and failure-policy tests at the CLI seam (ticket 04).

Every scenario drives the whole run through the CLI with the scripted model
stub and asserts what an external observer sees: exit code, summary output,
the requests the stub recorded, and container cleanup. Redis stays real in
podman; no test reaches a real model.
"""

import json

from helpers import (
    assert_no_council_containers,
    require_podman,
    run_council,
)
from model_stub import ModelStub


def _target(tmp_path):
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "mod.py").write_text("VALUE = 1\n")
    (repo / "README.md").write_text("# demo\n")
    return repo


def _stub_env(stub):
    return {"COUNCIL_MODEL_URL": stub.base_url, "COUNCIL_MODEL": "council-test-model"}


FINISH = [{"name": "finish_analysis", "arguments": {}}]
READ = [{"name": "read_file", "arguments": {"path": "README.md"}}]

HIGH = {
    "severity": "high",
    "file": "pkg/mod.py",
    "line": 1,
    "title": "Off-by-one in VALUE",
    "evidence": "VALUE = 1",
    "recommendation": "VALUE = 2",
}


def _tool_results(requests):
    """Unique tool results across all recorded request histories.

    Every request carries the whole conversation, so earlier results repeat
    in later histories; the tool_call_id identifies each dispatched call's
    result exactly once.
    """
    seen = {}
    for request in requests:
        for message in request["messages"]:
            if message["role"] == "tool":
                seen.setdefault(
                    message["tool_call_id"], json.loads(message["content"])
                )
    return list(seen.values())


def _forced_finish_requests(requests):
    """Recorded requests whose tools field offers only finish_analysis."""
    return [
        request
        for request in requests
        if [tool["function"]["name"] for tool in request.get("tools", [])]
        == ["finish_analysis"]
    ]


def test_non_positive_turn_cap_is_refused_with_exit_2(tmp_path):
    """--turn-cap is the per-seat tool-call budget; a non-positive value is
    refused before any side effect, like every other front-door check."""
    require_podman()
    target = _target(tmp_path)
    out = tmp_path / "out"

    with ModelStub([]) as stub:
        for bad in ("0", "-3"):
            result = run_council(
                [
                    str(target),
                    "--seats", "security",
                    "--turn-cap", bad,
                    "--output-dir", str(out),
                ],
                extra_env=_stub_env(stub),
                timeout=120,
            )
            assert result.returncode == 2, result.stdout + result.stderr
            assert "--turn-cap" in result.stderr
            assert not out.exists()
            assert_no_council_containers()


def test_runaway_seat_makes_exactly_the_cap_then_forced_finish(tmp_path):
    """An endlessly tool-calling seat makes exactly the configured number of
    tool calls, then receives one forced-finish request — a user message
    saying the budget is exhausted, with tools limited to finish_analysis —
    and ends when the seat answers it."""
    require_podman()
    target = _target(tmp_path)
    out = tmp_path / "out"
    cap = 3
    # Indices 0..cap-1 dispatch the cap of calls; index cap is the turn whose
    # call is refused; index cap+1 is the forced-finish request itself, which
    # answers with finish_analysis.
    script = [READ] * (cap + 1) + [FINISH]

    with ModelStub(script) as stub:
        result = run_council(
            [
                str(target),
                "--seats", "security",
                "--turn-cap", str(cap),
                "--output-dir", str(out),
            ],
            extra_env=_stub_env(stub),
            timeout=120,
        )

    assert result.returncode == 1  # the seat ended, but reported no finding
    # The cap of dispatched calls, plus the forced-finish exit call itself.
    assert (
        "council: seat security: done %d tool calls" % (cap + 1)
    ) in result.stdout

    # Exactly cap tool calls were dispatched; the post-cap attempt came back
    # as one budget-exhausted error result instead of being dispatched.
    tool_results = _tool_results(stub.requests)
    dispatched = [result for result in tool_results if result["ok"] is True]
    assert len(dispatched) == cap
    refused = [result for result in tool_results if result["ok"] is False]
    assert len(refused) == 1
    assert "budget" in refused[0]["error"].lower()

    # Exactly one forced-finish request, carrying the budget-exhausted user
    # message, and no further model turns after it.
    forced = _forced_finish_requests(stub.requests)
    assert len(forced) == 1
    last_user = [
        message for message in forced[0]["messages"] if message["role"] == "user"
    ][-1]
    assert "budget" in last_user["content"].lower()
    assert len(stub.requests) == cap + 2
    assert_no_council_containers()


def test_finish_in_the_same_turn_as_a_budget_rejection_skips_the_forced_finish(tmp_path):
    """A turn that is over budget but still carries finish_analysis ends the
    seat immediately: no extra forced-finish request is sent after it."""
    require_podman()
    target = _target(tmp_path)
    out = tmp_path / "out"
    script = [
        READ,
        [
            {"name": "read_file", "arguments": {"path": "README.md"}},
            {"name": "finish_analysis", "arguments": {}},
        ],
    ]

    with ModelStub(script) as stub:
        result = run_council(
            [
                str(target),
                "--seats", "security",
                "--turn-cap", "1",
                "--output-dir", str(out),
            ],
            extra_env=_stub_env(stub),
            timeout=120,
        )

    assert result.returncode == 1  # finished, but reported no finding
    assert "council: seat security: done 2 tool calls" in result.stdout
    assert len(stub.requests) == 2
    assert _forced_finish_requests(stub.requests) == []
    assert_no_council_containers()


def test_ignoring_the_forced_finish_fails_the_seat(tmp_path):
    """A seat that answers the forced-finish turn with anything other than
    finish_analysis is recorded as failed with a clear reason; the run ends
    without crashing."""
    require_podman()
    target = _target(tmp_path)
    out = tmp_path / "out"
    cap = 2
    # Indices 0..cap dispatch, index cap is refused, index cap+1 is the
    # forced-finish turn — and the script answers it with another tool call.
    script = [READ] * (cap + 2)

    with ModelStub(script) as stub:
        result = run_council(
            [
                str(target),
                "--seats", "security",
                "--turn-cap", str(cap),
                "--output-dir", str(out),
            ],
            extra_env=_stub_env(stub),
            timeout=120,
        )

    assert result.returncode == 1
    assert "council: seat security: failed: " in result.stdout
    assert "forced finish" in result.stdout
    assert len(_forced_finish_requests(stub.requests)) == 1
    assert_no_council_containers()


def test_finish_analysis_is_not_blocked_by_the_budget(tmp_path):
    """The budget gates analysis work, never the exit: a turn that reports a
    finding and finishes at exactly the cap ends the seat as done."""
    require_podman()
    target = _target(tmp_path)
    out = tmp_path / "out"
    script = [
        {
            "tool_calls": [
                {"name": "report_finding", "arguments": HIGH},
                {"name": "finish_analysis", "arguments": {}},
            ]
        },
    ]

    with ModelStub(script) as stub:
        result = run_council(
            [
                str(target),
                "--seats", "security",
                "--turn-cap", "1",
                "--output-dir", str(out),
            ],
            extra_env=_stub_env(stub),
            timeout=120,
        )

    assert result.returncode == 0, result.stdout + result.stderr
    assert (
        "council: seat security: done 2 tool calls, 1 high / 0 medium / 0 low findings"
        in result.stdout
    )
    assert len(stub.requests) == 1


def test_wall_clock_deadline_stops_the_run(tmp_path):
    """A seat whose model answers slower than the wall-clock budget is
    stopped mid-review: the run ends, the seat is recorded as failed with a
    wall-clock reason, Redis is torn down, and the exit code is 1."""
    require_podman()
    target = _target(tmp_path)
    out = tmp_path / "out"
    # Every turn stalls well past the 1s wall-clock, so the deadline fires
    # while the seat is still mid-loop. The script is long enough that the
    # deadline — not the script — is what stops the seat.
    script = [{"tool_calls": READ, "delay": 0.5}] * 40

    with ModelStub(script) as stub:
        env = {
            "COUNCIL_MODEL_URL": stub.base_url,
            "COUNCIL_MODEL": "council-test-model",
            "COUNCIL_WALL_CLOCK_SECONDS": "1",
        }
        result = run_council(
            [
                str(target),
                "--seats", "security",
                "--output-dir", str(out),
            ],
            extra_env=env,
            timeout=120,
        )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "wall-clock" in result.stdout
    assert "council: seat security: failed:" in result.stdout
    assert_no_council_containers()


def test_wall_clock_deadline_stops_every_seat(tmp_path):
    """The wall-clock budget is shared by all seats: once it is gone every
    seat is stopped. Parallel seats all start together, so all of them fail
    mid-review rather than later seats being skipped before starting; the
    summary still prints and the exit code is 1."""
    require_podman()
    target = _target(tmp_path)
    out = tmp_path / "out"
    script = [{"tool_calls": READ, "delay": 0.5}] * 40

    with ModelStub(script) as stub:
        env = {
            "COUNCIL_MODEL_URL": stub.base_url,
            "COUNCIL_MODEL": "council-test-model",
            "COUNCIL_WALL_CLOCK_SECONDS": "1",
        }
        result = run_council(
            [
                str(target),
                "--seats", "security,architecture",
                "--output-dir", str(out),
            ],
            extra_env=env,
            timeout=120,
        )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "wall-clock" in result.stdout
    # Both seats started together and were stopped mid-review; neither was
    # silently omitted.
    assert "council: seat security: failed:" in result.stdout
    assert "council: seat architecture: failed:" in result.stdout
    assert "stopped mid-review" in result.stdout
    assert_no_council_containers()


def test_deadline_spent_before_seats_starts_records_them_failed(tmp_path):
    """A wall-clock budget already spent by preflight, bootstrap, and brief
    leaves no time for any seat: every seat is recorded as failed with the
    "before the seat started" reason, never silently skipped."""
    require_podman()
    target = _target(tmp_path)
    out = tmp_path / "out"

    with ModelStub([]) as stub:
        env = {
            "COUNCIL_MODEL_URL": stub.base_url,
            "COUNCIL_MODEL": "council-test-model",
            # 1ms can never survive the podman bootstrap alone, so the
            # deadline is always spent before any seat starts.
            "COUNCIL_WALL_CLOCK_SECONDS": "0.001",
        }
        result = run_council(
            [
                str(target),
                "--seats", "security,architecture",
                "--output-dir", str(out),
            ],
            extra_env=env,
            timeout=120,
        )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "before the seat started" in result.stdout
    assert "council: seat security: failed:" in result.stdout
    assert "council: seat architecture: failed:" in result.stdout
    assert_no_council_containers()


def test_invalid_wall_clock_is_refused_with_exit_2(tmp_path):
    """A non-positive or unparsable COUNCIL_WALL_CLOCK_SECONDS is refused at
    the front door, before any side effect, like every other bad input."""
    require_podman()
    target = _target(tmp_path)
    out = tmp_path / "out"

    with ModelStub([]) as stub:
        for bad in ("0", "-5", "not-a-number", "inf", "nan"):
            env = _stub_env(stub)
            env["COUNCIL_WALL_CLOCK_SECONDS"] = bad
            result = run_council(
                [
                    str(target),
                    "--seats", "security",
                    "--output-dir", str(out),
                ],
                extra_env=env,
                timeout=120,
            )
            assert result.returncode == 2, result.stdout + result.stderr
            assert "COUNCIL_WALL_CLOCK_SECONDS" in result.stderr
    assert_no_council_containers()


def test_http_error_fails_only_its_seat_and_is_never_retried(tmp_path):
    """A model HTTP error fails just that seat — the run continues with the
    remaining seats — and the failed request is never retried."""
    require_podman()
    target = _target(tmp_path)
    out = tmp_path / "out"
    # Parallel seats route their scripts per seat: the security seat's only
    # request 500s; the architecture seat runs normally. A retry policy
    # would double the security seat's requests.
    seat_scripts = {
        "security": [{"http_error": 500}],
        "architecture": [
            {"tool_calls": [{"name": "report_finding", "arguments": HIGH}]},
            FINISH,
        ],
    }

    with ModelStub(None, seat_scripts=seat_scripts) as stub:
        result = run_council(
            [
                str(target),
                "--seats", "security,architecture",
                "--output-dir", str(out),
            ],
            extra_env=_stub_env(stub),
            timeout=120,
        )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "council: seat security: failed:" in result.stdout
    assert "HTTP 500" in result.stdout
    # The architecture seat still ran and finished.
    assert "council: seat architecture: done" in result.stdout
    # Exactly one request per seat: the 500 was not retried.
    assert len(stub.requests) == 3
    assert_no_council_containers()


def test_malformed_tool_arguments_are_recorded_and_the_seat_finishes(tmp_path):
    """A tool call whose arguments are not a JSON object is an error result
    and a failed turn; it does not end the seat, which still finishes."""
    require_podman()
    target = _target(tmp_path)
    out = tmp_path / "out"
    script = [
        [{"name": "read_file", "arguments": "{not json"}],
        FINISH,
    ]

    with ModelStub(script) as stub:
        result = run_council(
            [
                str(target),
                "--seats", "security",
                "--output-dir", str(out),
            ],
            extra_env=_stub_env(stub),
            timeout=120,
        )

    assert result.returncode == 1  # finished, but reported no finding
    assert (
        "council: seat security: done 2 tool calls, 0 high / 0 medium "
        "/ 0 low findings (1 failed turn)" in result.stdout
    )
    refused = [r for r in _tool_results(stub.requests) if r["ok"] is False]
    assert len(refused) == 1
    assert "malformed" in refused[0]["error"]
    assert_no_council_containers()


def test_turn_safety_limit_remains_a_backstop(tmp_path):
    """The 50-request safety limit still fires when a seat keeps producing
    truncated turns — the budget only governs dispatched tool calls."""
    require_podman()
    target = _target(tmp_path)
    out = tmp_path / "out"
    script = [{"content": "thinking...", "finish_reason": "length"}] * 55

    with ModelStub(script) as stub:
        result = run_council(
            [
                str(target),
                "--seats", "security",
                "--output-dir", str(out),
            ],
            extra_env=_stub_env(stub),
            timeout=180,
        )

    assert result.returncode == 1, result.stdout + result.stderr
    assert "safety limit" in result.stdout
    assert len(stub.requests) == 50  # the pinned safety limit, not a constant
    assert_no_council_containers()