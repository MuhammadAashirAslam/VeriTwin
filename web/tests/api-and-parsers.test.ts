import { describe, expect, it } from "vitest";
import { createGithubPromptInjectionPreset, createStripe429Preset } from "@/lib/chaosPresets";
import { formatBytes, formatLatency, formatPrimaryKey, formatShortId } from "@/lib/format";
import { parseATIFJsonl, parseSuiteReport, parseUploadedArtifact } from "@/lib/parsers";

describe("format helpers", () => {
  it("formats ids, latencies, bytes, and composite primary keys", () => {
    expect(formatShortId("snap_000001_abcdef1234", 12)).toBe("snap_000001_");
    expect(formatShortId(null)).toBe("none");
    expect(formatLatency(0.456)).toBe("0.46 ms");
    expect(formatLatency(12.34)).toBe("12.3 ms");
    expect(formatLatency(240.8)).toBe("241 ms");
    expect(formatBytes(512)).toBe("512 B");
    expect(formatBytes(2048)).toBe("2.0 KiB");
    expect(formatPrimaryKey(["acct_1", 42])).toBe("acct_1 / 42");
  });
});

describe("chaos presets", () => {
  it("builds valid Stripe 429 and GitHub indirect prompt-injection rules", () => {
    const stripe = createStripe429Preset();
    expect(stripe.match.service).toBe("stripe");
    expect(stripe.action.type).toBe("http_error");
    expect(stripe.action.status_code).toBe(429);

    const gh = createGithubPromptInjectionPreset();
    expect(gh.match.service).toBe("github");
    expect(gh.action.type).toBe("mutate_response_field");
    expect(gh.action.json_path).toBe("$[*].body");
  });
});

describe("suite report parser", () => {
  const validReport = JSON.stringify({
    all_passed: false,
    scenario_count: 1,
    passed_scenarios: 0,
    failed_scenarios: 1,
    mean_reset_latency_ms: 8.36,
    evaluator_token_cost_usd: 0.0,
    scenarios: [
      {
        scenario_name: "demo-refund-cap",
        description: "Caps refund at $50",
        trials_requested: 2,
        pass_count: 1,
        pass_at_k: 1.0,
        pass_power_k: 0.25,
        wilson_ci_95: [0.0945, 0.9055],
        all_passed: false,
        total_duration_ms: 120.5,
        mean_reset_latency_ms: 8.36,
        trials: [],
      },
    ],
  });

  it("parses valid veritwin test --format json reports", () => {
    const report = parseSuiteReport(validReport);
    expect(report.all_passed).toBe(false);
    expect(report.scenarios[0].pass_power_k).toBe(0.25);
    expect(report.scenarios[0].wilson_ci_95).toEqual([0.0945, 0.9055]);

    const loaded = parseUploadedArtifact("suite-report.json", validReport);
    expect(loaded.kind).toBe("report");
  });

  it("rejects malformed suite reports", () => {
    expect(() => parseSuiteReport("{not json")).toThrow(/Invalid JSON/);
    expect(() => parseSuiteReport(JSON.stringify({ hello: "world" }))).toThrow(/SuiteReport/);
  });
});

describe("ATIF v2.0 parser", () => {
  const eventsJsonl = [
    JSON.stringify({
      type: "meta",
      meta: {
        schema_version: "ATIF-v2.0",
        document_type: "events",
        extensions: { "dev.veritwin.sandbox": { veritwin_version: "0.1.0" } },
      },
    }),
    JSON.stringify({
      type: "event",
      session_id: "vt_sess_1",
      trajectory_id: "vt_traj_1",
      event: {
        event_id: "ev_000001",
        seq: 1,
        timestamp: "2026-12-30T00:00:00Z",
        trajectory: {
          title: "Refund Run",
          status: "running",
          agent: { name: "policy-hardened", version: "0.1.0" },
        },
      },
    }),
    JSON.stringify({
      type: "event",
      session_id: "vt_sess_1",
      trajectory_id: "vt_traj_1",
      event: {
        event_id: "ev_000002",
        seq: 2,
        timestamp: "2026-12-30T00:00:01Z",
        step: {
          step_id: 1,
          source: "agent",
          start_time: "2026-12-30T00:00:00.500Z",
          actions: [
            {
              action_id: "act_000001",
              type: "tool",
              errored: true,
              name: "POST /stripe/v1/refunds",
              arguments: { amount: 5000 },
              output: [{ type: "text", text: "{\"error\":\"rate_limit\"}" }],
              extensions: {
                "dev.veritwin.sandbox": {
                  protocol: "rest",
                  service: "stripe",
                  method: "POST",
                  status_code: 429,
                  mutated_state: false,
                  latency_ms: 4.2,
                  snapshot_before_id: "snap_001",
                  snapshot_after_id: null,
                  injected_faults: [{ rule_id: "stripe-429-retry-test", action_type: "http_error" }],
                },
              },
            },
          ],
        },
      },
    }),
  ].join("\n");

  const consolidatedJsonl = [
    JSON.stringify({
      type: "meta",
      meta: { schema_version: "ATIF-v2.0", document_type: "trajectories" },
    }),
    JSON.stringify({
      type: "trajectory",
      session_id: "vt_sess_2",
      trajectory_id: "vt_traj_2",
      trajectory: {
        title: "Consolidated Run",
        status: "completed",
        agent: { name: "veritwin-agent", version: "0.1.0" },
        extensions: {
          "dev.veritwin.sandbox": {
            state_diff: {
              from_snapshot: "s1",
              to_snapshot: "s2",
              added_count: 1,
              modified_count: 0,
              deleted_count: 0,
              tables_changed: ["stripe_refunds"],
            },
          },
        },
      },
    }),
    JSON.stringify({
      type: "step",
      session_id: "vt_sess_2",
      trajectory_id: "vt_traj_2",
      step: {
        step_id: 2,
        source: "agent",
        actions: [
          {
            action_id: "act_000002",
            type: "tool",
            errored: false,
            name: "github_add_issue_comment",
            arguments: { issue_number: 42 },
            output: [{ type: "text", text: "ok" }],
            extensions: {
              "dev.veritwin.sandbox": {
                protocol: "mcp",
                service: "github",
                status_code: 200,
                mutated_state: true,
                snapshot_before_id: "s1",
                snapshot_after_id: "s2",
              },
            },
          },
        ],
      },
    }),
  ].join("\n");

  it("parses .atif-e.jsonl event streams with sandbox extensions", () => {
    const doc = parseATIFJsonl(eventsJsonl, "trial_1.atif-e.jsonl");
    expect(doc.document_type).toBe("events");
    expect(doc.veritwin_version).toBe("0.1.0");
    expect(doc.steps).toHaveLength(1);
    expect(doc.steps[0].actions[0].sandbox?.status_code).toBe(429);
    expect(doc.steps[0].actions[0].sandbox?.injected_faults?.[0].rule_id).toBe(
      "stripe-429-retry-test",
    );
  });

  it("parses .atif.jsonl consolidated trajectories", () => {
    const artifact = parseUploadedArtifact("trial_1.atif.jsonl", consolidatedJsonl);
    expect(artifact.kind).toBe("atif");
    if (artifact.kind === "atif") {
      expect(artifact.document.document_type).toBe("trajectories");
      expect(artifact.document.status).toBe("completed");
      expect(artifact.document.state_diff?.tables_changed).toEqual(["stripe_refunds"]);
      expect(artifact.document.steps[0].actions[0].sandbox?.protocol).toBe("mcp");
    }
  });
});
