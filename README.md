# VeriTwin

**Local-first, SQLite-backed stateful SaaS twins, chaos/security testing, and cut-point replay for AI agents.**

VeriTwin lets engineers test, fault-inject, snapshot, roll back, and deterministically grade AI agents against wire-faithful local replicas of real SaaS APIs (starting with **Stripe** and **GitHub**) — with **zero Docker**, **zero cloud API keys**, and **\$0 evaluator LLM cost**.

> Architecture and roadmap: [docs/IMPLEMENTATION_PLAN.md](docs/IMPLEMENTATION_PLAN.md)

---

## Core Capabilities

- **Zero-Docker Instant Resets:** Each sandbox world stores relational tables in local SQLite (WAL mode) with backup snapshots targeting sub-10 ms restores.
- **Real Business State Machines:** Stripe form-encoded payloads, `Idempotency-Key` replay, charge-to-refund cap checks, and GitHub issue/PR state transitions run against real foreign keys.
- **Dual Wire Fidelity (REST + Dual-Era MCP):** Point unmodified SDKs (`stripe-python`, `octokit`, `curl`) at local REST endpoints *and* connect MCP clients over stateless (`2026-07-28`), stateful (`2025-11-25`), or `stdio` transports sharing the exact same SQLite state.
- **Chaos & Indirect Prompt-Injection Middleware:** Deterministically inject HTTP `429 Retry-After`, `503` outages, latency, and untrusted prompt-injection payloads into SaaS responses via YAML.
- **Deterministic State-Diff Grading & `pass^k` Reliability:** Grade final database diffs plus collateral-damage invariants (`unchanged`, `zero_deleted`, `max_value`) across $k$ isolated trials with strict CI exit codes.
- **Native ATIF v2.0 & Cut-Point Replay Ready:** Stream crash-safe `.atif-e.jsonl` events consolidated to `.atif.jsonl` (`atif==2.0.0`) with snapshot lineage built for step-level replay and RL rollouts.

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

## License

Apache-2.0
