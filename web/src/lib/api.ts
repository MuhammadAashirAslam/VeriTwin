import type {
  BranchesResponse,
  ChaosRule,
  ChaosRulesResponse,
  CheckoutBranchResponse,
  CoverageResponse,
  CreateWebhookRequest,
  EventsResponse,
  HealthResponse,
  RestoreResponse,
  ScenariosResponse,
  SnapshotInfo,
  SnapshotsResponse,
  StateDiffResponse,
  StubHitsResponse,
  TwinsResponse,
  WebhookSubscription,
  WebhooksResponse,
} from "@/types/api";

export class ApiError extends Error {
  readonly status: number;

  constructor(message: string, status: number) {
    super(message);
    this.name = "ApiError";
    this.status = status;
  }
}

async function requestJson<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, {
    ...init,
    headers: {
      Accept: "application/json",
      ...(init?.body ? { "Content-Type": "application/json" } : {}),
      ...init?.headers,
    },
  });

  if (!response.ok) {
    let detail = `${response.status} ${response.statusText}`;
    try {
      const payload = (await response.json()) as { detail?: string };
      if (payload && typeof payload.detail === "string" && payload.detail.length > 0) {
        detail = payload.detail;
      }
    } catch {
      // Keep HTTP status fallback when response is not JSON.
    }
    throw new ApiError(detail, response.status);
  }

  return (await response.json()) as T;
}

export const veritwinApi = {
  getHealth(): Promise<HealthResponse> {
    return requestJson<HealthResponse>("/health");
  },

  getTwins(): Promise<TwinsResponse> {
    return requestJson<TwinsResponse>("/_veritwin/twins");
  },

  getSnapshots(): Promise<SnapshotsResponse> {
    return requestJson<SnapshotsResponse>("/_veritwin/snapshots");
  },

  createSnapshot(label = ""): Promise<SnapshotInfo> {
    return requestJson<SnapshotInfo>("/_veritwin/snapshots", {
      method: "POST",
      body: JSON.stringify({ label }),
    });
  },

  restoreSnapshot(snapshotId: string): Promise<RestoreResponse> {
    return requestJson<RestoreResponse>(
      `/_veritwin/snapshots/${encodeURIComponent(snapshotId)}/restore`,
      { method: "POST" },
    );
  },

  resetBaseline(): Promise<RestoreResponse> {
    return requestJson<RestoreResponse>("/_veritwin/reset", { method: "POST" });
  },

  getBranches(): Promise<BranchesResponse> {
    return requestJson<BranchesResponse>("/_veritwin/branches");
  },

  checkoutBranch(name: string): Promise<CheckoutBranchResponse> {
    return requestJson<CheckoutBranchResponse>(
      `/_veritwin/branches/${encodeURIComponent(name)}/checkout`,
      { method: "POST" },
    );
  },

  getDiff(fromSnapshot: string, toSnapshot: string, tables?: string[]): Promise<StateDiffResponse> {
    const params = new URLSearchParams({
      from: fromSnapshot,
      to: toSnapshot,
    });
    if (tables && tables.length > 0) {
      params.set("tables", tables.join(","));
    }
    return requestJson<StateDiffResponse>(`/_veritwin/diff?${params.toString()}`);
  },

  getEvents(params?: {
    service?: string;
    protocol?: string;
    since_step?: number;
  }): Promise<EventsResponse> {
    const search = new URLSearchParams();
    if (params?.service) search.set("service", params.service);
    if (params?.protocol) search.set("protocol", params.protocol);
    if (params?.since_step !== undefined) search.set("since_step", String(params.since_step));
    const qs = search.toString();
    return requestJson<EventsResponse>(qs ? `/_veritwin/events?${qs}` : "/_veritwin/events");
  },

  clearEvents(): Promise<{ cleared: boolean }> {
    return requestJson<{ cleared: boolean }>("/_veritwin/events", { method: "DELETE" });
  },

  getChaosRules(): Promise<ChaosRulesResponse> {
    return requestJson<ChaosRulesResponse>("/_veritwin/chaos/rules");
  },

  addChaosRule(rule: ChaosRule): Promise<ChaosRule> {
    return requestJson<ChaosRule>("/_veritwin/chaos/rules", {
      method: "POST",
      body: JSON.stringify(rule),
    });
  },

  deleteChaosRule(ruleId: string): Promise<{ deleted: string }> {
    return requestJson<{ deleted: string }>(
      `/_veritwin/chaos/rules/${encodeURIComponent(ruleId)}`,
      { method: "DELETE" },
    );
  },

  resetChaosCounters(): Promise<{ reset: boolean }> {
    return requestJson<{ reset: boolean }>("/_veritwin/chaos/reset", { method: "POST" });
  },

  getScenarios(): Promise<ScenariosResponse> {
    return requestJson<ScenariosResponse>("/_veritwin/scenarios");
  },

  getWebhooks(): Promise<WebhooksResponse> {
    return requestJson<WebhooksResponse>("/_veritwin/webhooks");
  },

  createWebhook(payload: CreateWebhookRequest): Promise<WebhookSubscription> {
    return requestJson<WebhookSubscription>("/_veritwin/webhooks", {
      method: "POST",
      body: JSON.stringify(payload),
    });
  },

  deleteWebhook(webhookId: string): Promise<{ deleted: string }> {
    return requestJson<{ deleted: string }>(
      `/_veritwin/webhooks/${encodeURIComponent(webhookId)}`,
      { method: "DELETE" },
    );
  },

  clearWebhookDeliveries(): Promise<{ cleared: boolean }> {
    return requestJson<{ cleared: boolean }>("/_veritwin/webhooks/deliveries", {
      method: "DELETE",
    });
  },

  getCoverage(service?: string): Promise<CoverageResponse> {
    const qs = service ? `?service=${encodeURIComponent(service)}` : "";
    return requestJson<CoverageResponse>(`/_veritwin/coverage${qs}`);
  },

  getStubHits(service?: string): Promise<StubHitsResponse> {
    const qs = service ? `?service=${encodeURIComponent(service)}` : "";
    return requestJson<StubHitsResponse>(`/_veritwin/stub-hits${qs}`);
  },

  clearStubHits(): Promise<{ cleared: boolean }> {
    return requestJson<{ cleared: boolean }>("/_veritwin/stub-hits", {
      method: "DELETE",
    });
  },
};
