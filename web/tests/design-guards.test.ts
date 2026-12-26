import fs from "node:fs";
import path from "node:path";
import { describe, expect, it } from "vitest";

const SRC_DIR = path.resolve(__dirname, "../src");

function walkFiles(dir: string): string[] {
  const entries = fs.readdirSync(dir, { withFileTypes: true });
  const results: string[] = [];
  for (const entry of entries) {
    const full = path.join(dir, entry.name);
    if (entry.isDirectory()) {
      results.push(...walkFiles(full));
    } else {
      results.push(full);
    }
  }
  return results;
}

describe("anti-slop visual guards", () => {
  it("contains zero forbidden gradient, glassmorphism, pulse, or external CDN tokens in web/src", () => {
    const files = walkFiles(SRC_DIR);
    expect(files.length).toBeGreaterThan(0);

    const forbiddenPatterns: { label: string; regex: RegExp }[] = [
      { label: "gradient token", regex: /gradient/i },
      { label: "backdrop-blur", regex: /backdrop-blur/i },
      { label: "animate-pulse", regex: /animate-pulse/i },
      { label: "Tailwind bg-linear-*", regex: /\bbg-linear-/ },
      { label: "Tailwind from-/via-/to- class", regex: /\b(from|via|to)-(slate|gray|zinc|neutral|stone|red|amber|yellow|green|emerald|blue|indigo|violet|purple|pink|\[#)/ },
      { label: "external font CDN", regex: /fonts\.(googleapis|gstatic)\.com/i },
      { label: "arrow appended to button text", regex: />\s*[^<]*→\s*<\/button>/ },
    ];

    const violations: string[] = [];
    for (const file of files) {
      const content = fs.readFileSync(file, "utf-8");
      const rel = path.relative(SRC_DIR, file);
      for (const { label, regex } of forbiddenPatterns) {
        if (regex.test(content)) {
          violations.push(`${rel}: matched ${label}`);
        }
      }
    }

    expect(violations).toEqual([]);
  });
});
