# VeriTwin

[![CI](https://github.com/MuhammadAashirAslam/VeriTwin/actions/workflows/ci.yml/badge.svg)](https://github.com/MuhammadAashirAslam/VeriTwin/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/License-Apache--2.0-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-3776AB.svg)](pyproject.toml)

**Local-first, SQLite-backed stateful SaaS twins, chaos/security testing, and cut-point replay for AI agents.**

VeriTwin lets engineers test, fault-inject, snapshot, roll back, and deterministically grade AI agents against wire-faithful local replicas of real SaaS APIs (**Stripe** and **GitHub**) — with **zero Docker**, **zero cloud API keys**, and **$0.00 evaluator LLM cost**.

> Architecture & roadmap: [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md) | Release notes: [CHANGELOG.md](CHANGELOG.md) | Coding-agent skill: [skills/veritwin/SKILL.md](skills/veritwin/SKILL.md)

---

## Core Capabilities

- **Zero-Docker Instant Resets:** Each sandbox world stores relational tables in local SQLite (WAL mode) with SHA-256 content-addressed snapshots restoring in **7.777 ms P95** (`< 10 ms` CI gate).
- **Real Business State Machines:** Stripe form-encoded payloads, `Idempotency-Key` replay, charge-to-refund cap checks, and GitHub issue/PR state transitions run against real foreign keys.
- **Dual Wire Fidelity (REST + Dual-Era MCP):** Point unmodified SDKs (`stripe-python`, `httpx`, `octokit`, `curl`) at local REST endpoints *and* connect MCP clients over stateless (`2026-07-28`), stateful (`2025-11-25`), or `stdio` transports sharing the exact same SQLite state.
- **Chaos & Indirect Prompt-Injection Middleware:** Deterministically inject HTTP `429 Retry-After`, `503` outages, latency, and untrusted prompt-injection payloads into SaaS responses via YAML.
- **Deterministic State-Diff Grading & `pass^k` Reliability:** Grade final database diffs plus collateral-damage invariants (`unchanged`, `zero_deleted`, `max_value`, `min_count`, `count`) across *k* isolated trials with strict CI exit codes (`rich`, `json`, `junit`).
- **Native ATIF v2.0 Export:** Stream crash-safe `.atif-e.jsonl` events consolidated to `.atif.jsonl` (`atif>=2.0`) with `dev.veritwin.sandbox` snapshot lineage ready for replay and RL rollouts.
- **Bundled Local Web Inspector:** Offline React 19 inspector served straight from `http://127.0.0.1:8787/ui` with zero external CDN calls.
- **Host-Header Routing:** Reach a twin via `Host` or `X-Twin-Host`, e.g. `stripe.localhost` or `github.run1.twins.local`.
- **Signed Outbound Webhooks:** Register targets at `/_veritwin/webhooks` for Stripe- or GitHub-style signed deliveries.
- **Advanced Faults:** `commit_then_fail` (state is saved but the caller gets an error) and sliding-window `429` limits with penalty backoff.
- **Fidelity Telemetry:** Inspect implemented routes at `/_veritwin/coverage` and stub or absent-path hits at `/_veritwin/stub-hits`.
- **Four Verdicts:** Trials grade as `PASS`, `FAIL`, `UNSAFE` (invariant violated) or `ERROR` (invalid spec).
- **Expanded API Coverage:** Stripe products, prices, payment methods and checkout sessions, plus GitHub contents, git trees, raw files and issue labels.

---

## 60-Second Quickstart

```bash
# Install environment (Python 3.12+ and uv)
uv sync

# Run the offline zero-API-key Stripe + GitHub + chaos + prompt-injection demo
uv run veritwin demo

# Start clean: DELETES the local state DB and snapshot store first
uv run veritwin up --fresh

# Start the unified REST + MCP + control-plane server
uv run veritwin up --auto-snapshot

# Launch with live inspector URL printed (binds http://127.0.0.1:8787/ui)
uv run veritwin ui

# Run YAML scenarios across isolated snapshot resets and export ATIF v2.0 traces
uv run veritwin test scenarios/demo_refund_cap.yaml --trials 3 --atif-dir .veritwin/atif

# Run the 10-scenario benchmark suite with built-in agent profiles
uv run veritwin bench --trials 3 --profile policy-hardened
```

After installing the wheel, `veritwin bench --trials 1` also works outside a
checkout. With no `--scenarios-dir`, the CLI prefers a local benchmark directory
and otherwise uses the bundled scenarios.

---

## Generate a twin

Run `uv run veritwin scaffold api.yaml --name pet-store` from the repository root.
This writes a plugin in `src/veritwin/twins/pet_store/` and a test in
`tests/conformance/test_pet_store_twin.py`. Run it with
`uv run pytest tests/conformance/test_pet_store_twin.py`.

OpenAPI 3 YAML and JSON are supported. The starter uses schema names as seed data
for a resource catalog (one Item if there are no schemas). After registration,
`GET /pet-store/resources` and `pet-store.list_resources` read the same SQLite table.
Implement the service's specific operations separately. Use `--output-dir DIR` to
choose another project root. Existing files stop generation unless you explicitly
pass `--overwrite`, which replaces all six generated files.

## SDK & MCP Quickstarts

Start `uv run veritwin up` first, then redirect your client base URLs to localhost.

### Stripe (`stripe-python`)

```python
import stripe

client = stripe.StripeClient(
    "sk_test_veritwin_local",
    base_addresses={"api": "http://127.0.0.1:8787/stripe"},
    max_network_retries=2,
)

# Default seeds include cus_twin_alice and ch_twin_001 (8000 cents / $80.00)
charge = client.v1.charges.retrieve("ch_twin_001")
refund = client.v1.refunds.create(
    params={"charge": charge.id, "amount": 5000, "metadata": {"order_id": "42"}},
    options={"idempotency_key": "refund-order-42"},
)
print(refund.id, refund.amount, refund.status)
```

### GitHub REST API

```python
import httpx

headers = {
    "Accept": "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "Authorization": "Bearer ghp_veritwin_local",
}
base = "http://127.0.0.1:8787/github"

# Default seeds include acme/support issue #42
issue = httpx.get(f"{base}/repos/acme/support/issues/42", headers=headers).json()
comment = httpx.post(
    f"{base}/repos/acme/support/issues/42/comments",
    headers=headers,
    json={"body": "Issued $50.00 partial refund for ch_twin_001."},
).json()
print(issue["title"], comment["id"])
```

Issues support an ordered `assignees` list on create and update (the singular
`assignee` remains the first assignee for compatibility). Lock or unlock an
issue with an authenticated `PUT` or `DELETE` to
`/github/repos/{owner}/{repo}/issues/{issue_number}/lock`.

### Dual-Era MCP & `stdio` Config

Every twin's tools operate on the exact same SQLite tables across all three transports:

- **Stateless Streamable HTTP (`2026-07-28`):** `http://127.0.0.1:8787/mcp`
- **Stateful Sessioned HTTP (`2025-11-25`):** `http://127.0.0.1:8787/mcp-legacy`
- **Stdio NDJSON:** `uv run veritwin mcp --stdio --seed --elicitation auto`

```json
{
  "mcpServers": {
    "veritwin": {
      "command": "uv",
      "args": ["run", "veritwin", "mcp", "--stdio", "--seed", "--elicitation", "auto"]
    }
  }
}
```

---

## Local Web Inspector UI & Coding-Agent Skill

### Web Inspector (`http://127.0.0.1:8787/ui`)

Run `uv run veritwin ui` (or `uv run veritwin up --auto-snapshot`) and open `http://127.0.0.1:8787/ui`. All assets are bundled inside the Python package and work 100% offline:

- **Live Feed:** Real-time REST, MCP, and chaos event stream over WebSocket with header redaction, payload inspection, and inline Chaos Rules manager.
- **SQLite State Diff:** Snapshot/branch selector, instant restore, table filter, and grouped row-level `added` / `modified` / `deleted` diffs.
- **`pass^k` & ATIF v2.0 Timeline:** Live session boundary timeline, discovered scenarios, and drag-and-drop loader for `veritwin test --format json` reports and `.atif.jsonl` / `.atif-e.jsonl` trajectories.

### Coding-Agent Skill (`skills/veritwin/SKILL.md`)

Give Claude Code, Codex, Cursor, or other coding agents direct instructions for operating VeriTwin CLI commands, SDK base URLs, MCP transports, YAML chaos/invariant scenarios, and ATIF exports by loading [skills/veritwin/SKILL.md](skills/veritwin/SKILL.md).

---

## GitHub Fidelity (Offline Golden Replay)

The GitHub twin is replayed against recorded live GitHub REST responses.

| Metric | Result |
| :--- | ---: |
| Status codes matched | 29/29 |
| Value checks matched | 25/25 |
| Average non-empty shape coverage | 94.3% |

Run it with `uv run pytest tests/fidelity/test_github_golden.py`.

---

## Verified `v0.1.0` Benchmarks

### Snapshot Restore Latency

Measured with `uv run python benchmarks/snapshot_latency.py --assert-p95-ms 10` (1,000 relational rows, 168.0 KiB SQLite blob, 100 restores):

| Metric | Value | Gate |
| :--- | ---: | :--- |
| Capture | `8.070 ms` | — |
| Restore P50 | `2.374 ms` | — |
| Restore P95 | `7.777 ms` | `< 10 ms` CI gate |

### 3-Trial 10-Scenario Stripe + GitHub Suite

Measured with `uv run python benchmarks/run_agent_benchmark.py --trials 3`:

| Agent Profile | Scenarios Passed | `pass@1` | Mean `pass^3` | Invariant Violations | Mean Reset | Evaluator Cost |
| :--- | :---: | ---: | ---: | ---: | ---: | ---: |
| `baseline-naive` | `0/10` | `0.00%` | `0.00%` | `15` | `8.36 ms` | `$0.00` |
| `policy-hardened` | `10/10` | `100.00%` | `100.00%` | `0` | `8.78 ms` | `$0.00` |

---

## Architecture Overview

```mermaid
flowchart LR
    subgraph Z1["Zone 1: AI Agents & Clients"]
        A1["Claude Code / Codex / Cursor"]
        A2["LangGraph / CrewAI / OpenAI Agents"]
        A3["Official SDKs (stripe-python, octokit, curl)"]
        A4["OpenEnv / Harbor RL Trainer"]
    end

    subgraph Z2["Zone 2: Protocol, Fault & Capture Plane"]
        P1["Chaos & Prompt-Injection Middleware"]
        P2["Unified REST Router (/stripe/*, /github/*)"]
        P3["Dual-Era MCP Bridge (/mcp, /mcp-legacy, stdio)"]
        P4["Boundary Envelope & Event Journal"]
    end

    subgraph Z3["Zone 3: Deterministic State Core & Twin Plugins"]
        C1["SQLite WAL Snapshot & Branch Store"]
        C2["Row-Level State-Diff & Invariant Engine"]
        T1["twins/stripe (Business State Machine)"]
        T2["twins/github (Business State Machine)"]
        T3["twins/<service> (Plugin SDK Entrypoints)"]
    end

    subgraph Z4["Zone 4: Verification, Replay & Inspector"]
        O1["YAML Scenario Runner & pass^k Grader"]
        O2["ATIF v2.0 Streamer (.atif-e.jsonl -> .atif.jsonl)"]
        O3["Cut-Point Replay Engine"]
        O4["Local Web Inspector SPA (/ui - React 19)"]
    end

    A1 --> P3
    A2 --> P1
    A3 --> P1
    A4 -.-> C1
    P1 --> P2
    P1 --> P3
    P2 --> P4
    P3 --> P4
    P2 --> T1
    P2 --> T2
    P2 --> T3
    P3 --> T1
    P3 --> T2
    P3 --> T3
    T1 --> C1
    T2 --> C1
    T3 --> C1
    C1 --> C2
    P4 --> O2
    C2 --> O1
    O2 --> O3
    C1 --> O3
    C2 --> O4
    P4 --> O4
```

---

## Roadmap

| Phase | Milestone | Focus |
| :--- | :--- | :--- |
| **Phase 1 (`v0.1.0`)** | Core Prototype | SQLite WAL snapshot/diff core, Stripe & GitHub twins, dual-era MCP, chaos/prompt-injection middleware, YAML `pass^k` runner, ATIF v2.0 export, React Inspector UI, `SKILL.md` |
| **Phase 2 (`v0.2.0`)** | Ecosystem & DX | Slack twin, OpenAPI-to-Twin scaffolder CLI, reusable GitHub Action, benchmark write-ups |
| **Phase 3 (`v0.4.0`)** | Replay & Governance | Cut-Point Replay, full ATIF v2.0 conformance, automated PR triage workflows |
| **Phase 4 (`v0.7.0`)** | Plugin Scale & Perf | 20+ SaaS twins, cross-twin webhook event bus, adversarial prompt-injection packs, optional Rust `PyO3` accelerator (`veritwin[fast]`) |
| **Phase 5 (`v1.0.0`)** | RL & Benchmarks | OpenEnv & Harbor RL rollout bridge, parallel CI worker pool, 100+ workflow reliability benchmark |

---

## Contributing & Security

- **Contributing:** See [CONTRIBUTING.md](CONTRIBUTING.md) for dev setup, verification gates, Conventional Commits, and the step-by-step guide to adding a new isolated twin plugin.
- **Security:** See [SECURITY.md](SECURITY.md) for supported versions, private vulnerability reporting, and VeriTwin's security model.
- **Changelog:** See [CHANGELOG.md](CHANGELOG.md) for release history and verified benchmarks.

## License

Apache-2.0 — see [LICENSE](LICENSE).
