# AGENTS.md — VeriTwin Engineering Guidelines

## Verification Commands

Run all four checks before every commit and ensure 100% pass:

```bash
uv run ruff check .
uv run ruff format --check .
uv run pyright
uv run pytest
```

## Architecture & Plugin Isolation

- Every SaaS twin lives in `src/veritwin/twins/<service>/` and implements `BaseTwin` from `veritwin.core.contracts`.
- **Strict plugin isolation:** Modules under `src/veritwin/twins/<service>/` MUST NEVER import from any other sibling twin under `src/veritwin/twins/<other_service>/`.
- Shared contracts, snapshotting, diffing, and registries belong under `src/veritwin/core/`.
- Every twin plugin must own prefixed SQLite tables and pass `src/veritwin/twins/_conformance/suite.py`.
- Internal VeriTwin SQLite tables use the `_vt_` prefix and are excluded from state diffs.

## Code Quality Rules

- Target Python 3.12+ with `from __future__ import annotations` and full type annotations on all functions, methods, and public attributes.
- Keep modules concise, focused, and cohesive; prefer small pure helpers over monolithic functions.
- **Zero stubs or placeholders:** Do not commit `TODO`, `FIXME`, `NotImplementedError` placeholders, or empty `pass` bodies.
- Validate inputs and handle edge cases explicitly (composite primary keys, foreign key constraints, SQLite WAL mode, deterministic ordering).
- Maintain existing comments and docstrings unless code behavior changes.

## Git & Testing Hygiene

- Keep commits atomic, focused on a single logical change, and written in Conventional Commits format.
- Add unit tests under `tests/unit/` (and conformance tests under `tests/conformance/`) for every new contract or behavior.
- Every commit must leave lint, formatting, static type checking, and tests completely green.
