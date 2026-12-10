"""Parallel-seat tests at the CLI seam (ticket 05).

Three seats run concurrently as asyncio tasks: each keeps its own status
hash, findings list, budget, and artifacts; the shared wall-clock deadline
applies to every seat; a failing seat does not cancel the others. The scripted
stub routes turns per seat (from the system prompt) because with concurrent
seats the request order is nondeterministic. No test here reaches a real
model; Redis stays real in podman.
"""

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


def _run_id_from(result):
    lines = [l for l in result.stdout.splitlines() if l.startswith("council: run ")]
    assert len(lines) == 1, result.stdout
    return lines[0].split()[2]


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
LOW = {
    "severity": "low",
    "file": "pkg/mod.py",
    "line": 1,
    "title": "VALUE deserves a comment",
    "evidence": "VALUE = 1",
    "recommendation": "Comment what VALUE means",
}

FINISH = [{"name": "finish_analysis", "arguments": {}}]


def _report(finding):
    return {"tool_calls": [{"name": "report_finding", "arguments": finding}]}


def test_three_scripted_seats_overlap_their_model_calls(tmp_path):
    """The seats' model calls overlap: every seat sends its first request
    while the first seat's (delayed) first response is still in flight.

    Serialized seats would spread the first arrivals by at least the stub's
    delay; concurrent seats cluster them. The assertion is the arrival
    window — not a brittle total-duration threshold.
    """
    require_podman()
    target = _target(tmp_path)
    out = tmp_path / "out"
    delay = 0.4  # serialized first arrivals would be >= this far apart
    window = 0.25  # concurrent first arrivals must cluster inside this
    seat_scripts = {
        seat: [
            {"tool_calls": [{"name": "report_finding", "arguments": HIGH}],
             "delay": delay},
            FINISH,
        ]
        for seat in ("security", "architecture", "performance")
    }

    with ModelStub(None, seat_scripts=seat_scripts) as stub:
        result = run_council(
            [str(target), "--output-dir", str(out)],
            extra_env=_stub_env(stub),
            timeout=120,
        )

    assert result.returncode == 0, result.stdout + result.stderr
    firsts = stub.arrival_times[:3]
    assert len(firsts) == 3
    assert max(firsts) - min(firsts) < window, (
        "the seats' first model requests did not arrive together: %r" % (firsts,)
    )
    assert_no_council_containers()


def test_bare_run_starts_three_seats_and_writes_three_findings_files(tmp_path):
    """A bare run starts the three default seats concurrently: each seat
    reports through its own script, gets its own findings file, and the
    summary aggregates the severities across all seats."""
    require_podman()
    target = _target(tmp_path)
    out = tmp_path / "out"
    seat_scripts = {
        "security": [_report(HIGH), FINISH],
        "architecture": [_report(MEDIUM), FINISH],
        "performance": [_report(LOW), FINISH],
    }

    with ModelStub(None, seat_scripts=seat_scripts) as stub:
        result = run_council(
            [str(target), "--output-dir", str(out)],
            extra_env=_stub_env(stub),
            timeout=120,
        )

    assert result.returncode == 0, result.stdout + result.stderr
    run_id = _run_id_from(result)
    findings_dir = out / run_id / "findings"
    for seat, severity in (
        ("security", "high"),
        ("architecture", "medium"),
        ("performance", "low"),
    ):
        text = (findings_dir / ("%s.md" % seat)).read_text()
        assert "## 1. [%s]" % severity in text
    for seat in ("security", "architecture", "performance"):
        assert "council: seat %s: done" % seat in result.stdout
    assert (
        "council: findings: 3 total (1 high / 1 medium / 1 low)" in result.stdout
    )
    # Two model requests per seat: the report turn and the finish turn.
    assert len(stub.requests) == 6
    assert_no_council_containers()


def test_seat_subset_runs_only_the_requested_seats(tmp_path):
    """--seats narrows the run: one seat, one findings file, and no trace
    of the seats that were not requested."""
    require_podman()
    target = _target(tmp_path)
    out = tmp_path / "out"

    with ModelStub([_report(HIGH), FINISH]) as stub:
        result = run_council(
            [str(target), "--seats", "security", "--output-dir", str(out)],
            extra_env=_stub_env(stub),
            timeout=120,
        )

    assert result.returncode == 0, result.stdout + result.stderr
    run_id = _run_id_from(result)
    assert (out / run_id / "findings" / "security.md").exists()
    assert "council: seat security: done" in result.stdout
    assert "council: seat architecture" not in result.stdout
    assert "council: seat performance" not in result.stdout
    assert (
        "council: findings: 1 total (1 high / 0 medium / 0 low)" in result.stdout
    )
    assert len(stub.requests) == 2
    assert_no_council_containers()


def test_one_failing_seat_does_not_cancel_the_others(tmp_path):
    """A seat whose model endpoint 500s is recorded as failed while the
    other seats run to completion: their findings files are intact, the
    summary names the failed seat, and the run still exits 1."""
    require_podman()
    target = _target(tmp_path)
    out = tmp_path / "out"
    seat_scripts = {
        "security": [{"http_error": 500}],
        "architecture": [_report(HIGH), FINISH],
        "performance": [_report(MEDIUM), FINISH],
    }

    with ModelStub(None, seat_scripts=seat_scripts) as stub:
        result = run_council(
            [str(target), "--output-dir", str(out)],
            extra_env=_stub_env(stub),
            timeout=120,
        )

    assert result.returncode == 1, result.stdout + result.stderr
    run_id = _run_id_from(result)
    findings_dir = out / run_id / "findings"
    assert "council: seat security: failed:" in result.stdout
    assert "HTTP 500" in result.stdout
    assert "council: seat architecture: done" in result.stdout
    assert "council: seat performance: done" in result.stdout
    # The surviving seats' artifacts are intact; the failed seat has none.
    assert "[high]" in (findings_dir / "architecture.md").read_text()
    assert "[medium]" in (findings_dir / "performance.md").read_text()
    assert not (findings_dir / "security.md").exists()
    assert (
        "council: findings: 2 total (1 high / 1 medium / 0 low)" in result.stdout
    )
    # The failed seat's single request was never retried.
    assert len(stub.requests) == 5
    assert_no_council_containers()


def test_a_done_seat_without_findings_fails_the_run(tmp_path):
    """Exit 0 requires every seat to report at least one finding: a seat
    that finishes cleanly but reports nothing makes the run exit 1, even
    when the other seats reported plenty."""
    require_podman()
    target = _target(tmp_path)
    out = tmp_path / "out"
    seat_scripts = {
        "security": [_report(HIGH), FINISH],
        "architecture": [_report(MEDIUM), FINISH],
        "performance": [FINISH],
    }

    with ModelStub(None, seat_scripts=seat_scripts) as stub:
        result = run_council(
            [str(target), "--output-dir", str(out)],
            extra_env=_stub_env(stub),
            timeout=120,
        )

    assert result.returncode == 1, result.stdout + result.stderr
    assert (
        "council: seat performance: done 1 tool calls, 0 high / 0 medium "
        "/ 0 low findings" in result.stdout
    )
    run_id = _run_id_from(result)
    text = (out / run_id / "findings" / "performance.md").read_text()
    assert "(no findings)" in text
    assert (
        "council: findings: 2 total (1 high / 1 medium / 0 low)" in result.stdout
    )
    assert_no_council_containers()