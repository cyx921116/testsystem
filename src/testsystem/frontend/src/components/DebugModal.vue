<script setup lang="ts">
/** 单步调试弹窗：逐条执行流程步骤，实时展示每步结果、打印的变量值与变量快照，便于排错。 */
import { computed, onUnmounted, ref, watch } from "vue";
import { api } from "../lib/api";
import { formatDuration } from "../lib/format";
import type { DebugState, RunItem, TestRun } from "../lib/types";
import { revealRow } from "../lib/scrollFollow";
import { collectDebugTestNodes } from "../flow/model";
import { confirmDialog } from "../stores/confirm";
import { toast } from "../stores/toast";
import AppModal from "../components/AppModal.vue";
import InteractionModal from "../components/InteractionModal.vue";
import CameraLiveModal from "../components/CameraLiveModal.vue";
import StatusBadge from "../components/StatusBadge.vue";

/** 流程单步调试：选择执行范围 → 开始（不生成报告、不计复测次数）。
 *  - 断点单步：从流程开头执行，在勾选的测试项前暂停，用「单步 / 继续 / 中止」控制；
 *  - 只执行选中这一步：跳过前后所有步骤，只执行选中的测试项；
 *  - 从选中步骤开始往后跑：跳过它前面的测试项，从它开始按正常流程执行到结束。
 *  v1 步骤式与 v2 控制流都支持：v2 的断点/目标按测试节点 ID 匹配，嵌套在条件/循环/分支/子任务里的
 *  测试项同样可用；暂停位置（paused_at）是节点 ID，运行明细里则用 node_id 对应。 */
const props = defineProps<{ open: boolean; draftId: number | null; draft: any }>();
const emit = defineEmits<{ close: [] }>();

type DebugMode = "breakpoint" | "only" | "from";

const sn = ref("");
/** 执行范围：断点单步（默认）/ 只执行选中步骤 / 从选中步骤开始 */
const startMode = ref<DebugMode>("breakpoint");
/** only/from 选中的测试节点 ID */
const target = ref("");
const breakpoints = ref<string[]>([]);
const run = ref<TestRun | null>(null);
const active = ref(false);
/** 失败信息默认折叠成 3 行，点“展开全部”才完整显示（按测试项记录展开状态） */
const expanded = ref<Set<string>>(new Set());
let timer = 0;
// 会话序号：关闭弹窗/重新开始后，迟到的 stop 响应与轮询响应不再写回 run
let sessionSeq = 0;

/** 候选测试项：v1 是全部步骤；v2 递归展开控制节点里的测试项（带层级说明）。 */
const testNodes = computed(() => collectDebugTestNodes(props.draft));

const inSession = computed(() => !!run.value);
/** 打开弹窗时正在查找有没有未结束的调试运行：查完之前不许开始新的（否则会在它后面排队，界面却一直显示“运行中”） */
const restoring = ref(false);
/** 「开始调试」请求在途：请求返回前关闭/卸载弹窗时，返回后要立即中止这次运行，避免它暂停后一直占着工位 */
const starting = ref(false);
/** 当前生效的执行范围：会话中取后端记录（找回调试运行时也能正确显示），否则取本次选择 */
const activeMode = computed<DebugMode>(() => (run.value?.debug?.start_mode as DebugMode) || startMode.value);
const directMode = computed(() => activeMode.value === "only" || activeMode.value === "from");
/** 选中/目标测试项的名字（会话恢复时用后端返回的 target 反查流程定义） */
const targetName = computed(() => {
  const id = run.value?.debug?.target || target.value;
  return testNodes.value.find((node) => node.id === id)?.name || id || "";
});

/**
 * 后台中止一次调试运行：stop 运行中随时受理（动作边界/sleep 分段间立即生效），
 * 发送后轮询到运行结束为止（最多约 6 秒；正常一两轮内就结束）。
 */
async function abortRun(runId: string) {
  for (let attempt = 0; attempt < 20; attempt += 1) {
    try {
      const result = await api<TestRun>(`/api/test-runs/${runId}/debug`, { method: "POST", body: { command: "stop" } });
      if (result.status !== "RUNNING") return;
    } catch {
      // 运行已结束（调试会话被收尾）时后端回 409：轮询结果即可
    }
    await new Promise((resolve) => setTimeout(resolve, 300));
  }
}

/**
 * 打开弹窗时先找回未结束的调试运行：调试暂停多久由调试的人决定，页面刷新或切走再回来后
 * 运行 ID 就没了，而它还占着工位（正式测试开始不了）。有就接着显示那个会话，没有才进入“选断点”界面。
 */
watch(() => props.open, async (open) => {
  if (!open) return;
  sessionSeq += 1;
  const seq = sessionSeq;
  sn.value = `DEBUG-${Date.now().toString(36).toUpperCase()}`;
  startMode.value = "breakpoint";
  target.value = "";
  breakpoints.value = [];
  run.value = null;
  active.value = false;
  expanded.value = new Set();
  restoring.value = true;
  try {
    const existing = await api<TestRun | null>("/api/test-runs/debug-active");
    if (seq !== sessionSeq) return;
    if (existing) {
      run.value = existing;
      active.value = existing.status === "RUNNING";
      stopPolling();
      if (active.value) timer = window.setInterval(poll, 500);
      toast(existing.status === "RUNNING" && existing.debug?.paused ? "已找回暂停中的调试会话" : "已找回未结束的调试会话");
    }
  } catch (error) {
    if (seq === sessionSeq) toast((error as Error).message, "error");
  } finally {
    if (seq === sessionSeq) restoring.value = false;
  }
});

const debug = computed<DebugState>(() => run.value?.debug ?? { paused: false });
const paused = computed(() => run.value?.status === "RUNNING" && debug.value.paused);
/** 已受理中止但执行线程还在收尾：重复点「中止」是幂等的，界面显示“等待当前动作返回” */
const aborting = computed(() => run.value?.status === "RUNNING" && !!debug.value.aborting);

/** 运行明细对应的节点键：v1 的 item_id 就是节点 ID，v2 的 item_id 是执行路径（循环/子流程里唯一），node_id 才是节点 ID。 */
function itemNodeKey(item: RunItem): string {
  return item.node_id || item.item_id || "";
}

function isBreakpoint(item: RunItem): boolean {
  return !!debug.value.breakpoints?.includes(itemNodeKey(item));
}

/** 暂停中的那一项：v1 在开始前就登记为 PENDING；v2 在执行时才登记，暂停时还没有这一行。 */
function isPausedItem(item: RunItem): boolean {
  const at = debug.value.paused_at;
  if (!at || (item.status !== "PENDING" && item.status !== "RUNNING")) return false;
  return item.item_id === at || item.node_id === at;
}

const pausedItem = computed<RunItem | null>(() => (run.value?.items || []).find(isPausedItem) || null);
const stepsEl = ref<HTMLElement | null>(null);

/**
 * 光标所在的步骤：暂停时是停下的那一项（v2 在执行时才登记明细，起步即暂停 / 循环下一轮时列表里还没有这一行，
 * 落在末尾补的“即将执行”行）；运行中是正在执行的那一项。
 */
const cursorIndex = computed(() => {
  const items = run.value?.items;
  if (!items) return -1;
  const index = items.findIndex(paused.value ? isPausedItem : (item: RunItem) => item.status === "RUNNING");
  return index >= 0 ? index : (paused.value ? items.length : -1);
});

// 光标换行时把它滚进视野：流程长（几十项）时，停在哪一步 / 跑到哪一步一眼能看到，不用每走一步手动滚一次列表
watch([() => run.value?.id, cursorIndex], () => {
  const list = stepsEl.value;
  const row = list?.children[cursorIndex.value];
  if (list && row instanceof HTMLElement) revealRow(list, row);
}, { flush: "post" });

/** 暂停位置的名字：优先取运行明细，还没登记（v2 起步即暂停/循环下一轮）时回查流程定义。 */
const pausedName = computed(() => {
  const at = debug.value.paused_at;
  if (!at) return "";
  if (pausedItem.value) return pausedItem.value.name;
  const node = testNodes.value.find((item) => item.id === at);
  if (!node) return at;
  // 循环里暂停时把当前迭代次数带上，和运行明细里“（第 N 次）”的命名对齐
  const iteration = debug.value.variables?.iteration;
  const suffix = iteration === undefined || iteration === null ? "" : ` · 第 ${iteration} 次`;
  return `${node.name}（${node.scope}${suffix}）`;
});

const banner = computed(() => {
  if (!run.value) return { text: "—", className: "" };
  const scope = directMode.value
    ? activeMode.value === "only"
      ? `（只执行「${targetName.value}」）`
      : `（从「${targetName.value}」开始执行）`
    : "";
  if (run.value.status !== "RUNNING") {
    return { text: `调试结束：${run.value.status}${run.value.error ? `（${run.value.error}）` : ""}${scope} · 调试运行不生成报告`, className: run.value.status === "PASS" ? "pass" : "fail" };
  }
  if (paused.value) {
    return { text: `已暂停：${pausedName.value}（${debug.value.mode === "step" ? "单步模式" : "断点"}）`, className: "paused" };
  }
  if (aborting.value) {
    return { text: `已受理中止：等待当前动作返回后立即结束${scope}（当前动作若在与设备通讯，受通道超时限制，通常几秒到几分钟）`, className: "paused" };
  }
  if (directMode.value) return { text: `运行中…${scope}`, className: "" };
  return { text: "运行中…", className: "" };
});

/** 变量快照的含义随调试阶段变化：暂停时是该测试项执行前的值，执行后立即刷新为执行后的值。 */
const variablesTitle = computed(() => {
  if (paused.value) {
    return `变量快照（即将执行「${pausedName.value}」· 以下是执行前的值）`;
  }
  if (run.value?.status === "RUNNING") return "变量快照（最近一个测试项执行后）";
  return "变量快照（最后一个测试项执行后）";
});

const hasVariables = computed(() => Object.keys(debug.value.variables || {}).length > 0);

/** 打印输出面板的文本：每行一条，前面标明所属测试项。 */
const printLog = computed(() => (debug.value.prints || [])
  .map((entry) => `[${entry.step || "打印"}] ${entry.label} = ${entry.value}`)
  .join("\n"));

function toggleExpand(itemKey: string) {
  const next = new Set(expanded.value);
  if (next.has(itemKey)) next.delete(itemKey);
  else next.add(itemKey);
  expanded.value = next;
}

/** 后端把实际值/期望值存成文本：对象/数组的 JSON 缩进展示，标量原样显示（避免 "12.0" 被解析成 12）。 */
function readable(value: unknown): unknown {
  if (typeof value !== "string" || !/^[[{]/.test(value.trim())) return value;
  try {
    return JSON.parse(value);
  } catch {
    return value;
  }
}

/** 测试项完整数据：实际值、期望值、断言明细——失败信息里被省略的内容在这里看全。 */
function itemDetail(item: RunItem): string {
  return JSON.stringify({
    实际值: readable(item.actual),
    期望值: readable(item.expected),
    断言: item.assertions,
    打印: item.prints?.length ? item.prints : undefined,
  }, null, 2);
}

async function start() {
  if (startMode.value !== "breakpoint" && !target.value) {
    toast("请选择要执行的测试项", "error");
    return;
  }
  const value = sn.value.trim() || `DEBUG-${Date.now().toString(36).toUpperCase()}`;
  const seq = ++sessionSeq;
  starting.value = true;
  try {
    const created = await api<TestRun>("/api/test-runs", {
      method: "POST",
      body: {
        sn: value,
        script_id: props.draftId,
        debug: {
          mode: startMode.value,
          target: startMode.value === "breakpoint" ? undefined : target.value,
          breakpoints: startMode.value === "breakpoint" ? breakpoints.value : [],
        },
      },
    });
    if (seq !== sessionSeq) {
      // 请求返回前弹窗已被关闭/重新打开：这个运行不再被本弹窗跟踪，立即中止，别让它占着工位
      void abortRun(created.id);
      return;
    }
    run.value = created;
    active.value = true;
    stopPolling();
    timer = window.setInterval(poll, 500);
  } catch (error) {
    if (seq === sessionSeq) toast((error as Error).message, "error");
  } finally {
    if (seq === sessionSeq) starting.value = false;
  }
}

async function poll() {
  if (!run.value) return;
  const seq = sessionSeq;
  const runId = run.value.id;
  try {
    const result = await api<TestRun>(`/api/test-runs/${runId}`);
    if (seq !== sessionSeq) return;
    run.value = result;
    if (result.status !== "RUNNING") {
      active.value = false;
      stopPolling();
    }
  } catch (error) {
    if (seq !== sessionSeq) return;
    stopPolling();
    toast((error as Error).message, "error");
  }
}

function stopPolling() {
  window.clearInterval(timer);
  timer = 0;
}

/** 下发调试命令（继续/单步/中止）；silent 用于关闭弹窗时的静默中止。 */
async function command(cmd: "continue" | "step" | "stop", silent = false) {
  if (!run.value) return;
  const seq = sessionSeq;
  const runId = run.value.id;
  try {
    const result = await api<TestRun>(`/api/test-runs/${runId}/debug`, { method: "POST", body: { command: cmd } });
    if (seq === sessionSeq) run.value = result;
  } catch (error) {
    if (!silent && seq === sessionSeq) toast((error as Error).message, "error");
  }
}

async function close() {
  if (run.value && active.value && run.value.status === "RUNNING") {
    if (directMode.value) {
      // 直接执行模式没有暂停点，关窗口不等于中止：说清楚它会继续跑完，免得以为已经停了
      const ok = await confirmDialog({
        title: "关闭调试窗口？",
        message: "当前是直接执行模式，不能在中途暂停：关闭窗口后流程会在后台继续跑完并自动释放工位。还在跑时可以从流程编排页顶部的提示条找回进度。",
        confirmLabel: "关闭窗口",
      });
      if (!ok) return;
    } else {
      const ok = await confirmDialog({
        title: "中止调试？",
        message: "调试尚未结束，关闭将中止本次调试运行。确定中止并关闭吗？",
        confirmLabel: "中止并关闭",
        danger: true,
      });
      if (!ok) return;
      // stop 运行中随时受理；中断里还有在途响应时由 abortRun 轮询到运行结束为止
      void abortRun(run.value.id);
    }
  }
  stopPolling();
  sessionSeq += 1; // 中止命令的响应与在途轮询不再回写，避免已关闭的会话“复活”
  run.value = null;
  active.value = false;
  emit("close");
}

onUnmounted(() => {
  stopPolling();
  // 离开页面（路由切换/组件卸载）时断点调试可能还在暂停中：后台把它停掉并释放工位，
  // 否则这个运行既不在执行台、也没有窗口可操作，正式测试一直被拦。
  // 直接执行模式没有暂停点，会自己跑完，不在这里打断。
  if (run.value && run.value.status === "RUNNING" && !directMode.value) void abortRun(run.value.id);
  sessionSeq += 1;
});
</script>

<template>
  <AppModal :open="open" width="760px" @close="close">
    <div class="card-header">
      <div><span class="eyebrow">STEP DEBUG</span><h2>单步调试</h2></div>
      <button class="modal-close" aria-label="关闭" @click="close">×</button>
    </div>

    <div v-if="!inSession" class="debug-setup">
      <p class="debug-tip">调试以当前<b>已保存</b>的流程版本运行：不生成报告、不计复测次数。先选执行方式，再选测试项；v2 控制流里嵌套在条件/循环/分支中的测试项同样可用。</p>
      <div class="field"><label for="debug-sn">调试 SN</label><input id="debug-sn" v-model="sn" placeholder="DEBUG-001" maxlength="128"></div>
      <div class="debug-modes">
        <label>执行方式</label>
        <div class="debug-mode-options">
          <label class="debug-mode-item" :class="{ active: startMode === 'breakpoint' }">
            <input v-model="startMode" type="radio" value="breakpoint">
            <span><b>从头单步（断点）</b><small>从头执行，在勾选的测试项前暂停，用「单步 / 继续」控制</small></span>
          </label>
          <label class="debug-mode-item" :class="{ active: startMode === 'only' }">
            <input v-model="startMode" type="radio" value="only">
            <span><b>只执行选中这一步</b><small>跳过前后所有步骤，只执行选中的一个测试项</small></span>
          </label>
          <label class="debug-mode-item" :class="{ active: startMode === 'from' }">
            <input v-model="startMode" type="radio" value="from">
            <span><b>从选中步骤开始往后跑</b><small>跳过它前面的测试项，从它开始执行到流程结束</small></span>
          </label>
        </div>
      </div>
      <p v-if="startMode === 'only'" class="debug-tip">只执行选中的测试项：前后步骤都不执行。变量只有流程初始变量与 SN/工站/操作员，依赖前序步骤变量的动作会失败（这正是要排查的信息）。目标在条件/循环里时也直接执行，不看条件真假。</p>
      <p v-else-if="startMode === 'from'" class="debug-tip">从选中的测试项开始执行到流程结束：它前面的测试项不执行，前序步骤设置的变量不存在；条件/循环/子任务照常生效，目标被前置条件跳过时会给出说明。</p>
      <p v-else class="debug-tip">勾选断点测试项；开始后流程先停在第一个测试项前，用「单步 / 继续 / 中止」控制执行。</p>
      <p class="debug-tip">想看某个变量的值：在测试项里加一个「打印变量」动作，填 ${变量名}，放在断言<b>之前</b>。执行时结果会显示在“打印输出”里；全部变量在“变量快照”里查看。</p>
      <div v-if="startMode === 'breakpoint'" class="debug-breakpoints">
        <label>断点测试项（在执行到该项前暂停）</label>
        <div class="debug-breakpoint-list">
          <label
            v-for="node in testNodes"
            :key="node.id"
            class="debug-breakpoint-item"
            :style="{ paddingLeft: `${8 + node.depth * 14}px` }"
          >
            <input v-model="breakpoints" type="checkbox" :value="node.id">
            <span class="debug-bp-dot" />{{ node.name }}<small>{{ node.scope }} · {{ node.id }}</small>
          </label>
          <p v-if="!testNodes.length" class="empty-row">流程中没有测试项</p>
        </div>
      </div>
      <div v-else class="debug-breakpoints">
        <label>{{ startMode === "only" ? "选择要执行的测试项" : "选择起始测试项" }}</label>
        <div class="debug-breakpoint-list">
          <label
            v-for="node in testNodes"
            :key="node.id"
            class="debug-breakpoint-item"
            :class="{ active: target === node.id }"
            :style="{ paddingLeft: `${8 + node.depth * 14}px` }"
          >
            <input v-model="target" type="radio" :value="node.id">
            <span class="debug-bp-dot" :class="{ on: target === node.id }" />{{ node.name }}<small>{{ node.scope }} · {{ node.id }}</small>
          </label>
          <p v-if="!testNodes.length" class="empty-row">流程中没有测试项</p>
        </div>
      </div>
      <div class="form-actions">
        <button class="btn btn-ghost" type="button" @click="close">取消</button>
        <button class="btn btn-primary" type="button" :disabled="restoring || starting || (startMode !== 'breakpoint' && !target)" @click="start">{{ restoring || starting ? "请稍候…" : "开始调试" }}</button>
      </div>
    </div>

    <div v-else class="debug-session">
      <div class="debug-banner" :class="banner.className">{{ banner.text }}</div>
      <!-- 步骤列表：光标跟着停下的 / 正在执行的步骤走，列表自动滚到它 -->
      <ol ref="stepsEl" class="debug-steps">
        <li
          v-for="(item, index) in run?.items || []"
          :key="item.item_id"
          :class="{ paused: paused && isPausedItem(item), running: item.status === 'RUNNING', current: index === cursorIndex }"
        >
          <span class="debug-bp-dot" :class="{ on: isBreakpoint(item) }" />
          <div class="debug-step-body">
            <div class="debug-step-head">
              <span class="debug-step-name">{{ item.name }}</span>
              <StatusBadge :status="item.status" />
              <small v-if="item.duration_ms">{{ formatDuration(item.duration_ms) }}</small>
            </div>
            <p
              v-if="item.message"
              class="debug-step-message"
              :class="{ fail: item.status === 'FAIL', clamped: !expanded.has(item.item_id || '') && item.message.length > 160 }"
            >{{ item.message }}</p>
            <button
              v-if="item.message && item.message.length > 160"
              type="button"
              class="text-button debug-expand"
              @click="toggleExpand(item.item_id || '')"
            >{{ expanded.has(item.item_id || '') ? "收起" : "展开全部" }}</button>
            <ul v-if="item.prints?.length" class="debug-prints">
              <li v-for="(entry, index) in item.prints" :key="index">
                <span class="debug-print-label">{{ entry.label }}</span> = <span class="debug-print-value">{{ entry.value }}</span>
                <small v-if="(item.attempts || 0) > 1 && entry.attempt">第 {{ entry.attempt }} 次</small>
              </li>
            </ul>
            <details v-if="['PASS', 'FAIL'].includes(item.status) && (item.assertions?.length || item.actual || item.expected)" class="debug-detail">
              <summary class="text-button">完整数据（实际值 / 期望值 / 断言）</summary>
              <pre class="code-view">{{ itemDetail(item) }}</pre>
            </details>
          </div>
        </li>
        <!-- v2 控制流在执行测试项时才登记明细：起步即暂停/循环下一轮时列表里还没有这一行，补一行“即将执行” -->
        <li v-if="paused && !pausedItem" class="paused current debug-step-pending">
          <span class="debug-bp-dot on" />
          <div class="debug-step-body">
            <div class="debug-step-head">
              <span class="debug-step-name">{{ pausedName }}</span>
              <StatusBadge status="PENDING" />
            </div>
            <p class="debug-step-message">即将执行（暂停在{{ debug.mode === "step" ? "单步" : "断点" }}）</p>
          </div>
        </li>
      </ol>

      <div class="debug-panel">
        <label>{{ variablesTitle }}</label>
        <pre v-if="hasVariables" class="code-view">{{ JSON.stringify(debug.variables, null, 2) }}</pre>
        <p v-else class="debug-empty">暂无变量</p>
        <small class="debug-hint">取值方法：设备操作 / 收发动作的「结果保存为」会把结果存成变量；最近一次设备结果固定是 last_response，取某个字段写 ${last_response.state} 这样的路径。</small>
      </div>

      <div class="debug-panel">
        <label>打印输出（「打印变量」动作）</label>
        <pre v-if="debug.prints?.length" class="code-view debug-print-log">{{ printLog }}</pre>
        <p v-else class="debug-empty">还没有打印输出：在测试项的断言之前加一个「打印变量」动作，填 ${变量名}</p>
      </div>

      <div class="form-actions">
        <template v-if="!directMode">
          <button class="btn btn-primary" :disabled="!paused" @click="command('continue')">继续</button>
          <button class="btn btn-secondary" :disabled="!paused" @click="command('step')">单步</button>
          <!-- 中止运行中随时可点：后端在动作边界与 sleep 分段之间立即生效，不必等测试项跑完；
               受理后按钮变“停止中…”（重复点击幂等，不会报错） -->
          <button class="btn btn-ghost" :disabled="run?.status !== 'RUNNING'" @click="command('stop')">{{ aborting ? "停止中…" : "中止" }}</button>
          <button v-if="run?.status !== 'RUNNING'" class="btn btn-ghost" @click="close">关闭</button>
        </template>
        <template v-else>
          <button v-if="run?.status === 'RUNNING'" class="btn btn-ghost" @click="command('stop')">{{ aborting ? "停止中…" : "中止" }}</button>
          <small v-if="run?.status === 'RUNNING'" class="debug-hint debug-direct-hint">直接执行模式：执行完自动结束。「中止」立即受理并打断长等待；若当前动作正与设备通讯，等该次通讯返回（受通道超时限制）后立即结束调试，重复点击不会报错。</small>
          <button v-else class="btn btn-ghost" @click="close">关闭</button>
        </template>
      </div>
    </div>
  </AppModal>
  <!-- 调试运行走到人工确认/人工输入动作：同样弹窗等操作（叠在调试窗口上面），处理完立刻刷新一次 -->
  <InteractionModal :run="run" @done="poll" />
  <!-- 调试运行走到摄像头实时画面动作：弹窗显示设备摄像头实时画面，确认后立刻刷新一次 -->
  <CameraLiveModal :run="run" @done="poll" />
</template>

<style scoped>
.debug-setup, .debug-session { padding: 16px 18px 18px; }
.debug-tip { margin-bottom: 10px; color: var(--text-2); font-size: 12.5px; line-height: 1.7; }
.debug-setup .field { margin-bottom: 14px; }
.debug-modes { margin-bottom: 12px; }
.debug-modes > label { display: block; margin-bottom: 6px; color: var(--text-2); font-size: 12px; font-weight: 600; }
.debug-mode-options { display: grid; gap: 6px; }
.debug-mode-item { display: flex; align-items: flex-start; gap: 9px; padding: 8px 10px; border: 1px solid var(--border); border-radius: var(--radius); cursor: pointer; }
.debug-mode-item:hover { background: var(--surface-2); }
.debug-mode-item.active { border-color: var(--primary); background: var(--primary-soft); }
.debug-mode-item input { margin-top: 3px; accent-color: var(--primary); }
.debug-mode-item span { display: flex; flex-direction: column; gap: 2px; }
.debug-mode-item b { font-size: 13px; font-weight: 600; }
.debug-mode-item small { color: var(--text-3); font-size: 11.5px; line-height: 1.5; }
.debug-direct-hint { flex: 1; margin: 0; }
.debug-breakpoints { margin-top: 14px; }
.debug-breakpoints > label { display: block; margin-bottom: 6px; color: var(--text-2); font-size: 12px; font-weight: 600; }
.debug-breakpoint-list { max-height: 220px; overflow-y: auto; border: 1px solid var(--border); border-radius: var(--radius); padding: 6px; }
.debug-breakpoint-item { display: flex; align-items: center; gap: 8px; padding: 6px 8px; border-radius: 6px; font-size: 13px; cursor: pointer; }
.debug-breakpoint-item:hover { background: var(--surface-2); }
.debug-breakpoint-item.active { background: var(--primary-soft); }
.debug-breakpoint-item small { color: var(--text-3); font-size: 11px; font-family: var(--mono); }
.debug-breakpoint-item input { accent-color: var(--primary); }
.debug-bp-dot { width: 8px; height: 8px; border-radius: 50%; background: var(--border-strong); flex: none; }
.debug-bp-dot.on { background: var(--fail); }
.debug-banner { padding: 10px 13px; border-radius: var(--radius); background: var(--running-soft); color: var(--running); font-size: 13px; font-weight: 600; margin-bottom: 12px; }
.debug-banner.paused { background: var(--warning-soft); color: var(--warning); }
.debug-banner.pass { background: var(--pass-soft); color: var(--pass); }
.debug-banner.fail { background: var(--fail-soft); color: var(--fail); }

/* 测试项列表：名称 + 状态 + 完整结果信息（长信息默认 3 行，可展开）+ 打印值 + 可展开的完整数据 */
.debug-steps { margin: 0 0 12px; padding: 0; list-style: none; max-height: 300px; overflow-y: auto; }
.debug-steps > li { display: flex; align-items: flex-start; gap: 9px; padding: 8px 9px; border-bottom: 1px solid var(--border); font-size: 13px; position: relative; }
.debug-steps > li.paused { background: var(--warning-soft); }
.debug-steps > li.running { background: var(--running-soft); }
.debug-steps > li > .debug-bp-dot { margin-top: 6px; }
/* 光标：停下的 / 正在执行的步骤行首一个箭头（暂停琥珀色、执行中蓝色），与行首的断点圆点同高 */
.debug-steps > li.current::before {
  content: "";
  position: absolute;
  left: 0;
  top: 14px;
  width: 5px;
  height: 8px;
  background: var(--running);
  clip-path: polygon(0 0, 100% 50%, 0 100%);
}
.debug-steps > li.current.paused::before { background: var(--warning); }
.debug-step-body { flex: 1; min-width: 0; }
.debug-step-head { display: flex; align-items: center; flex-wrap: wrap; gap: 4px 9px; }
.debug-step-head small { margin-left: auto; color: var(--text-3); font-size: 11px; }
.debug-step-name { flex: none; font-weight: 600; }
.debug-step-message { margin: 4px 0 0; color: var(--text-3); font-size: 12px; line-height: 1.55; white-space: pre-wrap; word-break: break-all; }
.debug-step-message.fail { color: var(--fail); }
.debug-step-message.clamped { display: -webkit-box; -webkit-box-orient: vertical; -webkit-line-clamp: 3; overflow: hidden; }
.debug-expand { margin-top: 2px; font-size: 11.5px; }
.debug-prints { margin: 6px 0 0; padding: 0; list-style: none; }
.debug-prints li { padding: 3px 8px; border-radius: 5px; background: var(--surface-2); font: 11.5px/1.5 var(--mono); word-break: break-all; }
.debug-prints li + li { margin-top: 3px; }
.debug-prints li small { margin-left: 8px; color: var(--text-3); font-size: 11px; }
.debug-print-label { color: var(--text-2); }
.debug-print-value { color: var(--primary-strong); }
.debug-detail { margin-top: 5px; }
.debug-detail .code-view { max-height: 260px; margin-top: 4px; overflow: auto; }

/* 变量快照与打印输出面板 */
.debug-panel { margin-bottom: 12px; }
.debug-panel > label { display: block; margin-bottom: 5px; color: var(--text-2); font-size: 12px; font-weight: 600; }
.debug-panel .code-view { max-height: 200px; overflow: auto; }
.debug-print-log { white-space: pre-wrap; word-break: break-all; }
.debug-empty { margin: 0; padding: 10px 12px; border: 1px dashed var(--border-strong); border-radius: var(--radius); color: var(--text-3); font-size: 12px; line-height: 1.6; }
.debug-hint { display: block; margin-top: 6px; color: var(--text-3); font-size: 11.5px; line-height: 1.6; }
</style>
