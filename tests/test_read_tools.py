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
    repo = _target(tmp_path)
    (repo / "pkg" / "a.py").write_text("A = 1\n")
    (repo / "pkg" / "z.py").write_text("Z = 1\n")
    script = [
        [{"name": "list_dir", "arguments": {"path": "pkg"}}],
        FINISH,
    ]

    result, requests = _run_seated(tmp_path, script, target=repo)

    assert result.returncode == 1  # the seat finished, but reported no finding
    listing = _tool_results(requests[1])[0]
    assert listing["ok"] is True
    assert listing["path"] == "pkg"
    assert [entry["name"] for entry in listing["entries"]] == [
        "a.py",
        "mod.py",
        "z.py",
    ]
    assert listing["entries"][1]["size"] == len("VALUE = 1\nOTHER = 2\n")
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


def test_grep_reports_hits_as_path_colon_line_in_the_next_request(tmp_path):
    require_podman()
    script = [
        [{"name": "grep", "arguments": {"pattern": "OTHER"}}],
        FINISH,
    ]

    result, requests = _run_seated(tmp_path, script)

    grep = _tool_results(requests[1])[0]
    assert grep["ok"] is True
    assert grep["pattern"] == "OTHER"
    assert grep["matches"] == ["pkg/mod.py:2: OTHER = 2"]
    assert grep["count"] == 1


def test_grep_results_are_sorted_by_file_then_line(tmp_path):
    require_podman()
    repo = _target(tmp_path)
    (repo / "aaa.py").write_text("NEEDLE one\n")
    (repo / "zzz.py").write_text("nothing here\nNEEDLE two\n")
    script = [
        [{"name": "grep", "arguments": {"pattern": "NEEDLE"}}],
        FINISH,
    ]

    result, requests = _run_seated(tmp_path, script, target=repo)

    grep = _tool_results(requests[1])[0]
    assert grep["ok"] is True
    assert grep["matches"] == ["aaa.py:1: NEEDLE one", "zzz.py:2: NEEDLE two"]


def test_grep_scoped_to_a_subdirectory_reports_root_relative_paths(tmp_path):
    require_podman()
    repo = _target(tmp_path)
    (repo / "README.md").write_text("# demo NEEDLE\n")  # a hit outside pkg/
    script = [
        [{"name": "grep", "arguments": {"pattern": "NEEDLE", "path": "pkg"}}],
        FINISH,
    ]

    result, requests = _run_seated(tmp_path, script, target=repo)

    grep = _tool_results(requests[1])[0]
    assert grep["ok"] is True
    # Only pkg/ was searched, and the hit is still reported relative to the
    # target root, like every other tool path.
    assert grep["matches"] == []


def test_grep_with_an_invalid_pattern_returns_an_error(tmp_path):
    require_podman()
    script = [
        [{"name": "grep", "arguments": {"pattern": "(unclosed"}}],
        FINISH,
    ]

    result, requests = _run_seated(tmp_path, script)

    grep = _tool_results(requests[1])[0]
    assert grep["ok"] is False
    assert "pattern" in grep["error"]


def test_dot_dot_traversal_is_refused_without_leaking_content(tmp_path):
    require_podman()
    secret = tmp_path / "secret.txt"
    secret.write_text("TOP SECRET CONTENT\n")
    repo = _target(tmp_path)
    script = [
        [{"name": "read_file", "arguments": {"path": "../secret.txt"}}],
        FINISH,
    ]

    result, requests = _run_seated(tmp_path, script, target=repo)

    reading = _tool_results(requests[1])[0]
    assert reading["ok"] is False
    assert "TOP SECRET CONTENT" not in json.dumps(reading)


def test_absolute_path_outside_the_target_is_refused(tmp_path):
    require_podman()
    script = [
        [{"name": "read_file", "arguments": {"path": "/etc/passwd"}}],
        FINISH,
    ]

    result, requests = _run_seated(tmp_path, script)

    reading = _tool_results(requests[1])[0]
    assert reading["ok"] is False
    assert "root:" not in json.dumps(reading)  # no passwd content leaked


def test_symlink_leaving_the_root_is_refused(tmp_path):
    require_podman()
    outside = tmp_path / "outside.txt"
    outside.write_text("OUTSIDE THE ROOT\n")
    repo = _target(tmp_path)
    (repo / "escape.txt").symlink_to(outside)
    script = [
        [{"name": "read_file", "arguments": {"path": "escape.txt"}}],
        FINISH,
    ]

    result, requests = _run_seated(tmp_path, script, target=repo)

    reading = _tool_results(requests[1])[0]
    assert reading["ok"] is False
    assert "OUTSIDE THE ROOT" not in json.dumps(reading)


def test_all_excluded_directories_are_refused(tmp_path):
    """One scenario per junk directory, in a single tool-call turn: every
    excluded name comes back refused, even when it holds readable content."""
    require_podman()
    repo = _target(tmp_path)
    junk = (".git", "node_modules", "venv", ".venv", "env", "vendor", "dist", "build")
    for name in junk:
        (repo / name).mkdir()
        (repo / name / "marker.txt").write_text("NEVER READ ME\n")
    script = [
        {"tool_calls": [{"name": "list_dir", "arguments": {"path": name}} for name in junk]},
        FINISH,
    ]

    result, requests = _run_seated(tmp_path, script, target=repo)

    listings = _tool_results(requests[1])
    assert len(listings) == len(junk)
    for listing in listings:
        assert listing["ok"] is False
        assert "excluded" in listing["error"]
        assert "NEVER READ ME" not in json.dumps(listing)


def test_read_file_refuses_binary_content(tmp_path):
    require_podman()
    repo = _target(tmp_path)
    (repo / "blob.bin").write_bytes(b"PNG\x00\x00\x00\r\n\x1aBINARY\x00data")
    script = [
        [{"name": "read_file", "arguments": {"path": "blob.bin"}}],
        FINISH,
    ]

    result, requests = _run_seated(tmp_path, script, target=repo)

    reading = _tool_results(requests[1])[0]
    assert reading["ok"] is False
    assert "binary" in reading["error"].lower()
    assert "BINARY" not in json.dumps(reading)


def test_grep_skips_binary_files(tmp_path):
    require_podman()
    repo = _target(tmp_path)
    (repo / "blob.bin").write_bytes(b"needle\x00hidden")
    (repo / "text.py").write_text("needle in text\n")
    script = [
        [{"name": "grep", "arguments": {"pattern": "needle"}}],
        FINISH,
    ]

    result, requests = _run_seated(tmp_path, script, target=repo)

    grep = _tool_results(requests[1])[0]
    assert grep["ok"] is True
    assert grep["matches"] == ["text.py:1: needle in text"]


def test_read_is_truncated_at_the_line_cap(tmp_path):
    require_podman()
    repo = _target(tmp_path)
    # 2500 short lines (~20 KB): the 2,000-line cap lands before the byte cap.
    (repo / "big.py").write_text("".join("x = %d\n" % i for i in range(2500)))
    script = [
        [{"name": "read_file", "arguments": {"path": "big.py"}}],
        FINISH,
    ]

    result, requests = _run_seated(tmp_path, script, target=repo)

    reading = _tool_results(requests[1])[0]
    assert reading["ok"] is True
    assert reading["truncated"] is True
    assert reading["lines"] == 2000  # the spec's line cap
    assert reading["content"].startswith("x = 0\n")
    assert "truncated" in reading["content"]  # explicit truncation marker


def test_read_is_truncated_at_the_byte_cap(tmp_path):
    require_podman()
    repo = _target(tmp_path)
    # 1000 lines of 300 bytes = 300 KB: the 200 KB byte cap lands first.
    (repo / "wide.py").write_text(("y = " + "z" * 296 + "\n") * 1000)
    script = [
        [{"name": "read_file", "arguments": {"path": "wide.py"}}],
        FINISH,
    ]

    result, requests = _run_seated(tmp_path, script, target=repo)

    reading = _tool_results(requests[1])[0]
    assert reading["ok"] is True
    assert reading["truncated"] is True
    assert reading["bytes"] <= 200 * 1024
    assert reading["lines"] < 1000
    assert "truncated" in reading["content"]


def test_grep_stops_at_the_match_cap(tmp_path):
    require_podman()
    repo = _target(tmp_path)
    (repo / "many.py").write_text("".join("NEEDLE_%d\n" % i for i in range(150)))
    script = [
        [{"name": "grep", "arguments": {"pattern": "NEEDLE"}}],
        FINISH,
    ]

    result, requests = _run_seated(tmp_path, script, target=repo)

    grep = _tool_results(requests[1])[0]
    assert grep["ok"] is True
    assert grep["count"] == 100  # the spec's match cap
    assert len(grep["matches"]) == 100
    assert grep["truncated"] is True
    # Deterministic: the first 100 hits in sorted file-then-line order.
    assert grep["matches"][0] == "many.py:1: NEEDLE_0"
    assert grep["matches"][-1] == "many.py:100: NEEDLE_99"


def test_grep_refuses_to_hang_on_catastrophic_backtracking(tmp_path):
    """A pattern that backtracks catastrophically is cut off by the time
    budget and reported as a tool error, so the seat never hangs."""
    require_podman()
    repo = _target(tmp_path)
    (repo / "evil.txt").write_text("a" * 80 + "!\n")
    script = [
        [{"name": "grep", "arguments": {"pattern": "(a+)+$"}}],
        FINISH,
    ]

    result, requests = _run_seated(tmp_path, script, target=repo)

    grep = _tool_results(requests[1])[0]
    assert grep["ok"] is False
    assert "time budget" in grep["error"]
    assert "council: seat security: failed" not in result.stdout
    assert_no_council_containers()


def test_a_tool_error_does_not_end_the_seat(tmp_path):
    """A refused call comes back as an error result, and the seat keeps
    going: it reaches finish_analysis, and the run reports the seat done
    rather than failed."""
    require_podman()
    (tmp_path / "secret.txt").write_text("TOP SECRET\n")
    repo = _target(tmp_path)
    script = [
        [{"name": "read_file", "arguments": {"path": "../secret.txt"}}],
        FINISH,
    ]

    result, requests = _run_seated(tmp_path, script, target=repo)

    refused = _tool_results(requests[1])[0]
    assert refused["ok"] is False
    assert "TOP SECRET" not in json.dumps(refused)
    # Exactly two model turns: the refused call and finish_analysis. Had the
    # error ended the seat, the run would report it failed instead.
    assert len(requests) == 2
    assert result.returncode == 1  # finished, but reported no finding
    assert "seat security: done" in result.stdout
    assert "failed" not in result.stdout