import { ChevronDown, ChevronRight, Plus, Radar, Trash2, Webhook } from "lucide-react";
import { Fragment, useState } from "react";
import { CodeWell } from "@/components/CodeWell";
import { StatusBadge, statusCodeTone } from "@/components/StatusBadge";
import { formatShortId, formatTimestampNs } from "@/lib/format";
import type {
  CoverageEntry,
  CreateWebhookRequest,
  RouteRuleEntry,
  StubHitRecord,
  StubHitsResponse,
  WebhookDeliveryRecord,
  WebhookSubscription,
} from "@/types/api";

interface WebhooksFidelityViewProps {
  twins: string[];
  subscriptions: WebhookSubscription[];
  deliveries: WebhookDeliveryRecord[];
  coverage: Record<string, CoverageEntry>;
  stubHits: StubHitsResponse | null;
  webhooksUnavailable: boolean;
  fidelityUnavailable: boolean;
  busy?: boolean;
  onCreateWebhook: (payload: CreateWebhookRequest) => Promise<WebhookSubscription | null>;
  onDeleteWebhook: (webhookId: string) => Promise<void>;
  onClearDeliveries: () => Promise<void>;
  onClearStubHits: () => Promise<void>;
}

function formatRuleEntry(entry: RouteRuleEntry): string {
  if (typeof entry === "string") return entry;
  if (Array.isArray(entry)) {
    return `${entry[0]} ${entry[1]}${entry[2] ? ` — ${entry[2]}` : ""}`;
  }
  return `${entry.method} ${entry.path}${entry.reason ? ` — ${entry.reason}` : ""}`;
}

function hitKind(hit: StubHitRecord): { label: string; tone: "err" | "warn" | "neutral" } {
  if (hit.kind === "absent" || hit.absent === true) {
    return { label: "absent 404", tone: "err" };
  }
  if (hit.kind === "declared" || hit.planned === true) {
    return { label: "declared stub", tone: "neutral" };
  }
  return { label: "unplanned stub", tone: "warn" };
}

export function WebhooksFidelityView({
  twins,
  subscriptions,
  deliveries,
  coverage,
  stubHits,
  webhooksUnavailable,
  fidelityUnavailable,
  busy = false,
  onCreateWebhook,
  onDeleteWebhook,
  onClearDeliveries,
  onClearStubHits,
}: WebhooksFidelityViewProps) {
  const [service, setService] = useState(twins[0] ?? "*");
  const [url, setUrl] = useState("");
  const [eventsText, setEventsText] = useState("*");
  const [formError, setFormError] = useState<string | null>(null);
  const [createdSecret, setCreatedSecret] = useState<{ id: string; secret: string } | null>(null);

  const [expandedDeliveryId, setExpandedDeliveryId] = useState<string | null>(null);
  const [expandedProviders, setExpandedProviders] = useState<Record<string, boolean>>({});

  const toggleProvider = (provider: string) => {
    setExpandedProviders((prev) => ({ ...prev, [provider]: !prev[provider] }));
  };

  const handleSubmitWebhook = async (event: React.FormEvent) => {
    event.preventDefault();
    const trimmedUrl = url.trim();
    if (!trimmedUrl) {
      setFormError("Webhook URL is required.");
      return;
    }
    if (!/^https?:\/\//i.test(trimmedUrl)) {
      setFormError("Webhook URL must start with http:// or https://.");
      return;
    }
    const events = eventsText
      .split(",")
      .map((part) => part.trim())
      .filter((part) => part.length > 0);
    setFormError(null);
    try {
      const created = await onCreateWebhook({
        service: service.trim() || "*",
        url: trimmedUrl,
        events: events.length > 0 ? events : ["*"],
      });
      setUrl("");
      setEventsText("*");
      if (created?.secret) {
        setCreatedSecret({ id: created.id, secret: created.secret });
      }
    } catch (err) {
      setFormError(err instanceof Error ? err.message : "Failed to register webhook.");
    }
  };

  const coverageEntries = Object.values(coverage).sort((a, b) =>
    a.provider.localeCompare(b.provider),
  );

  return (
    <div className="h-full overflow-y-auto bg-[#F7F8FA] p-3 space-y-4">
      {/* Webhooks Section */}
      <section className="border border-[#DFE3EA] bg-[#FFFFFF]">
        <header className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 border-b border-[#DFE3EA] bg-[#F7F8FA]">
          <div className="flex items-center gap-2">
            <Webhook className="h-3.5 w-3.5 text-[#1D4ED8]" aria-hidden="true" />
            <h2 className="text-[12.5px] font-semibold text-[#141923]">Webhooks</h2>
            <StatusBadge tone={subscriptions.length > 0 ? "accent" : "neutral"} mono>
              {subscriptions.length}
            </StatusBadge>
          </div>
          <span className="font-mono tabular-nums text-[11px] text-[#687385]">
            {deliveries.length} {deliveries.length === 1 ? "delivery" : "deliveries"}
          </span>
        </header>

        {webhooksUnavailable ? (
          <p className="p-3 text-[12px] text-[#687385]">
            Webhook control-plane endpoint is unavailable on this server.
          </p>
        ) : (
          <div className="p-3 space-y-3">
            {/* Compact inline form */}
            <form
              onSubmit={(e) => void handleSubmitWebhook(e)}
              className="border border-[#D0D7E2] bg-[#F7F8FA] p-2.5 space-y-2 rounded-[2px]"
            >
              <div className="grid grid-cols-1 md:grid-cols-[140px_1fr_200px_auto] gap-2 items-end">
                <label className="block space-y-0.5">
                  <span className="text-[11px] font-medium text-[#505A6B]">Service</span>
                  <select
                    aria-label="Webhook service"
                    value={service}
                    onChange={(e) => setService(e.target.value)}
                    className="w-full h-7 px-1.5 text-[12px] border border-[#D0D7E2] bg-[#FFFFFF] text-[#141923] rounded-[2px]"
                  >
                    <option value="*">* (all)</option>
                    {twins.map((name) => (
                      <option key={name} value={name}>
                        {name}
                      </option>
                    ))}
                  </select>
                </label>

                <label className="block space-y-0.5">
                  <span className="text-[11px] font-medium text-[#505A6B]">URL</span>
                  <input
                    type="text"
                    aria-label="Webhook URL"
                    value={url}
                    onChange={(e) => setUrl(e.target.value)}
                    placeholder="http://127.0.0.1:9000/webhooks/stripe"
                    className="w-full h-7 px-2 text-[12px] font-mono border border-[#D0D7E2] bg-[#FFFFFF] text-[#141923] rounded-[2px]"
                  />
                </label>

                <label className="block space-y-0.5">
                  <span className="text-[11px] font-medium text-[#505A6B]">Events</span>
                  <input
                    type="text"
                    aria-label="Webhook events"
                    value={eventsText}
                    onChange={(e) => setEventsText(e.target.value)}
                    placeholder="charge.refunded, *"
                    className="w-full h-7 px-2 text-[12px] font-mono border border-[#D0D7E2] bg-[#FFFFFF] text-[#141923] rounded-[2px]"
                  />
                </label>

                <button
                  type="submit"
                  disabled={busy}
                  className="inline-flex items-center justify-center gap-1 h-7 px-3 text-[12px] font-medium border border-[#1D4ED8] bg-[#1D4ED8] text-[#FFFFFF] hover:bg-[#1E40AF] disabled:opacity-50 rounded-[2px] cursor-pointer whitespace-nowrap"
                >
                  <Plus className="h-3.5 w-3.5" aria-hidden="true" />
                  Add webhook
                </button>
              </div>

              {formError ? <p className="text-[11.5px] text-[#B91C1C]">{formError}</p> : null}

              {createdSecret ? (
                <div className="flex flex-wrap items-center justify-between gap-2 border border-[#BBF7D0] bg-[#ECFDF3] px-2.5 py-1.5 text-[11.5px] text-[#15803D]">
                  <span className="font-mono">
                    Created {createdSecret.id} — secret (shown once):{" "}
                    <strong>{createdSecret.secret}</strong>
                  </span>
                  <button
                    type="button"
                    onClick={() => setCreatedSecret(null)}
                    className="text-[11px] font-medium hover:underline cursor-pointer"
                  >
                    Dismiss
                  </button>
                </div>
              ) : null}
            </form>

            {/* Subscriptions table */}
            <div className="space-y-1.5">
              <div className="text-[11.5px] font-medium text-[#505A6B]">Registered subscriptions</div>
              {subscriptions.length === 0 ? (
                <p className="text-[12px] text-[#687385] border border-[#DFE3EA] bg-[#F7F8FA] px-3 py-2">
                  No webhook subscriptions registered yet.
                </p>
              ) : (
                <div className="overflow-x-auto border border-[#DFE3EA]">
                  <table className="w-full border-collapse text-left text-[12px]">
                    <thead className="bg-[#F7F8FA] border-b border-[#DFE3EA] text-[#505A6B]">
                      <tr>
                        <th className="py-1.5 px-2.5 font-medium">ID</th>
                        <th className="py-1.5 px-2.5 font-medium">Service</th>
                        <th className="py-1.5 px-2.5 font-medium">URL</th>
                        <th className="py-1.5 px-2.5 font-medium">Events</th>
                        <th className="py-1.5 px-2.5 font-medium">Secret</th>
                        <th className="py-1.5 px-2.5 font-medium text-right">Delete</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-[#DFE3EA]">
                      {subscriptions.map((sub) => (
                        <tr key={sub.id} className="bg-[#FFFFFF] hover:bg-[#F7F8FA]">
                          <td className="py-1.5 px-2.5 font-mono text-[#141923]">{sub.id}</td>
                          <td className="py-1.5 px-2.5">
                            <StatusBadge tone="neutral" mono>
                              {sub.service}
                            </StatusBadge>
                          </td>
                          <td className="py-1.5 px-2.5 font-mono text-[11.5px] text-[#141923] break-all">
                            {sub.url}
                          </td>
                          <td className="py-1.5 px-2.5 font-mono text-[11.5px] text-[#505A6B]">
                            {sub.events.join(", ")}
                          </td>
                          <td className="py-1.5 px-2.5 font-mono text-[11px] text-[#687385]">
                            {sub.secret ?? "masked"}
                          </td>
                          <td className="py-1.5 px-2.5 text-right">
                            <button
                              type="button"
                              disabled={busy}
                              aria-label={`Delete webhook ${sub.id}`}
                              onClick={() => void onDeleteWebhook(sub.id)}
                              className="inline-flex items-center justify-center h-6 w-6 text-[#687385] hover:text-[#B91C1C] hover:bg-[#FEF2F2] rounded-[2px] cursor-pointer"
                            >
                              <Trash2 className="h-3.5 w-3.5" aria-hidden="true" />
                            </button>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              )}
            </div>

            {/* Delivery log table */}
            <div className="space-y-1.5">
              <div className="flex items-center justify-between gap-2">
                <div className="text-[11.5px] font-medium text-[#505A6B]">Delivery log</div>
                <button
                  type="button"
                  disabled={busy || deliveries.length === 0}
                  onClick={() => void onClearDeliveries()}
                  className="h-6 px-2 text-[11px] font-medium border border-[#D0D7E2] bg-[#FFFFFF] text-[#505A6B] hover:bg-[#F0F2F6] disabled:opacity-45 rounded-[2px] cursor-pointer"
                >
                  Clear log
                </button>
              </div>
              {deliveries.length === 0 ? (
                <p className="text-[12px] text-[#687385] border border-[#DFE3EA] bg-[#F7F8FA] px-3 py-2">
                  No webhook deliveries recorded yet.
                </p>
              ) : (
                <div className="overflow-x-auto border border-[#DFE3EA]">
                  <table className="w-full border-collapse text-left text-[12px]">
                    <thead className="bg-[#F7F8FA] border-b border-[#DFE3EA] text-[#505A6B]">
                      <tr>
                        <th className="py-1.5 px-2.5 font-medium w-7" aria-label="Expand" />
                        <th className="py-1.5 px-2.5 font-medium">Event</th>
                        <th className="py-1.5 px-2.5 font-medium">Service</th>
                        <th className="py-1.5 px-2.5 font-medium">URL</th>
                        <th className="py-1.5 px-2.5 font-medium">Status</th>
                        <th className="py-1.5 px-2.5 font-medium text-right">Attempts</th>
                        <th className="py-1.5 px-2.5 font-medium">Signature</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-[#DFE3EA]">
                      {deliveries.map((delivery) => {
                        const isExpanded = expandedDeliveryId === delivery.delivery_id;
                        const statusLabel =
                          delivery.status_code !== null
                            ? String(delivery.status_code)
                            : delivery.ok
                              ? "ok"
                              : "err";
                        return (
                          <Fragment key={delivery.delivery_id}>
                            <tr
                              onClick={() =>
                                setExpandedDeliveryId(isExpanded ? null : delivery.delivery_id)
                              }
                              className="bg-[#FFFFFF] hover:bg-[#F7F8FA] cursor-pointer"
                            >
                              <td className="py-1.5 px-2.5 text-[#687385]">
                                <button
                                  type="button"
                                  aria-expanded={isExpanded}
                                  aria-label={`Toggle payload for ${delivery.event_type}`}
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    setExpandedDeliveryId(isExpanded ? null : delivery.delivery_id);
                                  }}
                                  className="inline-flex items-center justify-center cursor-pointer"
                                >
                                  {isExpanded ? (
                                    <ChevronDown className="h-3.5 w-3.5" aria-hidden="true" />
                                  ) : (
                                    <ChevronRight className="h-3.5 w-3.5" aria-hidden="true" />
                                  )}
                                </button>
                              </td>
                              <td className="py-1.5 px-2.5 font-mono text-[#141923]">
                                {delivery.event_type}
                              </td>
                              <td className="py-1.5 px-2.5">
                                <StatusBadge tone="neutral" mono>
                                  {delivery.service}
                                </StatusBadge>
                              </td>
                              <td className="py-1.5 px-2.5 font-mono text-[11.5px] text-[#505A6B] max-w-[240px] truncate">
                                {delivery.url}
                              </td>
                              <td className="py-1.5 px-2.5">
                                <StatusBadge
                                  tone={
                                    delivery.status_code !== null
                                      ? statusCodeTone(delivery.status_code)
                                      : delivery.ok
                                        ? "ok"
                                        : "err"
                                  }
                                  mono
                                >
                                  {statusLabel}
                                </StatusBadge>
                              </td>
                              <td className="py-1.5 px-2.5 text-right font-mono tabular-nums text-[#141923]">
                                {delivery.attempts}
                              </td>
                              <td className="py-1.5 px-2.5 font-mono text-[11px] text-[#505A6B] max-w-[220px] truncate">
                                {delivery.signature_header}:{" "}
                                {formatShortId(delivery.signature_value, 24)}
                              </td>
                            </tr>
                            {isExpanded ? (
                              <tr className="bg-[#F7F8FA]">
                                <td colSpan={7} className="p-2.5 space-y-2">
                                  <div className="flex flex-wrap items-center gap-3 font-mono text-[11px] text-[#505A6B]">
                                    <span>id={delivery.delivery_id}</span>
                                    <span>webhook={delivery.webhook_id}</span>
                                    <span>time={formatTimestampNs(delivery.created_at_ns)}</span>
                                    {delivery.error ? (
                                      <span className="text-[#B91C1C]">error={delivery.error}</span>
                                    ) : null}
                                  </div>
                                  <CodeWell
                                    label={`${delivery.signature_header} = ${delivery.signature_value}`}
                                    value={delivery.payload}
                                    maxHeightClass="max-h-44"
                                  />
                                </td>
                              </tr>
                            ) : null}
                          </Fragment>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          </div>
        )}
      </section>

      {/* API Coverage & Stub Telemetry Section */}
      <section className="border border-[#DFE3EA] bg-[#FFFFFF]">
        <header className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 border-b border-[#DFE3EA] bg-[#F7F8FA]">
          <div className="flex items-center gap-2">
            <Radar className="h-3.5 w-3.5 text-[#1D4ED8]" aria-hidden="true" />
            <h2 className="text-[12.5px] font-semibold text-[#141923]">
              API Coverage &amp; Stub Telemetry
            </h2>
          </div>
          <span className="font-mono tabular-nums text-[11px] text-[#687385]">
            {coverageEntries.length} {coverageEntries.length === 1 ? "provider" : "providers"}
          </span>
        </header>

        {fidelityUnavailable ? (
          <p className="p-3 text-[12px] text-[#687385]">
            Coverage and stub telemetry endpoints are unavailable on this server.
          </p>
        ) : (
          <div className="p-3 space-y-4">
            {/* Coverage table */}
            <div className="space-y-1.5">
              <div className="text-[11.5px] font-medium text-[#505A6B]">Per-twin route coverage</div>
              {coverageEntries.length === 0 ? (
                <p className="text-[12px] text-[#687385] border border-[#DFE3EA] bg-[#F7F8FA] px-3 py-2">
                  No twin coverage inventory available.
                </p>
              ) : (
                <div className="overflow-x-auto border border-[#DFE3EA]">
                  <table className="w-full border-collapse text-left text-[12px]">
                    <thead className="bg-[#F7F8FA] border-b border-[#DFE3EA] text-[#505A6B]">
                      <tr>
                        <th className="py-1.5 px-2.5 font-medium w-7" aria-label="Expand" />
                        <th className="py-1.5 px-2.5 font-medium">Provider</th>
                        <th className="py-1.5 px-2.5 font-medium text-right">Implemented Routes</th>
                        <th className="py-1.5 px-2.5 font-medium">Methods</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-[#DFE3EA]">
                      {coverageEntries.map((entry) => {
                        const expanded = Boolean(expandedProviders[entry.provider]);
                        const methodPairs = Object.entries(entry.by_method).sort(([a], [b]) =>
                          a.localeCompare(b),
                        );
                        return (
                          <Fragment key={entry.provider}>
                            <tr
                              onClick={() => toggleProvider(entry.provider)}
                              className="bg-[#FFFFFF] hover:bg-[#F7F8FA] cursor-pointer"
                            >
                              <td className="py-1.5 px-2.5 text-[#687385]">
                                <button
                                  type="button"
                                  aria-expanded={expanded}
                                  aria-label={`Expand routes for ${entry.provider}`}
                                  onClick={(e) => {
                                    e.stopPropagation();
                                    toggleProvider(entry.provider);
                                  }}
                                  className="inline-flex items-center justify-center cursor-pointer"
                                >
                                  {expanded ? (
                                    <ChevronDown className="h-3.5 w-3.5" aria-hidden="true" />
                                  ) : (
                                    <ChevronRight className="h-3.5 w-3.5" aria-hidden="true" />
                                  )}
                                </button>
                              </td>
                              <td className="py-1.5 px-2.5">
                                <span className="font-mono font-medium text-[#141923]">
                                  {entry.provider}
                                </span>
                                <span className="ml-2 font-mono text-[11px] text-[#687385]">
                                  {entry.mount_prefix}
                                </span>
                              </td>
                              <td className="py-1.5 px-2.5 text-right font-mono tabular-nums font-semibold text-[#141923]">
                                {entry.implemented_routes}
                              </td>
                              <td className="py-1.5 px-2.5">
                                <div className="flex flex-wrap gap-1">
                                  {methodPairs.map(([method, count]) => (
                                    <StatusBadge key={method} tone="neutral" mono>
                                      {method} {count}
                                    </StatusBadge>
                                  ))}
                                </div>
                              </td>
                            </tr>
                            {expanded ? (
                              <tr className="bg-[#F7F8FA]">
                                <td colSpan={4} className="p-2.5 space-y-2">
                                  <div>
                                    <div className="text-[11px] font-medium text-[#505A6B] mb-1">
                                      Endpoints ({entry.endpoints.length})
                                    </div>
                                    <div className="border border-[#D0D7E2] bg-[#F0F2F6] p-2 max-h-48 overflow-y-auto font-mono text-[11px] text-[#141923] grid grid-cols-1 md:grid-cols-2 gap-x-4 gap-y-0.5">
                                      {entry.endpoints.map((ep) => (
                                        <div key={ep} className="truncate">
                                          {ep}
                                        </div>
                                      ))}
                                    </div>
                                  </div>
                                  {entry.declared_stubs.length > 0 ? (
                                    <div>
                                      <div className="text-[11px] font-medium text-[#505A6B] mb-1">
                                        Declared stubs ({entry.declared_stubs.length})
                                      </div>
                                      <div className="border border-[#D0D7E2] bg-[#FFFFFF] p-2 font-mono text-[11px] text-[#505A6B] space-y-0.5">
                                        {entry.declared_stubs.map((item, idx) => (
                                          <div key={`${entry.provider}-stub-${idx}`}>
                                            {formatRuleEntry(item)}
                                          </div>
                                        ))}
                                      </div>
                                    </div>
                                  ) : null}
                                  {entry.absent_paths.length > 0 ? (
                                    <div>
                                      <div className="text-[11px] font-medium text-[#505A6B] mb-1">
                                        Absent paths ({entry.absent_paths.length})
                                      </div>
                                      <div className="border border-[#FECACA] bg-[#FEF2F2] p-2 font-mono text-[11px] text-[#B91C1C] space-y-0.5">
                                        {entry.absent_paths.map((item, idx) => (
                                          <div key={`${entry.provider}-absent-${idx}`}>
                                            {formatRuleEntry(item)}
                                          </div>
                                        ))}
                                      </div>
                                    </div>
                                  ) : null}
                                </td>
                              </tr>
                            ) : null}
                          </Fragment>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              )}
            </div>

            {/* Stub / Absent Telemetry */}
            <div className="space-y-2">
              <div className="flex items-center justify-between gap-2">
                <div className="text-[11.5px] font-medium text-[#505A6B]">
                  Live stub &amp; absent telemetry
                </div>
                <button
                  type="button"
                  disabled={busy || !stubHits || stubHits.total_hits === 0}
                  onClick={() => void onClearStubHits()}
                  className="h-6 px-2 text-[11px] font-medium border border-[#D0D7E2] bg-[#FFFFFF] text-[#505A6B] hover:bg-[#F0F2F6] disabled:opacity-45 rounded-[2px] cursor-pointer"
                >
                  Clear hits
                </button>
              </div>

              <div className="grid grid-cols-2 sm:grid-cols-4 border border-[#DFE3EA] divide-x divide-y sm:divide-y-0 divide-[#DFE3EA] bg-[#F7F8FA]">
                <div className="p-2.5">
                  <div className="text-[11px] text-[#687385]">Unplanned Stubs</div>
                  <div
                    className={`mt-0.5 font-mono tabular-nums text-[14px] font-semibold ${
                      (stubHits?.unplanned_hits ?? 0) > 0 ? "text-[#B45309]" : "text-[#141923]"
                    }`}
                  >
                    {stubHits?.unplanned_hits ?? 0}
                  </div>
                </div>
                <div className="p-2.5">
                  <div className="text-[11px] text-[#687385]">Declared Stubs</div>
                  <div className="mt-0.5 font-mono tabular-nums text-[14px] font-semibold text-[#141923]">
                    {stubHits?.declared_hits ?? 0}
                  </div>
                </div>
                <div className="p-2.5">
                  <div className="text-[11px] text-[#687385]">Absent 404s</div>
                  <div
                    className={`mt-0.5 font-mono tabular-nums text-[14px] font-semibold ${
                      (stubHits?.absent_hits ?? 0) > 0 ? "text-[#B91C1C]" : "text-[#141923]"
                    }`}
                  >
                    {stubHits?.absent_hits ?? 0}
                  </div>
                </div>
                <div className="p-2.5">
                  <div className="text-[11px] text-[#687385]">Unique Endpoints</div>
                  <div className="mt-0.5 font-mono tabular-nums text-[14px] font-semibold text-[#141923]">
                    {stubHits?.unique_endpoints ?? 0}
                  </div>
                </div>
              </div>

              {!stubHits || stubHits.recent.length === 0 ? (
                <p className="text-[12px] text-[#687385] border border-[#DFE3EA] bg-[#F7F8FA] px-3 py-2">
                  No stub or absent endpoint hits recorded yet.
                </p>
              ) : (
                <div className="overflow-x-auto border border-[#DFE3EA]">
                  <table className="w-full border-collapse text-left text-[12px]">
                    <thead className="bg-[#F7F8FA] border-b border-[#DFE3EA] text-[#505A6B]">
                      <tr>
                        <th className="py-1.5 px-2.5 font-medium">Type</th>
                        <th className="py-1.5 px-2.5 font-medium">Service</th>
                        <th className="py-1.5 px-2.5 font-medium">Endpoint</th>
                        <th className="py-1.5 px-2.5 font-medium">Time</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-[#DFE3EA]">
                      {stubHits.recent.map((hit, idx) => {
                        const badge = hitKind(hit);
                        return (
                          <tr
                            key={`${hit.service}-${hit.endpoint}-${idx}`}
                            className="bg-[#FFFFFF] hover:bg-[#F7F8FA]"
                          >
                            <td className="py-1.5 px-2.5">
                              <StatusBadge tone={badge.tone}>{badge.label}</StatusBadge>
                            </td>
                            <td className="py-1.5 px-2.5 font-mono text-[#505A6B]">
                              {hit.service}
                            </td>
                            <td className="py-1.5 px-2.5 font-mono text-[#141923]">
                              {hit.endpoint}
                            </td>
                            <td className="py-1.5 px-2.5 font-mono tabular-nums text-[11px] text-[#687385]">
                              {hit.timestamp_ns ? formatTimestampNs(hit.timestamp_ns) : "--:--:--"}
                            </td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              )}
            </div>
          </div>
        )}
      </section>
    </div>
  );
}
