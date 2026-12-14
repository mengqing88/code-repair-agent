/** 代码来源支持任意语言的单文件、Git 仓库或粘贴代码。 */
export type SourceType = "code_file" | "python_file" | "git_repository" | "pasted_code" | "directory" | "zip_archive";

export interface ProjectFileInput { path: string; content_base64: string; }

interface JointTarget { language: string; path: string; function: string; via_http?: boolean }
interface VerificationBatch {
  count: number;
  targets: {path: string; function: string; http: boolean; status: string; reason?: string}[];
  failure?: { path: string; args: unknown[]; expected: unknown; actual: unknown } | null;
}
interface JointReport {
  mutation?: {total: number; killed: number; before: number; survivors: string[]; added: number; score: number};
  design_fallback?: string;
  completed_aspects?: string[];
  version?: number;
  reason?: string;
  environment?: string;
  modules?: {name: string; status: string; exit_code?: number}[];
  violation?: {path: string; function: string; http: boolean; first_patch: string; repeated: boolean;
    source: string; baseline?: string; baseline_actual?: unknown; actual: unknown; expected: unknown};
  status: string;
  rule: string;
  patch_hash: string;
  regression?: VerificationBatch;
  independent?: VerificationBatch;
  reduced?: number[];
  size?: {files: number; added: number; removed: number};
  probes?: {id: string; kind: string}[];
  variants?: {label: string; status: string}[];
  design?: {rationale: string; engine?: string};
}
export interface TaskDraft {
  sourceType: SourceType;
  path: string;
  revision: string;
  codeText: string;
  fileName: string;
  fileContent: string | null;
  projectFiles?: ProjectFileInput[] | null;
  archiveBase64?: string | null;
  memoryProject?: string;
  errorReport: string;
  errorReportFileName?: string | null;
  testTarget: string;
  language: string;
  testCommand: string;
  reproduceCommand: string;
  regressionCommand?: string;
    verification?: {rule: string; targets: JointTarget[]; service?: JointTarget; lower?: number; upper?: number; simplify: boolean; compile_typescript?: boolean; node_tests?: string[]};
  /** 用户在提交前明确确认的只读计划版本；未预览时不发送。 */
  confirmedPlan?: RepairPlan | null;
}

/** 服务端按冻结配置生成的只读修复计划；报告文本只作为不可信数据。 */
export interface RepairPlan {
  plan_version: string;
  task_id: string | null;
  execution_manifest_sha256: string | null;
  goal: string;
  goal_source: string;
  complexity: "simple" | "ambiguous" | "cross_module";
  complexity_signals: string[];
  facts: string[];
  assumptions: string[];
  change_scope: {
    test_targets: string[];
    language: string;
    editable_paths: string;
    note: string;
  };
  verification_commands: {
    test: string;
    reproduce: string;
    regression: string;
    will_execute_now: boolean;
  };
  clarifications_needed: string[];
  clarifications: string[];
  original_clarifications_needed: string[];
  corrections: Array<{ index: number; text: string }>;
  supersedes_plan_sha256: string | null;
  input_sha256: string;
  plan_sha256: string;
  side_effects: string;
  report_is_untrusted_data: boolean;
  input_was_redacted?: boolean;
  bound_to?: string;
  confirmed_at?: string;
  user_confirmed_plan_sha256?: string;
}

export interface PlanPreview {
  plan: RepairPlan;
  preview_only: boolean;
  task_created: boolean;
  scope_reason: string;
}

/** 服务端持久保存的人工审核决定。 */
export interface ReviewRecord {
  decision: "accepted" | "rejected";
  reason: string;
  created_at: string;
  patch_hash: string;
}

export interface TestRun {
  stdout: string;
  stderr: string;
  return_code: number | null;
  passed: boolean;
  valid?: boolean;
}

export interface StructuredError {
  error_id?: string;
  operation?: string;
  request_id?: string | null;
  diagnostics_persisted?: boolean;
  causes?: StructuredError[];
  code: string;
  category: string;
  message: string;
  retryable: boolean;
  outcome_unknown: boolean;
  next_action: string;
  retry_after?: number | null;
  issues?: { path: (string | number)[]; type: string; source?: string; message: string }[];
  details?: Record<string, unknown>;
  budget_kind?: BudgetKind;
  budget_label?: string;
}

export type BudgetKind = "runtime" | "tokens" | "cost" | "tool_calls" | "request_retries" | "repair_attempts";

export interface CaseMatch {
  experience_stats?: {seen:number; used:number; wins:number; conflicts:number; posterior:number};
  case_id: string;
  revision: number;
  score: number;
  vector_score: number | null;
  keyword_score: number;
  retrieval_mode: "hybrid" | "keyword";
  decision: "pending" | "applicable" | "rejected" | "inconclusive";
  matched_conditions: string[];
  conflicts: string[];
  unknowns: string[];
  document: {
    original_report: string;
    diagnosis: string;
    patch_diff: string;
    applicable_conditions: string[];
    source: Record<string, unknown>;
  };
}

export interface RepairTask {
  progress?: {
    revision: number;
    next_node: string;
    run_id?: string | null;
    recovery_count: number;
    recovery: { id: string | null; status: "working" | "rolled_back" | "resumed" | "paused" | "rollback_pending"; error?: StructuredError } | null;
    interrupted?: boolean;
    in_flight?: Record<string, unknown> | null;
    pending_calls?: Array<Record<string, unknown>>;
  };
  worker_stop_unconfirmed?: boolean;
  pending_external_operations?: { operation_id: string; tool: string; status: "started" | "unknown"; updated_at: string }[];
  pending_tool_authorizations?: { authorization_id: string; tool: string; parameters: Record<string, unknown>; target: unknown; impact: string; expires_at: number }[];
  execution: "queued" | "running" | "idle";
  source_label: string;
  review: ReviewRecord | null;
  config: { workspace: string; checkpoint: string | null; test_targets: string[]; execution_manifest_hash?: string };
  state: {
    verification?: { rule: string };
    original_candidate?: { patch_diff: string; patch_hash: string };
    best_candidate?: { patch_diff: string; patch_hash: string; round: number; level: "fixed" | "modules" | "verified" } | null;
    failed_candidates?: { patch_hash: string; reason: string; round: number }[];
    verification_history?: JointReport[];
    repository_graph?: {paths:string[]; indexed:number; edges:string[][]; edge_count:number};
    decisions?: {round:number; action:string; reason:string; patch_hash:string; width:number; review_reserve:number;
      retrieval?: {mode?:string; accepted?:number | {pool:number; selected:number; weight:number; learned?:number}}}[];
    competition?: {round:number; selected:number; qualified:boolean; differences:number;
      candidates:{index:number; hash?:string; status:string; misses?:number; lines?:number}[]}[];
    task_id: string;
    status: string;
    diagnosis: string | null;
    patch_diff: string | null;
    patch_hash: string | null;
    attempt_count: number;
    elapsed_seconds: number;
    remaining_budget: { seconds: number; tokens: number; attempts: number; cost: number };
    question: string | null;
    clarification_reasons?: string[];
    awaiting_node?: string | null;
    clarifications?: string[];
    last_error: string | null;
    budget_exhausted?: BudgetKind | null;
    error_info?: StructuredError | null;
    warnings?: string[];
    accounting?: { tokens_observed: number; cost_observed_yuan: number; cost_complete: boolean; usage_complete: boolean;
      held_tokens?: number; held_yuan?: number; receipts?: {request_id: string; complete: boolean; tokens: number; status: string; attempt: number; usage_issue?: string; role?: string}[] };
    memory_saved: boolean;
    code_evidence: { path: string; start_line: number; end_line: number; quote: string; reason: string }[];
    case_matches: CaseMatch[];
    reproduction: {
      status?: string; conclusion?: string; steps?: string;
      execution?: { stdout: string; stderr: string; returncode: number | null };
    } | null;
    validation: {
      passed: boolean | null; patch_hash: string; summary: string; report_path: string;
      return_code?: number | null; stdout?: string; stderr?: string; timed_out?: boolean;
      regression?: { test_code: string; test_hash: string; baseline: TestRun; patched: TestRun | null } | null;
      reproduction?: { stdout: string; stderr: string; returncode: number | null } | null;
    } | null;
  };
}

export interface TaskTracePage {
  events: Record<string, unknown>[];
  next_cursor: number;
  has_more: boolean;
  skipped_invalid_records: number;
}

export const statusLabels: Record<string, string> = {
  queued: "等待执行", reproducing: "正在复现", retrieving_memory: "收集上下文",
  diagnosing: "分析根因", repairing: "生成候选补丁", validating: "验证补丁",
  reviewable: "等待人工审核", succeeded: "已接受并保存案例", failed: "流程已结束",
  needs_input: "需要补充信息", budget_exceeded: "预算耗尽", cancelled: "已取消", timed_out: "已超时",
};

// budgets：与 repair_state.py 的新任务默认预算保持一致。
export const budgets = [
  {
    label: "最大重试次数",
    value: "10",
    unit: "轮",
    caption: "限制修复尝试次数",
  },
  {
    label: "总运行时间",
    value: "120",
    unit: "秒",
    caption: "自动执行时间预算",
  },
  { label: "模型 Token", value: "20,000", unit: "", caption: "输入与输出合计" },
  { label: "费用上限", value: "0.10", unit: "元", caption: "人民币" },
] as const;

/** 任务摘要：列表接口只返回 ID、状态、时间与安全来源字段，不含源码、日志、补丁或宿主路径。 */
export interface TaskSummary {
  task_id: string;
  status: string;
  execution: "queued" | "running" | "idle";
  created_at: string;
  updated_at: string;
  source_type: string | null;
  revision: string | null;
  language: string | null;
}

export interface TaskSummaryPage {
  tasks: TaskSummary[];
  next_cursor: string | null;
}
