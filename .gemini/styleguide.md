# Code review guidance — virtuoso-bridge-lite

This repository bridges Python/LLM agents to Cadence Virtuoso (via SKILL and a
RAMIC daemon) and standalone Spectre simulation. Review changes against
[AGENTS.md](../AGENTS.md), [CONTEXT.md](../CONTEXT.md), and the accepted ADRs
in `docs/adr/`.

A wrong review comment wastes author time, and a wrong suggestion that gets
applied can corrupt an active Virtuoso cellview or silently produce electrically
wrong simulation results. Follow the hard stops below strictly; do not post a
comment that violates them.

## Hard stops: never suggest these

- **Never suggest Python 3-only syntax in Python 2.7 daemon code.**
  `src/virtuoso_bridge/virtuoso/basic/resources/ramic_bridge_daemon_27.py` and
  shared resource modules executed by Python 2.7 workers (`ramic_deploy.py`,
  `ramic_owner.py`, `ramic_paths.py`, `ramic_registry.py`,
  `ramic_request_recovery.py`) are tested under real Python 2.7 in CI. Do not
  suggest f-strings, `pathlib`, `subprocess.run`, type annotations, or
  zero-argument `super()` there.
- **Respect the Python `>=3.9` client floor.** `pyproject.toml` supports Python
  3.9+ (with `eval-type-backport` for runtime annotations). Do not suggest
  Python 3.10+ syntax (e.g., `match`/`case` or unguarded `X | Y` evaluated at
  runtime) in client code.
- **Never suggest silently swallowing errors or adding silent fallbacks.**
  Do not suggest `try/except: pass`, `.get(key, default)` on required state,
  blind retries of uncertain requests, or tolerant fallbacks that hide a failed
  SKILL evaluation, stale daemon state, or missing callback refresh. Fail loudly
  and preserve request handles/history so uncertain requests can be reconciled.
- **Never suggest weakening safety or authentication guards.**
  Keep daemon authentication and identity checks enabled on shared hosts. Treat
  a shared CIW as user-owned: never suggest auto-dismissing unknown-origin
  dialogs or bypassing opt-in shared-CIW guards.
- **Never suggest breaking the Lite boundary (ADR-0003).**
  Single-host configuration and raw SKILL execution (`VirtuosoClient` /
  `virtuoso-bridge eval|load`) must remain sufficient with no mandatory
  migration, required matrix/profile config, or heavy workflow DSL.

## High-value checks to prioritize

- **Split-host topology boundaries (`CONTEXT.md`).**
  Keep `GUI host`, `Daemon host`, `Deployment host`, `Deployment root`,
  `Project working directory` (`VB_REMOTE_WORK_DIR`), `Spectre host`, and
  `Tunnel endpoint` distinct. Flag code that assumes these roles share one
  machine, one filesystem path, or one working directory.
- **Cellview integrity & PDK/CDF callbacks.**
  Flag schematic/layout/parameter operations that overwrite an existing design
  without explicit authorization, change an open cellview's in-memory mode
  unintentionally, or netlist without check/save and applicable PDK/CDF callback
  refresh.
- **SKILL (`*.il`), shell, and cross-platform SSH correctness.**
  Flag SKILL quoting/escaping bugs, unbalanced forms, unsafe shell interpolation,
  and Windows/Linux SSH transport incompatibilities (`paramiko` and OpenSSH).
- **No proprietary or lab data leaks.**
  Flag committed proprietary PDK files, foundry model paths, credentials, or
  internal lab hostnames in code, docs, examples, or test fixtures.
- **Offline test isolation & CLI entrypoint.**
  Offline tests must not require live SSH, Virtuoso CIW, or X11. CLI subprocess
  tests should invoke the registered `virtuoso-bridge` console entrypoint
  (`virtuoso_bridge.cli:main`), not `python -m virtuoso_bridge.cli`.

## Keep comments grounded and in scope

- Verify paths, options, and SKILL/Python helpers in the repository before
  claiming something does not exist or behaves differently.
- Skip pure formatting nitpicks, speculative abstractions, and unrelated cleanups
  outside the PR diff.
- Do not repeat findings already resolved or answered in earlier review rounds.
