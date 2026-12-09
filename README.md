# council

`council.py <repo-path>` reviews a target repository from parallel specialist
seats. See `IDEA.md` for the full blueprint and `.scratch/council-mvp/spec.md`
for the MVP specification.

## Current state

Only the front door exists (ticket 01): validation that refuses every
unusable run before any side effect. The run pipeline (Redis bootstrap, brief,
model loop, teardown) is not implemented yet; after validation passes, the
command exits 2 with `run pipeline not implemented yet`.

## Usage

```
council.py <repo-path> [--seats NAME[,...]] [--turn-cap N] [--redis-ttl S]
               [--output-dir DIR]
```

- `<repo-path>`: directory to review (required).
- `--seats`: comma-separated specialist names; default `security,architecture,performance`.
  Seats resolve from `skills/<name>.md`; an unknown name is refused.
- `--turn-cap`: maximum tool calls per seat (default 15).
- `--redis-ttl`: Redis key TTL in seconds (default 3600).
- `--output-dir`: run output directory (default `runs`).

## Model configuration

| Variable | Meaning |
| --- | --- |
| `COUNCIL_MODEL_URL` | OpenAI-compatible endpoint URL |
| `COUNCIL_MODEL` | model name to review with |

A missing variable is refused before any side effect.

## Exit codes

- `0` — every seat finished with at least one finding (later tickets).
- `1` — the run completed but degraded (later tickets).
- `2` — the run could not start: bad target, unknown seat, missing model
  configuration, or pipeline not implemented yet.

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

Tests run the CLI as a subprocess (the agreed seam) and assert no
`council-redis-*` container is left behind by a refused run. The container
assertions use podman; on a machine without it they skip rather than fail.