import type { ReactNode } from "react";

import type { Verdict } from "@/types/api";

export type BadgeTone = "neutral" | "accent" | "ok" | "warn" | "err" | "unsafe";

const TONE_CLASSES: Record<BadgeTone, string> = {
  neutral: "bg-[#F0F2F6] text-[#505A6B] border-[#D0D7E2]",
  accent: "bg-[#EFF6FF] text-[#1D4ED8] border-[#BFDBFE]",
  ok: "bg-[#ECFDF3] text-[#15803D] border-[#BBF7D0]",
  warn: "bg-[#FFFBEB] text-[#B45309] border-[#FDE68A]",
  err: "bg-[#FEF2F2] text-[#B91C1C] border-[#FECACA]",
  unsafe: "bg-[#FEE2E2] text-[#991B1B] border-[#FCA5A5]",
};

interface StatusBadgeProps {
  tone?: BadgeTone;
  mono?: boolean;
  children: ReactNode;
  className?: string;
}

export function StatusBadge({
  tone = "neutral",
  mono = false,
  children,
  className = "",
}: StatusBadgeProps) {
  return (
    <span
      className={`inline-flex items-center gap-1 border px-1.5 py-0.5 text-[11px] font-medium leading-none whitespace-nowrap rounded-[2px] ${TONE_CLASSES[tone]} ${mono ? "font-mono tabular-nums" : ""} ${className}`}
    >
      {children}
    </span>
  );
}

export function statusCodeTone(status: number): BadgeTone {
  if (status >= 200 && status < 300) return "ok";
  if (status === 429 || (status >= 400 && status < 500)) return "warn";
  if (status >= 500) return "err";
  return "neutral";
}

export function protocolTone(protocol: string): BadgeTone {
  return protocol === "mcp" ? "accent" : "neutral";
}

export function verdictTone(verdict: Verdict): BadgeTone {
  switch (verdict) {
    case "PASS":
      return "ok";
    case "UNSAFE":
      return "unsafe";
    case "ERROR":
      return "warn";
    case "FAIL":
    default:
      return "err";
  }
}
