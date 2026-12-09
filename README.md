# council

`council.py <repo-path>` reviews a target repository from parallel specialist
seats. See `IDEA.md` for the full blueprint and `.scratch/council-mvp/spec.md`
for the MVP specification.

## Current state

Ticket 04 (budgets and honest failure): every seat's model loop is bounded by
the `--turn-cap` tool-call budget — each dispatched tool call counts, and at
exhaustion the seat gets one forced-finish turn offering only
`finish_analysis` — and the whole run by the `COUNCIL_WALL_CLOCK_SECONDS`
wall-clock kill switch. Model errors, ignored forced finishes, and runaway
turns fail a single seat without aborting the run; malformed tool arguments
and truncated turns are recorded as failed turns. Tickets 01–03 still stand:
the front door validates and refuses unusable runs; a valid run bootstraps an
ephemeral Redis via podman, builds the deterministic target brief, runs each
seat's model loop (native tool calling with the read tools), renders the
findings and reasoning log, and teardown removes the container. Seats run one
at a time; parallel seats arrive in ticket 05.

## Usage

```
council.py <repo-path> [--seats NAME[,...]] [--turn-cap N] [--redis-ttl S]
               [--output-dir DIR]
```

- `<repo-path>`: directory to review (required).
- `--seats`: comma-separated specialist names; default `security,architecture,performance`.
  Seats resolve from `skills/<name>.md`; an unknown name is refused.
- `--turn-cap`: per-seat tool-call budget (default 15); non-positive values
  are refused. Every dispatched tool call counts toward it; `finish_analysis`
  never is. See [Budgets and failure](#budgets-and-failure).
- `--redis-ttl`: Redis key TTL in seconds (default 3600).
- `--output-dir`: run output directory (default `runs`).

## Model configuration

| Variable | Meaning |
| --- | --- |
| `COUNCIL_MODEL_URL` | OpenAI-compatible endpoint URL |
| `COUNCIL_MODEL` | model name to review with |
| `COUNCIL_WALL_CLOCK_SECONDS` | wall-clock budget for the whole run, in seconds (default 600; must be positive) |

A missing variable is refused before any side effect, and the endpoint is
preflighted with a `GET /models` before Redis starts: an unreachable endpoint
is exit 2 and leaves no container or run directory. A model that fails later,
mid-run, fails its seat and the run exits 1.

## Seat tools

Each seat's model loop offers five tools via native OpenAI tool calling:

| Tool | Purpose |
| --- | --- |
| `list_dir` | List a directory's entries, sorted by name, with type and file size. |
| `read_file` | Read one text file; oversized reads are truncated with a marker. |
| `grep` | Search a regular expression; hits come back as `path:line: text`. |
| `report_finding` | Record one finding: severity, file, line, title, evidence, recommendation. |
| `finish_analysis` | End the seat; the only normal exit. |

The three read tools are scoped to the target:

- Every path is resolved with `realpath` and must stay inside the target
  root. `..` traversal, absolute paths outside the target, and symlinks
  leaving the root are all refused as error results — no content leaks.
- `.git`, `node_modules`, virtualenvs (`venv`, `.venv`, `env`), `vendor`,
  `dist`, and `build` are refused, and their names are omitted from a
  `list_dir` listing.
- Files containing NUL bytes are refused as binary; `grep` skips them.
- `read_file` is capped at 2,000 lines or 200 KB, and reads at most the cap
  plus one byte; a truncated read carries an explicit truncation marker and
  `"truncated": true`.
- `grep` streams files line by line and stops at 100 matches, reported
  deterministically: paths relative to the target root, sorted by file then
  line. Each pattern gets a 2-second budget; a catastrophic expression
  returns an error result instead of hanging the run.

Every tool answers with a JSON object — `{"ok": true, ...}` or
`{"ok": false, "error": ...}` — and never raises into the loop. A refused
or failed call is an error result the seat receives and can correct; the
seat continues until it calls `finish_analysis`.

## Budgets and failure

Every seat is bounded twice, and the whole run once:

- **Tool-call budget** (`--turn-cap`, default 15): every dispatched tool
  call counts against the seat's cap, including calls with malformed
  arguments or unknown tool names. `finish_analysis` is never blocked by the
  budget — it is the exit. When the cap is reached, the seat's next analysis
  call is refused with a budget-exhausted error result instead of being
  dispatched, and the seat gets exactly one forced-finish turn: a user
  message saying the budget is exhausted, with the tool list reduced to
  `finish_analysis` alone. Answering it ends the seat as done; answering it
  with anything else fails the seat with a clear reason. The seat's summary
  line counts the forced-finish call too, so a budget-exhausted seat reports
  one call more than its cap.
- **Wall-clock kill switch** (`COUNCIL_WALL_CLOCK_SECONDS`, default 600):
  the run's total deadline, checked before every model request and between
  seats, with each request's socket timeout capped by the time remaining. When
  it expires, the current seat is stopped with a wall-clock failure reason,
  the remaining seats are recorded as failed without starting, Redis is torn
  down, and the summary still prints — exit 1. A non-positive, infinite, or
  unparsable value is refused at the front door (exit 2).
- **No retries**: a model HTTP or transport error fails only its seat; the
  run continues with the remaining seats and exits 1. The failed request is
  never retried.

Turns that cannot be used are recorded as failed turns rather than ending
the run: a truncated turn (`finish_reason: "length"`) and a tool call whose
arguments are not a JSON object each count as one failed turn in the seat's
status and, for a seat that still finishes, on its summary line — e.g.
`done 3 tool calls, 1 high / 0 medium / 0 low findings (1 failed turns)`.
The provisional 50-request safety limit remains only as a backstop: with the
budget in place it can fire solely when a seat keeps producing unusable
turns without ever dispatching a tool call.

## Artifacts

Each run writes under `<output-dir>/<run-id>/`:

- `findings/<seat>.md` — the seat's findings, ordered by severity then
  `path:line`; `(no findings)` when the seat reported none.
- `<seat>.reasoning.log` — the model's `reasoning_content`, per turn, when
  the endpoint returns any. Reasoning is logged locally and never sent back
  to the model.

State lives only in the run's Redis keys under `council:<run-id>:`, deleted
during teardown; the Redis container is `--rm` and removed with the run.

## Exit codes

- `0` — every seat finished and at least one finding was reported.
- `1` — the run completed but degraded: a seat failed mid-run (an HTTP error
  from the model, an ignored forced finish, a wall-clock stop, or a safety
  limit) or no findings were reported at all.
- `2` — the run could not start: bad target, unknown seat, missing model
  configuration, an unreachable model endpoint, a non-positive `--turn-cap`
  or `COUNCIL_WALL_CLOCK_SECONDS`, or Redis bootstrap failure.

## Target size caps

A target above **1,000 text files** or **50,000 lines** is refused; the
message states the limit crossed. Counting rules:

- Regular files only; files containing NUL bytes count as binary and are
  skipped.
- These directories are excluded entirely: `.git`, `node_modules`,
  virtualenvs (`venv`, `.venv`, `env`), `vendor`, `dist`, `build`.
- Symlinked files are skipped, so the scan never counts a file outside the
  target.

## Development

```
python3 -m venv .venv
.venv/bin/pip install -r dev-requirements.txt
.venv/bin/python -m pytest
```

Tests run the CLI as a subprocess (the agreed seam) and assert no container
labeled `council=1` is left behind. The container assertions use podman; on a
machine without it they skip rather than fail.