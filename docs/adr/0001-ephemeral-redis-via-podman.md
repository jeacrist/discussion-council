# Self-provided ephemeral Redis via podman

The host has no `redis-server`, Redis is a co-primary learning goal, and the
tool must run as a single command with no prerequisites. So `council.py` starts
its own `docker.io/library/redis:7-alpine` container: `--rm`, a
`council-redis-<run_id>` name, a `council=1` label, an ephemeral host port bound
to `127.0.0.1`, and no volume or persistence. Readiness is polled with a
`redis-py` `PING`; teardown and `SIGINT`/`SIGTERM` handlers call `podman rm -f`.
A 1-hour TTL, refreshed on every write, is the crash net that keeps a dead
run's keys inspectable.

Considered: requiring a host `redis-server` (not installed, adds a prerequisite
and breaks the one-command promise), `docker-compose` (a second file owning a
lifecycle the script is supposed to own), an in-process fake (defeats the
learning goal), and a host temp data dir (unnecessary once `--rm` and no
persistence are in place).

Consequences: all live inspection goes through `podman exec <container>
redis-cli` or `redis-py`, since `redis-cli` is not on the host; a hard kill can
leave an orphaned container, which is reaped by hand rather than automatically;
state intentionally does not survive a run.