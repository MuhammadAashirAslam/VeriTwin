# Contributing to VeriTwin

Thank you for helping improve VeriTwin! Contributions of new SaaS twins, chaos
rules, scenario packs, inspector UI improvements, docs, and bug fixes are all
welcome.

## Claiming an Issue

Before starting work on an issue, comment `/assign` on its own line to claim it
(you can include a short intro above or below it, just keep `/assign` alone on
its line):

```text
/assign
```

- `/assign` only works on open, unassigned issues (mentions inside `>` quotes or
  fenced code blocks are ignored).
- Each contributor can hold at most **2 open assigned issues** and **2 open pull
  requests** at a time so reviews stay fast and more contributors get a chance to
  participate. Additional `/assign` requests are blocked and extra PRs are closed
  automatically until an active one is finished or unassigned.
- If you can no longer work on an issue, comment `/unassign` on its own line so
  someone else can pick it up.

## Developer Setup

### Prerequisites

- **Python** 3.12+ (3.12 and 3.13 tested in CI)
- **[uv](https://docs.astral.sh/uv/)** for fast Python environment management
- **Node.js** 22+ and **pnpm** 9.15+ (only required when editing `web/`)

### Install Dependencies

```bash
# Clone the repository and sync Python dependencies (including dev tools)
uv sync

# Install Web Inspector dependencies
pnpm --dir web install
```

Verify your environment quickly:

```bash
uv run veritwin version
uv run veritwin demo
```

## Verification Commands

Run these checks before opening a pull request. CI runs the same gates:

```bash
# Python lint, formatting, type-checking, and test suite
uv run ruff check .
uv run ruff format --check .
uv run pyright
uv run pytest

# Snapshot restore latency gate (must keep P95 < 10 ms)
uv run python benchmarks/snapshot_latency.py --assert-p95-ms 10

# Web Inspector typecheck, tests, and production build (if touching web/)
pnpm --dir web exec tsc --noEmit
pnpm --dir web test
pnpm --dir web build
```

You can also run the full test suite with coverage:

```bash
uv run pytest -v --cov=veritwin
```

## Adding a New SaaS Twin

VeriTwin keeps every twin plugin strictly isolated under
`src/veritwin/twins/<service>/` so contributors can build new twins in parallel
without merge conflicts.

### Rules & Isolation Invariants

1. **No cross-twin imports:** A twin inside `src/veritwin/twins/<service>/` must
   never import from any sibling twin package. The conformance suite enforces this
   via AST inspection.
2. **Prefixed table names:** Every SQLite table owned by `<service>` must start
   with `<service>_` (hyphens replaced by underscores). Do not use reserved
   prefixes (`_vt_` or `sqlite_`).
3. **Idempotent DDL:** `schema_sql()` must use `CREATE TABLE IF NOT EXISTS` so
   re-running initialization succeeds cleanly.
4. **Shared state for REST and MCP:** Both `build_router()` and `mcp_tools()` must
   read and write the same SQLite tables using the supplied connection factory.
5. **Namespaced MCP tools:** Every `MCPToolSpec.name` must start with
   `<service>.` or `<service>_`.

### Step-by-Step Guide

1. **Create the plugin package** under `src/veritwin/twins/<service>/`:
   - `__init__.py` — export your twin class and optional `create_twin()` factory.
   - `schema.sql` — idempotent SQLite DDL with foreign keys enabled.
   - `models.py` — Pydantic request/response models matching the real SaaS API.
   - `seeds.py` — realistic default fixture (`get_<service>_seed("default")`).
   - `twin.py` — concrete subclass of `BaseTwin` from `veritwin.core.contracts`.

2. **Implement `BaseTwin`** (`src/veritwin/core/contracts.py`):
   - `meta` property returning `TwinMeta(name, version, mount_prefix, tables, description, tags)`.
   - `schema_sql() -> str` returning idempotent DDL.
   - `seed(conn, fixture) -> None` inserting fixture rows cleanly.
   - `build_router(get_conn) -> APIRouter` exposing wire-faithful REST endpoints.
   - `mcp_tools() -> list[MCPToolSpec]` exposing typed MCP tool handlers.

   External third-party twin packages can also register automatically via the
   `veritwin.twins` `importlib.metadata` entry point group.

3. **Pass the shared conformance suite** (`src/veritwin/twins/_conformance/suite.py`):
   Add a conformance test under `tests/` (for example `tests/unit/test_<service>_conformance.py`):

   ```python
   from veritwin.twins._conformance.suite import assert_twin_conforms
   from veritwin.twins.<service> import <Service>Twin
   from veritwin.twins.<service>.seeds import get_<service>_seed


   def test_<service>_conforms() -> None:
       report = assert_twin_conforms(
           <Service>Twin(),
           fixture=get_<service>_seed("default"),
       )
       assert "plugin_isolation" in report.checks_passed
       assert "seed_integrity" in report.checks_passed
   ```

   `assert_twin_conforms` verifies:
   - `TwinMeta` validity and table prefixing (`metadata`),
   - Idempotent DDL and exact schema-to-metadata table parity (`schema_idempotency`),
   - `PRAGMA foreign_key_check` and `PRAGMA integrity_check` (`seed_integrity`),
   - Non-empty `APIRouter` and valid OpenAPI schema generation (`rest_router`),
   - Valid, uniquely namespaced `MCPToolSpec` definitions (`mcp_tools`),
   - Zero cross-twin imports via AST scan (`plugin_isolation`).

4. **Add integration tests** proving real HTTP/SDK wire behavior and MCP parity
   (see `tests/integration/test_stripe_sdk.py` and
   `tests/integration/test_github_rest.py` for examples).

5. **Run all verification checks** listed above and open a PR using the `new_twin`
   issue template if proposing a new service first.

## Conventional Commits

PR titles and commit messages follow [Conventional Commits](https://www.conventionalcommits.org/):

```text
<type>(<scope>): <imperative summary>
```

Common types: `feat`, `fix`, `docs`, `test`, `refactor`, `perf`, `ci`, `chore`,
`build`.

Examples:
- `feat(stripe): support partial refund idempotency replay`
- `fix(runner): handle empty tables in max_value invariant`
- `docs(skill): document ATIF v2.0 export flags`
- `ci(release): smoke-test built wheel in isolated environment`

Our PR triage workflow checks PR titles and applies path-based labels
automatically.

## Pull Request Checklist

- [ ] Scope is focused and avoids unrelated changes.
- [ ] New twins stay isolated under `src/veritwin/twins/<service>/` and pass
      `assert_twin_conforms`.
- [ ] `uv run ruff check .` and `uv run ruff format --check .` pass.
- [ ] `uv run pyright` passes with zero errors.
- [ ] `uv run pytest` passes with unit/integration coverage for your changes.
- [ ] `uv run python benchmarks/snapshot_latency.py --assert-p95-ms 10` passes
      (when touching core snapshot, diff, or server hot paths).
- [ ] `pnpm --dir web test` and `pnpm --dir web build` pass (when touching `web/`).
- [ ] Docs (`README.md`, `skills/veritwin/SKILL.md`, `CHANGELOG.md`) are updated
      if CLI flags, endpoints, or behavior changed.
- [ ] PR title follows Conventional Commits.
- [ ] No real API keys, tokens, or personal credentials are included anywhere.
