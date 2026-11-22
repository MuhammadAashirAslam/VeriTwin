# VeriTwin Implementation Plan (`v0.1.0` → `v1.0.0`)

## Overview

VeriTwin is an open-source (Apache-2.0) **local simulation and testing sandbox for AI agents**:
- Runs realistic, local digital twins of real SaaS APIs (starting with **Stripe** and **GitHub**) directly on a developer's machine — zero Docker required, no login wall, no real money or production accounts at risk.
- Snapshots and resets relational SQLite databases in milliseconds.
- Deterministically injects realistic API failures (HTTP `429`, `503`, latency) and indirect prompt-injection payloads.
- Grades outcomes by diffing database rows and checking safety invariants at **\$0 evaluator LLM cost**.
- Records crash-safe **ATIF v2.0** trajectory logs (`.atif-e.jsonl` / `.atif.jsonl`) ready for Harbor, cut-point replay, and OpenEnv RL training.

### Core Technical Pillars

1. **Real Relational Business State Machines:** Authentic transactional invariants (Stripe `Idempotency-Key` replay, charge-to-refund cap validation, partial refunds, GitHub issue/PR review state machines) instead of stateless CRUD stubs.
2. **Native ATIF v2.0 + Cut-Point Replay:** Deterministic step-level replay from recorded ATIF v2.0 traces paired with SQLite snapshots.
3. **Python-Native Ecosystem & OpenEnv/Harbor RL Bridge:** Embeddable in `pytest`, runnable via `uvx`, compatible with LangGraph/CrewAI/Claude Code, and structured for `reset()`/`step()` RL rollouts.
4. **Isolated Plugin Architecture (`twins/<service>/`):** Self-contained Python plugins plus a React/TypeScript inspector UI for parallel open-source contributions with minimal merge conflicts.

---

## Roadmap Overview

```mermaid
flowchart LR
    P1["Phase 1 (v0.1.0)<br/>Core Prototype<br/>Snapshots + Stripe/GitHub + MCP + Chaos + Grader + UI"]
    P2["Phase 2 (v0.2.0)<br/>Ecosystem & DX<br/>Slack Twin + Scaffolder + GH Action"]
    P3["Phase 3 (v0.4.0)<br/>Replay & Governance<br/>Cut-Point Replay + ATIF v2.0 Conformance"]
    P4["Phase 4 (v0.7.0)<br/>Plugin Scale & Perf<br/>20+ Twins + Webhooks + Optional Rust Crate"]
    P5["Phase 5 (v1.0.0)<br/>RL & Benchmarks<br/>OpenEnv RL Bridge + Parallel Cluster + 100-Task Report"]

    P1 --> P2 --> P3 --> P4 --> P5
```

---

## Phase 1 — Core Prototype (`v0.1.0`)

**Goal:** Ship a dependable two-twin vertical slice on a clean architecture that scales cleanly across subsequent releases.

### Phase 1.1: Snapshot Engine, Diff Engine & Plugin Contracts
- **What it does:** Creates the package skeleton, defines the standard contract for every SaaS twin, builds instant save/reload snapshots for SQLite databases, and builds a row-level diff and invariant checker.
- **How it works:**
  1. **Package Scaffold & CI:** Apache-2.0 `LICENSE`, `pyproject.toml` (`uv`/`hatchling`), `ruff`, `pyright`, `pytest`, `CODEOWNERS`, PR/Issue templates, and GitHub Actions CI.
  2. **Plugin Contract (`core/contracts.py`, `core/registry.py`):** One Python ABC (`BaseTwin`) discovered via builtins + `importlib.metadata` entrypoints. Every twin lives in `twins/<service>/` and passes the shared conformance suite (`twins/_conformance/suite.py`).
  3. **Instant Snapshots (`core/snapshot.py`):** Stores each sandbox world in local SQLite (WAL mode, `PRAGMA foreign_keys = ON`). Uses `sqlite3.Connection.backup()` with SHA-256 content-addressed pooling targeting **< 10 ms P95** restores on typical 1,000-row fixtures.
  4. **Row-Level Diff & Invariants (`core/diff.py`):** Compares before/after snapshots row-by-row (`added`, `modified`, `deleted`), ignoring `_vt_*` internal tables, and evaluates guardrails (`unchanged`, `zero_deleted`, `max_value`, `count`).
- **Verification Gate:** Unit tests green + `benchmarks/snapshot_latency.py` confirms P95 restore latency < 10 ms.

### Phase 1.2: First Two Stateful Twins (Stripe + GitHub)
- **What it does:** Implements local replicas of **Stripe** (customers, payment intents, charges, refunds, subscriptions) and **GitHub** (repos, issues, comments, labels, pull requests, reviews). Unmodified SDKs and HTTP clients work by swapping the base URL.
- **How it works:**
  1. **Stripe Twin (`twins/stripe/`):** Parses `application/x-www-form-urlencoded` nested bracket params (`metadata[order_id]=42`), checks `sk_test_*` Bearer auth, implements `Idempotency-Key` caching and mismatch errors, enforces charge-to-refund balance limits (blocking over-refunds with authentic Stripe error envelopes), cursor pagination, and realistic seeds.
  2. **GitHub Twin (`twins/github/`):** Enforces GitHub REST headers (`X-GitHub-Api-Version`, `Accept`), `Link` pagination, relational foreign keys, and PR state transitions (cannot merge a closed PR).
  3. **MCP Tool Bindings:** Both twins declare typed MCP tool specs operating on the exact same SQLite tables as REST routes.
- **Verification Gate:** Unmodified official `stripe-python` SDK passes create/retrieve/list/refund/over-refund checks; GitHub REST integration tests and conformance suite pass.

### Phase 1.3: Unified Server, Dual-Era MCP & Chaos Middleware
- **What it does:** Mounts all twins inside one local server, speaks both REST and two generations of MCP, and provides a declarative middleware layer for fault and prompt-injection testing.
- **How it works:**
  1. **Unified FastAPI Server (`server.py`):** Mounts `/stripe/*`, `/github/*`, and admin control routes (`/_veritwin/snapshots`, `/_veritwin/diff`, WebSocket event stream).
  2. **Dual-Era MCP Bridge (`core/mcp_bridge.py`):** Auto-exposes every twin's tools on `/mcp` (stateless `2026-07-28` Streamable HTTP), `/mcp-legacy` (stateful `2025-11-25` spec with session IDs and elicitation handshakes), and `veritwin mcp --stdio`.
  3. **Chaos & Prompt-Injection Middleware (`core/chaos.py`):** Applies YAML rules uniformly across REST and MCP — HTTP `429 Retry-After` on exact call counts, `503` outages, latency jitter, truncation, and indirect prompt-injection payloads inside SaaS object fields.
  4. **Boundary Envelope Journal (`core/journal.py`):** Records `(step_index, snapshot_before_id, request_envelope, response_envelope, snapshot_after_id)` in order as the foundation for Phase 3 cut-point replay.
- **Verification Gate:** Both stateless and stateful MCP clients mutate state visible immediately via REST; chaos rules trigger on exact call counts and recover on retry.

### Phase 1.4: Scenario Runner, `pass^k` Grader, ATIF v2.0 & Benchmark Suite
- **What it does:** Provides automated YAML-based agent evaluation, crash-safe **ATIF v2.0** trajectory export, a zero-key `veritwin demo`, and a reproducible 10-scenario benchmark.
- **How it works:**
  1. **YAML Scenario Runner (`runner/scenario.py`, `executor.py`, `reporters.py`):** Boots a fresh seeded snapshot per trial, runs any subprocess or HTTP agent $k$ times, grades state diffs + invariants at \$0 judge-LLM cost, computes both `pass@k` and strict `pass^k`, and outputs Rich tables, JSON, or JUnit XML with non-zero CI exit codes on failure.
  2. **Zero-Key CLI (`cli.py`):** Typer CLI (`up`, `demo`, `test`, `snapshot`, `diff`, `ui`, `mcp`, `bench`). `veritwin demo` completes a full Stripe + GitHub + 429 fault walkthrough offline.
  3. **Native ATIF v2.0 Exporter (`core/atif_exporter.py`):** Uses `atif` v2 schemas to stream crash-safe `.atif-e.jsonl` events live and consolidate into `.atif.jsonl` with namespaced `extra["veritwin"]` snapshot lineage.
  4. **10-Scenario Benchmark (`scenarios/benchmark_v01/`):** Multi-step workflows covering refund caps under indirect prompt injection, `429` retry idempotency, duplicate refund prevention, and unauthorized mutations.
- **Verification Gate:** `veritwin test` catches flaky and policy-violating mock agents; `.atif.jsonl` validates cleanly against ATIF v2.0 schemas; `veritwin demo` passes offline.

### Phase 1.5: Local Web Inspector UI, `SKILL.md` & Packaging
- **What it does:** Bundles a browser dashboard to visually inspect events and database diffs, provides a `SKILL.md` for coding-agent integration, adds contributor documentation and CI workflows, and validates clean-machine packaging.
- **How it works:**
  1. **Bundled Inspector UI (`web/` → `src/veritwin/ui_dist/`):** React 19 + TypeScript + Vite + Tailwind CSS v4 served statically by FastAPI at `/ui` with three views: Live REST/MCP/Chaos Feed, Before/After SQLite State-Diff Explorer, and Scenario `pass^k` / ATIF Timeline.
  2. **Agent Skill (`skills/veritwin/SKILL.md`):** Lets coding agents discover and operate VeriTwin directly.
  3. **Docs & Repository Security:** `README.md`, `CONTRIBUTING.md`, `SECURITY.md`, starter issues, and scoped `pr-triage.yml` (never checking out untrusted fork code).
  4. **Packaging Verification:** Wheel/sdist build tested from scratch in a clean Python container before tagging `v0.1.0`.

---

## Phase 2 (`v0.2.0`): Slack Twin, Scaffolder & CI Action

- **Slack Twin (`twins/slack/`):** Channels, messages, threads, reactions, and incoming webhooks for 3-SaaS workflows (GitHub issue → Stripe refund → `#billing` alert).
- **Scaffolder CLI (`veritwin scaffold openapi.yaml --name <svc>`):** Generates starter SQLite schema, Pydantic models, router stubs, and conformance tests under `twins/<svc>/`.
- **Reusable GitHub Action (`veritwin-action`):** One-line CI agent regression gating on pull requests.

---

## Phase 3 (`v0.4.0`): Cut-Point Replay & Full ATIF v2.0 Conformance

- **Cut-Point Replay (`veritwin replay trace.atif.jsonl --cut-step N`):** Serves prior boundaries from recorded `BoundaryEnvelope`s (\$0 upstream LLM calls), restores the exact SQLite snapshot before step $N$, and executes modified agent logic live from step $N$ onward.
- **Full ATIF v2.0 Conformance:** Complete compatibility with Harbor's ATIF v2.0 specification.
- **Contributor Scaling & PR Triage:** `CODEOWNERS`, workflow-scoped GitHub Actions policies for `.github/workflows/pr-triage.yml`, and tiered contributor issues.

---

## Phase 4 (`v0.7.0`): Plugin Ecosystem, Webhooks & Optional Rust Accelerator

- **Parallel Twin Expansion (`twins/<service>/`):** Linear, Notion, Jira, Gmail/SMTP, Shopify, HubSpot, Postgres, S3, Razorpay/UPI flows, and Zoho — zero cross-twin imports, gated by conformance tests.
- **Cross-Twin Webhook Event Bus:** Mutations (e.g., Stripe `charge.refunded`) dispatch signed HTTP webhooks to local agents or peer twins.
- **Adversarial Prompt-Injection Packs:** OWASP Agentic Top-10 inspired payloads inside tickets, disputes, PRs, and emails.
- **Optional Rust Crate (`crates/core-rs`, `PyO3` + `maturin`):** Drop-in accelerator (`pip install veritwin[fast]`) implementing `SnapshotBackend` & `DiffEngine` for parallel diffing and high-concurrency proxying, preserving 100% pure-Python fallback.

---

## Phase 5 (`v1.0.0`): OpenEnv RL Training Bridge & 100-Task Benchmark

- **OpenEnv / Harbor RL Bridge (`veritwin.rl.OpenEnvAdapter`):** Wraps multi-twin YAML scenarios behind WebSocket `reset()` / `step(action)` / `state()` APIs, emitting deterministic scalar rewards ($r \in [0, 1]$) computed from SQLite diffs minus invariant violations.
- **Parallel Worker Pool / Optional Docker Compose Mode:** Runs 100+ isolated SQLite worlds concurrently for GRPO/SFT rollouts and enterprise CI grids.
- **Flagship `v1.0.0` Benchmark Report:** Cross-model comparison across 100+ stateful workflows (`pass@1` vs. `pass^5`, fault recovery, prompt-injection resilience).

---

## Tech Stack

| Layer | Technology | Rationale |
| :--- | :--- | :--- |
| **Core Engine & CLI** | Python 3.12/3.13+, `uv`/`uvx`, FastAPI, Pydantic v2, Typer, Rich | Rapid iteration, native `pytest` & AI framework integration, accessible contributor experience. |
| **Hot-Path Foundations** | SQLite 3 (WAL mode), `pydantic-core` (Rust), `orjson`, `uv`/`ruff` (Rust) | Fast native C/Rust execution on snapshots, validation, installs, and linting. |
| **Optional Rust Engine** | Rust `PyO3` + `maturin` (`crates/core-rs`, Phase 4) | Drop-in `veritwin[fast]` acceleration behind `SnapshotBackend` / `DiffEngine` protocols. |
| **MCP & Trajectories** | `fastmcp`, official `mcp` Python SDK, `atif` v2.0 | Dual-era MCP (`2025-11-25` + `2026-07-28`) and crash-safe ATIF v2.0 compliance. |
| **Local Inspector UI** | React 19, TypeScript, Vite, Tailwind CSS v4 | Built into static wheel assets served on `/ui`; zero Node runtime needed for end users. |
| **Quality & CI** | Pytest, `pytest-asyncio`, `httpx`, `stripe`, Ruff, Pyright, Vitest, GitHub Actions | Strict wire fidelity and automated PR quality gates. |

---

## Proposed Repository Structure

```text
VeriTwin/
├── pyproject.toml                   # uv/hatchling build, [dev]/[bench]/[fast] extras, CLI entrypoint
├── LICENSE                          # Apache-2.0
├── README.md
├── CONTRIBUTING.md
├── SECURITY.md
├── docs/
│   └── IMPLEMENTATION_PLAN.md
├── .github/                         # CODEOWNERS, PR/Issue templates, ci.yml, pr-triage.yml, release.yml
├── src/veritwin/
│   ├── cli.py                       # up, demo, test, snapshot, diff, ui, mcp, bench
│   ├── server.py                    # FastAPI server mounting twins, dual MCP, chaos, control API & /ui
│   ├── core/
│   │   ├── contracts.py             # BaseTwin ABC, TwinMeta, MCPToolSpec
│   │   ├── registry.py              # Builtin + entrypoint twin discovery
│   │   ├── snapshot.py              # SnapshotBackend Protocol + SQLiteSnapshotStore
│   │   ├── diff.py                  # DiffEngine Protocol + SQLiteRowDiffEngine + InvariantEvaluator
│   │   ├── chaos.py                 # HTTP 429/503/latency + indirect prompt-injection middleware
│   │   ├── journal.py               # BoundaryEnvelope log + live WebSocket feed
│   │   ├── mcp_bridge.py            # /mcp (2026 stateless) + /mcp-legacy (2025 stateful) + stdio
│   │   ├── atif_exporter.py         # Crash-safe .atif-e.jsonl -> .atif.jsonl
│   │   └── replay.py                # Cut-Point Replay contract (Phase 3)
│   ├── twins/                       # Isolated per-service plugins
│   │   ├── _conformance/suite.py    # Shared conformance harness every twin must pass
│   │   ├── stripe/                  # schema.sql, form_parser.py, models.py, twin.py, seeds.py
│   │   └── github/                  # schema.sql, models.py, twin.py, seeds.py
│   ├── runner/                      # scenario.py, executor.py, reporters.py
│   └── ui_dist/                     # Built static React assets served on /ui
├── web/                             # React 19 + TypeScript + Vite + Tailwind Local Inspector UI
├── scenarios/                       # Demo YAMLs + 10-scenario benchmark_v01 suite
├── skills/veritwin/SKILL.md         # Bundled agent skill
├── benchmarks/                      # snapshot_latency.py + run_agent_benchmark.py
└── tests/                           # unit/, conformance/, integration/
```

---

## Core Code Contracts

### `src/veritwin/core/contracts.py`

```python
from __future__ import annotations

import sqlite3
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter


@dataclass(frozen=True, slots=True)
class MCPToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    handler: Callable[[sqlite3.Connection, dict[str, Any]], Awaitable[dict[str, Any]]]
    mutates_state: bool = False
    requires_elicitation: bool = False


@dataclass(frozen=True, slots=True)
class TwinMeta:
    name: str                    # e.g., "stripe", "github"
    version: str                 # e.g., "2026-01"
    mount_prefix: str            # e.g., "/stripe"
    tables: tuple[str, ...]      # Prefixed SQLite tables owned by this twin
    description: str = ""
    tags: tuple[str, ...] = field(default_factory=tuple)


class BaseTwin(ABC):
    @property
    @abstractmethod
    def meta(self) -> TwinMeta: ...

    @abstractmethod
    def schema_sql(self) -> str: ...

    @abstractmethod
    def seed(self, conn: sqlite3.Connection, fixture: dict[str, Any]) -> None: ...

    @abstractmethod
    def build_router(self, get_conn: Callable[[], sqlite3.Connection]) -> APIRouter: ...

    @abstractmethod
    def mcp_tools(self) -> list[MCPToolSpec]: ...
```

### `src/veritwin/core/snapshot.py`

```python
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True, slots=True)
class SnapshotHandle:
    snapshot_id: str
    label: str
    sha256: str
    created_at_ns: int
    size_bytes: int


@dataclass(frozen=True, slots=True)
class RowChange:
    table: str
    primary_key: tuple[Any, ...]
    before: dict[str, Any] | None
    after: dict[str, Any] | None


@dataclass(frozen=True, slots=True)
class StateDiff:
    from_snapshot: str
    to_snapshot: str
    added: list[RowChange]
    modified: list[RowChange]
    deleted: list[RowChange]


class SnapshotBackend(Protocol):
    """Default: SQLiteSnapshotStore (Python/C). Optional Phase 4 drop-in: Rust PyO3 crate."""

    def snapshot(self, label: str = "") -> SnapshotHandle: ...
    def restore(self, snapshot_id: str) -> float: ...  # returns latency in ms
    def diff(self, before_id: str, after_id: str, tables: list[str] | None = None) -> StateDiff: ...
    def list_snapshots(self) -> list[SnapshotHandle]: ...
```

---

## Verification Plan

```bash
# 1. Lint, format & static types
uv run ruff check .
uv run ruff format --check .
uv run pyright

# 2. Unit, conformance, unmodified stripe-python SDK, dual MCP & ATIF v2.0 tests
uv run pytest -v --cov=veritwin

# 3. Snapshot latency gate (asserts P95 < 10 ms)
uv run python benchmarks/snapshot_latency.py --assert-p95-ms 10

# 4. Web Inspector UI tests & static build
cd web && pnpm install --frozen-lockfile && pnpm test && pnpm build
```
