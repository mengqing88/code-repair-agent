<script setup lang="ts">
import { onMounted, onUnmounted, ref } from "vue";
import { getMemories, memoryStats, saveMemory, removeMemory, getKnowledgeCandidates, reviewKnowledgeCandidate,
  type PersonalMemory, type KnowledgeCandidate, strategies, type Strategy } from "../api";

const memories = ref<PersonalMemory[]>([]);
const total = ref<number | null>(null);
const kind = ref<PersonalMemory["kind"]>("preference");
const content = ref("");
const project = ref("");
const topic = ref("");
const importance = ref(3);
const expiry = ref("");
const procedures = ref<Strategy[]>([]);
const taskIds = ref("");
const procedureBusy = ref(false);
const procedureError = ref("");
async function refreshStrategies(body?: object, version?: number) {
  if (procedureBusy.value) return;
  procedureBusy.value = true;
  procedureError.value = "";
  try {
    const result = await strategies(body, version);
    if (active) procedures.value = result.strategies;
  } catch (cause) {
    if (active) procedureError.value = cause instanceof Error ? cause.message : "策略读取失败";
  } finally { if (active) procedureBusy.value = false; }
}
function decideStrategy(item: Strategy, action: string) {
  return refreshStrategies({ action, evidence: item.evidence }, item.version);
}
const editing = ref<string>();
const busy = ref(false);
const error = ref("");
const candidates = ref<KnowledgeCandidate[]>([]);
const reviewReasons = ref<Record<string, string>>({});
let active = true;
onUnmounted(() => { active = false; window.removeEventListener("repair:memories-changed", load); });
function reset() { editing.value = undefined; content.value = ""; kind.value = "preference";
  project.value = topic.value = expiry.value = "";
  importance.value = 3;
}
async function load() {
  busy.value = true; error.value = "";
  try {
    const [notes, stats, uncertain, pending, reviewing, approved] = await Promise.all([
      getMemories(), memoryStats(), getKnowledgeCandidates(), getKnowledgeCandidates("pending"),
      getKnowledgeCandidates("reviewing"), getKnowledgeCandidates("approved"),
    ]);
    if (active) { memories.value = notes.memories; total.value = stats.total;
      candidates.value = [...uncertain.candidates, ...pending.candidates, ...reviewing.candidates, ...approved.candidates]; }
  } catch (cause) { if (active) error.value = cause instanceof Error ? cause.message : "读取记忆失败"; }
  finally { if (active) busy.value = false; }
}
async function save() {
  if (busy.value || !content.value.trim()) return;
  busy.value = true; error.value = "";
  try {
    const result = await saveMemory(kind.value, content.value, editing.value, {
      project: project.value.trim(), topic: topic.value.trim(), importance: importance.value,
      expires_at: expiry.value ? new Date(expiry.value).getTime() / 1000 : null
    });
    if (active) { memories.value = result.memories; reset(); }
  } catch (cause) { if (active) error.value = cause instanceof Error ? cause.message : "保存失败"; }
  finally { if (active) busy.value = false; }
}
async function remove(id: string) {
  if (busy.value) return;
  busy.value = true; error.value = "";
  try {
    const result = await removeMemory(id);
    if (active) { memories.value = result.memories; if (editing.value === id) reset(); }
  } catch (cause) { if (active) error.value = cause instanceof Error ? cause.message : "删除失败"; }
  finally { if (active) busy.value = false; }
}
function edit(note: PersonalMemory) { editing.value = note.id; kind.value = note.kind; content.value = note.content;
  project.value = note.project || ""; topic.value = note.topic || ""; importance.value = note.importance || 3;
  const date = new Date((note.expires_at || 0) * 1000);
  expiry.value = note.expires_at ? new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 16) : "";
}
async function reviewCandidate(candidate: KnowledgeCandidate, decision: "approve" | "decline") {
  const reason = reviewReasons.value[candidate.id]?.trim();
  if (busy.value || !reason) return;
  busy.value = true; error.value = "";
  try {
    await reviewKnowledgeCandidate(candidate, decision, reason);
    if (active) { delete reviewReasons.value[candidate.id]; await load(); }
  } catch (cause) { if (active) error.value = cause instanceof Error ? cause.message : "审核未完成，请刷新核对状态"; }
  finally { if (active) busy.value = false; }
}
onMounted(() => { window.addEventListener("repair:memories-changed", load); void load(); void refreshStrategies(); });
</script>

<template>
  <section class="panel memory-panel" aria-labelledby="memory-title">
    <div class="panel-heading"><div><span class="panel-dot" /><h2 id="memory-title">我的长期记忆</h2></div><span class="muted">修复经验 {{ total === null ? '—' : total }} 条 · 记忆 {{ memories.length }} 条</span></div>
    <div class="memory-body">
      <p class="preview-notice">本项目任务通过验证且你接受补丁后保存成功经验；拒绝补丁保留失败经验。外部导入先由经验审核员核验，无法确定的内容交给你审核。</p>
      <p v-if="error" class="error-message" role="alert">{{ error }} <button class="text-button" :disabled="busy" @click="load">重新读取</button></p>
      <p v-if="!memories.length && !busy" class="muted">还没有个人记忆，可以添加常用语言、代码风格或编码规范。</p>
      <ul v-if="memories.length" class="memory-list">
        <li v-for="note in memories" :key="note.id">
          <div><span class="badge neutral">{{ note.kind === 'preference' ? '偏好' : '编码规范' }}</span><small class="muted"> {{ note.project || '通用' }} · {{ note.topic || '未设主题' }} · 重要性 {{ note.importance || 3 }}
          <template v-if="note.expires_at"> · {{ note.expires_at * 1000 <= Date.now() ? '已过期' : '到期' }} {{ new Date(note.expires_at * 1000).toLocaleString() }}</template></small>
          <p>{{ note.content }}</p><small v-if="note.source_conversation" class="muted">来源对话 {{ note.source_conversation }} · 提取于 {{ new Date((note.extracted_at || 0) * 1000).toLocaleString() }}</small></div>
          <div class="memory-actions"><button class="text-button" :disabled="busy" @click="edit(note)">编辑</button><button class="text-button" :disabled="busy" @click="remove(note.id)">删除</button></div>
        </li>
      </ul>
      <form class="account-form" @submit.prevent="save">
        <fieldset :disabled="busy" class="memory-kinds"><legend>{{ editing ? '编辑记忆' : '添加记忆' }}</legend><label><input v-model="kind" type="radio" value="preference" /> 个人偏好</label><label><input v-model="kind" type="radio" value="coding_rule" /> 编码规范</label></fieldset>
        <p class="muted">通用和每个项目分别最多 20 条有效记忆。项目内的同名主题优先，过期后停止在新任务中使用。</p>
        <div class="memory-options">
          <label class="field">项目名<input v-model="project" maxlength="64" placeholder="留空为通用" /></label>
          <label class="field">主题<input v-model="topic" maxlength="64" placeholder="如命名风格" /></label>
          <label class="field">重要性（1–5）<input v-model.number="importance" type="number" min="1" max="5" required /></label>
          <label class="field">到期时间（可选）<input v-model="expiry" type="datetime-local" /></label>
        </div>
        <label class="field"><span>内容 <span class="muted">最多 2,000 字</span></span><textarea v-model="content" required maxlength="2000" rows="3" :disabled="busy" placeholder="例如：优先使用类型注解，错误提示使用中文。" /></label>
        <div class="memory-actions"><button class="button primary" type="submit" :disabled="busy || !content.trim()">{{ busy ? '处理中…' : '保存记忆' }}</button><button v-if="editing" class="button subtle" type="button" :disabled="busy" @click="reset">取消编辑</button></div>
      </form>
      <section aria-labelledby="strategy-title">
        <h3 id="strategy-title">修复策略</h3>
        <p class="muted">填入 3–8 个已接受的不同任务 ID，项目、语言和契约须一致。系统回放原记录，用最新任务核对历史共同检查项。回放不会重新执行源码，匹配数不代表修复率。</p>
        <form class="account-form" @submit.prevent="refreshStrategies({tasks:taskIds.trim().split(/[\s,，]+/)})">
          <label class="field">历史任务 ID<textarea v-model="taskIds" rows="2" required placeholder="用空格或逗号分隔" /></label>
          <div class="memory-actions"><button type="submit" class="button primary" :disabled="procedureBusy || !taskIds.trim()">归纳并回放</button>
          <button type="button" class="button subtle" :disabled="procedureBusy" @click="refreshStrategies()">刷新</button></div>
        </form>
        <p v-if="procedureError" class="error-message" role="alert">{{ procedureError }}</p>
        <article v-for="s in procedures" :key="s.version" class="account-form">
          <strong>v{{ s.version }} · {{ s.project || '通用' }} / {{ s.language }} · {{ ({pending:'待审核',failed:'回放未匹配',approved:'使用中',retired:'已停用',rejected:'已拒绝'} as Record<string,string>)[s.status] }}</strong>
          <p>{{ s.content }}</p>
          <small class="muted">留出检查 {{ s.matched }}/{{ s.checks }} · 采用后经审核接受 {{ s.wins }}/{{ s.uses }} 次</small>
          <details><summary>查看证据</summary><p v-for="id in s.tasks" :key="id">{{ id === s.holdout ? '留出' : '归纳' }} · {{ id }}</p></details>
          <div class="memory-actions">
            <template v-if="s.status === 'pending'">
              <button class="button primary" :disabled="procedureBusy" @click="decideStrategy(s, 'approve')">批准使用</button>
              <button class="text-button" :disabled="procedureBusy" @click="decideStrategy(s, 'reject')">拒绝</button>
            </template>
            <button v-if="s.status === 'approved'" class="text-button" :disabled="procedureBusy" @click="decideStrategy(s, 'retire')">停用</button>
          </div>
        </article>
      </section>
      <div aria-labelledby="knowledge-review-title">
        <h3 id="knowledge-review-title">修复经验待审核 · {{ candidates.length }}</h3>
        <p class="muted">核对来源、验收材料和适用条件后再批准。拒绝补丁的记录只作为失败经验发布。</p>
        <button class="text-button" :disabled="busy" @click="load">刷新审核列表</button>
        <p v-if="!candidates.length && !busy" class="muted">没有需要人工处理的修复经验。</p>
        <article v-for="candidate in candidates" :key="candidate.id" class="account-form">
          <strong>{{ candidate.status === 'approved' ? '已批准，发布待完成' : candidate.status === 'reviewing' ? '经验审核员处理中' : '等待人工核验' }}</strong>
          <span class="muted">来源：{{ candidate.source || '外部导入' }}</span>
          <p v-if="candidate.error" class="error-message">{{ candidate.error }}</p>
          <details><summary>查看完整候选资料</summary><pre class="code-block">{{ JSON.stringify(candidate.record, null, 2) }}</pre></details>
          <details><summary>查看经验审核员的判断和证据缺口</summary><pre class="code-block">{{ JSON.stringify(candidate.audit, null, 2) }}</pre></details>
          <label class="field"><span>审核理由或证据说明</span><textarea v-model="reviewReasons[candidate.id]" :disabled="busy" maxlength="2000" rows="2" placeholder="说明核对了哪些材料，或为什么拒绝收录。" /></label>
          <div class="memory-actions">
            <button class="button subtle" :disabled="busy || candidate.status === 'reviewing' || !reviewReasons[candidate.id]?.trim() || candidate.status === 'approved'" @click="reviewCandidate(candidate, 'decline')">拒绝收录</button>
            <button class="button primary" :disabled="busy || candidate.status === 'reviewing' || !reviewReasons[candidate.id]?.trim()" @click="reviewCandidate(candidate, 'approve')">{{ candidate.status === 'approved' ? '继续发布' : '批准并发布' }}</button>
          </div>
        </article>
      </div>
    </div>
  </section>
</template>

<style scoped>
.memory-options { display: grid; gap: 12px; grid-template-columns: repeat(auto-fit,minmax(min(100%,210px),1fr)); }
.memory-options input { min-width: 0; width: 100%; }
.memory-panel details { overflow-wrap: anywhere; }
</style>
