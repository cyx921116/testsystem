<script setup lang="ts">
/** 手动控制页：连接 Carvera 后查看 3D 机床模型与坐标、点动、下发规约指令、终端直发与执行日志。
 *  布局：顶部机器状态条 → 左（坐标 DRO + 点动）/ 中（3D 视图）/ 右（指令分组 + 状态格）→ 底部（终端 + 执行日志）。
 *  连接与状态/诊断轮询和设备诊断标签共享（stores/carveraConnection），页内切换不断开。
 *  坐标系按机床行业标准（ISO 841 右手笛卡尔）：+X 右、+Z 上、+Y 指向机内；A1S 上 X/Z 动刀架、Y 动工作台，
 *  所以 Y+ 是工作台向操作者前进——点动键一律按标准轴方向标注，小字说明实际移动的部件。 */
import { computed, defineAsyncComponent, nextTick, onMounted, onUnmounted, reactive, ref, watch } from "vue";
import { api } from "../lib/api";
import { PROBE_ZERO_HINT, carveraOperations, carveraParamSpecs, haltReasonText, manualOpGroups } from "../lib/constants";
import type { CarveraParamSpec } from "../lib/constants";
import { downloadText, fileTimestamp, formatTime } from "../lib/format";
import { loadCarveraFileOptions } from "../stores/carveraFiles";
import { openLocalFilePicker } from "../stores/modals";
import { toast } from "../stores/toast";
import type { OfflineSnapshot } from "../lib/cncModel/offline";
import CameraLiveView from "../components/CameraLiveView.vue";
import DeviceFileManager from "../components/DeviceFileManager.vue";
const CncModel = defineAsyncComponent(() => import("../components/CncModel3D.vue"));
import {
  baudrate, baudrates, bootstrap, canConnect, connect, connectSimulator, connection, connectionLabel, connected, connecting,
  connError, currentOp, currentOpElapsedMs, detectedPort, deviceInfo, diag, devices, disconnect, displayModel, executeOp, heartbeat,
  loadPorts, machineConfig, portLabel, portMissing, ports, portsLoading, portsMessage, productOptions, refreshAll, refreshState,
  saveSettings, scanDevices, scanMessage, scanning, selectedPort, selectedProduct, sessionBusy, status, statusError,
  transport, transports, usbDevices, wifiHost, wifiPort,
} from "../stores/carveraConnection";

// ---------- 常量：默认软限位（连接后由机器 /sd/config.txt 的 soft_endstop.*_min 覆盖）与 Makera Studio 点动步距 ----------
const CONNECT_API = "/api/manual/carvera";
const DEFAULT_TRAVEL = { x: 302, y: 212, z: 121 };
const TRAVEL = computed(() => {
  const min = machineConfig.value?.soft_endstop?.min;
  if (!min) return DEFAULT_TRAVEL;
  return {
    x: Math.abs(num(min.X)) || DEFAULT_TRAVEL.x,
    y: Math.abs(num(min.Y)) || DEFAULT_TRAVEL.y,
    z: Math.abs(num(min.Z)) || DEFAULT_TRAVEL.z,
  };
});
const travelRangeText = computed(() => `X −${TRAVEL.value.x}~0 · Y −${TRAVEL.value.y}~0 · Z −${TRAVEL.value.z}~0`);
// Makera Studio 手动点动盘步距档位：0.005 / 0.01 / 0.1 / 1 / 10（点动走 G91 G0 相对快速移动）
const STEP_OPTIONS = [0.005, 0.01, 0.1, 1, 10];
const PREFS_KEY = "pilot.manual.viewPrefs";

const f3 = (value: number) => (Math.abs(value) < 5e-4 ? 0 : value).toFixed(3);
const num = (value: unknown) => { const n = Number(value); return Number.isFinite(n) ? n : 0; };

// ---------- 坐标：机床 G53 / 工件 G54（未连接时跟随 3D 模型的离线预览） ----------
const offlineSnap = ref<OfflineSnapshot | null>(null);
const useOffline = computed(() => !connected.value && !!offlineSnap.value);
const mpos = computed<[number, number, number, number]>(() => {
  const o = offlineSnap.value;
  if (!connected.value && o) return o.mpos;
  const m = status.value?.mpos;
  return [num(m?.[0]), num(m?.[1]), num(m?.[2]), num(m?.[3])];
});
const wpos = computed<number[] | null>(() => {
  const o = offlineSnap.value;
  if (!connected.value && o) return o.wpos;
  return Array.isArray(status.value?.wpos) ? (status.value.wpos as unknown[]).map(num) : null;
});
const droFrame = ref<"m" | "w">((localStorage.getItem("pilot.manual.droFrame") === "w" ? "w" : "m"));
function setDroFrame(frame: "m" | "w") {
  droFrame.value = frame;
  localStorage.setItem("pilot.manual.droFrame", frame);
}
// 轴名后的小字是该轴「＋」方向的含义（标准轴方向）；A1S 的 X/Z 动刀架、Y 动工作台
const AXIS_META = [
  { axis: "X", color: "var(--fail)", unit: "mm", note: "＋刀架右移" },
  { axis: "Y", color: "var(--pass)", unit: "mm", note: "＋工作台前进" },
  { axis: "Z", color: "var(--running)", unit: "mm", note: "＋抬刀" },
  { axis: "A", color: "var(--text-3)", unit: "deg", note: "旋转轴" },
] as const;
const droRows = computed(() => AXIS_META.map((meta, index) => ({
  ...meta,
  machine: mpos.value[index],
  value: droFrame.value === "m" || !wpos.value ? mpos.value[index] : num(wpos.value?.[index]),
})));
const offsetText = computed(() => {
  if (!wpos.value) return "工件坐标系未设置（WPos 为空）";
  const o = mpos.value.map((v, i) => v - num(wpos.value?.[i]));
  return `G54 偏置 ${f3(o[0])} / ${f3(o[1])} / ${f3(o[2])}`;
});
const pct = (value: number, limit: number) => Math.max(0, Math.min(100, (-value / limit) * 100));
const dotLeft = computed(() => pct(mpos.value[0], TRAVEL.value.x));
const dotTop = computed(() => pct(mpos.value[1], TRAVEL.value.y));
const zTop = computed(() => pct(mpos.value[2], TRAVEL.value.z));
const busyLabel = computed(() => (currentOp.value ? (carveraOperations[currentOp.value] || currentOp.value) : ""));
const heartbeatBad = computed(() => Boolean(heartbeat.value && !heartbeat.value.ok));
const softLimitsEnabled = computed(() => machineConfig.value?.soft_endstop?.enabled !== false);

// ---------- 机器状态条 ----------
const stateText = computed(() => {
  if (!connected.value) return "未连接";
  return String(status.value?.state ?? "").trim() || (status.value ? "—" : "查询中…");
});
const stateClass = computed(() => {
  if (!connected.value) return "s-warn";
  const s = stateText.value;
  if (/alarm|error|halt/i.test(s)) return "s-alarm";
  if (/idle/i.test(s)) return "s-idle";
  return "s-move";
});
const toolNumber = computed(() => {
  const o = offlineSnap.value;
  if (useOffline.value && o) return o.tool;
  return num(status.value?.tool?.number ?? -1);
});
const toolText = computed(() => {
  const n = toolNumber.value;
  if (!status.value && !useOffline.value) return "—";
  if (n === 8888) return "激光 T8888";
  if (n === 9999) return "探针 T9999";
  return n > 0 ? `T${n}` : "空刀";
});
const feedText = computed(() => {
  const f = status.value?.feed;
  if (!f) return "—";
  const rate = f.target ?? f.current ?? 0;
  return `${Math.round(num(rate))} · ${Math.round(num(f.override ?? 100))}%`;
});
const rpmText = computed(() => {
  const o = offlineSnap.value;
  if (useOffline.value && o) return String(Math.round(o.rpm));
  return status.value?.spindle ? String(Math.round(num(status.value.spindle.current))) : "—";
});
const tempText = computed(() => {
  const s = status.value?.spindle;
  if (!s || (s.temp == null && s.cabinet_temp == null)) return "— / —";
  return `${s.temp == null ? "—" : Number(s.temp).toFixed(0)} / ${s.cabinet_temp == null ? "—" : Number(s.cabinet_temp).toFixed(0)}`;
});
const progress = computed(() => Math.max(0, Math.min(100, num(status.value?.progress?.percent))));
/** 探针电压读数 0 不是「测到 0 V」：机器上报的是 W:0.00——固件只在收到无线探针的电压上报时才更新这个字段 */
const probeVolt = computed(() => num(status.value?.probe_voltage));
const probeText = computed(() => (status.value?.probe_voltage == null ? "—" : probeVolt.value > 0 ? `${probeVolt.value.toFixed(2)} V` : "无数据"));
const statusTiles = computed(() => {
  const s = status.value;
  const laser = s?.laser?.mode ? (s.laser.on ? "输出中" : "模式开") : "关";
  const noProbe = s?.probe_voltage != null && probeVolt.value === 0;
  return [
    { label: "状态", value: stateText.value, cls: stateClass.value === "s-idle" ? "ok" : stateClass.value === "s-alarm" ? "warn" : "", title: "" },
    { label: "主轴倍率", value: s?.spindle ? `${Math.round(num(s.spindle.override ?? 100))}%` : "—", cls: "", title: "" },
    { label: "主轴温度", value: s?.spindle?.temp == null ? "—" : `${Number(s.spindle.temp).toFixed(0)} ℃`, cls: "", title: "" },
    { label: "柜内温度", value: s?.spindle?.cabinet_temp == null ? "—" : `${Number(s.spindle.cabinet_temp).toFixed(0)} ℃`, cls: "", title: "" },
    { label: "激光", value: s ? laser : "—", cls: s?.laser?.on ? "warn" : "", title: "" },
    { label: "探针电压", value: probeText.value, cls: noProbe ? "dim" : "", title: noProbe ? PROBE_ZERO_HINT : "无线探针电池电压（机器状态 W 字段）" },
    { label: "加工进度", value: s ? `${progress.value.toFixed(0)}%` : "—", cls: "", title: "" },
    { label: "进给倍率", value: s?.feed ? `${Math.round(num(s.feed.override ?? 100))}%` : "—", cls: "", title: "" },
  ];
});
const rawOpen = ref(false);

// ---------- 连接卡（未连接时盖在 3D 视图上） ----------
const connectOpen = ref(false);
const transportHint = computed(() => {
  if (transport.value === "usb") return "USB 直连（VID 303A / PID 4002，WinUSB）：插上即可，不需要 COM 口";
  if (transport.value === "serial") return "串口 COM 口：自动识别 MakeraZ1，也可手动指定";
  return "WiFi / TCP：按设备 IP + 端口连接，扫描自动填充";
});

async function onConnect() {
  if (await connect()) {
    connectOpen.value = false;
    appendLog(`连接 ${connectionLabel.value}`, "ok");
    toast(`已连接 ${connectionLabel.value}`, "success");
  } else if (connError.value) {
    appendLog(`连接失败\n→ ${connError.value.replace(/^连接失败：/, "")}`, "error");
    toast(connError.value, "error");
  }
}

async function onConnectSimulator() {
  if (await connectSimulator()) {
    connectOpen.value = false;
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

// ---------- 点动：步距点动走 jog（G91 G0）；连续点动按住时按进给速度分段走 move（G91 G1 F）并等到位 ----------
const jogStep = ref(1);
const jogCont = ref(false);
const jogFeed = ref(1000);
const jogBusy = ref<string | null>(null);
let holdStop: (() => void) | null = null;

async function jogOnce(axis: string, sign: 1 | -1) {
  const key = `${axis}${sign > 0 ? "+" : "-"}`;
  if (jogBusy.value) return;
  jogBusy.value = key;
  try {
    await execute("jog", { axis, distance: Number((jogStep.value * sign).toFixed(3)) }, { quiet: true, label: `点动 ${key} ${jogStep.value} mm` });
  } finally {
    if (jogBusy.value === key) jogBusy.value = null;
  }
}

function jogDown(axis: string, sign: 1 | -1, event: PointerEvent) {
  if (!jogCont.value || !connected.value || jogBusy.value) return;
  event.preventDefault();
  try { (event.currentTarget as HTMLElement).setPointerCapture(event.pointerId); } catch { /* 忽略：不支持指针捕获时靠 pointerup 停 */ }
  const key = `${axis}${sign > 0 ? "+" : "-"}`;
  let held = true;
  holdStop = () => { held = false; holdStop = null; };
  jogBusy.value = key;
  void (async () => {
    // 每段行程 ≈ 250 ms 的进给距离（不小于 0.5 mm），按住期间顺序下发；单次按住最多走 30 mm
    const seg = Math.max(0.5, Math.round(((jogFeed.value / 60) * 0.25) * 10) / 10);
    let sent = 0;
    while (held && sent < 30 && connected.value) {
      const ok = await execute("move", { axis, distance: Number((sign * seg).toFixed(2)), feed: jogFeed.value }, { quiet: true, label: `连续点动 ${key}` });
      sent += seg;
      if (!ok) break;
      await new Promise((resolve) => window.setTimeout(resolve, 40));
    }
    if (jogBusy.value === key) jogBusy.value = null;
  })();
}

function jogUp() {
  holdStop?.();
}

function onStopHold() {
  holdStop?.();
}

async function zeroWork(axes: string[]) {
  for (const axis of axes) {
    if (!(await execute("set_work_position", { axis, value: 0 }))) return;
  }
  toast(`工件坐标已清零：${axes.join(" ")}`, "success");
}

// ---------- 指令面板：分组 + 开关合并 ----------
const TAB_LABEL: Record<string, string> = {
  状态与查询: "状态", 加工控制: "加工", 运动与原点: "运动", 刀具: "刀具", 激光与探针: "激光·探针",
  主轴与辅助: "主轴·辅助", 探测与调平: "探测·调平", 文件管理: "文件", 网络与配置: "网络·配置",
};
interface ToggleSpec { key: string; label: string; hint?: string; on: string; off: string; state: (s: any, d: any) => boolean | null }
/** 成对的开关指令合并成一个切换行；状态优先取设备回读（diagnose/status），设备不回读的用本地记录 */
// 状态回读字段对齐 Makera Studio interface_config.json 的 diagnose 映射（S:0 主轴、F:0 主轴风扇、V:0 集尘、
// G:0 照明、G:3 外部输出、M:0 机舱风扇、D:0 A1S 吹气 / R:0 集尘机型吹气、T:0 对刀器供电、C:0 探针充电）
const TOGGLES: ToggleSpec[] = [
  { key: "spindle", label: "主轴", hint: "M3 / M5", on: "spindle_on", off: "spindle_off", state: (_s, d) => (d?.spindle?.on == null ? null : !!d.spindle.on) },
  { key: "light", label: "照明灯", on: "light_on", off: "light_off", state: (_s, d) => (d?.misc?.light == null ? null : !!d.misc.light) },
  {
    key: "air", label: "吹气", on: "air_blow_on", off: "air_blow_off",
    state: (_s, d) => {
      if (!d) return null;
      const a1s = String(displayModel.value || "").toUpperCase().includes("A1S");
      const v = a1s ? (d.diag_d ?? d.air) : (d.air ?? d.diag_d);
      return v == null ? null : Boolean(v);
    },
  },
  { key: "vacuum", label: "集尘", on: "vacuum_on", off: "vacuum_off", state: (_s, d) => (d?.vacuum?.on == null ? null : !!d.vacuum.on) },
  { key: "extOut", label: "外部输出", on: "ext_out_on", off: "ext_out_off", state: (_s, d) => (d?.misc?.ext_out == null ? null : !!d.misc.ext_out) },
  { key: "fan", label: "机舱风扇", on: "machine_fan_on", off: "machine_fan_off", state: (_s, d) => (d?.machinefan?.on == null ? null : !!d.machinefan.on) },
  { key: "spindleFan", label: "主轴风扇", on: "spindle_fan_on", off: "spindle_fan_off", state: (_s, d) => (d?.fan?.on == null ? null : !!d.fan.on) },
  { key: "beep", label: "蜂鸣器", on: "beep_on", off: "beep_off", state: (_s, d) => (d?.misc?.beep == null ? null : !!d.misc.beep) },
  { key: "toolSensor", label: "对刀器供电", on: "tool_sensor_power_on", off: "tool_sensor_power_off", state: (_s, d) => (d?.tool_sensor_pwr == null ? null : !!d.tool_sensor_pwr) },
  { key: "wpChange", label: "换刀供电", on: "wp_change_power_on", off: "wp_change_power_off", state: (_s, d) => (d?.probe_charge == null ? null : !!d.probe_charge) },
  { key: "timelapse", label: "自动延时录像", on: "timelapse_on", off: "timelapse_off", state: (s) => (s?.ext?.timelapse_auto == null ? null : !!s.ext.timelapse_auto) },
  { key: "laser", label: "激光模式", on: "laser_enter", off: "laser_exit", state: (s) => (s?.laser?.mode == null ? null : !!s.laser.mode) },
  { key: "laserTest", label: "激光测试模式", on: "laser_test_enter", off: "laser_test_exit", state: (s) => (s?.laser?.test == null ? null : !!s.laser.test) },
];
const toggleByOn: Record<string, ToggleSpec> = {};
const toggleByOff: Record<string, ToggleSpec> = {};
TOGGLES.forEach((t) => { toggleByOn[t.on] = t; toggleByOff[t.off] = t; });
/** 开关「开」默认参数对齐 Makera Studio interface_config.json：M3S10000、M811S20、M871S20、M801S20、M851S5 */
const TOGGLE_DEFAULTS: Record<string, Record<string, number>> = {
  spindle_on: { rpm: 10000 }, spindle_fan_on: { percent: 20 }, machine_fan_on: { percent: 20 },
  vacuum_on: { percent: 20 }, ext_out_on: { percent: 5 },
};
const localOn = reactive<Record<string, boolean>>({});
function toggleState(t: ToggleSpec): boolean {
  const s = t.state(status.value, diag.value);
  return s === null ? !!localOn[t.key] : s;
}
function toggleKnown(t: ToggleSpec): boolean {
  return t.state(status.value, diag.value) !== null;
}
async function runToggle(t: ToggleSpec) {
  if (!connected.value) {
    toast("设备未连接：请先连接设备", "error");
    return;
  }
  const next = !toggleState(t);
  localOn[t.key] = next;
  // 结果回显挂在「开」指令名下（切换行按 on 键渲染）；失败时撤销乐观本地态
  const ok = await execute(next ? t.on : t.off, undefined, { key: t.on });
  if (!ok) localOn[t.key] = !next;
}

const activeTab = ref(manualOpGroups[0].title);
const filter = ref("");
const groups = computed(() => {
  const kw = filter.value.trim().toLowerCase();
  const hit = (op: string) => !kw || op.toLowerCase().includes(kw) || (carveraOperations[op] || "").toLowerCase().includes(kw);
  const rowsOf = (ops: string[]) => {
    const rows: string[] = [];
    for (const op of ops) {
      const t = toggleByOn[op] || toggleByOff[op];
      if (t) { if (!rows.includes(t.on) && (hit(t.on) || hit(t.off))) rows.push(t.on); }
      else if (hit(op)) rows.push(op);
    }
    return rows;
  };
  if (!kw) return manualOpGroups.filter((group) => group.title === activeTab.value).map((group) => ({ title: group.title, ops: rowsOf(group.ops) }));
  return manualOpGroups.map((group) => ({ title: group.title, ops: rowsOf(group.ops) })).filter((group) => group.ops.length);
});

// ---------- 「文件」标签顶部的设备文件管理：浏览目录 / 新建文件夹 / 上传（组件常驻，切标签不丢上传任务） ----------
const fileManagerActive = computed(() => activeTab.value === "文件管理" && !filter.value.trim());
/** 文件管理里点选的文件：路径回填到下方下载 / 删除 / 重命名指令卡（只回填，执行仍由各自指令卡触发） */
function onFileSelect(path: string) {
  paramsOf("download_file").path = path;
  paramsOf("remove").path = path;
  paramsOf("rename").src = path;
}
function specsOf(op: string): CarveraParamSpec[] {
  return carveraParamSpecs[op] || [];
}

const results = reactive<Record<string, { text: string; kind: string }>>({});
const paramValues = reactive<Record<string, Record<string, any>>>({});
const OP_PARAM_DEFAULTS: Record<string, Record<string, any>> = {
  ...TOGGLE_DEFAULTS,
  // 手动会话默认超时只有 2000ms，文件传输握手/单帧给它 30s 起步，仍可在参数框改小或改大
  download_file: { timeout_ms: 30000 },
  upload_file: { timeout_ms: 30000 },
};
Object.entries(OP_PARAM_DEFAULTS).forEach(([op, defaults]) => { paramValues[op] = { ...defaults }; });

function paramsOf(op: string): Record<string, any> {
  if (!paramValues[op]) paramValues[op] = { ...(OP_PARAM_DEFAULTS[op] || {}) };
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

/** 执行一条手动指令：结果回显在指令行下方并写入执行日志，toast 即时反馈，随后刷新状态与诊断面板。返回是否成功。
 *  quiet：点动这类高频操作只记一行日志、不弹 toast、不占用指令行回显。 */
async function execute(op: string, params?: Record<string, any>, opts: { quiet?: boolean; label?: string; key?: string } = {}): Promise<boolean> {
  if (!connected.value) {
    toast("设备未连接：请先选择连接方式（串口 / USB / WiFi）并连接", "error");
    return false;
  }
  demoOn.value = false;   // 真机要动了：演示刀路让位给实际坐标
  const label = opts.label || carveraOperations[op] || op;
  const finalParams = params ?? collectParams(op);
  const key = opts.key || op;
  if (!opts.quiet) results[key] = { text: "执行中…", kind: "pending" };
  // 探针配对期间模型里探针快闪绿灯，成功后慢闪 5 下（设备不回读这个状态，按指令起止来）
  if (op === "probe_pair") probePairing.value = true;
  const outcome = await executeOp(op, finalParams);
  if (op === "probe_pair") {
    probePairing.value = false;
    if (outcome.ok) modelRef.value?.probePaired();
  }
  // 无线探针激光指示：设备不回读，指令成功后在模型里亮 20 秒
  if (op === "probe_laser_on" && outcome.ok) {
    probeLaserOn.value = true;
    window.clearTimeout(probeLaserTimer);
    probeLaserTimer = window.setTimeout(() => { probeLaserOn.value = false; }, 20000);
  }
  if (outcome.ok) {
    const text = opts.quiet ? "ok" : (resultFormatters[op] || formatResult)(outcome.result);
    if (!opts.quiet) results[key] = { text, kind: "ok" };
    appendLog(opts.quiet ? `${label} → ok` : `${label} ${formatParams(finalParams)}\n→ ${text}`, "ok");
    if (!opts.quiet) toast(`${label} → ${text.length > 60 ? `${text.slice(0, 60)}…` : text}`, "success");
    return true;
  }
  const message = outcome.message || "未知错误";
  const disconnected = message.startsWith("连接已断开");
  const busyHint = !disconnected && /^(设备正在归零|设备忙)/.test(message);
  if (!opts.quiet) results[key] = { text: disconnected ? "连接已断开" : busyHint ? message : `失败：${message}`, kind: busyHint ? "pending" : "error" };
  appendLog(`${label} ${opts.quiet ? "" : formatParams(finalParams)}\n→ ${disconnected ? "连接已断开，指令未执行" : busyHint ? message : `失败：${message}`}`.replace(" \n→", "\n→"), "error");
  toast(disconnected ? message : busyHint ? message : `${label} 失败：${message}`, disconnected || !busyHint ? "error" : "");
  return false;
}

// ---------- 终端：文本自动组帧 / HEX 原始帧 ----------
type SendMode = "text" | "hex";
const sendMode = ref<SendMode>("text");
const sendText = ref("");
const sendBusy = ref(false);
const sendPreview = reactive<{ kind: "" | "ok" | "error"; text: string; detail: any }>({ kind: "", text: "", detail: null });
let sendPreviewTimer = 0;
const termLines = reactive<{ kind: string; text: string }[]>([]);
const termBox = ref<HTMLElement | null>(null);
const termHist: string[] = [];
let termIdx = 0;

function clearSendPreview() {
  sendPreview.kind = "";
  sendPreview.text = "";
  sendPreview.detail = null;
}

/** 帧预览：输入变化后 300ms 调后端解析（只解析、不需要连接） */
async function loadSendPreview() {
  const data = sendText.value.trim();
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

watch([sendMode, sendText], () => {
  clearTimeout(sendPreviewTimer);
  sendPreviewTimer = window.setTimeout(loadSendPreview, 300);
});

function termPush(kind: string, text: string) {
  termLines.push({ kind, text });
  while (termLines.length > 160) termLines.shift();
  void nextTick(() => { if (termBox.value) termBox.value.scrollTop = termBox.value.scrollHeight; });
}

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

/** 未连接设备时终端是离线预览：文本 G 代码只在 3D 模型里走（? 查询、$H 回零、M3 S12000、M6 T5 换刀…），不下发设备。
 *  返回是否受理。 */
function runOffline(data: string): boolean {
  demoOn.value = false;   // 终端里发离线指令：演示刀路让位给实际 G 代码
  const reply = modelRef.value?.runOffline?.(data) ?? null;
  termPush("in", data);
  termHist.push(data); termIdx = termHist.length;
  if (reply === null) {
    termPush("err", "3D 模型还没就绪：离线预览要等机床模型加载完（或当前环境不支持 WebGL）");
    return false;
  }
  // 空串表示已受理进异步队列（运动/换刀完成或失败后经 term 事件回执），不是错误
  if (reply) termPush(/^(?:error|报警)/m.test(reply) ? "err" : "rx", reply);
  return true;
}

async function sendCommand() {
  const data = sendText.value.trim();
  if (!connected.value) {
    if (!data) return;
    if (sendMode.value !== "text") { termPush("err", "离线预览只支持文本指令：连接设备后才能直发 HEX 帧"); return; }
    sendText.value = "";
    runOffline(data);
    return;
  }
  if (!data || sendBusy.value) return;
  const mode = sendMode.value;
  const params = mode === "text" ? { command: data } : { frame: data, timeout_ms: 2000 };
  termPush("in", data);
  termHist.push(data); termIdx = termHist.length;
  sendText.value = "";
  sendBusy.value = true;
  const outcome = await executeOp(mode === "text" ? "raw" : "raw_frame", params);
  sendBusy.value = false;
  if (outcome.ok) {
    const text = formatSendResult(outcome.result);
    termPush("rx", text);
    appendLog(`下发指令（${mode === "text" ? "文本" : "HEX 帧"}） ${data.length > 120 ? `${data.slice(0, 120)}…` : data}\n→ ${text}`, "ok");
    if (mode === "text") void refreshState();
    return;
  }
  const message = outcome.message || "未知错误";
  termPush("err", message);
  appendLog(`下发指令失败：${message}`, "error");
  toast(`下发失败：${message}`, "error");
}

/** 粘贴多行程序：未连接时整段交给离线预览；连接设备时保持原样（整段文本作为一条指令下发） */
function onTermPaste(event: ClipboardEvent) {
  if (connected.value) return;
  const text = event.clipboardData?.getData("text") ?? "";
  if (!/\r?\n/.test(text.trim())) return;
  event.preventDefault();
  runOffline(text.split(/\r?\n/).map((s) => s.trim()).filter(Boolean).join("\n"));
}

function sendChip(command: string) {
  sendMode.value = "text";
  sendText.value = command;
  void sendCommand();
}

function onTermKey(event: KeyboardEvent) {
  if (event.key === "ArrowUp" && termHist.length) {
    event.preventDefault();
    termIdx = Math.max(0, termIdx - 1);
    sendText.value = termHist[termIdx];
  } else if (event.key === "ArrowDown" && termHist.length) {
    event.preventDefault();
    termIdx = Math.min(termHist.length, termIdx + 1);
    sendText.value = termHist[termIdx] || "";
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

/** 「状态与查询」结构化应答的摘要格式化。 */
function formatStatusSummary(s: any): string {
  if (!s || typeof s !== "object") return formatResult(s);
  const parts = [s.state || "—"];
  if (s.progress) parts.push(`进度 ${s.progress.percent ?? 0}% · 第 ${s.progress.line ?? 0} 行 · 剩余 ${s.progress.remaining_s ?? 0}s`);
  if (Array.isArray(s.wpos)) parts.push(`工件坐标 X${Number(s.wpos[0]).toFixed(3)} Y${Number(s.wpos[1]).toFixed(3)} Z${Number(s.wpos[2]).toFixed(3)}`);
  if (s.tool) parts.push(`刀具 T${s.tool.number ?? "—"}`);
  if (s.spindle) parts.push(`主轴 ${s.spindle.current ?? 0} rpm（${s.spindle.override ?? 100}%）`);
  if (s.feed) parts.push(`进给倍率 ${s.feed.override ?? 100}%`);
  if (s.laser) parts.push(`激光 ${s.laser.mode ? (s.laser.on ? "输出中" : "模式开") : "关"}`);
  if (s.probe_voltage !== undefined) parts.push(`探针 ${s.probe_voltage} V`);
  if (s.halt_reason) parts.push(`停机原因 ${haltReasonText(s.halt_reason)}`);
  return parts.join(" ｜ ");
}

function formatDiagnoseSummary(d: any): string {
  if (!d || typeof d !== "object") return formatResult(d);
  const onOff = (value: unknown) => (value ? "开" : "关");
  const parts = [];
  if (d.spindle) parts.push(`主轴 ${onOff(d.spindle.on)}${d.spindle.rpm != null ? ` ${d.spindle.rpm} rpm` : ""}`);
  if (d.laser) parts.push(`激光 ${onOff(d.laser.on)}${d.laser.power != null && d.laser.on ? ` ${d.laser.power}%` : ""}`);
  if (d.vacuum) parts.push(`集尘 ${onOff(d.vacuum.on)}`);
  if (d.fan) parts.push(`风扇 ${onOff(d.fan.on)}`);
  if (d.misc) parts.push(`灯 ${onOff(d.misc.light)} · 蜂鸣 ${onOff(d.misc.beep)}`);
  if (d.estop !== undefined) parts.push(`急停 ${d.estop ? "已触发" : "正常"}`);
  if (d.rssi !== undefined) parts.push(`WiFi ${d.rssi} dBm`);
  return parts.length ? parts.join(" ｜ ") : formatResult(d);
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
  if (info.total_power_on !== undefined) parts.push(`累计开机 ${Math.round(Number(info.total_power_on) / 3600)} h`);
  if (info.total_running !== undefined) parts.push(`累计加工 ${Math.round(Number(info.total_running) / 3600)} h`);
  return parts.length ? parts.join(" ｜ ") : formatResult(info);
}

const resultFormatters: Record<string, (result: any) => string> = {
  status: formatStatusSummary,
  diagnose: formatDiagnoseSummary,
  model_info: formatModelSummary,
  sys_time_info: formatSysTimeSummary,
};

// ---------- 执行日志 ----------
const logText = ref("");

/** 追加一条执行日志（最多保留 400 行，新的在顶部）。 */
function appendLog(text: string, kind: string) {
  const time = new Date().toLocaleTimeString("zh-CN", { hour12: false });
  const prefix = kind === "error" ? "✕" : "✓";
  logText.value = `[${time}] ${prefix} ${text}\n\n${logText.value}`.split("\n").slice(0, 400).join("\n");
}

function downloadExecLog() {
  downloadText(`carvera-exec-${fileTimestamp()}.log`, logText.value);
}

// ---------- 3D 视图偏好（本机记忆） ----------
const prefs = reactive<{ shell: "glass" | "hidden" | "solid"; axes: boolean; trail: boolean; follow: boolean; camera: boolean }>({
  shell: "glass", axes: true, trail: true, follow: false, camera: false,
});
try {
  Object.assign(prefs, JSON.parse(localStorage.getItem(PREFS_KEY) || "{}") || {}, { camera: false });
} catch { /* 本地记录损坏时用默认值 */ }
watch(prefs, () => localStorage.setItem(PREFS_KEY, JSON.stringify({ ...prefs, camera: false })));
const viewName = ref("iso");
const viewTick = ref(0);
const clearSeq = ref(0);
function setView(name: string) {
  viewName.value = "";
  viewTick.value += 1;
  void nextTick(() => { viewName.value = name; });
}
const viewProp = computed(() => `${viewName.value}#${viewTick.value}`);

// ---------- 3D：回正 / 演示刀路 / 取景时避开的工具条与图例 ----------
interface ModelApi { reset: () => void; runOffline: (text: string) => string | null; probePaired: () => void }
const modelRef = ref<ModelApi | null>(null);
const modelReady = ref(false);
/** 演示刀路：在模型里走一遍完整联动（台面进出 ↔ TOOLLOCKER 刀盒盖开合 → ATC 取放刀 + 对刀器 → 切样件画刀路 →
 *  取放无线探针点台面），不下发设备，未连接也能看；机器在动或发了任何指令就自动退出 */
const demoOn = ref(false);
const machineBusy = computed(() => /run|hold|jog|home/i.test(stateText.value) || !!jogBusy.value);
watch(machineBusy, (busy) => { if (busy) demoOn.value = false; });
const vtEl = ref<HTMLElement | null>(null);
const legendEl = ref<HTMLElement | null>(null);
const padTop = ref(84);
const padBottom = ref(96);
let padObserver: ResizeObserver | null = null;
/** 工具条 / 图例盖在画布上下沿：量出高度交给 3D 组件，模型居中与取景都避开这两块 */
function measurePads() {
  padTop.value = (vtEl.value?.offsetHeight || 0) + 22;
  padBottom.value = (legendEl.value?.offsetHeight || 0) + 26;
}

/** 摄像头走设备 WiFi 通道：TCP 连接时直接用连接的 IP，否则用「设备 IP」输入框 */
const cameraHost = computed(() => (connection.value.transport === "tcp" && connection.value.host ? connection.value.host : wifiHost.value.trim()));
/** 机载摄像头小窗：双击画面放大到视图区正中的大画面（不跳页、不改布局），再双击 / Esc / 点遮罩还原成小窗 */
const pipBig = ref(false);
function togglePipBig() { if (cameraHost.value) pipBig.value = !pipBig.value; }
function onPipKey(event: KeyboardEvent) { if (event.key === "Escape" && pipBig.value) pipBig.value = false; }
watch(pipBig, (big) => { if (big) window.addEventListener("keydown", onPipKey); else window.removeEventListener("keydown", onPipKey); });
watch(() => prefs.camera, (on) => { if (!on) pipBig.value = false; });
const laserOn = computed(() => !!status.value?.laser?.on);
const fanOn = computed(() => (diag.value?.fan?.on == null ? null : !!diag.value.fan.on));
const lightOn = computed(() => (diag.value?.misc?.light == null ? null : !!diag.value.misc.light));

// ---------- 3D 模型联动：各开关取上面同一套回读（设备没回读的沿用本地记录），模型里哪个亮着就带标注 ----------
const linkState = (key: string): boolean => { const t = TOGGLES.find((x) => x.key === key); return t ? toggleState(t) : false; };
const spindleOn = computed(() => (diag.value?.spindle?.on == null ? null : !!diag.value.spindle.on));
const beepOn = computed(() => !!diag.value?.misc?.beep);
const laserModeOn = computed(() => !!status.value?.laser?.mode || toolNumber.value === 8888);
const laserTestOn = computed(() => !!status.value?.laser?.test);
/** 状态灯按键的颜色跟随机器状态 */
const modelState = computed(() => {
  const s = stateText.value;
  return /alarm|error|halt/i.test(s) ? "alarm" : /hold/i.test(s) ? "hold" : /home/i.test(s) ? "home" : /run|jog/i.test(s) ? "run" : "idle";
});
/** 罩门（模拟）：只在模型里开合蛤式罩门，不下发设备（实机的罩门是手动开的） */
const doorSim = ref(false);
/** 探针配对 / 激光指示：设备不回读这两个状态，按指令起止在模型里示意 */
const probePairing = ref(false);
const probeLaserOn = ref(false);
let probeLaserTimer = 0;
function onModelTerm(text: string, kind: string) { termPush(kind || "rx", text); }
function onModelLog(text: string, kind: "ok" | "error" | "info") { appendLog(text, kind === "error" ? "error" : "ok"); }

const VIEW_LABEL: Record<string, string> = { iso: "等轴测", front: "前", top: "俯", left: "左" };
const QUICK_COMMANDS = ["?", "$H", "M3 S12000", "M5", "G92 X0 Y0 Z0", "G0 Z5", "G53 G0 X-150 Y-100 Z-10", "M999"];

// 坐标与状态由共享仓库每 500ms 拉一次后端缓存快照驱动（机器侧 ? 轮询在会话里常驻），页内不再另开轮询定时器

onMounted(() => {
  connectOpen.value = !connected.value;
  void nextTick(measurePads);
  padObserver = new ResizeObserver(measurePads);
  if (vtEl.value) padObserver.observe(vtEl.value);
  if (legendEl.value) padObserver.observe(legendEl.value);
  void bootstrap().then(() => { connectOpen.value = !connected.value; });
});
onUnmounted(() => {
  window.clearTimeout(sendPreviewTimer);
  window.clearTimeout(probeLaserTimer);
  window.removeEventListener("keydown", onPipKey);
  padObserver?.disconnect();
  onStopHold();
});
</script>

<template>
  <div class="mk-root">
    <div class="mk-page">
      <!-- 机器状态条 -->
      <div class="mk-mbar">
        <button type="button" class="mk-pill mk-conn" :class="{ bad: !connected, warn: connected && statusError }" :title="connected ? `更换 / 断开连接（后台轮询：? 500ms · diagnose 700ms；最后收包 ${heartbeat ? (heartbeat.age_ms / 1000).toFixed(1) : '—'}s 前）` : '连接设备'" @click="connectOpen = true">
          <i />{{ connected ? connectionLabel : "未连接" }}<template v-if="connected && displayModel"> · {{ displayModel }}</template>
        </button>
        <span class="mk-state" :class="stateClass" aria-live="polite">{{ stateText }}</span>
        <span class="mk-m"><b>T</b><span>{{ toolText }}</span></span>
        <span class="mk-m mk-hide"><b>F</b><span>{{ feedText }}</span></span>
        <span class="mk-m"><b>S</b><span>{{ rpmText }}</span> rpm</span>
        <span class="mk-m mk-hide"><b>温度</b><span>{{ tempText }}</span> ℃</span>
        <span class="mk-m mk-hide"><b>进度</b><span>{{ progress.toFixed(0) }}%</span></span>
        <span class="sp" />
        <span v-if="sessionBusy" class="mk-pill warn" title="指令在设备上执行中；点动等操作请等其完成，急停可随时下发">执行中：{{ busyLabel }} · {{ (currentOpElapsedMs / 1000).toFixed(1) }}s</span>
        <span v-if="heartbeatBad" class="mk-pill bad" :title="`超过 ${heartbeat?.timeout_ms ? heartbeat.timeout_ms / 1000 : 30}s 未收到机器数据`">心跳超时</span>
        <span v-else-if="connected && statusError" class="mk-pill bad mk-hide">{{ statusError }}</span>
        <button type="button" class="btn btn-secondary btn-small" :disabled="!connected" title="立即查询一次 ? 状态与 diagnose 诊断" @click="refreshAll">刷新</button>
        <template v-if="connected">
          <button type="button" class="btn btn-secondary btn-small" @click="onDisconnect">断开</button>
        </template>
        <button type="button" class="btn btn-secondary btn-small" :disabled="!connected" title="进给保持 !（0xA1，固件接收层立即处理）" @click="execute('hold', {})">暂停 !</button>
        <button type="button" class="btn btn-secondary btn-small" :disabled="!connected" title="循环启动 / 解除保持 ~（0xA1）" @click="execute('resume_hold', {})">恢复 ~</button>
        <button type="button" class="btn btn-primary btn-small" :disabled="!connected || sessionBusy" @click="execute('home', {})">回零 $H</button>
        <button type="button" class="btn btn-secondary btn-small" :disabled="!connected" @click="execute('unlock', {})">解锁 $X</button>
        <button type="button" class="btn btn-danger btn-small mk-estop" :disabled="!connected" title="实时急停 0x18（不等待长指令结束，立即写入）" @click="execute('estop', {})">急停</button>
      </div>

      <div class="mk-grid">
        <!-- 左：坐标 + 点动 -->
        <div class="mk-left">
          <section class="mk-panel" aria-label="坐标">
            <div class="mk-ph"><span class="eb">DRO</span>坐标<span class="sp" />
              <div class="mk-seg" role="group" aria-label="坐标基准">
                <button type="button" :class="{ on: droFrame === 'm' }" @click="setDroFrame('m')">机床 G53</button>
                <button type="button" :class="{ on: droFrame === 'w' }" @click="setDroFrame('w')">工件 G54</button>
              </div>
            </div>
            <div class="mk-pb">
              <div class="mk-dro">
                <template v-for="row in droRows" :key="row.axis">
                  <span class="mk-ax" :style="{ color: row.color }">{{ row.axis }}</span>
                  <span class="mk-val" :class="{ dim: row.axis === 'A' }">{{ f3(row.value) }}</span>
                  <span class="mk-u">{{ row.unit }}</span>
                  <span class="mk-note">{{ row.note }}</span>
                </template>
              </div>
              <div class="mk-off">{{ offsetText }}</div>
            </div>
          </section>

          <section class="mk-panel" aria-label="点动">
            <div class="mk-ph"><span class="eb">JOG</span>点动<span class="sp" /><span class="mk-ph-hint">{{ softLimitsEnabled ? "软限位已启用 · 超限预检拦截" : "软限位关" }} · 步距 mm（A °）</span></div>
            <div class="mk-seg grow" role="group" aria-label="步距">
                <button v-for="s in STEP_OPTIONS" :key="s" type="button" :class="{ on: !jogCont && jogStep === s }" @click="jogCont = false; jogStep = s">{{ s }}</button>
                <button type="button" :class="{ on: jogCont }" title="按住持续移动（按进给速度分段走，松开即停，单次最多 30 mm）" @click="jogCont = !jogCont">连续</button>
            </div>
            <div class="mk-pb">
              <div class="mk-jog">
                <div class="mk-pad">
                  <span />
                  <button type="button" class="mk-jb" :class="{ hold: jogBusy === 'Y+' }" :disabled="!connected" title="Y+ · 工作台前进（向操作者）" @pointerdown="jogDown('Y', 1, $event)" @pointerup="jogUp" @pointercancel="jogUp" @lostpointercapture="jogUp" @click="!jogCont && jogOnce('Y', 1)"><b>Y+</b><small>工作台前进</small></button>
                  <span />
                  <button type="button" class="mk-jb" :class="{ hold: jogBusy === 'X-' }" :disabled="!connected" title="X− · 刀架左移" @pointerdown="jogDown('X', -1, $event)" @pointerup="jogUp" @pointercancel="jogUp" @lostpointercapture="jogUp" @click="!jogCont && jogOnce('X', -1)"><b>X−</b><small>刀架左移</small></button>
                  <div class="mk-mini" title="俯视工件（原点右上后角）：亮点 = 刀具在工件上的位置">
                    <em>0</em><i :style="{ left: `${dotLeft}%`, top: `${dotTop}%` }" />
                  </div>
                  <button type="button" class="mk-jb" :class="{ hold: jogBusy === 'X+' }" :disabled="!connected" title="X+ · 刀架右移" @pointerdown="jogDown('X', 1, $event)" @pointerup="jogUp" @pointercancel="jogUp" @lostpointercapture="jogUp" @click="!jogCont && jogOnce('X', 1)"><b>X+</b><small>刀架右移</small></button>
                  <span />
                  <button type="button" class="mk-jb" :class="{ hold: jogBusy === 'Y-' }" :disabled="!connected" title="Y− · 工作台后退（远离操作者）" @pointerdown="jogDown('Y', -1, $event)" @pointerup="jogUp" @pointercancel="jogUp" @lostpointercapture="jogUp" @click="!jogCont && jogOnce('Y', -1)"><b>Y−</b><small>工作台后退</small></button>
                  <span />
                </div>
                <div class="mk-zr">
                  <button type="button" class="mk-jb" :class="{ hold: jogBusy === 'Z+' }" :disabled="!connected" title="Z+ · 抬刀" @pointerdown="jogDown('Z', 1, $event)" @pointerup="jogUp" @pointercancel="jogUp" @lostpointercapture="jogUp" @click="!jogCont && jogOnce('Z', 1)"><b>Z+</b><small>抬刀</small></button>
                  <div class="mk-zbar" :title="`Z 行程 −${TRAVEL.z} ~ 0`"><i :style="{ top: `${zTop}%` }" /></div>
                  <button type="button" class="mk-jb" :class="{ hold: jogBusy === 'Z-' }" :disabled="!connected" title="Z− · 下刀" @pointerdown="jogDown('Z', -1, $event)" @pointerup="jogUp" @pointercancel="jogUp" @lostpointercapture="jogUp" @click="!jogCont && jogOnce('Z', -1)"><b>Z−</b><small>下刀</small></button>
                </div>
              </div>
              <div class="mk-arow">
                <span class="mk-ax" style="color: var(--text-3)">A</span>
                <span class="mk-range" style="flex: 1"><b>F <span>{{ jogFeed }}</span></b>
                  <input v-model.number="jogFeed" type="range" min="100" max="3000" step="50" aria-label="连续点动进给 mm/min">
                  <span>mm/min</span>
                </span>
                <span class="mk-ajog">
                  <button type="button" :class="{ hold: jogBusy === 'A-' }" :disabled="!connected" title="A−" @click="jogOnce('A', -1)">−</button>
                  <button type="button" :class="{ hold: jogBusy === 'A+' }" :disabled="!connected" title="A+" @click="jogOnce('A', 1)">＋</button>
                </span>
              </div>
              <div class="mk-orig">
                <button type="button" class="btn btn-secondary btn-small" :disabled="!connected" @click="execute('goto', { target: 'clearance' })">回间隙位<small>G53</small></button>
                <button type="button" class="btn btn-secondary btn-small" :disabled="!connected" @click="execute('goto', { target: 'work_origin' })">回工件原点<small>G54</small></button>
                <button type="button" class="btn btn-secondary btn-small" :disabled="!connected" @click="zeroWork(['X', 'Y', 'Z'])">设工件原点<small>G10 L20</small></button>
                <button type="button" class="btn btn-secondary btn-small" :disabled="!connected" @click="zeroWork(['Z'])">工件 Z 清零<small>G10 L20</small></button>
              </div>
            </div>
          </section>
        </div>

        <!-- 中：3D 视图 -->
        <section class="mk-view" aria-label="机床 3D 视图">
          <CncModel
            ref="modelRef"
            class="mk-model"
            :x="mpos[0]" :y="mpos[1]" :z="mpos[2]" :a="mpos[3]" :wpos="wpos"
            :rpm="num(status?.spindle?.current)" :tool="toolNumber" :laser="laserOn" :light="lightOn" :fan="fanOn"
            :shell="prefs.shell" :axes="prefs.axes" :trail="prefs.trail" :follow="prefs.follow" :connected="connected"
            :view="viewProp" :clear-seq="clearSeq" :demo="demoOn" :pad-top="padTop" :pad-bottom="padBottom"
            :spindle-on="spindleOn" :air="linkState('air')" :vacuum="linkState('vacuum')" :ext-out="linkState('extOut')"
            :machine-fan="linkState('fan')" :beep="beepOn" :tool-sensor-power="linkState('toolSensor')"
            :probe-charge="linkState('wpChange')" :timelapse="linkState('timelapse')" :laser-mode="laserModeOn" :laser-test="laserTestOn"
            :probe-pairing="probePairing" :probe-laser="probeLaserOn" :state-name="modelState" :door="doorSim"
            @term="onModelTerm" @log="onModelLog" @offline="offlineSnap = $event" @demo-end="demoOn = false" @ready="modelReady = $event"
          />
          <div ref="vtEl" class="mk-vt">
            <div>
              <div class="mk-seg glass" role="group" aria-label="视角">
                <button v-for="v in ['iso', 'front', 'top', 'left']" :key="v" type="button" :class="{ on: viewName === v }" @click="setView(v)">{{ VIEW_LABEL[v] }}</button>
              </div>
              <div class="mk-seg glass" role="group" aria-label="外壳">
                <button type="button" :class="{ on: prefs.shell === 'glass' }" @click="prefs.shell = 'glass'">外壳半透明</button>
                <button type="button" :class="{ on: prefs.shell === 'hidden' }" @click="prefs.shell = 'hidden'">隐藏外壳</button>
                <button type="button" :class="{ on: prefs.shell === 'solid' }" @click="prefs.shell = 'solid'">实体外壳</button>
              </div>
            </div>
            <div>
              <button type="button" class="mk-tg" :class="{ on: prefs.axes }" @click="prefs.axes = !prefs.axes">坐标系</button>
              <button type="button" class="mk-tg" :class="{ on: prefs.trail }" title="机器在工件零平面以下（工件 Z ≤ 0）走过的路径画在台面上；机器跑程序时画出来的就是实际刀路" @click="prefs.trail = !prefs.trail">刀路</button>
              <button type="button" class="mk-tg" :class="{ on: prefs.follow }" title="刀尖快出画面时镜头才跟着挪；关掉即回到默认视角" @click="prefs.follow = !prefs.follow">跟随刀尖</button>
              <button type="button" class="mk-tg" :class="{ on: prefs.camera }" @click="prefs.camera = !prefs.camera">摄像头</button>
              <button type="button" class="mk-tg act" title="回到默认视角，模型放回画面中央（双击画面同样回正）" @click="modelRef?.reset()">⟲ 回正</button>
              <button type="button" class="mk-tg act" :class="{ on: demoOn }" :disabled="machineBusy" title="只在 3D 模型里走完整联动演示（不下发设备，未连接也能看）：台面进出开合刀盒盖 → 取刀 T5 并对刀 → 合盖切样件画刀路 → 放回 → 取无线探针点台面 → 放回" @click="demoOn = !demoOn">▶ 演示刀路</button>
              <button type="button" class="mk-tg act" :class="{ on: doorSim }" title="罩门（模拟）：只在 3D 模型里开合蛤式罩门，不下发设备（实机的罩门是手动开的）" @click="doorSim = !doorSim">罩门（模拟）</button>
              <!-- 演示提示跟在按钮后面随工具条换行：不飘在画面上挡模型，也不会压到坐标读数 -->
              <span v-if="demoOn" class="mk-demo">只在模型里走，不下发设备 · 发任何点动或指令即退出</span>
            </div>
          </div>
          <div ref="legendEl" class="mk-legend">
            <div><i class="ax x" />X+ 刀架右移 · <i class="ax y" />Y+ 工作台前进 · <i class="ax z" />Z+ 抬刀（右手笛卡尔 ISO 841）</div>
            <div><i class="cy" />刀尖 · 机床原点在回零位（右上后角 + Z 顶），行程域为负：{{ travelRangeText }}</div>
            <div><i class="cy hollow" />刀具可达范围 300×200（随工作台）· <i class="or" />刀库区（后 60 mm）与工件原点 G54 · <i class="tr" />刀路（工件 Z ≤ 0 的路径）</div>
          </div>
          <button type="button" class="mk-lnk mk-clear" title="清空刀路轨迹" :disabled="!prefs.trail" @click="clearSeq += 1">清空刀路</button>

          <!-- 连接卡：未连接 / 更换连接 -->
          <div v-if="connectOpen" class="mk-connect-back">
            <div class="mk-connect">
              <div class="mk-ch"><div><span class="eb">CONNECTION</span><h2>{{ connected ? "当前连接" : "连接设备" }}</h2></div>
                <button type="button" class="btn btn-ghost btn-small" @click="connectOpen = false">{{ connected ? "收起" : "稍后连接，先看模型" }}</button>
              </div>
              <div class="mk-cb">
                <template v-if="!connected">
                  <div class="mk-field"><label>产品型号</label>
                    <select v-model="selectedProduct" class="mk-ctl" :disabled="connecting" aria-label="连接的产品型号" @change="saveSettings">
                      <option value="">未指定产品</option>
                      <option v-if="selectedProduct && !productOptions.includes(selectedProduct)" :value="selectedProduct">{{ selectedProduct }}（不在产品主数据里）</option>
                      <option v-for="model in productOptions" :key="model" :value="model">{{ model }}</option>
                    </select>
                  </div>
                  <div class="mk-field"><label>连接方式</label>
                    <div class="mk-seg wide" role="tablist" aria-label="连接方式">
                      <button v-for="[value, label] in transports" :key="value" type="button" role="tab" :class="{ on: transport === value }" :aria-selected="transport === value" :disabled="connecting" @click="transport = value">{{ label }}</button>
                    </div>
                    <small>{{ transportHint }}</small>
                  </div>
                  <template v-if="transport === 'serial'">
                    <div class="mk-field"><label>串口</label>
                      <div class="mk-pick">
                        <select v-model="selectedPort" class="mk-ctl" :disabled="connecting" aria-label="串口">
                          <option value="">自动识别 MakeraZ1{{ detectedPort ? `（${detectedPort}）` : "" }}</option>
                          <option v-if="portMissing" :value="selectedPort">{{ selectedPort }}（本次未检测到）</option>
                          <option v-for="item in ports" :key="item.device" :value="item.device">{{ portLabel(item) }}{{ item.device === detectedPort ? "（MakeraZ1）" : "" }}</option>
                        </select>
                        <button type="button" class="btn btn-secondary btn-small" :disabled="portsLoading || connecting" @click="loadPorts">刷新</button>
                      </div>
                      <small v-if="detectedPort">已识别 MakeraZ1：{{ detectedPort }}（选「自动识别」即可，换 USB 口也不用改）</small>
                      <small v-else-if="usbDevices.length">检测到 {{ usbDevices.map((item) => item.name).join("、") }}，但它不是串口（WinUSB/厂商自定义）——请切「USB」直连，或在设备管理器「端口 (COM 和 LPT)」下确认 COM 口</small>
                      <small v-else>未识别到 MakeraZ1：确认 USB 已插好（可切「USB」直连），或手动选择串口</small>
                    </div>
                    <div class="mk-field"><label>波特率</label>
                      <select v-model.number="baudrate" class="mk-ctl" :disabled="connecting" aria-label="波特率">
                        <option v-for="rate in baudrates" :key="rate" :value="rate">{{ rate }}</option>
                      </select>
                    </div>
                  </template>
                  <div v-else-if="transport === 'tcp'" class="mk-field"><label>设备 IP / TCP 端口</label>
                    <div class="mk-pick">
                      <input v-model="wifiHost" class="mk-ctl" list="carvera-wifi-devices" placeholder="扫描选择或直接填写" spellcheck="false" :disabled="connecting" aria-label="设备 IP">
                      <input v-model.number="wifiPort" class="mk-ctl port" type="number" min="1" max="65535" :disabled="connecting" aria-label="TCP 端口">
                      <button type="button" class="btn btn-secondary btn-small" :disabled="scanning || connecting" @click="scanDevices">{{ scanning ? "扫描中…" : "扫描" }}</button>
                    </div>
                    <small>WiFi 通道：扫描局域网内的 Makera 设备后自动填充 IP</small>
                    <datalist id="carvera-wifi-devices">
                      <option v-for="device in devices" :key="device.ip" :value="device.ip">{{ device.name }}{{ device.busy ? "（忙）" : "" }}</option>
                    </datalist>
                  </div>
                  <p v-if="connError" class="mk-msg bad">{{ connError }}</p>
                  <p v-else-if="scanMessage" class="mk-msg run">{{ scanMessage }}</p>
                  <p v-else-if="portsMessage && transport === 'serial'" class="mk-msg run">{{ portsMessage }}</p>
                  <p class="mk-hint">连接整机的 MakeraZ1 接口后下发指令；无设备时可用内置仿真验证流程。</p>
                  <div class="mk-acts">
                    <button type="button" class="btn btn-primary" :disabled="!canConnect" @click="onConnect">{{ connecting ? "连接中…" : "连接" }}</button>
                    <button type="button" class="btn btn-secondary" :disabled="connecting" @click="onConnectSimulator">内置仿真</button>
                  </div>
                </template>
                <template v-else>
                  <p class="mk-hint">
                    当前连接：<b>{{ connectionLabel }}</b><template v-if="displayModel"> · {{ displayModel }}</template><br>
                    <template v-if="deviceInfo.version || deviceInfo.sn">固件 {{ deviceInfo.version || "—" }}<template v-if="deviceInfo.sn"> · SN {{ deviceInfo.sn }}</template><br></template>
                    {{ connection.connected_at ? `连接于 ${formatTime(connection.connected_at)} · ` : "" }}断开或离开本页后释放连接
                  </p>
                  <div class="mk-acts">
                    <button type="button" class="btn btn-secondary" @click="onDisconnect">断开</button>
                    <button type="button" class="btn btn-primary" @click="connectOpen = false">返回手动控制</button>
                  </div>
                </template>
              </div>
            </div>
          </div>

          <!-- 机载摄像头小窗：双击画面放大到视图区正中的大画面，再双击 / Esc / 点遮罩还原 -->
          <div v-if="pipBig" class="mk-pip-mask" @click="pipBig = false" />
          <div v-if="prefs.camera" class="mk-pip" :class="{ big: pipBig }">
            <div class="mk-pip-bar"><span>机载摄像头{{ pipBig ? " · 双击画面还原" : "" }}</span><span class="sp" /><button type="button" title="关闭画面" @click="prefs.camera = false">✕</button></div>
            <div v-if="cameraHost" class="mk-pip-live" :title="pipBig ? '双击还原小窗' : '双击放大画面'" @dblclick="togglePipBig">
              <CameraLiveView :host="cameraHost" />
            </div>
            <div v-else class="mk-pip-form">
              <input v-model="wifiHost" class="mk-ctl" list="camera-wifi-devices" placeholder="设备 IP（摄像头走 WiFi）" spellcheck="false" aria-label="摄像头设备 IP">
              <button type="button" class="btn btn-secondary btn-small" :disabled="scanning" @click="scanDevices">{{ scanning ? "扫描中…" : "扫描" }}</button>
              <datalist id="camera-wifi-devices">
                <option v-for="device in devices" :key="device.ip" :value="device.ip">{{ device.name }}{{ device.busy ? "（忙）" : "" }}</option>
              </datalist>
            </div>
          </div>
        </section>

        <!-- 右：指令分组 + 状态格 -->
        <section class="mk-panel mk-ops" aria-label="指令操作">
          <div class="mk-tabs" role="tablist" aria-label="指令分类">
            <button v-for="group in manualOpGroups" :key="group.title" type="button" role="tab" :title="group.title" :class="{ on: !filter.trim() && group.title === activeTab }" :aria-selected="!filter.trim() && group.title === activeTab" @click="activeTab = group.title; filter = ''">{{ TAB_LABEL[group.title] || group.title }}</button>
          </div>
          <input v-model="filter" class="mk-filter" placeholder="搜索指令：主轴 / spindle …" spellcheck="false" aria-label="搜索指令">
          <p v-if="!connected" class="mk-lock">未连接设备：指令不可执行，请先连接。</p>
          <div class="mk-opanes" :class="{ locked: !connected }">
            <DeviceFileManager v-show="fileManagerActive" :active="fileManagerActive" @log="appendLog" @select="onFileSelect" />
            <section v-for="group in groups" :key="group.title" class="mk-group">
              <h3 v-if="filter.trim()">{{ group.title }}</h3>
              <template v-for="op in group.ops" :key="op">
                <!-- 成对的开关指令：一个切换行 -->
                <div v-if="toggleByOn[op]" class="op-row toggle" :class="{ on: toggleState(toggleByOn[op]), unknown: !toggleKnown(toggleByOn[op]) }">
                  <button type="button" class="op-toggle" :disabled="!connected" @click="runToggle(toggleByOn[op])">
                    <i class="dot" /><b>{{ toggleByOn[op].label }}</b><small>{{ toggleByOn[op].hint }}</small>
                  </button>
                  <div v-if="specsOf(op).length" class="op-params">
                    <label v-for="spec in specsOf(op)" :key="spec.key" class="op-param">
                      <span>{{ spec.label }}</span>
                      <select v-if="spec.options" class="mk-ctl" :value="paramValue(op, spec)" :disabled="!connected" @change="onParamInput(op, spec, $event)">
                        <option v-for="option in spec.options" :key="option.value" :value="option.value">{{ option.label }}</option>
                      </select>
                      <select v-else-if="spec.bool" class="mk-ctl" :value="paramValue(op, spec)" :disabled="!connected" @change="onParamInput(op, spec, $event)">
                        <option value="true">是</option><option value="false">否</option>
                      </select>
                      <input v-else class="mk-ctl" :type="spec.number ? 'number' : 'text'" step="any" :value="paramValue(op, spec)" :disabled="!connected" @input="onParamInput(op, spec, $event)">
                    </label>
                  </div>
                  <div v-if="results[op]" class="op-result" :class="results[op].kind">{{ results[op].text }}</div>
                </div>
                <!-- 普通指令：名称 + 参数 + 执行 -->
                <div v-else class="op-row">
                  <button type="button" class="op-run" :class="{ sm: specsOf(op).length }" :disabled="!connected" :title="carveraOperations[op] || op" @click="execute(op)">
                    <b v-if="!specsOf(op).length">{{ carveraOperations[op] || op }}</b><template v-else>执行</template>
                  </button>
                  <div v-if="specsOf(op).length" class="op-main">
                    <div class="op-name">{{ carveraOperations[op] || op }}<code>{{ op }}</code></div>
                    <div class="op-params">
                      <label v-for="spec in specsOf(op)" :key="spec.key" class="op-param">
                        <span>{{ spec.label }}</span>
                        <select v-if="spec.options" class="mk-ctl" :value="paramValue(op, spec)" :disabled="!connected" @change="onParamInput(op, spec, $event)">
                          <option v-for="option in spec.options" :key="option.value" :value="option.value">{{ option.label }}</option>
                        </select>
                        <select v-else-if="spec.bool" class="mk-ctl" :value="paramValue(op, spec)" :disabled="!connected" @change="onParamInput(op, spec, $event)">
                          <option value="true">是</option><option value="false">否</option>
                        </select>
                        <span v-else-if="spec.localPicker" class="mk-pick">
                          <input class="mk-ctl" :type="spec.number ? 'number' : 'text'" step="any" :value="paramValue(op, spec)" :disabled="!connected" @input="onParamInput(op, spec, $event)">
                          <button type="button" class="btn btn-secondary btn-small" :disabled="!connected" @click="openPicker(op, spec)">浏览…</button>
                        </span>
                        <input v-else class="mk-ctl" :type="spec.number ? 'number' : 'text'" step="any" :list="spec.picker ? 'carvera-file-options' : undefined" :value="paramValue(op, spec)" :disabled="!connected" @focus="connected && spec.picker && loadCarveraFileOptions(spec.picker, paramValue(op, spec))" @input="onParamInput(op, spec, $event)">
                      </label>
                    </div>
                  </div>
                  <div v-if="results[op]" class="op-result" :class="results[op].kind">{{ results[op].text }}</div>
                </div>
              </template>
            </section>
            <p v-if="!groups.length" class="mk-empty">没有匹配的指令</p>
          </div>
          <div class="mk-status">
            <div v-for="tile in statusTiles" :key="tile.label" :title="tile.title || undefined"><small>{{ tile.label }}</small><b :class="tile.cls">{{ tile.value }}</b></div>
            <button type="button" class="mk-raw-btn" :class="{ on: rawOpen }" title="原始状态 JSON" @click="rawOpen = !rawOpen">JSON</button>
          </div>
          <pre v-if="rawOpen" class="mk-raw code-view">{{ status ? JSON.stringify(status, null, 2) : "尚未查询" }}</pre>
        </section>

        <!-- 底：终端 + 执行日志 -->
        <div class="mk-dock">
          <section class="mk-panel" aria-label="指令发送">
            <div class="mk-ph"><span class="eb">TERMINAL</span>指令发送<span class="sp" />
              <div class="mk-seg" role="group" aria-label="下发格式">
                <button type="button" :class="{ on: sendMode === 'text' }" @click="sendMode = 'text'">文本</button>
                <button type="button" :class="{ on: sendMode === 'hex' }" @click="sendMode = 'hex'">HEX 帧</button>
              </div>
              <span class="hint">↑↓ 历史</span>
            </div>
            <div ref="termBox" class="mk-thist" aria-live="polite">
              <div v-if="!termLines.length" class="tl info">{{ sendMode === 'text' ? (connected ? '示例：? · M3 S12000 · G92 X0 Y0 Z0 · G53 G0 X-150 Y-100 Z-10（按固件收包格式自动组帧）' : '未连接设备：终端是离线预览，G 代码只在 3D 模型里走、不会下发设备 —— ? 查询状态 · $H 回零 · M3 S12000 开主轴 · G0 X-50 Y-50 · G38.2 Z-10 探针 · M6 T5 换刀') : '粘贴完整帧 HEX，如：86 68 00 0B A2 4D 33 20 53 31 30 30 30 66 C0 55 AA' }}</div>
              <div v-for="(line, index) in termLines" :key="index" class="tl" :class="line.kind">{{ line.text }}</div>
            </div>
            <form class="mk-tin" @submit.prevent="sendCommand">
              <span>❯</span>
              <input v-model="sendText" :placeholder="sendMode === 'text' ? 'G1 X-50 Y-20 F600' : '86 68 … 55 AA'" autocomplete="off" spellcheck="false" aria-label="指令输入" @keydown="onTermKey" @paste="onTermPaste">
              <button type="submit" class="btn btn-primary btn-small" :disabled="sendBusy || !sendText.trim() || (!connected && sendMode !== 'text')">{{ sendBusy ? '下发中…' : (connected ? '发送' : '预览') }}</button>
            </form>
            <div v-if="sendPreview.kind" class="mk-preview" :class="sendPreview.kind">{{ sendPreview.text }}</div>
            <div class="mk-chips">
              <button v-for="c in QUICK_COMMANDS" :key="c" type="button" :disabled="!connected && !modelReady" @click="sendChip(c)">{{ c }}</button>
            </div>
          </section>
          <section class="mk-panel" aria-label="执行日志">
            <div class="mk-ph"><span class="eb">LOG</span>执行日志<span class="sp" />
              <button type="button" class="mk-lnk" @click="downloadExecLog">下载</button>
              <button type="button" class="mk-lnk" @click="logText = ''">清空</button>
            </div>
            <pre class="mk-log">{{ logText }}</pre>
          </section>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
/* ---------- 页面骨架：视口高度内一屏排完（矮屏最小 780px 后整页滚动） ---------- */
.mk-root { container-type: inline-size; width: 100%; }
.mk-page { display: flex; flex-direction: column; gap: 8px; height: max(780px, calc(100vh - 178px)); min-width: 0; }
.mk-grid { flex: 1; min-height: 0; display: grid; gap: 8px; grid-template-columns: 286px minmax(0, 1fr) 340px; grid-template-rows: minmax(0, 1fr) 176px; grid-template-areas: "left view ops" "dock dock dock"; }
.mk-left { grid-area: left; display: flex; flex-direction: column; gap: 8px; min-height: 0; min-width: 0; overflow: auto; scrollbar-width: none; }
.mk-left::-webkit-scrollbar { display: none; }
.mk-view { grid-area: view; }
.mk-ops { grid-area: ops; }
.mk-dock { grid-area: dock; }

/* ---------- 通用面板 / 控件 ---------- */
.mk-panel { display: flex; flex-direction: column; min-height: 0; min-width: 0; background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius-lg); overflow: hidden; }
.mk-ph { display: flex; align-items: center; gap: 8px; height: 36px; flex: none; padding: 0 12px; border-bottom: 1px solid var(--border); font-size: 12.5px; font-weight: 700; white-space: nowrap; }
.mk-ph .eb, .eb { font-size: 10.5px; font-weight: 700; letter-spacing: .1em; color: var(--text-3); }
.mk-ph .hint { font-size: 11px; font-weight: 400; color: var(--text-3); }
.mk-ph-hint { font-size: 11px; font-weight: 400; color: var(--text-3); }
.mk-seg.grow { display: flex; margin: 8px 12px 0; }
.mk-seg.grow button { flex: 1; height: 26px; text-align: center; }
.mk-pb { padding: 9px 12px; min-height: 0; }
.mk-seg { display: inline-flex; gap: 1px; padding: 2px; border: 1px solid var(--border); border-radius: 7px; background: var(--surface-2); }
.mk-seg button { height: 22px; padding: 0 8px; border-radius: 5px; color: var(--text-2); font-size: 12px; font-weight: 600; white-space: nowrap; transition: background .12s, color .12s; }
.mk-seg button:hover { color: var(--text); }
.mk-seg button.on { background: var(--surface-3); color: var(--primary-strong); box-shadow: inset 0 0 0 1px var(--primary-border); }
.mk-seg.wide { display: flex; }
.mk-seg.wide button { flex: 1; height: 28px; justify-content: center; text-align: center; }
.mk-ctl { min-width: 0; width: 100%; height: 30px; padding: 0 8px; border: 1px solid var(--border-strong); border-radius: 7px; background: var(--input-bg); color: var(--text); font-size: 12.5px; font-family: inherit; outline: none; transition: border-color .12s, box-shadow .12s; }
.mk-ctl:focus { border-color: var(--primary); box-shadow: var(--glow-primary); }
select.mk-ctl { cursor: pointer; padding-right: 24px; }
.mk-ctl:disabled { opacity: .55; cursor: not-allowed; }
.mk-pick { display: flex; gap: 6px; align-items: center; width: 100%; }
.mk-pick .mk-ctl { flex: 1; }
.mk-pick .mk-ctl.port { flex: 0 0 84px; }
.mk-lnk { color: var(--text-3); font-size: 11.5px; font-weight: 500; padding: 2px 7px; border-radius: 5px; }
.mk-lnk:hover:not(:disabled) { background: var(--surface-3); color: var(--text); }
.mk-lnk:disabled { opacity: .4; cursor: not-allowed; }

/* ---------- 机器状态条 ---------- */
.mk-mbar { display: flex; align-items: center; gap: 8px; height: 46px; flex: none; padding: 0 10px 0 12px; border: 1px solid var(--border); border-radius: var(--radius-lg); background: var(--surface); white-space: nowrap; overflow: hidden; }
.mk-pill { display: inline-flex; align-items: center; gap: 6px; height: 26px; max-width: 360px; padding: 0 10px; border-radius: 999px; background: var(--surface-2); border: 1px solid var(--border); color: var(--text-2); font-size: 12px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.mk-pill i { width: 7px; height: 7px; border-radius: 50%; background: var(--pass); flex: none; }
.mk-pill.warn { border-color: color-mix(in srgb, var(--warning) 40%, transparent); color: var(--warning); background: var(--warning-soft); }
.mk-pill.bad { border-color: color-mix(in srgb, var(--fail) 45%, transparent); color: var(--fail); background: var(--fail-soft); }
button.mk-conn { cursor: pointer; transition: border-color .12s; }
button.mk-conn:hover { border-color: var(--border-strong); color: var(--text); }
button.mk-conn.bad i { background: var(--text-4); }
button.mk-conn.warn i { background: var(--warning); }
.mk-state { display: inline-flex; align-items: center; gap: 7px; height: 28px; padding: 0 12px; border-radius: 8px; font: 700 12.5px var(--mono); background: var(--surface-3); color: var(--text-2); border: 1px solid var(--border-strong); }
.mk-state::before { content: ""; width: 8px; height: 8px; border-radius: 50%; background: var(--text-4); }
.mk-state.s-idle { color: var(--pass); } .mk-state.s-idle::before { background: var(--pass); box-shadow: 0 0 8px var(--pass); }
.mk-state.s-move { color: var(--running); } .mk-state.s-move::before { background: var(--running); box-shadow: 0 0 8px var(--running); animation: mk-blink .7s ease-in-out infinite; }
.mk-state.s-alarm { color: var(--fail); border-color: color-mix(in srgb, var(--fail) 50%, transparent); background: var(--fail-soft); } .mk-state.s-alarm::before { background: var(--fail); }
.mk-state.s-warn { color: var(--warning); } .mk-state.s-warn::before { background: var(--warning); }
@keyframes mk-blink { 50% { opacity: .35; } }
.mk-m { font-size: 12px; color: var(--text-3); }
.mk-m b { font-weight: 700; color: var(--text-4); margin-right: 3px; }
.mk-m span { font: 600 12.5px var(--mono); color: var(--text); }
.mk-estop { font-weight: 800; letter-spacing: 2px; }

/* ---------- 坐标 DRO ---------- */
.mk-dro { display: grid; grid-template-columns: 22px 96px 26px minmax(0, 1fr); align-items: baseline; column-gap: 6px; row-gap: 2px; }
.mk-ax { font: 700 13px var(--mono); }
.mk-val { font: 500 23px/1.3 var(--mono); font-variant-numeric: tabular-nums; text-align: right; letter-spacing: .2px; color: var(--text); }
.mk-val.dim { color: var(--text-3); }
.mk-u { font-size: 11px; color: var(--text-4); }
.mk-note { font-size: 10.5px; color: var(--text-3); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.mk-off { margin-top: 6px; padding-top: 6px; border-top: 1px dashed var(--border); font: 11px/1.5 var(--mono); color: var(--text-3); }

/* ---------- 点动 ---------- */
.mk-jog { display: grid; grid-template-columns: minmax(0, 1fr) 54px; gap: 8px; align-items: stretch; }
.mk-pad { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); grid-template-rows: repeat(3, 52px); gap: 5px; }
.mk-jb { display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 1px; border: 1px solid var(--border-strong); border-radius: 9px; background: var(--surface-2); color: var(--text); touch-action: none; user-select: none; -webkit-user-select: none; transition: background .1s, border-color .1s; }
.mk-jb b { font: 700 15px/1.1 var(--mono); }
.mk-jb small { font-size: 10.5px; color: var(--text-3); line-height: 1.1; white-space: nowrap; }
.mk-jb:hover:not(:disabled) { border-color: var(--text-3); background: var(--surface-3); }
.mk-jb:active:not(:disabled), .mk-jb.hold { border-color: var(--primary); background: var(--primary-soft); color: var(--primary-strong); }
.mk-jb:disabled { opacity: .38; cursor: not-allowed; }
.mk-mini { position: relative; border: 1px dashed var(--border-strong); border-radius: 9px; background: radial-gradient(circle at 50% 50%, rgba(53, 214, 255, .07), transparent 70%); }
.mk-mini::before { content: ""; position: absolute; right: 8px; left: 8px; top: 9px; border-top: 1px dashed rgba(255, 154, 60, .45); }
.mk-mini em { position: absolute; right: 5px; top: 3px; font: 700 9.5px var(--mono); color: #ff9a3c; font-style: normal; }
.mk-mini i { position: absolute; width: 9px; height: 9px; margin: -4.5px 0 0 -4.5px; border-radius: 50%; background: #35d6ff; box-shadow: 0 0 0 3px rgba(53, 214, 255, .22), 0 0 10px rgba(53, 214, 255, .8); transition: left .25s, top .25s; }
.mk-zr { display: grid; grid-template-rows: 52px minmax(0, 1fr) 52px; gap: 5px; }
.mk-zbar { position: relative; margin: 4px auto; width: 8px; border-radius: 4px; background: var(--surface-3); border: 1px solid var(--border); }
.mk-zbar i { position: absolute; left: 50%; width: 12px; height: 12px; margin-left: -6px; border-radius: 50%; background: #35d6ff; box-shadow: 0 0 0 3px rgba(53, 214, 255, .22); transition: top .25s; }
.mk-arow { display: flex; align-items: center; gap: 8px; margin-top: 8px; }
.mk-range { display: flex; align-items: center; gap: 8px; font-size: 12px; color: var(--text-2); min-width: 0; }
.mk-range input { flex: 1; min-width: 0; accent-color: var(--primary); }
.mk-range b { font: 600 12px var(--mono); color: var(--text); white-space: nowrap; }
.mk-ajog { display: inline-flex; gap: 4px; }
.mk-ajog button { width: 28px; height: 24px; border: 1px solid var(--border-strong); border-radius: 6px; background: var(--surface-3); color: var(--text-2); font-size: 13px; line-height: 1; }
.mk-ajog button:hover:not(:disabled) { border-color: var(--primary-border); background: var(--primary-soft); color: var(--primary-strong); }
.mk-ajog button.hold { border-color: var(--primary); background: var(--primary-soft); }
.mk-ajog button:disabled { opacity: .45; cursor: not-allowed; }
.mk-orig { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 5px; margin-top: 8px; }
.mk-orig .btn { height: 30px; gap: 6px; padding: 0 6px; font-size: 12px; }
.mk-orig .btn small { font-size: 10px; font-weight: 500; color: var(--text-3); font-family: var(--mono); }

/* ---------- 3D 视图 ---------- */
.mk-view { position: relative; min-height: 0; border: 1px solid var(--border); border-radius: var(--radius-lg); overflow: hidden; background: radial-gradient(ellipse at 50% 42%, #191d25 0%, #101217 58%, #0b0c0f 100%); }
.mk-model { position: absolute; inset: 0; }
.mk-vt { position: absolute; left: 10px; right: 10px; top: 10px; display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; pointer-events: none; z-index: 3; }
.mk-vt > div { display: flex; gap: 6px; align-items: center; flex-wrap: wrap; pointer-events: auto; }
.mk-seg.glass { background: var(--surface-glass); }
.mk-seg.glass button { height: 26px; }
.mk-tg { height: 28px; padding: 0 9px; border: 1px solid var(--border); border-radius: 7px; background: var(--surface-glass); color: var(--text-2); font-size: 12px; font-weight: 600; display: inline-flex; align-items: center; gap: 6px; }
.mk-tg::before { content: ""; width: 6px; height: 6px; border-radius: 50%; background: var(--text-4); }
.mk-tg:hover { color: var(--text); border-color: var(--border-strong); }
.mk-tg.on { color: var(--primary-strong); border-color: var(--primary-border); }
.mk-tg.on::before { background: var(--primary); box-shadow: 0 0 6px var(--primary); }
.mk-tg.act::before { display: none; }
.mk-tg:disabled { opacity: .45; cursor: not-allowed; }
.mk-demo { padding: 3px 10px; border-radius: 999px; border: 1px solid var(--primary-border); background: var(--surface-glass); color: var(--primary-strong); font-size: 11.5px; font-weight: 600; white-space: nowrap; }
.mk-legend { position: absolute; left: 12px; bottom: 12px; z-index: 3; display: flex; flex-direction: column; gap: 3px; padding: 8px 10px; border-radius: 9px; background: var(--surface-glass); border: 1px solid var(--border); font-size: 11.5px; line-height: 1.4; color: var(--text-2); pointer-events: none; max-width: calc(100% - 150px); }
.mk-legend i { display: inline-block; width: 8px; height: 8px; border-radius: 50%; margin-right: 5px; vertical-align: 0; }
.mk-legend .ax.x { background: #ff7b7b; } .mk-legend .ax.y { background: #5fdc94; } .mk-legend .ax.z { background: #74abff; }
.mk-legend .cy { background: #35d6ff; }
.mk-legend .cy.hollow { background: none; border: 1px solid #35d6ff; }
.mk-legend .or { background: #ff9a3c; }
.mk-legend .tr { width: 12px; height: 2px; border-radius: 1px; vertical-align: 2px; background: #35d6ff; box-shadow: 0 0 4px rgba(53, 214, 255, .7); }
.mk-clear { position: absolute; right: 12px; bottom: 12px; z-index: 3; background: var(--surface-glass); border: 1px solid var(--border); }
.mk-pip { position: absolute; right: 12px; bottom: 44px; width: 264px; height: 166px; border: 1px solid rgba(88, 181, 232, .5); border-radius: 8px; z-index: 3; background: #05070a; overflow: hidden; display: flex; flex-direction: column; box-shadow: 0 6px 20px rgba(0, 0, 0, .45); }
.mk-pip-bar { display: flex; align-items: center; gap: 6px; height: 22px; padding: 0 6px 0 8px; flex: none; background: rgba(11, 12, 15, .8); color: var(--text-2); font-size: 10.5px; letter-spacing: .04em; }
.mk-pip-bar button { width: 20px; height: 18px; border-radius: 4px; color: var(--text-3); font-size: 11px; }
.mk-pip-bar button:hover { background: var(--surface-3); color: var(--text); }
/* 只有画面区吃满剩余高度：标题条 / 地址表单保持自身高度（以前 `.mk-pip > *` 通配把标题条也拉成一半高） */
.mk-pip > .mk-pip-live, .mk-pip > :deep(.camera-stage) { flex: 1; min-height: 0; }
.mk-pip-live { display: flex; min-height: 0; cursor: zoom-in; user-select: none; }
.mk-pip-live > :deep(*) { flex: 1; min-height: 0; }
.mk-pip.big { left: 50%; top: 50%; right: auto; bottom: auto; transform: translate(-50%, -50%); width: min(94%, 1080px); height: min(88%, 680px); z-index: 5; border-color: rgba(88, 181, 232, .75); box-shadow: 0 18px 60px rgba(0, 0, 0, .7); cursor: default; }
.mk-pip.big .mk-pip-bar { height: 28px; font-size: 12px; padding: 0 8px 0 11px; }
.mk-pip.big .mk-pip-bar button { width: 26px; height: 22px; font-size: 13px; }
.mk-pip.big .mk-pip-live { cursor: zoom-out; }
.mk-pip.big :deep(.camera-stage) { min-height: 0; border-radius: 0; }
.mk-pip.big :deep(.camera-frame) { width: 100%; height: 100%; max-height: none; object-fit: contain; }
.mk-pip.big :deep(.camera-blank) { height: 100%; }
.mk-pip-mask { position: absolute; inset: 0; z-index: 4; background: rgba(5, 7, 10, .62); backdrop-filter: blur(2px); }
.mk-pip-form { display: flex; gap: 6px; align-items: center; padding: 10px; flex: none; }
.mk-pip-form .mk-ctl { height: 28px; font-size: 12px; }

/* 连接卡 */
.mk-connect-back { position: absolute; inset: 0; z-index: 6; display: grid; place-items: center; padding: 16px; background: rgba(8, 9, 12, .72); backdrop-filter: blur(3px); overflow: auto; }
.mk-connect { width: min(520px, 100%); background: var(--surface); border: 1px solid var(--border-strong); border-radius: 14px; box-shadow: var(--shadow-lg); overflow: hidden; }
.mk-ch { display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 12px 16px 10px; border-bottom: 1px solid var(--border); }
.mk-ch h2 { font-size: 16px; font-weight: 600; }
.mk-cb { display: flex; flex-direction: column; gap: 10px; padding: 14px 16px 16px; }
.mk-field { display: flex; flex-direction: column; gap: 5px; }
.mk-field > label { font-size: 12px; font-weight: 600; color: var(--text-2); }
.mk-field small { color: var(--text-3); font-size: 11.5px; line-height: 1.5; }
.mk-msg { margin: 0; padding: 7px 10px; border-radius: 8px; font-size: 12px; line-height: 1.5; }
.mk-msg.bad { color: var(--fail); background: var(--fail-soft); }
.mk-msg.run { color: var(--running); background: var(--running-soft); }
.mk-hint { margin: 0; color: var(--text-3); font-size: 12px; line-height: 1.6; }
.mk-hint b { color: var(--text); font-weight: 600; }
.mk-acts { display: flex; justify-content: flex-end; gap: 8px; }

/* ---------- 右：指令 ---------- */
.mk-tabs { display: flex; flex-wrap: wrap; gap: 1px; padding: 6px 6px 0; flex: none; border-bottom: 1px solid var(--border); }
.mk-tabs button { padding: 0 9px; height: 26px; border-radius: 6px 6px 0 0; color: var(--text-3); font-size: 12px; font-weight: 600; white-space: nowrap; position: relative; }
.mk-tabs button:hover { color: var(--text); }
.mk-tabs button.on { color: var(--primary-strong); }
.mk-tabs button.on::after { content: ""; position: absolute; left: 9px; right: 9px; bottom: -1px; height: 2px; border-radius: 2px; background: var(--primary); }
.mk-filter { margin: 8px 10px 0; height: 28px; padding: 0 9px; flex: none; border: 1px solid var(--border-strong); border-radius: 7px; background: var(--input-bg); color: var(--text); font-size: 12px; outline: none; }
.mk-filter:focus { border-color: var(--primary); box-shadow: var(--glow-primary); }
.mk-lock { margin: 8px 10px 0; padding: 6px 9px; flex: none; border-radius: 8px; background: var(--pending-soft); color: var(--pending); font-size: 11.5px; }
.mk-opanes { flex: 1; min-height: 0; overflow: auto; padding: 8px 10px 10px; scrollbar-width: thin; }
.mk-opanes.locked { opacity: .6; }
.mk-group h3 { margin: 4px 2px 6px; font-size: 11.5px; font-weight: 700; color: var(--text-3); letter-spacing: .04em; }
.op-row { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; margin-bottom: 6px; padding: 6px 8px; border: 1px solid var(--border); border-radius: 9px; background: var(--surface-2); }
.op-row:last-child { margin-bottom: 0; }
.op-run { display: flex; align-items: center; justify-content: center; width: 100%; min-height: 30px; padding: 4px 10px; border: 1px solid var(--border-strong); border-radius: 7px; background: var(--surface); color: var(--text); font-size: 12.5px; font-weight: 600; text-align: left; transition: border-color .12s, background .12s, transform .06s; }
.op-run b { font-weight: 600; }
.op-run.sm { width: auto; min-width: 56px; order: 3; margin-left: auto; }
.op-run:hover:not(:disabled) { border-color: var(--text-3); background: var(--surface-3); }
.op-run:active:not(:disabled) { transform: translateY(1px); }
.op-run:disabled { opacity: .45; cursor: not-allowed; }
.op-main { flex: 1 1 160px; min-width: 0; }
.op-name { font-size: 12.5px; font-weight: 600; color: var(--text); overflow-wrap: anywhere; }
.op-name code { margin-left: 6px; color: var(--text-4); font: 500 10.5px var(--mono); }
.op-params { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
.op-param { display: flex; flex-direction: column; gap: 3px; min-width: min(120px, 100%); flex: 1 1 120px; color: var(--text-3); font-size: 10.5px; }
.op-param .mk-ctl { height: 28px; font-size: 12px; }
.op-param .mk-pick { width: 100%; }
.op-result { flex-basis: 100%; margin-top: 2px; padding: 5px 8px; border-radius: 6px; font: 11px/1.5 var(--mono); word-break: break-all; white-space: pre-wrap; }
.op-result.ok { background: var(--pass-soft); color: var(--pass); }
.op-result.error { background: var(--fail-soft); color: var(--fail); }
.op-result.pending { background: var(--running-soft); color: var(--running); }
.op-toggle { display: flex; align-items: center; gap: 8px; flex: 1 1 140px; min-height: 30px; padding: 4px 10px; border: 1px solid var(--border-strong); border-radius: 7px; background: var(--surface); color: var(--text); font-size: 12.5px; text-align: left; transition: border-color .12s, background .12s; }
.op-toggle b { font-weight: 600; flex: 1; }
.op-toggle small { color: var(--text-3); font: 500 10.5px var(--mono); }
.op-toggle .dot { width: 8px; height: 8px; border-radius: 50%; background: var(--text-4); flex: none; }
.op-toggle:hover:not(:disabled) { border-color: var(--text-3); background: var(--surface-3); }
.op-toggle:disabled { opacity: .45; cursor: not-allowed; }
.op-row.toggle.on { border-color: var(--primary-border); background: var(--primary-soft); }
.op-row.toggle.on .op-toggle { border-color: var(--primary); color: var(--primary-strong); }
.op-row.toggle.on .op-toggle .dot { background: var(--primary); box-shadow: 0 0 6px var(--primary); }
.op-row.toggle.unknown .op-toggle .dot { box-shadow: inset 0 0 0 2px var(--text-3); background: transparent; }
.op-row.toggle.on.unknown .op-toggle .dot { box-shadow: none; background: var(--primary); }
.mk-empty { padding: 24px 10px; text-align: center; color: var(--text-3); font-size: 12.5px; }
.mk-status { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 5px; padding: 8px 10px 10px; border-top: 1px solid var(--border); flex: none; }
.mk-status div { padding: 5px 8px; border: 1px solid var(--border); border-radius: 8px; background: var(--surface-2); min-width: 0; }
.mk-status small { display: block; color: var(--text-3); font-size: 10.5px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.mk-status b { font: 600 13px/1.3 var(--mono); color: var(--text); font-variant-numeric: tabular-nums; white-space: nowrap; }
.mk-status b.ok { color: var(--pass); } .mk-status b.warn { color: var(--warning); } .mk-status b.dim { color: var(--text-3); font-size: 12px; }
.mk-raw-btn { grid-column: 1 / -1; height: 22px; border: 1px dashed var(--border-strong); border-radius: 6px; color: var(--text-3); font-size: 10.5px; font-weight: 700; letter-spacing: .08em; }
.mk-raw-btn.on, .mk-raw-btn:hover { color: var(--text-2); border-color: var(--text-3); }
.mk-raw { flex: none; max-height: 200px; margin: 0 10px 10px; font-size: 10.5px; }

/* ---------- 底：终端 + 日志 ---------- */
.mk-dock { display: grid; grid-template-columns: minmax(0, 1.25fr) minmax(0, 1fr); gap: 8px; min-height: 0; min-width: 0; }
.mk-thist { flex: 1; min-height: 0; overflow: auto; padding: 6px 12px 2px; font: 12px/1.55 var(--mono); scrollbar-width: thin; }
.tl { white-space: pre-wrap; word-break: break-all; }
.tl.in { color: var(--text); } .tl.in::before { content: "❯ "; color: var(--primary); }
.tl.rx { color: var(--pass); } .tl.err { color: var(--fail); } .tl.info { color: var(--text-3); }
.mk-tin { display: flex; align-items: center; gap: 8px; height: 32px; flex: none; margin: 4px 10px 0; padding: 0 4px 0 10px; border: 1px solid var(--border-strong); border-radius: 8px; background: var(--input-bg); }
.mk-tin:focus-within { border-color: var(--primary); box-shadow: var(--glow-primary); }
.mk-tin > span { color: var(--primary); font: 700 13px var(--mono); }
.mk-tin input { flex: 1; min-width: 0; border: 0; background: transparent; outline: none; font: 12.5px var(--mono); color: var(--text); }
.mk-tin .btn { height: 24px; }
.mk-preview { margin: 3px 10px 0; font-size: 10.5px; line-height: 1.4; }
.mk-preview.ok { color: var(--text-3); } .mk-preview.error { color: var(--fail); }
.mk-chips { display: flex; gap: 4px; flex-wrap: wrap; flex: none; padding: 4px 10px 8px; }
.mk-chips button { height: 20px; padding: 0 7px; border: 1px solid var(--border); border-radius: 5px; color: var(--text-3); font: 500 11px var(--mono); }
.mk-chips button:hover:not(:disabled) { color: var(--text); border-color: var(--border-strong); }
.mk-chips button:disabled { opacity: .4; cursor: not-allowed; }
.mk-log { flex: 1; min-height: 0; margin: 0; padding: 6px 12px; overflow: auto; border: 0; background: transparent; color: var(--text-2); font: 11.5px/1.55 var(--mono); white-space: pre-wrap; word-break: break-all; scrollbar-width: thin; }

/* ---------- 窄宽自适应（容器查询：面板自身宽度） ---------- */
@container (max-width: 1280px) {
  .mk-grid { grid-template-columns: 262px minmax(0, 1fr) 312px; }
  .mk-mbar .mk-hide { display: none; }
  .mk-legend { font-size: 10.5px; }
}
@container (max-width: 1040px) {
  .mk-page { height: auto; }
  .mk-grid { grid-template-columns: minmax(0, 1fr); grid-template-rows: auto; grid-template-areas: "view" "left" "ops" "dock"; }
  .mk-view { height: 460px; }
  .mk-left { overflow: visible; }
  .mk-ops { height: 440px; }
  .mk-dock { height: 220px; }
  .mk-mbar { height: auto; min-height: 46px; flex-wrap: wrap; padding: 6px 10px; row-gap: 6px; }
}
@container (max-width: 640px) {
  .mk-view { height: 380px; }
  .mk-legend { display: none; }
  .mk-vt { flex-direction: column; align-items: stretch; }
  .mk-dock { grid-template-columns: minmax(0, 1fr); grid-template-rows: 220px 170px; height: auto; }
  .mk-ops { height: 480px; }
}
@media (prefers-reduced-motion: reduce) { .mk-state.s-move::before { animation: none; } }
</style>
