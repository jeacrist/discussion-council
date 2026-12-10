# Council is a package of modules behind an unchanged CLI

`council.py` grew to 1,697 lines holding nine responsibilities — CLI, run
pipeline, seat loop, model client, Redis container and state, brief, read tools,
target filesystem policy, and rendering. The implementation now lives in a
`council/` package with one module per responsibility, while `council.py`
remains a thin shim so the run contract is unchanged: `python council.py
<repo-path>` still works, and `python -m council` works too. The CLI stays the
only behavioural seam; the package is an internal layout choice.

Modules: `cli`, `orchestrator`, `seat`, `model`, `redis`, `brief`, `tools`,
`target`, `render`. Module names use `GLOSSARY.md` vocabulary where a glossary
term exists. No `pyproject.toml` and no install step: the package is imported
from the repo root, exactly as `council.py` was.

## Considered Options

- **One file (the previous decision).** Dropped because navigating one concept
  meant scrolling across the file, and because a 1,700-line file gives operators
  and reviewers no small diff to verify. The modules were already named in the
  spec's *Implementation Decisions*; only their physical home changes.
- **Package only, delete `council.py`, command becomes `python -m council`.**
  Dropped because the run command is a contract: the spec, `README.md`,
  `AGENTS.md`, and the test harness all name `council.py`, and `python
  council.py` is the one-command promise.
- **Flat modules (`council_brief.py`, `council_tools.py`, …).** Dropped because
  it keeps the poor namespace without giving the package an identity.
- **`pyproject.toml` and an installable console script.** Dropped as a separate
  concern: distribution is not in scope for the MVP.

## Consequences

- A package directory `council/` and a module file `council.py` share the name
  `council`. This is legal: `import council` resolves to the package, while
  running the file executes the shim. The shim must import the package, never
  itself.
- `tests/conftest.py` keeps the repo root on `sys.path`; tests that import
  `council` internals keep working through `council/__init__.py` re-exports
  during migration. Those re-exports are temporary and should go once the
  deep-module tests land.
- Extraction is behaviour-preserving and lands as small tickets: each one moves
  one module, keeps the CLI seam untouched, and is accepted only on a green
  suite.