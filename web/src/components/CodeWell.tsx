import { Check, Copy } from "lucide-react";
import { useState } from "react";
import { formatJson } from "@/lib/format";

interface CodeWellProps {
  label: string;
  value: unknown;
  maxHeightClass?: string;
}

export function CodeWell({ label, value, maxHeightClass = "max-h-64" }: CodeWellProps) {
  const [copied, setCopied] = useState(false);
  const text = formatJson(value);

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      setTimeout(() => setCopied(false), 1200);
    } catch {
      // Ignore clipboard failures in restricted environments.
    }
  };

  return (
    <div className="border border-[#D0D7E2] bg-[#F0F2F6] rounded-[2px]">
      <div className="flex items-center justify-between border-b border-[#D0D7E2] bg-[#E8ECF2] px-2.5 py-1">
        <span className="text-[11px] font-medium text-[#505A6B]">{label}</span>
        <button
          type="button"
          onClick={handleCopy}
          className="inline-flex items-center gap-1 px-1.5 py-0.5 text-[11px] font-medium text-[#505A6B] hover:text-[#141923] hover:bg-[#DFE3EA] rounded-[2px] cursor-pointer"
        >
          {copied ? (
            <>
              <Check className="h-3 w-3 text-[#15803D]" aria-hidden="true" />
              Copied
            </>
          ) : (
            <>
              <Copy className="h-3 w-3" aria-hidden="true" />
              Copy
            </>
          )}
        </button>
      </div>
      <pre
        className={`overflow-auto p-2.5 text-[11.5px] leading-[1.5] font-mono text-[#141923] whitespace-pre-wrap break-words ${maxHeightClass}`}
      >
        {text}
      </pre>
    </div>
  );
}
