<script setup lang="ts">
import { computed, ref } from "vue";
import type { RepairTask, ReviewRecord } from "../types";
import AppIcon from "./AppIcon.vue";
import DecisionTrail from "./DecisionTrail.vue";
const props = defineProps<{ task: RepairTask; busy: boolean }>();
const emit = defineEmits<{ reviewed: [decision: ReviewRecord["decision"], reason: string] }>();
const activeTab = ref<"patch" | "evidence" | "tests">("patch");
const rejecting = ref(false);
const reason = ref("");
const error = ref("");
const latest = computed(() => props.task.state.verification_history?.at(-1));
const accounting = computed(() => props.task.state.accounting);
const retained = computed(() => props.task.state.best_candidate);
const levels = { fixed: "固定测试通过", modules: "模块验证通过", verified: "完整验证通过" };
const failureLabels: Record<string, string> = {
  patch_invalid: "补丁格式或应用失败", fixed_tests: "固定测试未通过", static: "静态规则拦截",
  executed: "反例已复现", joint: "联合验证或历史反例未通过",
};
const meterIssues: Record<string, string> = {missing_split: "缺少分项", total_mismatch: "总数不符", empty_usage: "用量为空"};
const lastFailure = computed(() => [...(props.task.state.verification_history ?? [])].reverse().find(r => r.violation)?.violation);
const nextStep = computed(() => {
  if (props.task.review) return "已提交人工决定";
  if (props.task.state.status === "budget_exceeded" && latest.value?.status === "incomplete") return "核对预算，追加后复验原候选";
  if (latest.value?.status === "incomplete") return props.task.state.question || "补齐验证条件后复验";
  if (latest.value?.status === "passed" && props.task.state.status === "reviewable") return "核对差异，等待人工审核";
  if (props.task.state.status === "failed" || props.task.state.status === "budget_exceeded") return "已停止，查看失败原因";
  return "等待当前轮次完成";
});
const verified = computed(() => props.task.state.validation?.passed &&
  props.task.state.validation.patch_hash === props.task.state.patch_hash &&
  latest.value?.status !== "incomplete" &&
  !["budget_exceeded", "failed", "needs_input"].includes(props.task.state.status) &&
  (!props.task.state.verification ||
  (latest.value?.version === 2 && latest.value?.patch_hash === props.task.state.patch_hash && latest.value?.status === "passed")));
const labels: Record<string, string> = {
  passed: "通过", failed: "发现反例", incomplete: "部分验证", unavailable: "无法运行", timeout: "超时"
};
const canReview = computed(() => verified.value && !props.busy && !props.task.review && props.task.state.status === "reviewable"
  && props.task.state.validation?.passed === true && props.task.state.validation.patch_hash === props.task.state.patch_hash);
const patchLines = computed(() => (props.task.state.patch_diff ?? "").split("\n").map((text, index) => ({
  number: index + 1, text, kind: text.startsWith("+") ? "added" : text.startsWith("-") ? "removed" : "context",
})));
function reject() {
  if (!reason.value.trim()) { error.value = "请说明拒绝原因。"; return; }
  error.value = "";
  emit("reviewed", "rejected", reason.value.trim());
}
function downloadPatch() {
  const url = URL.createObjectURL(new Blob([props.task.state.patch_diff ?? ""], { type: "text/plain;charset=utf-8" }));
  const link = document.createElement("a");
  link.href = url; link.download = `${props.task.state.task_id}.patch`; link.click();
  URL.revokeObjectURL(url);
}
</script>

<template>
  <section class="review-panel">
    <div class="review-intro">
      <div class="review-symbol"><AppIcon name="branch" /></div>
      <div><span class="eyebrow">人工审核</span><h2>每一处修改，由你确认。</h2><p>核对修复依据与验收结果，再决定是否接受补丁。</p></div>
      <span class="badge" :class="verified ? 'neutral' : 'amber'">{{ verified ? '验证已通过' : '尚未通过验证' }}</span>
    </div>
    <section v-if="accounting?.receipts?.length" class="meter">
      <strong>模型用量 · {{ accounting.usage_complete ? '完整' : '待核对' }}</strong>
      <p>已观测 {{ accounting.tokens_observed }} Token · 另预留 {{ accounting.held_tokens ?? 0 }} Token · {{ accounting.cost_complete ? '可计价' : '费用不完整' }}</p>
      <details><summary>查看 {{ accounting.receipts.length }} 次请求</summary>
        <p v-for="r in accounting.receipts" :key="r.request_id">{{ r.role }} {{ r.request_id.slice(0,8) }} · 第 {{ r.attempt + 1 }} 次尝试 · {{ r.status }} · {{ r.tokens }} Token · {{ r.status === 'rejected' ? '请求被拒绝，未占用预留' : r.complete ? '已核对' : meterIssues[r.usage_issue ?? ''] ?? '用量未确认' }}</p>
      </details>
    </section>
    <DecisionTrail v-if="task.state.decisions?.length" :task="task" />
    <section v-if="retained || task.state.failed_candidates?.length" class="candidate-history">
      <details v-if="retained">
        <summary>已保留第 {{ retained.round }} 轮候选 · {{ retained.patch_hash.slice(0,10) }} · {{ levels[retained.level] }}</summary>
        <p>{{ retained.patch_hash === task.state.patch_hash ? "与当前补丁相同。" : "供对照，不可直接批准历史版本。" }}
          {{ retained.level !== "verified" ? "验证尚未完成，不可直接采用。" : task.review ? "已提交人工决定。" : "仍需人工审核。" }}</p>
        <pre v-if="retained.patch_hash !== task.state.patch_hash">{{ retained.patch_diff }}</pre>
      </details>
      <details v-if="task.state.failed_candidates?.length">
        <summary>已排除 {{ task.state.failed_candidates.length }} 份补丁</summary>
        <p v-for="row in task.state.failed_candidates" :key="row.patch_hash">
          第 {{ row.round }} 轮 · {{ row.patch_hash.slice(0,10) }} · {{ failureLabels[row.reason] ?? row.reason }}
        </p>
      </details>
    </section>
    <section v-if="latest" class="joint">
      <strong>{{ latest.rule === 'patch_review' ? '补丁审查' : '联合验证 · ' + latest.rule }}</strong>
      <div class="decision-grid">
        <section><small>最近发现问题的位置</small><b>{{ lastFailure ? (lastFailure.http ? 'HTTP · ' : '模块 · ') + lastFailure.path : '暂无业务反例' }}</b></section>
        <section><small>决策依据</small><b>{{ lastFailure ? '实际 ' + lastFailure.actual + '，应为 ' + lastFailure.expected : labels[latest.status] }}</b></section>
        <section><small>下一步</small><b>{{ nextStep }}</b></section>
      </div>
      <details v-for="(row, index) in task.state.verification_history" :key="index" :open="row === latest">
        <summary>第 {{ index + 1 }} 轮 · {{ row.patch_hash.slice(0, 10) }} · {{ labels[row.status] }}</summary>
        <p v-if="row.mutation">契约变异体识别 {{ row.mutation.killed }}/{{ row.mutation.total }} · 抽检前 {{ row.mutation.before }} · 追加输入 {{ row.mutation.added }}
          <span v-if="row.mutation.survivors.length">仍未识别 {{ row.mutation.survivors.join("、") }}</span></p>
        <p v-if="row.design?.engine === 'local'">程序独立生成测试 · {{ row.design_fallback || "使用已确认的契约" }}</p>
        <p v-if="row.completed_aspects">已保存 {{ row.completed_aspects.length }}/3 项审查记录。复验时重新运行固定测试，核对候选与源码后继续。</p>
        <p v-if="row.design">{{ row.design.rationale }}</p>
        <p v-if="row.violation">{{ row.violation.source === 'independent' ? '独立抽检' : '已知用例' }} · {{ row.violation.repeated ? '缺陷复发' : '首次发现' }} · 首次候选 {{ row.violation.first_patch.slice(0,10) }} · 基线 {{ labels[row.violation.baseline ?? ''] ?? '未核实' }}</p>
        <p v-if="row.environment">环境 {{ row.environment.slice(0,12) }}</p>
        <p v-for="check in row.modules" :key="check.name">{{ check.name }} · {{ check.status === 'failed' ? '失败' : labels[check.status] }} {{ check.exit_code !== undefined ? '· 退出码 ' + check.exit_code : '' }}</p>
        <p v-if="row.size">{{ row.size.files }} 个文件 · +{{ row.size.added }} / −{{ row.size.removed }}</p>
        <p v-for="probe in row.probes" :key="probe.id">历史反例 {{ probe.id.slice(0,8) }} · {{ probe.kind === 'refuted' ? '未再出现' : probe.kind === 'executed' ? '再次出现' : '无法验证' }}</p>
        <template v-for="(batch, i) in [row.regression, row.independent]" :key="i">
          <div v-if="batch">
            <strong>{{ i ? '独立抽检' : '契约与已知反例' }} · {{ batch.count }} 例</strong>
            <p v-for="entry in batch.targets" :key="entry.path + entry.function + entry.http">
              {{ entry.http ? 'HTTP' : '模块' }} · {{ entry.path }} / {{ entry.function }} · {{ labels[entry.status] }} {{ entry.reason }}
            </p>
            <p v-if="batch.failure">反例 {{ batch.failure.path }} · {{ JSON.stringify(batch.failure.args) }} → 实际 {{ batch.failure.actual }}，应为 {{ batch.failure.expected }}</p>
          </div>
        </template>
        <p v-if="row.reduced">缩小后的订单（分） {{ row.reduced.join('、') }}</p>
        <div v-if="row.variants?.length"><strong>改动对照 · 契约测试</strong>
          <p v-for="variant in row.variants" :key="variant.label">{{ variant.label }} · {{ labels[variant.status] }}</p>
          <p>完整补丁 · {{ labels[row.status] }}</p>
        </div>
      </details>
      <details v-if="task.state.original_candidate"><summary>对照精简前的补丁 · {{ task.state.original_candidate.patch_hash.slice(0,10) }}</summary><pre>{{ task.state.original_candidate.patch_diff }}</pre></details>
    </section>
    <div class="review-tabs" role="group" aria-label="审核内容">
      <button :class="{ active: activeTab === 'patch' }" :aria-pressed="activeTab === 'patch'" @click="activeTab = 'patch'">补丁差异</button>
      <button :class="{ active: activeTab === 'evidence' }" :aria-pressed="activeTab === 'evidence'" @click="activeTab = 'evidence'">根因与复现</button>
      <button :class="{ active: activeTab === 'tests' }" :aria-pressed="activeTab === 'tests'" @click="activeTab = 'tests'">验证结果</button>
    </div>
    <div v-if="activeTab === 'patch'" class="diff-view">
      <div class="diff-heading"><span><AppIcon name="file" /><span class="mono">候选 unified diff</span></span><button v-if="task.state.patch_diff" class="text-button" @click="downloadPatch">下载补丁</button></div>
      <div v-if="task.state.patch_diff" class="diff-lines" aria-label="实际补丁差异">
        <div v-for="line in patchLines" :key="line.number" class="diff-line" :class="line.kind"><span>{{ line.number }}</span><code>{{ line.text }}</code></div>
      </div>
      <p v-else class="diff-footnote">尚未生成补丁。执行状态和停止原因显示在上方。</p>
      <div class="diff-footnote mono">SHA-256：{{ task.state.patch_hash || '未生成' }}<br />工作区：{{ task.config.workspace }}</div>
      <div class="diff-footnote">接受补丁会记录审核并保存案例；原始代码需自行检查并应用下载的补丁。</div>
    </div>
    <div v-else-if="activeTab === 'evidence'" class="evidence-view">
      <span class="eyebrow">根因诊断</span><p class="preserve-text">{{ task.state.diagnosis || '尚未生成诊断。' }}</p>
      <section v-if="task.state.case_matches?.length" class="case-match-list" aria-label="历史修复案例适用性判断">
        <span class="eyebrow">历史修复经验</span>
        <article v-for="item in task.state.case_matches" :key="`${item.case_id}@${item.revision}`" class="case-match">
          <p v-if="item.experience_stats">历史召回 {{ item.experience_stats.seen }} 次 · 采用 {{ item.experience_stats.used }} 次 · 采用后通过审核 {{ item.experience_stats.wins }} 次</p>
          <div class="case-match-heading">
            <strong class="mono">{{ item.case_id }}@{{ item.revision }}</strong>
            <span class="badge" :class="item.decision === 'applicable' ? 'green' : item.decision === 'rejected' ? 'red' : 'amber'">
              {{ item.decision === 'applicable' ? '适用' : item.decision === 'rejected' ? '不适用' : item.decision === 'inconclusive' ? '无法判断' : '待判断' }}
            </span>
            <span class="mono case-score">{{ Math.round(item.score * 100) }}%</span>
          </div>
          <p class="preserve-text">{{ item.document.original_report }}</p>
          <p class="preserve-text">{{ item.document.diagnosis }}</p>
          <dl v-if="item.decision !== 'pending'" class="case-assessment">
            <template v-if="item.matched_conditions.length"><dt>匹配条件</dt><dd>{{ item.matched_conditions.join('；') }}</dd></template>
            <template v-if="item.conflicts.length"><dt>冲突</dt><dd>{{ item.conflicts.join('；') }}</dd></template>
            <template v-if="item.unknowns.length"><dt>未知项</dt><dd>{{ item.unknowns.join('；') }}</dd></template>
          </dl>
        </article>
      </section>
      <div v-for="(item, index) in task.state.code_evidence" :key="index" class="code-evidence">
        <h3 class="mono">{{ item.path }}:{{ item.start_line }}–{{ item.end_line }}</h3><p>{{ item.reason }}</p><pre class="log-box mono">{{ item.quote }}</pre>
      </div>
      <h3>{{ task.state.reproduction?.status || '尚未复现' }}</h3>
      <p class="preserve-text">{{ task.state.reproduction?.conclusion }}</p>
      <p class="preserve-text">{{ task.state.reproduction?.steps }}</p>
      <pre v-if="task.state.reproduction?.execution" class="log-box mono">{{ task.state.reproduction.execution.stdout }}{{ task.state.reproduction.execution.stderr }}</pre>
    </div>
    <div v-else class="evidence-view">
      <span class="eyebrow">真实 pytest 结果</span>
      <template v-if="task.state.validation">
        <h3>{{ task.state.validation.summary }}</h3>
        <p>退出码：{{ task.state.validation.return_code ?? '无' }} · 超时：{{ task.state.validation.timed_out ? '是' : '否' }}</p>
        <p class="mono preserve-text">受测补丁：{{ task.state.validation.patch_hash }}</p>
        <p class="mono preserve-text">报告：{{ task.state.validation.report_path }}</p>
        <pre class="log-box mono">{{ task.state.validation.stdout || '（无标准输出）' }}</pre>
        <pre v-if="task.state.validation.stderr" class="log-box mono">{{ task.state.validation.stderr }}</pre>
        <template v-if="task.state.validation.regression">
          <h3>缺陷回归用例</h3>
          <p class="mono preserve-text">用例哈希：{{ task.state.validation.regression.test_hash }}</p>
          <pre class="log-box mono">{{ task.state.validation.regression.test_code }}</pre>
          <h3>同一用例在基线上的结果</h3>
          <pre class="log-box mono">{{ task.state.validation.regression.baseline.stdout }}{{ task.state.validation.regression.baseline.stderr }}</pre>
          <template v-if="task.state.validation.regression.patched">
            <h3>同一用例在补丁上的结果</h3>
            <pre class="log-box mono">{{ task.state.validation.regression.patched.stdout }}{{ task.state.validation.regression.patched.stderr }}</pre>
          </template>
        </template>
        <template v-if="task.state.validation.reproduction">
          <h3>补丁后的原复现脚本</h3>
          <pre class="log-box mono">{{ task.state.validation.reproduction.stdout }}{{ task.state.validation.reproduction.stderr }}</pre>
        </template>
      </template>
      <p v-else class="test-placeholder"><span class="status-dot" />尚无实际测试结果</p>
    </div>
    <div v-if="task.review" class="review-outcome" :class="task.review.decision" role="status">
      <AppIcon :name="task.review.decision === 'accepted' ? 'check' : 'close'" />
      <div><strong>{{ task.review.decision === 'accepted' ? '已接受补丁' : '已拒绝补丁' }}</strong>
        <p>{{ task.review.reason || '人工审核决定已保存。' }}</p>
        <small>已写入数据库 · {{ new Date(task.review.created_at).toLocaleString('zh-CN') }}</small>
        <p v-if="task.review.decision === 'accepted'">{{ task.state.memory_saved ? '修复案例已保存到知识库。' : '案例保存状态请查看上方流程结果。' }}</p>
      </div>
    </div>
    <form v-else-if="rejecting" class="rejection-form" @submit.prevent="reject">
      <label for="review-reason">拒绝理由（必填）</label>
      <textarea id="review-reason" v-model="reason" rows="3" maxlength="2000" placeholder="说明遗漏场景、行为变化或修改范围问题。" />
      <p v-if="error" class="error-message" role="alert">{{ error }}</p>
      <div class="review-actions"><button type="button" class="button subtle" :disabled="busy" @click="rejecting = false">取消</button><button class="button danger" type="submit" :disabled="!canReview">{{ busy ? '提交中…' : '确认拒绝' }}</button></div>
    </form>
    <div v-else class="review-actions review-action-bar">
      <span class="muted">{{ canReview ? '通过验证后，由你决定。' : '通过独立测试并结束执行后才可审核。' }}</span>
      <button class="button subtle" :disabled="!canReview" @click="rejecting = true"><AppIcon name="close" />拒绝补丁</button>
      <button class="button primary" :disabled="!canReview" @click="emit('reviewed', 'accepted', '')"><AppIcon name="check" />接受补丁</button>
    </div>
  </section>
</template>

<style scoped>
.decision-grid { display: grid; grid-template-columns: repeat(auto-fit,minmax(min(100%,155px),1fr)); gap: 12px; }
.decision-grid small, .decision-grid b { display: block; }
.decision-grid small { opacity: .74; margin-bottom: 6px; }
.decision-grid b { font-size: 14px; line-height: 1.55; }
.meter { margin: 12px 0; font-size: 14px; overflow-wrap: anywhere; }
.meter summary { cursor: pointer; }
.candidate-history { margin: 12px 0; padding: 12px 16px; border-left: 3px solid #689b96; font-size: 14px; overflow-wrap: anywhere; }
.candidate-history details + details { margin-top: 10px; }
.candidate-history summary { cursor: pointer; font-weight: 600; }
.candidate-history pre { overflow: auto; max-height: 22rem; }
.joint { border: 1px solid #8798a655; border-radius: 12px; padding: 16px; overflow-wrap: anywhere; }
.joint details { margin-top: 12px; font-size: 14px; }
.joint summary { cursor: pointer; font-weight: 600; }
.joint p { margin: 6px 0; }
.joint div { margin-top: 10px; padding-left: 12px; border-left: 2px solid #689b96; }
.joint pre { overflow: auto; max-height: 22rem; }
</style>
