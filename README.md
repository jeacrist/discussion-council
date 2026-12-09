# council

`council.py <repo-path>` reviews a target repository from parallel specialist
seats. See `IDEA.md` for the full blueprint and `.scratch/council-mvp/spec.md`
for the MVP specification.

## Current state

Ticket 03 (read tools): seats can inspect the target with `list_dir`,
`read_file`, and `grep` alongside `report_finding` and `finish_analysis`.
Read paths are resolved against the target's realpath; escapes, junk
directories, and binary files are refused, and oversized results are
truncated. Ticket 02's full one-seat pipeline still runs: after validation
passes, the run bootstraps an ephemeral Redis via podman, builds the
deterministic target brief, runs each seat's model loop (native tool
calling), renders the findings and reasoning log, and teardown removes the
container. Seats run one at a time; parallel seats and the tool-call
budget/failure policy arrive in later tickets. A provisional 50-turn safety
bound fails a seat that never terminates; ticket 04 replaces it with the
real budget.

## Usage

```
council.py <repo-path> [--seats NAME[,...]] [--turn-cap N] [--redis-ttl S]
               [--output-dir DIR]
```

- `<repo-path>`: directory to review (required).
- `--seats`: comma-separated specialist names; default `security,architecture,performance`.
  Seats resolve from `skills/<name>.md`; an unknown name is refused.
- `--turn-cap`: maximum tool calls per seat (default 15; not yet enforced —
  the budget lands in a later ticket).
- `--redis-ttl`: Redis key TTL in seconds (default 3600).
- `--output-dir`: run output directory (default `runs`).

## Model configuration

| Variable | Meaning |
| --- | --- |
| `COUNCIL_MODEL_URL` | OpenAI-compatible endpoint URL |
| `COUNCIL_MODEL` | model name to review with |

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
- `1` — the run completed but degraded: a seat failed mid-run (for example an
  HTTP error from the model) or no findings were reported at all.
- `2` — the run could not start: bad target, unknown seat, missing model
  configuration, an unreachable model endpoint, or Redis bootstrap failure.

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