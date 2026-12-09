"""Read-tool tests at the CLI seam (ticket 03).

Every scenario scripts one tool call for the seat, then asserts the tool
result the model received in the stub's next recorded request. The stub
replaces the model server; Redis stays real in podman. No test reaches a
real model.
"""

import json

from helpers import (
    assert_no_council_containers,
    require_podman,
    run_council,
)
from model_stub import ModelStub

FINISH = [{"name": "finish_analysis", "arguments": {}}]


def _target(tmp_path):
    repo = tmp_path / "repo"
    (repo / "pkg").mkdir(parents=True)
    (repo / "pkg" / "mod.py").write_text("VALUE = 1\nOTHER = 2\n")
    (repo / "README.md").write_text("# demo\n")
    return repo


def _stub_env(stub):
    return {"COUNCIL_MODEL_URL": stub.base_url, "COUNCIL_MODEL": "council-test-model"}


def _run_seated(tmp_path, script, target=None):
    """Run one seat over ``target`` with ``script``; return
    ``(result, stub.requests)``."""
    if target is None:
        target = _target(tmp_path)
    out = tmp_path / "out"
    with ModelStub(script) as stub:
        result = run_council(
            [str(target), "--seats", "security", "--output-dir", str(out)],
            extra_env=_stub_env(stub),
            timeout=120,
        )
    return result, stub.requests


def _tool_results(request):
    """The parsed tool-result messages of one recorded request."""
    return [json.loads(m["content"]) for m in request["messages"] if m["role"] == "tool"]


def test_list_dir_returns_sorted_entries_in_the_next_request(tmp_path):
    """A list_dir call on a subdirectory comes back as an ok result the
    model sees on its next turn."""
    require_podman()
    script = [
        [{"name": "list_dir", "arguments": {"path": "pkg"}}],
        FINISH,
    ]

    result, requests = _run_seated(tmp_path, script)

    assert result.returncode == 1  # the seat finished, but reported no finding
    listing = _tool_results(requests[1])[0]
    assert listing["ok"] is True
    assert listing["path"] == "pkg"
    assert listing["entries"] == [
        {"name": "mod.py", "type": "file", "size": len("VALUE = 1\nOTHER = 2\n")}
    ]
    assert_no_council_containers()


def test_list_dir_without_a_path_lists_the_target_root(tmp_path):
    require_podman()
    script = [
        [{"name": "list_dir", "arguments": {}}],
        FINISH,
    ]

    result, requests = _run_seated(tmp_path, script)

    listing = _tool_results(requests[1])[0]
    assert listing["ok"] is True
    assert listing["path"] == "."
    by_name = {entry["name"]: entry for entry in listing["entries"]}
    assert by_name["pkg"]["type"] == "dir"
    assert by_name["README.md"]["type"] == "file"


def test_read_file_returns_content_in_the_next_request(tmp_path):
    require_podman()
    script = [
        [{"name": "read_file", "arguments": {"path": "pkg/mod.py"}}],
        FINISH,
    ]

    result, requests = _run_seated(tmp_path, script)

    reading = _tool_results(requests[1])[0]
    assert reading["ok"] is True
    assert reading["path"] == "pkg/mod.py"
    assert reading["content"] == "VALUE = 1\nOTHER = 2\n"
    assert reading["lines"] == 2
    assert reading["bytes"] == len("VALUE = 1\nOTHER = 2\n")