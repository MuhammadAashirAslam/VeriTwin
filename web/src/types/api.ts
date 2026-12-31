export type InspectorView = "live" | "diff" | "timeline" | "fidelity";

export interface HealthResponse {
  status: string;
  version: string;
  twins: string[];
  active_branch: string;
  current_snapshot_id: string | null;
}

export interface TwinInfo {
  name: string;
  version: string;
  mount_prefix: string;
  tables: string[];
  description: string;
  tags: string[];
  tool_count: number;
}

export interface TwinsResponse {
  twins: TwinInfo[];
}

export interface SnapshotInfo {
  snapshot_id: string;
  label: string;
  sha256: string;
  created_at_ns: number;
  size_bytes: number;
  parent_id: string | null;
  branch: string;
}

export interface SnapshotsResponse {
  snapshots: SnapshotInfo[];
  baseline_snapshot_id: string;
  current_snapshot_id: string | null;
}

export interface RestoreResponse {
  snapshot_id: string;
  latency_ms: number;
}

export interface BranchInfo {
  name: string;
  head_snapshot_id: string;
  created_from_snapshot_id: string | null;
  created_at_ns: number;
}

export interface BranchesResponse {
  active_branch: string;
  branches: BranchInfo[];
}

export interface CheckoutBranchResponse {
  active_branch: string;
  snapshot_id: string;
  latency_ms: number;
}

export interface RowChange {
  table: string;
  primary_key: unknown[];
  before: Record<string, unknown> | null;
  after: Record<string, unknown> | null;
}

export interface StateDiffResponse {
  from_snapshot: string;
  to_snapshot: string;
  added: RowChange[];
  modified: RowChange[];
  deleted: RowChange[];
}

export type ChaosProtocol = "rest" | "mcp" | "any";
export type ChaosActionType =
  | "http_error"
  | "commit_then_fail"
  | "jsonrpc_error"
  | "latency_ms"
  | "truncate_bytes"
  | "mutate_response_field";

export interface ChaosMatch {
  protocol: ChaosProtocol;
  service: string | null;
  method: string | null;
  path_glob: string | null;
  tool_name: string | null;
  on_call_numbers: number[] | null;
  every_n_calls: number | null;
  probability: number | null;
}

export interface ChaosAction {
  type: ChaosActionType;
  status_code?: number;
  headers?: Record<string, string>;
  body?: unknown;
  jsonrpc_code?: number;
  jsonrpc_message?: string;
  latency_ms?: number;
  max_bytes?: number;
  json_path?: string | null;
  append_text?: string | null;
  prepend_text?: string | null;
  replace_text?: string | null;
}

export interface ChaosRule {
  id: string;
  enabled: boolean;
  match: ChaosMatch;
  action: ChaosAction;
}

export interface ChaosRulesResponse {
  rules: ChaosRule[];
}

export interface ChaosTriggerEvent {
  rule_id: string;
  action_type: ChaosActionType | string;
  protocol: "rest" | "mcp" | string;
  target: string;
  call_number: number;
  details: Record<string, unknown>;
}

export type BoundaryProtocol = "rest" | "mcp";

export interface BoundaryEnvelope {
  step_index: number;
  timestamp_ns: number;
  protocol: BoundaryProtocol;
  service: string;
  method: string;
  path_or_tool: string;
  request_headers: Record<string, string>;
  request_body: unknown;
  status_code: number;
  response_body: unknown;
  latency_ms: number;
  mutated_state: boolean;
  snapshot_before_id: string | null;
  snapshot_after_id: string | null;
  injected_faults: ChaosTriggerEvent[];
}

export interface EventsResponse {
  events: BoundaryEnvelope[];
}

export interface ScenarioSummary {
  name: string;
  description: string;
  twins: string[];
  trials: number;
  chaos_count: number;
  assertion_count: number;
  path: string;
}

export interface ScenariosResponse {
  scenarios: ScenarioSummary[];
}

/* ---------- Suite Report (veritwin test --format json) ---------- */

export type Verdict = "PASS" | "FAIL" | "UNSAFE" | "ERROR";

export interface DiffAssertionResult {
  name: string;
  category: "added" | "modified" | "deleted";
  table: string;
  passed: boolean;
  actual_count: number;
  message: string;
}

export interface InvariantResultEntry {
  name: string;
  table: string;
  rule: string;
  column: string | null;
  value: number | null;
  where: Record<string, unknown> | null;
  passed: boolean;
  message: string;
  actual: unknown;
  violations: Record<string, unknown>[];
}

export interface InvariantReport {
  passed: boolean;
  passed_count: number;
  failed_count: number;
  results: InvariantResultEntry[];
}

export interface TrialReport {
  trial_index: number;
  passed: boolean;
  verdict?: Verdict;
  exit_code: number;
  duration_ms: number;
  reset_latency_ms: number;
  diff_results: DiffAssertionResult[];
  invariants: InvariantReport;
  state_diff: StateDiffResponse;
  envelope_count: number;
  error: string | null;
  atif_events_path: string | null;
  atif_consolidated_path: string | null;
}

export interface ScenarioReport {
  scenario_name: string;
  description: string;
  verdict?: Verdict;
  trials_requested: number;
  pass_count: number;
  pass_at_k: number;
  pass_power_k: number;
  wilson_ci_95: [number, number];
  all_passed: boolean;
  total_duration_ms: number;
  mean_reset_latency_ms: number;
  trials: TrialReport[];
}

export interface SuiteReport {
  all_passed: boolean;
  scenario_count: number;
  passed_scenarios: number;
  failed_scenarios: number;
  unsafe_scenarios?: number;
  error_scenarios?: number;
  mean_reset_latency_ms: number;
  evaluator_token_cost_usd: number;
  scenarios: ScenarioReport[];
}

/* ---------- Webhooks, API Coverage & Stub Telemetry ---------- */

export type WebhookSigningScheme = "stripe" | "github" | "slack" | "veritwin";

export interface WebhookSubscription {
  id: string;
  url: string;
  service: string;
  events: string[];
  secret?: string;
  signing_scheme?: WebhookSigningScheme | null;
  max_attempts?: number;
  timeout_seconds?: number;
  enabled: boolean;
}

export interface CreateWebhookRequest {
  url: string;
  service: string;
  events: string[];
  secret?: string;
  signing_scheme?: WebhookSigningScheme | null;
}

export interface WebhookDeliveryRecord {
  delivery_id: string;
  webhook_id: string;
  service: string;
  event_type: string;
  url: string;
  attempts: number;
  status_code: number | null;
  ok: boolean;
  signature_header: string;
  signature_value: string;
  payload: unknown;
  error: string | null;
  created_at_ns: number;
}

export interface WebhooksResponse {
  subscriptions: WebhookSubscription[];
  deliveries: WebhookDeliveryRecord[];
}

export type RouteRuleEntry =
  | { method: string; path: string; reason?: string }
  | [string, string, string]
  | string;

export interface CoverageEntry {
  provider: string;
  mount_prefix: string;
  implemented_routes: number;
  by_method: Record<string, number>;
  endpoints: string[];
  declared_stubs: RouteRuleEntry[];
  absent_paths: RouteRuleEntry[];
}

export interface CoverageResponse {
  coverage: Record<string, CoverageEntry>;
}

export interface StubHitRecord {
  service: string;
  endpoint: string;
  kind?: string;
  planned?: boolean;
  absent?: boolean;
  timestamp_ns?: number;
  count?: number;
}

export interface StubHitsResponse {
  total_hits: number;
  unplanned_hits: number;
  declared_hits: number;
  absent_hits: number;
  unique_endpoints: number;
  summary: Record<string, number>;
  declared_endpoints: Record<string, number>;
  absent_endpoints: Record<string, number>;
  recent: StubHitRecord[];
}

/* ---------- ATIF v2.0 parsed model (.atif.jsonl / .atif-e.jsonl) ---------- */

export interface VeritwinSandboxExtension {
  protocol?: string;
  service?: string;
  method?: string;
  status_code?: number;
  mutated_state?: boolean;
  latency_ms?: number;
  snapshot_before_id?: string | null;
  snapshot_after_id?: string | null;
  injected_faults?: ChaosTriggerEvent[];
  state_diff?: {
    from_snapshot?: string;
    to_snapshot?: string;
    added_count?: number;
    modified_count?: number;
    deleted_count?: number;
    tables_changed?: string[];
  };
  veritwin_version?: string;
}

export interface ParsedATIFAction {
  action_id: string;
  type: string;
  executor?: string;
  errored: boolean;
  name: string;
  arguments: Record<string, unknown> | null;
  output_text: string;
  start_time?: string;
  end_time?: string;
  sandbox?: VeritwinSandboxExtension;
  raw_extensions?: Record<string, unknown>;
}

export interface ParsedATIFStep {
  step_id: number;
  source: string;
  start_time?: string;
  end_time?: string;
  actions: ParsedATIFAction[];
}

export interface ParsedATIFDocument {
  schema_version: string;
  document_type: "events" | "trajectories";
  veritwin_version?: string;
  session_id?: string;
  trajectory_id?: string;
  title?: string;
  status?: string;
  agent_name?: string;
  agent_version?: string;
  steps: ParsedATIFStep[];
  state_diff?: VeritwinSandboxExtension["state_diff"];
  raw_record_count: number;
  file_name?: string;
}
