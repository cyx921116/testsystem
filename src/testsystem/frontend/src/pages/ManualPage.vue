<script setup lang="ts">
/** 手动控制页：连接 Carvera 后下发点动、规约指令并查看机器状态；连接与状态/诊断轮询和设备诊断页共享
 *  （stores/carveraConnection），在两页之间切换不断开，离开两页或关闭标签页才释放连接。 */
import { computed, defineAsyncComponent, onMounted, onUnmounted, reactive, ref, watch } from "vue";
import { api } from "../lib/api";
import { carveraOperations, carveraParamSpecs, haltReasonText, manualOpGroups } from "../lib/constants";
import type { CarveraParamSpec } from "../lib/constants";
import { downloadText, fileTimestamp, formatTime, formatUptime } from "../lib/format";
import { loadCarveraFileOptions } from "../stores/carveraFiles";
import { openLocalFilePicker } from "../stores/modals";
import { toast } from "../stores/toast";
import CameraLiveView from "../components/CameraLiveView.vue";
import MachineStatusCard from "../components/MachineStatusCard.vue";
const CncModel = defineAsyncComponent(() => import("../components/CncModel3D.vue"));
import {
  baudrate, baudrates, bootstrap, canConnect, connect, connectSimulator, disconnect, connBadge, connError,
  connection, connectionLabel, connected, connecting, displayModel, executeOp, isNotConnected, loadPorts,
  markDisconnected, portLabel, portMissing, ports, portsLoading, portsMessage, refreshAll, refreshStatus,
  saveSettings, scanDevices, scanMessage, scanning, selectedPort, selectedProduct, productOptions,
  status, transport, transports, usbDevices, detectedPort, wifiHost, wifiPort, devices,
} from "../stores/carveraConnection";

// ---------- 页面本地状态：状态展示、点动、指令面板、执行日志、摄像头 ----------

const CONNECT_API = "/api/manual/carvera";

const JOG_STEPS = [0.1, 1, 5, 10, 50];
const jogDistance = ref(10);

// ---------- 点动：方向即按钮位置。方向基准可切换：工作台（默认，箭头=工作台实际移动）/ 刀具（箭头=刀具相对工件，ISO 841）。
// 工作台移动机型上固件 +X/+Y 是刀具相对方向，与工作台实际移动相反，故工作台基准下 X/Y 下发符号取反；Z/A 不受影响。 ----------
const jogBusy = ref<string | null>(null);
async function jog(axis: string, sign: 1 | -1) {
  jogBusy.value = `${axis}${sign > 0 ? "+" : "-"}`;
  try {
    await execute("jog", { axis, distance: jogDistance.value * sign });
  } finally {
    jogBusy.value = null;
  }
}
const jogFrame = ref<"table" | "tool">(localStorage.getItem("pilot.jogFrame") === "tool" ? "tool" : "table");
function setJogFrame(frame: "table" | "tool") {
  jogFrame.value = frame;
  localStorage.setItem("pilot.jogFrame", frame);
}
type JogPad = { axis: "X" | "Y"; sign: 1 | -1 };
const xyK = computed<1 | -1>(() => (jogFrame.value === "table" ? -1 : 1));
const padUp = computed<JogPad>(() => ({ axis: "Y", sign: xyK.value }));
const padRight = computed<JogPad>(() => ({ axis: "X", sign: xyK.value }));
const padDown = computed<JogPad>(() => ({ axis: "Y", sign: xyK.value === 1 ? -1 : 1 }));
const padLeft = computed<JogPad>(() => ({ axis: "X", sign: xyK.value === 1 ? -1 : 1 }));
function padKey(pad: JogPad): string {
  return `${pad.axis}${pad.sign > 0 ? "+" : "-"}`;
}
function padLabel(pad: JogPad): string {
  return `${pad.axis}${pad.sign > 0 ? "+" : "−"}`;
}
/** 按钮小字：描述该箭头方向上实际移动的部件（工作台基准=工作台，刀具基准=刀具） */
function padEffect(dir: "后" | "前" | "左" | "右"): string {
  const part = jogFrame.value === "table" ? "工作台" : "刀具";
  if (dir === "后") return jogFrame.value === "table" ? "工作台向后" : "刀具远离操作者";
  if (dir === "前") return jogFrame.value === "table" ? "工作台向前" : "刀具靠近操作者";
  return `${part}向${dir}`;
}
const mposX = computed(() => Number(status.value?.mpos?.[0] ?? 0));
const mposY = computed(() => Number(status.value?.mpos?.[1] ?? 0));
const mposZ = computed(() => Number(status.value?.mpos?.[2] ?? 0));
const mposA = computed(() => Number(status.value?.mpos?.[3] ?? 0));
// 位置示意映射（仅用于俯视图/Z 条显示，不参与运动控制；行程按 A1S 标称值，超出贴边显示）
// 俯视图原点在左下角 (8,64)：X+ 向右、Y+ 向上（远离操作者），与点动盘方向一致
const JOG_VIEW = { x: 240, y: 180, z: 80 };
function clamp01(value: number): number {
  return Math.max(0, Math.min(1, value));
}
const topDotX = computed(() => 8 + clamp01(mposX.value / JOG_VIEW.x) * 56);
const topDotY = computed(() => 64 - clamp01(mposY.value / JOG_VIEW.y) * 56);
const zBarY = computed(() => 4 + clamp01(-mposZ.value / JOG_VIEW.z) * 30);
/** 统一 DRO 行：机械 + 工作双坐标、全轴（X/Y/Z/A/B），点动卡与状态卡共用同一行形式 */
const AXIS_META = [
  { axis: "X", color: "var(--fail)", note: "mm · 正向右" },
  { axis: "Y", color: "var(--pass)", note: "mm · 正向后（远离操作者）" },
  { axis: "Z", color: "var(--running)", note: "mm · 正向上（抬刀）" },
  { axis: "A", color: "var(--accent)", note: "deg · 旋转轴" },
  { axis: "B", color: "var(--warning)", note: "deg · 旋转轴 · 仅显示" },
] as const;
const axisRows = computed(() =>
  AXIS_META.map((meta, index) => ({
    ...meta,
    mpos: Number(status.value?.mpos?.[index] ?? 0),
    wpos: Number(status.value?.wpos?.[index] ?? 0),
  })),
);
/** 连接方式行右侧说明：随分段选择切换 */
const transportHint = computed(() => {
  if (transport.value === "usb") return "USB 直连（VID 303A / PID 4002，WinUSB）：插上即可，不需要 COM 口";
  if (transport.value === "serial") return "串口 COM 口：自动识别 MakeraZ1，也可手动指定";
  return "WiFi / TCP：按设备 IP + 端口连接，扫描自动填充";
});
/** 运动与复位快捷指令：行卡徽标 glyph + 语义色 */
const QUICK_META: Record<string, { glyph: string; color: string }> = {
  home: { glyph: "⌂", color: "var(--primary)" },
  unlock: { glyph: "⚿", color: "var(--warning)" },
  hold: { glyph: "‖", color: "var(--warning)" },
  resume_hold: { glyph: "▶", color: "var(--pass)" },
  suspend: { glyph: "‖", color: "var(--warning)" },
  resume: { glyph: "▶", color: "var(--pass)" },
  abort: { glyph: "■", color: "var(--fail)" },
};
/** 指令分组徽标：与导航 glyph 同一套符号语言 */
function groupGlyph(title: string): string {
  if (title.includes("状态")) return "▤";
  if (title.includes("加工")) return "▶";
  if (title.includes("运动")) return "✛";
  if (title.includes("主轴") || title.includes("激光")) return "⚡";
  if (title.includes("文件")) return "▣";
  return "⌘";
}
const activeTab = ref(manualOpGroups[0].title);
const filter = ref("");
const logCollapsed = ref(false);
const execLog = ref("");
/** 摄像头实时画面卡片：打开即连设备摄像头通道（WiFi），与串口/TCP 控制连接互不影响 */
const cameraOpen = ref(false);
const results = reactive<Record<string, { text: string; kind: string }>>({});
const paramValues = reactive<Record<string, Record<string, any>>>({});

function axisNumber(value: unknown): string {
  return Number(value ?? 0).toFixed(3);
}

function onOff(value: unknown): string {
  return value ? "开" : "关";
}

// ---------- 连接/断开的页面级反馈：执行日志 + toast（连接逻辑在共享仓库里） ----------

async function onConnect() {
  if (await connect()) {
    appendLog(`连接 ${connectionLabel.value}`, "ok");
    toast(`已连接 ${connectionLabel.value}`, "success");
  } else if (connError.value) {
    appendLog(`连接失败\n→ ${connError.value.replace(/^连接失败：/, "")}`, "error");
    toast(connError.value, "error");
  }
}

async function onConnectSimulator() {
  if (await connectSimulator()) {
    appendLog("连接 内置仿真", "ok");
    toast("已连接 内置仿真", "success");
  } else if (connError.value) {
    appendLog(`内置仿真 连接失败\n→ ${connError.value.replace(/^连接失败：/, "")}`, "error");
    toast(connError.value, "error");
  }
}

async function onDisconnect() {
  const label = connectionLabel.value;
  try {
    await disconnect();
    appendLog(`断开 ${label}`, "ok");
    toast("已断开连接", "success");
  } catch (error) {
    toast((error as Error).message, "error");
  }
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

/** 执行一条手动指令：结果回显在指令行下方并写入执行日志，toast 即时反馈，随后刷新状态与诊断面板。返回是否成功。 */
async function execute(op: string, params?: Record<string, any>): Promise<boolean> {
  if (!connected.value) {
    toast("设备未连接：请先选择连接方式（串口 / USB / WiFi）并连接", "error");
    return false;
  }
  const label = carveraOperations[op] || op;
  const finalParams = params ?? collectParams(op);
  results[op] = { text: "执行中…", kind: "pending" };
  const outcome = await executeOp(op, finalParams);
  if (outcome.ok) {
    const text = (resultFormatters[op] || formatResult)(outcome.result);
    results[op] = { text, kind: "ok" };
    appendLog(`${label} ${formatParams(finalParams)}\n→ ${text}`, "ok");
    toast(`${label} → ${text.length > 60 ? `${text.slice(0, 60)}…` : text}`, "success");
    return true;
  }
  const message = outcome.message || "未知错误";
  const disconnected = message.startsWith("连接已断开");
  const busyHint = !disconnected && /^(设备正在归零|设备忙)/.test(message);
  results[op] = { text: disconnected ? "连接已断开" : busyHint ? message : `失败：${message}`, kind: busyHint ? "pending" : "error" };
  appendLog(`${label} ${formatParams(finalParams)}\n→ ${disconnected ? "连接已断开，指令未执行" : busyHint ? message : `失败：${message}`}`, "error");
  toast(disconnected ? message : busyHint ? message : `${label} 失败：${message}`, disconnected || !busyHint ? "error" : "");
  return false;
}

// ---------- 下发指令：文本自动组帧 / HEX 原始帧 ----------

type SendMode = "text" | "hex";
const sendMode = ref<SendMode>("text");
const sendText = ref("");
const sendHex = ref("");
const sendInput = computed(() => (sendMode.value === "text" ? sendText.value : sendHex.value));
const sendBusy = ref(false);
const sendResult = ref<{ kind: "pending" | "ok" | "error"; text: string } | null>(null);
/** 帧预览：模式/输入变化后 300ms 调后端解析（只解析、不需要连接） */
const sendPreview = reactive<{ kind: "" | "ok" | "error"; text: string; detail: any }>({ kind: "", text: "", detail: null });
let sendPreviewTimer = 0;

function clearSendPreview() {
  sendPreview.kind = "";
  sendPreview.text = "";
  sendPreview.detail = null;
}

async function loadSendPreview() {
  const data = sendInput.value.trim();
  if (!data) {
    clearSendPreview();
    return;
  }
  try {
    const info = await api<any>(`${CONNECT_API}/frame`, { method: "POST", body: { mode: sendMode.value, data } });
    sendPreview.kind = "ok";
    sendPreview.detail = info;
    sendPreview.text = sendMode.value === "text"
      ? `将下发 ${info.length} 字节：${info.type_name}，按固件收包格式组帧`
      : `帧解析通过：${info.type_name}，负载 ${info.payload_text || info.payload_hex || "（空）"}`;
  } catch (error) {
    sendPreview.kind = "error";
    sendPreview.detail = null;
    sendPreview.text = (error as Error).message;
  }
}

watch([sendMode, sendInput], () => {
  clearTimeout(sendPreviewTimer);
  sendPreviewTimer = window.setTimeout(loadSendPreview, 300);
});

/** raw_frame 的结构化应答 → 多行文本；文本指令的 ? 查询沿用状态摘要，其余用 formatResult。 */
function formatSendResult(result: any): string {
  if (result && typeof result === "object" && typeof result.state === "string") {
    return formatStatusSummary(result);
  }
  if (result && typeof result === "object" && result.sent) {
    const hex = (value: unknown) => `0x${Number(value).toString(16).toUpperCase().padStart(2, "0")}`;
    const lines = [`已下发 ${hex(result.sent.type)} ${result.sent.type_name}（${result.sent.frame_hex}）`];
    const received = Array.isArray(result.received) ? result.received : [];
    if (!received.length) lines.push(`在 ${result.timeout_ms ?? "?"} ms 内没有收到应答`);
    received.forEach((frame: any) => {
      lines.push(`← ${hex(frame.type)} ${frame.type_name}：${frame.text || frame.payload_hex || "（空负载）"}`);
    });
    if (result.note) lines.push(String(result.note));
    return lines.join("\n");
  }
  return formatResult(result);
}

async function sendCommand() {
  const data = sendInput.value.trim();
  if (!connected.value) {
    toast("设备未连接：请先选择连接方式（串口 / USB / WiFi）并连接", "error");
    return;
  }
  if (!data) {
    toast("请先输入指令或帧数据", "error");
    return;
  }
  sendBusy.value = true;
  sendResult.value = { kind: "pending", text: "下发中…" };
  const operation = sendMode.value === "text" ? "raw" : "raw_frame";
  const params = sendMode.value === "text" ? { command: data } : { frame: data, timeout_ms: 2000 };
  try {
    const res = await api<{ result: any }>(`${CONNECT_API}/execute`, { method: "POST", body: { operation, params } });
    const text = formatSendResult(res.result);
    sendResult.value = { kind: "ok", text };
    appendLog(`下发指令（${sendMode.value === "text" ? "文本" : "HEX 帧"}） ${data.length > 120 ? `${data.slice(0, 120)}…` : data}\n→ ${text}`, "ok");
    if (sendMode.value === "text") refreshStatus();
  } catch (error) {
    if (isNotConnected(error)) {
      sendResult.value = { kind: "error", text: "连接已断开" };
      markDisconnected();
      toast("连接已断开，指令未下发", "error");
      return;
    }
    const message = (error as Error).message;
    sendResult.value = { kind: "error", text: `失败：${message}` };
    appendLog(`下发指令失败：${message}`, "error");
    toast(`下发失败：${message}`, "error");
  } finally {
    sendBusy.value = false;
  }
}

function clearSendInput() {
  if (sendMode.value === "text") sendText.value = "";
  else sendHex.value = "";
  sendResult.value = null;
  clearSendPreview();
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
  if (status.halt_reason) parts.push(`停机原因 ${haltReasonText(status.halt_reason)}`);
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

onMounted(() => {
  // 连接参数/串口列表/恢复连接/2 秒轮询/离开释放都在共享仓库里（幂等），两个页面共用
  void bootstrap();
});
onUnmounted(() => {
  window.clearTimeout(sendPreviewTimer);
});
</script>

<template>
  <div>
    <div class="manual-grid">
      <article class="card span2 manual-connect-card">
          <div class="card-header">
            <div><span class="eyebrow">CONNECTION</span><h2>设备连接</h2></div>
            <span class="badge" :class="connBadge.className">{{ connBadge.text }}</span>
            <span class="sp" />
            <button class="btn btn-ghost btn-small" :disabled="!connected" @click="refreshAll">刷新状态</button>
            <button class="btn btn-danger btn-small manual-estop" :disabled="!connected" @click="execute('estop', {})">急停</button>
          </div>

          <div class="manual-connect">
            <template v-if="!connected">
              <div class="dro-row">
                <span class="dro-ax" style="color: var(--accent); border-color: var(--accent)">产</span>
                <span class="dro-cell grow"><i>产品型号</i>
                  <select v-model="selectedProduct" class="dro-ctl" :disabled="connecting" aria-label="连接的产品型号" @change="saveSettings">
                    <option value="">未指定产品</option>
                    <option v-if="selectedProduct && !productOptions.includes(selectedProduct)" :value="selectedProduct">
                      {{ selectedProduct }}（不在产品主数据里）
                    </option>
                    <option v-for="model in productOptions" :key="model" :value="model">{{ model }}</option>
                  </select>
                </span>
                <span class="dro-sub">按产品索引：选了产品，连接后页面会显示该产品型号</span>
              </div>
              <div class="dro-row">
                <span class="dro-ax" style="color: var(--primary); border-color: var(--primary)">接</span>
                <span class="dro-cell grow"><i>连接方式</i>
                  <span class="jog-seg" role="tablist" aria-label="连接方式">
                    <button
                      v-for="[value, label] in transports"
                      :key="value"
                      type="button"
                      role="tab"
                      :class="{ on: transport === value }"
                      :aria-selected="transport === value"
                      :disabled="connecting"
                      @click="transport = value"
                    >{{ label }}</button>
                  </span>
                </span>
                <span class="dro-sub">{{ transportHint }}</span>
              </div>

              <template v-if="transport === 'serial'">
                <div class="dro-row">
                  <span class="dro-ax" style="color: var(--running); border-color: var(--running)">口</span>
                  <span class="dro-cell grow"><i>串口</i>
                    <span class="dro-pick">
                      <select v-model="selectedPort" class="dro-ctl" :disabled="connecting">
                        <option value="">自动识别 MakeraZ1{{ detectedPort ? `（${detectedPort}）` : "" }}</option>
                        <option v-if="portMissing" :value="selectedPort">{{ selectedPort }}（本次未检测到）</option>
                        <option v-for="item in ports" :key="item.device" :value="item.device">{{ portLabel(item) }}{{ item.device === detectedPort ? "（MakeraZ1）" : "" }}</option>
                      </select>
                      <button type="button" class="btn btn-small btn-secondary" :disabled="portsLoading || connecting" @click="loadPorts">刷新</button>
                    </span>
                  </span>
                  <span class="dro-sub">
                    <template v-if="detectedPort">已识别 MakeraZ1：{{ detectedPort }}（选「自动识别」即可，换 USB 口也不用改）</template>
                    <template v-else-if="usbDevices.length">检测到 {{ usbDevices.map((item) => item.name).join("、") }}，但它不是串口（WinUSB/厂商自定义）——请切「USB」直连，或在设备管理器「端口 (COM 和 LPT)」下确认 COM 口</template>
                    <template v-else>未识别到 MakeraZ1：确认 USB 已插好（可切「USB」直连），或手动选择串口</template>
                  </span>
                </div>
                <div class="dro-row">
                  <span class="dro-ax" style="color: var(--pass); border-color: var(--pass)">波</span>
                  <span class="dro-cell grow"><i>波特率</i>
                    <select v-model.number="baudrate" class="dro-ctl" :disabled="connecting">
                      <option v-for="rate in baudrates" :key="rate" :value="rate">{{ rate }}</option>
                    </select>
                  </span>
                  <span class="dro-sub">MakeraZ1 默认 115200</span>
                </div>
              </template>

              <div v-else-if="transport === 'tcp'" class="dro-row">
                <span class="dro-ax" style="color: var(--running); border-color: var(--running)">网</span>
                <span class="dro-cell grow"><i>设备 IP / TCP 端口</i>
                  <span class="dro-pick">
                    <input v-model="wifiHost" class="dro-ctl" list="carvera-wifi-devices" placeholder="扫描选择或直接填写" spellcheck="false" :disabled="connecting">
                    <input v-model.number="wifiPort" class="dro-ctl port" type="number" min="1" max="65535" :disabled="connecting" aria-label="TCP 端口">
                    <button type="button" class="btn btn-small btn-secondary" :disabled="scanning || connecting" @click="scanDevices">{{ scanning ? "扫描中…" : "扫描" }}</button>
                  </span>
                </span>
                <span class="dro-sub">WiFi 通道：扫描局域网内的 Makera 设备后自动填充 IP</span>
                <datalist id="carvera-wifi-devices">
                  <option v-for="device in devices" :key="device.ip" :value="device.ip">{{ device.name }}{{ device.busy ? "（忙）" : "" }}</option>
                </datalist>
              </div>

              <div v-if="connError" class="dro-row tint-fail">
                <span class="dro-ax" style="color: var(--fail); border-color: var(--fail)">⚠</span>
                <span class="dro-sub wide">{{ connError }}</span>
              </div>
              <div v-if="scanMessage" class="dro-row tint-run">
                <span class="dro-ax" style="color: var(--running); border-color: var(--running)">⌁</span>
                <span class="dro-sub wide">{{ scanMessage }}</span>
              </div>
              <div v-if="portsMessage && transport === 'serial'" class="dro-row tint-run">
                <span class="dro-ax" style="color: var(--running); border-color: var(--running)">⌁</span>
                <span class="dro-sub wide">{{ portsMessage }}</span>
              </div>

              <div class="dro-row">
                <span class="dro-ax" style="color: var(--pass); border-color: var(--pass)">▶</span>
                <span class="dro-sub">连接整机的 MakeraZ1 接口后下发指令；无设备时可用内置仿真验证流程</span>
                <span class="dro-acts">
                  <button type="button" class="btn btn-primary btn-small" :disabled="!canConnect" @click="onConnect">{{ connecting ? "连接中…" : "连接" }}</button>
                  <button type="button" class="btn btn-secondary btn-small" :disabled="connecting" @click="onConnectSimulator">内置仿真</button>
                </span>
              </div>
            </template>

            <template v-else>
              <div class="dro-row">
                <span class="dro-ax" style="color: var(--pass); border-color: var(--pass)">✓</span>
                <span class="dro-cell grow"><i>当前连接</i><b class="dro-val link-val">{{ connectionLabel }}<template v-if="displayModel"> · {{ displayModel }}</template></b></span>
                <span class="dro-sub">{{ connection.connected_at ? `连接于 ${formatTime(connection.connected_at)} · 断开或离开本页后释放` : "断开或离开本页后释放连接" }}</span>
                <span class="dro-acts">
                  <button type="button" class="btn btn-secondary btn-small" @click="onDisconnect">断开</button>
                </span>
              </div>
            </template>
          </div>
      </article>

      <!-- 点动控制：右手定则说明 + XY 方向盘（中心俯视刀位）+ Z 升降柱 + 四轴 DRO -->
      <article class="card span2 manual-jog-card">
        <div class="card-header jog-head">
          <div><span class="eyebrow">JOG</span><h2>点动控制 · 右手定则</h2></div>
          <span class="jog-head-sub">{{ jogFrame === "table" ? "箭头 = 工作台实际移动方向" : "箭头 = 刀具相对工件方向" }}</span>
          <span class="jog-head-sp" />
          <div class="jog-seg" role="group" aria-label="点动方向基准">
            <button type="button" :class="{ on: jogFrame === 'table' }" title="箭头按工作台实际移动标定（工作台移动机型）" @click="setJogFrame('table')">工作台</button>
            <button type="button" :class="{ on: jogFrame === 'tool' }" title="箭头按刀具相对工件方向标定（ISO 841）" @click="setJogFrame('tool')">刀具</button>
          </div>
          <span class="jog-step-label">步距</span>
          <div class="jog-seg" role="group" aria-label="点动步距">
            <button
              v-for="s in JOG_STEPS"
              :key="s"
              type="button"
              :class="{ on: jogDistance === s }"
              :disabled="!connected"
              @click="jogDistance = s"
            >{{ s }} mm</button>
          </div>
        </div>
        <div class="jog-wrap">
          <div class="jog-controls">
          <div class="jog-rule">
            <svg width="176" height="132" viewBox="0 0 176 132" aria-hidden="true">
              <!-- 俯视 XY：从 Z+ 往下看，X+ 右、Y+ 上（远离操作者），Z+ 指出纸面 -->
              <text x="14" y="24" fill="var(--text-2)" font-size="9" font-weight="700">俯视 XY</text>
              <rect x="14" y="32" width="64" height="64" rx="4" fill="none" stroke="var(--border)" />
              <line x1="46" y1="34" x2="46" y2="94" stroke="var(--border)" stroke-dasharray="2 3" />
              <line x1="16" y1="64" x2="76" y2="64" stroke="var(--border)" stroke-dasharray="2 3" />
              <line x1="14" y1="96" x2="68" y2="96" stroke="var(--fail)" stroke-width="1.6" />
              <polygon points="76,96 67,92.5 67,99.5" fill="var(--fail)" />
              <text x="58" y="90" fill="var(--fail)" font-size="8.5" font-weight="700">X+</text>
              <line x1="14" y1="96" x2="14" y2="42" stroke="var(--pass)" stroke-width="1.6" />
              <polygon points="14,34 10.5,43 17.5,43" fill="var(--pass)" />
              <text x="18" y="42" fill="var(--pass)" font-size="8.5" font-weight="700">Y+</text>
              <circle cx="14" cy="96" r="2.2" fill="var(--text-3)" />
              <text x="46" y="106" fill="var(--text-4)" font-size="7" text-anchor="middle">操作者</text>
              <!-- 正视 XZ：从操作者往机床看，X+ 右、Z+ 上，Y+ 指入纸面 -->
              <text x="104" y="24" fill="var(--text-2)" font-size="9" font-weight="700">正视 XZ</text>
              <rect x="104" y="32" width="64" height="64" rx="4" fill="none" stroke="var(--border)" />
              <line x1="136" y1="34" x2="136" y2="94" stroke="var(--border)" stroke-dasharray="2 3" />
              <line x1="106" y1="64" x2="166" y2="64" stroke="var(--border)" stroke-dasharray="2 3" />
              <line x1="104" y1="96" x2="158" y2="96" stroke="var(--fail)" stroke-width="1.6" />
              <polygon points="166,96 157,92.5 157,99.5" fill="var(--fail)" />
              <text x="148" y="90" fill="var(--fail)" font-size="8.5" font-weight="700">X+</text>
              <line x1="104" y1="96" x2="104" y2="42" stroke="var(--running)" stroke-width="1.6" />
              <polygon points="104,34 100.5,43 107.5,43" fill="var(--running)" />
              <text x="108" y="42" fill="var(--running)" font-size="8.5" font-weight="700">Z+</text>
              <circle cx="104" cy="96" r="2.2" fill="var(--text-3)" />
              <text x="136" y="106" fill="var(--text-4)" font-size="7" text-anchor="middle">操作者</text>
              <!-- 垂直纸面轴的图例：⊙ 指出纸面 / ⊗ 指入纸面 -->
              <circle cx="18" cy="118" r="4.5" fill="none" stroke="var(--running)" stroke-width="1.4" />
              <circle cx="18" cy="118" r="1.6" fill="var(--running)" />
              <text x="26" y="121" fill="var(--running)" font-size="7.5">Z+ 出纸面·抬刀</text>
              <circle cx="100" cy="118" r="4.5" fill="none" stroke="var(--pass)" stroke-width="1.4" />
              <line x1="97" y1="115" x2="103" y2="121" stroke="var(--pass)" stroke-width="1.2" />
              <line x1="103" y1="115" x2="97" y2="121" stroke="var(--pass)" stroke-width="1.2" />
              <text x="108" y="121" fill="var(--pass)" font-size="7.5">Y+ 入纸面·远离</text>
            </svg>
            <p class="jog-rule-text">右手直角坐标系（ISO 841）：拇指 X · 食指 Y · 中指 Z，两两垂直。<br>X+ 向右；Y+ 远离操作者（机床内侧＝「后」）；Z+ 抬刀离开工件。正向＝增大刀具与工件的距离。示意图与俯视图恒为刀具系。</p>
          </div>

          <div class="jog-pad">
            <span />
            <button type="button" class="jog-btn" :class="{ busy: jogBusy === padKey(padUp) }" :disabled="!connected || jogBusy !== null" :title="`${padLabel(padUp)} · ${padEffect('后')}`" @click="jog(padUp.axis, padUp.sign)">
              <b style="color: var(--pass)">↑</b><span>{{ padLabel(padUp) }} 后</span><small>{{ padEffect("后") }}</small>
            </button>
            <span />
            <button type="button" class="jog-btn" :class="{ busy: jogBusy === padKey(padLeft) }" :disabled="!connected || jogBusy !== null" :title="`${padLabel(padLeft)} · ${padEffect('左')}`" @click="jog(padLeft.axis, padLeft.sign)">
              <b style="color: var(--fail)">←</b><span>{{ padLabel(padLeft) }} 左</span><small>{{ padEffect("左") }}</small>
            </button>
            <div class="jog-top" :title="`俯视 XY · 刀具相对工件位置 · 原点在左下，X+ 右、Y+ 上${jogFrame === 'table' ? '（与工作台移动反向）' : ''} · 亮点为当前刀位（按标称行程示意映射）`">
              <svg width="36" height="36" viewBox="0 0 72 72" aria-hidden="true">
                <rect x="3" y="3" width="66" height="66" rx="6" fill="none" stroke="var(--border)" />
                <line x1="36" y1="6" x2="36" y2="66" stroke="var(--border)" stroke-dasharray="2 3" />
                <line x1="6" y1="36" x2="66" y2="36" stroke="var(--border)" stroke-dasharray="2 3" />
                <line x1="8" y1="64" x2="59" y2="64" stroke="var(--fail)" stroke-width="1.4" />
                <polygon points="64,64 56,61 56,67" fill="var(--fail)" />
                <text x="48" y="60" fill="var(--fail)" font-size="8" font-weight="700">X+</text>
                <line x1="8" y1="64" x2="8" y2="13" stroke="var(--pass)" stroke-width="1.4" />
                <polygon points="8,8 5,16 11,16" fill="var(--pass)" />
                <text x="12" y="14" fill="var(--pass)" font-size="8" font-weight="700">Y+</text>
                <circle cx="8" cy="64" r="2" fill="var(--text-3)" />
                <circle :cx="topDotX" :cy="topDotY" r="4.5" fill="var(--primary)" opacity=".25" />
                <circle :cx="topDotX" :cy="topDotY" r="2.6" fill="var(--primary)" />
              </svg>
              <small>{{ jogFrame === "table" ? "俯视 · 刀具相对" : "俯视 · 下为操作者" }}</small>
            </div>
            <button type="button" class="jog-btn" :class="{ busy: jogBusy === padKey(padRight) }" :disabled="!connected || jogBusy !== null" :title="`${padLabel(padRight)} · ${padEffect('右')}`" @click="jog(padRight.axis, padRight.sign)">
              <b style="color: var(--fail)">→</b><span>{{ padLabel(padRight) }} 右</span><small>{{ padEffect("右") }}</small>
            </button>
            <span />
            <button type="button" class="jog-btn" :class="{ busy: jogBusy === padKey(padDown) }" :disabled="!connected || jogBusy !== null" :title="`${padLabel(padDown)} · ${padEffect('前')}`" @click="jog(padDown.axis, padDown.sign)">
              <b style="color: var(--pass)">↓</b><span>{{ padLabel(padDown) }} 前</span><small>{{ padEffect("前") }}</small>
            </button>
            <span />
          </div>

          <div class="jog-z">
            <button type="button" class="jog-btn" :class="{ busy: jogBusy === 'Z+' }" :disabled="!connected || jogBusy !== null" title="Z+ · 抬刀离开工件（右手定则）" @click="jog('Z', 1)">
              <b style="color: var(--running)">↑</b><span>Z+ 上</span><small>抬刀离开工件</small>
            </button>
            <div class="jog-zbar" title="Z 行程 -80 ~ 0 mm · 亮点为当前高度（示意映射）">
              <svg width="14" height="30" viewBox="0 0 16 38" aria-hidden="true">
                <line x1="8" y1="4" x2="8" y2="34" stroke="var(--border-strong)" stroke-width="2" />
                <circle cx="8" :cy="zBarY" r="3.2" fill="var(--running)" />
              </svg>
            </div>
            <button type="button" class="jog-btn" :class="{ busy: jogBusy === 'Z-' }" :disabled="!connected || jogBusy !== null" title="Z− · 趋近工件（右手定则）" @click="jog('Z', -1)">
              <b style="color: var(--running)">↓</b><span>Z− 下</span><small>趋近工件</small>
            </button>
          </div>

          <!-- 等距小 CNC 模型：随点动实时运动，刀尖轴矢量 + 投影虚线动态展示坐标系 -->
          <CncModel class="jog-model" :x="mposX" :y="mposY" :z="mposZ" :a="mposA" :busy="jogBusy" :frame="jogFrame" />
          </div>

          <!-- 机器坐标：点动盘下方一排五轴紧凑卡，机械/工作双坐标 -->
          <div class="jog-dro">
            <div v-for="row in axisRows" :key="row.axis" class="dro-tile">
              <div class="tile-head">
                <span class="dro-ax" :style="{ color: row.color, borderColor: row.color }">{{ row.axis }}</span>
                <span class="tile-note">{{ row.note }}</span>
                <span v-if="row.axis === 'A'" class="dro-jog">
                  <button type="button" :class="{ busy: jogBusy === 'A-' }" :disabled="!connected || jogBusy !== null" title="A 负向点动" @click="jog('A', -1)">−</button>
                  <button type="button" :class="{ busy: jogBusy === 'A+' }" :disabled="!connected || jogBusy !== null" title="A 正向点动" @click="jog('A', 1)">＋</button>
                </span>
              </div>
              <span class="dro-cell tile-cell"><i>机械</i><b class="mono dro-val">{{ axisNumber(row.mpos) }}</b></span>
              <span class="dro-cell work tile-cell"><i>工作</i><b class="mono dro-val">{{ axisNumber(row.wpos) }}</b></span>
            </div>
            <p class="jog-note">机械 / 工作坐标 mm（A/B 为 deg）· 右手笛卡尔系（刀具相对工件）：X+ 右 / Y+ 后（远离操作者）/ Z+ 上（抬刀），随状态轮询刷新；俯视图与 Z 标尺按标称行程（X 240 · Y 180 · Z 80）示意映射，超限由设备软限位保护。<template v-if="jogFrame === 'table'"><br>当前为工作台基准：箭头＝工作台实际移动，固件 X/Y 与工作台反向（故 X+/Y+ 键位于左/前）；DRO 与俯视图仍显示刀具相对坐标。</template></p>
          </div>
        </div>
      </article>

      <!-- 机器状态卡：状态 / 加工进度 / 刀具·主轴·进给·激光·探针 / 原始 JSON（与设备诊断标签同一组件，共享连接） -->
      <MachineStatusCard class="span2" />

      <div class="manual-aux span2">
        <article class="card manual-motion-card">
          <div class="card-header">
            <div><span class="eyebrow">MOTION</span><h2>运动与复位</h2></div>
          </div>
          <div class="manual-quick">
            <div v-for="[op, label] in quickOps" :key="op" class="dro-row">
              <span class="dro-ax" :style="{ color: QUICK_META[op].color, borderColor: QUICK_META[op].color }">{{ QUICK_META[op].glyph }}</span>
              <span class="dro-cell grow left"><i>快捷指令</i><b class="dro-val cmd-val">{{ label }}</b></span>
              <span class="dro-acts">
                <button type="button" class="btn btn-small btn-secondary" :disabled="!connected" @click="execute(op, {})">执行</button>
              </span>
            </div>
          </div>
          <p class="manual-motion-hint">归零后机床坐标回到 (0, 0, 0)；Hold 暂停进给但保持使能，「停止加工」会解除使能，恢复前请先确认刀具位置。</p>
        </article>

        <article class="card manual-camera-card">
          <div class="card-header">
            <div><span class="eyebrow">CAMERA</span><h2>摄像头实时画面</h2></div>
            <button type="button" class="btn btn-small" :class="cameraOpen ? 'btn-secondary' : 'btn-primary'" @click="cameraOpen = !cameraOpen">
              {{ cameraOpen ? "关闭画面" : "打开画面" }}
            </button>
          </div>
          <div class="manual-camera-fields">
            <div class="dro-row">
              <span class="dro-ax" style="color: var(--running); border-color: var(--running)">网</span>
              <span class="dro-cell grow"><i>设备 IP</i>
                <span class="dro-pick">
                  <input v-model="wifiHost" class="dro-ctl" list="camera-wifi-devices" placeholder="扫描选择或直接填写" spellcheck="false">
                  <button type="button" class="btn btn-small btn-secondary" :disabled="scanning" @click="scanDevices">{{ scanning ? "扫描中…" : "扫描" }}</button>
                </span>
              </span>
              <span class="dro-sub">与连接表单共用 IP，扫描结果同样填充</span>
            </div>
            <div v-if="cameraOpen" class="dro-row block">
              <CameraLiveView :host="wifiHost" />
            </div>
          </div>
          <datalist id="camera-wifi-devices">
            <option v-for="device in devices" :key="device.ip" :value="device.ip">{{ device.name }}{{ device.busy ? "（忙）" : "" }}</option>
          </datalist>
          <p class="manual-camera-hint">摄像头画面走设备 WiFi 通道（ws://IP:82），与串口/TCP 控制连接互不影响。</p>
        </article>
      </div>

      <article class="card span2 manual-command-card">
          <div class="card-header">
            <div><span class="eyebrow">COMMANDS</span><h2>指令操作</h2></div>
            <input v-model="filter" class="manual-filter input" placeholder="搜索指令：主轴 / spindle …" spellcheck="false">
          </div>
          <p v-if="!connected" class="manual-lock-note">未连接设备：指令不可执行，请先在左侧连接。</p>

          <div class="manual-send dro-block">
            <div class="send-head">
              <span class="dro-ax" style="color: var(--accent); border-color: var(--accent)">帧</span>
              <span class="dro-cell grow left"><i>下发指令</i><b class="dro-val cmd-val">文本自动组帧 / HEX 帧解析</b></span>
              <span class="jog-seg" role="group" aria-label="下发格式">
                <button type="button" :class="{ on: sendMode === 'text' }" @click="sendMode = 'text'">文本指令</button>
                <button type="button" :class="{ on: sendMode === 'hex' }" @click="sendMode = 'hex'">HEX 帧</button>
              </span>
              <button v-if="sendInput" type="button" class="btn btn-ghost btn-small" @click="clearSendInput">清空</button>
            </div>
            <textarea
              v-if="sendMode === 'text'"
              v-model="sendText"
              class="manual-send-input"
              rows="2"
              placeholder="输入指令：? / M3 S1000 / config-get sd —— 按固件收包格式自动组帧"
              spellcheck="false"
            />
            <textarea
              v-else
              v-model="sendHex"
              class="manual-send-input mono"
              rows="3"
              placeholder="粘贴完整帧 HEX，如：86 68 00 0B A2 4D 33 20 53 31 30 30 30 66 C0 55 AA"
              spellcheck="false"
            />
            <div v-if="sendPreview.kind" class="manual-send-preview" :class="sendPreview.kind">
              <strong>{{ sendPreview.text }}</strong>
              <code v-if="sendPreview.detail" class="manual-send-frame">{{ sendPreview.detail.frame_hex }}</code>
              <small v-if="sendMode === 'hex' && sendPreview.detail">
                负载文本：{{ sendPreview.detail.payload_text || "（无）" }} · 负载 HEX：{{ sendPreview.detail.payload_hex || "（无）" }}
              </small>
            </div>
            <div class="manual-send-actions">
              <button class="btn btn-small btn-primary" :disabled="!connected || sendBusy || !sendInput.trim()" @click="sendCommand">
                {{ sendBusy ? "下发中…" : "下发" }}
              </button>
              <small v-if="!connected">未连接：预览仍可用，下发需先连接设备</small>
              <small class="send-frame-note">收包格式：0x8668 + 长度 + 报文类型 + 数据 + CRC16 + 帧尾</small>
            </div>
            <pre v-if="sendResult" class="manual-send-result" :class="sendResult.kind">{{ sendResult.text }}</pre>
          </div>

          <div class="manual-tabs jog-seg wrap" role="tablist" aria-label="指令分类">
            <button
              v-for="group in manualOpGroups"
              :key="group.title"
              type="button"
              role="tab"
              :class="{ on: !filter.trim() && group.title === activeTab }"
              :aria-selected="!filter.trim() && group.title === activeTab"
              @click="activeTab = group.title; filter = ''"
            ><span class="ic">{{ groupGlyph(group.title) }}</span>{{ group.title }}<small>{{ group.ops.length }}</small></button>
          </div>
          <div class="manual-commands" :class="{ locked: !connected }">
            <section v-for="group in groups" :key="group.title" class="manual-group">
              <h3><span class="ic">{{ groupGlyph(group.title) }}</span>{{ group.title }}</h3>
              <div v-for="op in group.ops" :key="op" class="dro-row cmd-row">
                <span class="dro-ax" style="color: var(--primary); border-color: var(--primary)">{{ groupGlyph(group.title) }}</span>
                <span class="dro-cell grow left cmd-label" :title="op"><i>指令</i><b class="dro-val cmd-val">{{ carveraOperations[op] || op }}</b></span>
                <span class="manual-command-fields">
                  <label v-for="spec in carveraParamSpecs[op] || []" :key="spec.key">
                    {{ spec.label }}
                    <select v-if="spec.options" :value="paramValue(op, spec)" :disabled="!connected" @change="onParamInput(op, spec, $event)">
                      <option v-for="option in spec.options" :key="option.value" :value="option.value">{{ option.label }}</option>
                    </select>
                    <select v-else-if="spec.bool" :value="paramValue(op, spec)" :disabled="!connected" @change="onParamInput(op, spec, $event)">
                      <option value="true">是</option><option value="false">否</option>
                    </select>
                    <span v-else-if="spec.localPicker" class="local-pick-wrap">
                      <input :type="spec.number ? 'number' : 'text'" step="any" :value="paramValue(op, spec)" :disabled="!connected" @input="onParamInput(op, spec, $event)">
                      <button type="button" class="btn btn-small btn-secondary local-pick-btn" :disabled="!connected" @click="openPicker(op, spec)">浏览…</button>
                    </span>
                    <input
                      v-else
                      :type="spec.number ? 'number' : 'text'"
                      step="any"
                      :list="spec.picker ? 'carvera-file-options' : undefined"
                      :value="paramValue(op, spec)"
                      :disabled="!connected"
                      @focus="connected && spec.picker && loadCarveraFileOptions(spec.picker, paramValue(op, spec))"
                      @input="onParamInput(op, spec, $event)"
                    >
                  </label>
                </span>
                <span class="dro-acts">
                  <button class="btn btn-small btn-secondary" :disabled="!connected" @click="execute(op)">执行</button>
                </span>
                <div v-if="results[op]" class="manual-command-result" :class="results[op].kind">{{ results[op].text }}</div>
              </div>
            </section>
            <p v-if="!groups.length" class="empty-row">没有匹配的指令</p>
          </div>
        </article>

        <article class="card span2 manual-log-card">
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
</template>

<style scoped>
/* 两列网格：连接 / 点动 / 指令 / 日志整行通栏，机器状态与（运动复位 + 摄像头）并排 */
.manual-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; align-items: start; }
.manual-grid > * { min-width: 0; }
.span2 { grid-column: 1 / -1; }
.manual-aux { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; min-width: 0; align-items: start; }

/* 统一行卡语言：与坐标 DRO 同形式 —— 徽标 + 标签/值 + 说明 + 右侧动作 */
.manual-connect { display: flex; flex-direction: column; gap: 6px; padding: 12px 18px 16px; }
select.dro-ctl { cursor: pointer; }
.cmd-val { font-size: 12.5px; font-weight: 600; font-family: inherit; overflow-wrap: anywhere; }
.link-val { font-size: 13px; overflow-wrap: anywhere; }
.send-head { display: flex; align-items: center; flex-wrap: wrap; gap: 6px 10px; }
.send-frame-note { margin-left: auto; color: var(--text-4); font-size: 10px; }
.manual-camera-fields { display: flex; flex-direction: column; gap: 6px; padding: 12px 18px 0; }
.manual-camera-hint { margin: 8px 18px 14px; color: var(--text-3); font-size: 11.5px; line-height: 1.6; }
.text-button:disabled { color: var(--text-3); cursor: not-allowed; text-decoration: none; }

/* 未连接：指令面板整体变暗，提示行说明原因 */
.manual-lock-note { margin: 0; padding: 8px 18px; background: var(--pending-soft); color: var(--pending); font-size: 12px; }
/* 下发指令：文本自动组帧 / HEX 帧解析（只解析不需要连接，下发需要已连接） */
.manual-send-input { width: 100%; margin-top: 7px; padding: 7px 9px; border: 1px solid var(--border-strong); border-radius: 6px; background: var(--input-bg); color: var(--text); font-size: 12px; line-height: 1.5; resize: vertical; outline: none; }
.manual-send-input:focus { border-color: var(--primary); }
.manual-send-preview { margin-top: 6px; padding: 6px 8px; border-radius: 6px; font-size: 10.5px; line-height: 1.6; }
.manual-send-preview.ok { color: var(--pass); background: var(--pass-soft); }
.manual-send-preview.error { color: var(--fail); background: var(--fail-soft); }
.manual-send-preview strong { display: block; font-weight: 600; }
.manual-send-frame { display: block; margin-top: 3px; color: var(--text-2); font-size: 10px; word-break: break-all; }
.manual-send-actions { display: flex; align-items: center; flex-wrap: wrap; gap: 8px; margin-top: 7px; }
.manual-send-actions small { color: var(--text-3); font-size: 10px; }
.manual-send-result { margin: 7px 0 0; padding: 6px 8px; border-radius: 6px; font: 10.5px/1.6 var(--mono); white-space: pre-wrap; word-break: break-all; }
.manual-send-result.ok { color: var(--pass); background: var(--pass-soft); }
.manual-send-result.error { color: var(--fail); background: var(--fail-soft); }
.manual-send-result.pending { color: var(--running); background: var(--running-soft); }
.manual-commands.locked { opacity: .6; }

/* 点动控制卡：头部步距分段 + 右手定则说明 / XY 方向盘 / Z 升降柱，坐标五轴卡置于其下 */
.jog-head { flex-wrap: wrap; row-gap: 8px; }
.jog-head-sub { color: var(--text-3); font-size: 11.5px; }
.jog-head-sp { flex: 1; }
.jog-step-label { color: var(--text-3); font-size: 11.5px; }
.jog-seg { display: inline-flex; padding: 2px; background: var(--surface-3); border: 1px solid var(--border); border-radius: 8px; }
.jog-seg button { padding: 3px 10px; border-radius: 6px; color: var(--text-3); font-size: 12px; transition: background .12s, color .12s; }
.jog-seg button.on { background: var(--surface); color: var(--text); font-weight: 700; box-shadow: 0 1px 2px rgba(0, 0, 0, .18); }
.jog-seg button:disabled { opacity: .5; cursor: not-allowed; }
.jog-wrap { padding: 14px 18px 18px; }
.jog-controls { display: flex; gap: 18px; align-items: flex-start; justify-content: space-between; flex-wrap: wrap; }
.jog-model { flex: 1 1 240px; max-width: 340px; min-width: 230px; }
.jog-rule { flex: 0 0 180px; }
.jog-rule-text { margin: 6px 0 0; color: var(--text-3); font-size: 10.5px; line-height: 1.7; }
.jog-pad { display: grid; grid-template-columns: repeat(3, 72px); grid-auto-rows: 48px; gap: 5px; }
.jog-btn { display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 0; border: 1px solid var(--border); border-radius: 8px; background: var(--surface-2); cursor: pointer; padding: 3px 4px; color: var(--text); font-family: inherit; transition: border-color .12s, background .12s, transform .06s; }
.jog-btn b { font-size: 13px; line-height: 1.1; }
.jog-btn span { font-size: 11px; font-weight: 600; }
.jog-btn small { font-size: 8.5px; color: var(--text-3); }
.jog-btn:hover:not(:disabled) { border-color: var(--primary-border); background: var(--primary-soft); }
.jog-btn:active:not(:disabled) { transform: translateY(1px); }
.jog-btn:disabled { opacity: .45; cursor: not-allowed; }
.jog-btn.busy { border-color: var(--primary); background: var(--primary-soft); box-shadow: 0 0 0 1px var(--primary-border); }
.jog-top { display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 0; border: 1px dashed var(--border-strong); border-radius: 8px; background: var(--surface); }
.jog-top small { font-size: 8.5px; color: var(--text-4); }
.jog-z { display: flex; flex-direction: column; gap: 5px; width: 72px; }
.jog-z .jog-btn { height: 48px; flex: none; }
.jog-zbar { height: 32px; flex: none; display: flex; align-items: center; justify-content: center; border: 1px solid var(--border); border-radius: 8px; background: var(--surface); }
/* 机器坐标：点动盘下方一排五轴紧凑卡（窄屏自动折行） */
.jog-dro { display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 6px; margin-top: 12px; }
.dro-tile { display: flex; flex-direction: column; gap: 3px; min-width: 0; padding: 8px 10px; border: 1px solid var(--border); border-radius: 9px; background: var(--surface-2); }
.tile-head { display: flex; align-items: center; gap: 6px; }
.tile-note { flex: 1; min-width: 0; color: var(--text-3); font-size: 10px; line-height: 1.4; overflow-wrap: anywhere; }
.tile-head .dro-jog { margin-left: 0; }
.tile-head .dro-jog button { width: 24px; height: 22px; font-size: 12px; }
.tile-cell { flex-direction: row; align-items: baseline; justify-content: space-between; gap: 6px; min-width: 0; }
.tile-cell .dro-val { font-size: 14px; }
.jog-note { grid-column: 1 / -1; margin: 2px 0 0; color: var(--text-4); font-size: 10.5px; line-height: 1.6; }
.manual-quick { display: flex; flex-direction: column; gap: 6px; padding: 12px 18px 6px; }
.manual-motion-hint { margin: 0; padding: 4px 18px 16px; color: var(--text-3); font-size: 11px; line-height: 1.7; }
.manual-estop { font-weight: 800; letter-spacing: 2px; }

/* 指令面板：分类分段（与点动步距同款）+ 指令行卡（徽标 + 名称 + 参数 + 执行 + 结果） */
.manual-command-card { min-width: 0; }
.manual-filter { max-width: 240px; }
.jog-seg.wrap { display: flex; flex-wrap: wrap; margin: 12px 18px 0; }
.jog-seg button { display: inline-flex; align-items: center; gap: 5px; }
.jog-seg .ic { font-size: 12px; line-height: 1; }
.jog-seg button small { color: var(--text-4); font-size: 10px; }
.jog-seg button.on small { color: var(--text-3); }
.manual-commands { padding: 10px 18px 18px; max-height: 640px; overflow-y: auto; scrollbar-width: thin; scrollbar-color: var(--border-strong) transparent; }
.manual-group h3 { display: flex; align-items: center; gap: 6px; margin: 10px 0 8px; font-size: 12.5px; color: var(--text-2); }
.manual-group h3 .ic { color: var(--primary); }
.cmd-row { align-items: flex-start; }
.cmd-label { flex: 0 1 190px; min-width: 140px; }
.manual-command-fields { flex: 1 1 220px; min-width: 0; display: flex; flex-wrap: wrap; gap: 8px; }
.manual-command-fields label { display: flex; flex-direction: column; gap: 3px; color: var(--text-3); font-size: 10.5px; min-width: min(110px, 100%); flex: 1 1 110px; }
.manual-command-fields input, .manual-command-fields select { padding: 6px 8px; border: 1px solid var(--border-strong); border-radius: 6px; background: var(--input-bg); color: var(--text); font-size: 12px; }
.manual-command-fields input:disabled, .manual-command-fields select:disabled { opacity: .6; cursor: not-allowed; }
.manual-command-result { flex-basis: 100%; margin-top: 2px; padding: 5px 8px; border-radius: 6px; font: 11px/1.5 var(--mono); word-break: break-all; }
.manual-command-result.ok { background: var(--pass-soft); color: var(--pass); }
.manual-command-result.error { background: var(--fail-soft); color: var(--fail); }
.manual-command-result.pending { background: var(--running-soft); color: var(--running); }

/* 执行日志：与行卡同语言的等宽滚动区 */
.manual-log-actions { display: flex; flex-wrap: wrap; gap: 8px 14px; }
.manual-log { margin: 12px 18px 16px; padding: 10px 12px; max-height: 300px; overflow: auto; border: 1px solid var(--border); border-radius: 9px; background: var(--surface-2); font: 11.5px/1.65 var(--mono); color: var(--text-2); white-space: pre-wrap; word-break: break-all; scrollbar-width: thin; scrollbar-color: var(--border-strong) transparent; }
.manual-commands::-webkit-scrollbar, .manual-log::-webkit-scrollbar { width: 8px; height: 8px; }
.manual-commands::-webkit-scrollbar-thumb, .manual-log::-webkit-scrollbar-thumb { background: var(--border-strong); border-radius: 4px; }
.manual-commands::-webkit-scrollbar-thumb:hover, .manual-log::-webkit-scrollbar-thumb:hover { background: var(--primary-border); }
.manual-commands::-webkit-scrollbar-track, .manual-log::-webkit-scrollbar-track { background: transparent; }

/* 窄屏：单栏堆叠；点动盘方向盘按可用宽度伸缩 */
@media (max-width: 1100px) {
  .manual-grid { grid-template-columns: 1fr; }
  .manual-aux { grid-template-columns: 1fr; }
  .jog-dro { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}
@media (max-width: 760px) {
  .cmd-label { flex-basis: 100%; min-width: 0; }
  .dro-cell.grow { flex-basis: 100%; }
  .dro-acts { margin-left: 0; }
  .jog-pad { grid-template-columns: repeat(3, minmax(64px, 1fr)); }
  .jog-rule { flex: 1 1 100%; }
  .jog-model { flex: 1 1 100%; max-width: 420px; }
  .jog-z { width: auto; flex-direction: row; align-items: center; }
  .jog-z .jog-btn { flex: 1; }
  .jog-zbar { width: 40px; height: 16px; }
  .jog-zbar svg { width: 38px; height: 16px; transform: rotate(-90deg); }
  .jog-dro { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .dro-cell { min-width: 70px; }
  .dro-sub { flex-basis: 100%; min-width: 0; order: 6; }
}
@media (max-width: 480px) {
  .jog-dro { grid-template-columns: 1fr; }
}
</style>
