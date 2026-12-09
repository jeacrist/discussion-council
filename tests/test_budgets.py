"""Budget and failure-policy tests at the CLI seam (ticket 04).

Every scenario drives the whole run through the CLI with the scripted model
stub and asserts what an external observer sees: exit code, summary output,
the requests the stub recorded, and container cleanup. Redis stays real in
podman; no test reaches a real model.
"""

import json

import council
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