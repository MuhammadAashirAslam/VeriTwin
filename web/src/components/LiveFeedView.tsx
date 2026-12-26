import { AlertTriangle, GitCompare, Search, Trash2 } from "lucide-react";
import { useMemo, useState } from "react";
import { ChaosPanel } from "@/components/ChaosPanel";
import { CodeWell } from "@/components/CodeWell";
import { protocolTone, StatusBadge, statusCodeTone } from "@/components/StatusBadge";
import { formatLatency, formatShortId, formatTimestampNs } from "@/lib/format";
import type { BoundaryEnvelope, ChaosRule } from "@/types/api";

interface LiveFeedViewProps {
  events: BoundaryEnvelope[];
  chaosRules: ChaosRule[];
  twins: string[];
  onClearJournal: () => Promise<void>;
  onOpenDiff: (fromSnapshot: string, toSnapshot: string) => void;
  onAddChaosRule: (rule: ChaosRule) => Promise<void>;
  onDeleteChaosRule: (ruleId: string) => Promise<void>;
  onResetChaosCounters: () => Promise<void>;
  busy?: boolean;
}

export function LiveFeedView({
  events,
  chaosRules,
  twins,
  onClearJournal,
  onOpenDiff,
  onAddChaosRule,
  onDeleteChaosRule,
  onResetChaosCounters,
  busy = false,
}: LiveFeedViewProps) {
  const [serviceFilter, setServiceFilter] = useState("all");
  const [protocolFilter, setProtocolFilter] = useState<"all" | "rest" | "mcp">("all");
  const [faultsOnly, setFaultsOnly] = useState(false);
  const [searchQuery, setSearchQuery] = useState("");
  const [selectedStep, setSelectedStep] = useState<number | null>(null);

  const serviceOptions = useMemo(() => {
    const names = new Set<string>(twins);
    for (const evt of events) names.add(evt.service);
    return Array.from(names).sort();
  }, [events, twins]);

  const filteredEvents = useMemo(() => {
    const query = searchQuery.trim().toLowerCase();
    return events.filter((evt) => {
      if (serviceFilter !== "all" && evt.service.toLowerCase() !== serviceFilter.toLowerCase()) {
        return false;
      }
      if (protocolFilter !== "all" && evt.protocol !== protocolFilter) {
        return false;
      }
      if (faultsOnly && evt.injected_faults.length === 0 && evt.status_code < 400) {
        return false;
      }
      if (query) {
        const haystack = `${evt.service} ${evt.method} ${evt.path_or_tool} ${evt.status_code}`.toLowerCase();
        if (!haystack.includes(query)) return false;
      }
      return true;
    });
  }, [events, serviceFilter, protocolFilter, faultsOnly, searchQuery]);

  const selectedEvent = useMemo(() => {
    if (selectedStep !== null) {
      const match = filteredEvents.find((evt) => evt.step_index === selectedStep);
      if (match) return match;
    }
    return filteredEvents.length > 0 ? filteredEvents[filteredEvents.length - 1] : null;
  }, [filteredEvents, selectedStep]);

  const hasDiffRange = Boolean(
    selectedEvent?.snapshot_before_id && selectedEvent?.snapshot_after_id,
  );

  return (
    <div className="h-full flex flex-col min-h-0">
      {/* Filter toolbar */}
      <div className="shrink-0 flex flex-wrap items-center justify-between gap-2 border-b border-[#DFE3EA] bg-[#FFFFFF] px-3 py-2">
        <div className="flex flex-wrap items-center gap-2">
          <div className="relative">
            <Search
              className="h-3.5 w-3.5 text-[#687385] absolute left-2 top-1/2 -translate-y-1/2 pointer-events-none"
              aria-hidden="true"
            />
            <input
              type="search"
              aria-label="Search events"
              value={searchQuery}
              onChange={(e) => setSearchQuery(e.target.value)}
              placeholder="Filter path, tool, status..."
              className="h-7 w-52 pl-7 pr-2 text-[12px] border border-[#D0D7E2] bg-[#FFFFFF] text-[#141923] placeholder:text-[#687385] rounded-[2px]"
            />
          </div>

          <select
            aria-label="Filter by service"
            value={serviceFilter}
            onChange={(e) => setServiceFilter(e.target.value)}
            className="h-7 px-2 text-[12px] border border-[#D0D7E2] bg-[#FFFFFF] text-[#141923] rounded-[2px]"
          >
            <option value="all">All services</option>
            {serviceOptions.map((svc) => (
              <option key={svc} value={svc}>
                {svc}
              </option>
            ))}
          </select>

          <select
            aria-label="Filter by protocol"
            value={protocolFilter}
            onChange={(e) => setProtocolFilter(e.target.value as "all" | "rest" | "mcp")}
            className="h-7 px-2 text-[12px] border border-[#D0D7E2] bg-[#FFFFFF] text-[#141923] rounded-[2px]"
          >
            <option value="all">All protocols</option>
            <option value="rest">REST</option>
            <option value="mcp">MCP</option>
          </select>

          <label className="inline-flex items-center gap-1.5 h-7 px-2 border border-[#D0D7E2] bg-[#F7F8FA] text-[12px] text-[#141923] rounded-[2px] cursor-pointer select-none">
            <input
              type="checkbox"
              checked={faultsOnly}
              onChange={(e) => setFaultsOnly(e.target.checked)}
              className="accent-[#1D4ED8]"
            />
            <span>Faults only</span>
          </label>
        </div>

        <div className="flex items-center gap-2">
          <span className="font-mono tabular-nums text-[11.5px] text-[#687385]">
            {filteredEvents.length} / {events.length} events
          </span>
          <button
            type="button"
            disabled={busy || events.length === 0}
            onClick={() => void onClearJournal()}
            className="inline-flex items-center gap-1 h-7 px-2 text-[12px] font-medium border border-[#D0D7E2] bg-[#FFFFFF] text-[#505A6B] hover:text-[#B91C1C] hover:border-[#FECACA] hover:bg-[#FEF2F2] disabled:opacity-50 rounded-[2px] cursor-pointer"
          >
            <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
            Clear journal
          </button>
        </div>
      </div>

      {/* Master-detail split */}
      <div className="flex-1 min-h-0 grid grid-cols-1 lg:grid-cols-[minmax(0,1.35fr)_minmax(340px,1fr)] divide-y lg:divide-y-0 lg:divide-x divide-[#DFE3EA]">
        {/* Left: dense tabular stream */}
        <div className="min-h-0 overflow-auto bg-[#FFFFFF]">
          {filteredEvents.length === 0 ? (
            <div className="h-full min-h-[200px] flex flex-col items-center justify-center p-6 text-center">
              <p className="text-[13px] font-medium text-[#141923]">
                {events.length === 0
                  ? "No boundary events recorded yet"
                  : "No events match active filters"}
              </p>
              <p className="mt-1 text-[12px] text-[#687385] max-w-sm">
                {events.length === 0
                  ? "Point a Stripe, GitHub, or MCP client at this VeriTwin server to stream requests and mutations live."
                  : "Adjust the service, protocol, fault toggle, or search query to widen the stream."}
              </p>
            </div>
          ) : (
            <table className="w-full table-fixed border-collapse text-left text-[12px]">
              <thead className="sticky top-0 z-10 bg-[#F7F8FA] border-b border-[#DFE3EA] text-[#505A6B]">
                <tr>
                  <th className="py-1.5 px-1.5 font-medium w-[34px]">#</th>
                  <th className="py-1.5 px-1.5 font-medium w-[86px]">Time</th>
                  <th className="py-1.5 px-1.5 font-medium w-[48px]">Proto</th>
                  <th className="py-1.5 px-1.5 font-medium w-[66px]">Service</th>
                  <th className="py-1.5 px-1.5 font-medium">Method / Path or Tool</th>
                  <th className="py-1.5 px-1.5 font-medium w-[50px] text-right">Status</th>
                  <th className="py-1.5 px-1.5 font-medium w-[66px] text-right">Latency</th>
                  <th className="py-1.5 px-1.5 font-medium w-[78px] text-right">Flags</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[#DFE3EA]">
                {filteredEvents.map((evt) => {
                  const isSelected = selectedEvent?.step_index === evt.step_index;
                  const hasFault = evt.injected_faults.length > 0;
                  const hasInjection = evt.injected_faults.some(
                    (f) => f.action_type === "mutate_response_field",
                  );
                  return (
                    <tr
                      key={evt.step_index}
                      onClick={() => setSelectedStep(evt.step_index)}
                      aria-selected={isSelected}
                      className={`cursor-pointer ${
                        isSelected
                          ? "bg-[#EFF6FF] text-[#141923]"
                          : "bg-[#FFFFFF] hover:bg-[#F7F8FA] text-[#141923]"
                      }`}
                    >
                      <td className="py-1.5 px-1.5 font-mono tabular-nums text-[11.5px] text-[#687385] truncate">
                        {evt.step_index}
                      </td>
                      <td className="py-1.5 px-1.5 font-mono tabular-nums text-[11px] text-[#687385] whitespace-nowrap truncate">
                        {formatTimestampNs(evt.timestamp_ns)}
                      </td>
                      <td className="py-1.5 px-1.5">
                        <StatusBadge tone={protocolTone(evt.protocol)} mono>
                          {evt.protocol}
                        </StatusBadge>
                      </td>
                      <td className="py-1.5 px-1.5 text-[#141923] font-medium whitespace-nowrap truncate">
                        {evt.service}
                      </td>
                      <td
                        className="py-1.5 px-1.5 font-mono text-[11.5px] truncate"
                        title={`${evt.method} ${evt.path_or_tool}`}
                      >
                        <span className="text-[#505A6B] mr-1">{evt.method}</span>
                        <span className="text-[#141923]">{evt.path_or_tool}</span>
                      </td>
                      <td className="py-1.5 px-1.5 text-right">
                        <StatusBadge tone={statusCodeTone(evt.status_code)} mono>
                          {evt.status_code}
                        </StatusBadge>
                      </td>
                      <td className="py-1.5 px-1.5 text-right font-mono tabular-nums text-[11px] text-[#505A6B] whitespace-nowrap">
                        {formatLatency(evt.latency_ms)}
                      </td>
                      <td className="py-1.5 px-1.5 text-right whitespace-nowrap">
                        <div className="inline-flex items-center gap-1 justify-end">
                          {evt.mutated_state ? (
                            <StatusBadge tone="accent">mut</StatusBadge>
                          ) : null}
                          {hasFault ? (
                            <StatusBadge tone={hasInjection ? "err" : "warn"}>
                              {hasInjection ? "inj" : "chaos"}
                            </StatusBadge>
                          ) : null}
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
        </div>

        {/* Right: inspector pane */}
        <aside className="min-h-0 overflow-y-auto bg-[#F7F8FA] p-3 space-y-3">
          {!selectedEvent ? (
            <div className="border border-[#DFE3EA] bg-[#FFFFFF] p-4 text-[12px] text-[#687385]">
              Select a recorded call to inspect its headers, payload, faults, and snapshot range.
            </div>
          ) : (
            <>
              <div className="border border-[#DFE3EA] bg-[#FFFFFF] p-3 space-y-2">
                <div className="flex items-start justify-between gap-2">
                  <div className="min-w-0">
                    <div className="flex items-center gap-1.5 flex-wrap">
                      <span className="font-mono tabular-nums text-[11.5px] text-[#687385]">
                        Step {selectedEvent.step_index}
                      </span>
                      <StatusBadge tone={protocolTone(selectedEvent.protocol)} mono>
                        {selectedEvent.protocol}
                      </StatusBadge>
                      <StatusBadge tone={statusCodeTone(selectedEvent.status_code)} mono>
                        {selectedEvent.status_code}
                      </StatusBadge>
                      {selectedEvent.mutated_state ? (
                        <StatusBadge tone="accent">State mutated</StatusBadge>
                      ) : null}
                    </div>
                    <h2 className="mt-1 font-mono text-[12.5px] font-semibold text-[#141923] break-all">
                      {selectedEvent.method} {selectedEvent.path_or_tool}
                    </h2>
                  </div>

                  <button
                    type="button"
                    disabled={!hasDiffRange}
                    onClick={() => {
                      if (selectedEvent.snapshot_before_id && selectedEvent.snapshot_after_id) {
                        onOpenDiff(
                          selectedEvent.snapshot_before_id,
                          selectedEvent.snapshot_after_id,
                        );
                      }
                    }}
                    title={
                      hasDiffRange
                        ? "Inspect SQLite diff between pre- and post-call snapshots"
                        : "Requires auto-snapshot mutations to capture both before and after snapshots"
                    }
                    className="shrink-0 inline-flex items-center gap-1.5 h-7 px-2.5 text-[12px] font-medium border border-[#1D4ED8] bg-[#EFF6FF] text-[#1D4ED8] hover:bg-[#DBEAFE] disabled:opacity-45 disabled:border-[#D0D7E2] disabled:bg-[#F7F8FA] disabled:text-[#687385] rounded-[2px] cursor-pointer whitespace-nowrap"
                  >
                    <GitCompare className="h-3.5 w-3.5" aria-hidden="true" />
                    Open diff
                  </button>
                </div>

                <dl className="grid grid-cols-2 sm:grid-cols-4 gap-2 border-t border-[#DFE3EA] pt-2 text-[11.5px]">
                  <div>
                    <dt className="text-[#687385]">Service</dt>
                    <dd className="font-medium text-[#141923]">{selectedEvent.service}</dd>
                  </div>
                  <div>
                    <dt className="text-[#687385]">Latency</dt>
                    <dd className="font-mono tabular-nums text-[#141923]">
                      {formatLatency(selectedEvent.latency_ms)}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-[#687385]">Snapshot before</dt>
                    <dd
                      className="font-mono text-[#141923] truncate"
                      title={selectedEvent.snapshot_before_id ?? undefined}
                    >
                      {formatShortId(selectedEvent.snapshot_before_id, 18)}
                    </dd>
                  </div>
                  <div>
                    <dt className="text-[#687385]">Snapshot after</dt>
                    <dd
                      className="font-mono text-[#141923] truncate"
                      title={selectedEvent.snapshot_after_id ?? undefined}
                    >
                      {formatShortId(selectedEvent.snapshot_after_id, 18)}
                    </dd>
                  </div>
                </dl>
              </div>

              {selectedEvent.injected_faults.length > 0 ? (
                <div
                  role="alert"
                  className="border border-[#FDE68A] bg-[#FFFBEB] p-2.5 space-y-1.5"
                >
                  <div className="flex items-center gap-1.5 text-[12px] font-medium text-[#B45309]">
                    <AlertTriangle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
                    <span>
                      Injected faults ({selectedEvent.injected_faults.length})
                    </span>
                  </div>
                  <ul className="space-y-1">
                    {selectedEvent.injected_faults.map((fault, idx) => {
                      const isInjection = fault.action_type === "mutate_response_field";
                      return (
                        <li
                          key={`${fault.rule_id}-${idx}`}
                          className={`border px-2 py-1 text-[11.5px] font-mono ${
                            isInjection
                              ? "border-[#FECACA] bg-[#FEF2F2] text-[#B91C1C]"
                              : "border-[#FDE68A] bg-[#FFFFFF] text-[#B45309]"
                          }`}
                        >
                          <span className="font-semibold">{fault.rule_id}</span>
                          <span className="mx-1.5">·</span>
                          <span>{fault.action_type}</span>
                          <span className="mx-1.5">·</span>
                          <span>call #{fault.call_number}</span>
                        </li>
                      );
                    })}
                  </ul>
                </div>
              ) : null}

              <CodeWell
                label="Request headers"
                value={selectedEvent.request_headers}
                maxHeightClass="max-h-36"
              />
              <CodeWell
                label="Request body"
                value={selectedEvent.request_body}
                maxHeightClass="max-h-48"
              />
              <CodeWell
                label="Response payload"
                value={selectedEvent.response_body}
                maxHeightClass="max-h-64"
              />
            </>
          )}
        </aside>
      </div>

      <ChaosPanel
        rules={chaosRules}
        twins={twins}
        onAddRule={onAddChaosRule}
        onDeleteRule={onDeleteChaosRule}
        onResetCounters={onResetChaosCounters}
        busy={busy}
      />
    </div>
  );
}
