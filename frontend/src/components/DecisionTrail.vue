<script setup lang="ts">
import { computed, ref, watch } from "vue";
import type { RepairTask } from "../types";
const props = defineProps<{task: RepairTask}>();
const rounds = computed(() => props.task.state.decisions ?? []);
const cursor = ref(0);
watch(() => [props.task.state.task_id, rounds.value.length], () => {
  cursor.value = Math.max(0, rounds.value.length-1);
}, { immediate: true });
const step = computed(() => rounds.value[cursor.value]);
const comparison = computed(() => props.task.state.competition?.find(r => r.round === step.value?.round));
const graph = computed(() => props.task.state.repository_graph);
const retrieval = computed(() => step.value?.retrieval?.accepted);
const outcome = computed(() => props.task.state.verification_history?.find(r => r.patch_hash === step.value?.patch_hash));
const actions: Record<string,string> = {direct:"直接修复", conserve:"预留验证预算", change_hypothesis:"切换根因假设",
  expand_context:"扩大代码范围", trace_dependencies:"追踪模块依赖", reconsider:"重新评估经验"};
const statuses: Record<string,string> = {passed:"通过初筛",failed:"不符合契约",invalid:"不可用",duplicate:"重复",timeout:"超时"};
const relations: Record<string,string> = {call:"调用",import:"依赖",http:"HTTP",test:"测试"};
</script>

<template>
  <section v-if="step" class="trail" aria-label="决策回放">
    <header><strong>决策回放</strong><small>{{ cursor+1 }} / {{ rounds.length }} 次提案</small></header>
    <nav v-if="rounds.length > 1" aria-label="选择提案">
      <button v-for="(r,i) in rounds" :key="i" type="button" :aria-pressed="cursor===i" @click="cursor=i">第 {{ r.round }} 轮</button>
    </nav>
    <div class="decision" aria-live="polite">
      <b>{{ actions[step.action] ?? step.action }}</b> · {{ step.reason }}
      <small>候选上限 {{ step.width }} · 建议保留 {{ step.review_reserve }} Token · 补丁 {{ step.patch_hash.slice(0,9) }}</small>
      <small v-if="typeof retrieval === 'object'">经验 {{ retrieval.pool }} → {{ retrieval.selected }} · λ {{ retrieval.weight }} · 有反馈 {{ retrieval.learned ?? 0 }} 条</small>
      <small v-else-if="typeof retrieval === 'number'">首次检索保留 {{ retrieval }} 条经验</small>
      <p v-if="outcome?.violation">反例出现在 {{ outcome.violation.path }}，该候选未通过。</p>
    </div>
    <div v-if="comparison">
      <p>初筛发现 {{ comparison.differences }} 处输出差异 · {{ comparison.qualified ? '选中候选 ' + comparison.selected : '无合格候选，主方案交正式验证' }}</p>
      <div class="row" v-for="r in comparison.candidates" :key="r.index">
        <span>候选 {{ r.index }} · {{ r.hash?.slice(0,8) }}</span>
        <span v-if="r.lines != null">{{ r.lines }} 行 · {{ r.misses }} 项不符</span>
        <b>{{ statuses[r.status] }}</b>
      </div>
    </div>
    <details v-if="graph?.indexed">
      <summary>依赖线索 · {{ graph.indexed }} 个文件 · {{ graph.edge_count }} 条关系</summary>
      <p v-for="(edge,i) in graph.edges" :key="i">{{ edge[0] }} → {{ edge[1] }} · {{ relations[edge[2]] }}</p>
      <small>静态分析可能遗漏动态调用，仅供定位参考。</small>
    </details>
  </section>
</template>

<style scoped>
.trail {margin:14px 0;padding:16px;border:1px solid #bcd8d0;border-radius:14px;background:#f6faf9;color:#203e38;font-size:13px;line-height:1.65;overflow-wrap:anywhere}
header,nav,.row{display:flex;align-items:center;flex-wrap:wrap;gap:8px;justify-content:space-between}
header strong{font-size:15px}small{display:block;color:#4c6863;font-size:12px}
.decision{border-left:3px solid #22806e;padding-left:12px;margin:12px 0}
nav{justify-content:flex-start;margin-top:10px}
button{border:1px solid #bcd8d0;padding:5px 10px;border-radius:8px;background:white;color:inherit;cursor:pointer}
button[aria-pressed=true]{background:#165e50;color:white}
.row,details{border-top:1px solid #d3e4df;padding-top:8px;margin-top:8px}
summary{cursor:pointer}p{margin:6px 0}
</style>
