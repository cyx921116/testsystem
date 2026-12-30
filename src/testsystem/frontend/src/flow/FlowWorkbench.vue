<script setup lang="ts">
import { computed, ref, shallowRef, watch } from "vue";
import JsonFlowEditor from "./JsonFlowEditor.vue";
import NumericInput from "../components/NumericInput.vue";

type Path = (string | number)[];
type Block = { path: Path; title: string; level: number; kind: string; text: string; node: any };
type Edit = { path: Path; before: string | number; after: string | number };
const props = defineProps<{ draft: any; readonly: boolean }>();
const emit = defineEmits<{ change: [value: any]; dirty: [value: boolean] }>();
const filter = ref("");
const selected = ref("");
const dirty = ref(false);
const revision = ref(0);
const replacing = ref(false);
const find = ref("");
const replacement = ref("");
const field = ref("");
const preview = shallowRef<Edit[]>([]);
const include = ref<number[]>([]);
const notice = ref("");
const pathKey = (path: Path) => JSON.stringify(path);
const pathLabel = (path: Path) => path.map(k => typeof k === "number" ? "[" + (k + 1) + "]" : k).join(" / ");
const isObject = (v: any) => v && typeof v === "object" && !Array.isArray(v);
const labels: Record<string, string> = { condition:"条件", parallel:"并行", loop:"循环", subflow:"调用", test:"测试项", step:"测试项" };
const blocks = computed(() => {
  const result: Block[] = [];
  function add(node: any, path: Path, title: string, kind: string, level: number) {
    if (!isObject(node)) return;
    const text = [title, kind, node.id, pathLabel(path), JSON.stringify(node)].join(" ").toLowerCase();
    result.push({ node, path, title, kind, level, text });
  }
  function steps(items: any, path: Path, level: number, prefix = "") {
    if (!Array.isArray(items)) return;
    items.forEach((node, i) => {
      if (!isObject(node)) return;
      const p = [...path, i];
      add(node, p, prefix + (node.name || node.id || "未命名步骤"), labels[node.type] || node.type || "测试项", level);
      steps(node.then, [...p, "then"], level + 1, "是 · ");
      steps(node.else, [...p, "else"], level + 1, "否 · ");
      steps(node.steps, [...p, "steps"], level + 1);
      if (Array.isArray(node.branches)) node.branches.forEach((b: any, j: number) =>
        steps(b?.steps, [...p, "branches", j, "steps"], level + 1, (b?.name || "分支 " + (j + 1)) + " · "));
    });
  }
  steps(props.draft.steps, ["steps"], 0);
  for (const [key, sub] of Object.entries<any>(props.draft.subflows ?? {})) {
    add(sub, ["subflows", key], sub?.name || key, "子流程", 0);
    steps(sub?.steps, ["subflows", key, "steps"], 1);
  }
  add(props.draft.variables, ["variables"], "流程变量", "变量", 0);
  steps(props.draft.finish_actions, ["finish_actions"], 0, "收尾 · ");
  return result;
});
const visible = computed(() => {
  const words = filter.value.trim().toLowerCase().split(/\s+/);
  return blocks.value.filter(b => words.every(w => b.text.includes(w)));
});
const current = computed(() => blocks.value.find(b => pathKey(b.path) === selected.value) || blocks.value[0]);
function select(b: Block) {
  if (dirty.value) return;
  selected.value = pathKey(b.path);
  notice.value = "";
}
function markDirty(v: boolean) {
  dirty.value = v;
  emit("dirty", v);
}
function put(root: any, path: Path, value: any) {
  const parent = path.slice(0, -1).reduce<any>((owner, k) => owner[k], root);
  parent[path[path.length - 1]] = value;
}
function changeBlock(next: any) {
  if (props.readonly || !current.value) return;
  const root = JSON.parse(JSON.stringify(props.draft));
  put(root, current.value.path, next);
  emit("change", root);
}
function updateField(key: string, value: string | number) {
  if (!current.value || dirty.value) return;
  const next = { ...current.value.node };
  if (key !== "name" && value === "") delete next[key];
  else next[key] = value;
  changeBlock(next);
}
function discardInput() {
  revision.value++;
  markDirty(false);
}
function reset() {
  preview.value = [];
  include.value = [];
  notice.value = "";
}
watch([find, replacement, field, () => props.draft], reset, { flush: "sync" });
function previewChanges() {
  reset();
  if (!find.value || find.value === replacement.value) {
    notice.value = "请填写不同的查找值和替换值";
    return;
  }
  const list: Edit[] = [];
  function walk(value: any, path: Path) {
    if (value && typeof value === "object") {
      for (const [k, v] of Object.entries(value)) walk(v, [...path, Array.isArray(value) ? Number(k) : k]);
      return;
    }
    const key = [...path].reverse().find(p => typeof p === "string");
    if (field.value.trim() && key !== field.value.trim()) return;
    if (["id","type","protocol","schema_version","subflow"].includes(String(key))) return;
    if (typeof value === "string" && value.includes(find.value)) {
      list.push({ path, before: value, after: value.split(find.value).join(replacement.value) });
    } else if (typeof value === "number" && String(value) === find.value && field.value.trim()
      && /^-?(0|[1-9]\d*)(\.\d+)?([eE][+-]?\d+)?$/.test(replacement.value) && Number.isFinite(Number(replacement.value))) {
      list.push({ path, before: value, after: Number(replacement.value) });
    }
  }
  for (const key of ["steps","subflows","variables","finish_actions"]) walk(props.draft[key], [key]);
  preview.value = list;
  if (!list.length) notice.value = "没有符合条件的可编辑字段";
}
function applyChanges() {
  if (props.readonly || dirty.value || !include.value.length) return;
  const next = JSON.parse(JSON.stringify(props.draft));
  for (const i of include.value) put(next, preview.value[i].path, preview.value[i].after);
  emit("change", next);
  reset();
  replacing.value = false;
}
</script>

<template>
  <section class="workbench">
    <header>
      <strong>分块编辑</strong>
      <span>{{ visible.length }} / {{ blocks.length }} 块</span>
      <button v-if="dirty" @click="discardInput">放弃未解析输入</button>
      <button v-if="!readonly" :disabled="dirty" @click="replacing = !replacing; reset()">{{ replacing ? "返回编辑" : "批量替换" }}</button>
    </header>
    <div v-if="replacing" class="replace">
      <form @submit.prevent="previewChanges">
        <input v-model="field" aria-label="限定字段" placeholder="限定字段，如 timeout_ms" />
        <input v-model="find" aria-label="查找值" placeholder="查找值" required />
        <input v-model="replacement" aria-label="替换值" placeholder="替换值（留空删除匹配文字）" />
        <button class="primary">预览替换</button>
      </form>
      <p>作用于整个流程。文本区分大小写，按原文匹配。数字须指定字段并完整匹配。跳过节点 ID、类型、协议和子流程引用。</p>
      <p v-if="notice" role="status">{{ notice }}</p>
      <div v-if="preview.length" class="replace-bar">
        <button @click="include = include.length === preview.length ? [] : preview.map((_, i) => i)">{{ include.length === preview.length ? "清空选择" : "全选" }}</button>
        <span>已选 {{ include.length }} / {{ preview.length }}</span>
        <button class="primary" :disabled="!include.length" @click="applyChanges">应用到草稿</button>
      </div>
      <div class="matches">
        <label v-for="(r, i) in preview" :key="i">
          <input v-model="include" type="checkbox" :value="i" />
          <span>{{ pathLabel(r.path) }}</span><del>{{ r.before }}</del><ins>{{ r.after === "" ? "（空）" : r.after }}</ins>
        </label>
      </div>
    </div>
    <div v-else class="layout">
      <aside>
        <input v-model="filter" type="search" placeholder="步骤、ID、指令、变量…" aria-label="查找流程块" @keydown.enter="visible[0] && select(visible[0])" />
        <nav>
          <button v-for="b in visible" :key="pathKey(b.path)" :aria-current="current === b ? 'true' : undefined"
            :disabled="dirty" :style="{paddingLeft: 10 + Math.min(4,b.level)*12 + 'px'}" @click="select(b)">
            <small>{{ b.kind }} · {{ b.node.id || pathLabel(b.path) }}</small>
            <strong>{{ b.title }}</strong>
          </button>
          <p v-if="!visible.length">没有匹配项</p>
        </nav>
      </aside>
      <main v-if="current">
        <div class="breadcrumb">{{ pathLabel(current.path) }} · {{ current.title }}</div>
        <div v-if="!readonly && current.path[0] !== 'variables' && typeof current.node.name === 'string'" class="quick">
          <label>名称<input aria-label="步骤名称" :value="current.node.name" :disabled="dirty"
            @input="updateField('name', ($event.target as HTMLInputElement).value)" /></label>
          <template v-if="Array.isArray(current.node.actions)">
            <label>超时 ms<NumericInput integer aria-label="步骤超时毫秒" :value="current.node.timeout_ms"
              :disabled="dirty" @input="updateField('timeout_ms', $event)" /></label>
            <label>重试<NumericInput integer aria-label="步骤重试次数" :value="current.node.retries"
              :disabled="dirty" @input="updateField('retries', $event)" /></label>
          </template>
        </div>
        <JsonFlowEditor :key="pathKey(current.path) + revision" fragment :variables="current.path[0] === 'variables'" :readonly="readonly" :draft="current.node"
          @change="changeBlock" @dirty="markDirty" />
      </main>
      <p v-else>请在列表或大纲中添加第一步。</p>
    </div>
  </section>
</template>

<style scoped>
.workbench,.replace,.layout aside,.layout main { display:flex; flex-direction:column; min-height:0; min-width:0; gap:8px; }
.workbench { border:1px solid var(--border); border-radius:10px; padding:10px; background:var(--surface); font-size:13px; color:var(--text); }
header,.replace-bar,form { display:flex; align-items:center; flex-wrap:wrap; gap:8px; }
header span,.replace-bar span { margin-right:auto; color:var(--text-3); }
button,input:not([type=checkbox]) { color:inherit; border:1px solid var(--border); background:var(--surface); border-radius:7px;
  font:inherit; min-width:0; padding:7px 10px; }
input:not([type=checkbox]) { background:var(--input-bg); border-color:var(--border-strong); }
button { cursor:pointer; transition:background .12s, color .12s, border-color .12s; }
button:hover:not(:disabled) { background:var(--surface-3); border-color:var(--border-strong); color:var(--text); }
button.primary { color:var(--on-primary); background:var(--primary); border-color:var(--primary); font-weight:600; }
button.primary:hover:not(:disabled) { color:var(--on-primary); background:var(--primary-strong); border-color:var(--primary-strong); }
button:disabled { opacity:.5; cursor:not-allowed; }
.layout { flex:1; min-height:0; display:grid; grid-template-columns:clamp(170px,26%,310px) minmax(0,1fr); gap:10px; }
.layout nav,.matches { min-height:0; overflow:auto; flex:1; }
.layout nav { display:flex; flex-direction:column; gap:2px; padding-right:2px; }
.layout nav button { display:grid; gap:3px; width:100%; text-align:left; border:1px solid transparent; background:transparent; border-radius:8px; margin:0; overflow-wrap:anywhere; }
.layout nav button:hover:not(:disabled) { background:var(--surface-2); border-color:var(--border); }
.layout nav button[aria-current] { background:var(--primary-soft); border-color:var(--primary-border); color:var(--text); box-shadow:inset 3px 0 var(--primary); }
.layout nav button[aria-current]:hover:not(:disabled) { background:var(--primary-soft); border-color:var(--primary-border); }
.layout nav button[aria-current] small { color:var(--primary-strong); }
nav small { color:var(--text-3); font-size:11px; }
.layout main :deep(.json-flow-editor) { flex:1; }
.quick { display:flex; flex-wrap:wrap; gap:8px; }
.quick label { display:flex; align-items:center; gap:6px; white-space:nowrap; }
.quick label:first-child { flex:1 1 140px; }
.quick label:first-child input { flex:1; width:0; }
.quick :deep(input) { width:82px; min-width:0; }
.breadcrumb { font-family:var(--mono); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; padding:6px; }
form input { flex:1 1 120px; }
.matches label { display:grid; grid-template-columns:24px 1fr 1fr 1fr; align-items:center; gap:10px; padding:10px; border-bottom:1px solid var(--border); overflow-wrap:anywhere; }
.matches del,.matches ins { white-space:pre-wrap; padding:4px; border-radius:5px; color:var(--fail); background:var(--fail-soft); }
.matches ins { color:var(--pass); background:var(--pass-soft); text-decoration:none; }
p { margin:4px; line-height:1.65; color:var(--text-3); }
@media(max-width:800px){.layout{grid-template-columns:1fr;grid-template-rows:135px 1fr}.matches label{grid-template-columns:20px 1fr}}
</style>
