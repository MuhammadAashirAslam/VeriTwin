import { Activity, Database, FileCheck2, ShieldAlert, Webhook } from "lucide-react";
import type { InspectorView, TwinInfo } from "@/types/api";

interface SidebarProps {
  activeView: InspectorView;
  onSelectView: (view: InspectorView) => void;
  twins: TwinInfo[];
  eventCount: number;
  snapshotCount: number;
  activeChaosCount: number;
  open: boolean;
  onClose: () => void;
}

const NAV_ITEMS: { id: InspectorView; label: string; icon: typeof Activity }[] = [
  { id: "live", label: "Live Feed", icon: Activity },
  { id: "diff", label: "State Diff", icon: Database },
  { id: "timeline", label: "Reliability & ATIF", icon: FileCheck2 },
  { id: "fidelity", label: "Webhooks & Fidelity", icon: Webhook },
];

export function Sidebar({
  activeView,
  onSelectView,
  twins,
  eventCount,
  snapshotCount,
  activeChaosCount,
  open,
  onClose,
}: SidebarProps) {
  const counts: Record<InspectorView, string | null> = {
    live: String(eventCount),
    diff: String(snapshotCount),
    timeline: null,
    fidelity: null,
  };

  const content = (
    <nav
      aria-label="Inspector navigation"
      className="h-full w-[212px] shrink-0 border-r border-[#DFE3EA] bg-[#FFFFFF] flex flex-col justify-between overflow-y-auto"
    >
      <div className="p-2 space-y-4">
        <div>
          <div className="px-2 pb-1.5 text-[11px] font-medium text-[#687385]">Views</div>
          <ul className="space-y-0.5">
            {NAV_ITEMS.map(({ id, label, icon: Icon }) => {
              const active = activeView === id;
              const badge = counts[id];
              return (
                <li key={id}>
                  <button
                    type="button"
                    onClick={() => {
                      onSelectView(id);
                      onClose();
                    }}
                    aria-current={active ? "page" : undefined}
                    className={`w-full flex items-center justify-between px-2 py-1.5 text-[12.5px] font-medium rounded-[2px] border cursor-pointer text-left ${
                      active
                        ? "bg-[#EFF6FF] text-[#1D4ED8] border-[#BFDBFE]"
                        : "bg-transparent text-[#141923] border-transparent hover:bg-[#F7F8FA]"
                    }`}
                  >
                    <span className="flex items-center gap-2 min-w-0">
                      <Icon
                        className={`h-3.5 w-3.5 shrink-0 ${active ? "text-[#1D4ED8]" : "text-[#687385]"}`}
                        aria-hidden="true"
                      />
                      <span className="truncate">{label}</span>
                    </span>
                    {badge !== null ? (
                      <span
                        className={`font-mono tabular-nums text-[11px] px-1 rounded-[2px] ${
                          active ? "text-[#1D4ED8]" : "text-[#687385]"
                        }`}
                      >
                        {badge}
                      </span>
                    ) : null}
                  </button>
                </li>
              );
            })}
          </ul>
        </div>

        <div className="border-t border-[#DFE3EA] pt-3">
          <div className="flex items-center justify-between px-2 pb-1.5">
            <span className="text-[11px] font-medium text-[#687385]">Mounted twins</span>
            <span className="font-mono tabular-nums text-[11px] text-[#687385]">{twins.length}</span>
          </div>
          {twins.length === 0 ? (
            <p className="px-2 py-1 text-[11.5px] text-[#687385]">No twins mounted</p>
          ) : (
            <ul className="space-y-1">
              {twins.map((twin) => (
                <li
                  key={twin.name}
                  className="border border-[#DFE3EA] bg-[#F7F8FA] px-2 py-1.5 rounded-[2px]"
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="text-[12px] font-medium text-[#141923] truncate">
                      {twin.name}
                    </span>
                    <span className="font-mono tabular-nums text-[10.5px] text-[#505A6B] bg-[#FFFFFF] border border-[#DFE3EA] px-1 py-0.5 rounded-[2px]">
                      {twin.tool_count} tools
                    </span>
                  </div>
                  <div className="mt-0.5 font-mono text-[11px] text-[#687385] truncate">
                    {twin.mount_prefix}
                  </div>
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>

      <div className="border-t border-[#DFE3EA] p-2">
        <div
          className={`flex items-center justify-between border px-2 py-1.5 rounded-[2px] text-[11.5px] font-medium ${
            activeChaosCount > 0
              ? "bg-[#FFFBEB] border-[#FDE68A] text-[#B45309]"
              : "bg-[#F7F8FA] border-[#DFE3EA] text-[#505A6B]"
          }`}
        >
          <span className="inline-flex items-center gap-1.5">
            <ShieldAlert className="h-3.5 w-3.5 shrink-0" aria-hidden="true" />
            <span>Active chaos rules</span>
          </span>
          <span className="font-mono tabular-nums px-1.5 py-0.5 border border-current/25 rounded-[2px]">
            {activeChaosCount}
          </span>
        </div>
      </div>
    </nav>
  );

  return (
    <>
      <div className="hidden md:flex h-full shrink-0">{content}</div>
      {open ? (
        <div className="fixed inset-0 z-40 flex md:hidden">
          <div className="relative z-50 h-full">{content}</div>
          <button
            type="button"
            aria-label="Close navigation"
            onClick={onClose}
            className="flex-1 bg-black/25 cursor-pointer"
          />
        </div>
      ) : null}
    </>
  );
}
