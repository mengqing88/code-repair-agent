<script setup lang="ts">
import { computed } from "vue";
import type { TaskDraft } from "../types";

const draft = defineModel<TaskDraft>({ required: true });
const options = [
  ["less_equal", "不超过上限 · 输入值、上限 → 布尔值"],
  ["integer_range", "整数闭区间 · 输入值 → 布尔值"],
  ["ask_discount", "优惠 10% · 运行时确认取整方式"],
  ["order_discount", "整单优惠 10% · 金额数组 → 优惠分"],
  ["item_discount", "逐件优惠 10% · 金额数组 → 优惠分"],
  ["sort_ascending", "整数数组升序 · 保留重复项"],
  ["unique_stable", "整数数组去重 · 保留首次出现顺序"],
  ["json_roundtrip", "JSON 往返 · 内容与类型保持一致"],
  ["idempotent_int", "整数幂等 · 重复执行结果不变"],
  ["monotone_int", "整数单调不减 · 输入增大时结果不减"],
  ["reject_negative", "负数拒绝 · Python ValueError 或 JS/TS RangeError"]
];
const plan = computed(() => draft.value.verification);
const suggestions = computed(() => {
  const text = [draft.value.errorReport, draft.value.codeText].join("\n").slice(0, 32000);
  const rules: Record<string, RegExp> = {
    sort_ascending: /升序|ascending|sorted\(/i, unique_stable: /保序去重|稳定去重|stable[_ ]unique/i,
    json_roundtrip: /json.{0,20}(往返|round.?trip)/i, idempotent_int: /幂等|idempotent/i,
    monotone_int: /单调不减|non.?decreasing|monotone/i, reject_negative: /负数.{0,12}(报错|拒绝|异常)|reject.negative/i,
    less_equal: /不超过|at most/i, integer_range: /闭区间|inclusive range/i,
    order_discount: /整单.{0,8}(折扣|取整|优惠)/, item_discount: /逐件.{0,8}(折扣|取整|优惠)/
  };
  return options.filter(([id]) => rules[id]?.test(text)).map(([, label]) => label.split(" · ")[0]);
});
const paths = computed(() => (draft.value.projectFiles || []).map(f => f.path).filter(p => /\.(py|[cm]?[jt]s)$/.test(p)));
const http = computed(() => plan.value?.targets.some(t => t.via_http));
const hasTs = computed(() => plan.value?.targets.some(t => t.language === "typescript"));
const tests = computed(() => paths.value.filter(p => /\.test\.(?:[cm]?js|ts)$/.test(p)));
function setTests(e: Event) {
  if (plan.value) plan.value.node_tests = (e.target as HTMLInputElement).value.split(",").map(p => p.trim()).filter(Boolean);
}
function target(path = "") {
  return { path, language: language(path), function: "", via_http: false };
}
function language(path: string) {
  return path.endsWith(".py") ? "python" : path.endsWith("ts") ? "typescript" : "javascript";
}
function choose(event: Event) {
  const rule = (event.target as HTMLSelectElement).value;
  if (!rule) {
    draft.value.verification = undefined;
    return;
  }
  const file = ["code_file", "python_file", "pasted_code"].includes(draft.value.sourceType)
    ? draft.value.fileName || draft.value.path.split(/[\\/]/).pop() || "" : "";
  draft.value.verification = { ...(plan.value ?? { targets: [target(file)], simplify: true }), rule };
  if (rule === "integer_range") {
    draft.value.verification.lower ??= 1;
    draft.value.verification.upper ??= 100;
  } else {
    delete draft.value.verification.lower;
    delete draft.value.verification.upper;
  }
}
function sync() {
  if (!plan.value) return;
  for (const t of plan.value.targets) {
    t.language = language(t.path);
    if (t.language === "python") t.via_http = false;
  }
  if (http.value) plan.value.service ??= { language: "python", path: "", function: "" };
  else delete plan.value.service;
  if (!hasTs.value) delete plan.value.compile_typescript;
}
</script>

<template>
  <div class="field joint-plan">
    <label for="joint-rule">联合验证（可选）</label>
    <p v-if="suggestions.length" class="input-hint">报告或代码中可能涉及{{ suggestions.join("、") }}。{{ suggestions.length > 1 ? "存在多条线索，请核对实际需求。" : "请核对规则后手动选择。" }}</p>
    <select id="joint-rule" :value="plan?.rule || ''" @change="choose">
      <option value="">关闭</option>
      <option v-for="[id, label] in options" :key="id" :value="id">{{ label }}</option>
    </select>
    <template v-if="plan">
      <p class="input-hint">每个入口接收同一组业务输入。运行环境需包含所选语言及项目依赖。</p>
      <div v-if="plan.rule === 'integer_range'" class="pair">
        <label>下界<input v-model.number="plan.lower" type="number" required /></label>
        <label>上界<input v-model.number="plan.upper" type="number" required /></label>
      </div>
      <datalist id="joint-paths"><option v-for="path in paths" :key="path" :value="path" /></datalist>
      <fieldset v-for="(t, i) in plan.targets" :key="i">
        <legend>入口 {{ i + 1 }} {{ t.path ? t.language : '' }}</legend>
        <div class="pair">
          <input v-model.trim="t.path" list="joint-paths" aria-label="模块相对路径" required
            placeholder="src/limits.py" pattern=".+\.(py|[cm]?[jt]s)" @input="sync" />
          <input v-model.trim="t.function" aria-label="导出函数名" required placeholder="within" />
        </div>
        <p v-if="paths.length && t.path && !paths.includes(t.path)" class="input-hint">上传目录中未找到此文件。</p>
        <label v-if="t.path && t.language !== 'python'"><input v-model="t.via_http" type="checkbox" @change="sync" /> 真实 HTTP 客户端（首个参数为服务地址）</label>
        <button v-if="plan.targets.length > 1" type="button" class="text-button" @click="plan.targets.splice(i,1); sync()">移除入口</button>
      </fieldset>
      <div v-if="plan.service" class="pair">
        <input v-model.trim="plan.service.path" required pattern=".+\.py" list="joint-paths" placeholder="服务路径 server.py" aria-label="服务路径" />
        <input v-model.trim="plan.service.function" required placeholder="HTTPServer 工厂函数" aria-label="服务工厂函数" />
      </div>
      <button type="button" class="button subtle" :disabled="plan.targets.length >= 8" @click="plan.targets.push(target())">添加验证入口</button>
      <label v-if="hasTs"><input v-model="plan.compile_typescript" type="checkbox" /> 编译 TypeScript 入口（需 tsc）</label>
      <label v-if="plan.targets.some(t => t.language !== 'python')">Node 测试（可选，最多 8 个，英文逗号分隔）
        <input :value="plan.node_tests?.join(', ')" list="joint-tests" placeholder="tests/cart.test.mjs" @change="setTests" />
      </label>
      <datalist id="joint-tests"><option v-for="p in tests" :key="p" :value="p" /></datalist>
      <label><input v-model="plan.simplify" type="checkbox" /> 尝试精简补丁并完整复验</label>
    </template>
  </div>
</template>

<style scoped>
.joint-plan fieldset { margin: 0; min-width: 0; border: 1px solid #8798a655; border-radius: 10px; padding: 12px; }
.joint-plan legend { font-size: 13px; padding: 0 6px; }
.pair { display: grid; grid-template-columns: repeat(auto-fit,minmax(min(150px,100%),1fr)); gap: 8px; }
.joint-plan input[type=checkbox] { width: 16px; height: 16px; vertical-align: middle; }
.joint-plan select, .joint-plan input { max-width: 100%; min-width: 0; }
</style>
