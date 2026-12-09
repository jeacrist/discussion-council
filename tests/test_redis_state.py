"""State-store tests against a throwaway podman Redis.

This is the agreed exception to the single CLI seam: teardown key deletion
can only be proven while Redis is still reachable (after a run exits, the
container — and its data — is gone), so these tests exercise ``RedisState``
directly against a real container. No mocks, no fake Redis.
"""

import json
import shutil
import time
import types

import pytest

import council


@pytest.fixture
def store():
    """A real ephemeral Redis plus a state factory, torn down afterwards."""
    if shutil.which("podman") is None:
        pytest.skip("podman unavailable; state-store tests need a real Redis")
    run_id = council.make_run_id()
    client, name = council.start_redis(run_id)
    try:
        yield types.SimpleNamespace(
            client=client,
            run_id=run_id,
            make=lambda ttl=120: council.RedisState(client, run_id, ttl=ttl),
        )
    finally:
        council.RedisState(client, run_id).delete_all()
        client.close()
        council.stop_redis(name)


def test_set_get_roundtrip(store):
    state = store.make()
    state.set("phase", "bootstrap")

    assert state.get("phase") == "bootstrap"


def test_keys_live_under_the_run_prefix(store):
    state = store.make()
    state.set("phase", "analyze")

    assert store.client.get("council:%s:phase" % state.run_id) == "analyze"


def test_seat_status_hash_roundtrip(store):
    state = store.make()
    fields = {
        "status": "done",
        "started_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:05Z",
        "error": "",
    }
    state.hset("status:security", fields)

    assert state.hgetall("status:security") == fields


def test_findings_append_in_order(store):
    state = store.make()
    state.rpush("findings:security", json.dumps({"severity": "low", "file": "a.py"}))
    state.rpush("findings:security", json.dumps({"severity": "high", "file": "b.py"}))

    records = [json.loads(raw) for raw in state.lrange("findings:security")]
    assert records == [
        {"severity": "low", "file": "a.py"},
        {"severity": "high", "file": "b.py"},
    ]


def test_write_refreshes_ttl(store):
    state = store.make(ttl=5)
    state.set("phase", "bootstrap")
    first = store.client.ttl(state.key("phase"))

    time.sleep(2.2)
    mid = store.client.ttl(state.key("phase"))
    state.set("phase", "brief")  # the rewrite must reset the countdown
    second = store.client.ttl(state.key("phase"))

    assert mid < first
    assert second > mid


def test_delete_all_removes_only_this_runs_keys(store):
    state = store.make()
    other = council.RedisState(store.client, "other-run-id", ttl=120)
    state.set("phase", "analyze")
    state.rpush("findings:security", "{}")
    other.set("phase", "analyze")

    state.delete_all()

    assert state.get("phase") is None
    assert state.lrange("findings:security") == []
    assert other.get("phase") == "analyze"