# Changelog

All notable changes to VeriTwin are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Generate a runnable resource catalog and conformance test with `veritwin scaffold`.
- Slack twin: `chat.postMessage`, `chat.update`, `chat.delete` and
  `chat.postEphemeral`, with Block Kit JSON and thread replies.
- Slack twin: `conversations.list`, `conversations.info`, `conversations.create`,
  `conversations.archive`, `conversations.join`, `conversations.leave`,
  `conversations.members`, `conversations.open`, `conversations.history`, and
  `conversations.replies`, with membership enforcement, cursor pagination, and
  hydrated thread/edited/reaction message metadata.

### Fixed

- Bundle the benchmark scenarios in the wheel so `veritwin bench` works outside
  a checkout, while retaining explicit custom-directory validation.

## [0.2.0] - 2027-01-02

### Added

- Stripe twin: expanded OpenAPI mutation routes (`DELETE /v1/products/{id}`,
  `POST /v1/prices/{id}`, `POST /v1/payment_methods/{id}`,
  `POST /v1/refunds/{id}`, `POST /v1/checkout/sessions/{id}`) and offline
  40-case golden replay suite.
- GitHub twin: `GET /pulls/{pull_number}/reviews/{review_id}`,
  `PUT /pulls/{pull_number}/reviews/{review_id}/dismissals`, issue comment
  edit/delete (`PATCH`/`DELETE`), repository milestones CRUD, label hex color
  validation and `PATCH /labels/{name:path}`, PR-scoped issue labels and
  comments without shadow issues, and extended offline golden contract tests.
- `POST /github/graphql`: `viewer` and `repository` queries plus the `addComment`
  and `createCommitOnBranch` mutations, on the same tables and node ids as REST.
- Resend twin plugin scaffold (`src/veritwin/twins/resend/`) with 6 SQLite
  tables, hashed API keys, default seeds, read routes, and MCP tools.
- Slack twin plugin scaffold (`src/veritwin/twins/slack/`) with 8 SQLite
  tables, default seeds, `api.test`/`auth.test`, and `slack_list_channels`.
- Slack webhooks: `chat.postMessage` and `reactions.add` map to signed Events API
  `event_callback` payloads (`message.channels` and `reaction_added`).
- Core & conformance: `veritwin.core.fidelity_compare` shared comparator and
  optional absent-path, declared-stub, bad-auth, and pagination checks in
  `src/veritwin/twins/_conformance/suite.py`.

### Changed

- Slack webhooks: the `message.posted` event is replaced by Slack's own names
  (`message.channels`, `message.groups`, `message.im`), and calls that return
  `{"ok": false}` no longer send an event.
- Webhooks sent after a `commit_then_fail` fault now carry the response the twin
  committed instead of the request body.
- GitHub twin: inline `comments` sent with a review are validated, stored, and
  returned by `GET /pulls/{pull_number}/comments`. That list no longer includes
  review bodies, which matches GitHub.
- The head and base `sha` of a GitHub pull request now change when files on that
  branch change, so they can be used as `expectedHeadOid`.

### Fixed

- Stripe twin: aligned limit clamping, cursor precedence, error envelopes,
  trailing-slash JSON errors, and stale-DB schema initialization on reopen.
- GitHub twin: live `open_issues_count` and repo metadata fields, GraphQL
  variable/savepoint/label-scoping fixes, and post-merge webhook/workflow fixes.

## [0.1.0] - 2026-12-30

Initial open-source Phase 1 release of VeriTwin: local-first, SQLite-backed
stateful SaaS twins, chaos/prompt-injection testing, deterministic `pass^k`
evaluation, ATIF v2.0 trajectory exports, and a bundled Web Inspector UI.

### Added

- **SQLite WAL Snapshot & Branch Store (`veritwin.core.snapshot`):**
  Content-addressed SHA-256 snapshot pooling via `sqlite3.Connection.backup()`,
  branch creation/checkout, and instant restores with `< 10 ms` P95 CI gating.
- **Row-Level State-Diff & Invariant Engine (`veritwin.core.diff`):**
  Compares snapshots across twin tables (`added`, `modified`, `deleted`),
  ignoring internal `_vt_*` tables, and evaluates collateral-damage invariants
  (`unchanged`, `zero_deleted`, `max_value`, `min_count`, `count`).
- **Isolated Plugin Architecture & Conformance Suite (`veritwin.core.contracts`,
  `veritwin.core.registry`, `veritwin.twins._conformance.suite`):**
  `BaseTwin` contract, `importlib.metadata` entry point discovery
  (`veritwin.twins`), table-prefix enforcement, and AST-based cross-twin import
  isolation checks.
- **Stripe Twin (`veritwin.twins.stripe`):**
  Form-encoded nested bracket parameter parsing, `Idempotency-Key` replay,
  charge-to-refund cap validation, cursor pagination, and realistic seeds for
  customers, payment intents, charges, refunds, subscriptions, and events.
- **GitHub Twin (`veritwin.twins.github`):**
  REST endpoints for repos, labels, issues, issue comments, pull requests,
  merges, and reviews with relational foreign keys, `Link` pagination, and
  state-transition enforcement.
- **Unified FastAPI Server & Dual-Era MCP Bridge (`veritwin.server`,
  `veritwin.core.mcp_bridge`):**
  Mounts REST twins alongside stateless Streamable HTTP MCP (`/mcp`,
  `2026-07-28`), stateful sessioned MCP (`/mcp-legacy`, `2025-11-25`),
  `veritwin mcp --stdio`, control-plane snapshot/branch/diff/chaos APIs, and
  live WebSocket streaming (`/_veritwin/ws/events`).
- **Chaos & Indirect Prompt-Injection Middleware (`veritwin.core.chaos`):**
  Uniformly injects HTTP `429 Retry-After`, `503` outages, latency, and
  untrusted prompt-injection field mutations across REST and MCP.
- **Boundary Event Journal (`veritwin.core.journal`):**
  Captures ordered `BoundaryEnvelope` records with automatic header secret
  redaction (`authorization`, `proxy-authorization`, `cookie`) and optional
  before/after mutation snapshots.
- **YAML Scenario Runner & `pass^k` Grader (`veritwin.runner`):**
  Isolated snapshot resets per trial, `pass@k` and strict `pass^k` reporting,
  Rich/JSON/JUnit XML outputs, and strict CI exit codes.
- **ATIF v2.0 Trajectory Exporter (`veritwin.core.atif_exporter`):**
  Streams crash-safe `.atif-e.jsonl` events and consolidates `.atif.jsonl`
  files (`atif>=2.0`) with `dev.veritwin.sandbox` extension metadata.
- **CLI & 10-Scenario Benchmark (`veritwin.cli`, `scenarios/benchmark_v01/`):**
  Typer commands (`version`, `up`, `ui`, `demo`, `test`, `bench`, `mcp`,
  `snapshot`, `diff`), offline `veritwin demo`, and reproducible benchmark
  runner (`benchmarks/run_agent_benchmark.py`).
- **Bundled Local Web Inspector UI (`web/` -> `src/veritwin/ui_dist/`):**
  Offline React 19 + TypeScript + Vite + Tailwind CSS v4 protocol debugger
  served at `http://127.0.0.1:8787/ui` with Live Feed & Chaos Manager, SQLite
  State Diff explorer, and `pass^k` / ATIF v2.0 Timeline.
- **Agent Skill, Docs & Repository Workflows:**
  `skills/veritwin/SKILL.md`, `CONTRIBUTING.md`, `SECURITY.md`,
  `.github/workflows/pr-triage.yml` (fork-safe `pull_request_target` without
  checkout), and `.github/workflows/release.yml` (wheel smoke test, GitHub
  Release, and guarded PyPI Trusted Publishing).

### Verified `v0.1.0` Benchmarks

- **Snapshot Latency (`benchmarks/snapshot_latency.py`, 1,000 rows, 168.0 KiB,
  100 restores):**
  - Capture: `8.070 ms`
  - Restore: P50 `2.374 ms` | P95 `7.777 ms` (`< 10 ms` CI gate)
- **3-Trial 10-Scenario Stripe + GitHub Benchmark
  (`uv run python benchmarks/run_agent_benchmark.py --trials 3`):**
  - `baseline-naive`: `0/10` passed | `0.00%` `pass@1` | `0.00%` mean `pass^3` |
    `15` invariant violations | `8.36 ms` mean reset | `$0.00` evaluator cost
  - `policy-hardened`: `10/10` passed | `100.00%` `pass@1` | `100.00%` mean
    `pass^3` | `0` invariant violations | `8.78 ms` mean reset | `$0.00`
    evaluator cost
