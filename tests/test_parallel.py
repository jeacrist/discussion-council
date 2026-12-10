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