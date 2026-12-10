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


def test_hset_and_rpush_also_refresh_ttl(store):
    """The rule is every write: the seat status hash and the findings list
    reset their key's countdown just like a plain set does."""
    state = store.make(ttl=4)
    state.hset("status:security", {"status": "running"})
    time.sleep(1.5)
    h_mid = store.client.ttl(state.key("status:security"))
    state.hset("status:security", {"status": "done"})
    h_after = store.client.ttl(state.key("status:security"))

    assert 0 < h_mid < 4
    assert h_after > h_mid

    state.rpush("findings:security", "{}")
    time.sleep(1.5)
    r_mid = store.client.ttl(state.key("findings:security"))
    state.rpush("findings:security", "{}")
    r_after = store.client.ttl(state.key("findings:security"))

    assert 0 < r_mid < 4
    assert r_after > r_mid


def test_default_ttl_is_one_hour(store):
    """The state store's own default is the run's documented crash net: one
    hour. ``--redis-ttl`` reaches this constructor unchanged."""
    state = council.RedisState(store.client, store.run_id)  # no ttl: default
    state.set("ttl_default", "value")

    ttl = store.client.ttl(state.key("ttl_default"))

    assert council.DEFAULT_REDIS_TTL == 3600
    assert 3590 <= ttl <= 3600


def test_ttl_argument_overrides_the_default(store):
    state = council.RedisState(store.client, store.run_id, ttl=45)
    state.set("ttl_override", "value")

    ttl = store.client.ttl(state.key("ttl_override"))

    assert 0 < ttl <= 45


def test_publish_delivers_json_events_on_the_run_channel(store):
    """Phase and seat events arrive as small JSON messages on
    ``council:<run_id>:events`` — a pub/sub channel, not a key."""
    state = store.make()
    channel = state.prefix + "events"
    subscriber = store.client.pubsub()
    subscriber.subscribe(channel)
    # Wait until the subscription is registered server-side.
    while True:
        message = subscriber.get_message(timeout=1)
        assert message is not None, "the subscription was never confirmed"
        if message.get("type") == "subscribe":
            break

    state.publish("phase", phase="analyze")
    state.publish("seat", seat="security", status="running", tool_calls=0)

    payloads = []
    deadline = time.monotonic() + 5
    while len(payloads) < 2 and time.monotonic() < deadline:
        message = subscriber.get_message(timeout=1)
        if message is None or message.get("type") != "message":
            continue
        payloads.append(json.loads(message["data"]))
    subscriber.close()

    assert {"event": "phase", "phase": "analyze"} in payloads
    assert (
        {"event": "seat", "seat": "security", "status": "running", "tool_calls": 0}
        in payloads
    )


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