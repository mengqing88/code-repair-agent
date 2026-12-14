<script setup lang="ts">
import { computed, ref, watch } from "vue";
import type { RepairPlan, SourceType, TaskDraft } from "../types";
import AppIcon from "./AppIcon.vue";
import JointPlan from "./JointPlan.vue";
import { planPayload, previewPlan } from "../api";
import { fileBase64, readErrorReport, readProjectFolder, validateArchive } from "../project-upload";

// draft：父组件提供的表单草稿；emit：通知父组件确认已校验的输入。
const draft = defineModel<TaskDraft>({ required: true });
const emit = defineEmits<{ submit: [payload: TaskDraft] }>();
const error = ref("");
const fileInput = ref<HTMLInputElement | null>(null);
const folderInput = ref<HTMLInputElement | null>(null);
const archiveInput = ref<HTMLInputElement | null>(null);
const reportInput = ref<HTMLInputElement | null>(null);
const importNotice = ref("");
const reading = ref(false);
const sourceOptions: {
  value: SourceType;
  label: string;
  icon: "file" | "branch" | "code" | "upload";
}[] = [
  { value: "code_file", label: "代码文件", icon: "file" },
  { value: "git_repository", label: "Git 仓库", icon: "branch" },
  { value: "directory", label: "文件夹", icon: "file" },
  { value: "zip_archive", label: "ZIP 压缩包", icon: "upload" },
  { value: "pasted_code", label: "粘贴代码", icon: "code" },
];
const isRepository = computed(
  () => draft.value.sourceType === "git_repository",
);
const languageOptions = ["auto", "python", "javascript", "typescript", "java", "go", "rust", "c", "cpp", "csharp", "ruby", "php", "kotlin", "swift", "scala", "shell", "sql", "perl", "elixir", "erlang", "lua", "dart", "r", "objective-c", "objective-c++", "haskell", "clojure", "groovy", "xml", "html", "css", "yaml", "toml"];
const effectiveLanguage = computed(() => {
  if (draft.value.language !== "auto") return draft.value.language;
  if (isRepository.value) return "auto";
  if (draft.value.sourceType === "directory" || draft.value.sourceType === "zip_archive") return "auto";
  const name = draft.value.fileName || draft.value.path.split(/[\\/]/).pop() || "";
  const suffix = name.slice(name.lastIndexOf(".")).toLowerCase();
  return suffix === ".py" || suffix === ".pyw" ? "python" : "auto";
});

/** 根据已选语言为粘贴代码设置默认文件扩展名。 */
function updateLanguage(value: string) {
  draft.value.language = value;
  if (draft.value.sourceType === "pasted_code" && (!draft.value.fileName || draft.value.fileName.startsWith("main."))) {
    const suffix: Record<string, string> = { python: ".py", javascript: ".js", typescript: ".ts", java: ".java", go: ".go", rust: ".rs", c: ".c", cpp: ".cpp", csharp: ".cs", ruby: ".rb", php: ".php", kotlin: ".kt", swift: ".swift", scala: ".scala", shell: ".sh" };
    draft.value.fileName = `main${suffix[value] || ".txt"}`;
  }
}

/** 切换代码来源，保留已填写内容并清除上一种来源的校验提示。 */
function selectSource(source: SourceType) {
  if (draft.value.sourceType !== source) {
    draft.value.path = ""; draft.value.fileName = ""; draft.value.fileContent = null;
    draft.value.verification = undefined;
    draft.value.projectFiles = null; draft.value.archiveBase64 = null; importNotice.value = "";
  }
  draft.value.sourceType = source;
  error.value = "";
}

async function readFolder(event: Event) {
  const input = event.target as HTMLInputElement;
  if (!input.files?.length) return;
  clearSelectedProject(); draft.value.path = "";
  reading.value = true; error.value = "";
  try {
    const project = await readProjectFolder(Array.from(input.files));
    draft.value.projectFiles = project.files;
    draft.value.path = project.name; draft.value.fileName = project.name;
    importNotice.value = `已读取 ${project.files.length} 个文件${project.skipped ? `，排除 ${project.skipped} 项凭据、依赖或缓存` : ""}。`;
  } catch (cause) { error.value = cause instanceof Error ? cause.message : "文件夹读取失败。"; }
  finally { reading.value = false; input.value = ""; }
}

async function readArchive(event: Event) {
  const input = event.target as HTMLInputElement;
  const file = input.files?.[0];
  if (!file) return;
  clearSelectedProject(); draft.value.path = "";
  error.value = ""; reading.value = true;
  try {
    validateArchive(file);
    draft.value.archiveBase64 = await fileBase64(file);
    draft.value.fileName = file.name; draft.value.path = file.name;
    importNotice.value = `已读取 ${file.name}（${(file.size / 1_000_000).toFixed(2)} MB）。`;
  } catch (cause) { error.value = cause instanceof Error ? cause.message : "ZIP 读取失败。"; }
  finally { reading.value = false; input.value = ""; }
}

function clearSelectedProject() {
  draft.value.fileContent = null; draft.value.fileName = "";
  draft.value.projectFiles = null; draft.value.archiveBase64 = null; importNotice.value = "";
}

/** 读取用户主动选择的代码文本文件；不访问其他本地文件。 */
async function readSelectedFile(event: Event) {
  const file = (event.target as HTMLInputElement).files?.[0];
  if (!file) return;
  error.value = "";
  if (file.size > 1_000_000) {
    error.value = "请选择小于 1 MB 的代码文本文件。";
    return;
  }
  reading.value = true;
  try {
    const text = await file.text();
    if (!text.trim()) throw new Error("文件内容为空，请重新选择。");
    draft.value.fileName = file.name;
    draft.value.fileContent = text;
    draft.value.path = file.name;
    draft.value.sourceType = "code_file";
  } catch (cause) {
    error.value =
      cause instanceof Error ? cause.message : "文件读取失败，请重新选择。";
  } finally {
    reading.value = false;
    (event.target as HTMLInputElement).value = "";
  }
}

async function readSelectedReport(event: Event) {
  const input = event.target as HTMLInputElement;
  const file = input.files?.[0];
  if (!file) return;
  const targetDraft = draft.value;
  error.value = "";
  reading.value = true;
  try {
    const report = await readErrorReport(file);
    if (draft.value === targetDraft) {
      targetDraft.errorReport = report;
      targetDraft.errorReportFileName = file.name;
    }
  } catch (cause) {
    error.value = cause instanceof Error ? cause.message : "错误报告读取失败。";
  } finally {
    reading.value = false;
    input.value = "";
  }
}

/** 只读修复计划：只由服务端按已填配置生成，输入变化后旧计划自动失效。 */
const plan = ref<RepairPlan | null>(null);
const planError = ref("");
const previewing = ref(false);
const correction = ref("");
const confirmedPlan = ref<RepairPlan | null>(null);
const complexityLabel = computed(() => ({
  simple: "清晰单缺陷", ambiguous: "含歧义需求", cross_module: "跨模块任务",
})[plan.value?.complexity || "simple"]);
const planInputKey = computed(() => JSON.stringify(planPayload(draft.value)));
watch(planInputKey, () => { plan.value = null; correction.value = ""; confirmedPlan.value = null; });

async function preview(value = "") {
  if (reading.value || previewing.value) return;
  if (!draft.value.errorReport.trim()) { planError.value = "请先填写错误报告。"; return; }
  if (value && !plan.value) { planError.value = "请先生成计划再提交更正。"; return; }
  const inputKey = planInputKey.value;
  previewing.value = true; planError.value = "";
  try {
    const result = await previewPlan(draft.value, value ? plan.value : null, value);
    if (planInputKey.value !== inputKey) return;
    plan.value = result.plan;
    correction.value = "";
    confirmedPlan.value = null;
  } catch (cause) {
    if (planInputKey.value === inputKey) {
      planError.value = cause instanceof Error ? cause.message : "计划预览失败。";
    }
  } finally { previewing.value = false; }
}
function confirmPlan() {
  if (!plan.value) { planError.value = "请先生成计划再确认。"; return; }
  confirmedPlan.value = plan.value;
  planError.value = "";
}

/** 检查必需输入，确认后由父组件提交给本地 Python 服务。 */
function submit() {
  if (reading.value) return;
  const contract = draft.value.verification;
  if (contract?.rule === "integer_range" && Number(contract.lower) >= Number(contract.upper)) {
    error.value = "联合验证下界必须小于上界。";
    return;
  }
  const inferProject = ["directory", "zip_archive"].includes(draft.value.sourceType) && draft.value.language === "auto";
  if (
    draft.value.sourceType === "pasted_code" &&
    !draft.value.codeText.trim()
  ) {
    error.value = "请先粘贴需要修复的代码。";
  } else if (
    draft.value.sourceType !== "pasted_code" &&
    !draft.value.path.trim()
  ) {
    error.value = isRepository.value
      ? "请填写仓库路径。"
      : draft.value.sourceType === "directory" ? "请填写文件夹路径或选择文件夹。" : "请填写代码文件路径或选择文件。";
  } else if (draft.value.sourceType === "zip_archive" && !draft.value.archiveBase64) {
    error.value = "请先选择 ZIP 压缩包。";
  } else if (
    isRepository.value &&
    !/^(?:[a-f\d]{40}|[a-f\d]{64})$/i.test(draft.value.revision.trim())
  ) {
    error.value = "请提供完整的 40 或 64 位十六进制 commit ID。";
  } else if (!draft.value.errorReport.trim()) {
    error.value = "请填写错误报告，以便核对实际问题。";
  } else if (
    !inferProject && effectiveLanguage.value !== "python" &&
    (!draft.value.testCommand.trim() || !draft.value.reproduceCommand.trim())
  ) {
    error.value = "请为非 Python 或未确定语言的任务填写固定复现命令和测试命令。";
  } else if (!inferProject && !["python", "javascript", "typescript"].includes(effectiveLanguage.value) && !draft.value.regressionCommand?.trim()) {
    error.value = "请填写独立回归命令，使用 {test_file} 和 {report_file} 输出 JUnit 报告。";
  } else if (plan.value && confirmedPlan.value?.plan_sha256 !== plan.value.plan_sha256) {
    error.value = "请先确认当前计划，或重新生成计划后再提交。";
  } else {
    error.value = "";
    emit("submit", { ...draft.value, confirmedPlan: confirmedPlan.value });
  }
}
</script>

<template>
  <form class="composer" @submit.prevent="submit">
    <div class="section-heading">
      <div>
        <span class="section-number">01</span>
        <h2>代码来源</h2>
      </div>
      <span class="field-note">支持常见编程语言</span>
    </div>
    <div class="source-options" role="group" aria-label="代码来源">
      <button
        v-for="option in sourceOptions"
        :key="option.value"
        type="button"
        :class="{ selected: draft.sourceType === option.value }"
        :aria-pressed="draft.sourceType === option.value"
        :disabled="reading"
        @click="selectSource(option.value)"
      >
        <AppIcon :name="option.icon" />{{ option.label }}
      </button>
    </div>
    <div class="field">
      <label for="language">代码语言</label>
      <select id="language" :value="draft.language" @change="updateLanguage(($event.target as HTMLSelectElement).value)">
        <option v-for="language in languageOptions" :key="language" :value="language">
          {{ language === "auto" ? "自动识别 / 混合仓库" : language }}
        </option>
      </select>
      <p class="input-hint">自动识别失败或仓库包含多种语言时，请选择主要语言，并配置执行命令。</p>
    </div>

    <div v-if="draft.sourceType === 'pasted_code'" class="field">
      <label for="code-text">代码 <span class="required">*</span></label>
      <textarea
        id="code-text"
        v-model="draft.codeText"
        class="code-input"
        rows="7"
        placeholder="粘贴需要修复的代码"
        spellcheck="false"
      />
      <label for="code-name">文件名</label>
      <input id="code-name" v-model="draft.fileName" class="mono" placeholder="main.py" />
    </div>
    <div v-else-if="draft.sourceType === 'zip_archive'" class="field">
      <label>项目 ZIP 压缩包 <span class="required">*</span></label>
      <button type="button" class="button subtle" :disabled="reading" @click="archiveInput?.click()">
        <AppIcon name="upload" />{{ reading ? "读取中…" : "选择 ZIP 压缩包" }}
      </button>
      <input ref="archiveInput" type="file" accept=".zip,application/zip" class="visually-hidden" tabindex="-1" aria-label="选择 ZIP 压缩包" @change="readArchive" />
      <p class="input-hint">{{ importNotice || "ZIP 最大 100 MB；导入后最多 1000 个文件、总共 500 MB，单文件最多 20 MB。" }}</p>
      <p class="input-hint">仅有一个外层文件夹时自动以该文件夹为项目根目录。凭据、依赖和缓存路径会排除；不支持加密 ZIP。</p>
    </div>
    <template v-else>
      <div class="field">
        <label for="source-path"
          >{{ isRepository ? "本地仓库路径" : draft.sourceType === 'directory' ? "本机文件夹路径或上传文件夹" : "代码文件路径" }}
          <span class="required">*</span></label
        >
        <div class="file-path-row">
          <input
            id="source-path"
            v-model="draft.path"
            class="mono"
            :placeholder="
              isRepository || draft.sourceType === 'directory'
                ? 'F:\\projects\\my-repository'
                : 'F:\\projects\\example.js'
            "
            autocomplete="off"
            :disabled="reading"
            @input="clearSelectedProject"
          />
          <button
            v-if="!isRepository"
            type="button"
            class="button subtle"
            :disabled="reading"
            @click="draft.sourceType === 'directory' ? folderInput?.click() : fileInput?.click()"
          >
            <AppIcon name="upload" />{{ reading ? "读取中…" : draft.sourceType === 'directory' ? "选择文件夹" : "选择文件" }}
          </button>
        </div>
        <input
          ref="fileInput"
          type="file"
          class="visually-hidden"
          tabindex="-1"
          aria-label="选择代码文本文件"
          @change="readSelectedFile"
        />
        <input ref="folderInput" type="file" webkitdirectory multiple class="visually-hidden" tabindex="-1" aria-label="选择项目文件夹" @change="readFolder" />
        <p class="input-hint">
          {{
            draft.sourceType === 'directory' ? importNotice || "本机路径由修复服务读取；也可上传整个文件夹。最多 1000 个文件、总共 500 MB，单文件最多 20 MB。" : draft.fileContent !== null && !isRepository
              ? `已读取 ${draft.fileName}，共 ${draft.fileContent.split("\n").length} 行`
              : "文件路径由本地修复服务使用。"
          }}
        </p>
      </div>
      <div v-if="isRepository" class="field">
        <label for="revision"
          >固定版本 commit ID <span class="required">*</span></label
        >
        <input
          id="revision"
          v-model="draft.revision"
          class="mono"
          placeholder="完整的 40 或 64 位 commit ID"
          autocomplete="off"
        />
      </div>
    </template>

    <div class="section-divider" />
    <div class="section-heading">
      <div>
        <span class="section-number">02</span>
        <h2>错误报告</h2>
      </div>
      <span class="field-note">必填</span>
    </div>
    <div class="field">
      <label class="field"><span>记忆项目名（可选）</span>
        <input v-model="draft.memoryProject" maxlength="64" placeholder="与长期记忆中的项目名一致，留空只使用通用记忆" />
      </label>
      <label for="error-report" class="visually-hidden">错误报告</label>
      <textarea
        id="error-report"
        v-model="draft.errorReport"
        rows="5"
        :placeholder="'描述预期行为、实际结果和触发步骤。\n如果有报错堆栈，也可以直接粘贴在这里。'"
        :disabled="reading"
        @input="draft.errorReportFileName = null"
      />
      <div class="report-upload-row">
        <button type="button" class="button subtle" :disabled="reading" @click="reportInput?.click()">
          <AppIcon name="upload" />{{ reading ? "读取中…" : "上传报告文件" }}
        </button>
        <span v-if="draft.errorReportFileName" class="input-hint">已读取 {{ draft.errorReportFileName }}</span>
      </div>
      <input
        ref="reportInput"
        type="file"
        accept=".txt,.md,.log,.json,.yaml,.yml,.xml,.csv"
        class="visually-hidden"
        tabindex="-1"
        aria-label="上传错误报告文件"
        @change="readSelectedReport"
      />
      <p class="input-hint">
        支持 UTF-8 的 TXT、Markdown、日志、JSON、YAML、XML 和 CSV。文件最多 400 KB，正文最多 100,000 个字符。成功导入后会替换当前报告，可继续编辑。
      </p>
    </div>
    <details class="test-settings">
      <summary>
        <AppIcon name="chevron" /><span>复现与验收执行</span
        ><span class="mono">{{ draft.testCommand || (effectiveLanguage === "python" ? "pytest 默认" : "需要配置") }}</span>
      </summary>
      <div class="field">
        <label for="reproduce-command">固定复现命令{{ effectiveLanguage === "python" ? "（可选）" : "" }}</label>
        <input id="reproduce-command" v-model="draft.reproduceCommand" class="mono"
          placeholder="例如 npm test -- --runInBand；支持 {source_root}" />
        <p class="input-hint">Python 可由模型生成复现脚本；其他语言需要固定命令。命令不会经过 shell 执行。</p>
      </div>
      <div class="field">
        <label for="test-command">固定测试命令{{ effectiveLanguage === "python" ? "（留空使用 pytest）" : "（必填）" }}</label>
        <input id="test-command" v-model="draft.testCommand" class="mono"
          placeholder="例如 npm test -- {targets} 或 go test ./..." />
        <p class="input-hint">Docker 运行环境由服务端配置；语言运行时和项目依赖必须已安装在对应镜像中。</p>
      </div>
      <div v-if="![ 'python', 'javascript', 'typescript' ].includes(effectiveLanguage)" class="field">
        <label for="regression-command">独立回归命令</label>
        <input id="regression-command" v-model="draft.regressionCommand" class="mono"
          placeholder="包含 {test_file} 与 {report_file}，输出单测试 JUnit XML" />
        <p class="input-hint">用于验证专用用例在旧实现失败、在补丁通过；JavaScript/TypeScript 默认使用 node:test。</p>
      </div>
      <div class="field">
        <label for="test-target">测试目标</label
        ><input
          id="test-target"
          v-model="draft.testTarget"
          class="mono"
          placeholder="例如 tests/；留空使用 ."
        />
      </div>
    </details>
    <JointPlan v-model="draft" />
    <div class="section-divider" />
    <div class="section-heading">
      <div>
        <span class="section-number">03</span>
        <h2>修复计划</h2>
      </div>
      <span class="field-note">只读预览，不执行</span>
    </div>
    <div class="field">
      <button type="button" class="button subtle" :disabled="reading || previewing" @click="preview()">
        {{ previewing ? "生成中…" : plan ? "重新生成计划" : "预览修复计划" }}
      </button>
      <p class="input-hint">只按已填配置生成目标、事实与假设、可改范围、验证命令和待澄清项；不读取源码、不调用模型、不创建任务。</p>
    </div>
    <div v-if="plan" class="plan-preview">
      <p class="plan-goal">{{ plan.goal }}</p>
      <p class="input-hint">目标为报告摘录，按不可信数据处理；复杂度：{{ complexityLabel }}。</p>
      <div class="plan-block">
        <strong>已确认事实</strong>
        <ul><li v-for="(item, index) in plan.facts" :key="`fact-${index}`">{{ item }}</li></ul>
      </div>
      <div class="plan-block">
        <strong>待核实假设</strong>
        <ul><li v-for="(item, index) in plan.assumptions" :key="`assumption-${index}`">{{ item }}</li></ul>
      </div>
      <div class="plan-block">
        <strong>可改范围与验证命令</strong>
        <p class="input-hint">{{ plan.change_scope.editable_paths }}；测试目标 {{ plan.change_scope.test_targets.join("、") || "服务端默认" }}</p>
        <p class="mono plan-command">测试：{{ plan.verification_commands.test || "未配置" }}</p>
        <p class="mono plan-command">复现：{{ plan.verification_commands.reproduce || "未配置" }}</p>
        <p class="mono plan-command">回归：{{ plan.verification_commands.regression || "未配置" }}</p>
        <p class="input-hint">计划阶段不执行任何命令；可改路径与命令在创建任务时由服务端冻结。</p>
      </div>
      <div class="plan-block">
        <strong>需澄清项</strong>
        <ul><li v-for="(item, index) in plan.clarifications_needed" :key="`needed-${index}`">{{ item }}</li></ul>
      </div>
      <div v-if="plan.corrections.length" class="plan-block">
        <strong>更正记录</strong>
        <ul><li v-for="item in plan.corrections" :key="item.index">{{ item.index }}. {{ item.text }}</li></ul>
        <p class="input-hint">原始事实与原始澄清项保持不变；上一版摘要 {{ plan.supersedes_plan_sha256 }}。</p>
      </div>
      <div class="field">
        <label for="plan-correction">补充或更正计划</label>
        <input id="plan-correction" v-model="correction" class="mono" placeholder="例如：期望输出固定为 3" />
        <button type="button" class="button subtle" :disabled="reading || previewing || !correction.trim()" @click="preview(correction)">
          提交更正
        </button>
      </div>
      <p class="input-hint mono">计划摘要 {{ plan.plan_sha256 }}</p>
      <button type="button" class="button subtle" :disabled="confirmedPlan?.plan_sha256 === plan.plan_sha256" @click="confirmPlan">
        {{ confirmedPlan?.plan_sha256 === plan.plan_sha256 ? "已确认此计划" : "确认此计划" }}
      </button>
      <p v-if="confirmedPlan" class="input-hint mono">已确认摘要 {{ confirmedPlan.plan_sha256 }}</p>
    </div>
    <p v-if="planError" class="error-message" role="alert">{{ planError }}</p>
    <p v-if="error" class="error-message" role="alert">{{ error }}</p>
    <div class="composer-footer">
      <span class="muted">确认输入后开始执行修复流程</span>
      <button class="button primary" type="submit" :disabled="reading">
        确认修复任务<AppIcon name="arrow" />
      </button>
    </div>
  </form>
</template>
