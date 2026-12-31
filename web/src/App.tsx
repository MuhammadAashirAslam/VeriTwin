import { useCallback, useEffect, useRef, useState } from "react";
import { ErrorBanner } from "@/components/ErrorBanner";
import { LiveFeedView } from "@/components/LiveFeedView";
import { Sidebar } from "@/components/Sidebar";
import { StateDiffView } from "@/components/StateDiffView";
import { TimelineView } from "@/components/TimelineView";
import { TopBar } from "@/components/TopBar";
import { WebhooksFidelityView } from "@/components/WebhooksFidelityView";
import { ApiError, veritwinApi } from "@/lib/api";
import { connectEventStream, type WsConnectionState } from "@/lib/ws";
import type {
  BoundaryEnvelope,
  BranchInfo,
  ChaosRule,
  CoverageEntry,
  CreateWebhookRequest,
  HealthResponse,
  InspectorView,
  ScenarioSummary,
  SnapshotInfo,
  StateDiffResponse,
  StubHitsResponse,
  TwinInfo,
  WebhookDeliveryRecord,
  WebhookSubscription,
} from "@/types/api";

const VIEW_PATHS: Record<InspectorView, string> = {
  live: "/ui/",
  diff: "/ui/diff",
  timeline: "/ui/timeline",
  fidelity: "/ui/fidelity",
};

function viewFromPathname(pathname: string): InspectorView {
  const clean = pathname.replace(/\/+$/, "");
  if (clean.endsWith("/diff")) return "diff";
  if (clean.endsWith("/timeline")) return "timeline";
  if (clean.endsWith("/fidelity")) return "fidelity";
  return "live";
}

function mergeEvent(prev: BoundaryEnvelope[], incoming: BoundaryEnvelope): BoundaryEnvelope[] {
  if (prev.some((evt) => evt.step_index === incoming.step_index)) {
    return prev;
  }
  const next = [...prev, incoming];
  next.sort((a, b) => a.step_index - b.step_index);
  return next;
}

export function App() {
  const [activeView, setActiveView] = useState<InspectorView>(() =>
    viewFromPathname(window.location.pathname),
  );
  const [sidebarOpen, setSidebarOpen] = useState(false);

  const [health, setHealth] = useState<HealthResponse | null>(null);
  const [twins, setTwins] = useState<TwinInfo[]>([]);
  const [events, setEvents] = useState<BoundaryEnvelope[]>([]);
  const [snapshots, setSnapshots] = useState<SnapshotInfo[]>([]);
  const [baselineSnapshotId, setBaselineSnapshotId] = useState<string>("");
  const [branches, setBranches] = useState<BranchInfo[]>([]);
  const [activeBranch, setActiveBranch] = useState<string>("main");
  const [chaosRules, setChaosRules] = useState<ChaosRule[]>([]);
  const [scenarios, setScenarios] = useState<ScenarioSummary[]>([]);
  const [scenariosUnavailable, setScenariosUnavailable] = useState(false);

  const [webhookSubscriptions, setWebhookSubscriptions] = useState<WebhookSubscription[]>([]);
  const [webhookDeliveries, setWebhookDeliveries] = useState<WebhookDeliveryRecord[]>([]);
  const [webhooksUnavailable, setWebhooksUnavailable] = useState(false);
  const [coverage, setCoverage] = useState<Record<string, CoverageEntry>>({});
  const [stubHits, setStubHits] = useState<StubHitsResponse | null>(null);
  const [fidelityUnavailable, setFidelityUnavailable] = useState(false);

  const [fromSnapshot, setFromSnapshot] = useState<string>("");
  const [toSnapshot, setToSnapshot] = useState<string>("");
  const [tableFilter, setTableFilter] = useState<string>("all");
  const [diff, setDiff] = useState<StateDiffResponse | null>(null);
  const [diffLoading, setDiffLoading] = useState(false);

  const [wsStatus, setWsStatus] = useState<WsConnectionState>("connecting");
  const [busyAction, setBusyAction] = useState<string | null>(null);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);
  const [noticeMessage, setNoticeMessage] = useState<string | null>(null);

  const initializedDiffSelection = useRef(false);

  const navigateView = useCallback((view: InspectorView) => {
    setActiveView(view);
    if (window.location.pathname.startsWith("/ui")) {
      const target = VIEW_PATHS[view];
      if (window.location.pathname !== target) {
        window.history.pushState({ view }, "", target);
      }
    }
  }, []);

  useEffect(() => {
    const onPopState = () => {
      setActiveView(viewFromPathname(window.location.pathname));
    };
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, []);

  const loadAll = useCallback(async (isManualRefresh = false) => {
    if (isManualRefresh) setBusyAction("refresh");
    try {
      const [healthRes, twinsRes, snapRes, branchRes, eventsRes, chaosRes] = await Promise.all([
        veritwinApi.getHealth(),
        veritwinApi.getTwins(),
        veritwinApi.getSnapshots(),
        veritwinApi.getBranches(),
        veritwinApi.getEvents(),
        veritwinApi.getChaosRules(),
      ]);

      setHealth(healthRes);
      setTwins(twinsRes.twins);
      setSnapshots(snapRes.snapshots);
      setBaselineSnapshotId(snapRes.baseline_snapshot_id);
      setBranches(branchRes.branches);
      setActiveBranch(branchRes.active_branch || healthRes.active_branch);
      setEvents(eventsRes.events);
      setChaosRules(chaosRes.rules);

      if (!initializedDiffSelection.current && snapRes.snapshots.length > 0) {
        const baseline = snapRes.baseline_snapshot_id || snapRes.snapshots[0].snapshot_id;
        const latest =
          snapRes.current_snapshot_id ||
          snapRes.snapshots[snapRes.snapshots.length - 1].snapshot_id;
        setFromSnapshot(baseline);
        setToSnapshot(latest);
        initializedDiffSelection.current = true;
      }

      try {
        const scenariosRes = await veritwinApi.getScenarios();
        setScenarios(scenariosRes.scenarios);
        setScenariosUnavailable(false);
      } catch (err) {
        if (err instanceof ApiError && (err.status === 404 || err.status === 405)) {
          setScenariosUnavailable(true);
        } else {
          setScenariosUnavailable(true);
        }
      }

      try {
        const webhooksRes = await veritwinApi.getWebhooks();
        setWebhookSubscriptions(webhooksRes.subscriptions);
        setWebhookDeliveries(webhooksRes.deliveries);
        setWebhooksUnavailable(false);
      } catch {
        setWebhooksUnavailable(true);
      }

      try {
        const [covRes, stubRes] = await Promise.all([
          veritwinApi.getCoverage(),
          veritwinApi.getStubHits(),
        ]);
        setCoverage(covRes.coverage);
        setStubHits(stubRes);
        setFidelityUnavailable(false);
      } catch {
        setFidelityUnavailable(true);
      }

      setErrorMessage(null);
    } catch (err) {
      setErrorMessage(
        err instanceof Error ? `Failed to load server state: ${err.message}` : "Failed to connect to VeriTwin server.",
      );
    } finally {
      if (isManualRefresh) setBusyAction(null);
    }
  }, []);

  useEffect(() => {
    void loadAll(false);
  }, [loadAll]);

  useEffect(() => {
    const disconnect = connectEventStream({
      onEvent: (envelope) => {
        setEvents((prev) => mergeEvent(prev, envelope));
        if (envelope.snapshot_after_id) {
          setHealth((prev) =>
            prev ? { ...prev, current_snapshot_id: envelope.snapshot_after_id } : prev,
          );
        }
      },
      onStatusChange: (status) => {
        setWsStatus(status);
      },
    });
    return disconnect;
  }, []);

  useEffect(() => {
    if (activeView !== "diff" || !fromSnapshot || !toSnapshot) {
      return;
    }
    let cancelled = false;
    setDiffLoading(true);
    veritwinApi
      .getDiff(fromSnapshot, toSnapshot)
      .then((result) => {
        if (!cancelled) {
          setDiff(result);
          setErrorMessage(null);
        }
      })
      .catch((err) => {
        if (!cancelled) {
          setDiff(null);
          setErrorMessage(err instanceof Error ? err.message : "Failed to compute diff.");
        }
      })
      .finally(() => {
        if (!cancelled) setDiffLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [activeView, fromSnapshot, toSnapshot]);

  const handleCaptureSnapshot = async () => {
    setBusyAction("snapshot");
    try {
      const created = await veritwinApi.createSnapshot("inspector-capture");
      const snapRes = await veritwinApi.getSnapshots();
      setSnapshots(snapRes.snapshots);
      setHealth((prev) =>
        prev ? { ...prev, current_snapshot_id: created.snapshot_id } : prev,
      );
      if (!fromSnapshot) {
        setFromSnapshot(baselineSnapshotId || created.snapshot_id);
      }
      setToSnapshot(created.snapshot_id);
      setNoticeMessage(`Captured snapshot ${created.snapshot_id.slice(0, 14)}.`);
      setErrorMessage(null);
    } catch (err) {
      setErrorMessage(err instanceof Error ? err.message : "Failed to capture snapshot.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleResetBaseline = async () => {
    setBusyAction("reset");
    try {
      const res = await veritwinApi.resetBaseline();
      await loadAll(false);
      setNoticeMessage(
        `Restored baseline ${res.snapshot_id.slice(0, 14)} in ${res.latency_ms.toFixed(2)} ms.`,
      );
      setErrorMessage(null);
    } catch (err) {
      setErrorMessage(err instanceof Error ? err.message : "Failed to reset baseline.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleClearJournal = async () => {
    setBusyAction("clear-events");
    try {
      await veritwinApi.clearEvents();
      setEvents([]);
      setErrorMessage(null);
    } catch (err) {
      setErrorMessage(err instanceof Error ? err.message : "Failed to clear event journal.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleAddChaosRule = async (rule: ChaosRule) => {
    setBusyAction("chaos");
    try {
      await veritwinApi.addChaosRule(rule);
      const updated = await veritwinApi.getChaosRules();
      setChaosRules(updated.rules);
      setNoticeMessage(`Active chaos rule saved: ${rule.id}.`);
      setErrorMessage(null);
    } catch (err) {
      const message = err instanceof Error ? err.message : "Failed to add chaos rule.";
      setErrorMessage(message);
      throw err;
    } finally {
      setBusyAction(null);
    }
  };

  const handleDeleteChaosRule = async (ruleId: string) => {
    setBusyAction("chaos");
    try {
      await veritwinApi.deleteChaosRule(ruleId);
      const updated = await veritwinApi.getChaosRules();
      setChaosRules(updated.rules);
      setErrorMessage(null);
    } catch (err) {
      setErrorMessage(err instanceof Error ? err.message : "Failed to delete chaos rule.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleResetChaosCounters = async () => {
    setBusyAction("chaos");
    try {
      await veritwinApi.resetChaosCounters();
      setNoticeMessage("Reset chaos call counters.");
      setErrorMessage(null);
    } catch (err) {
      setErrorMessage(err instanceof Error ? err.message : "Failed to reset chaos counters.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleCreateWebhook = async (
    payload: CreateWebhookRequest,
  ): Promise<WebhookSubscription | null> => {
    setBusyAction("webhooks");
    try {
      const created = await veritwinApi.createWebhook(payload);
      const updated = await veritwinApi.getWebhooks();
      setWebhookSubscriptions(updated.subscriptions);
      setWebhookDeliveries(updated.deliveries);
      setErrorMessage(null);
      return created;
    } catch (err) {
      const message = err instanceof Error ? err.message : "Failed to create webhook.";
      setErrorMessage(message);
      throw err;
    } finally {
      setBusyAction(null);
    }
  };

  const handleDeleteWebhook = async (webhookId: string) => {
    setBusyAction("webhooks");
    try {
      await veritwinApi.deleteWebhook(webhookId);
      const updated = await veritwinApi.getWebhooks();
      setWebhookSubscriptions(updated.subscriptions);
      setWebhookDeliveries(updated.deliveries);
      setErrorMessage(null);
    } catch (err) {
      setErrorMessage(err instanceof Error ? err.message : "Failed to delete webhook.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleClearWebhookDeliveries = async () => {
    setBusyAction("webhooks");
    try {
      await veritwinApi.clearWebhookDeliveries();
      setWebhookDeliveries([]);
      setErrorMessage(null);
    } catch (err) {
      setErrorMessage(err instanceof Error ? err.message : "Failed to clear delivery log.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleClearStubHits = async () => {
    setBusyAction("fidelity");
    try {
      await veritwinApi.clearStubHits();
      const updated = await veritwinApi.getStubHits();
      setStubHits(updated);
      setErrorMessage(null);
    } catch (err) {
      setErrorMessage(err instanceof Error ? err.message : "Failed to clear stub telemetry.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleOpenDiff = (beforeId: string, afterId: string) => {
    initializedDiffSelection.current = true;
    setFromSnapshot(beforeId);
    setToSnapshot(afterId);
    setTableFilter("all");
    navigateView("diff");
  };

  const handleSwapSnapshots = () => {
    const prevFrom = fromSnapshot;
    const prevTo = toSnapshot;
    setFromSnapshot(prevTo);
    setToSnapshot(prevFrom);
  };

  const handleCheckoutBranch = async (branchName: string) => {
    setBusyAction("branch");
    try {
      const res = await veritwinApi.checkoutBranch(branchName);
      setActiveBranch(res.active_branch);
      await loadAll(false);
      setToSnapshot(res.snapshot_id);
      setNoticeMessage(
        `Checked out branch ${res.active_branch} (${res.latency_ms.toFixed(2)} ms).`,
      );
      setErrorMessage(null);
    } catch (err) {
      setErrorMessage(err instanceof Error ? err.message : "Failed to checkout branch.");
    } finally {
      setBusyAction(null);
    }
  };

  const handleRestoreSnapshot = async (snapshotId: string) => {
    setBusyAction("restore");
    try {
      const res = await veritwinApi.restoreSnapshot(snapshotId);
      setHealth((prev) =>
        prev ? { ...prev, current_snapshot_id: res.snapshot_id } : prev,
      );
      setNoticeMessage(
        `Restored snapshot ${res.snapshot_id.slice(0, 14)} in ${res.latency_ms.toFixed(2)} ms.`,
      );
      setErrorMessage(null);
    } catch (err) {
      setErrorMessage(err instanceof Error ? err.message : "Failed to restore snapshot.");
    } finally {
      setBusyAction(null);
    }
  };

  const activeChaosCount = chaosRules.filter((rule) => rule.enabled).length;
  const twinNames = twins.map((t) => t.name);

  return (
    <div className="h-full flex flex-col bg-[#F7F8FA] text-[#141923] overflow-hidden">
      <TopBar
        version={health?.version ?? "0.1.0"}
        activeBranch={activeBranch}
        currentSnapshotId={health?.current_snapshot_id ?? null}
        wsStatus={wsStatus}
        busyAction={busyAction}
        onCaptureSnapshot={() => void handleCaptureSnapshot()}
        onResetBaseline={() => void handleResetBaseline()}
        onRefresh={() => void loadAll(true)}
        onToggleSidebar={() => setSidebarOpen((prev) => !prev)}
      />

      <div className="flex-1 min-h-0 flex overflow-hidden">
        <Sidebar
          activeView={activeView}
          onSelectView={navigateView}
          twins={twins}
          eventCount={events.length}
          snapshotCount={snapshots.length}
          activeChaosCount={activeChaosCount}
          open={sidebarOpen}
          onClose={() => setSidebarOpen(false)}
        />

        <main className="flex-1 min-w-0 min-h-0 flex flex-col overflow-hidden">
          {errorMessage ? (
            <div className="shrink-0 p-2 pb-0">
              <ErrorBanner
                message={errorMessage}
                tone="err"
                onDismiss={() => setErrorMessage(null)}
              />
            </div>
          ) : null}

          {noticeMessage ? (
            <div className="shrink-0 px-3 py-1.5 bg-[#EFF6FF] border-b border-[#BFDBFE] text-[11.5px] text-[#1D4ED8] flex items-center justify-between gap-2">
              <span className="font-mono">{noticeMessage}</span>
              <button
                type="button"
                onClick={() => setNoticeMessage(null)}
                className="text-[11px] font-medium hover:underline cursor-pointer"
              >
                Dismiss
              </button>
            </div>
          ) : null}

          <div className="flex-1 min-h-0 overflow-hidden">
            {activeView === "live" ? (
              <LiveFeedView
                events={events}
                chaosRules={chaosRules}
                twins={twinNames}
                onClearJournal={handleClearJournal}
                onOpenDiff={handleOpenDiff}
                onAddChaosRule={handleAddChaosRule}
                onDeleteChaosRule={handleDeleteChaosRule}
                onResetChaosCounters={handleResetChaosCounters}
                busy={busyAction !== null}
              />
            ) : activeView === "diff" ? (
              <StateDiffView
                snapshots={snapshots}
                branches={branches}
                activeBranch={activeBranch}
                fromSnapshot={fromSnapshot}
                toSnapshot={toSnapshot}
                tableFilter={tableFilter}
                diff={diff}
                loading={diffLoading}
                busy={busyAction !== null}
                onChangeFrom={setFromSnapshot}
                onChangeTo={setToSnapshot}
                onSwap={handleSwapSnapshots}
                onChangeTableFilter={setTableFilter}
                onCheckoutBranch={handleCheckoutBranch}
                onRestoreSnapshot={handleRestoreSnapshot}
              />
            ) : activeView === "timeline" ? (
              <TimelineView
                events={events}
                scenarios={scenarios}
                scenariosUnavailable={scenariosUnavailable}
                onOpenDiff={handleOpenDiff}
              />
            ) : (
              <WebhooksFidelityView
                twins={twinNames}
                subscriptions={webhookSubscriptions}
                deliveries={webhookDeliveries}
                coverage={coverage}
                stubHits={stubHits}
                webhooksUnavailable={webhooksUnavailable}
                fidelityUnavailable={fidelityUnavailable}
                busy={busyAction !== null}
                onCreateWebhook={handleCreateWebhook}
                onDeleteWebhook={handleDeleteWebhook}
                onClearDeliveries={handleClearWebhookDeliveries}
                onClearStubHits={handleClearStubHits}
              />
            )}
          </div>
        </main>
      </div>
    </div>
  );
}

export default App;
