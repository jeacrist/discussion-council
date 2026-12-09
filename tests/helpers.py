"""Shared harness for the agreed test seam: council.py run as a subprocess.

Later tickets reuse ``run_council`` and the container assertions here; the
only collaborator they replace is the model server (not needed until the run
pipeline exists).
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
COUNCIL = REPO_ROOT / "council.py"

# Test values for the model endpoint. No test here reaches a real model; the
# stub server that replaces it arrives with the run pipeline.
MODEL_ENV = {
    "COUNCIL_MODEL_URL": "http://127.0.0.1:1/v1",
    "COUNCIL_MODEL": "council-test-model",
}


def run_council(args, extra_env=None, timeout=60):
    """Run council.py as a subprocess and return the CompletedProcess.

    The environment always starts from a copy of the host environment with the
    model variables removed, so a test controls exactly whether they are set;
    ``extra_env`` then adds or overrides individual variables.
    """
    env = dict(os.environ)
    env.pop("COUNCIL_MODEL_URL", None)
    env.pop("COUNCIL_MODEL", None)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [sys.executable, str(COUNCIL), *[str(a) for a in args]],
        capture_output=True,
        text=True,
        timeout=timeout,
        env=env,
        cwd=REPO_ROOT,
    )


def council_containers():
    """Names of containers matching ``council-redis-*``, or None if podman
    is unavailable or the query fails (caller should skip)."""
    try:
        proc = subprocess.run(
            [
                "podman", "ps", "-a",
                "--filter", "name=council-redis",
                "--format", "{{.Names}}",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    return [name for name in proc.stdout.split() if name.startswith("council-redis-")]


def require_podman():
    """Skip the test unless podman is available. Run lifecycle tests need a
    real container runtime; the suite stays runnable without one by skipping
    them (documented requirement)."""
    if shutil.which("podman") is None:
        pytest.skip("podman unavailable; this test needs a real Redis container")


def assert_no_council_containers():
    """Fail if any ``council-redis-*`` container exists; skip when podman is
    unavailable so the suite stays runnable on machines without it."""
    names = council_containers()
    if names is None:
        pytest.skip("podman unavailable; cannot verify container cleanup")
    assert names == [], f"a refused run left containers behind: {names}"