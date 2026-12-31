import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { LiveFeedView } from "@/components/LiveFeedView";
import type { BoundaryEnvelope, ChaosRule } from "@/types/api";

const sampleEvents: BoundaryEnvelope[] = [
  {
    step_index: 1,
    timestamp_ns: 1_766_000_000_000_000_000,
    protocol: "rest",
    service: "stripe",
    method: "POST",
    path_or_tool: "/stripe/v1/refunds",
    request_headers: { authorization: "Bearer [REDACTED]" },
    request_body: { charge: "ch_1", amount: 5000 },
    status_code: 429,
    response_body: { error: { code: "rate_limit" } },
    latency_ms: 3.2,
    mutated_state: false,
    snapshot_before_id: "snap_001",
    snapshot_after_id: null,
    injected_faults: [
      {
        rule_id: "stripe-429-retry-test",
        action_type: "http_error",
        protocol: "rest",
        target: "POST /stripe/v1/refunds",
        call_number: 2,
        details: { status_code: 429 },
      },
    ],
  },
  {
    step_index: 2,
    timestamp_ns: 1_766_000_001_000_000_000,
    protocol: "mcp",
    service: "github",
    method: "tools/call",
    path_or_tool: "github_add_issue_comment",
    request_headers: { "mcp-protocol-version": "2026-07-28" },
    request_body: { issue_number: 42, body: "Done" },
    status_code: 200,
    response_body: { id: 99, body: "Done" },
    latency_ms: 5.5,
    mutated_state: true,
    snapshot_before_id: "snap_001",
    snapshot_after_id: "snap_002",
    injected_faults: [],
  },
];

describe("LiveFeedView", () => {
  it("filters events by protocol, service, faults-only, and opens diff", async () => {
    const user = userEvent.setup();
    const onOpenDiff = vi.fn();
    const onAddChaosRule = vi.fn<(rule: ChaosRule) => Promise<void>>().mockResolvedValue(undefined);

    render(
      <LiveFeedView
        events={sampleEvents}
        chaosRules={[]}
        twins={["stripe", "github"]}
        onClearJournal={vi.fn().mockResolvedValue(undefined)}
        onOpenDiff={onOpenDiff}
        onAddChaosRule={onAddChaosRule}
        onDeleteChaosRule={vi.fn().mockResolvedValue(undefined)}
        onResetChaosCounters={vi.fn().mockResolvedValue(undefined)}
      />,
    );

    // Default selects the latest event (step 2 with before & after snapshots)
    await user.click(screen.getByRole("button", { name: "Open diff" }));
    expect(onOpenDiff).toHaveBeenCalledWith("snap_001", "snap_002");

    // Filter by faults only
    await user.click(screen.getByLabelText("Faults only"));
    expect(screen.getByText("1 / 2 events")).toBeInTheDocument();
    expect(screen.getByText(/Injected faults \(1\)/)).toBeInTheDocument();
    expect(screen.getByText("stripe-429-retry-test")).toBeInTheDocument();

    // Filter by MCP protocol yields 0 when combined with faults-only
    await user.selectOptions(screen.getByLabelText("Filter by protocol"), "mcp");
    expect(screen.getByText("0 / 2 events")).toBeInTheDocument();

    // Quick preset button adds Stripe 429 rule
    await user.click(screen.getByRole("button", { name: "Add Stripe 429" }));
    expect(onAddChaosRule).toHaveBeenCalledTimes(1);
    expect(onAddChaosRule.mock.calls[0][0].id).toBe("stripe-429-retry-test");

    // Quick preset button adds Stripe commit-then-fail 500 rule
    await user.click(screen.getByRole("button", { name: "Add commit-then-fail 500" }));
    expect(onAddChaosRule).toHaveBeenCalledTimes(2);
    expect(onAddChaosRule.mock.calls[1][0].action.type).toBe("commit_then_fail");
    expect(onAddChaosRule.mock.calls[1][0].match.path_glob).toBe("/stripe/v1/refunds*");
  });
});
