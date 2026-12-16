<script setup lang="ts">
/**
 * “＋变量”下拉：列出流程变量、已读取的设备信号与上次响应，点选后在光标处插入 `${...}`。
 *
 * 数据来源：
 * - 流程草稿由 ScriptsPage provide 的 `flowDefinition`（Ref<FlowDefinition>）提供；
 *   子任务里由 OutlineEditor provide 的 `flowScope` 指明当前编辑的是哪个子任务。
 * - 设备信号目录按通讯项从 /api/comm-items/{name}/signals 拉取（commSignals 缓存）。
 *
 * 只负责“选并插入什么文本”，不直接改输入框；父组件收到 pick 事件后把 token 拼进字段。
 */
import { computed, inject, onBeforeUnmount, onMounted, ref, watch, type Ref } from "vue";
import type { FlowDefinition, FlowNode } from "./types";
import type { SignalInfo } from "../lib/types";
import { commSignals, loadCommSignals, signalsOf } from "../stores/commSignals";

const props = defineProps<{ protocol?: string; comm?: string }>();
const emit = defineEmits<{ pick: [token: string] }>();

const definition = inject<Ref<FlowDefinition | null> | null>("flowDefinition", null);
const flowScope = inject<Ref<string> | null>("flowScope", null);

/** 流程变量 + 流程里读取过的信号（含所属通讯项与测试项名）。 */
const collected = computed<{
  variables: string[];
  signals: { key: string; comm: string; source: string }[];
}>(() => {
  const variables = new Set<string>([
    "sn", "station", "operator", "run_id", "product_model", "iteration", "iteration0",
  ]);
  const signals: { key: string; comm: string; source: string }[] = [];
  const def = definition?.value;
  if (!def) return { variables: [...variables].filter((name) => name !== "last_response"), signals };

  Object.keys(def.variables || {}).forEach((name) => variables.add(name));

  const visitNodes = (nodes: FlowNode[] | undefined) => {
    (nodes || []).forEach((node) => {
      const comm = String((node as any).comm || (node as any).protocol || "");
      const actions = (node as any).actions || [];
      actions.forEach((action: any) => {
        if (typeof action.save_as === "string" && action.save_as) variables.add(action.save_as);
        if (typeof action.variable === "string" && action.variable) variables.add(action.variable);
        if (action.type === "read_signals") {
          (action.signals || []).forEach((key: unknown) => {
            if (typeof key === "string" && key) {
              signals.push({ key, comm, source: String(node.name || node.id || "") });
            }
          });
        }
      });
      if ((node as any).type === "condition") {
        visitNodes((node as any).then);
        visitNodes((node as any).else);
      } else if ((node as any).type === "parallel") {
        ((node as any).branches || []).forEach((branch: any) => visitNodes(branch.steps));
      } else if ((node as any).type === "loop") {
        visitNodes((node as any).steps);
      }
    });
  };

  visitNodes(def.steps);
  const scope = flowScope?.value || "main";
  if (scope !== "main" && def.subflows?.[scope]) visitNodes(def.subflows[scope].steps);
  return { variables: [...variables].filter((name) => name !== "last_response"), signals };
});

/** 当前通讯项：动作字段传 comm，未选通讯项时退回协议类型（内置通讯项名字即协议类型）。 */
const currentComm = computed(() => String(props.comm || props.protocol || ""));

/** 目录加载完成的版本号：catalog 变化后重新计算展示名。 */
const catalogVersion = ref(0);

interface PickerSignal {
  key: string;
  comm: string;
  label: string;
  unit: string;
  source: string;
  read: boolean;
}

/** 流程里读取过的信号 + 当前通讯项下尚未读取的全部信号（后者提示“需先读取”）。 */
const signalOptions = computed<PickerSignal[]>(() => {
  catalogVersion.value;
  const read: PickerSignal[] = [];
  const seen = new Set<string>();
  collected.value.signals.forEach((item) => {
    const id = `${item.comm}|${item.key}`;
    if (seen.has(id)) return;
    seen.add(id);
    const info = signalsOf(item.comm).find((entry: SignalInfo) => entry.key === item.key);
    read.push({
      key: item.key,
      comm: item.comm,
      label: info?.label || item.key,
      unit: info?.unit || "",
      source: item.source,
      read: true,
    });
  });
  signalsOf(currentComm.value).forEach((item) => {
    const id = `${currentComm.value}|${item.key}`;
    if (seen.has(id)) return;
    seen.add(id);
    read.push({
      key: item.key,
      comm: currentComm.value,
      label: item.label,
      unit: item.unit,
      source: "当前通讯项",
      read: false,
    });
  });
  return read;
});

const keyword = ref("");
const matches = (text: string) => !keyword.value.trim() || text.toLowerCase().includes(keyword.value.trim().toLowerCase());

const visibleSignals = computed(() =>
  signalOptions.value.filter((item) =>
    matches([item.label, item.key, item.source, item.unit].join(" ")),
  ),
);
const visibleVariables = computed(() => collected.value.variables.filter((name) => matches(name)));

let catalogTimer = 0;
/** 拉取流程里出现过、以及当前通讯项的信号目录；失败静默（选择器里会显示空/重试）。 */
async function ensureCatalogs() {
  const names = new Set<string>();
  collected.value.signals.forEach((item) => item.comm && names.add(item.comm));
  if (currentComm.value) names.add(currentComm.value);
  await Promise.allSettled([...names].map((name) => loadCommSignals(name)));
  catalogVersion.value += 1;
}

const loading = computed(() =>
  Object.entries(commSignals.loading).some(([name, value]) => value && (name === currentComm.value || collected.value.signals.some((item) => item.comm === name))),
);

const open = ref(false);
const trigger = ref<HTMLElement | null>(null);
const style = ref<Record<string, string>>({});

function position() {
  const rect = trigger.value?.getBoundingClientRect();
  if (!rect) return;
  const width = Math.min(340, Math.max(200, window.innerWidth - 16));
  const height = 380;
  const left = Math.max(8, Math.min(rect.left, window.innerWidth - width - 8));
  let top = rect.bottom + 6;
  if (top + height > window.innerHeight - 8) top = Math.max(8, rect.top - height - 6);
  style.value = { left: `${left}px`, top: `${top}px`, width: `${width}px` };
}

function onOutside(event: MouseEvent) {
  const menu = document.querySelector(".variable-picker-menu");
  if (menu && event.target instanceof Node && menu.contains(event.target)) return;
  if (trigger.value && event.target instanceof Node && trigger.value.contains(event.target)) return;
  close();
}

function onScroll(event: Event) {
  // 菜单自身列表的滚动（overflow-y 容器）不算“锚点挪了”：滚轮往下翻结果时不关菜单。
  // 捕获阶段的 scroll 监听连子元素的滚动一起收到，不过滤的话滚一下整个菜单就消失，
  // 表现为“弹层没法用滚轮往下滚动”。
  const menu = document.querySelector(".variable-picker-menu");
  if (menu && event.target instanceof Node && menu.contains(event.target)) return;
  close();
}

function onKey(event: KeyboardEvent) {
  if (event.key === "Escape") close();
}

function show() {
  position();
  keyword.value = "";
  open.value = true;
  ensureCatalogs();
  document.addEventListener("mousedown", onOutside, true);
  document.addEventListener("keydown", onKey);
  window.addEventListener("resize", close);
  window.addEventListener("scroll", onScroll, true);
}

function close() {
  if (!open.value) return;
  open.value = false;
  document.removeEventListener("mousedown", onOutside, true);
  document.removeEventListener("keydown", onKey);
  window.removeEventListener("resize", close);
  window.removeEventListener("scroll", onScroll, true);
}

function toggle() {
  if (open.value) close();
  else show();
}

function pick(token: string) {
  emit("pick", token);
  close();
}

const variableToken = (name: string) => "${" + name + "}";
const signalToken = (item: PickerSignal) => "${signals." + item.key + "}";

watch(currentComm, () => {
  if (!open.value) return;
  clearTimeout(catalogTimer);
  catalogTimer = window.setTimeout(ensureCatalogs, 50);
});

onMounted(() => {
  if (currentComm.value) ensureCatalogs();
});
onBeforeUnmount(() => {
  close();
  clearTimeout(catalogTimer);
});
</script>

<template>
  <button ref="trigger" type="button" class="variable-picker-trigger" title="插入流程变量或设备信号" @mousedown.stop @click.stop="toggle">
    ＋变量
  </button>
  <Teleport to="body">
    <div v-if="open" class="variable-picker-menu" :style="style" @mousedown.stop>
      <input v-model="keyword" class="variable-picker-search" placeholder="搜索变量 / 设备信号" spellcheck="false" autocomplete="off">
      <div class="variable-picker-body">
        <template v-if="visibleSignals.length">
          <div class="variable-picker-group">
            设备信号 <small>插入 ${signals.键名} · 未读取的先加「读取设备信号」</small>
          </div>
          <button
            v-for="item in visibleSignals"
            :key="`${item.comm}|${item.key}`"
            type="button"
            class="variable-picker-item"
            @click="pick(signalToken(item))"
          >
            <span class="variable-picker-label">{{ item.label }}</span>
            <code>{{ item.key }}</code>
            <small v-if="item.unit">{{ item.unit }}</small>
            <em v-if="!item.read">需先读取</em>
            <span v-else-if="item.source" class="variable-picker-source">{{ item.source }}</span>
          </button>
        </template>
        <div v-else-if="loading" class="variable-picker-empty">正在加载设备信号…</div>

        <div class="variable-picker-group">流程变量 <small>${变量名}</small></div>
        <button v-for="name in visibleVariables" :key="name" type="button" class="variable-picker-item" @click="pick(variableToken(name))">
          <span class="variable-picker-label">{{ name }}</span>
        </button>
        <div v-if="!visibleVariables.length && !visibleSignals.length" class="variable-picker-empty">没有匹配的变量或信号</div>

        <div class="variable-picker-group">上次响应 <small>最近一次通讯/执行结果</small></div>
        <button type="button" class="variable-picker-item" @click="pick('${last_response}')">
          <span class="variable-picker-label">last_response</span>
          <code>最近一次设备结果</code>
        </button>
      </div>
    </div>
  </Teleport>
</template>

<style scoped>
.variable-picker-trigger {
  padding: 3px 6px; border: 1px solid var(--border-strong); border-radius: 5px;
  color: var(--text-2); background: var(--surface-2); font-size: 10.5px; line-height: 1.4;
  cursor: pointer; white-space: nowrap;
}
.variable-picker-trigger:hover { color: var(--primary-strong); border-color: var(--primary); }
.variable-picker-menu {
  position: fixed; z-index: 90; display: flex; flex-direction: column; max-height: 380px;
  border: 1px solid var(--border-strong); border-radius: 8px; background: var(--surface);
  box-shadow: 0 12px 32px rgba(0, 0, 0, .28); overflow: hidden;
}
.variable-picker-search {
  margin: 7px; padding: 6px 8px; border: 1px solid var(--border-strong); border-radius: 6px;
  background: var(--input-bg); color: var(--text); font-size: 11.5px; outline: none;
}
.variable-picker-search:focus { border-color: var(--primary); }
/* min-height:0：flex 子项默认 min-height:auto，没有它列表撑开父容器被 overflow:hidden 裁掉，
   自身反而不产生可滚动溢出——滚轮就推不动这个列表 */
.variable-picker-body { flex: 1; min-height: 0; overflow-y: auto; padding: 0 7px 7px; }
.variable-picker-group {
  display: flex; align-items: baseline; gap: 6px; padding: 8px 4px 4px;
  color: var(--text-3); font-size: 10px; font-weight: 700; letter-spacing: .4px;
}
.variable-picker-group small { font-weight: 400; letter-spacing: 0; }
.variable-picker-item {
  display: flex; align-items: center; gap: 7px; width: 100%; padding: 5px 7px;
  border: none; border-radius: 5px; background: transparent; color: var(--text-2);
  font-size: 11.5px; text-align: left; cursor: pointer;
}
.variable-picker-item:hover { color: var(--text); background: var(--surface-2); }
.variable-picker-label { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.variable-picker-item code { color: var(--text-3); font-size: 10px; }
.variable-picker-item em { padding: 1px 4px; border-radius: 3px; color: var(--warning); background: var(--warning-soft); font-size: 9px; font-style: normal; }
.variable-picker-source { max-width: 90px; overflow: hidden; color: var(--text-3); font-size: 9.5px; text-overflow: ellipsis; white-space: nowrap; }
.variable-picker-empty { padding: 8px 6px; color: var(--text-3); font-size: 11px; }
</style>
