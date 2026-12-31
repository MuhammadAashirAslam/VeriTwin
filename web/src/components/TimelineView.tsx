import {
  AlertTriangle,
  CheckCircle2,
  FileJson,
  GitCompare,
  Upload,
  XCircle,
} from "lucide-react";
import { useRef, useState } from "react";
import { CodeWell } from "@/components/CodeWell";
import { ErrorBanner } from "@/components/ErrorBanner";
import { protocolTone, StatusBadge, statusCodeTone, verdictTone } from "@/components/StatusBadge";
import {
  formatIsoShort,
  formatLatency,
  formatPercent,
  formatShortId,
  formatTimestampNs,
} from "@/lib/format";
import {
  countSuiteVerdicts,
  parseUploadedArtifact,
  resolveScenarioVerdict,
  resolveTrialVerdict,
  type LoadedArtifact,
} from "@/lib/parsers";
import type { BoundaryEnvelope, ScenarioReport, ScenarioSummary, Verdict } from "@/types/api";

interface TimelineViewProps {
  events: BoundaryEnvelope[];
  scenarios: ScenarioSummary[];
  scenariosUnavailable: boolean;
  onOpenDiff: (fromSnapshot: string, toSnapshot: string) => void;
}

function WilsonBar({
  point,
  ciLow,
  ciHigh,
  verdict,
}: {
  point: number;
  ciLow: number;
  ciHigh: number;
  verdict: Verdict;
}) {
  const clampedLow = Math.max(0, Math.min(1, ciLow));
  const clampedHigh = Math.max(clampedLow, Math.min(1, ciHigh));
  const clampedPoint = Math.max(0, Math.min(1, point));

  const rangeClass =
    verdict === "PASS"
      ? "bg-[#BBF7D0]"
      : verdict === "UNSAFE"
        ? "bg-[#FCA5A5]"
        : verdict === "ERROR"
          ? "bg-[#FDE68A]"
          : "bg-[#FECACA]";
  const markerClass =
    verdict === "PASS"
      ? "bg-[#15803D]"
      : verdict === "UNSAFE"
        ? "bg-[#991B1B]"
        : verdict === "ERROR"
          ? "bg-[#B45309]"
          : "bg-[#B91C1C]";

  return (
    <div className="space-y-1 min-w-[140px]">
      <div className="relative h-2.5 bg-[#F0F2F6] border border-[#D0D7E2]">
        <div
          className={`absolute top-0 bottom-0 ${rangeClass}`}
          style={{
            left: `${clampedLow * 100}%`,
            width: `${Math.max(2, (clampedHigh - clampedLow) * 100)}%`,
          }}
        />
        <div
          className={`absolute top-0 bottom-0 w-0.5 ${markerClass}`}
          style={{ left: `calc(${clampedPoint * 100}% - 1px)` }}
        />
      </div>
      <div className="flex justify-between font-mono tabular-nums text-[10.5px] text-[#687385]">
        <span>{formatPercent(clampedLow, 0)}</span>
        <span className="text-[#141923]">{formatPercent(clampedPoint, 0)}</span>
        <span>{formatPercent(clampedHigh, 0)}</span>
      </div>
    </div>
  );
}

function trialChipClasses(verdict: Verdict): string {
  switch (verdict) {
    case "PASS":
      return "border-[#BBF7D0] bg-[#ECFDF3] text-[#15803D]";
    case "UNSAFE":
      return "border-[#FCA5A5] bg-[#FEE2E2] text-[#991B1B]";
    case "ERROR":
      return "border-[#FDE68A] bg-[#FFFBEB] text-[#B45309]";
    case "FAIL":
    default:
      return "border-[#FECACA] bg-[#FEF2F2] text-[#B91C1C]";
  }
}

function ScenarioReportCard({ scenario }: { scenario: ScenarioReport }) {
  const verdict = resolveScenarioVerdict(scenario);
  const failedInvariants = scenario.trials.flatMap((trial) =>
    trial.invariants.results
      .filter((r) => !r.passed)
      .map((result) => ({ trialIndex: trial.trial_index, result })),
  );

  return (
    <div className="border border-[#DFE3EA] bg-[#FFFFFF] p-3 space-y-2.5">
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <div className="flex items-center gap-2">
            <h4 className="font-mono text-[12.5px] font-semibold text-[#141923]">
              {scenario.scenario_name}
            </h4>
            <StatusBadge tone={verdictTone(verdict)}>{verdict}</StatusBadge>
          </div>
          {scenario.description ? (
            <p className="mt-0.5 text-[11.5px] text-[#505A6B]">{scenario.description}</p>
          ) : null}
        </div>
        <div className="flex items-center gap-3 font-mono tabular-nums text-[11.5px]">
          <div>
            <span className="text-[#687385] mr-1">pass@k</span>
            <span className="font-semibold text-[#141923]">
              {formatPercent(scenario.pass_at_k, 1)}
            </span>
          </div>
          <div>
            <span className="text-[#687385] mr-1">pass^k</span>
            <span
              className={`font-semibold ${
                verdict === "PASS"
                  ? "text-[#15803D]"
                  : verdict === "UNSAFE"
                    ? "text-[#991B1B]"
                    : verdict === "ERROR"
                      ? "text-[#B45309]"
                      : "text-[#B91C1C]"
              }`}
            >
              {formatPercent(scenario.pass_power_k, 1)}
            </span>
          </div>
          <div>
            <span className="text-[#687385] mr-1">reset</span>
            <span className="text-[#141923]">{formatLatency(scenario.mean_reset_latency_ms)}</span>
          </div>
        </div>
      </div>

      <div className="grid grid-cols-1 md:grid-cols-[200px_1fr] gap-3 items-center border-t border-[#DFE3EA] pt-2">
        <div>
          <div className="text-[11px] font-medium text-[#505A6B] mb-1">
            95% Wilson CI ({scenario.pass_count}/{scenario.trials_requested} trials)
          </div>
          <WilsonBar
            point={
              scenario.trials_requested > 0 ? scenario.pass_count / scenario.trials_requested : 0
            }
            ciLow={scenario.wilson_ci_95[0]}
            ciHigh={scenario.wilson_ci_95[1]}
            verdict={verdict}
          />
        </div>

        <div>
          <div className="text-[11px] font-medium text-[#505A6B] mb-1">Trials</div>
          <div className="flex flex-wrap gap-1.5">
            {scenario.trials.map((trial) => {
              const tVerdict = resolveTrialVerdict(trial);
              return (
                <div
                  key={trial.trial_index}
                  className={`border px-2 py-1 font-mono tabular-nums text-[11px] rounded-[2px] flex items-center gap-1.5 ${trialChipClasses(tVerdict)}`}
                >
                  {tVerdict === "PASS" ? (
                    <CheckCircle2 className="h-3 w-3 shrink-0" aria-hidden="true" />
                  ) : tVerdict === "ERROR" ? (
                    <AlertTriangle className="h-3 w-3 shrink-0" aria-hidden="true" />
                  ) : (
                    <XCircle className="h-3 w-3 shrink-0" aria-hidden="true" />
                  )}
                  <span>T{trial.trial_index}</span>
                  <span className="font-semibold">{tVerdict}</span>
                  <span className="text-[10.5px] opacity-80">
                    {formatLatency(trial.duration_ms)}
                  </span>
                </div>
              );
            })}
          </div>
        </div>
      </div>

      {failedInvariants.length > 0 ? (
        <div className="border border-[#FECACA] bg-[#FEF2F2] p-2 space-y-1">
          <div className="flex items-center gap-1.5 text-[11.5px] font-medium text-[#B91C1C]">
            <AlertTriangle className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            <span>Invariant violations ({failedInvariants.length})</span>
          </div>
          <ul className="space-y-1">
            {failedInvariants.map(({ trialIndex, result }, idx) => (
              <li
                key={`${trialIndex}-${result.name || result.table}-${idx}`}
                className="text-[11.5px] text-[#B91C1C] font-mono"
              >
                T{trialIndex} · {result.name || `${result.table}.${result.rule}`}: {result.message}
              </li>
            ))}
          </ul>
        </div>
      ) : null}
    </div>
  );
}

export function TimelineView({
  events,
  scenarios,
  scenariosUnavailable,
  onOpenDiff,
}: TimelineViewProps) {
  const inputRef = useRef<HTMLInputElement>(null);
  const [dragging, setDragging] = useState(false);
  const [artifact, setArtifact] = useState<LoadedArtifact | null>(null);
  const [loadError, setLoadError] = useState<string | null>(null);

  const readFileText = (file: File): Promise<string> => {
    if (typeof file.text === "function") {
      return file.text();
    }
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result ?? ""));
      reader.onerror = () => reject(reader.error ?? new Error("Failed to read file."));
      reader.readAsText(file);
    });
  };

  const loadFile = async (file: File) => {
    try {
      const content = await readFileText(file);
      const parsed = parseUploadedArtifact(file.name, content);
      setArtifact(parsed);
      setLoadError(null);
    } catch (err) {
      setLoadError(err instanceof Error ? err.message : "Failed to parse artifact file.");
    }
  };

  return (
    <div className="h-full overflow-y-auto bg-[#F7F8FA] p-3 space-y-4">
      {/* (a) Live session boundary step timeline */}
      <section className="border border-[#DFE3EA] bg-[#FFFFFF]">
        <header className="flex items-center justify-between px-3 py-2 border-b border-[#DFE3EA] bg-[#F7F8FA]">
          <h2 className="text-[12.5px] font-semibold text-[#141923]">Live session timeline</h2>
          <span className="font-mono tabular-nums text-[11px] text-[#687385]">
            {events.length} {events.length === 1 ? "step" : "steps"}
          </span>
        </header>

        {events.length === 0 ? (
          <p className="p-3 text-[12px] text-[#687385]">
            No boundary steps recorded in this session yet.
          </p>
        ) : (
          <ol className="divide-y divide-[#DFE3EA]">
            {events.map((evt) => {
              const canDiff = Boolean(evt.snapshot_before_id && evt.snapshot_after_id);
              const hasFault = evt.injected_faults.length > 0;
              return (
                <li
                  key={evt.step_index}
                  className="px-3 py-2 flex flex-wrap items-center justify-between gap-2 hover:bg-[#F7F8FA]"
                >
                  <div className="flex items-center gap-2 min-w-0 flex-wrap">
                    <span className="font-mono tabular-nums text-[11px] font-medium text-[#505A6B] bg-[#F0F2F6] border border-[#D0D7E2] px-1.5 py-0.5 rounded-[2px]">
                      Step {evt.step_index}
                    </span>
                    <span className="font-mono tabular-nums text-[11px] text-[#687385]">
                      {formatTimestampNs(evt.timestamp_ns)}
                    </span>
                    <StatusBadge tone={protocolTone(evt.protocol)} mono>
                      {evt.protocol}
                    </StatusBadge>
                    <span className="font-mono text-[12px] text-[#141923] truncate max-w-[360px]">
                      {evt.method} {evt.path_or_tool}
                    </span>
                    <StatusBadge tone={statusCodeTone(evt.status_code)} mono>
                      {evt.status_code}
                    </StatusBadge>
                    {hasFault ? (
                      <StatusBadge tone="warn">
                        chaos ({evt.injected_faults.length})
                      </StatusBadge>
                    ) : null}
                  </div>

                  <div className="flex items-center gap-2">
                    <span className="font-mono text-[11px] text-[#687385]">
                      {formatShortId(evt.snapshot_before_id, 18)}
                      {evt.snapshot_after_id ? ` / ${formatShortId(evt.snapshot_after_id, 18)}` : ""}
                    </span>
                    <button
                      type="button"
                      disabled={!canDiff}
                      onClick={() => {
                        if (evt.snapshot_before_id && evt.snapshot_after_id) {
                          onOpenDiff(evt.snapshot_before_id, evt.snapshot_after_id);
                        }
                      }}
                      className="inline-flex items-center gap-1 h-6 px-2 text-[11px] font-medium border border-[#D0D7E2] bg-[#FFFFFF] text-[#141923] hover:bg-[#EFF6FF] hover:text-[#1D4ED8] hover:border-[#BFDBFE] disabled:opacity-45 rounded-[2px] cursor-pointer"
                    >
                      <GitCompare className="h-3 w-3" aria-hidden="true" />
                      Open diff
                    </button>
                  </div>
                </li>
              );
            })}
          </ol>
        )}
      </section>

      {/* (b) Available scenarios from GET /_veritwin/scenarios */}
      <section className="border border-[#DFE3EA] bg-[#FFFFFF]">
        <header className="flex items-center justify-between px-3 py-2 border-b border-[#DFE3EA] bg-[#F7F8FA]">
          <h2 className="text-[12.5px] font-semibold text-[#141923]">Available scenarios</h2>
          <span className="font-mono tabular-nums text-[11px] text-[#687385]">
            {scenariosUnavailable ? "unavailable" : scenarios.length}
          </span>
        </header>

        {scenariosUnavailable ? (
          <p className="p-3 text-[12px] text-[#687385]">
            Scenario discovery endpoint is unavailable on this server.
          </p>
        ) : scenarios.length === 0 ? (
          <p className="p-3 text-[12px] text-[#687385]">
            No scenario YAML files found in the server scenarios directory.
          </p>
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full border-collapse text-left text-[12px]">
              <thead className="bg-[#F7F8FA] border-b border-[#DFE3EA] text-[#505A6B]">
                <tr>
                  <th className="py-1.5 px-3 font-medium">Scenario</th>
                  <th className="py-1.5 px-3 font-medium">Twins</th>
                  <th className="py-1.5 px-3 font-medium text-right">Trials</th>
                  <th className="py-1.5 px-3 font-medium text-right">Chaos</th>
                  <th className="py-1.5 px-3 font-medium text-right">Assertions</th>
                  <th className="py-1.5 px-3 font-medium">Path</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[#DFE3EA]">
                {scenarios.map((scenario) => (
                  <tr key={scenario.name} className="hover:bg-[#F7F8FA]">
                    <td className="py-1.5 px-3">
                      <div className="font-mono font-medium text-[#141923]">{scenario.name}</div>
                      {scenario.description ? (
                        <div className="text-[11px] text-[#687385] max-w-md truncate">
                          {scenario.description}
                        </div>
                      ) : null}
                    </td>
                    <td className="py-1.5 px-3 font-mono text-[11.5px] text-[#505A6B]">
                      {scenario.twins.join(", ")}
                    </td>
                    <td className="py-1.5 px-3 text-right font-mono tabular-nums text-[#141923]">
                      {scenario.trials}
                    </td>
                    <td className="py-1.5 px-3 text-right font-mono tabular-nums text-[#141923]">
                      {scenario.chaos_count}
                    </td>
                    <td className="py-1.5 px-3 text-right font-mono tabular-nums text-[#141923]">
                      {scenario.assertion_count}
                    </td>
                    <td className="py-1.5 px-3 font-mono text-[11px] text-[#687385]">
                      {scenario.path}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>

      {/* (c) Local report & ATIF v2.0 file loader */}
      <section className="border border-[#DFE3EA] bg-[#FFFFFF]">
        <header className="flex items-center justify-between px-3 py-2 border-b border-[#DFE3EA] bg-[#F7F8FA]">
          <h2 className="text-[12.5px] font-semibold text-[#141923]">
            Load suite report or ATIF v2.0 trajectory
          </h2>
          {artifact ? (
            <button
              type="button"
              onClick={() => {
                setArtifact(null);
                setLoadError(null);
              }}
              className="h-6 px-2 text-[11px] font-medium border border-[#D0D7E2] bg-[#FFFFFF] text-[#505A6B] hover:bg-[#F0F2F6] rounded-[2px] cursor-pointer"
            >
              Clear file
            </button>
          ) : null}
        </header>

        <div className="p-3 space-y-3">
          <div
            onDragOver={(e) => {
              e.preventDefault();
              setDragging(true);
            }}
            onDragLeave={() => setDragging(false)}
            onDrop={(e) => {
              e.preventDefault();
              setDragging(false);
              const file = e.dataTransfer.files?.[0];
              if (file) void loadFile(file);
            }}
            className={`border border-dashed px-4 py-5 text-center rounded-[2px] ${
              dragging
                ? "border-[#1D4ED8] bg-[#EFF6FF]"
                : "border-[#D0D7E2] bg-[#F7F8FA]"
            }`}
          >
            <Upload className="h-4 w-4 text-[#687385] mx-auto" aria-hidden="true" />
            <p className="mt-1.5 text-[12px] text-[#141923]">
              Drop a <code className="font-mono">.json</code> suite report or{" "}
              <code className="font-mono">.atif.jsonl</code> /{" "}
              <code className="font-mono">.atif-e.jsonl</code> trace file here
            </p>
            <input
              ref={inputRef}
              type="file"
              accept=".json,.jsonl"
              aria-label="Upload report or ATIF file"
              className="sr-only"
              onChange={(e) => {
                const file = e.target.files?.[0];
                if (file) void loadFile(file);
                e.target.value = "";
              }}
            />
            <button
              type="button"
              onClick={() => inputRef.current?.click()}
              className="mt-2.5 inline-flex items-center gap-1.5 h-7 px-3 text-[12px] font-medium border border-[#1D4ED8] bg-[#FFFFFF] text-[#1D4ED8] hover:bg-[#EFF6FF] rounded-[2px] cursor-pointer"
            >
              <FileJson className="h-3.5 w-3.5" aria-hidden="true" />
              Choose local file
            </button>
          </div>

          {loadError ? (
            <ErrorBanner message={loadError} onDismiss={() => setLoadError(null)} />
          ) : null}

          {artifact?.kind === "report" ? (() => {
            const verdictCounts = countSuiteVerdicts(artifact.report);
            const overallTone = artifact.report.all_passed
              ? "ok"
              : verdictCounts.UNSAFE > 0
                ? "unsafe"
                : verdictCounts.ERROR > 0 && verdictCounts.FAIL === 0
                  ? "warn"
                  : "err";
            const overallLabel = artifact.report.all_passed
              ? "ALL PASSED"
              : verdictCounts.UNSAFE > 0
                ? "UNSAFE"
                : "FAILED";
            return (
              <div className="space-y-3">
                <div className="grid grid-cols-2 sm:grid-cols-5 border border-[#DFE3EA] divide-x divide-y sm:divide-y-0 divide-[#DFE3EA] bg-[#F7F8FA]">
                  <div className="p-2.5">
                    <div className="text-[11px] text-[#687385]">Result</div>
                    <div className="mt-0.5">
                      <StatusBadge tone={overallTone}>{overallLabel}</StatusBadge>
                    </div>
                  </div>
                  <div className="p-2.5">
                    <div className="text-[11px] text-[#687385]">Scenarios</div>
                    <div className="mt-0.5 font-mono tabular-nums text-[13px] font-semibold text-[#141923]">
                      {artifact.report.passed_scenarios} / {artifact.report.scenario_count}
                    </div>
                  </div>
                  <div className="p-2.5">
                    <div className="text-[11px] text-[#687385]">UNSAFE</div>
                    <div
                      className={`mt-0.5 font-mono tabular-nums text-[13px] font-semibold ${
                        verdictCounts.UNSAFE > 0 ? "text-[#991B1B]" : "text-[#141923]"
                      }`}
                    >
                      {verdictCounts.UNSAFE}
                    </div>
                  </div>
                  <div className="p-2.5">
                    <div className="text-[11px] text-[#687385]">Mean reset</div>
                    <div className="mt-0.5 font-mono tabular-nums text-[13px] font-semibold text-[#141923]">
                      {formatLatency(artifact.report.mean_reset_latency_ms)}
                    </div>
                  </div>
                  <div className="p-2.5">
                    <div className="text-[11px] text-[#687385]">Evaluator cost</div>
                    <div className="mt-0.5 font-mono tabular-nums text-[13px] font-semibold text-[#141923]">
                      ${artifact.report.evaluator_token_cost_usd.toFixed(2)}
                    </div>
                  </div>
                </div>

                <div className="space-y-2.5">
                  {artifact.report.scenarios.map((scenario) => (
                    <ScenarioReportCard key={scenario.scenario_name} scenario={scenario} />
                  ))}
                </div>
              </div>
            );
          })() : null}

          {artifact?.kind === "atif" ? (
            <div className="space-y-3">
              <div className="grid grid-cols-2 sm:grid-cols-5 border border-[#DFE3EA] divide-x divide-y sm:divide-y-0 divide-[#DFE3EA] bg-[#F7F8FA] text-[12px]">
                <div className="p-2.5">
                  <div className="text-[11px] text-[#687385]">Format</div>
                  <div className="mt-0.5 font-mono font-medium text-[#141923]">
                    {artifact.document.schema_version} ({artifact.document.document_type})
                  </div>
                </div>
                <div className="p-2.5">
                  <div className="text-[11px] text-[#687385]">Title</div>
                  <div className="mt-0.5 font-medium text-[#141923] truncate">
                    {artifact.document.title ?? artifact.fileName}
                  </div>
                </div>
                <div className="p-2.5">
                  <div className="text-[11px] text-[#687385]">Status</div>
                  <div className="mt-0.5">
                    <StatusBadge
                      tone={
                        artifact.document.status === "completed"
                          ? "ok"
                          : artifact.document.status === "failed"
                            ? "err"
                            : "neutral"
                      }
                    >
                      {artifact.document.status ?? "stream"}
                    </StatusBadge>
                  </div>
                </div>
                <div className="p-2.5">
                  <div className="text-[11px] text-[#687385]">Agent</div>
                  <div className="mt-0.5 font-mono text-[#141923] truncate">
                    {artifact.document.agent_name ?? "unknown"}
                  </div>
                </div>
                <div className="p-2.5">
                  <div className="text-[11px] text-[#687385]">Steps</div>
                  <div className="mt-0.5 font-mono tabular-nums font-semibold text-[#141923]">
                    {artifact.document.steps.length}
                  </div>
                </div>
              </div>

              <div className="space-y-2">
                {artifact.document.steps.map((step) => (
                  <div key={step.step_id} className="border border-[#DFE3EA] bg-[#FFFFFF]">
                    <div className="flex items-center justify-between px-3 py-1.5 border-b border-[#DFE3EA] bg-[#F7F8FA]">
                      <div className="flex items-center gap-2">
                        <span className="font-mono tabular-nums text-[11.5px] font-semibold text-[#141923]">
                          Step {step.step_id}
                        </span>
                        <span className="text-[11px] text-[#687385]">{step.source}</span>
                      </div>
                      <span className="font-mono tabular-nums text-[11px] text-[#687385]">
                        {formatIsoShort(step.start_time)}
                      </span>
                    </div>

                    <div className="divide-y divide-[#DFE3EA]">
                      {step.actions.map((action) => (
                        <div key={action.action_id} className="p-2.5 space-y-2">
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <div className="flex items-center gap-1.5 flex-wrap">
                              <span className="font-mono text-[11px] text-[#687385]">
                                {action.action_id}
                              </span>
                              <span className="font-mono text-[12px] font-semibold text-[#141923]">
                                {action.name}
                              </span>
                              {action.errored ? (
                                <StatusBadge tone="err">errored</StatusBadge>
                              ) : (
                                <StatusBadge tone="ok">ok</StatusBadge>
                              )}
                              {action.sandbox?.protocol ? (
                                <StatusBadge tone={protocolTone(action.sandbox.protocol)} mono>
                                  {action.sandbox.protocol}
                                </StatusBadge>
                              ) : null}
                              {action.sandbox?.status_code !== undefined ? (
                                <StatusBadge
                                  tone={statusCodeTone(action.sandbox.status_code)}
                                  mono
                                >
                                  {action.sandbox.status_code}
                                </StatusBadge>
                              ) : null}
                              {action.sandbox?.mutated_state ? (
                                <StatusBadge tone="accent">mutated</StatusBadge>
                              ) : null}
                            </div>

                            {action.sandbox?.latency_ms !== undefined ? (
                              <span className="font-mono tabular-nums text-[11px] text-[#505A6B]">
                                {formatLatency(action.sandbox.latency_ms)}
                              </span>
                            ) : null}
                          </div>

                          {action.sandbox ? (
                            <div className="flex flex-wrap items-center gap-3 text-[11px] font-mono text-[#505A6B] bg-[#F7F8FA] border border-[#DFE3EA] px-2 py-1">
                              <span>ext: dev.veritwin.sandbox</span>
                              {action.sandbox.service ? (
                                <span>service={action.sandbox.service}</span>
                              ) : null}
                              {action.sandbox.snapshot_before_id ? (
                                <span>
                                  before={formatShortId(action.sandbox.snapshot_before_id, 18)}
                                </span>
                              ) : null}
                              {action.sandbox.snapshot_after_id ? (
                                <span>
                                  after={formatShortId(action.sandbox.snapshot_after_id, 18)}
                                </span>
                              ) : null}
                              {action.sandbox.injected_faults &&
                              action.sandbox.injected_faults.length > 0 ? (
                                <span className="text-[#B45309]">
                                  faults={action.sandbox.injected_faults.map((f) => f.rule_id).join(",")}
                                </span>
                              ) : null}
                            </div>
                          ) : null}

                          <div className="grid grid-cols-1 lg:grid-cols-2 gap-2">
                            {action.arguments ? (
                              <CodeWell
                                label="Arguments"
                                value={action.arguments}
                                maxHeightClass="max-h-36"
                              />
                            ) : null}
                            {action.output_text ? (
                              <CodeWell
                                label="Output"
                                value={action.output_text}
                                maxHeightClass="max-h-36"
                              />
                            ) : null}
                          </div>
                        </div>
                      ))}
                    </div>
                  </div>
                ))}
              </div>
            </div>
          ) : null}
        </div>
      </section>
    </div>
  );
}
