export type ResearchMode = "DISCOVERY" | "BENCHMARK" | "SPECIFIED";

export type RunPhase =
  | "WAIT_SPEC"
  | "DISCOVER"
  | "SKIM"
  | "WAIT_PLAN"
  | "RESEARCH"
  | "VERIFY"
  | "SYNTHESIZE"
  | "DONE"
  | "PARTIAL"
  | "FAILED";

export interface PriceBook {
  version: string;
  p_hit: number;
  p_miss: number;
  p_out: number;
}

export interface BudgetState {
  budget_micro: number;
  verify_floor_micro: number;
  synthesize_floor_micro: number;
  token_limit: number;
  spent_micro: number;
  reserved_micro: number;
  spent_tokens: number;
  reserved_tokens: number;
}

export interface RubricItem {
  id: string;
  kind: "HARD_CONSTRAINT" | "COMPARISON";
  description?: string;
}

export interface HardConstraintsObj {
  license_allowlist: string[];
  languages: string[];
  allow_archived: boolean;
  max_size_kb: number | null;
}

export interface RepositorySpec {
  repo_identity: string;
  ref: string;
  depth?: "SKIM" | "DEEP";
}

export type AnchorSource =
  | { source_kind: "GITHUB"; repo_identity: string; ref?: string | null }
  | { source_kind: "LOCAL_COMMIT"; path: string; commit_sha: string }
  | { source_kind: "LOCAL_SYNTHETIC"; path: string };

export interface PlanSnapshot {
  snapshot_id: string;
  repo_identity: string;
  commit_sha: string;
  depth: "SKIM" | "DEEP";
  status?: string;
  coverage_status?: string;
  coverage_label?: string;
  is_anchor?: boolean;
  role?: string;
  source_kind?: string;
  depth_reason?: string;
  ranking_reason?: string;
  reuse_mode?: string;
  estimated_next_attempt_micro?: number;
  skim?: {
    positioning?: string;
    technology_stack?: string[];
    hard_constraint_assessment?: string[];
    information_gaps?: string[];
    architecture_features?: string[];
    benchmark_focus?: string[];
  } | null;
  reason?: string;
}

export interface ApprovalRecord {
  approval_id: string;
  subject: "ResearchSpec" | "ResearchPlan";
  subject_version: number;
  subject_hash: string;
  status: "PENDING" | "ACCEPTED" | "SUPERSEDED";
  decision_id?: string | null;
  body: Record<string, unknown>;
}

export interface ClaimRecord {
  claim_id: string;
  run_id: string;
  snapshot_id: string;
  rubric: string;
  statement: string;
  scope: "LOCAL" | "CROSS_FILE" | "GLOBAL" | "NEGATIVE";
  source: "SKIM" | "DEEP";
  status: "SUPPORTED" | "CONTRADICTED" | "INSUFFICIENT";
  evidence_ids: string[];
  search_ids?: string[];
  review_notes?: string;
  constraint_status?: "MET" | "UNMET" | "UNKNOWN";
  repair_count?: number;
  inherited_from_claim_id?: string;
  verification?: { method: string; version: string };
}

export interface MatrixCell {
  status: "SUPPORTED" | "INSUFFICIENT" | "OMITTED_FOR_CONTEXT";
  claims: ClaimRecord[];
  unverified_claim_ids: string[];
}

export interface MatrixRow {
  snapshot: PlanSnapshot;
  cells: Record<string, MatrixCell>;
}

export interface VerdictSide {
  snapshot_id: string;
  claim_ids: string[];
  evidence_ids: string[];
  findings: string[];
  distinct_findings?: string[];
}

export interface VerdictRecord {
  verdict_id: string;
  run_id: string;
  rubric: string;
  kind?: "COMPARISON" | "RECOMMENDATION" | "ANCHOR_GAP";
  status: "SUPPORTED" | "DOWNGRADED" | "REJECTED";
  conclusion: string;
  shared_findings: string[];
  sides: VerdictSide[];
  anchor_snapshot_id?: string;
  candidate_snapshot_id?: string | null;
  review_notes?: string;
  constraint_check?: {
    status: string;
    failed_constraints: string[];
    unverified_constraints: string[];
  };
}

export interface EvidenceSummary {
  evidence_id: string;
  run_id: string;
  snapshot_id: string;
  repo_identity: string;
  commit_sha: string;
  path: string;
  blob_oid: string;
  start_line: number;
  end_line: number;
  byte_start: number;
  byte_end: number;
  sha256: string;
  text: string;
  truncated: boolean;
  truncated_lines: number[];
}

export interface DisplayLine {
  line: number;
  text: string;
  truncated: boolean;
}

export interface EvidenceContextResponse extends EvidenceSummary {
  repo_at_sha: string;
  highlight: [number, number];
  target: DisplayLine[];
  before: DisplayLine[];
  after: DisplayLine[];
}

export interface ImportFailure {
  role?: string;
  source_kind?: string;
  repo_identity?: string;
  repository?: { repo_identity: string; ref?: string };
  reason: string;
  status?: string;
  coverage_status?: string;
  coverage_label?: string;
}

export interface CoverageEntry {
  snapshot_id?: string;
  repo_identity?: string;
  status: string;
  coverage_status?: string;
  coverage_label?: string;
  supported_dimensions?: number;
  total_dimensions?: number;
  reason?: string;
}

export interface ResearchTask {
  task_id: string;
  snapshot_id: string;
  rubric: string;
  dimension: string;
  objective: string;
  required: boolean;
  completion_criteria: string[];
  depends_on: string[];
  missing_criteria?: string[];
  blocked_by?: string[];
  claim_ids?: string[];
  status?: string;
}

export interface RunReport {
  tasks?: ResearchTask[];
  plan_version?: number;
  run_id: string;
  state: "DONE" | "PARTIAL" | "FAILED";
  matrix: MatrixRow[];
  coverage?: CoverageEntry[];
  candidate_screening?: Record<
    string,
    {
      status: string;
      failed_constraints: string[];
      unverified_constraints: string[];
    }
  >;
  verdicts: VerdictRecord[];
  recommendations?: VerdictRecord[];
  evidence: Record<string, EvidenceSummary>;
  import_failures: ImportFailure[];
  hard_constraints: string[] | HardConstraintsObj;
  structured_rubric?: RubricItem[];
  queries?: string[];
  claim_verification?: Array<Record<string, unknown>>;
}

export interface FollowUpRecord {
  followup_id: string;
  session_id: string;
  run_id: string;
  question: string;
  answer: string;
  cited_evidence_ids: string[];
  cited_claim_ids?: string[];
  cited_verdict_ids?: string[];
  spent_micro?: number;
  cost_micro?: number;
  spent_tokens?: number;
  usage?: {
    known: boolean;
    hit_tokens: number;
    miss_tokens: number;
    output_tokens: number;
  };
}

export interface RunView {
  run_id: string;
  session_id: string;
  baseline_run_id?: string | null;
  mode: ResearchMode;
  state: RunPhase;
  revision?: number;
  last_event_seq?: number;
  price_book: PriceBook;
  budget: BudgetState;
  research_spec?: Record<string, unknown> | null;
  approval: ApprovalRecord | null;
  approvals?: ApprovalRecord[];
  report: RunReport | null;
  followups?: FollowUpRecord[];
}

export interface RunEvent {
  seq: number;
  type: string;
  [key: string]: unknown;
}

export interface TelemetryResponse {
  breakdown?: Array<{phase: string; snapshot_id: string; requests: number; tokens: number;
    measured_micro: number; estimated_micro: number; reserved_micro: number}>;
  run_id: string;
  state: RunPhase;
  budget: BudgetState;
  price_book?: PriceBook;
  total_cost_micro?: number;
  spent_micro?: number;
  cache_hit_rate: number | null;
  tokens?: {
    hit_tokens: number;
    miss_tokens: number;
    output_tokens: number;
    total_input_tokens?: number;
  };
  hit_tokens?: number;
  miss_tokens?: number;
  output_tokens?: number;
  phase_durations_ms: Record<string, number>;
  attempts: Array<Record<string, unknown>>;
  offloads: Array<Record<string, unknown>>;
  resets: Array<Record<string, unknown>>;
  unknown_usage_alerts: Array<Record<string, unknown>>;
}
