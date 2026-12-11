import type { RepairTask } from "./types";

/** E02 八阶段口径，与 src/code_repair/repair_state.py 的 STAGE_ORDER 保持一致。 */
export type StageOutcome = "passed" | "failed" | "unknown" | "not_run";

export interface StageView {
  name: string;
  label: string;
  outcome: StageOutcome;
  evidence: string[];
}

export interface TimelineView {
  stages: StageView[];
  status: string;
  elapsedSeconds: number;
  nextAction: string;
  errorCode: string | null;
  usageIncomplete: boolean;
}

const STAGE_ORDER: Array<{ name: string; label: string }> = [
  { name: "environment", label: "环境准备" },
  { name: "reproduction", label: "基线复现" },
  { name: "generation", label: "候选生成" },
  { name: "application", label: "补丁应用" },
  { name: "differential", label: "差分验证" },
  { name: "full_regression", label: "全量回归" },
  { name: "review", label: "对抗审查" },
  { name: "human_decision", label: "人工决策" },
];

const OUTCOME_LABELS: Record<StageOutcome, string> = {
  passed: "通过", failed: "失败", unknown: "未知", not_run: "未执行",
};

export const outcomeLabel = (outcome: StageOutcome) => OUTCOME_LABELS[outcome];
export const stageOrder = () => STAGE_ORDER.map(item => item.name);

const COMMON = ["result.json", "trace.jsonl"];

const RUNNING_STATUSES = new Set(["reproducing", "retrieving_memory", "diagnosing", "repairing",
  "validating", "reviewable", "succeeded", "needs_input", "budget_exceeded", "timed_out", "failed"]);

/** 仅依据持久化快照推导八阶段结论，不猜测未发生的阶段。
 *
 * 结论完全来自 task.state，因此刷新后即使 Trace 尚未回放也能得到同一阶段结论；
 * events 只用于补充证据来源，不改变 outcome。
 */
export function buildTimeline(task: RepairTask | null,
                              events: Record<string, unknown>[] = []): TimelineView | null {
  if (!task) return null;
  const state = task.state as typeof task.state & {
    adversarial_review?: { approved?: boolean | null } | null;
    review_decision?: string | null;
  };
  const reproduction = state.reproduction || {};
  const validation = state.validation || null;
  const review = state.adversarial_review || null;
  const candidate = Boolean(state.patch_hash);
  const traced = events.length > 0;

  const stages: Record<string, StageView> = {};
  const put = (name: string, outcome: StageOutcome, evidence: string[]) => {
    const label = STAGE_ORDER.find(item => item.name === name)!.label;
    stages[name] = { name, label, outcome, evidence };
  };

  if (state.status === "failed" && state.last_error === "worker_did_not_finish") {
    put("environment", "failed", COMMON);
  } else if (state.status === "queued") {
    put("environment", "not_run", COMMON);
  } else if (RUNNING_STATUSES.has(state.status)) {
    put("environment", "passed", traced ? COMMON : ["result.json:state.status"]);
  } else {
    put("environment", "unknown", COMMON);
  }

  if (reproduction.status === "已复现，与报告一致") {
    put("reproduction", "passed", ["result.json:state.reproduction.status"]);
  } else if (reproduction.status) {
    put("reproduction", "failed", ["result.json:state.reproduction.status"]);
  } else {
    put("reproduction", "not_run", COMMON);
  }

  if (candidate) {
    put("generation", "passed", ["result.json:state.patch_hash"]);
  } else if (["failed", "budget_exceeded", "needs_input"].includes(state.status)
             && reproduction.status === "已复现，与报告一致") {
    put("generation", "failed", ["result.json:state.status"]);
  } else {
    put("generation", "not_run", COMMON);
  }

  if (candidate && validation?.patch_hash === state.patch_hash) {
    put("application", "passed", ["result.json:state.patch_hash"]);
  } else if (state.error_info?.code === "patch_invalid") {
    put("application", "failed", ["result.json:state.error_info.code"]);
  } else if (state.status === "failed" && state.error_info?.operation === "apply_patch.effect"
             && !state.error_info.outcome_unknown) {
    put("application", "failed", ["result.json:state.error_info.operation"]);
  } else if (candidate) {
    put("application", "unknown", ["result.json:state.patch_hash"]);
  } else {
    put("application", "not_run", COMMON);
  }

  const differential = candidate && validation?.patch_hash === state.patch_hash ? validation.regression : null;
  const evidence = ["result.json:state.validation.regression"];
  if (!differential?.patched) {
    put("differential", "not_run", COMMON);
  } else if (differential.baseline?.valid !== true || differential.baseline.return_code !== 1) {
    put("differential", "unknown", evidence);
  } else if (differential.patched.passed === true) {
    put("differential", "passed", evidence);
  } else if (differential.patched.passed === false) {
    put("differential", "failed", evidence);
  } else {
    put("differential", "unknown", evidence);
  }

  if (validation?.passed === true) {
    put("full_regression", "passed", ["result.json:state.validation"]);
  } else if (validation?.passed === false) {
    put("full_regression", "failed", ["result.json:state.validation"]);
  } else if (validation) {
    put("full_regression", "unknown", ["result.json:state.validation"]);
  } else {
    put("full_regression", "not_run", COMMON);
  }

  if (review?.approved === true) {
    put("review", "passed", ["result.json:state.adversarial_review"]);
  } else if (review?.approved === false) {
    put("review", "failed", ["result.json:state.adversarial_review"]);
  } else if (review) {
    put("review", "unknown", ["result.json:state.adversarial_review"]);
  } else {
    put("review", "not_run", COMMON);
  }

  const decision = state.review_decision ?? task.review?.decision ?? null;
  if (decision === "accepted") {
    put("human_decision", "passed", ["result.json:state.review_decision"]);
  } else if (decision === "rejected") {
    put("human_decision", "failed", ["result.json:state.review_decision"]);
  } else {
    put("human_decision", "not_run", COMMON);
  }

  const ordered = STAGE_ORDER.map(item => stages[item.name]);
  const accounting = state.accounting;
  const usageIncomplete = Boolean(accounting && (!accounting.usage_complete || !accounting.cost_complete));

  return {
    stages: ordered,
    status: state.status,
    elapsedSeconds: state.elapsed_seconds,
    nextAction: nextAction(task, state, stages, usageIncomplete),
    errorCode: state.error_info?.code ?? null,
    usageIncomplete,
  };
}

function nextAction(task: RepairTask, state: RepairTask["state"], stages: Record<string, StageView>,
                    usageIncomplete: boolean): string {
  if (state.error_info?.outcome_unknown) {
    const pendingCalls = task.progress?.pending_calls || [];
    const readOnlyCrash = (state.error_info.code === "worker_crashed" || state.error_info.code === "usage_unknown")
      && !task.worker_stop_unconfirmed
      && !task.pending_external_operations?.length
      && !task.progress?.in_flight
      && ["baseline_reproduction", "collect_context", "retrieve_experience", "propose_patch",
        "apply_patch", "validate_patch", "review_patch"].includes(task.progress?.next_node || "")
      && (state.error_info.code !== "usage_unknown" || pendingCalls.length > 0)
      && pendingCalls.every(call => String(call.operation || "").startsWith("mcp.tool.read"));
    if (readOnlyCrash) return "只读执行进程已中断：补充说明后从已保存阶段继续。";
    return "外部结果待核对：先到对应服务查询，再选择已完成或未执行。";
  }
  if (state.status === "budget_exceeded") {
    const marker = state.error_info?.budget_label || state.budget_exhausted || "预算";
    return `预算耗尽（${marker}），可追加 Token 预算后继续。`;
  }
  if (state.status === "needs_input") {
    return state.question || "需要补充信息后继续。";
  }
  if (state.status === "failed") {
    return state.error_info?.next_action || state.last_error || "流程已结束，请查看失败证据。";
  }
  if (state.error_info?.next_action) return state.error_info.next_action;
  if (stages.human_decision.outcome === "not_run" && stages.review.outcome === "passed") {
    return "等待人工审核后接受或拒绝补丁。";
  }
  if (Object.values(stages).every(stage => stage.outcome === "passed")) {
    return usageIncomplete ? "全部阶段已完成；用量或费用仅含已观测部分。" : "全部阶段已完成。";
  }
  return usageIncomplete ? "继续执行中；用量或费用仅含已观测部分。" : "继续执行中。";
}
