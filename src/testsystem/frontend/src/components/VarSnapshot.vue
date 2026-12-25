<script setup lang="ts">
/** 变量快照面板：把变量快照从一整块 JSON 文本改成可搜索的「变量 → 值」树形表格。
 *  调试人员的两个高频动作都在这里完成：找到某个变量的当前值（搜索 / 逐层展开），
 *  以及拿到能直接粘进动作里的取值路径（每行一个复制按钮，复制出 ${last_response.state} 这样的写法）。
 *  习惯看原始 JSON 的场合切到 JSON 视图，可整块复制。 */
import { computed, ref, watch } from "vue";
import { toast } from "../stores/toast";

const props = defineProps<{ variables: Record<string, unknown> }>();

type RowKind = "object" | "array" | "leaf";
interface VarRow {
  /** 从根开始的点路径（数组下标是数字段），与后端 ${} 取值语法一致，可直接写进动作 */
  path: string;
  label: string;
  depth: number;
  kind: RowKind;
  /** 表格里显示的摘要文本：标量为值本身，容器为 {…} N 个字段 / […] N 项 */
  preview: string;
  /** 悬停提示用的完整文本（容器展开为其 JSON） */
  full: string;
}

const expanded = ref<Set<string>>(new Set());
const query = ref("");
const view = ref<"table" | "json">("table");

/** 值的展示文本：对象/数组转 JSON（与打印动作的 _display 一致），字符串原样显示不加引号。 */
function displayText(value: unknown): string {
  if (value === null || typeof value === "object") {
    try { return JSON.stringify(value, null, 2); } catch { return String(value); }
  }
  return String(value);
}

function buildRows(source: Record<string, unknown>, parentPath = "", depth = 0): VarRow[] {
  const rows: VarRow[] = [];
  for (const [key, value] of Object.entries(source ?? {})) {
    const path = parentPath ? `${parentPath}.${key}` : key;
    const kind: RowKind = value === null || typeof value !== "object" ? "leaf" : Array.isArray(value) ? "array" : "object";
    const full = displayText(value);
    rows.push({
      path,
      label: key,
      depth,
      kind,
      preview: kind === "object"
        ? `{…} ${Object.keys(value as Record<string, unknown>).length} 个字段`
        : kind === "array"
          ? `[…] ${(value as unknown[]).length} 项`
          : typeof value === "string" && value.length > 200 ? `${value.slice(0, 200)}…` : full,
      full,
    });
    if (kind !== "leaf") rows.push(...buildRows(value as Record<string, unknown>, path, depth + 1));
  }
  return rows;
}

const allRows = computed(() => buildRows(props.variables));

// 顶层容器默认展开一层：打开面板就能看到每个变量下的直接字段，深层再按需点开
watch(allRows, (rows) => {
  for (const row of rows) {
    if (row.depth === 0 && row.kind !== "leaf" && !expanded.value.has(row.path)) expanded.value.add(row.path);
  }
}, { immediate: true });

/** 祖先层是否全部展开（搜索关闭时按展开状态逐层显示） */
function ancestorsOpen(row: VarRow): boolean {
  let prefix = row.path;
  while (prefix.includes(".")) {
    prefix = prefix.slice(0, prefix.lastIndexOf("."));
    if (!expanded.value.has(prefix)) return false;
  }
  return true;
}

const needle = computed(() => query.value.trim().toLowerCase());
/** 表格显示的行：搜索时全量拍平按路径/值过滤（不看的层不用先点开）；否则按展开状态逐层显示 */
const visibleRows = computed(() => {
  const rows = allRows.value;
  if (needle.value) {
    return rows.filter((row) => row.path.toLowerCase().includes(needle.value) || row.full.toLowerCase().includes(needle.value));
  }
  return rows.filter((row) => row.depth === 0 || ancestorsOpen(row));
});

const countText = computed(() => {
  if (needle.value) return `匹配 ${visibleRows.value.length} 行`;
  const top = Object.keys(props.variables ?? {}).length;
  return `${top} 个变量`;
});

function toggleRow(row: VarRow) {
  const next = new Set(expanded.value);
  if (next.has(row.path)) next.delete(row.path);
  else next.add(row.path);
  expanded.value = next;
}

async function copyText(text: string, tip: string) {
  try {
    await navigator.clipboard.writeText(text);
  } catch {
    // 剪贴板接口不可用（局域网 http 非安全上下文）：退回临时 textarea + execCommand
    const field = document.createElement("textarea");
    field.value = text;
    field.style.position = "fixed";
    field.style.opacity = "0";
    document.body.appendChild(field);
    field.select();
    document.execCommand("copy");
    field.remove();
  }
  toast(tip, "success");
}

const jsonText = computed(() => JSON.stringify(props.variables ?? {}, null, 2));
</script>

<template>
  <div class="var-snapshot">
    <div class="var-toolbar">
      <input v-model="query" class="input var-search" type="search" placeholder="搜索变量名或值…" aria-label="搜索变量">
      <span class="var-count">{{ countText }}</span>
      <span class="var-spacer" />
      <div class="var-view-toggle">
        <button type="button" :class="{ active: view === 'table' }" @click="view = 'table'">表格</button>
        <button type="button" :class="{ active: view === 'json' }" @click="view = 'json'">JSON</button>
      </div>
      <button type="button" class="text-button" @click="copyText(jsonText, '变量快照 JSON 已复制')">复制 JSON</button>
    </div>

    <template v-if="view === 'table'">
      <div class="var-table" role="table" aria-label="变量快照">
        <div class="var-row var-head" role="row">
          <span role="columnheader">变量</span>
          <span role="columnheader">当前值</span>
          <span class="var-copy-col" aria-hidden="true" />
        </div>
        <div
          v-for="row in visibleRows"
          :key="row.path"
          class="var-row"
          role="row"
          :class="{ container: row.kind !== 'leaf' }"
          :style="{ paddingLeft: `${row.depth * 16}px` }"
        >
          <span class="var-name" role="cell">
            <button
              v-if="row.kind !== 'leaf'"
              type="button"
              class="var-toggle"
              :aria-label="expanded.has(row.path) ? '收起' : '展开'"
              @click="toggleRow(row)"
            >{{ expanded.has(row.path) ? "▾" : "▸" }}</button>
            <span v-else class="var-toggle var-toggle-empty">▸</span>
            <span class="var-name-text" :title="row.path">{{ row.label }}</span>
          </span>
          <span class="var-value" role="cell" :title="row.full">{{ row.preview }}</span>
          <span class="var-copy-col" role="cell">
            <button
              type="button"
              class="var-copy"
              :title="`复制取值路径 \${${row.path}}`"
              aria-label="复制取值路径"
              @click="copyText(`\${${row.path}}`, `已复制 \${${row.path}}`)"
            >⧉</button>
          </span>
        </div>
        <p v-if="!visibleRows.length" class="var-none">没有匹配“{{ query }}”的变量或值</p>
      </div>
    </template>
    <pre v-else class="code-view var-json">{{ jsonText }}</pre>
  </div>
</template>

<style scoped>
.var-snapshot { flex: 1 1 auto; min-height: 0; display: flex; flex-direction: column; gap: 8px; }
.var-toolbar { flex: none; display: flex; align-items: center; gap: 10px; }
.var-search { width: 240px; height: 30px; font-size: 12.5px; }
.var-count { color: var(--text-3); font-size: 11.5px; white-space: nowrap; }
.var-spacer { flex: 1; }
.var-view-toggle { display: flex; gap: 4px; }
.var-view-toggle button { padding: 3px 10px; border: 1px solid var(--border); border-radius: 999px; background: none; color: var(--text-2); font-size: 11.5px; cursor: pointer; }
.var-view-toggle button:hover { color: var(--text-1); }
.var-view-toggle button.active { border-color: var(--primary); color: var(--primary-strong); background: var(--primary-soft); font-weight: 600; }

/* 树形表格：变量名列宽随内容、值列占满并截断换行，行高紧凑 */
.var-table { flex: 1 1 auto; min-height: 0; overflow: auto; border: 1px solid var(--border); border-radius: var(--radius); background: var(--surface); }
.var-row { display: grid; grid-template-columns: minmax(150px, 34%) minmax(0, 1fr) 30px; align-items: start; padding: 0 4px 0 0; border-bottom: 1px solid var(--border); font-size: 12px; }
.var-row:last-child { border-bottom: 0; }
.var-head { position: sticky; top: 0; z-index: 1; background: var(--surface-3); color: var(--text-2); font-size: 11.5px; font-weight: 600; }
.var-head > span { padding: 5px 8px; }
.var-name { display: flex; align-items: center; gap: 4px; min-width: 0; padding: 5px 6px 5px 8px; font: 600 12px/1.5 var(--font-mono); }
.var-row.container > .var-name .var-name-text { color: var(--primary-strong); cursor: pointer; }
.var-toggle { flex: none; width: 16px; height: 16px; padding: 0; border: 0; border-radius: 4px; background: none; color: var(--text-3); font-size: 10.5px; line-height: 16px; text-align: center; cursor: pointer; }
.var-toggle:hover { background: var(--surface-2); color: var(--text-1); }
.var-toggle-empty { visibility: hidden; }
.var-name-text { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.var-row.container > .var-name:hover .var-name-text { text-decoration: underline; }
.var-value { padding: 5px 8px; font: 12px/1.55 var(--font-mono); color: var(--text-2); white-space: pre-wrap; word-break: break-all; display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 3; overflow: hidden; }
.var-copy-col { padding-top: 4px; text-align: center; }
.var-copy { width: 22px; height: 22px; padding: 0; border: 1px solid transparent; border-radius: 5px; background: none; color: var(--text-3); font-size: 12px; line-height: 1; opacity: 0; }
.var-row:hover .var-copy { opacity: 1; }
.var-copy:hover { border-color: var(--border-strong); background: var(--surface-2); color: var(--text-1); }
.var-none { margin: 0; padding: 12px; color: var(--text-3); font-size: 12px; }
.var-json { flex: 1 1 auto; min-height: 0; max-height: none; }
</style>
