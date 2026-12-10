# Council — a self-contained multi-agent codebase review board

> Status: conception settled (2026-12-09, by interview); MVP implemented through
> ticket 05. Vocabulary lives in `GLOSSARY.md`; the load-bearing decisions in
> `docs/adr/0001`–`0003`. This file is the blueprint; ADR-0003 records that the
> one-script deliverable is a package behind an unchanged `council.py` entrypoint.

## One-line pitch

Run one script; it serves its own mini Redis, spins up specialist seats that
review a codebase in parallel and report structured findings, then tears
everything down. No external agent frameworks.

## Why this project

- I will need Redis in the near future but have zero experience with it.
  This makes Redis load-bearing instead of decorative: every concept I need
  to learn (lists, pub/sub, keys+TTL) gets a real consumer.
- I already run a local model (Qwen4-35B-A3B, OpenAI-compatible API at
  http://127.0.0.1:18082), so parallel agents cost nothing but time.
- The "agents" are small enough that I understand every part of them —
  no T3, no LangChain, no mystery abstractions.
- Specialist files make the panel extensible: add a file, get a new seat.

## The lifecycle (one script, one process)

    python council.py <repo-path>

1. **bootstrap**
   - Start `docker.io/library/redis:7-alpine` in a `--rm` podman container:
     `council-redis-<run_id>` name, `council=1` label, ephemeral host port bound
     to `127.0.0.1`, no volume, no persistence.
   - Poll readiness with a `redis-py` `PING` (there is no host `redis-cli`).
   - Register `SIGINT`/`SIGTERM` handlers; teardown is `podman rm -f`.
   - See `docs/adr/0001-ephemeral-redis-via-podman.md`.
2. **brief**
   - Orchestrator builds a deterministic brief from the target repo: depth-3
     tree (directories summarized), language histogram with line counts, the
     ~20 largest text files, README head (~80 lines), totals, and the size-cap
     check. Capped at ~4,000 tokens. No git metadata.
   - Refuse targets above roughly 1,000 text files or 50,000 lines.
3. **analyze** (parallel)
   - N seats run concurrently as asyncio tasks; each loads its specialist file
     plus the brief and gets three tools scoped to the target: `list_dir`,
     `read_file`, `grep`.
   - Every tool returns a JSON result (`ok` or `error`) and never raises.
   - Each call counts against a 15-tool-call budget; on exhaustion the seat gets
     one forced-finish turn, then is recorded as failed. A global wall-clock
     kill switch bounds the whole run.
   - Seats report incrementally via `report_finding`; only `finish_analysis` (or
     the cap) ends a seat. Findings go to a Redis list as JSON records.
   - A failing seat is recorded with a reason and the others continue; no
     retries in the MVP.
4. **debate** — deferred (`docs/adr/0002-seats-are-independent.md`).
5. **synthesize** — deferred; `REPORT.md` arrives with it.
6. **teardown**
   - Render `runs/<run_id>/findings/<seat>.md` (severity, then `path:line`).
   - Delete the run's keys, remove the container, print the summary.

## What a run leaves behind

- `runs/<run_id>/findings/<seat>.md` — one file per seat, plus each seat's
  `reasoning_content` log under `runs/<run_id>/`.
- A stdout summary: run id, target, duration, one line per seat (status, tool
  calls, findings by severity), artifact paths, confirmation the container is
  gone.
- Nothing in Redis on success; on a crash, keys stay inspectable until TTL.

Exit codes: `0` every seat finished with at least one finding; `1` the run
completed but degraded (a seat failed or returned nothing); `2` could not run
(bad target, no podman, model unreachable).

## CLI and configuration

    python council.py <repo-path> [--seats ...] [--turn-cap N] [--redis-ttl S] [--output-dir DIR]

Flags shape one run (default output dir `runs/`); the model endpoint and the
run's wall-clock budget are host configuration, read from `COUNCIL_MODEL_URL`,
`COUNCIL_MODEL`, and `COUNCIL_WALL_CLOCK_SECONDS` (default 600) rather than
passed per run.

## State machine lives in Redis

All keys under `council:<run_id>:` where `run_id` is
`YYYYMMDD-HHMMSS-<6 hex>`:

| Key                | Type   | Contents                                             |
|--------------------|--------|------------------------------------------------------|
| `phase`            | string | current phase                                        |
| `brief`            | string | the shared brief                                     |
| `status:<seat>`    | hash   | status, tool_calls, started_at, updated_at, error     |
| `findings:<seat>`  | list   | JSON finding records, appended as they are reported  |

Event channel: `council:<run_id>:events` (phase transitions, seat status
changes), consumed with `podman exec <container> redis-cli SUBSCRIBE`.

Every write refreshes a 1-hour TTL on the key it touches, so a crashed run is
diagnosable and then disappears. Successful teardown deletes the keys outright;
TTL is the crash net, not the normal path.

## Findings

A finding is one actionable claim about the target code, backed by file-and-line
evidence. Fields: `seat`, `severity`, `file`, `line`, `title`, `evidence`,
`recommendation`.

Severity is three levels: **high** (correctness or security bug, data loss),
**medium** (real defect or risk), **low** (clarity, maintainability, polish).

## Seats and specialist files

`skills/*.md` is the catalog: one file per specialty, holding the role prompt
and methodology. (Distinct from the vendored tooling in `.agents/skills/`.)
Loading a specialist into a run creates a **seat**. Seats are named explicitly
per run — `--seats security,architecture,performance` by default; no automatic
selection in the MVP. `dependencies.md` remains the planned fourth seat.

Vocabulary is fixed in `GLOSSARY.md`: specialist = the file, seat = the loaded
instance, agent = the LLM-driven executor behind one seat. "Analyst" is retired.

## Agent loop

- System prompt = specialist file + brief + tool schemas + output rules.
- `temperature: 0`, explicit `max_tokens`; `finish_reason: length` is recorded
  as a turn failure, never parsed as a result.
- `reasoning_content` is never sent back in the message history, but is logged
  per seat for debugging.
- Native OpenAI tool calling is used; no parsing of tool calls out of prose.

## Redis usage map (what I will actually learn)

| Primitive        | Where it is used                             |
|------------------|----------------------------------------------|
| lists            | findings queues; later, critique queues      |
| keys + TTL       | agent status, phase state, run heartbeat     |
| hashes           | per-seat status                              |
| pub/sub          | `events` channel, watched via `redis-cli`    |
| `--rm` container | lifecycle: Redis born with the run, dies with it |

## MVP scope (first version)

Phases 1, 2, 3, 6 — bootstrap, brief, parallel analyze, teardown. No debate, no
synthesis. Smoke-test on `~/code/caesar-cipher` (199 files, 6,477 lines), then
`~/code/traducao_pathfinder` (61 files, 4,978 lines).

## Later phases (only after the MVP works)

- Debate round (phase 4) via Redis lists, using the same finding schema.
- Synthesis report (phase 5): `REPORT.md` with agreed, disputed, prioritized.
- Live dashboard: a widget consuming the existing events channel.
- `--diff <range>` review mode, alongside the whole-repo snapshot.
- Automatic seat selection from the brief; `--json` output; orphan-container
  reaping after a hard kill.

## Environment facts (verified 2026-12-09)

- Local model: `qwen4-35b-a3b` at `http://127.0.0.1:18082/v1`
  (OpenAI-compatible, live). Native tool calling works; the model returns
  `reasoning_content` even for trivial replies.
- `redis-server` / `redis-cli` are NOT installed on the host; `podman` 6.2.1 is,
  and `docker.io/library/redis:7-alpine` is already pulled locally.
- Test repos: `~/code/caesar-cipher`, `~/code/traducao_pathfinder`.
- Hardware: RTX 4070 Ti SUPER 16GB — one model loaded at a time; parallel seats
  share one server, so they queue, not multiply, GPU load.

## Open questions (build-time, not conception)

1. Specialist content: what each seat's methodology actually says.
2. Is 15 tool calls enough for a sound review?
3. Findings file rendering: exact ordering and whether evidence quotes code.
4. Whether one read-heavy seat should get a larger budget than another.