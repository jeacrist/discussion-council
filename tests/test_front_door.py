"""Front-door tests at the agreed seam: council.py as a subprocess.

Every refusal path must exit 2 with a message naming the problem and must
start no Redis container. The valid-input tests show the flip side: once
validation passes, the run pipeline takes over and the seats run — here
against the unreachable test endpoint, so each seat fails and the run exits
1 after tearing down. Stub-driven end-to-end coverage (findings, reasoning,
exit 0) lives in tests/test_run.py; these need podman and skip without it.
"""

from helpers import (
    MODEL_ENV,
    assert_no_council_containers,
    require_podman,
    run_council,
)
from model_stub import ModelStub


def _stub_env(stub):
    return {"COUNCIL_MODEL_URL": stub.base_url, "COUNCIL_MODEL": "council-test-model"}


def test_missing_argument_exits_2_with_specific_message():
    result = run_council([])

    assert result.returncode == 2
    assert "target repository" in result.stderr.lower()
    assert_no_council_containers()


def test_nonexistent_target_exits_2_naming_the_path(tmp_path):
    missing = tmp_path / "no-such-repo"

    result = run_council([missing], extra_env=MODEL_ENV)

    assert result.returncode == 2
    assert str(missing) in result.stderr
    assert "not" in result.stderr.lower() or "exist" in result.stderr.lower()
    assert_no_council_containers()


def test_file_as_target_exits_2(tmp_path):
    target = tmp_path / "not-a-repo.txt"
    target.write_text("hello\n")

    result = run_council([target], extra_env=MODEL_ENV)

    assert result.returncode == 2
    assert "director" in result.stderr.lower() or "not a repo" in result.stderr.lower()
    assert_no_council_containers()


def test_unknown_seat_exits_2_listing_existing_seats(tmp_path, tmp_path_factory):
    target = tmp_path_factory.mktemp("repo")

    result = run_council(
        [target, "--seats", "security,frontend,performance"],
        extra_env=MODEL_ENV,
    )

    assert result.returncode == 2
    assert "frontend" in result.stderr
    for seat in ("security", "architecture", "performance"):
        assert seat in result.stderr
    assert_no_council_containers()


def test_default_seats_pass_validation_and_reach_the_seat_loop(tmp_path):
    require_podman()
    with ModelStub([]) as stub:
        result = run_council([tmp_path], extra_env=_stub_env(stub), timeout=120)

    assert result.returncode == 1
    assert "council: run " in result.stdout
    # All three default seats ran against the stub and failed without
    # finishing — validation let the run through to the model loop.
    for seat in ("security", "architecture", "performance"):
        assert "council: seat %s: failed:" % seat in result.stdout
    assert_no_council_containers()


def test_valid_seat_subset_reaches_the_seat_loop(tmp_path, tmp_path_factory):
    require_podman()
    target = tmp_path_factory.mktemp("repo")

    with ModelStub([]) as stub:
        result = run_council(
            [target, "--seats", "security,performance"],
            extra_env=_stub_env(stub),
            timeout=120,
        )

    assert result.returncode == 1
    assert "council: run " in result.stdout
    assert "council: seat security: failed:" in result.stdout
    assert "council: seat performance: failed:" in result.stdout
    assert "council: seat architecture" not in result.stdout
    assert_no_council_containers()


def test_over_1000_text_files_exits_2_stating_file_limit(tmp_path_factory):
    target = tmp_path_factory.mktemp("repo-many-files")
    for i in range(1001):
        (target / ("mod_%04d.py" % i)).write_text("x = 1\n")

    result = run_council([target], extra_env=MODEL_ENV)

    assert result.returncode == 2
    assert "1000" in result.stderr.replace(",", "")
    assert "file" in result.stderr.lower()
    assert_no_council_containers()


def test_over_50000_lines_exits_2_stating_line_limit(tmp_path_factory):
    target = tmp_path_factory.mktemp("repo-many-lines")
    (target / "huge.py").write_text(
        "\n".join("x = %d" % i for i in range(50001)) + "\n"
    )

    result = run_council([target], extra_env=MODEL_ENV)

    assert result.returncode == 2
    assert "50000" in result.stderr.replace(",", "")
    assert "line" in result.stderr.lower()
    assert_no_council_containers()


def test_excluded_directories_do_not_count_toward_caps(tmp_path):
    require_podman()
    target = tmp_path
    for i in range(900):
        (target / ("mod_%04d.py" % i)).write_text("x = 1\n")
    excluded = target / "node_modules" / "pkg"
    excluded.mkdir(parents=True)
    for i in range(200):
        (excluded / ("dep_%04d.js" % i)).write_text("var x = 1;\n")

    with ModelStub([]) as stub:
        result = run_council([target], extra_env=_stub_env(stub), timeout=120)

    # Validation passed, so the run proceeded: the 200 excluded files did not
    # count toward the 1000-file cap (a miscount would exit 2 instead).
    assert result.returncode == 1
    assert "council: run " in result.stdout
    assert_no_council_containers()


def test_missing_model_url_exits_2_naming_the_variable(tmp_path):
    result = run_council(
        [tmp_path],
        extra_env={"COUNCIL_MODEL": "some-model"},
    )

    assert result.returncode == 2
    assert "COUNCIL_MODEL_URL" in result.stderr
    assert_no_council_containers()


def test_missing_model_name_exits_2_naming_the_variable(tmp_path):
    result = run_council(
        [tmp_path],
        extra_env={"COUNCIL_MODEL_URL": "http://127.0.0.1:1/v1"},
    )

    assert result.returncode == 2
    assert "COUNCIL_MODEL" in result.stderr
    assert "COUNCIL_MODEL_URL" not in result.stderr
    assert_no_council_containers()


def test_symlinked_file_outside_target_does_not_count(tmp_path_factory):
    require_podman()
    target = tmp_path_factory.mktemp("repo-with-link")
    outside = tmp_path_factory.mktemp("outside") / "huge.txt"
    outside.write_text("\n".join("x = %d" % i for i in range(50001)) + "\n")
    (target / "linked.py").symlink_to(outside)

    with ModelStub([]) as stub:
        result = run_council([target], extra_env=_stub_env(stub), timeout=120)

    # The 50001-line file behind the symlink did not count toward the line
    # cap, so validation passed and the run proceeded instead of refusing.
    assert result.returncode == 1
    assert "council: run " in result.stdout
    assert_no_council_containers()


def test_full_cli_contract_is_accepted(tmp_path):
    require_podman()
    target = tmp_path / "repo"
    target.mkdir()
    (target / "README.md").write_text("# demo\n")
    out = tmp_path / "out"

    with ModelStub([]) as stub:
        result = run_council(
            [
                target,
                "--seats", "security",
                "--turn-cap", "7",
                "--redis-ttl", "60",
                "--output-dir", str(out),
            ],
            extra_env=_stub_env(stub),
            timeout=120,
        )

    assert result.returncode == 1
    assert "council: run " in result.stdout
    assert "council: seat security: failed:" in result.stdout
    assert_no_council_containers()