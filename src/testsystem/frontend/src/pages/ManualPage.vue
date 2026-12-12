<script setup lang="ts">
/** 手动控制页：选择串口、USB（MakeraZ1 WinUSB）或 WiFi 连接 Carvera，连接后才能下发点动、主轴、激光等指令；断开或离开页面即释放连接。 */
import { computed, onMounted, onUnmounted, reactive, ref, watch } from "vue";
import { api, ApiError } from "../lib/api";
import { carveraOperations, carveraParamSpecs, manualOpGroups } from "../lib/constants";
import type { CarveraParamSpec } from "../lib/constants";
import { downloadText, fileTimestamp, formatTime, formatUptime } from "../lib/format";
import type { CarveraConnection, CarveraDiscoveredDevice, CarveraSerialPort, ProtocolInfo } from "../lib/types";
import { loadCarveraFileOptions } from "../stores/carveraFiles";
import { openLocalFilePicker } from "../stores/modals";
import { toast } from "../stores/toast";
import CameraLiveView from "../components/CameraLiveView.vue";

/** Carvera 手动控制页：设备连接面板 + 状态轮询 + 点动 + 全部规约指令面板 + 执行日志。 */

const CONNECT_API = "/api/manual/carvera";
/** 上次使用的连接参数记在本机浏览器里，下次进页面直接带出 */
const SETTINGS_KEY = "pilot.manual.carvera.connection";
const baudrates = [9600, 19200, 38400, 57600, 115200, 230400, 250000, 500000, 1000000];

// ---------- 产品索引：连接前选产品，连接后徽标/摘要显示产品型号 ----------
const selectedProduct = ref("");

type Transport = "serial" | "usb" | "tcp";
const transports: [Transport, string][] = [["serial", "串口"], ["usb", "USB"], ["tcp", "WiFi"]];

// ---------- 设备连接 ----------

const transport = ref<Transport>("serial");
const ports = ref<CarveraSerialPort[]>([]);
const portsLoading = ref(false);
const portsMessage = ref("");
const selectedPort = ref("");
/** 自动识别到的 MakeraZ1 串口（为空表示没识别到）：下拉默认选「自动识别」，连接时后端也会再识别一次 */
const detectedPort = ref("");
/** 名字含 Makera 的 USB 设备（不是串口，如整机的 MakeraZ1 (USB)/WinUSB）：用于解释“为什么没有串口” */
const usbDevices = ref<{ name: string; device_id: string; service: string }[]>([]);
const baudrate = ref(115200);
const wifiHost = ref("");
const wifiPort = ref(2222);
const devices = ref<CarveraDiscoveredDevice[]>([]);
const scanning = ref(false);
const scanMessage = ref("");
const connection = ref<CarveraConnection>({ connected: false });
const connecting = ref(false);
const connError = ref("");

const connected = computed(() => connection.value.connected);
/** 记住的串口这次没检测到（设备没插/换了口）：下拉里保留它并标注，不悄悄改选别的口 */
const portMissing = computed(() => Boolean(selectedPort.value) && !ports.value.some((item) => item.device === selectedPort.value));
// 串口留空 = 自动识别 MakeraZ1（后端解析；识别不到会给出带串口列表的报错），所以不再要求必须选具体口
const canConnect = computed(() => !connecting.value
  && (transport.value === "usb" ? true : transport.value === "serial" ? true : Boolean(wifiHost.value.trim())));

const connectionLabel = computed(() => {
  const state = connection.value;
  if (!state.connected) return "";
  if (state.transport === "serial") return `串口 ${state.port} @ ${state.baudrate}`;
  if (state.transport === "usb") return `USB MakeraZ1（${state.port ? state.port : "VID 303A:4002"}）`;
  if (state.transport === "tcp") return `WiFi ${state.host}:${state.tcp_port}`;
  return "内置仿真";
});

/** 产品型号选项（统一来源：MES 主数据 + 固件仓 + 流程）；MES 数据进页面时拉一次 */
const productOptions = ref<string[]>([]);
/** 连接后展示的产品型号：优先设备自报（状态轮询的 model），否则用连接前选的产品 */
const displayModel = computed(() => {
  const fromDevice = String((status.value as any)?.model ?? "").trim();
  if (fromDevice) return fromDevice;
  return selectedProduct.value.trim();
});

/** 顶部状态徽标：连接中 / 未连接 / 已连接 / 通讯异常（已连接但最近一次查询失败）。 */
const connBadge = computed(() => {
  if (connecting.value) return { text: "连接中…", className: "badge-running" };
  if (!connected.value) return { text: "未连接", className: "badge-idle" };
  if (statusError.value) return { text: "通讯异常", className: "badge-fail" };
  const model = displayModel.value;
  return { text: model ? `已连接 · ${model}` : "已连接", className: "badge-pass" };
});

function portLabel(item: CarveraSerialPort): string {
  // Windows 的描述常以 “(COM5)” 结尾，和端口名重复，去掉
  const description = item.description.replace(/\s*\([^)]*COM\d+[^)]*\)\s*$/i, "").trim();
  return description ? `${item.device} · ${description}` : item.device;
}

function isNotConnected(error: unknown): boolean {
  return error instanceof ApiError && error.status === 409;
}

/** 后端回“未连接”（连接被断开或被别的页面替换）：页面回到未连接状态，不再轮询。 */
function markDisconnected() {
  connection.value = { connected: false };
  status.value = null;
  statusError.value = "";
  updatedAt.value = "";
}

/** 连接参数初值：本机记住的上次参数 → 通讯配置页保存的 Carvera 配置 → 默认值。 */
function loadSettings(saved: Record<string, any>) {
  let stored: Record<string, any> = {};
  try {
    stored = JSON.parse(localStorage.getItem(SETTINGS_KEY) || "{}") || {};
  } catch {
    // 本地记录损坏时忽略，按保存的配置/默认值来
  }
  const known = ["serial", "usb", "tcp"] as const;
  const savedTransport = known.find((item) => item === saved.transport) || "serial";
  transport.value = known.find((item) => item === stored.transport) || savedTransport;
  selectedPort.value = String(stored.port ?? saved.port ?? "");
  baudrate.value = Number(stored.baudrate ?? saved.baudrate ?? 115200);
  wifiHost.value = String(stored.host ?? saved.host ?? "");
  wifiPort.value = Number(stored.tcpPort ?? saved.tcp_port ?? 2222);
  selectedProduct.value = String(stored.product ?? "");
}

function saveSettings() {
  localStorage.setItem(SETTINGS_KEY, JSON.stringify({
    transport: transport.value, port: selectedPort.value, baudrate: baudrate.value,
    host: wifiHost.value, tcpPort: wifiPort.value, product: selectedProduct.value,
  }));
}

async function loadSavedDefaults() {
  try {
    const protocols = await api<ProtocolInfo[]>("/api/protocols");
    loadSettings(protocols.find((item) => item.name === "carvera")?.config || {});
  } catch {
    loadSettings({});
  }
  // 产品索引选项：MES 主数据 + 固件仓 + 流程（任一来源拉不到就跳过，产品下拉仍可用已记住的值）
  try {
    const [master, firmware, scriptList] = await Promise.all([
      api<{ items: { code: string }[] }>("/api/mes/products"),
      api<{ product_model?: string }[]>("/api/firmware").catch(() => []),
      api<{ product_model: string }[]>("/api/scripts").catch(() => []),
    ]);
    const models = new Set<string>();
    for (const item of master.items || []) {
      const code = (item.code || "").trim();
      if (code) models.add(code);
    }
    for (const item of firmware as { product_model?: string }[]) {
      const model = (item.product_model || "").trim();
      if (model) models.add(model);
    }
    for (const item of scriptList as { product_model: string }[]) {
      const model = (item.product_model || "").trim();
      if (model) models.add(model);
    }
    productOptions.value = [...models].sort((a, b) => a.localeCompare(b));
  } catch {
    /* 主数据不可用时静默：产品下拉保留本机记住的上次选择 */
  }
}

async function loadPorts() {
  portsLoading.value = true;
  try {
    const data = await api<{ driver_available: boolean; ports: CarveraSerialPort[]; message?: string; makera?: string | null; usb_devices?: { name: string; device_id: string; service: string }[] }>(`${CONNECT_API}/ports`);
    ports.value = data.ports;
    detectedPort.value = data.makera || "";
    usbDevices.value = data.usb_devices || [];
    portsMessage.value = data.driver_available ? "" : (data.message || "缺少串口驱动，无法列出串口");
    if (detectedPort.value) {
      // 识别到 MakeraZ1：无论记忆里存的是哪个口，都切回「自动识别」——设备换 USB 口、COM 号变了也能直接连
      if (selectedPort.value && selectedPort.value.toUpperCase() !== detectedPort.value.toUpperCase()) {
        selectedPort.value = "";
      }
    } else if (!selectedPort.value && data.ports.length === 1) {
      // 没识别到设备、又没记忆选择时，只有一个串口就选它
      selectedPort.value = data.ports[0].device;
    }
  } catch (error) {
    ports.value = [];
    portsMessage.value = (error as Error).message;
  } finally {
    portsLoading.value = false;
  }
}

/** UDP 发现局域网内的设备（设备每秒向 3333 端口广播），结果作为 IP 输入框的候选项。 */
async function scanDevices() {
  if (scanning.value) return;
  scanning.value = true;
  scanMessage.value = "正在扫描局域网设备（约 3 秒）…";
  try {
    const data = await api<{ devices: CarveraDiscoveredDevice[] }>(`${CONNECT_API}/discover?timeout_ms=3000`);
    devices.value = data.devices;
    if (!data.devices.length) {
      scanMessage.value = "未发现设备：确认电脑与设备在同一网络，或直接填写设备 IP";
    } else {
      scanMessage.value = `发现 ${data.devices.length} 台设备，在“设备 IP”下拉中选择`;
      if (!wifiHost.value.trim()) wifiHost.value = data.devices[0].ip;
    }
  } catch (error) {
    scanMessage.value = (error as Error).message;
  } finally {
    scanning.value = false;
  }
}

// 从扫描结果里选中某台设备时，TCP 端口跟着带上（端口由设备广播，不一定都是 2222）
watch(wifiHost, (host) => {
  const device = devices.value.find((item) => item.ip === host.trim());
  if (device) wifiPort.value = device.port;
});

/** 进页面先问后端当前连接状态：刷新页面或换了标签页后能接着显示已连接的会话（并提供断开）。 */
async function restoreConnection() {
  try {
    const state = await api<CarveraConnection>(`${CONNECT_API}/connection`);
    if (!state.connected) return;
    connection.value = state;
    if (state.transport === "serial") {
      transport.value = "serial";
      // 用户选的是「自动识别」（空）就保持自动；显式选了具体口时同步成实际连上的那个
      if (selectedPort.value) selectedPort.value = state.port || selectedPort.value;
      baudrate.value = state.baudrate ?? baudrate.value;
    } else if (state.transport === "usb") {
      transport.value = "usb";
    } else if (state.transport === "tcp") {
      transport.value = "tcp";
      wifiHost.value = state.host || wifiHost.value;
      wifiPort.value = state.tcp_port ?? wifiPort.value;
    }
    await refreshStatus();
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

async function connect() {
  if (!canConnect.value) return;
  // 目标在点击时定格：请求体、失败日志都用同一个标签
  const serial = transport.value === "serial";
  const usb = transport.value === "usb";
  const target = usb
    ? "USB MakeraZ1"
    : serial
      ? `串口 ${selectedPort.value || "自动识别"} @ ${baudrate.value}`
      : `WiFi ${wifiHost.value.trim()}:${wifiPort.value}`;
  const body = usb
    ? { transport: "usb" }
    : serial
      ? { transport: "serial", port: selectedPort.value, baudrate: Number(baudrate.value) }
      : { transport: "tcp", host: wifiHost.value.trim(), tcp_port: Number(wifiPort.value) };
  connecting.value = true;
  connError.value = "";
  try {
    const data = await api<{ message: string; connection: CarveraConnection; status?: any }>(`${CONNECT_API}/connect`, { method: "POST", body });
    connection.value = data.connection;
    saveSettings();
    appendLog(`连接 ${target}`, "ok");
    toast(data.message, "success");
    if (released) {
      // 连接还没返回页面就被离开了：立刻断开，别让串口占着没人管
      void api(`${CONNECT_API}/disconnect`, { method: "POST" }).catch(() => undefined);
      return;
    }
    showStatus(data.status);
    refreshStatus();
  } catch (error) {
    reportConnectFailure(target, error);
  } finally {
    connecting.value = false;
  }
}

/** 连接失败：面板/日志/toast 统一显示（后端 detail 已带“连接失败：”时不重复拼接）。 */
function reportConnectFailure(target: string, error: unknown) {
  const message = (error as Error).message;
  connError.value = message.startsWith("连接失败：") ? message : `连接失败：${message}`;
  connection.value = { connected: false };
  appendLog(`${target} 连接失败\n→ ${connError.value.replace(/^连接失败：/, "")}`, "error");
  toast(connError.value, "error");
}

/** 没有设备时用内置仿真演示页面（不占串口，状态是虚拟的）。 */
async function connectSimulator() {
  if (connecting.value) return;
  connecting.value = true;
  connError.value = "";
  try {
    const data = await api<{ message: string; connection: CarveraConnection; status?: any }>(`${CONNECT_API}/connect`, {
      method: "POST", body: { transport: "simulator" },
    });
    connection.value = data.connection;
    appendLog("连接 内置仿真", "ok");
    toast(data.message, "success");
    showStatus(data.status);
    refreshStatus();
  } catch (error) {
    reportConnectFailure("内置仿真", error);
  } finally {
    connecting.value = false;
  }
}

async function disconnect() {
  const label = connectionLabel.value;
  try {
    const data = await api<{ message: string; connection: CarveraConnection }>(`${CONNECT_API}/disconnect`, { method: "POST" });
    connection.value = data.connection;
    appendLog(`断开 ${label}`, "ok");
    toast(data.message, "success");
  } catch (error) {
    toast((error as Error).message, "error");
  }
  status.value = null;
  statusError.value = "";
  updatedAt.value = "";
}

let released = false;
/** 离开页面（切页、刷新、关标签）时断开并释放连接：去跑生产测试或用别的软件时，串口/USB 设备不会被手动页占着。 */
function releaseOnLeave() {
  if (released || !(connected.value || connecting.value)) return;
  released = true;
  const url = `${CONNECT_API}/disconnect`;
  if (typeof navigator.sendBeacon !== "function" || !navigator.sendBeacon(url)) {
    void fetch(url, { method: "POST", keepalive: true }).catch(() => undefined);
  }
}

// ---------- 状态面板 ----------

const status = ref<any>(null);
const statusError = ref("");
const updatedAt = ref("");
const rawOpen = ref(false);
const jogDistance = ref("10");
const activeTab = ref(manualOpGroups[0].title);
const filter = ref("");
const logCollapsed = ref(false);
const execLog = ref("");
/** 摄像头实时画面卡片：打开即连设备摄像头通道（WiFi），与串口/TCP 控制连接互不影响 */
const cameraOpen = ref(false);
const results = reactive<Record<string, { text: string; kind: string }>>({});
const paramValues = reactive<Record<string, Record<string, any>>>({});

let pollTimer = 0;
let statusPending = false;

/** 把一次状态查询结果渲染到面板（连接接口返回的首屏状态和轮询结果共用）。 */
function showStatus(value: any) {
  status.value = value ?? null;
  statusError.value = "";
  updatedAt.value = `更新于 ${new Date().toLocaleTimeString("zh-CN", { hour12: false })}`;
}

/** 查询并渲染机器状态（仅连接后）；上一次请求未返回时跳过本轮，避免慢连接下请求堆积。 */
async function refreshStatus() {
  if (!connected.value || statusPending) return;
  statusPending = true;
  try {
    const data = await api<{ result: any }>(`${CONNECT_API}/execute`, { method: "POST", body: { operation: "status", params: {} } });
    showStatus(data.result);
  } catch (error) {
    if (isNotConnected(error)) {
      markDisconnected();
      return;
    }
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
  if (!connected.value) {
    toast("设备未连接：请先选择连接方式（串口 / USB / WiFi）并连接", "error");
    return;
  }
  const label = carveraOperations[op] || op;
  const finalParams = params ?? collectParams(op);
  results[op] = { text: "执行中…", kind: "pending" };
  try {
    const data = await api<{ result: any }>(`${CONNECT_API}/execute`, { method: "POST", body: { operation: op, params: finalParams } });
    const text = (resultFormatters[op] || formatResult)(data.result);
    results[op] = { text, kind: "ok" };
    appendLog(`${label} ${formatParams(finalParams)}\n→ ${text}`, "ok");
    toast(`${label} → ${text.length > 60 ? `${text.slice(0, 60)}…` : text}`, "success");
    refreshStatus();
  } catch (error) {
    if (isNotConnected(error)) {
      results[op] = { text: "连接已断开", kind: "error" };
      markDisconnected();
      toast("连接已断开，指令未执行", "error");
      return;
    }
    const message = (error as Error).message;
    results[op] = { text: `失败：${message}`, kind: "error" };
    appendLog(`${label} ${formatParams(finalParams)}\n→ 失败：${message}`, "error");
    toast(`${label} 失败：${message}`, "error");
  }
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

onMounted(async () => {
  window.addEventListener("pagehide", releaseOnLeave);
  await Promise.all([loadSavedDefaults(), loadPorts(), restoreConnection()]);
  pollTimer = window.setInterval(refreshStatus, 2000);
});
onUnmounted(() => {
  window.clearInterval(pollTimer);
  window.clearTimeout(sendPreviewTimer);
  window.removeEventListener("pagehide", releaseOnLeave);
  releaseOnLeave();
});
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div>
        <h2>Carvera 手动控制</h2>
        <p>选择串口、USB 或 WiFi 连接设备后才能下发指令；断开或离开本页即释放连接（串口或 USB 设备会被其他软件重新占用）。</p>
      </div>
      <div class="toolbar-actions">
        <span class="badge" :class="connBadge.className">{{ connBadge.text }}</span>
        <button class="btn btn-ghost" :disabled="!connected" @click="refreshStatus">刷新状态</button>
        <button class="btn btn-danger manual-estop" :disabled="!connected" @click="execute('estop', {})">急停</button>
      </div>
    </div>

    <div class="manual-layout">
      <div class="manual-left">
        <article class="card manual-connect-card">
          <div class="card-header">
            <div><span class="eyebrow">CONNECTION</span><h2>设备连接</h2></div>
            <span class="badge" :class="connBadge.className">{{ connBadge.text }}</span>
          </div>

          <div class="manual-connect">
            <template v-if="!connected">
              <label class="manual-product-field">产品
                <select v-model="selectedProduct" :disabled="connecting" aria-label="连接的产品型号" @change="saveSettings">
                  <option value="">未指定产品</option>
                  <option v-if="selectedProduct && !productOptions.includes(selectedProduct)" :value="selectedProduct">
                    {{ selectedProduct }}（不在产品主数据里）
                  </option>
                  <option v-for="model in productOptions" :key="model" :value="model">{{ model }}</option>
                </select>
                <small>按产品索引：选了产品，连接后页面会显示该产品型号</small>
              </label>
              <div class="manual-segment" role="tablist" aria-label="连接方式">
                <button
                  v-for="[value, label] in transports"
                  :key="value"
                  type="button"
                  role="tab"
                  class="manual-segment-item"
                  :class="{ active: transport === value }"
                  :aria-selected="transport === value"
                  :disabled="connecting"
                  @click="transport = value"
                >{{ label }}</button>
              </div>

              <div v-if="transport === 'usb'" class="manual-connect-fields">
                <p class="manual-connect-hint">
                  连接整机的 MakeraZ1 (USB) 接口（VID 303A / PID 4002，WinUSB）：插上 USB 即可，不需要 COM 口；
                  设备管理器 → 通用串行总线设备 应出现 MakeraZ1 (USB)。
                </p>
              </div>
              <div v-else-if="transport === 'serial'" class="manual-connect-fields">
                <label>串口
                  <span class="manual-port-pick">
                    <select v-model="selectedPort" :disabled="connecting">
                      <option value="">自动识别 MakeraZ1{{ detectedPort ? `（${detectedPort}）` : "" }}</option>
                      <option v-if="portMissing" :value="selectedPort">{{ selectedPort }}（本次未检测到）</option>
                      <option v-for="item in ports" :key="item.device" :value="item.device">{{ portLabel(item) }}{{ item.device === detectedPort ? "（MakeraZ1）" : "" }}</option>
                    </select>
                    <button type="button" class="btn btn-small btn-secondary" :disabled="portsLoading || connecting" @click="loadPorts">刷新</button>
                  </span>
                </label>
                <p v-if="transport === 'serial'" class="manual-connect-hint">
                  <template v-if="detectedPort">已识别 MakeraZ1：{{ detectedPort }}（选「自动识别」即可，换 USB 口也不用改）</template>
                  <template v-else-if="usbDevices.length">
                    检测到 {{ usbDevices.map((item) => item.name).join("、") }}，但它不是串口（WinUSB/厂商自定义）——
                    请切到上方的「USB」直连，或在设备管理器「端口 (COM 和 LPT)」下确认是否有 COM 口
                  </template>
                  <template v-else>未识别到 MakeraZ1：请确认 USB 已插好（整机可切到上方的「USB」直连），或在下拉里手动选择串口</template>
                </p>
                <label>波特率
                  <select v-model.number="baudrate" :disabled="connecting">
                    <option v-for="rate in baudrates" :key="rate" :value="rate">{{ rate }}</option>
                  </select>
                </label>
              </div>

              <div v-else-if="transport === 'tcp'" class="manual-connect-fields">
                <label>设备 IP
                  <span class="manual-port-pick">
                    <input v-model="wifiHost" class="input" list="carvera-wifi-devices" placeholder="扫描选择或直接填写" spellcheck="false" :disabled="connecting">
                    <button type="button" class="btn btn-small btn-secondary" :disabled="scanning || connecting" @click="scanDevices">{{ scanning ? "扫描中…" : "扫描" }}</button>
                  </span>
                </label>
                <label>TCP 端口
                  <input v-model.number="wifiPort" class="input" type="number" min="1" max="65535" :disabled="connecting">
                </label>
                <datalist id="carvera-wifi-devices">
                  <option v-for="device in devices" :key="device.ip" :value="device.ip">{{ device.name }}{{ device.busy ? "（忙）" : "" }}</option>
                </datalist>
              </div>

              <p v-if="connError" class="manual-connect-error">{{ connError }}</p>
              <p v-if="scanMessage" class="manual-connect-hint">{{ scanMessage }}</p>
              <p v-if="portsMessage && transport === 'serial'" class="manual-connect-hint">{{ portsMessage }}</p>

              <div class="manual-connect-actions">
                <button type="button" class="btn btn-primary" :disabled="!canConnect" @click="connect">{{ connecting ? "连接中…" : "连接" }}</button>
                <button type="button" class="text-button" :disabled="connecting" @click="connectSimulator">使用内置仿真（无需设备）</button>
              </div>
            </template>

            <template v-else>
              <p class="manual-connect-summary"><strong>{{ connectionLabel }}<template v-if="displayModel"> · 产品 {{ displayModel }}</template></strong><small v-if="connection.connected_at"> · 连接于 {{ formatTime(connection.connected_at) }}</small></p>
              <p class="manual-connect-hint">断开或离开本页后释放连接。</p>
              <div class="manual-connect-actions">
                <button type="button" class="btn btn-secondary" @click="disconnect">断开</button>
              </div>
            </template>
          </div>
        </article>

        <article class="card manual-control-card">
          <div class="card-header">
            <div><span class="eyebrow">CONTROL &amp; STATUS</span><h2>点动与机器状态</h2></div>
            <span class="manual-updated">{{ updatedAt }}</span>
          </div>

          <div class="manual-status">
            <p v-if="!connected" class="empty-row manual-disconnected">设备未连接：请先在上方选择连接方式（串口 / USB / WiFi）并点击「连接」，连接后才能点动和下发指令。</p>
            <p v-else-if="statusError" class="empty-row">{{ statusError }}</p>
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
              <select id="manual-jog-distance" v-model="jogDistance" :disabled="!connected">
                <option>0.1</option><option>1</option><option>10</option><option>50</option>
              </select>
            </div>
          </div>
          <div class="manual-jog">
            <div v-for="axis in ['X', 'Y', 'Z', 'A']" :key="axis" class="jog-axis">
              <span class="jog-axis-name">{{ axis }}</span>
              <button class="btn btn-secondary" :disabled="!connected" :title="`${axis} 负向点动`" @click="execute('jog', { axis, distance: Number(jogDistance) * -1 })">−</button>
              <button class="btn btn-secondary" :disabled="!connected" :title="`${axis} 正向点动`" @click="execute('jog', { axis, distance: Number(jogDistance) })">＋</button>
            </div>
          </div>
          <div class="manual-quick">
            <button v-for="[op, label] in quickOps" :key="op" class="btn btn-small btn-secondary" :disabled="!connected" @click="execute(op, {})">{{ label }}</button>
          </div>
        </article>
      </div>

      <div class="manual-side">
        <article class="card manual-camera-card">
          <div class="card-header">
            <div><span class="eyebrow">CAMERA</span><h2>摄像头实时画面</h2></div>
            <button type="button" class="btn btn-small" :class="cameraOpen ? 'btn-secondary' : 'btn-primary'" @click="cameraOpen = !cameraOpen">
              {{ cameraOpen ? "关闭画面" : "打开画面" }}
            </button>
          </div>
          <div class="manual-camera-fields">
            <label>设备 IP
              <span class="manual-port-pick">
                <input v-model="wifiHost" class="input" list="camera-wifi-devices" placeholder="扫描选择或直接填写" spellcheck="false">
                <button type="button" class="btn btn-small btn-secondary" :disabled="scanning" @click="scanDevices">{{ scanning ? "扫描中…" : "扫描" }}</button>
              </span>
            </label>
          </div>
          <datalist id="camera-wifi-devices">
            <option v-for="device in devices" :key="device.ip" :value="device.ip">{{ device.name }}{{ device.busy ? "（忙）" : "" }}</option>
          </datalist>
          <CameraLiveView v-if="cameraOpen" :host="wifiHost" />
          <p class="manual-camera-hint">摄像头画面走设备 WiFi 通道（ws://IP:82），与串口/TCP 控制连接互不影响；设备 IP 与连接表单共用，扫描结果同样填充。</p>
        </article>

        <article class="card manual-command-card">
          <div class="card-header">
            <div><span class="eyebrow">COMMANDS</span><h2>指令操作</h2></div>
            <input v-model="filter" class="manual-filter input" placeholder="搜索指令：主轴 / spindle …" spellcheck="false">
          </div>
          <p v-if="!connected" class="manual-lock-note">未连接设备：指令不可执行，请先在左侧连接。</p>

          <div class="manual-send">
            <div class="manual-send-head">
              <strong>下发指令</strong>
              <small>按 Carvera 下位机收包格式解析：0x8668 + 长度 + 报文类型 + 数据 + CRC16 + 帧尾</small>
            </div>
            <div class="manual-send-tabs">
              <button type="button" :class="{ active: sendMode === 'text' }" @click="sendMode = 'text'">文本指令</button>
              <button type="button" :class="{ active: sendMode === 'hex' }" @click="sendMode = 'hex'">HEX 帧</button>
              <button v-if="sendInput" type="button" class="manual-send-clear" @click="clearSendInput">清空</button>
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
            </div>
            <pre v-if="sendResult" class="manual-send-result" :class="sendResult.kind">{{ sendResult.text }}</pre>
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
          <div class="manual-commands" :class="{ locked: !connected }">
            <section v-for="group in groups" :key="group.title" class="manual-group">
              <h3>{{ group.title }}</h3>
              <div v-for="op in group.ops" :key="op" class="manual-command">
                <div class="manual-command-main">
                  <span class="manual-command-label" :title="op">{{ carveraOperations[op] || op }}</span>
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
                  <button class="btn btn-small btn-secondary" :disabled="!connected" @click="execute(op)">执行</button>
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
/* 双栏布局：左列设备连接卡（常驻）+ 设备状态/点动控制卡（sticky），右列指令面板 + 执行日志 */
.manual-layout { display: grid; grid-template-columns: minmax(320px, 5fr) minmax(0, 7fr); gap: 16px; align-items: start; }
.manual-left { display: flex; flex-direction: column; gap: 16px; align-self: stretch; min-width: 0; }
.manual-control-card { position: sticky; top: calc(var(--topbar-h) + 16px); }
.manual-updated { color: var(--text-3); font-size: 11.5px; }

/* 设备连接卡：串口/WiFi 分段选择 + 参数 + 连接/断开 */
.manual-connect { display: flex; flex-direction: column; gap: 12px; padding: 12px 18px 16px; }
.manual-segment { display: inline-flex; align-self: flex-start; gap: 3px; padding: 3px; border: 1px solid var(--border); border-radius: 9px; background: var(--surface-2); }
.manual-segment-item { padding: 6px 18px; border-radius: 7px; color: var(--text-2); font-size: 12.5px; font-weight: 600; transition: background .12s, color .12s; }
.manual-segment-item:disabled { opacity: .5; cursor: not-allowed; }
.manual-segment-item.active { background: var(--surface); color: var(--primary-strong); box-shadow: 0 1px 4px rgba(0, 0, 0, .18); }
.manual-connect-fields { display: flex; flex-wrap: wrap; gap: 10px; }
.manual-connect-fields label { display: flex; flex: 1; flex-direction: column; gap: 4px; min-width: 150px; color: var(--text-3); font-size: 10.5px; }
.manual-connect-fields select, .manual-connect-fields input { min-width: 0; padding: 7px 9px; border: 1px solid var(--border-strong); border-radius: 6px; background: var(--input-bg); color: var(--text); font-size: 12.5px; }
.manual-port-pick { display: flex; flex: 1; gap: 6px; align-items: center; }
.manual-port-pick select, .manual-port-pick input { flex: 1; }
.manual-connect-actions { display: flex; flex-wrap: wrap; align-items: center; gap: 14px; }
.manual-connect-error { margin: 0; padding: 7px 10px; border-radius: 6px; background: var(--fail-soft); color: var(--fail); font-size: 12px; word-break: break-all; }
.manual-connect-hint { margin: 0; color: var(--text-3); font-size: 11.5px; line-height: 1.6; }
/* 摄像头实时画面卡片：IP 行沿用连接表单的字段样式，画面区域由 CameraLiveView 自带 */
.manual-camera-fields label { display: flex; flex-direction: column; gap: 4px; color: var(--text-3); font-size: 10.5px; }
.manual-camera-fields input { min-width: 0; padding: 7px 9px; border: 1px solid var(--border-strong); border-radius: 6px; background: var(--input-bg); color: var(--text); font-size: 12.5px; }
.manual-camera-hint { margin: 8px 0 0; color: var(--text-3); font-size: 11.5px; line-height: 1.6; }
/* 产品索引字段：占满一行，下拉风格与其他连接字段一致 */
.manual-product-field { display: grid; gap: 4px; font-size: 12.5px; font-weight: 600; color: var(--text-2); }
.manual-product-field select { height: 34px; border: 1px solid var(--border-strong); border-radius: var(--radius); background: var(--input-bg); color: var(--text); padding: 0 10px; font-size: 13px; }
.manual-product-field small { font-weight: 400; color: var(--text-3); font-size: 11px; }
.manual-connect-summary { margin: 0; font-size: 13.5px; word-break: break-all; }
.manual-connect-summary small { color: var(--text-3); font-size: 11.5px; }
.text-button:disabled { color: var(--text-3); cursor: not-allowed; text-decoration: none; }
.manual-disconnected { line-height: 1.7; }

/* 未连接：指令面板整体变暗，提示行说明原因 */
.manual-lock-note { margin: 0; padding: 8px 18px; background: var(--pending-soft); color: var(--pending); font-size: 12px; }
/* 下发指令：文本自动组帧 / HEX 帧解析（只解析不需要连接，下发需要已连接） */
.manual-send { margin: 12px 18px 0; padding: 10px 12px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--input-bg); }
.manual-send-head { display: flex; align-items: baseline; gap: 8px; }
.manual-send-head strong { font-size: 12.5px; }
.manual-send-head small { color: var(--text-3); font-size: 10.5px; }
.manual-send-tabs { display: flex; gap: 4px; margin-top: 7px; }
.manual-send-tabs button { padding: 4px 9px; border: 1px solid var(--border); border-radius: 5px; background: transparent; color: var(--text-3); font-size: 11px; cursor: pointer; }
.manual-send-tabs button.active { color: var(--primary-strong); border-color: var(--primary); background: var(--primary-soft); }
.manual-send-tabs .manual-send-clear { margin-left: auto; }
.manual-send-tabs .manual-send-clear:hover { color: var(--fail); border-color: var(--fail); }
.manual-send-input { width: 100%; margin-top: 7px; padding: 7px 9px; border: 1px solid var(--border-strong); border-radius: 6px; background: var(--surface-2); color: var(--text); font-size: 12px; line-height: 1.5; resize: vertical; outline: none; }
.manual-send-input:focus { border-color: var(--primary); }
.manual-send-preview { margin-top: 6px; padding: 6px 8px; border-radius: 5px; font-size: 10.5px; line-height: 1.6; }
.manual-send-preview.ok { color: var(--pass); background: var(--pass-soft); }
.manual-send-preview.error { color: var(--fail); background: var(--fail-soft); }
.manual-send-preview strong { display: block; font-weight: 600; }
.manual-send-frame { display: block; margin-top: 3px; color: var(--text-2); font-size: 10px; word-break: break-all; }
.manual-send-actions { display: flex; align-items: center; gap: 8px; margin-top: 7px; }
.manual-send-actions small { color: var(--text-3); font-size: 10px; }
.manual-send-result { margin: 7px 0 0; padding: 6px 8px; border-radius: 5px; font: 10.5px/1.6 var(--mono); white-space: pre-wrap; word-break: break-all; }
.manual-send-result.ok { color: var(--pass); background: var(--pass-soft); }
.manual-send-result.error { color: var(--fail); background: var(--fail-soft); }
.manual-send-result.pending { color: var(--running); background: var(--running-soft); }
.manual-commands.locked { opacity: .6; }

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
.manual-jog-step select:disabled { opacity: .5; cursor: not-allowed; }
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
.manual-command-fields input:disabled, .manual-command-fields select:disabled { opacity: .6; cursor: not-allowed; }
.manual-command-result { margin-top: 8px; padding: 7px 10px; border-radius: 6px; font: 11.5px/1.5 var(--mono); word-break: break-all; }
.manual-command-result.ok { background: var(--pass-soft); color: var(--pass); }
.manual-command-result.error { background: var(--fail-soft); color: var(--fail); }
.manual-command-result.pending { background: var(--running-soft); color: var(--running); }

/* 执行日志：等宽字体滚动区 */
.manual-log-actions { display: flex; gap: 14px; }
.manual-log { margin: 0; padding: 14px 18px; max-height: 300px; overflow: auto; font: 11.5px/1.65 var(--mono); color: var(--text-2); white-space: pre-wrap; word-break: break-all; }

/* 窄屏：单栏堆叠 */
@media (max-width: 1100px) {
  .manual-layout { grid-template-columns: 1fr; }
  .manual-control-card { position: static; }
}
</style>
