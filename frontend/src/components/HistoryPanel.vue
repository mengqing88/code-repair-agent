<script setup lang="ts">
import { onMounted, onUnmounted, ref } from "vue";
import { deleteTask as deleteTaskApi, listTasks } from "../api";
import { statusLabels, type TaskSummary, type TaskSummaryPage } from "../types";

const props = defineProps<{ busy: boolean }>();
const emit = defineEmits<{ open: [id: string]; deleted: [id: string] }>();

const tasks = ref<TaskSummary[]>([]);
const cursor = ref<string | null>(null);
const loading = ref(false);
const deletingTask = ref("");
const deletionNotice = ref("");
const error = ref("");
const statusFilter = ref("");
const repositoryFilter = ref("");
let active = true;

onUnmounted(() => { active = false; });

async function load(reset: boolean) {
  if (loading.value) return;
  loading.value = true;
  error.value = "";
  try {
    const page: TaskSummaryPage = await listTasks({
      status: statusFilter.value || undefined,
      repository: repositoryFilter.value.trim() || undefined,
      cursor: reset ? undefined : cursor.value || undefined,
      limit: 20,
    });
    if (!active) return;
    tasks.value = reset ? page.tasks : [...tasks.value, ...page.tasks];
    cursor.value = page.next_cursor;
  } catch (cause) {
    if (active) error.value = cause instanceof Error ? cause.message : "加载历史任务失败";
  } finally {
    if (active) loading.value = false;
  }
}

function applyFilters() {
  cursor.value = null;
  void load(true);
}

function formatTime(value: string) {
  const date = new Date(value);
  return Number.isNaN(date.getTime()) ? value : date.toLocaleString();
}

function openTask(id: string) {
  emit("open", id);
}

async function removeTask(id: string) {
  if (props.busy || loading.value || deletingTask.value) return;
  const confirmed = window.confirm(
    `永久删除任务 ${id} 及其上传文件、执行副本、Trace 和任务记录？\n\n` +
      "已保存的修复经验和全局操作审计会保留。外部服务上已完成的操作不会撤销。",
  );
  if (!confirmed) return;
  deletingTask.value = id;
  error.value = "";
  deletionNotice.value = "";
  try {
    const result = await deleteTaskApi(id);
    if (!active) return;
    tasks.value = tasks.value.filter(item => item.task_id !== id);
    cursor.value = null;
    await load(true);
    deletionNotice.value = result.cleanup_pending ? "任务已删除。下次启动时会重试清理占用中的文件。" : "任务已删除。";
    emit("deleted", id);
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : "删除任务失败";
  } finally {
    deletingTask.value = "";
  }
}

onMounted(() => void load(true));
</script>

<template>
  <section class="panel history-panel" aria-live="polite">
    <div class="panel-heading">
      <div><span class="panel-dot" /><h2>历史任务</h2></div>
      <span class="muted">仅显示当前账号</span>
    </div>
    <form class="history-filters" @submit.prevent="applyFilters">
      <label class="field"><span>状态</span>
        <select v-model="statusFilter" :disabled="loading" @change="applyFilters">
          <option value="">全部</option>
          <option value="queued">排队</option>
          <option value="reviewable">待审核</option>
          <option value="needs_input">待补充</option>
          <option value="succeeded">已接受</option>
          <option value="failed">失败</option>
          <option value="budget_exceeded">预算耗尽</option>
        </select>
      </label>
      <label class="field"><span>仓库或来源</span>
        <input v-model="repositoryFilter" :disabled="loading" placeholder="提交哈希或来源类型" />
      </label>
      <button class="button subtle" type="submit" :disabled="loading">筛选</button>
    </form>
    <p v-if="error" class="error-message" role="alert">{{ error }} <button class="text-button" type="button" @click="applyFilters">重试</button></p>
    <p v-if="deletionNotice" class="preview-notice" role="status">{{ deletionNotice }}</p>
    <p v-if="!error && !tasks.length && !loading" class="muted">暂无历史任务。</p>
    <ul v-if="tasks.length" class="history-list">
      <li v-for="item in tasks" :key="item.task_id">
        <div class="history-row">
          <button class="history-item" type="button" :disabled="busy || !!deletingTask" @click="openTask(item.task_id)">
            <span class="mono">{{ item.task_id }}</span>
            <span class="badge neutral">{{ statusLabels[item.status] || item.status }}</span>
            <span class="muted">{{ item.source_type || '未知来源' }}{{ item.revision ? ` @ ${String(item.revision).slice(0, 8)}` : '' }}</span>
            <span class="muted mono">{{ formatTime(item.created_at) }}</span>
          </button>
          <button class="button danger history-delete" type="button" :disabled="busy || loading || !!deletingTask || item.execution === 'running'"
            @click="removeTask(item.task_id)">
            {{ deletingTask === item.task_id ? '删除中…' : '删除' }}
          </button>
        </div>
      </li>
    </ul>
    <button v-if="cursor" class="button subtle" type="button" :disabled="loading" @click="load(false)">
      {{ loading ? '加载中…' : '加载更多' }}
    </button>
  </section>
</template>

<style scoped>
.history-filters { display: flex; flex-wrap: wrap; gap: 0.75rem; align-items: flex-end; }
.history-list { list-style: none; margin: 0.75rem 0; padding: 0; display: grid; gap: 0.5rem; }
.history-row { display: flex; gap: 0.5rem; align-items: stretch; }
.history-item { min-width: 0; flex: 1; display: grid; grid-template-columns: minmax(0, 2fr) auto minmax(0, 1fr) auto;
  gap: 0.5rem; align-items: center; text-align: left; padding: 0.5rem 0.65rem; cursor: pointer;
  border: 1px solid var(--line, #d8dee9); border-radius: 8px; background: transparent; }
.history-item:disabled { cursor: wait; opacity: 0.65; }
.history-item > :first-child { overflow-wrap: anywhere; }
.history-delete { flex: 0 0 auto; }
.history-item:hover { border-color: var(--accent, #2563eb); }
@media (max-width: 640px) {
  .history-row { align-items: center; }
  .history-item { grid-template-columns: 1fr auto; }
  .history-delete { padding-inline: 0.55rem; }
}
</style>
