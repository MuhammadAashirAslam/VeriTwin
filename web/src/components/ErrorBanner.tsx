import { AlertTriangle, X } from "lucide-react";

interface ErrorBannerProps {
  message: string;
  tone?: "err" | "warn";
  onDismiss?: () => void;
}

export function ErrorBanner({ message, tone = "err", onDismiss }: ErrorBannerProps) {
  const classes =
    tone === "err"
      ? "bg-[#FEF2F2] border-[#FECACA] text-[#B91C1C]"
      : "bg-[#FFFBEB] border-[#FDE68A] text-[#B45309]";

  return (
    <div
      role="alert"
      className={`flex items-start justify-between gap-2 border px-3 py-2 text-[12px] ${classes}`}
    >
      <div className="flex items-start gap-2 min-w-0">
        <AlertTriangle className="h-3.5 w-3.5 shrink-0 mt-0.5" aria-hidden="true" />
        <span className="break-words">{message}</span>
      </div>
      {onDismiss ? (
        <button
          type="button"
          onClick={onDismiss}
          aria-label="Dismiss alert"
          className="shrink-0 p-0.5 hover:bg-black/5 rounded-[2px] cursor-pointer"
        >
          <X className="h-3.5 w-3.5" aria-hidden="true" />
        </button>
      ) : null}
    </div>
  );
}
