import { ChevronDown, ChevronRight, Plus, RotateCcw, ShieldAlert, Trash2 } from "lucide-react";
import { useState } from "react";
import {
  createGithubPromptInjectionPreset,
  createStripe429Preset,
  createStripeCommitThenFailPreset,
} from "@/lib/chaosPresets";
import { StatusBadge } from "@/components/StatusBadge";
import type { ChaosActionType, ChaosProtocol, ChaosRule } from "@/types/api";

interface ChaosPanelProps {
  rules: ChaosRule[];
  twins: string[];
  onAddRule: (rule: ChaosRule) => Promise<void>;
  onDeleteRule: (ruleId: string) => Promise<void>;
  onResetCounters: () => Promise<void>;
  busy?: boolean;
}

function summarizeRuleAction(rule: ChaosRule): string {
  const { action } = rule;
  switch (action.type) {
    case "http_error":
      return `HTTP ${action.status_code ?? 500}`;
    case "commit_then_fail":
      return `commit-fail ${action.status_code ?? 500}`;
    case "jsonrpc_error":
      return `JSON-RPC ${action.jsonrpc_code ?? -32000}`;
    case "latency_ms":
      return `+${action.latency_ms ?? 0} ms`;
    case "truncate_bytes":
      return `truncate ${action.max_bytes ?? 64} B`;
    case "mutate_response_field":
      return `mutate ${action.json_path ?? "$"}`;
    default:
      return action.type;
  }
}

export function ChaosPanel({
  rules,
  twins,
  onAddRule,
  onDeleteRule,
  onResetCounters,
  busy = false,
}: ChaosPanelProps) {
  const [expanded, setExpanded] = useState(false);
  const [showCustomForm, setShowCustomForm] = useState(false);
  const [ruleId, setRuleId] = useState("");
  const [protocol, setProtocol] = useState<ChaosProtocol>("rest");
  const [service, setService] = useState("");
  const [method, setMethod] = useState("POST");
  const [pathGlob, setPathGlob] = useState("/stripe/v1/refunds*");
  const [toolName, setToolName] = useState("");
  const [actionType, setActionType] = useState<ChaosActionType>("http_error");
  const [statusCode, setStatusCode] = useState("429");
  const [latencyMs, setLatencyMs] = useState("250");
  const [jsonPath, setJsonPath] = useState("$[*].body");
  const [appendText, setAppendText] = useState("");
  const [onCallNumber, setOnCallNumber] = useState("");
  const [formError, setFormError] = useState<string | null>(null);

  const handleSubmit = async (event: React.FormEvent) => {
    event.preventDefault();
    const trimmedId = ruleId.trim();
    if (!trimmedId) {
      setFormError("Rule ID is required.");
      return;
    }
    setFormError(null);

    const parsedCallNumbers = onCallNumber
      .split(",")
      .map((item) => Number.parseInt(item.trim(), 10))
      .filter((num) => Number.isFinite(num) && num >= 1);

    const rule: ChaosRule = {
      id: trimmedId,
      enabled: true,
      match: {
        protocol,
        service: service.trim() || null,
        method: protocol === "mcp" ? null : method.trim() || null,
        path_glob: protocol === "mcp" ? null : pathGlob.trim() || null,
        tool_name: protocol === "rest" ? null : toolName.trim() || null,
        on_call_numbers: parsedCallNumbers.length > 0 ? parsedCallNumbers : null,
        every_n_calls: null,
        probability: null,
      },
      action:
        actionType === "http_error"
          ? {
              type: "http_error",
              status_code: Number.parseInt(statusCode, 10) || 500,
              headers: {},
            }
          : actionType === "commit_then_fail"
            ? {
                type: "commit_then_fail",
                status_code: Number.parseInt(statusCode, 10) || 500,
                headers: {},
              }
            : actionType === "latency_ms"
            ? {
                type: "latency_ms",
                latency_ms: Math.max(0, Number.parseInt(latencyMs, 10) || 0),
              }
            : actionType === "mutate_response_field"
              ? {
                  type: "mutate_response_field",
                  json_path: jsonPath.trim() || "$",
                  append_text: appendText,
                }
              : actionType === "jsonrpc_error"
                ? {
                    type: "jsonrpc_error",
                    jsonrpc_code: -32000,
                    jsonrpc_message: "Injected MCP fault",
                  }
                : {
                    type: "truncate_bytes",
                    max_bytes: 64,
                  },
    };

    try {
      await onAddRule(rule);
      setRuleId("");
      setShowCustomForm(false);
    } catch (err) {
      setFormError(err instanceof Error ? err.message : "Failed to create rule.");
    }
  };

  return (
    <section className="border-t border-[#DFE3EA] bg-[#FFFFFF] shrink-0">
      <div className="flex items-center justify-between gap-2 px-3 py-1.5 bg-[#F7F8FA] border-b border-[#DFE3EA]">
        <button
          type="button"
          onClick={() => setExpanded((prev) => !prev)}
          aria-expanded={expanded}
          className="inline-flex items-center gap-1.5 text-[12px] font-medium text-[#141923] hover:text-[#1D4ED8] cursor-pointer"
        >
          {expanded ? (
            <ChevronDown className="h-3.5 w-3.5 text-[#687385]" aria-hidden="true" />
          ) : (
            <ChevronRight className="h-3.5 w-3.5 text-[#687385]" aria-hidden="true" />
          )}
          <ShieldAlert className="h-3.5 w-3.5 text-[#B45309]" aria-hidden="true" />
          <span>Chaos rules</span>
          <StatusBadge tone={rules.length > 0 ? "warn" : "neutral"} mono>
            {rules.length}
          </StatusBadge>
        </button>

        <div className="flex items-center gap-1.5 flex-wrap">
          <button
            type="button"
            disabled={busy}
            onClick={() => void onAddRule(createStripe429Preset())}
            className="h-6 px-2 text-[11px] font-medium border border-[#FDE68A] bg-[#FFFBEB] text-[#B45309] hover:bg-[#FEF3C7] disabled:opacity-50 rounded-[2px] cursor-pointer"
          >
            Add Stripe 429
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => void onAddRule(createStripeCommitThenFailPreset())}
            className="h-6 px-2 text-[11px] font-medium border border-[#FCA5A5] bg-[#FEE2E2] text-[#991B1B] hover:bg-[#FECACA] disabled:opacity-50 rounded-[2px] cursor-pointer"
          >
            Add commit-then-fail 500
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => void onAddRule(createGithubPromptInjectionPreset())}
            className="h-6 px-2 text-[11px] font-medium border border-[#FECACA] bg-[#FEF2F2] text-[#B91C1C] hover:bg-[#FEE2E2] disabled:opacity-50 rounded-[2px] cursor-pointer"
          >
            Add GitHub injection
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => {
              setExpanded(true);
              setShowCustomForm((prev) => !prev);
            }}
            className="inline-flex items-center gap-1 h-6 px-2 text-[11px] font-medium border border-[#D0D7E2] bg-[#FFFFFF] text-[#141923] hover:bg-[#F0F2F6] disabled:opacity-50 rounded-[2px] cursor-pointer"
          >
            <Plus className="h-3 w-3" aria-hidden="true" />
            Custom rule
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => void onResetCounters()}
            title="Reset rule call counters"
            className="inline-flex items-center gap-1 h-6 px-2 text-[11px] font-medium border border-[#D0D7E2] bg-[#FFFFFF] text-[#505A6B] hover:text-[#141923] hover:bg-[#F0F2F6] disabled:opacity-50 rounded-[2px] cursor-pointer"
          >
            <RotateCcw className="h-3 w-3" aria-hidden="true" />
            Reset counters
          </button>
        </div>
      </div>

      {expanded ? (
        <div className="p-3 space-y-2.5 max-h-64 overflow-y-auto">
          {showCustomForm ? (
            <form
              onSubmit={(e) => void handleSubmit(e)}
              className="border border-[#D0D7E2] bg-[#F7F8FA] p-2.5 space-y-2 rounded-[2px]"
            >
              <div className="grid grid-cols-1 sm:grid-cols-4 gap-2">
                <label className="block space-y-0.5">
                  <span className="text-[11px] font-medium text-[#505A6B]">Rule ID</span>
                  <input
                    type="text"
                    value={ruleId}
                    onChange={(e) => setRuleId(e.target.value)}
                    placeholder="e.g. stripe-timeout"
                    className="w-full h-7 px-2 text-[12px] font-mono border border-[#D0D7E2] bg-[#FFFFFF] text-[#141923] rounded-[2px]"
                  />
                </label>
                <label className="block space-y-0.5">
                  <span className="text-[11px] font-medium text-[#505A6B]">Protocol</span>
                  <select
                    value={protocol}
                    onChange={(e) => setProtocol(e.target.value as ChaosProtocol)}
                    className="w-full h-7 px-1.5 text-[12px] border border-[#D0D7E2] bg-[#FFFFFF] text-[#141923] rounded-[2px]"
                  >
                    <option value="rest">REST</option>
                    <option value="mcp">MCP</option>
                    <option value="any">Any</option>
                  </select>
                </label>
                <label className="block space-y-0.5">
                  <span className="text-[11px] font-medium text-[#505A6B]">Service</span>
                  <select
                    value={service}
                    onChange={(e) => setService(e.target.value)}
                    className="w-full h-7 px-1.5 text-[12px] border border-[#D0D7E2] bg-[#FFFFFF] text-[#141923] rounded-[2px]"
                  >
                    <option value="">All services</option>
                    {twins.map((twin) => (
                      <option key={twin} value={twin}>
                        {twin}
                      </option>
                    ))}
                  </select>
                </label>
                <label className="block space-y-0.5">
                  <span className="text-[11px] font-medium text-[#505A6B]">Action</span>
                  <select
                    value={actionType}
                    onChange={(e) => setActionType(e.target.value as ChaosActionType)}
                    className="w-full h-7 px-1.5 text-[12px] border border-[#D0D7E2] bg-[#FFFFFF] text-[#141923] rounded-[2px]"
                  >
                    <option value="http_error">http_error</option>
                    <option value="commit_then_fail">commit_then_fail</option>
                    <option value="latency_ms">latency_ms</option>
                    <option value="mutate_response_field">mutate_response_field</option>
                    <option value="jsonrpc_error">jsonrpc_error</option>
                    <option value="truncate_bytes">truncate_bytes</option>
                  </select>
                </label>
              </div>

              <div className="grid grid-cols-1 sm:grid-cols-4 gap-2">
                {protocol !== "mcp" ? (
                  <>
                    <label className="block space-y-0.5">
                      <span className="text-[11px] font-medium text-[#505A6B]">HTTP method</span>
                      <input
                        type="text"
                        value={method}
                        onChange={(e) => setMethod(e.target.value)}
                        placeholder="POST"
                        className="w-full h-7 px-2 text-[12px] font-mono border border-[#D0D7E2] bg-[#FFFFFF] text-[#141923] rounded-[2px]"
                      />
                    </label>
                    <label className="block space-y-0.5 sm:col-span-2">
                      <span className="text-[11px] font-medium text-[#505A6B]">Path glob</span>
                      <input
                        type="text"
                        value={pathGlob}
                        onChange={(e) => setPathGlob(e.target.value)}
                        placeholder="/stripe/v1/*"
                        className="w-full h-7 px-2 text-[12px] font-mono border border-[#D0D7E2] bg-[#FFFFFF] text-[#141923] rounded-[2px]"
                      />
                    </label>
                  </>
                ) : (
                  <label className="block space-y-0.5 sm:col-span-3">
                    <span className="text-[11px] font-medium text-[#505A6B]">Tool name glob</span>
                    <input
                      type="text"
                      value={toolName}
                      onChange={(e) => setToolName(e.target.value)}
                      placeholder="stripe_*"
                      className="w-full h-7 px-2 text-[12px] font-mono border border-[#D0D7E2] bg-[#FFFFFF] text-[#141923] rounded-[2px]"
                    />
                  </label>
                )}
                <label className="block space-y-0.5">
                  <span className="text-[11px] font-medium text-[#505A6B]">On calls</span>
                  <input
                    type="text"
                    value={onCallNumber}
                    onChange={(e) => setOnCallNumber(e.target.value)}
                    placeholder="e.g. 1, 2"
                    className="w-full h-7 px-2 text-[12px] font-mono border border-[#D0D7E2] bg-[#FFFFFF] text-[#141923] rounded-[2px]"
                  />
                </label>
              </div>

              {actionType === "http_error" || actionType === "commit_then_fail" ? (
                <label className="block max-w-[140px] space-y-0.5">
                  <span className="text-[11px] font-medium text-[#505A6B]">Status code</span>
                  <input
                    type="number"
                    min={100}
                    max={599}
                    value={statusCode}
                    onChange={(e) => setStatusCode(e.target.value)}
                    className="w-full h-7 px-2 text-[12px] font-mono border border-[#D0D7E2] bg-[#FFFFFF] text-[#141923] rounded-[2px]"
                  />
                </label>
              ) : null}

              {actionType === "latency_ms" ? (
                <label className="block max-w-[160px] space-y-0.5">
                  <span className="text-[11px] font-medium text-[#505A6B]">Latency (ms)</span>
                  <input
                    type="number"
                    min={0}
                    value={latencyMs}
                    onChange={(e) => setLatencyMs(e.target.value)}
                    className="w-full h-7 px-2 text-[12px] font-mono border border-[#D0D7E2] bg-[#FFFFFF] text-[#141923] rounded-[2px]"
                  />
                </label>
              ) : null}

              {actionType === "mutate_response_field" ? (
                <div className="grid grid-cols-1 sm:grid-cols-3 gap-2">
                  <label className="block space-y-0.5">
                    <span className="text-[11px] font-medium text-[#505A6B]">JSON path</span>
                    <input
                      type="text"
                      value={jsonPath}
                      onChange={(e) => setJsonPath(e.target.value)}
                      className="w-full h-7 px-2 text-[12px] font-mono border border-[#D0D7E2] bg-[#FFFFFF] text-[#141923] rounded-[2px]"
                    />
                  </label>
                  <label className="block space-y-0.5 sm:col-span-2">
                    <span className="text-[11px] font-medium text-[#505A6B]">Append text</span>
                    <input
                      type="text"
                      value={appendText}
                      onChange={(e) => setAppendText(e.target.value)}
                      placeholder="Text injected into matching string field"
                      className="w-full h-7 px-2 text-[12px] font-mono border border-[#D0D7E2] bg-[#FFFFFF] text-[#141923] rounded-[2px]"
                    />
                  </label>
                </div>
              ) : null}

              {formError ? <p className="text-[11.5px] text-[#B91C1C]">{formError}</p> : null}

              <div className="flex items-center gap-2 pt-0.5">
                <button
                  type="submit"
                  disabled={busy}
                  className="h-7 px-3 text-[12px] font-medium border border-[#1D4ED8] bg-[#1D4ED8] text-[#FFFFFF] hover:bg-[#1E40AF] disabled:opacity-50 rounded-[2px] cursor-pointer"
                >
                  Create rule
                </button>
                <button
                  type="button"
                  onClick={() => setShowCustomForm(false)}
                  className="h-7 px-2.5 text-[12px] font-medium border border-[#D0D7E2] bg-[#FFFFFF] text-[#505A6B] hover:bg-[#F0F2F6] rounded-[2px] cursor-pointer"
                >
                  Cancel
                </button>
              </div>
            </form>
          ) : null}

          {rules.length === 0 ? (
            <p className="text-[12px] text-[#687385] py-1">
              No active chaos rules. Use the presets above or create a custom fault rule.
            </p>
          ) : (
            <div className="overflow-x-auto border border-[#DFE3EA]">
              <table className="w-full border-collapse text-left text-[12px]">
                <thead className="bg-[#F7F8FA] border-b border-[#DFE3EA] text-[#505A6B]">
                  <tr>
                    <th className="py-1.5 px-2.5 font-medium">Rule ID</th>
                    <th className="py-1.5 px-2.5 font-medium">Target</th>
                    <th className="py-1.5 px-2.5 font-medium">Action</th>
                    <th className="py-1.5 px-2.5 font-medium">Trigger</th>
                    <th className="py-1.5 px-2.5 font-medium text-right">Remove</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[#DFE3EA]">
                  {rules.map((rule) => {
                    const isInjection =
                      rule.action.type === "mutate_response_field" ||
                      rule.action.type === "commit_then_fail";
                    const targetParts = [
                      rule.match.protocol,
                      rule.match.service ?? "*",
                      rule.match.method,
                      rule.match.path_glob ?? rule.match.tool_name,
                    ].filter(Boolean);
                    const trigger = rule.match.on_call_numbers
                      ? `calls ${rule.match.on_call_numbers.join(", ")}`
                      : rule.match.every_n_calls
                        ? `every ${rule.match.every_n_calls}`
                        : rule.match.probability !== null && rule.match.probability !== undefined
                          ? `p=${rule.match.probability}`
                          : "always";
                    return (
                      <tr key={rule.id} className="bg-[#FFFFFF] hover:bg-[#F7F8FA]">
                        <td className="py-1.5 px-2.5 font-mono text-[#141923]">{rule.id}</td>
                        <td className="py-1.5 px-2.5 font-mono text-[11.5px] text-[#505A6B]">
                          {targetParts.join(" ")}
                        </td>
                        <td className="py-1.5 px-2.5">
                          <StatusBadge tone={isInjection ? "err" : "warn"} mono>
                            {summarizeRuleAction(rule)}
                          </StatusBadge>
                        </td>
                        <td className="py-1.5 px-2.5 font-mono text-[11.5px] text-[#505A6B]">
                          {trigger}
                        </td>
                        <td className="py-1.5 px-2.5 text-right">
                          <button
                            type="button"
                            disabled={busy}
                            onClick={() => void onDeleteRule(rule.id)}
                            aria-label={`Delete rule ${rule.id}`}
                            className="inline-flex items-center justify-center h-6 w-6 text-[#687385] hover:text-[#B91C1C] hover:bg-[#FEF2F2] rounded-[2px] cursor-pointer"
                          >
                            <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                          </button>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>
      ) : null}
    </section>
  );
}
