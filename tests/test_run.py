"""Run lifecycle tests at the CLI seam, against a real ephemeral Redis.

The scripted model stub replaces the model server, so these tests drive the
whole seat loop: the brief must reach the system prompt, tool calls must be
dispatched and stored, reasoning must be logged but never sent back, and the
run must exit 0 only when a seat finished and reported at least one finding.
No test here reaches a real model.
"""

import hashlib
import json
import re
import subprocess

import pytest

import council
from helpers import (
    MODEL_ENV,
    assert_no_council_containers,
    require_podman,
    run_council,
)
from model_stub import ModelStub


def _target(tmp_path):
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "mod.py").write_text("VALUE = 1\n")
    (repo / "README.md").write_text("# demo\n\nUsage: demo\n")
    return repo


def _snapshot(root):
    entries = {}
    for path in sorted(root.rglob("*")):
        rel = str(path.relative_to(root))
        if path.is_file():
            entries[rel] = (
                path.stat().st_size,
                path.stat().st_mtime_ns,
                hashlib.sha256(path.read_bytes()).hexdigest(),
            )
        else:
            entries[rel + "/"] = None
    return entries


def _run_id_from(result):
    lines = [l for l in result.stdout.splitlines() if l.startswith("council: run ")]
    assert len(lines) == 1, result.stdout
    return lines[0].split()[2]


def _stub_env(stub):
    return {"COUNCIL_MODEL_URL": stub.base_url, "COUNCIL_MODEL": "council-test-model"}


def _dangling_volumes():
    """Names of the host's dangling volumes, or None if the query fails
    (caller should skip) — the same convention as the helpers' container
    query."""
    try:
        proc = subprocess.run(
            ["podman", "volume", "ls", "--filter", "dangling=true",
             "--format", "{{.Name}}"],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return {name for name in proc.stdout.split() if name}


HIGH = {
    "severity": "high",
    "file": "pkg/mod.py",
    "line": 1,
    "title": "Off-by-one in VALUE",
    "evidence": "VALUE = 1",
    "recommendation": "VALUE = 2",
}
MEDIUM = {
    "severity": "medium",
    "file": "README.md",
    "line": 1,
    "title": "README lacks a license section",
    "evidence": "# demo",
    "recommendation": "Add a license section",
}

REPORT_TWO_FINDINGS = {
    "tool_calls": [
        {"name": "report_finding", "arguments": HIGH},
        {"name": "report_finding", "arguments": MEDIUM},
    ],
    "reasoning_content": "the brief shows pkg/mod.py; checking it against the README",
}
FINISH = [{"name": "finish_analysis", "arguments": {}}]


def test_make_run_id_matches_schema():
    run_id = council.make_run_id()

    assert re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{6}", run_id), run_id


def test_unreachable_model_exits_2_before_any_side_effect(tmp_path):
    """Reachability is checked before the container starts; a closed port is
    a refused run, not a degraded one, and leaves no artifact directory."""
    require_podman()
    target = _target(tmp_path)
    out = tmp_path / "out"

    result = run_council(
        [str(target), "--seats", "security", "--output-dir", str(out)],
        extra_env=MODEL_ENV,
        timeout=120,
    )

    assert result.returncode == 2
    assert "unreachable" in result.stderr.lower()
    assert not out.exists()
    assert_no_council_containers()


def test_stop_turn_without_finish_fails_the_seat_but_keeps_partial_findings(tmp_path):
    """A plain stop turn is not a finished seat: the seat is failed with a
    reason, and the findings it already reported are still rendered."""
    require_podman()
    target = _target(tmp_path)
    out = tmp_path / "out"

    with ModelStub([REPORT_TWO_FINDINGS]) as stub:
        result = run_council(
            [str(target), "--seats", "security", "--output-dir", str(out)],
            extra_env=_stub_env(stub),
            timeout=120,
        )

    assert result.returncode == 1
    run_id = _run_id_from(result)
    assert "council: seat security: failed: model stopped without finish_analysis" in result.stdout

    text = (out / run_id / "findings" / "security.md").read_text()
    assert "[high]" in text and "[medium]" in text
    assert_no_council_containers()


def test_runaway_seat_hits_the_default_tool_call_budget(tmp_path):
    """A model that keeps calling tools is stopped by the default tool-call
    budget: exactly the cap of calls, then one forced-finish turn the seat
    answers with finish_analysis. The 50-request safety limit is now only a
    backstop and never fires here."""
    require_podman()
    target = _target(tmp_path)
    out = tmp_path / "out"
    cap = council.DEFAULT_TURN_CAP
    # Each REPORT_TWO_FINDINGS turn dispatches two calls, so the cap is
    # reached mid-turn: turn cap//2 + 1 dispatches the 15th call and gets its
    # second call refused, and the next request is the forced finish, which
    # the seat answers — one extra call beyond the cap is the exit itself.
    script = [REPORT_TWO_FINDINGS] * (cap // 2 + 1) + [FINISH]

    with ModelStub(script) as stub:
        result = run_council(
            [str(target), "--seats", "security", "--output-dir", str(out)],
            extra_env=_stub_env(stub),
            timeout=180,
        )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "safety limit" not in result.stdout
    assert (
        "council: seat security: done %d tool calls, %d high / %d medium "
        "/ 0 low findings" % (cap + 1, cap // 2 + 1, cap // 2)
    ) in result.stdout
    forced = [
        request for request in stub.requests
        if [tool["function"]["name"] for tool in request.get("tools", [])]
        == ["finish_analysis"]
    ]
    assert len(forced) == 1
    assert len(stub.requests) == cap // 2 + 2
    assert_no_council_containers()


def test_seat_reports_findings_end_to_end(tmp_path):
    require_podman()
    target = _target(tmp_path)
    out = tmp_path / "out"
    script = [REPORT_TWO_FINDINGS, FINISH]

    with ModelStub(script) as stub:
        result = run_council(
            [str(target), "--seats", "security", "--output-dir", str(out)],
            extra_env=_stub_env(stub),
            timeout=120,
        )

    assert result.returncode == 0, result.stdout + result.stderr
    run_id = _run_id_from(result)

    findings_file = out / run_id / "findings" / "security.md"
    text = findings_file.read_text()
    assert "## 1. [high] pkg/mod.py:1 — Off-by-one in VALUE" in text
    assert "## 2. [medium] README.md:1 — README lacks a license section" in text
    assert text.index("[high]") < text.index("[medium]")  # severity order
    assert "**Evidence:** VALUE = 1" in text
    assert "**Recommendation:** VALUE = 2" in text

    assert (
        "council: seat security: done 3 tool calls, 1 high / 1 medium / 0 low findings"
        in result.stdout
    )
    assert "council: redis container council-redis-%s removed" % run_id in result.stdout
    assert_no_council_containers()

    # The request stream: the brief and the output rules reached the system
    # prompt, the seat tools travel in the API tools field, and the call is
    # deterministic with an explicit token cap.
    first = stub.requests[0]
    system = first["messages"][0]["content"]
    assert system.startswith("# Security specialist")
    assert "# Target brief" in system
    assert "Target repository: %s" % target in system
    assert "## Output rules" in system
    assert first["messages"][1]["role"] == "user"
    assert first["temperature"] == 0.0
    assert first["max_tokens"] == council.MODEL_MAX_TOKENS
    assert [tool["function"]["name"] for tool in first["tools"]] == [
        "list_dir",
        "read_file",
        "grep",
        "report_finding",
        "finish_analysis",
    ]


def test_reasoning_is_logged_but_never_sent_back(tmp_path):
    require_podman()
    target = _target(tmp_path)
    out = tmp_path / "out"
    script = [REPORT_TWO_FINDINGS, FINISH]

    with ModelStub(script) as stub:
        result = run_council(
            [str(target), "--seats", "security", "--output-dir", str(out)],
            extra_env=_stub_env(stub),
            timeout=120,
        )

    assert result.returncode == 0, result.stdout + result.stderr
    run_id = _run_id_from(result)

    reasoning_log = (out / run_id / "security.reasoning.log").read_text()
    assert "--- turn 1 ---" in reasoning_log
    assert "the brief shows pkg/mod.py" in reasoning_log

    # The reasoning never appears in any recorded request — not as a field
    # and not smuggled into a message body.
    for request in stub.requests:
        for message in request["messages"]:
            assert "reasoning_content" not in message
            assert "the brief shows pkg/mod.py" not in json.dumps(message)


def test_system_prompt_is_identical_across_runs(tmp_path):
    """Same target, same seat: the brief carries no timestamps, so the
    system prompt is byte-identical between runs."""
    require_podman()
    target = _target(tmp_path)
    out = tmp_path / "out"
    script = [REPORT_TWO_FINDINGS, FINISH, REPORT_TWO_FINDINGS, FINISH]

    with ModelStub(script) as stub:
        first = run_council(
            [str(target), "--seats", "security", "--output-dir", str(out)],
            extra_env=_stub_env(stub),
            timeout=120,
        )
        second = run_council(
            [str(target), "--seats", "security", "--output-dir", str(out)],
            extra_env=_stub_env(stub),
            timeout=120,
        )

    assert first.returncode == 0, first.stdout + first.stderr
    assert second.returncode == 0, second.stdout + second.stderr
    assert (
        stub.requests[0]["messages"][0]["content"]
        == stub.requests[2]["messages"][0]["content"]
    )


def test_seat_without_findings_exits_1_and_renders_empty_file(tmp_path):
    require_podman()
    target = _target(tmp_path)
    out = tmp_path / "out"
    script = [FINISH]

    with ModelStub(script) as stub:
        result = run_council(
            [str(target), "--seats", "security", "--output-dir", str(out)],
            extra_env=_stub_env(stub),
            timeout=120,
        )

    assert result.returncode == 1
    run_id = _run_id_from(result)
    assert "council: seat security: done 1 tool calls, 0 high / 0 medium / 0 low findings" in result.stdout
    text = (out / run_id / "findings" / "security.md").read_text()
    assert "(no findings)" in text
    assert_no_council_containers()


def test_invalid_finding_returns_error_tool_result_and_seat_continues(tmp_path):
    require_podman()
    target = _target(tmp_path)
    out = tmp_path / "out"
    script = [
        {
            "tool_calls": [
                {
                    "name": "report_finding",
                    "arguments": dict(HIGH, severity="critical"),  # bad enum
                },
                {"name": "report_finding", "arguments": HIGH},
            ]
        },
        FINISH,
    ]

    with ModelStub(script) as stub:
        result = run_council(
            [str(target), "--seats", "security", "--output-dir", str(out)],
            extra_env=_stub_env(stub),
            timeout=120,
        )

    assert result.returncode == 0, result.stdout + result.stderr
    assert (
        "council: seat security: done 3 tool calls, 1 high / 0 medium / 0 low findings"
        in result.stdout
    )

    # The second request carries the error result for the bad call and the
    # success result for the good one; the seat loop never raised.
    tool_messages = [
        message for message in stub.requests[1]["messages"] if message["role"] == "tool"
    ]
    assert len(tool_messages) == 2
    assert json.loads(tool_messages[0]["content"])["ok"] is False
    assert "severity" in json.loads(tool_messages[0]["content"])["error"]
    assert json.loads(tool_messages[1]["content"])["ok"] is True


def test_truncated_turn_is_recorded_as_failed_and_never_parsed(tmp_path):
    require_podman()
    target = _target(tmp_path)
    out = tmp_path / "out"
    script = [
        {"tool_calls": [{"name": "report_finding", "arguments": HIGH}], "finish_reason": "length"},
        {"tool_calls": [{"name": "report_finding", "arguments": MEDIUM}, dict(FINISH[0])]},
    ]

    with ModelStub(script) as stub:
        result = run_council(
            [str(target), "--seats", "security", "--output-dir", str(out)],
            extra_env=_stub_env(stub),
            timeout=120,
        )

    assert result.returncode == 0, result.stdout + result.stderr
    run_id = _run_id_from(result)
    # The truncated turn's tool call was not dispatched: only the second
    # turn's report and the finish call count. The truncated turn is a
    # failed turn, surfaced on the seat's summary line.
    assert (
        "council: seat security: done 2 tool calls, 0 high / 1 medium "
        "/ 0 low findings (1 failed turn)" in result.stdout
    )
    text = (out / run_id / "findings" / "security.md").read_text()
    assert "[high]" not in text
    assert "[medium]" in text

    # The seat was told to continue after the truncation.
    follow_up = stub.requests[1]["messages"]
    assert any("truncated" in str(message.get("content", "")) for message in follow_up)


def test_unknown_tool_returns_error_and_seat_continues(tmp_path):
    """An unknown tool name is an error result the seat loop survives; the
    read tools of ticket 03 are no longer unknown here."""
    require_podman()
    target = _target(tmp_path)
    out = tmp_path / "out"
    script = [
        {"tool_calls": [{"name": "delete_everything", "arguments": {"path": "pkg/mod.py"}}]},
        FINISH,
    ]

    with ModelStub(script) as stub:
        result = run_council(
            [str(target), "--seats", "security", "--output-dir", str(out)],
            extra_env=_stub_env(stub),
            timeout=120,
        )

    assert result.returncode == 1  # finished, but reported nothing
    assert "council: seat security: done" in result.stdout
    tool_messages = [
        message for message in stub.requests[1]["messages"] if message["role"] == "tool"
    ]
    assert json.loads(tool_messages[0]["content"])["ok"] is False
    assert "unknown tool" in json.loads(tool_messages[0]["content"])["error"]


def test_run_leaves_target_untouched(tmp_path):
    require_podman()
    target = _target(tmp_path)
    before = _snapshot(target)

    with ModelStub([]) as stub:
        result = run_council(
            [str(target), "--seats", "security", "--output-dir", str(tmp_path / "out")],
            extra_env=_stub_env(stub),
            timeout=120,
        )

    assert result.returncode == 1
    assert _snapshot(target) == before
    assert_no_council_containers()


def test_a_passing_run_leaves_no_dangling_volume_behind(tmp_path):
    """The redis:7-alpine image declares ``VOLUME /data``, so a plain
    ``podman run`` creates an anonymous volume that ``--rm`` and ``rm -f``
    never remove — enough of them exhausted podman's lock limit. A passing
    run must leave the dangling-volume set unchanged (ticket 07, ADR-0001's
    no-volume/no-persistence), while Redis still serves the run and the
    container is still gone at teardown."""
    require_podman()
    before = _dangling_volumes()
    if before is None:
        pytest.skip("podman volume query failed; cannot verify volume cleanup")
    target = _target(tmp_path)
    out = tmp_path / "out"
    script = [
        [{"name": "report_finding", "arguments": HIGH}],
        FINISH,
    ]

    with ModelStub(script) as stub:
        result = run_council(
            [str(target), "--seats", "security", "--output-dir", str(out)],
            extra_env=_stub_env(stub),
            timeout=120,
        )

    assert result.returncode == 0, result.stdout + result.stderr
    assert_no_council_containers()  # Redis served the run, teardown removed it

    after = _dangling_volumes()
    assert after is not None, "podman volume query failed after the run"
    added = after - before
    assert not added, "run left dangling volumes behind: %s" % sorted(added)