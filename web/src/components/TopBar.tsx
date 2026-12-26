import { Camera, GitBranch, Menu, RefreshCw, RotateCcw } from "lucide-react";
import { formatShortId } from "@/lib/format";
import type { WsConnectionState } from "@/lib/ws";

interface TopBarProps {
  version: string;
  activeBranch: string;
  currentSnapshotId: string | null;
  wsStatus: WsConnectionState;
  busyAction: string | null;
  onCaptureSnapshot: () => void;
  onResetBaseline: () => void;
  onRefresh: () => void;
  onToggleSidebar: () => void;
}

const WS_META: Record<WsConnectionState, { label: string; dot: string; text: string }> = {
  connected: { label: "Live", dot: "bg-[#15803D]", text: "text-[#15803D]" },
  connecting: { label: "Connecting", dot: "bg-[#B45309]", text: "text-[#B45309]" },
  reconnecting: { label: "Reconnecting", dot: "bg-[#B45309]", text: "text-[#B45309]" },
  disconnected: { label: "Offline", dot: "bg-[#B91C1C]", text: "text-[#B91C1C]" },
};

export function TopBar({
  version,
  activeBranch,
  currentSnapshotId,
  wsStatus,
  busyAction,
  onCaptureSnapshot,
  onResetBaseline,
  onRefresh,
  onToggleSidebar,
}: TopBarProps) {
  const ws = WS_META[wsStatus];

  return (
    <header className="h-[44px] shrink-0 border-b border-[#DFE3EA] bg-[#FFFFFF] px-3 flex items-center justify-between gap-3">
      <div className="flex items-center gap-3 min-w-0">
        <button
          type="button"
          onClick={onToggleSidebar}
          aria-label="Toggle navigation"
          className="md:hidden inline-flex items-center justify-center h-7 w-7 border border-[#DFE3EA] bg-[#FFFFFF] text-[#505A6B] hover:bg-[#F0F2F6] rounded-[2px] cursor-pointer"
        >
          <Menu className="h-4 w-4" aria-hidden="true" />
        </button>

        {/* Flat geometric VeriTwin mark */}
        <div className="flex items-center gap-2 shrink-0">
          <svg
            width="20"
            height="20"
            viewBox="0 0 20 20"
            fill="none"
            aria-hidden="true"
            className="shrink-0"
          >
            <rect x="1" y="1" width="18" height="18" rx="2" fill="#1D4ED8" />
            <rect x="4" y="5" width="5" height="10" fill="#FFFFFF" />
            <rect x="11" y="5" width="5" height="4" fill="#BFDBFE" />
            <rect x="11" y="11" width="5" height="4" fill="#FFFFFF" />
          </svg>
          <span className="font-semibold text-[13.5px] tracking-[-0.01em] text-[#141923]">
            VeriTwin
          </span>
          <span className="font-mono tabular-nums text-[11px] text-[#687385] border border-[#DFE3EA] bg-[#F7F8FA] px-1.5 py-0.5 rounded-[2px]">
            v{version || "0.1.0"}
          </span>
        </div>

        <span className="hidden sm:inline-block h-4 w-px bg-[#DFE3EA]" aria-hidden="true" />

        <div
          className={`hidden sm:inline-flex items-center gap-1.5 text-[11.5px] font-medium ${ws.text}`}
          title={`Event stream WebSocket: ${ws.label}`}
        >
          <span className={`h-2 w-2 rounded-full ${ws.dot}`} aria-hidden="true" />
          <span>{ws.label}</span>
        </div>

        <span className="hidden lg:inline-block h-4 w-px bg-[#DFE3EA]" aria-hidden="true" />

        <div className="hidden lg:flex items-center gap-2 min-w-0 text-[11.5px]">
          <span className="inline-flex items-center gap-1 text-[#505A6B] font-mono bg-[#F0F2F6] border border-[#D0D7E2] px-1.5 py-0.5 rounded-[2px]">
            <GitBranch className="h-3 w-3 text-[#687385]" aria-hidden="true" />
            {activeBranch || "main"}
          </span>
          <span
            className="font-mono tabular-nums text-[#141923] bg-[#F7F8FA] border border-[#DFE3EA] px-1.5 py-0.5 rounded-[2px] truncate"
            title={currentSnapshotId ?? "No snapshot"}
          >
            {formatShortId(currentSnapshotId, 18)}
          </span>
        </div>
      </div>

      <div className="flex items-center gap-1.5 shrink-0">
        <button
          type="button"
          onClick={onCaptureSnapshot}
          disabled={busyAction !== null}
          className="inline-flex items-center gap-1.5 h-7 px-2.5 text-[12px] font-medium border border-[#1D4ED8] bg-[#1D4ED8] text-[#FFFFFF] hover:bg-[#1E40AF] disabled:opacity-50 rounded-[2px] cursor-pointer whitespace-nowrap"
        >
          <Camera className="h-3.5 w-3.5" aria-hidden="true" />
          <span className="hidden sm:inline">Capture snapshot</span>
        </button>

        <button
          type="button"
          onClick={onResetBaseline}
          disabled={busyAction !== null}
          className="inline-flex items-center gap-1.5 h-7 px-2.5 text-[12px] font-medium border border-[#D0D7E2] bg-[#FFFFFF] text-[#141923] hover:bg-[#F0F2F6] disabled:opacity-50 rounded-[2px] cursor-pointer whitespace-nowrap"
        >
          <RotateCcw className="h-3.5 w-3.5 text-[#505A6B]" aria-hidden="true" />
          <span className="hidden md:inline">Reset baseline</span>
        </button>

        <button
          type="button"
          onClick={onRefresh}
          disabled={busyAction !== null}
          title="Refresh state"
          aria-label="Refresh"
          className="inline-flex items-center gap-1.5 h-7 px-2 text-[12px] font-medium border border-[#D0D7E2] bg-[#FFFFFF] text-[#505A6B] hover:text-[#141923] hover:bg-[#F0F2F6] disabled:opacity-50 rounded-[2px] cursor-pointer"
        >
          <RefreshCw
            className={`h-3.5 w-3.5 ${busyAction === "refresh" ? "animate-spin" : ""}`}
            aria-hidden="true"
          />
          <span className="hidden xl:inline">Refresh</span>
        </button>
      </div>
    </header>
  );
}
