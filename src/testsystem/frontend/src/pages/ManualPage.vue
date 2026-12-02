<script setup lang="ts">
/** 手动控制页：Carvera 设备连接与状态/诊断查询，手动执行点动、主轴、激光等设备操作。 */
import { computed, onMounted, onUnmounted, reactive, ref } from "vue";
import { api } from "../lib/api";
import { carveraOperations, carveraParamSpecs, manualOpGroups } from "../lib/constants";
import type { CarveraParamSpec } from "../lib/constants";
import { downloadText, fileTimestamp, formatUptime } from "../lib/format";
import { loadCarveraFileOptions } from "../stores/carveraFiles";
import { openLocalFilePicker } from "../stores/modals";
import { toast } from "../stores/toast";

/** Carvera 手动控制页：状态轮询 + 点动 + 全部规约指令面板 + 执行日志。 */

const connBadge = reactive<{ text: string; className: string }>({ text: "未连接", className: "badge-idle" });
const status = ref<any>(null);
const statusError = ref("");
const updatedAt = ref("");
const rawOpen = ref(false);
const jogDistance = ref("10");
const activeTab = ref(manualOpGroups[0].title);
const filter = ref("");
const logCollapsed = ref(false);
const execLog = ref("");
const results = reactive<Record<string, { text: string; kind: string }>>({});
const paramValues = reactive<Record<string, Record<string, any>>>({});

let pollTimer = 0;
let statusPending = false;

// ---------- 状态面板 ----------

/** 查询并渲染机器状态；上一次请求未返回时跳过本轮，避免慢连接下请求堆积。 */
async function refreshStatus() {
  if (statusPending) return;
  statusPending = true;
  try {
    const data = await api<{ result: any }>("/api/manual/carvera/execute", { method: "POST", body: { operation: "status", params: {} } });
    status.value = data.result;
    statusError.value = "";
    connBadge.text = "已连接";
    connBadge.className = "badge-pass";
    updatedAt.value = `更新于 ${new Date().toLocaleTimeString("zh-CN", { hour12: false })}`;
  } catch (error) {
    connBadge.text = "连接失败";
    connBadge.className = "badge-fail";
    statusError.value = (error as Error).message;
  } finally {
    statusPending = false;
  }
}

const stateClass = computed(() => (status.value?.state === "Alarm" ? "fail" : status.value?.state === "Run" ? "run" : "idle"));
const progress = computed(() => Math.max(0, Math.min(100, Number(status.value?.progress?.percent ?? 0))));

function axisNumber(value: unknown): string {
  return Number(value ?? 0).toFixed(3);
}

function onOff(value: unknown): string {
  return value ? "开" : "关";
}

// ---------- 指令面板 ----------

const groups = computed(() => {
  const keyword = filter.value.trim().toLowerCase();
  if (!keyword) return manualOpGroups.filter((group) => group.title === activeTab.value);
  return manualOpGroups
    .map((group) => ({
      title: group.title,
      ops: group.ops.filter((op) => op.toLowerCase().includes(keyword) || (carveraOperations[op] || "").toLowerCase().includes(keyword)),
    }))
    .filter((group) => group.ops.length);
});

function paramsOf(op: string): Record<string, any> {
  if (!paramValues[op]) paramValues[op] = {};
  return paramValues[op];
}

function onParamInput(op: string, spec: CarveraParamSpec, event: Event) {
  const target = event.target as HTMLInputElement;
  let value: any = target.value;
  if (spec.number) value = value === "" ? "" : Number(value);
  if (spec.bool) value = value === "true";
  paramsOf(op)[spec.key] = value;
}

function paramValue(op: string, spec: CarveraParamSpec): string {
  const value = paramValues[op]?.[spec.key];
  if (value === undefined) {
    if (spec.bool) return String(Boolean(spec.boolDefault));
    if (spec.options) return spec.options[0].value;
    return "";
  }
  return String(value);
}

/** 「浏览…」：选择本地路径回填；选本地文件而设备路径为空时自动带出 /sd/gcodes/<文件名>。 */
function openPicker(op: string, spec: CarveraParamSpec) {
  const params = paramsOf(op);
  const devicePath = String(params.path ?? "");
  const fileName = (devicePath || String(params[spec.key] ?? "")).split(/[\\/]/).filter(Boolean).pop() || "download.nc";
  openLocalFilePicker({
    mode: spec.localPicker || "open",
    current: String(params[spec.key] ?? ""),
    fileName,
    onPick: (path) => {
      params[spec.key] = path;
      if (spec.key === "local_path" && !String(params.path ?? "").trim()) {
        params.path = `/sd/gcodes/${path.split(/[\\/]/).filter(Boolean).pop()}`;
      }
    },
  });
}

function collectParams(op: string): Record<string, any> {
  const source = paramValues[op] || {};
  const params: Record<string, any> = {};
  (carveraParamSpecs[op] || []).forEach((spec) => {
    let value = source[spec.key];
    if (value === undefined || value === "") {
      if (spec.bool) value = Boolean(spec.boolDefault);
      else if (spec.options) value = spec.options[0].value;
      else return;
    }
    if (spec.number && value !== "") value = Number(value);
    params[spec.key] = value;
  });
  return params;
}

/** 执行一条手动指令：结果回显在指令行下方并写入执行日志，toast 即时反馈，随后刷新状态面板。 */
async function execute(op: string, params?: Record<string, any>) {
  const label = carveraOperations[op] || op;
  const finalParams = params ?? collectParams(op);
  results[op] = { text: "执行中…", kind: "pending" };
  try {
    const data = await api<{ result: any }>("/api/manual/carvera/execute", { method: "POST", body: { operation: op, params: finalParams } });
    const text = (resultFormatters[op] || formatResult)(data.result);
    results[op] = { text, kind: "ok" };
    appendLog(`${label} ${formatParams(finalParams)}\n→ ${text}`, "ok");
    toast(`${label} → ${text.length > 60 ? `${text.slice(0, 60)}…` : text}`, "success");
    refreshStatus();
  } catch (error) {
    const message = (error as Error).message;
    results[op] = { text: `失败：${message}`, kind: "error" };
    appendLog(`${label} ${formatParams(finalParams)}\n→ 失败：${message}`, "error");
    toast(`${label} 失败：${message}`, "error");
  }
}

function formatParams(params: Record<string, any>): string {
  const text = JSON.stringify(params || {});
  return text === "{}" ? "" : text;
}

function formatResult(result: any): string {
  let text: string;
  if (result === null || result === undefined) text = "ok";
  else if (typeof result === "object") text = JSON.stringify(result, null, 1).replace(/\n\s*/g, " ");
  else text = String(result);
  return text.length > 300 ? `${text.slice(0, 300)} …` : text;
}

/** 「状态与查询」结构化应答的摘要格式化：行内回显主要信息。 */
function formatStatusSummary(status: any): string {
  if (!status || typeof status !== "object") return formatResult(status);
  const parts = [status.state || "—"];
  if (status.progress) parts.push(`进度 ${status.progress.percent ?? 0}% · 第 ${status.progress.line ?? 0} 行 · 剩余 ${status.progress.remaining_s ?? 0}s`);
  if (Array.isArray(status.wpos)) parts.push(`工件坐标 X${axisNumber(status.wpos[0])} Y${axisNumber(status.wpos[1])} Z${axisNumber(status.wpos[2])}`);
  if (status.tool) parts.push(`刀具 T${status.tool.number ?? "—"}`);
  if (status.spindle) parts.push(`主轴 ${status.spindle.current ?? 0} rpm（${status.spindle.override ?? 100}%）`);
  if (status.feed) parts.push(`进给倍率 ${status.feed.override ?? 100}%`);
  if (status.laser) parts.push(`激光 ${status.laser.mode ? (status.laser.on ? "输出中" : "模式开") : "关"}`);
  if (status.probe_voltage !== undefined) parts.push(`探针 ${status.probe_voltage} V`);
  if (status.halt_reason) parts.push(`停机原因 ${status.halt_reason}`);
  return parts.join(" ｜ ");
}

function formatDiagnoseSummary(diag: any): string {
  if (!diag || typeof diag !== "object") return formatResult(diag);
  const parts = [];
  if (diag.spindle) parts.push(`主轴 ${onOff(diag.spindle.on)}${diag.spindle.rpm != null ? ` ${diag.spindle.rpm} rpm` : ""}`);
  if (diag.laser) parts.push(`激光 ${onOff(diag.laser.on)}${diag.laser.power != null && diag.laser.on ? ` ${diag.laser.power}%` : ""}`);
  if (diag.vacuum) parts.push(`集尘 ${onOff(diag.vacuum.on)}`);
  if (diag.fan) parts.push(`风扇 ${onOff(diag.fan.on)}`);
  if (diag.misc) parts.push(`灯 ${onOff(diag.misc.light)} · 蜂鸣 ${onOff(diag.misc.beep)}`);
  if (diag.estop !== undefined) parts.push(`急停 ${diag.estop ? "已触发" : "正常"}`);
  if (diag.rssi !== undefined) parts.push(`WiFi ${diag.rssi} dBm`);
  return parts.length ? parts.join(" ｜ ") : formatResult(diag);
}

function formatModelSummary(info: any): string {
  if (!info || typeof info !== "object") return formatResult(info);
  const parts = [info.model || "—"];
  if (info.type_code !== undefined) parts.push(`类型 ${info.type_code}`);
  if (info.config_code !== undefined) parts.push(`设置码 ${info.config_code}`);
  if (info.probe_address !== undefined) parts.push(`探针地址 ${info.probe_address}`);
  if (info.state) parts.push(`状态 ${info.state}`);
  return parts.join(" ｜ ");
}

function formatSysTimeSummary(info: any): string {
  if (!info || typeof info !== "object") return formatResult(info);
  const parts = [];
  if (info.first_power_on) parts.push(`首次开机 ${info.first_power_on}`);
  if (info.total_power_on !== undefined) parts.push(`累计开机 ${formatUptime(info.total_power_on)}`);
  if (info.total_running !== undefined) parts.push(`累计加工 ${formatUptime(info.total_running)}`);
  return parts.length ? parts.join(" ｜ ") : formatResult(info);
}

const resultFormatters: Record<string, (result: any) => string> = {
  status: formatStatusSummary,
  diagnose: formatDiagnoseSummary,
  model_info: formatModelSummary,
  sys_time_info: formatSysTimeSummary,
};

// ---------- 执行日志 ----------

/** 追加一条执行日志（最多保留 200 行，新的在顶部）。 */
function appendLog(text: string, kind: string) {
  const time = new Date().toLocaleTimeString("zh-CN", { hour12: false });
  const prefix = kind === "error" ? "✕" : "✓";
  execLog.value = `[${time}] ${prefix} ${text}\n\n${execLog.value}`.split("\n").slice(0, 400).join("\n");
}

function downloadExecLog() {
  downloadText(`carvera-exec-${fileTimestamp()}.log`, execLog.value);
}

const quickOps: [string, string][] = [
  ["home", "归零 $H"], ["unlock", "解锁 $X"], ["hold", "Hold"], ["resume_hold", "解除 Hold"],
  ["suspend", "暂停加工"], ["resume", "恢复加工"], ["abort", "停止加工"],
];

async function disconnect() {
  try {
    const data = await api<{ message: string }>("/api/manual/carvera/disconnect", { method: "POST" });
    toast(data.message, "success");
    refreshStatus();
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

onMounted(() => {
  refreshStatus();
  pollTimer = window.setInterval(refreshStatus, 2000);
});
onUnmounted(() => window.clearInterval(pollTimer));
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div>
        <h2>Carvera 手动控制</h2>
        <p>使用“通讯配置”中保存的 Carvera 连接直接下发设备指令；连接常驻复用，配置变更后自动重建。</p>
      </div>
      <div class="toolbar-actions">
        <span class="badge" :class="connBadge.className">{{ connBadge.text }}</span>
        <button class="btn btn-ghost" @click="refreshStatus">刷新状态</button>
        <button class="btn btn-secondary" @click="disconnect">断开连接</button>
        <button class="btn btn-danger manual-estop" @click="execute('estop', {})">急停</button>
      </div>
    </div>

    <div class="manual-layout">
      <article class="card manual-control-card">
        <div class="card-header">
          <div><span class="eyebrow">CONTROL &amp; STATUS</span><h2>点动与机器状态</h2></div>
          <span class="manual-updated">{{ updatedAt }}</span>
        </div>

        <div class="manual-status">
          <p v-if="statusError" class="empty-row">{{ statusError }}</p>
          <template v-else-if="status">
            <div class="manual-state-hero" :class="stateClass">
              <strong>{{ status.state || "—" }}</strong>
              <div class="manual-progress"><i :style="{ width: `${progress}%` }" /></div>
              <small>加工进度 {{ progress }}% · 第 {{ status.progress?.line ?? 0 }} 行 · 预计剩余 {{ status.progress?.remaining_s ?? 0 }} s</small>
            </div>
            <table class="manual-coords">
              <thead><tr><th>轴</th><th>机械坐标</th><th>工作坐标</th></tr></thead>
              <tbody>
                <tr v-for="(axis, index) in ['X', 'Y', 'Z', 'A', 'B']" :key="axis">
                  <td>{{ axis }}</td><td>{{ axisNumber(status.mpos?.[index]) }}</td><td>{{ axisNumber(status.wpos?.[index]) }}</td>
                </tr>
              </tbody>
            </table>
            <div class="manual-chips">
              <span>刀具 <strong>T{{ status.tool?.number ?? "—" }}</strong></span>
              <span>主轴 <strong>{{ status.spindle?.current ?? 0 }} rpm</strong> · {{ status.spindle?.override ?? 100 }}%</span>
              <span>进给倍率 <strong>{{ status.feed?.override ?? 100 }}%</strong></span>
              <span>激光 <strong>{{ status.laser?.mode ? (status.laser?.on ? "输出中" : "模式开") : "关" }}</strong></span>
              <span>探针电压 <strong>{{ status.probe_voltage ?? "—" }} V</strong></span>
            </div>
            <details class="manual-raw" :open="rawOpen" @toggle="rawOpen = ($event.target as HTMLDetailsElement).open">
              <summary class="text-button">原始状态 JSON</summary>
              <pre class="code-view">{{ JSON.stringify(status, null, 2) }}</pre>
            </details>
          </template>
          <p v-else class="empty-row">尚未查询：点击“刷新状态”或执行任意指令后自动更新。</p>
        </div>

        <div class="manual-jog-divider">
          <span>点动</span>
          <div class="manual-jog-step">
            <label for="manual-jog-distance">步长</label>
            <select id="manual-jog-distance" v-model="jogDistance">
              <option>0.1</option><option>1</option><option>10</option><option>50</option>
            </select>
          </div>
        </div>
        <div class="manual-jog">
          <div v-for="axis in ['X', 'Y', 'Z', 'A']" :key="axis" class="jog-axis">
            <span class="jog-axis-name">{{ axis }}</span>
            <button class="btn btn-secondary" :title="`${axis} 负向点动`" @click="execute('jog', { axis, distance: Number(jogDistance) * -1 })">−</button>
            <button class="btn btn-secondary" :title="`${axis} 正向点动`" @click="execute('jog', { axis, distance: Number(jogDistance) })">＋</button>
          </div>
        </div>
        <div class="manual-quick">
          <button v-for="[op, label] in quickOps" :key="op" class="btn btn-small btn-secondary" @click="execute(op, {})">{{ label }}</button>
        </div>
      </article>

      <div class="manual-side">
        <article class="card manual-command-card">
          <div class="card-header">
            <div><span class="eyebrow">COMMANDS</span><h2>指令操作</h2></div>
            <input v-model="filter" class="manual-filter input" placeholder="搜索指令：主轴 / spindle …" spellcheck="false">
          </div>
          <div class="manual-tabs">
            <button
              v-for="group in manualOpGroups"
              :key="group.title"
              class="manual-tab"
              :class="{ active: !filter.trim() && group.title === activeTab }"
              @click="activeTab = group.title; filter = ''"
            >{{ group.title }}<small>{{ group.ops.length }}</small></button>
          </div>
          <div class="manual-commands">
            <section v-for="group in groups" :key="group.title" class="manual-group">
              <h3>{{ group.title }}</h3>
              <div v-for="op in group.ops" :key="op" class="manual-command">
                <div class="manual-command-main">
                  <span class="manual-command-label" :title="op">{{ carveraOperations[op] || op }}</span>
                  <span class="manual-command-fields">
                    <label v-for="spec in carveraParamSpecs[op] || []" :key="spec.key">
                      {{ spec.label }}
                      <select v-if="spec.options" :value="paramValue(op, spec)" @change="onParamInput(op, spec, $event)">
                        <option v-for="option in spec.options" :key="option.value" :value="option.value">{{ option.label }}</option>
                      </select>
                      <select v-else-if="spec.bool" :value="paramValue(op, spec)" @change="onParamInput(op, spec, $event)">
                        <option value="true">是</option><option value="false">否</option>
                      </select>
                      <span v-else-if="spec.localPicker" class="local-pick-wrap">
                        <input :type="spec.number ? 'number' : 'text'" step="any" :value="paramValue(op, spec)" @input="onParamInput(op, spec, $event)">
                        <button type="button" class="btn btn-small btn-secondary local-pick-btn" @click="openPicker(op, spec)">浏览…</button>
                      </span>
                      <input
                        v-else
                        :type="spec.number ? 'number' : 'text'"
                        step="any"
                        :list="spec.picker ? 'carvera-file-options' : undefined"
                        :value="paramValue(op, spec)"
                        @focus="spec.picker && loadCarveraFileOptions(spec.picker, paramValue(op, spec))"
                        @input="onParamInput(op, spec, $event)"
                      >
                    </label>
                  </span>
                  <button class="btn btn-small btn-secondary" @click="execute(op)">执行</button>
                </div>
                <div v-if="results[op]" class="manual-command-result" :class="results[op].kind">{{ results[op].text }}</div>
              </div>
            </section>
            <p v-if="!groups.length" class="empty-row">没有匹配的指令</p>
          </div>
        </article>

        <article class="card manual-log-card">
          <div class="card-header">
            <div><span class="eyebrow">LOG</span><h2>执行日志</h2></div>
            <div class="manual-log-actions">
              <button class="text-button" @click="downloadExecLog">下载</button>
              <button class="text-button" @click="logCollapsed = !logCollapsed">{{ logCollapsed ? "展开" : "收起" }}</button>
              <button class="text-button" @click="execLog = ''">清空</button>
            </div>
          </div>
          <pre v-show="!logCollapsed" class="manual-log">{{ execLog }}</pre>
        </article>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* 双栏布局：左设备状态/点动控制卡（sticky），右指令面板 + 通讯日志 */
.manual-layout { display: grid; grid-template-columns: minmax(320px, 5fr) minmax(0, 7fr); gap: 16px; align-items: start; }
.manual-control-card { position: sticky; top: calc(var(--topbar-h) + 16px); }
.manual-updated { color: var(--text-3); font-size: 11.5px; }

/* 设备状态主显区：大字状态 + 进度条 + 坐标表 + 状态芯片 */
.manual-status { padding: 14px 18px 0; }
.manual-state-hero { padding: 14px; border-radius: var(--radius); background: var(--surface-2); border: 1px solid var(--border); text-align: center; }
.manual-state-hero strong { font-size: 20px; letter-spacing: 1px; }
.manual-state-hero.run strong { color: var(--running); }
.manual-state-hero.fail strong { color: var(--fail); }
.manual-progress { height: 6px; margin: 10px 0 8px; background: var(--surface-3); border-radius: 3px; overflow: hidden; }
.manual-progress i { display: block; height: 100%; background: var(--grad-primary); transition: width .3s; }
.manual-state-hero small { color: var(--text-2); font-size: 11.5px; }
.manual-coords { width: 100%; margin-top: 12px; border-collapse: collapse; font-size: 12.5px; }
.manual-coords th { padding: 6px 8px; background: var(--surface-2); color: var(--text-2); font-size: 11px; text-align: right; }
.manual-coords th:first-child, .manual-coords td:first-child { text-align: left; }
.manual-coords td { padding: 6px 8px; border-bottom: 1px solid var(--border); text-align: right; font-family: var(--mono); }
.manual-chips { display: flex; flex-wrap: wrap; gap: 7px; margin-top: 12px; }
.manual-chips span { padding: 5px 9px; background: var(--surface-2); border: 1px solid var(--border); border-radius: 6px; font-size: 11.5px; color: var(--text-2); }
.manual-raw { margin-top: 10px; }
.manual-raw .code-view { max-height: 240px; margin-top: 6px; }

/* 点动控制：分隔标题 + 步距选择 + 四轴按钮 + 快捷指令 */
.manual-jog-divider { display: flex; align-items: center; justify-content: space-between; margin: 16px 18px 10px; padding-top: 14px; border-top: 1px solid var(--border); }
.manual-jog-divider > span { font-size: 13px; font-weight: 700; }
.manual-jog-step { display: flex; align-items: center; gap: 7px; }
.manual-jog-step label { color: var(--text-3); font-size: 11.5px; }
.manual-jog-step select { padding: 5px 8px; border: 1px solid var(--border-strong); border-radius: 6px; background: var(--input-bg); color: var(--text); font-size: 12.5px; }
.manual-jog { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; padding: 0 18px; }
.jog-axis { display: flex; align-items: center; gap: 8px; }
.jog-axis-name { width: 20px; font-weight: 800; font-family: var(--mono); }
.jog-axis .btn { flex: 1; }
.manual-quick { display: flex; flex-wrap: wrap; gap: 7px; padding: 14px 18px 18px; }
.manual-estop { font-weight: 800; letter-spacing: 2px; }

/* 右列指令面板：分类页签 + 指令条目（字段 + 执行结果） */
.manual-side { display: flex; flex-direction: column; gap: 16px; min-width: 0; }
.manual-command-card { min-width: 0; }
.manual-filter { max-width: 240px; }
.manual-tabs { display: flex; flex-wrap: wrap; gap: 6px; padding: 12px 18px 0; }
.manual-tab { padding: 6px 11px; border: 1px solid var(--border); border-radius: 999px; color: var(--text-2); font-size: 12px; transition: background .12s, border-color .12s; }
.manual-tab small { margin-left: 5px; color: var(--text-3); }
.manual-tab.active { background: var(--primary-soft); border-color: var(--primary-border); color: var(--primary-strong); font-weight: 700; }
.manual-commands { padding: 12px 18px 18px; max-height: 640px; overflow-y: auto; }
.manual-group h3 { margin: 10px 0 8px; font-size: 12.5px; color: var(--text-2); }
.manual-command { margin-bottom: 8px; padding: 9px 11px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--input-bg); transition: border-color .15s; }
.manual-command:hover { border-color: var(--border-strong); }
.manual-command-main { display: flex; align-items: center; gap: 10px; }
.manual-command-label { flex: none; width: 168px; font-size: 12.5px; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.manual-command-fields { flex: 1; display: flex; flex-wrap: wrap; gap: 8px; }
.manual-command-fields label { display: flex; flex-direction: column; gap: 3px; color: var(--text-3); font-size: 10.5px; min-width: 110px; flex: 1; }
.manual-command-fields input, .manual-command-fields select { padding: 6px 8px; border: 1px solid var(--border-strong); border-radius: 6px; background: var(--input-bg); color: var(--text); font-size: 12px; }
.manual-command-result { margin-top: 8px; padding: 7px 10px; border-radius: 6px; font: 11.5px/1.5 var(--mono); word-break: break-all; }
.manual-command-result.ok { background: var(--pass-soft); color: var(--pass); }
.manual-command-result.error { background: var(--fail-soft); color: var(--fail); }
.manual-command-result.pending { background: var(--running-soft); color: var(--running); }

/* 通讯日志：等宽字体滚动区 */
.manual-log-actions { display: flex; gap: 14px; }
.manual-log { margin: 0; padding: 14px 18px; max-height: 300px; overflow: auto; font: 11.5px/1.65 var(--mono); color: var(--text-2); white-space: pre-wrap; word-break: break-all; }

/* 窄屏：单栏堆叠 */
@media (max-width: 1100px) {
  .manual-layout { grid-template-columns: 1fr; }
  .manual-control-card { position: static; }
}
</style>
