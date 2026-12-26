import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { describe, expect, it, vi } from "vitest";
import { StateDiffView } from "@/components/StateDiffView";
import type { SnapshotInfo, StateDiffResponse } from "@/types/api";

const snapshots: SnapshotInfo[] = [
  {
    snapshot_id: "snap_000001_init",
    label: "initial",
    sha256: "aaa",
    created_at_ns: 1,
    size_bytes: 16384,
    parent_id: null,
    branch: "main",
  },
  {
    snapshot_id: "snap_000002_after",
    label: "after-refund",
    sha256: "bbb",
    created_at_ns: 2,
    size_bytes: 16896,
    parent_id: "snap_000001_init",
    branch: "main",
  },
];

const diff: StateDiffResponse = {
  from_snapshot: "snap_000001_init",
  to_snapshot: "snap_000002_after",
  added: [
    {
      table: "stripe_refunds",
      primary_key: ["re_123"],
      before: null,
      after: { id: "re_123", amount: 5000, status: "succeeded" },
    },
  ],
  modified: [
    {
      table: "stripe_charges",
      primary_key: ["ch_twin_001"],
      before: { id: "ch_twin_001", amount_refunded: 0 },
      after: { id: "ch_twin_001", amount_refunded: 5000 },
    },
  ],
  deleted: [
    {
      table: "github_labels",
      primary_key: [7],
      before: { id: 7, name: "temp" },
      after: null,
    },
  ],
};

describe("StateDiffView", () => {
  it("renders flat summary counters, grouped tables, PKs, and field diffs", async () => {
    const user = userEvent.setup();
    const onSwap = vi.fn();
    const onRestoreSnapshot = vi.fn<(id: string) => Promise<void>>().mockResolvedValue(undefined);
    const onChangeTableFilter = vi.fn();

    render(
      <StateDiffView
        snapshots={snapshots}
        branches={[
          {
            name: "main",
            head_snapshot_id: "snap_000002_after",
            created_from_snapshot_id: null,
            created_at_ns: 1,
          },
        ]}
        activeBranch="main"
        fromSnapshot="snap_000001_init"
        toSnapshot="snap_000002_after"
        tableFilter="all"
        diff={diff}
        loading={false}
        busy={false}
        onChangeFrom={vi.fn()}
        onChangeTo={vi.fn()}
        onSwap={onSwap}
        onChangeTableFilter={onChangeTableFilter}
        onCheckoutBranch={vi.fn().mockResolvedValue(undefined)}
        onRestoreSnapshot={onRestoreSnapshot}
      />,
    );

    expect(screen.getByRole("heading", { name: "stripe_refunds" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "stripe_charges" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "github_labels" })).toBeInTheDocument();
    expect(screen.getByText("re_123", { selector: "code" })).toBeInTheDocument();
    expect(screen.getByText("ch_twin_001", { selector: "code" })).toBeInTheDocument();
    expect(screen.getByText("amount_refunded")).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "Swap" }));
    expect(onSwap).toHaveBeenCalledTimes(1);

    await user.click(screen.getByRole("button", { name: "Restore" }));
    expect(onRestoreSnapshot).toHaveBeenCalledWith("snap_000002_after");

    await user.selectOptions(screen.getByLabelText("Filter diff by table"), "stripe_refunds");
    expect(onChangeTableFilter).toHaveBeenCalledWith("stripe_refunds");
  });
});
