"""Run lifecycle tests at the CLI seam, against a real ephemeral Redis.

The scripted model stub joins these when the seat loop lands; until then the
skeleton run completes without seats and exits 1 (no findings).
"""

import re

import council
from helpers import (
    MODEL_ENV,
    assert_no_council_containers,
    require_podman,
    run_council,
)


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
            entries[rel] = (path.stat().st_size, path.stat().st_mtime_ns)
        else:
            entries[rel + "/"] = None
    return entries


def _run_id_from(result):
    lines = [l for l in result.stdout.splitlines() if l.startswith("council: run ")]
    assert len(lines) == 1, result.stdout
    return lines[0].split()[2]


def test_make_run_id_matches_schema():
    run_id = council.make_run_id()

    assert re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{6}", run_id), run_id


def test_skeleton_run_exits_1_with_summary_and_no_containers(tmp_path):
    require_podman()
    target = _target(tmp_path)
    out = tmp_path / "out"

    result = run_council(
        [str(target), "--seats", "security", "--output-dir", str(out)],
        extra_env=MODEL_ENV,
        timeout=120,
    )

    assert result.returncode == 1
    run_id = _run_id_from(result)
    assert "council: target %s" % target in result.stdout
    assert "council: duration " in result.stdout
    assert "council: seats: none ran" in result.stdout
    assert "council: artifacts %s" % (out / run_id) in result.stdout
    assert "council: redis container council-redis-%s removed" % run_id in result.stdout
    assert (out / run_id).is_dir()
    assert_no_council_containers()


def test_run_leaves_target_untouched(tmp_path):
    require_podman()
    target = _target(tmp_path)
    before = _snapshot(target)

    result = run_council(
        [str(target), "--output-dir", str(tmp_path / "out")],
        extra_env=MODEL_ENV,
        timeout=120,
    )

    assert result.returncode == 1
    assert _snapshot(target) == before
    assert_no_council_containers()