/**
 * Carvera 连接共享仓库（模块级单例）：手动控制页与设备诊断页共用。
 *
 * 后端的 Carvera 手动会话（/api/manual/carvera/*）同一时间只有一个，两个页面共享
 * 同一个连接与后台状态/诊断轮询（后端 500ms ? / 700ms diagnose、前端 500ms 快照刷新）：
 * 在「手动控制 ↔ 设备诊断」之间切换不断开，
 * 离开这两个页面（路由离开守卫）或刷新/关闭标签页（pagehide beacon）才释放连接，
 * 串口/USB 设备不会被页面占着没人管。
 */
import { computed, ref, watch } from "vue";
import { api, ApiError } from "../lib/api";
import type { CarveraConnection, CarveraDiscoveredDevice, CarveraSerialPort, ProtocolInfo } from "../lib/types";
import { router } from "../router";
import { data, loadMasterData } from "./data";
import { toast } from "./toast";

const CONNECT_API = "/api/manual/carvera";
/** 上次使用的连接参数记在本机浏览器里，下次进页面直接带出 */
const SETTINGS_KEY = "pilot.manual.carvera.connection";
export const baudrates = [9600, 19200, 38400, 57600, 115200, 230400, 250000, 500000, 1000000];

export type CarveraTransport = "serial" | "usb" | "tcp";
export const transports: [CarveraTransport, string][] = [["serial", "串口"], ["usb", "USB"], ["tcp", "WiFi"]];

// ---------- 连接表单 ----------
export const selectedProduct = ref("");
export const transport = ref<CarveraTransport>("serial");
export const ports = ref<CarveraSerialPort[]>([]);
export const portsLoading = ref(false);
export const portsMessage = ref("");
export const selectedPort = ref("");
/** 自动识别到的 MakeraZ1 串口（为空表示没识别到）：下拉默认选「自动识别」，连接时后端也会再识别一次 */
export const detectedPort = ref("");
/** 名字含 Makera 的 USB 设备（不是串口，如整机的 MakeraZ1 (USB)/WinUSB）：用于解释“为什么没有串口” */
export const usbDevices = ref<{ name: string; device_id: string; service: string }[]>([]);
export const baudrate = ref(115200);
export const wifiHost = ref("");
export const wifiPort = ref(2222);
export const devices = ref<CarveraDiscoveredDevice[]>([]);
export const scanning = ref(false);
export const scanMessage = ref("");
export const connection = ref<CarveraConnection>({ connected: false });
export const connecting = ref(false);
export const connError = ref("");

// ---------- 设备状态与诊断（后端会话按 Makera Studio 节奏轮询机器：500ms ? / 700ms diagnose；前端每 500ms 拉内存快照） ----------
export const status = ref<any>(null);
export const statusError = ref("");
export const updatedAt = ref("");
export const diag = ref<any>(null);
export const diagError = ref("");
export const diagUpdatedAt = ref("");
/** 会话从 /sd/config.txt 解析的机器参数（软限位、间隙位、默认转速等）与身份/时间信息 */
export const machineConfig = ref<any>(null);
export const deviceInfo = ref<Record<string, any>>({});
/** 会话后台状态（busy=有指令正在执行；心跳按最后收包时刻监测，30s 无数据判失活） */
export const sessionBusy = ref(false);
export const currentOp = ref<string | null>(null);
export const currentOpElapsedMs = ref(0);
/** 当前长操作（SD 卡上传、固件升级）最近一次上报的进度；操作结束后后端清空，这里是 null */
export const currentOpProgress = ref<{ percent: number; message: string } | null>(null);
export const heartbeat = ref<{ ok: boolean; age_ms: number; timeout_ms: number; grace_ms: number } | null>(null);
export const diagnosePolling = ref(true);

export const connected = computed(() => connection.value.connected);
/** 记住的串口这次没检测到（设备没插/换了口）：下拉里保留它并标注，不悄悄改选别的口 */
export const portMissing = computed(() => Boolean(selectedPort.value) && !ports.value.some((item) => item.device === selectedPort.value));
/** 串口留空 = 自动识别 MakeraZ1（后端解析；识别不到会给出带串口列表的报错），所以不再要求必须选具体口 */
export const canConnect = computed(() => !connecting.value
  && (transport.value === "usb" ? true : transport.value === "serial" ? true : Boolean(wifiHost.value.trim())));

export const connectionLabel = computed(() => {
  const state = connection.value;
  if (!state.connected) return "";
  if (state.transport === "serial") return `串口 ${state.port} @ ${state.baudrate}`;
  if (state.transport === "usb") return `USB MakeraZ1（${state.port ? state.port : "VID 303A:4002"}）`;
  if (state.transport === "tcp") return `WiFi ${state.host}:${state.tcp_port}`;
  return "内置仿真";
});

/** 连接后展示的产品型号：优先设备自报（状态轮询或初始化 model 查询），否则用连接前选的产品 */
export const displayModel = computed(() => {
  const fromDevice = String(status.value?.model ?? "").trim() || String(deviceInfo.value?.model ?? "").trim();
  if (fromDevice) return fromDevice;
  return selectedProduct.value.trim();
});

/** 顶部状态徽标：连接中 / 未连接 / 已连接 / 通讯异常（已连接但最近一次查询失败）。 */
export const connBadge = computed(() => {
  if (connecting.value) return { text: "连接中…", className: "badge-running" };
  if (!connected.value) return { text: "未连接", className: "badge-idle" };
  if (statusError.value) return { text: "通讯异常", className: "badge-fail" };
  const model = displayModel.value;
  return { text: model ? `已连接 · ${model}` : "已连接", className: "badge-pass" };
});

/** 产品型号选项：优先启用中的主数据产品（编码 · 名称），主数据为空时退回固件/流程里的型号 */
export interface ProductOption { value: string; label: string }

function matchMasterProduct(model: string) {
  const key = model.trim().toLowerCase();
  if (!key) return undefined;
  return data.master.products.find((item) => item.code.trim().toLowerCase() === key)
    || data.master.products.find((item) => (item.name || "").trim().toLowerCase() === key || (item.spec || "").trim().toLowerCase() === key);
}

export const productOptions = computed<ProductOption[]>(() => {
  const enabled = data.master.products.filter((item) => item.enabled);
  if (enabled.length) {
    return enabled.map((item) => ({
      value: item.code,
      label: item.name && item.name !== item.code ? `${item.code} · ${item.name}` : item.code,
    }));
  }
  const models = new Set<string>();
  for (const item of data.firmware) {
    const model = (item.product_model || "").trim();
    if (model) models.add(model);
  }
  for (const item of data.scripts) {
    const model = (item.product_model || "").trim();
    if (model) models.add(model);
  }
  return [...models].sort((a, b) => a.localeCompare(b)).map((model) => ({ value: model, label: model }));
});

// 早期记住的可能是型号名（如 MAKERA_A1S），主数据加载后归并到对应编码（如 05-MA_A1S），避免下拉里再单挂一项
watch(() => data.master.products, (products) => {
  if (!products.length || !selectedProduct.value) return;
  const match = matchMasterProduct(selectedProduct.value);
  if (match && match.enabled && match.code !== selectedProduct.value) selectedProduct.value = match.code;
}, { immediate: true });

export function isNotConnected(error: unknown): boolean {
  return error instanceof ApiError && error.status === 409;
}

// 从扫描结果里选中某台设备时，TCP 端口跟着带上（端口由设备广播，不一定都是 2222）
watch(wifiHost, (host) => {
  const device = devices.value.find((item) => item.ip === host.trim());
  if (device) wifiPort.value = device.port;
});

export function portLabel(item: CarveraSerialPort): string {
  // Windows 的描述常以 “(COM5)” 结尾，和端口名重复，去掉
  const description = item.description.replace(/\s*\([^)]*COM\d+[^)]*\)\s*$/i, "").trim();
  return description ? `${item.device} · ${description}` : item.device;
}

/** 后端回“未连接”（连接被断开或被别的页面替换）：页面回到未连接状态，不再轮询。 */
export function markDisconnected() {
  stateInflightEpoch = null;
  connection.value = { connected: false };
  status.value = null;
  statusError.value = "";
  updatedAt.value = "";
  diag.value = null;
  diagError.value = "";
  diagUpdatedAt.value = "";
  machineConfig.value = null;
  deviceInfo.value = {};
  sessionBusy.value = false;
  currentOp.value = null;
  currentOpElapsedMs.value = 0;
  currentOpProgress.value = null;
  heartbeat.value = null;
}

/** 连接参数初值：本机记住的上次参数 → 通讯配置页保存的 Carvera 配置 → 默认值。 */
function loadSettings(saved: Record<string, any>) {
  let stored: Record<string, any> = {};
  try {
    stored = JSON.parse(localStorage.getItem(SETTINGS_KEY) || "{}") || {};
  } catch {
    // 本地记录损坏时忽略，按保存的配置/默认值来
  }
  const known: CarveraTransport[] = ["serial", "usb", "tcp"];
  const savedTransport = known.find((item) => item === saved.transport) || "serial";
  transport.value = known.find((item) => item === stored.transport) || savedTransport;
  selectedPort.value = String(stored.port ?? saved.port ?? "");
  baudrate.value = Number(stored.baudrate ?? saved.baudrate ?? 115200);
  wifiHost.value = String(stored.host ?? saved.host ?? "");
  wifiPort.value = Number(stored.tcpPort ?? saved.tcp_port ?? 2222);
  selectedProduct.value = String(stored.product ?? "");
}

export function saveSettings() {
  try {
    localStorage.setItem(SETTINGS_KEY, JSON.stringify({
      transport: transport.value, port: selectedPort.value, baudrate: baudrate.value,
      host: wifiHost.value, tcpPort: wifiPort.value, product: selectedProduct.value,
    }));
  } catch {
    // 浏览器禁用本地存储时只保留本次会话内参数
  }
}

async function loadSavedDefaults() {
  try {
    const protocols = await api<ProtocolInfo[]>("/api/protocols");
    loadSettings(protocols.find((item) => item.name === "carvera")?.config || {});
  } catch {
    loadSettings({});
  }
  // 产品下拉读共享主数据缓存；本地为空时主动拉一次（拉不到则退回缓存里的固件/流程型号）
  if (!data.master.products.length) await loadMasterData(true).catch(() => undefined);
}

export async function loadPorts() {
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
export async function scanDevices() {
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

/** 进页面先问后端当前连接状态：刷新页面或换了标签页后能接着显示已连接的会话（并提供断开）。 */
let sessionEpoch = 0;
let attemptSeq = 0;
let released = false;
let hasSessionIntent = false;
let lifecycleListenersInstalled = false;
let visitSeq = 1;
let bootstrapVisit = 0;
let bootstrapPromise: Promise<void> | null = null;
let defaultsPromise: Promise<void> | null = null;

async function disconnectBackendBestEffort(): Promise<void> {
  try {
    await api(`${CONNECT_API}/disconnect`, { method: "POST" });
  } catch {
    // 补偿断开失败不阻塞页面状态收敛
  }
}

async function restoreConnection(epoch: number) {
  try {
    const state = await api<CarveraConnection>(`${CONNECT_API}/connection`);
    if (epoch !== sessionEpoch || released) return;
    if (!state.connected) {
      markDisconnected();
      return;
    }
    hasSessionIntent = true;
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
    await refreshStateForEpoch(epoch);
    if (epoch === sessionEpoch && !released) void refreshAllForEpoch(epoch);
  } catch (error) {
    if (epoch === sessionEpoch) console.warn("恢复 Carvera 连接状态失败", error);
  }
}

async function performConnect(body: Record<string, unknown>, persist: boolean): Promise<boolean> {
  if (connecting.value) return false;
  const epoch = ++sessionEpoch;
  const ticket = ++attemptSeq;
  released = false;
  hasSessionIntent = true;
  connecting.value = true;
  connError.value = "";
  try {
    const data = await api<{ message: string; connection: CarveraConnection; status?: any }>(`${CONNECT_API}/connect`, { method: "POST", body });
    if (ticket !== attemptSeq || epoch !== sessionEpoch || released) {
      void disconnectBackendBestEffort();
      return false;
    }
    connection.value = data.connection;
    if (persist) saveSettings();
    if (data.status) {
      status.value = data.status;
      statusError.value = "";
      updatedAt.value = `更新于 ${new Date().toLocaleTimeString("zh-CN", { hour12: false })}`;
    }
    void refreshStateForEpoch(epoch);
    void refreshAllForEpoch(epoch);
    return true;
  } catch (error) {
    if (ticket !== attemptSeq || epoch !== sessionEpoch || released) return false;
    const message = (error as Error).message;
    connError.value = message.startsWith("连接失败：") ? message : `连接失败：${message}`;
    markDisconnected();
    return false;
  } finally {
    if (ticket === attemptSeq) connecting.value = false;
  }
}

export async function connect(): Promise<boolean> {
  if (!canConnect.value) return false;
  const serial = transport.value === "serial";
  const usb = transport.value === "usb";
  const body = usb
    ? { transport: "usb" }
    : serial
      ? { transport: "serial", port: selectedPort.value, baudrate: Number(baudrate.value) }
      : { transport: "tcp", host: wifiHost.value.trim(), tcp_port: Number(wifiPort.value) };
  return performConnect(body, true);
}

/** 没有设备时用内置仿真演示页面（不占串口，状态是虚拟的）。 */
export async function connectSimulator(): Promise<boolean> {
  return performConnect({ transport: "simulator" }, false);
}

export async function disconnect() {
  const epoch = ++sessionEpoch;
  attemptSeq += 1;
  released = false;
  hasSessionIntent = false;
  connecting.value = false;
  markDisconnected();
  try {
    const data = await api<{ message: string; connection: CarveraConnection }>(`${CONNECT_API}/disconnect`, { method: "POST" });
    if (epoch === sessionEpoch) connection.value = { ...data.connection, connected: false };
  } catch (error) {
    if (epoch === sessionEpoch) markDisconnected();
    throw error;
  }
}

/** 离开两个页面或关闭标签页时释放连接（sendBeacon 保证页面卸载后请求仍会发出）。 */
export function release() {
  const shouldDisconnect = hasSessionIntent || connected.value || connecting.value;
  sessionEpoch += 1;
  attemptSeq += 1;
  released = true;
  hasSessionIntent = false;
  connecting.value = false;
  markDisconnected();
  if (!shouldDisconnect) return;
  const url = `${CONNECT_API}/disconnect`;
  try {
    if (typeof navigator !== "undefined" && typeof navigator.sendBeacon === "function" && navigator.sendBeacon(url)) return;
  } catch {
    // 回退到 keepalive fetch
  }
  void fetch(url, { method: "POST", keepalive: true }).catch(() => undefined);
}

// ---------- 轮询：后端会话负责与机器通讯（500ms ? / 700ms diagnose），前端只拉内存快照 ----------

let pollTimer = 0;
let stateInflightEpoch: number | null = null;

function beginUpdate(refValue: { value: string }) {
  refValue.value = `更新于 ${new Date().toLocaleTimeString("zh-CN", { hour12: false })}`;
}

function applySnapshot(data: any) {
  if (!data?.connected) {
    markDisconnected();
    return;
  }
  hasSessionIntent = true;
  if (data.status) {
    status.value = data.status;
    if (data.status_updated_at) beginUpdate(updatedAt);
  }
  if (data.diag) {
    diag.value = data.diag;
    diagUpdatedAt.value = `更新于 ${new Date().toLocaleTimeString("zh-CN", { hour12: false })}`;
  }
  // 偶发单次轮询超时不闪红「通讯异常」（Makera Studio 30s 心跳才判死）：连续 3 次失败或心跳超时再亮告警
  const bad = Number(data.poll_failures ?? 0) >= 3 || (data.heartbeat && !data.heartbeat.ok);
  statusError.value = bad ? String(data.comm_error || "机器心跳超时：超过 30 秒未收到数据") : "";
  diagError.value = data.diag ? "" : statusError.value;
  machineConfig.value = data.machine_config ?? machineConfig.value;
  deviceInfo.value = data.device_info ?? deviceInfo.value;
  sessionBusy.value = !!data.busy;
  currentOp.value = data.current_op ?? null;
  currentOpElapsedMs.value = Number(data.current_op_elapsed_ms ?? 0);
  currentOpProgress.value = data.current_op_progress ?? null;
  heartbeat.value = data.heartbeat ?? null;
  if (data.diagnose_polling !== undefined) diagnosePolling.value = Boolean(data.diagnose_polling);
}

/** 开关后台 diagnose 轮询（? 状态轮询不受影响）；关闭可减轻长指令或手动操作时的总线占用。 */
export async function setDiagnosePolling(enabled: boolean): Promise<boolean> {
  if (!connected.value) return false;
  const epoch = sessionEpoch;
  try {
    const data = await api<any>(`${CONNECT_API}/polling`, { method: "POST", body: { diagnose: enabled } });
    if (epoch !== sessionEpoch || !connected.value) return false;
    if (data.diagnose_polling !== undefined) diagnosePolling.value = Boolean(data.diagnose_polling);
    else applySnapshot(data);
    return true;
  } catch (error) {
    if (epoch !== sessionEpoch) return false;
    if (isNotConnected(error)) markDisconnected();
    toast((error as Error).message || "设置诊断轮询失败", "error");
    return false;
  }
}

/** 拉取后端会话缓存快照（纯内存读取，不向机器发帧）；同一 epoch 上一次未返回时跳过。 */
async function refreshStateForEpoch(epoch: number) {
  if (!connected.value || epoch !== sessionEpoch || stateInflightEpoch === epoch) return;
  stateInflightEpoch = epoch;
  try {
    const data = await api<any>(`${CONNECT_API}/state`);
    if (epoch !== sessionEpoch || !connected.value) return;
    applySnapshot(data);
  } catch (error) {
    if (epoch !== sessionEpoch || !connected.value) return;
    if (isNotConnected(error)) {
      markDisconnected();
      return;
    }
    statusError.value = (error as Error).message;
  } finally {
    if (stateInflightEpoch === epoch) stateInflightEpoch = null;
  }
}

/** 兼容旧调用：立即同步后端最新缓存快照（状态由会话后台 500ms 轮询机器持续更新）。 */
export async function refreshState(): Promise<void> {
  await refreshStateForEpoch(sessionEpoch);
}

/** 兼容旧调用：立即同步后端最新缓存快照（状态由会话后台 500ms 轮询机器持续更新）。 */
export async function refreshStatus(): Promise<void> {
  await refreshStateForEpoch(sessionEpoch);
}

/** 兼容旧调用：同步最新诊断缓存（后台 diagnose 轮询持续更新）。 */
export async function refreshDiag(): Promise<void> {
  await refreshStateForEpoch(sessionEpoch);
}

async function refreshAllForEpoch(epoch: number) {
  if (!connected.value || epoch !== sessionEpoch) return;
  try {
    const data = await api<any>(`${CONNECT_API}/refresh`, { method: "POST", body: {} });
    if (epoch !== sessionEpoch || !connected.value) return;
    applySnapshot(data);
  } catch (error) {
    if (epoch !== sessionEpoch || !connected.value) return;
    if (isNotConnected(error)) markDisconnected();
    else statusError.value = (error as Error).message;
  }
}

export async function refreshAll(): Promise<void> {
  await refreshAllForEpoch(sessionEpoch);
}

/**
 * 在共享会话上执行一条设备操作（不带页面级的日志/结果回显，由调用方自行处理）：
 * 返回是否成功与结果/错误信息；连接被断开（409）时顺带把页面置回未连接。
 * 成功后拉一次缓存快照并触发后端紧接一轮状态/诊断轮询，不再每次按钮点击额外发两条机器查询。
 */
export async function executeOp(op: string, params: Record<string, any>): Promise<{ ok: boolean; result?: any; message?: string }> {
  if (!connected.value) return { ok: false, message: "设备未连接：请先连接设备" };
  const epoch = sessionEpoch;
  try {
    const data = await api<{ result: any }>(`${CONNECT_API}/execute`, { method: "POST", body: { operation: op, params } });
    if (epoch !== sessionEpoch || !connected.value) return { ok: false, message: "连接会话已变化，本次结果已丢弃" };
    void refreshStateForEpoch(epoch);
    return { ok: true, result: data.result };
  } catch (error) {
    if (epoch !== sessionEpoch) return { ok: false, message: "连接会话已变化，本次结果已丢弃" };
    if (isNotConnected(error)) {
      markDisconnected();
      return { ok: false, message: "连接已断开，指令未执行" };
    }
    return { ok: false, message: (error as Error).message };
  }
}

// ---------- 生命周期：进页面引导（按路由访问去重）+ 离开释放 ----------

function ensureDefaults(): Promise<void> {
  if (!defaultsPromise) defaultsPromise = loadSavedDefaults().catch(() => undefined);
  return defaultsPromise;
}

export async function bootstrap(): Promise<void> {
  ensurePolling();
  if (!lifecycleListenersInstalled && typeof window !== "undefined") {
    lifecycleListenersInstalled = true;
    window.addEventListener("pagehide", release);
    // 从设备操控离开到其他页面时释放连接（手动控制/设备诊断/机器配置已合并为一页的三个标签，
    // 页内切换不走路由，连接自然保持；路由记录没有 name，按 path 判断）
    router.afterEach((to, from) => {
      const shared = new Set(["/device"]);
      if (shared.has(from.path) && !shared.has(to.path)) release();
      else if (!shared.has(from.path) && shared.has(to.path)) visitSeq += 1;
    });
  }
  if (bootstrapPromise && bootstrapVisit === visitSeq) return bootstrapPromise;
  released = false;
  const epoch = ++sessionEpoch;
  const visit = visitSeq;
  bootstrapVisit = visit;
  let promise: Promise<void>;
  promise = (async () => {
    try {
      await Promise.all([ensureDefaults(), loadPorts()]);
      if (epoch !== sessionEpoch || released) return;
      await restoreConnection(epoch);
    } catch (error) {
      if (epoch === sessionEpoch) {
        connecting.value = false;
        console.warn("初始化 Carvera 连接状态失败", error);
      }
    }
  })().finally(() => {
    if (bootstrapPromise === promise) bootstrapPromise = null;
  });
  bootstrapPromise = promise;
  return promise;
}

function ensurePolling() {
  if (pollTimer) return;
  pollTimer = window.setInterval(() => {
    void refreshState();
  }, 500);
}
