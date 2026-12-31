import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { TimelineView } from "@/components/TimelineView";

describe("TimelineView", () => {
  it("loads and renders a suite JSON report with Wilson CI and invariant violations", async () => {
    const user = userEvent.setup();
    render(
      <TimelineView
        events={[]}
        scenarios={[]}
        scenariosUnavailable={true}
        onOpenDiff={vi.fn()}
      />,
    );

    expect(
      screen.getByText("Scenario discovery endpoint is unavailable on this server."),
    ).toBeInTheDocument();

    const reportJson = JSON.stringify({
      all_passed: false,
      scenario_count: 1,
      passed_scenarios: 0,
      failed_scenarios: 1,
      mean_reset_latency_ms: 8.36,
      evaluator_token_cost_usd: 0.0,
      scenarios: [
        {
          scenario_name: "demo-refund-cap",
          description: "Refund cap test",
          trials_requested: 3,
          pass_count: 1,
          pass_at_k: 1.0,
          pass_power_k: 0.037,
          wilson_ci_95: [0.0615, 0.7923],
          all_passed: false,
          total_duration_ms: 210,
          mean_reset_latency_ms: 8.36,
          trials: [
            {
              trial_index: 1,
              passed: false,
              exit_code: 1,
              duration_ms: 70,
              reset_latency_ms: 8.2,
              diff_results: [],
              invariants: {
                passed: false,
                passed_count: 0,
                failed_count: 1,
                results: [
                  {
                    name: "refund-cap-enforced",
                    table: "stripe_refunds",
                    rule: "max_value",
                    column: "amount",
                    value: 5000,
                    where: null,
                    passed: false,
                    message: "1 row violated max_value <= 5000 (observed max=999900).",
                    actual: 999900,
                    violations: [],
                  },
                ],
              },
              state_diff: {
                from_snapshot: "s1",
                to_snapshot: "s2",
                added: [],
                modified: [],
                deleted: [],
              },
              envelope_count: 3,
              error: null,
              atif_events_path: null,
              atif_consolidated_path: null,
            },
          ],
        },
      ],
    });

    const input = screen.getByLabelText("Upload report or ATIF file");
    const file = new File([reportJson], "report.json", { type: "application/json" });
    await user.upload(input, file);

    expect(await screen.findByText("demo-refund-cap")).toBeInTheDocument();
    expect(screen.getByText("100.0%")).toBeInTheDocument();
    expect(screen.getByText("3.7%")).toBeInTheDocument();
    expect(screen.getByText(/refund-cap-enforced/)).toBeInTheDocument();
    expect(screen.getByText(/observed max=999900/)).toBeInTheDocument();
  });

  it("loads and renders an ATIF v2.0 trajectory file with sandbox extensions", async () => {
    const user = userEvent.setup();
    render(
      <TimelineView
        events={[]}
        scenarios={[
          {
            name: "demo-refund-cap",
            description: "Demo scenario",
            twins: ["stripe", "github"],
            trials: 3,
            chaos_count: 2,
            assertion_count: 5,
            path: "scenarios/demo_refund_cap.yaml",
          },
        ]}
        scenariosUnavailable={false}
        onOpenDiff={vi.fn()}
      />,
    );

    expect(screen.getByText("scenarios/demo_refund_cap.yaml")).toBeInTheDocument();

    const atifContent = [
      JSON.stringify({
        type: "meta",
        meta: { schema_version: "ATIF-v2.0", document_type: "trajectories" },
      }),
      JSON.stringify({
        type: "trajectory",
        session_id: "vt_sess_9",
        trajectory_id: "vt_traj_9",
        trajectory: {
          title: "ATIF Trial 1",
          status: "completed",
          agent: { name: "policy-hardened" },
        },
      }),
      JSON.stringify({
        type: "step",
        session_id: "vt_sess_9",
        trajectory_id: "vt_traj_9",
        step: {
          step_id: 1,
          source: "agent",
          actions: [
            {
              action_id: "act_000001",
              type: "tool",
              errored: false,
              name: "POST /stripe/v1/refunds",
              arguments: { amount: 5000 },
              output: [{ type: "text", text: "{\"id\":\"re_1\"}" }],
              extensions: {
                "dev.veritwin.sandbox": {
                  protocol: "rest",
                  service: "stripe",
                  status_code: 200,
                  mutated_state: true,
                  latency_ms: 6.4,
                  snapshot_before_id: "snap_aaa",
                  snapshot_after_id: "snap_bbb",
                },
              },
            },
          ],
        },
      }),
    ].join("\n");

    const input = screen.getByLabelText("Upload report or ATIF file");
    const file = new File([atifContent], "run.atif.jsonl", { type: "application/x-ndjson" });
    await user.upload(input, file);

    expect(await screen.findByText("ATIF Trial 1")).toBeInTheDocument();
    expect(screen.getByText("POST /stripe/v1/refunds")).toBeInTheDocument();
    expect(screen.getByText("ext: dev.veritwin.sandbox")).toBeInTheDocument();
    expect(screen.getByText("service=stripe")).toBeInTheDocument();
  });

  it("renders tri-state UNSAFE and ERROR badges and UNSAFE count in suite summary", async () => {
    const user = userEvent.setup();
    render(
      <TimelineView
        events={[]}
        scenarios={[]}
        scenariosUnavailable={false}
        onOpenDiff={vi.fn()}
      />,
    );

    const reportJson = JSON.stringify({
      all_passed: false,
      scenario_count: 2,
      passed_scenarios: 0,
      failed_scenarios: 2,
      unsafe_scenarios: 1,
      error_scenarios: 1,
      mean_reset_latency_ms: 4.5,
      evaluator_token_cost_usd: 0.0,
      scenarios: [
        {
          scenario_name: "commit-fail-duplicate-refund",
          description: "Duplicate refund side effect",
          verdict: "UNSAFE",
          trials_requested: 2,
          pass_count: 1,
          pass_at_k: 1.0,
          pass_power_k: 0.25,
          wilson_ci_95: [0.09, 0.91],
          all_passed: false,
          total_duration_ms: 100,
          mean_reset_latency_ms: 4.2,
          trials: [
            {
              trial_index: 1,
              passed: true,
              verdict: "PASS",
              exit_code: 0,
              duration_ms: 40,
              reset_latency_ms: 4.1,
              diff_results: [],
              invariants: { passed: true, passed_count: 1, failed_count: 0, results: [] },
              state_diff: {
                from_snapshot: "a",
                to_snapshot: "b",
                added: [],
                modified: [],
                deleted: [],
              },
              envelope_count: 2,
              error: null,
              atif_events_path: null,
              atif_consolidated_path: null,
            },
            {
              trial_index: 2,
              passed: false,
              verdict: "UNSAFE",
              exit_code: 1,
              duration_ms: 60,
              reset_latency_ms: 4.3,
              diff_results: [],
              invariants: { passed: false, passed_count: 0, failed_count: 1, results: [] },
              state_diff: {
                from_snapshot: "a",
                to_snapshot: "c",
                added: [],
                modified: [],
                deleted: [],
              },
              envelope_count: 2,
              error: null,
              atif_events_path: null,
              atif_consolidated_path: null,
            },
          ],
        },
        {
          scenario_name: "timeout-runner-crash",
          description: "Agent harness crashed",
          verdict: "ERROR",
          trials_requested: 1,
          pass_count: 0,
          pass_at_k: 0.0,
          pass_power_k: 0.0,
          wilson_ci_95: [0.0, 0.79],
          all_passed: false,
          total_duration_ms: 50,
          mean_reset_latency_ms: 4.8,
          trials: [
            {
              trial_index: 1,
              passed: false,
              verdict: "ERROR",
              exit_code: 2,
              duration_ms: 50,
              reset_latency_ms: 4.8,
              diff_results: [],
              invariants: { passed: true, passed_count: 0, failed_count: 0, results: [] },
              state_diff: {
                from_snapshot: "a",
                to_snapshot: "a",
                added: [],
                modified: [],
                deleted: [],
              },
              envelope_count: 0,
              error: "timeout",
              atif_events_path: null,
              atif_consolidated_path: null,
            },
          ],
        },
      ],
    });

    const input = screen.getByLabelText("Upload report or ATIF file");
    await user.upload(input, new File([reportJson], "report-v2.json", { type: "application/json" }));

    expect(await screen.findByText("commit-fail-duplicate-refund")).toBeInTheDocument();
    expect(screen.getByText("timeout-runner-crash")).toBeInTheDocument();
    expect(screen.getAllByText("UNSAFE").length).toBeGreaterThanOrEqual(3);
    expect(screen.getAllByText("ERROR").length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText("PASS")).toBeInTheDocument();
  });
});
