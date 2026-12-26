import { ArrowLeftRight, Database, RotateCcw } from "lucide-react";
import { useMemo } from "react";
import { StatusBadge } from "@/components/StatusBadge";
import {
  formatBytes,
  formatPrimaryKey,
  formatScalar,
  formatShortId,
  valuesEqual,
} from "@/lib/format";
import type { BranchInfo, RowChange, SnapshotInfo, StateDiffResponse } from "@/types/api";

interface StateDiffViewProps {
  snapshots: SnapshotInfo[];
  branches: BranchInfo[];
  activeBranch: string;
  fromSnapshot: string;
  toSnapshot: string;
  tableFilter: string;
  diff: StateDiffResponse | null;
  loading: boolean;
  busy: boolean;
  onChangeFrom: (id: string) => void;
  onChangeTo: (id: string) => void;
  onSwap: () => void;
  onChangeTableFilter: (table: string) => void;
  onCheckoutBranch: (name: string) => Promise<void>;
  onRestoreSnapshot: (id: string) => Promise<void>;
}

interface TaggedChange {
  kind: "added" | "modified" | "deleted";
  change: RowChange;
}

interface FieldDiffRow {
  field: string;
  before: unknown;
  after: unknown;
  changed: boolean;
}

function computeFieldRows(kind: TaggedChange["kind"], change: RowChange): FieldDiffRow[] {
  const keys = new Set<string>();
  if (change.before) Object.keys(change.before).forEach((k) => keys.add(k));
  if (change.after) Object.keys(change.after).forEach((k) => keys.add(k));

  return Array.from(keys)
    .sort()
    .map((field) => {
      const before = change.before ? change.before[field] : undefined;
      const after = change.after ? change.after[field] : undefined;
      const changed = kind !== "modified" || !valuesEqual(before, after);
      return { field, before, after, changed };
    });
}

export function StateDiffView({
  snapshots,
  branches,
  activeBranch,
  fromSnapshot,
  toSnapshot,
  tableFilter,
  diff,
  loading,
  busy,
  onChangeFrom,
  onChangeTo,
  onSwap,
  onChangeTableFilter,
  onCheckoutBranch,
  onRestoreSnapshot,
}: StateDiffViewProps) {
  const allTables = useMemo(() => {
    if (!diff) return [];
    const set = new Set<string>();
    for (const c of diff.added) set.add(c.table);
    for (const c of diff.modified) set.add(c.table);
    for (const c of diff.deleted) set.add(c.table);
    return Array.from(set).sort();
  }, [diff]);

  const groupedByTable = useMemo(() => {
    if (!diff) return [];
    const map = new Map<string, TaggedChange[]>();
    const addEntry = (kind: TaggedChange["kind"], change: RowChange) => {
      if (tableFilter !== "all" && change.table !== tableFilter) return;
      const list = map.get(change.table) ?? [];
      list.push({ kind, change });
      map.set(change.table, list);
    };
    diff.added.forEach((c) => addEntry("added", c));
    diff.modified.forEach((c) => addEntry("modified", c));
    diff.deleted.forEach((c) => addEntry("deleted", c));
    return Array.from(map.entries()).sort(([a], [b]) => a.localeCompare(b));
  }, [diff, tableFilter]);

  const visibleCounts = useMemo(() => {
    let added = 0;
    let modified = 0;
    let deleted = 0;
    for (const [, entries] of groupedByTable) {
      for (const entry of entries) {
        if (entry.kind === "added") added += 1;
        else if (entry.kind === "modified") modified += 1;
        else deleted += 1;
      }
    }
    return { added, modified, deleted };
  }, [groupedByTable]);

  const formatSnapshotOption = (snap: SnapshotInfo) => {
    const labelPart = snap.label ? ` (${snap.label})` : "";
    return `${formatShortId(snap.snapshot_id, 18)}${labelPart} · ${formatBytes(snap.size_bytes)}`;
  };

  return (
    <div className="h-full flex flex-col min-h-0">
      {/* Selector toolbar */}
      <div className="shrink-0 border-b border-[#DFE3EA] bg-[#FFFFFF] px-3 py-2 flex flex-wrap items-end gap-2">
        <label className="block space-y-0.5 min-w-[180px] flex-1 max-w-[280px]">
          <span className="text-[11px] font-medium text-[#505A6B]">From snapshot</span>
          <select
            aria-label="From snapshot"
            value={fromSnapshot}
            onChange={(e) => onChangeFrom(e.target.value)}
            className="w-full h-7 px-2 text-[11.5px] font-mono border border-[#D0D7E2] bg-[#FFFFFF] text-[#141923] rounded-[2px]"
          >
            {snapshots.length === 0 ? <option value="">No snapshots</option> : null}
            {snapshots.map((snap) => (
              <option key={snap.snapshot_id} value={snap.snapshot_id}>
                {formatSnapshotOption(snap)}
              </option>
            ))}
          </select>
        </label>

        <button
          type="button"
          onClick={onSwap}
          disabled={!fromSnapshot || !toSnapshot}
          title="Swap snapshots"
          className="inline-flex items-center gap-1 h-7 px-2.5 text-[12px] font-medium border border-[#D0D7E2] bg-[#FFFFFF] text-[#141923] hover:bg-[#F0F2F6] disabled:opacity-50 rounded-[2px] cursor-pointer"
        >
          <ArrowLeftRight className="h-3.5 w-3.5 text-[#505A6B]" aria-hidden="true" />
          Swap
        </button>

        <label className="block space-y-0.5 min-w-[180px] flex-1 max-w-[280px]">
          <span className="text-[11px] font-medium text-[#505A6B]">To snapshot</span>
          <select
            aria-label="To snapshot"
            value={toSnapshot}
            onChange={(e) => onChangeTo(e.target.value)}
            className="w-full h-7 px-2 text-[11.5px] font-mono border border-[#D0D7E2] bg-[#FFFFFF] text-[#141923] rounded-[2px]"
          >
            {snapshots.length === 0 ? <option value="">No snapshots</option> : null}
            {snapshots.map((snap) => (
              <option key={snap.snapshot_id} value={snap.snapshot_id}>
                {formatSnapshotOption(snap)}
              </option>
            ))}
          </select>
        </label>

        <label className="block space-y-0.5 min-w-[140px]">
          <span className="text-[11px] font-medium text-[#505A6B]">Table filter</span>
          <select
            aria-label="Filter diff by table"
            value={tableFilter}
            onChange={(e) => onChangeTableFilter(e.target.value)}
            className="w-full h-7 px-2 text-[12px] font-mono border border-[#D0D7E2] bg-[#FFFFFF] text-[#141923] rounded-[2px]"
          >
            <option value="all">All tables</option>
            {allTables.map((table) => (
              <option key={table} value={table}>
                {table}
              </option>
            ))}
          </select>
        </label>

        <label className="block space-y-0.5 min-w-[130px]">
          <span className="text-[11px] font-medium text-[#505A6B]">Branch</span>
          <select
            aria-label="Active branch"
            value={activeBranch}
            disabled={busy || branches.length === 0}
            onChange={(e) => void onCheckoutBranch(e.target.value)}
            className="w-full h-7 px-2 text-[12px] font-mono border border-[#D0D7E2] bg-[#FFFFFF] text-[#141923] rounded-[2px] disabled:opacity-50"
          >
            {branches.length === 0 ? (
              <option value={activeBranch}>{activeBranch || "main"}</option>
            ) : (
              branches.map((branch) => (
                <option key={branch.name} value={branch.name}>
                  {branch.name}
                </option>
              ))
            )}
          </select>
        </label>

        <button
          type="button"
          disabled={busy || !toSnapshot}
          onClick={() => {
            if (toSnapshot) void onRestoreSnapshot(toSnapshot);
          }}
          className="inline-flex items-center gap-1.5 h-7 px-2.5 text-[12px] font-medium border border-[#D0D7E2] bg-[#FFFFFF] text-[#141923] hover:bg-[#F0F2F6] disabled:opacity-50 rounded-[2px] cursor-pointer"
        >
          <RotateCcw className="h-3.5 w-3.5 text-[#505A6B]" aria-hidden="true" />
          Restore
        </button>
      </div>

      {/* Flat summary counters */}
      <div className="shrink-0 grid grid-cols-3 border-b border-[#DFE3EA] bg-[#F7F8FA] divide-x divide-[#DFE3EA]">
        <div className="px-3 py-2 flex items-center justify-between">
          <span className="text-[12px] font-medium text-[#505A6B]">Added</span>
          <span className="font-mono tabular-nums text-[14px] font-semibold text-[#15803D] bg-[#ECFDF3] border border-[#BBF7D0] px-2 py-0.5 rounded-[2px]">
            {visibleCounts.added}
          </span>
        </div>
        <div className="px-3 py-2 flex items-center justify-between">
          <span className="text-[12px] font-medium text-[#505A6B]">Modified</span>
          <span className="font-mono tabular-nums text-[14px] font-semibold text-[#B45309] bg-[#FFFBEB] border border-[#FDE68A] px-2 py-0.5 rounded-[2px]">
            {visibleCounts.modified}
          </span>
        </div>
        <div className="px-3 py-2 flex items-center justify-between">
          <span className="text-[12px] font-medium text-[#505A6B]">Deleted</span>
          <span className="font-mono tabular-nums text-[14px] font-semibold text-[#B91C1C] bg-[#FEF2F2] border border-[#FECACA] px-2 py-0.5 rounded-[2px]">
            {visibleCounts.deleted}
          </span>
        </div>
      </div>

      {/* Grouped-by-table row diffs */}
      <div className="flex-1 min-h-0 overflow-y-auto p-3 space-y-3 bg-[#F7F8FA]">
        {loading ? (
          <div className="border border-[#DFE3EA] bg-[#FFFFFF] p-6 text-center text-[12px] text-[#687385]">
            Computing row-level SQLite diff...
          </div>
        ) : !fromSnapshot || !toSnapshot ? (
          <div className="border border-[#DFE3EA] bg-[#FFFFFF] p-6 text-center text-[12px] text-[#687385]">
            Capture at least one snapshot or select a From and To snapshot to inspect state changes.
          </div>
        ) : groupedByTable.length === 0 ? (
          <div className="border border-[#DFE3EA] bg-[#FFFFFF] p-6 text-center space-y-1">
            <Database className="h-4 w-4 text-[#687385] mx-auto" aria-hidden="true" />
            <p className="text-[13px] font-medium text-[#141923]">No row differences</p>
            <p className="text-[12px] text-[#687385] font-mono">
              {formatShortId(fromSnapshot, 18)} vs {formatShortId(toSnapshot, 18)}
            </p>
          </div>
        ) : (
          groupedByTable.map(([table, entries]) => (
            <section key={table} className="border border-[#DFE3EA] bg-[#FFFFFF]">
              <header className="flex items-center justify-between px-3 py-2 border-b border-[#DFE3EA] bg-[#F7F8FA]">
                <h2 className="font-mono text-[12.5px] font-semibold text-[#141923]">{table}</h2>
                <span className="font-mono tabular-nums text-[11px] text-[#505A6B]">
                  {entries.length} {entries.length === 1 ? "row" : "rows"}
                </span>
              </header>

              <div className="divide-y divide-[#DFE3EA]">
                {entries.map(({ kind, change }) => {
                  const pkLabel = formatPrimaryKey(change.primary_key);
                  const fieldRows = computeFieldRows(kind, change);
                  const visibleRows =
                    kind === "modified" ? fieldRows.filter((r) => r.changed) : fieldRows;
                  const badgeTone =
                    kind === "added" ? "ok" : kind === "modified" ? "warn" : "err";
                  const rowTint =
                    kind === "added"
                      ? "bg-[#ECFDF3]"
                      : kind === "modified"
                        ? "bg-[#FFFBEB]"
                        : "bg-[#FEF2F2]";

                  return (
                    <div key={`${table}-${kind}-${pkLabel}`} className="p-2.5 space-y-2">
                      <div className="flex items-center gap-2 flex-wrap">
                        <StatusBadge tone={badgeTone}>{kind}</StatusBadge>
                        <span className="font-mono text-[11.5px] text-[#505A6B]">pk</span>
                        <code className="font-mono text-[12px] font-medium text-[#141923] bg-[#F0F2F6] border border-[#D0D7E2] px-1.5 py-0.5 rounded-[2px]">
                          {pkLabel}
                        </code>
                      </div>

                      <div className="overflow-x-auto border border-[#D0D7E2] rounded-[2px]">
                        <table className="w-full border-collapse text-left text-[11.5px]">
                          <thead className="bg-[#F0F2F6] border-b border-[#D0D7E2] text-[#505A6B]">
                            <tr>
                              <th className="py-1 px-2 font-medium w-44">Field</th>
                              {kind !== "added" ? (
                                <th className="py-1 px-2 font-medium">Before</th>
                              ) : null}
                              {kind !== "deleted" ? (
                                <th className="py-1 px-2 font-medium">After</th>
                              ) : null}
                            </tr>
                          </thead>
                          <tbody className="divide-y divide-[#DFE3EA]">
                            {visibleRows.map((row) => (
                              <tr key={row.field} className={kind === "modified" ? "bg-[#FFFFFF]" : rowTint}>
                                <td className="py-1 px-2 font-mono font-medium text-[#141923] align-top">
                                  {row.field}
                                </td>
                                {kind !== "added" ? (
                                  <td
                                    className={`py-1 px-2 font-mono align-top break-all ${
                                      kind === "modified"
                                        ? "bg-[#FEF2F2] text-[#B91C1C]"
                                        : "text-[#B91C1C]"
                                    }`}
                                  >
                                    {formatScalar(row.before)}
                                  </td>
                                ) : null}
                                {kind !== "deleted" ? (
                                  <td
                                    className={`py-1 px-2 font-mono align-top break-all ${
                                      kind === "modified"
                                        ? "bg-[#ECFDF3] text-[#15803D]"
                                        : "text-[#15803D]"
                                    }`}
                                  >
                                    {formatScalar(row.after)}
                                  </td>
                                ) : null}
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    </div>
                  );
                })}
              </div>
            </section>
          ))
        )}
      </div>
    </div>
  );
}
