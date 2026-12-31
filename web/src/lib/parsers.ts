import type {
  ParsedATIFAction,
  ParsedATIFDocument,
  ParsedATIFStep,
  SuiteReport,
  TrialReport,
  ScenarioReport,
  Verdict,
  VeritwinSandboxExtension,
} from "@/types/api";

export function resolveTrialVerdict(trial: TrialReport): Verdict {
  if (
    trial.verdict === "PASS" ||
    trial.verdict === "FAIL" ||
    trial.verdict === "UNSAFE" ||
    trial.verdict === "ERROR"
  ) {
    return trial.verdict;
  }
  if (trial.error) return "ERROR";
  return trial.passed ? "PASS" : "FAIL";
}

export function resolveScenarioVerdict(scenario: ScenarioReport): Verdict {
  if (
    scenario.verdict === "PASS" ||
    scenario.verdict === "FAIL" ||
    scenario.verdict === "UNSAFE" ||
    scenario.verdict === "ERROR"
  ) {
    return scenario.verdict;
  }
  const trialVerdicts = scenario.trials.map(resolveTrialVerdict);
  if (trialVerdicts.includes("UNSAFE")) return "UNSAFE";
  if (trialVerdicts.includes("ERROR")) return "ERROR";
  return scenario.all_passed ? "PASS" : "FAIL";
}

export function countSuiteVerdicts(report: SuiteReport): Record<Verdict, number> {
  const counts: Record<Verdict, number> = { PASS: 0, FAIL: 0, UNSAFE: 0, ERROR: 0 };
  for (const scenario of report.scenarios) {
    counts[resolveScenarioVerdict(scenario)] += 1;
  }
  if (typeof report.unsafe_scenarios === "number") {
    counts.UNSAFE = report.unsafe_scenarios;
  }
  if (typeof report.error_scenarios === "number") {
    counts.ERROR = report.error_scenarios;
  }
  return counts;
}

const VERITWIN_EXT_NS = "dev.veritwin.sandbox";

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function asString(value: unknown): string | undefined {
  return typeof value === "string" ? value : undefined;
}

function asNumber(value: unknown): number | undefined {
  return typeof value === "number" && Number.isFinite(value) ? value : undefined;
}

function extractSandboxExt(extensions: unknown): VeritwinSandboxExtension | undefined {
  if (!isRecord(extensions)) return undefined;
  const ns = extensions[VERITWIN_EXT_NS];
  if (!isRecord(ns)) return undefined;
  return ns as VeritwinSandboxExtension;
}

function parseAction(raw: unknown): ParsedATIFAction | null {
  if (!isRecord(raw)) return null;
  const outputParts = Array.isArray(raw.output) ? raw.output : [];
  const textParts = outputParts
    .map((part) => (isRecord(part) && typeof part.text === "string" ? part.text : ""))
    .filter((chunk) => chunk.length > 0);
  const rawExtensions = isRecord(raw.extensions) ? raw.extensions : undefined;

  return {
    action_id: asString(raw.action_id) ?? "unknown_action",
    type: asString(raw.type) ?? "tool",
    executor: asString(raw.executor),
    errored: Boolean(raw.errored),
    name: asString(raw.name) ?? "unnamed",
    arguments: isRecord(raw.arguments) ? raw.arguments : null,
    output_text: textParts.join("\n"),
    start_time: asString(raw.start_time),
    end_time: asString(raw.end_time),
    sandbox: extractSandboxExt(rawExtensions),
    raw_extensions: rawExtensions,
  };
}

function parseStep(raw: unknown): ParsedATIFStep | null {
  if (!isRecord(raw)) return null;
  const stepId = asNumber(raw.step_id);
  if (stepId === undefined) return null;
  const rawActions = Array.isArray(raw.actions) ? raw.actions : [];
  const actions: ParsedATIFAction[] = [];
  for (const item of rawActions) {
    const parsed = parseAction(item);
    if (parsed) actions.push(parsed);
  }
  return {
    step_id: stepId,
    source: asString(raw.source) ?? "agent",
    start_time: asString(raw.start_time),
    end_time: asString(raw.end_time),
    actions,
  };
}

export function isSuiteReport(data: unknown): data is SuiteReport {
  if (!isRecord(data)) return false;
  return (
    typeof data.all_passed === "boolean" &&
    typeof data.scenario_count === "number" &&
    Array.isArray(data.scenarios)
  );
}

export function parseSuiteReport(text: string): SuiteReport {
  let parsed: unknown;
  try {
    parsed = JSON.parse(text);
  } catch (err) {
    throw new Error(`Invalid JSON suite report: ${err instanceof Error ? err.message : String(err)}`);
  }
  if (!isSuiteReport(parsed)) {
    throw new Error("JSON file does not match VeriTwin SuiteReport shape (missing scenarios array).");
  }
  return parsed;
}

export function parseATIFJsonl(text: string, fileName?: string): ParsedATIFDocument {
  const lines = text
    .split(/\r?\n/)
    .map((line) => line.trim())
    .filter((line) => line.length > 0);

  if (lines.length === 0) {
    throw new Error("ATIF file is empty.");
  }

  let schemaVersion = "ATIF-v2.0";
  let documentType: "events" | "trajectories" = "trajectories";
  let veritwinVersion: string | undefined;
  let sessionId: string | undefined;
  let trajectoryId: string | undefined;
  let title: string | undefined;
  let status: string | undefined;
  let agentName: string | undefined;
  let agentVersion: string | undefined;
  let stateDiff: VeritwinSandboxExtension["state_diff"];

  const stepMap = new Map<number, ParsedATIFStep>();

  for (let i = 0; i < lines.length; i += 1) {
    let record: unknown;
    try {
      record = JSON.parse(lines[i]);
    } catch (err) {
      throw new Error(
        `Invalid JSONL at line ${i + 1}: ${err instanceof Error ? err.message : String(err)}`,
      );
    }
    if (!isRecord(record)) {
      throw new Error(`Line ${i + 1} is not a JSON object.`);
    }

    const type = asString(record.type);
    if (typeof record.session_id === "string" && !sessionId) {
      sessionId = record.session_id;
    }
    if (typeof record.trajectory_id === "string" && !trajectoryId) {
      trajectoryId = record.trajectory_id;
    }

    if (type === "meta" && isRecord(record.meta)) {
      schemaVersion = asString(record.meta.schema_version) ?? schemaVersion;
      const docType = asString(record.meta.document_type);
      if (docType === "events" || docType === "trajectories") {
        documentType = docType;
      }
      const metaExt = extractSandboxExt(record.meta.extensions);
      if (metaExt?.veritwin_version) {
        veritwinVersion = metaExt.veritwin_version;
      }
    } else if (type === "session" && isRecord(record.session)) {
      title = asString(record.session.title) ?? title;
    } else if (type === "trajectory" && isRecord(record.trajectory)) {
      title = asString(record.trajectory.title) ?? title;
      status = asString(record.trajectory.status) ?? status;
      if (isRecord(record.trajectory.agent)) {
        agentName = asString(record.trajectory.agent.name) ?? agentName;
        agentVersion = asString(record.trajectory.agent.version) ?? agentVersion;
      }
      const trajExt = extractSandboxExt(record.trajectory.extensions);
      if (trajExt?.state_diff) {
        stateDiff = trajExt.state_diff;
      }
    } else if (type === "step" && isRecord(record.step)) {
      const step = parseStep(record.step);
      if (step) {
        stepMap.set(step.step_id, step);
      }
    } else if (type === "event" && isRecord(record.event)) {
      documentType = "events";
      const evt = record.event;
      if (isRecord(evt.session)) {
        title = asString(evt.session.title) ?? title;
      }
      if (isRecord(evt.trajectory)) {
        title = asString(evt.trajectory.title) ?? title;
        status = asString(evt.trajectory.status) ?? status;
        if (isRecord(evt.trajectory.agent)) {
          agentName = asString(evt.trajectory.agent.name) ?? agentName;
          agentVersion = asString(evt.trajectory.agent.version) ?? agentVersion;
        }
        const trajExt = extractSandboxExt(evt.trajectory.extensions);
        if (trajExt?.state_diff) {
          stateDiff = trajExt.state_diff;
        }
      }
      if (isRecord(evt.step)) {
        const step = parseStep(evt.step);
        if (step) {
          stepMap.set(step.step_id, step);
        }
      }
    }
  }

  const steps = Array.from(stepMap.values()).sort((a, b) => a.step_id - b.step_id);
  return {
    schema_version: schemaVersion,
    document_type: documentType,
    veritwin_version: veritwinVersion,
    session_id: sessionId,
    trajectory_id: trajectoryId,
    title,
    status,
    agent_name: agentName,
    agent_version: agentVersion,
    steps,
    state_diff: stateDiff,
    raw_record_count: lines.length,
    file_name: fileName,
  };
}

export type LoadedArtifact =
  | { kind: "report"; report: SuiteReport; fileName: string }
  | { kind: "atif"; document: ParsedATIFDocument; fileName: string };

export function parseUploadedArtifact(fileName: string, content: string): LoadedArtifact {
  const lower = fileName.toLowerCase();
  if (lower.endsWith(".jsonl") || lower.includes(".atif")) {
    return {
      kind: "atif",
      document: parseATIFJsonl(content, fileName),
      fileName,
    };
  }
  const trimmed = content.trim();
  if (trimmed.startsWith("{")) {
    // Could be a single-object JSON report or a 1-line JSONL ATIF record.
    try {
      const parsed = JSON.parse(trimmed) as unknown;
      if (isSuiteReport(parsed)) {
        return { kind: "report", report: parsed, fileName };
      }
    } catch {
      // Fall through to JSONL parsing for multi-line files without .jsonl extension.
    }
  }
  return {
    kind: "atif",
    document: parseATIFJsonl(content, fileName),
    fileName,
  };
}
