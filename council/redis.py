"""Ephemeral Redis lifecycle: podman bootstrap, RedisState, run id, TTL."""

import json
import secrets
import subprocess
import time

import redis

DEFAULT_REDIS_TTL = 3600

# Ephemeral Redis lifecycle (ADR 0001): one --rm container per run on a
# random loopback host port, no volume, labeled so runs are findable.
REDIS_IMAGE = "docker.io/library/redis:7-alpine"
REDIS_STARTUP_TIMEOUT = 30  # seconds of PING retries before giving up


class BootstrapError(RuntimeError):
    """Redis could not be started, so the run cannot proceed (exit 2)."""


def make_run_id():
    """A run id: ``YYYYMMDD-HHMMSS-<6 hex>``, used for keys and the container."""
    return time.strftime("%Y%m%d-%H%M%S") + "-" + secrets.token_hex(3)


def _stderr_first_line(text):
    text = (text or "").strip()
    return text.splitlines()[0] if text else "no error output"


def start_redis(run_id):
    """Start the run's ephemeral Redis container; return ``(client, name)``.

    Per ADR 0001: ``--rm``, a random loopback host port (discovered from
    podman, never assumed), no volume, labeled ``council=1``. The image
    declares ``VOLUME /data``, so ``/data`` is backed by a tmpfs mount:
    podman then creates no anonymous volume for the run to leak (ticket
    07), and Redis state stays in memory, gone with the container.
    Readiness is redis-py ``PING`` retries against that port. On any failure
    the container is stopped and a :class:`BootstrapError` is raised.
    """
    name = "council-redis-%s" % run_id
    try:
        proc = subprocess.run(
            [
                "podman", "run", "-d", "--rm",
                "--name", name,
                "--label", "council=1",
                "-p", "127.0.0.1::6379",
                "--tmpfs", "/data",
                REDIS_IMAGE,
            ],
            capture_output=True, text=True, timeout=120,
        )
    except FileNotFoundError:
        raise BootstrapError(
            "podman not found: council needs podman to run its ephemeral Redis"
        )
    except subprocess.TimeoutExpired:
        raise BootstrapError("timed out starting the Redis container")
    if proc.returncode != 0:
        raise BootstrapError(
            "could not start the Redis container: %s" % _stderr_first_line(proc.stderr)
        )

    try:
        port = _discover_redis_port(name)
        if port is None:
            raise BootstrapError("could not discover the Redis host port")
        client = redis.Redis(host="127.0.0.1", port=port, decode_responses=True)
        deadline = time.monotonic() + REDIS_STARTUP_TIMEOUT
        while True:
            try:
                client.ping()
                return client, name
            except redis.exceptions.RedisError:
                if time.monotonic() >= deadline:
                    raise BootstrapError(
                        "Redis container did not become ready within %d seconds"
                        % REDIS_STARTUP_TIMEOUT
                    )
                time.sleep(0.25)
    except BaseException:
        # Anything between container start and readiness (including a signal)
        # leaves a live container behind; remove it before propagating.
        stop_redis(name)
        raise


def _discover_redis_port(name):
    """The host port podman mapped to the container's 6379, or None."""
    try:
        proc = subprocess.run(
            ["podman", "port", name, "6379/tcp"],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    for line in proc.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            return int(line.rsplit(":", 1)[1])
        except (IndexError, ValueError):
            continue
    return None


def stop_redis(name):
    """Best-effort forced removal of the run's container; True on success."""
    try:
        proc = subprocess.run(
            ["podman", "rm", "--force", name],
            capture_output=True, text=True, timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0


class RedisState:
    """All Redis state for one run, under the ``council:<run_id>:`` prefix.

    Every write refreshes the key's TTL (the crash net from ADR 0001); a ttl
    of 0 disables expiry. ``publish`` announces phase and seat events on the
    run's pub/sub channel, which has no TTL. ``delete_all`` removes the run's
    keys during teardown; the container stops right after.
    """

    def __init__(self, client, run_id, ttl=DEFAULT_REDIS_TTL):
        self.client = client
        self.run_id = run_id
        self.prefix = "council:%s:" % run_id
        self.ttl = ttl

    def key(self, field):
        return self.prefix + field

    def _touch(self, key):
        if self.ttl > 0:
            self.client.expire(key, self.ttl)

    def set(self, field, value):
        self.client.set(self.key(field), value)
        self._touch(self.key(field))

    def get(self, field):
        return self.client.get(self.key(field))

    def hset(self, field, mapping):
        self.client.hset(self.key(field), mapping=mapping)
        self._touch(self.key(field))

    def hgetall(self, field):
        return self.client.hgetall(self.key(field))

    def rpush(self, field, value):
        self.client.rpush(self.key(field), value)
        self._touch(self.key(field))

    def lrange(self, field):
        return self.client.lrange(self.key(field), 0, -1)

    def publish(self, event, **payload):
        """Publish one JSON event on the run's event channel.

        The channel (``council:<run_id>:events``) is Redis pub/sub: no key,
        no TTL, nothing to clean up. Events are observability, not state —
        payloads stay small (kind, phase or seat, status, tool calls, error)
        and never carry file contents or reasoning — and a delivery failure
        is swallowed so a broken channel can never fail a seat.
        """
        message = {"event": event}
        message.update(payload)
        try:
            self.client.publish(self.prefix + "events", json.dumps(message))
        except redis.exceptions.RedisError:
            pass

    def delete_all(self):
        for key in self.client.scan_iter(match=self.prefix + "*"):
            self.client.delete(key)
