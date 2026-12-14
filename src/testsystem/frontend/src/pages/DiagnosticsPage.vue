<script setup lang="ts">
/** 设备诊断页：连接 Carvera 后像官方上位机的设备诊断页一样直接开关主轴/风扇/照明等，
 *  并实时查看限位、急停、温度与信号强度。连接与轮询与手动控制页共享（见 carveraConnection）。 */
import { onMounted, onUnmounted, reactive } from "vue";
import { toast } from "../stores/toast";
import { formatTime } from "../lib/format";
import {
  baudrate, baudrates, bootstrap, canConnect, connect, connectSimulator, disconnect,
  connBadge, connError, connection, connectionLabel, connected, connecting, diag, diagError, diagUpdatedAt,
  displayModel, executeOp, loadPorts, portLabel, portMissing, ports, portsLoading, portsMessage, refreshAll,
  saveSettings, scanDevices, scanMessage, scanning, selectedPort, status, transport, transports,
  detectedPort, wifiHost, wifiPort, devices,
} from "../stores/carveraConnection";
import type { CarveraTransport } from "../stores/carveraConnection";

/** 诊断回读滞后的开关覆盖每秒清理一次（页面卸载时停止） */
let pruneTimer = 0;
onMounted(() => {
  void bootstrap();
  pruneTimer = window.setInterval(prunePendingControl, 1000);
});
onUnmounted(() => window.clearInterval(pruneTimer));

// ---------- 基本控制 ----------

/** 指令下发后设备诊断回读有约 0.2~0.5s 滞后：开关先按目标值显示 3 秒，设备回读跟上或超时后恢复实际值 */
const pendingControl = reactive<Record<string, { value: boolean; at: number }>>({});
/** 滑条设定值：主轴默认 0（防止误启动），其余默认 100% */
const setpoints = reactive<Record<string, number>>({ spindle: 0, spindle_fan: 100, laser: 100, ext_out: 100, vacuum: 100 });

interface DiagControl {
  key: string;
  label: string;
  /** 小字提示：对应规约指令 */
  hint: string;
  /** 开/关指令；带滑条时开启指令同时带设定值参数 */
  onOp?: string;
  offOp?: string;
  /** 滑条范围（min 为规约下限：主轴风扇 20~100、激光功率 10~100）；无 max 表示纯开关 */
  min?: number;
  max?: number;
  step?: number;
  unit?: string;
  /** 滑条值对应的指令参数名 */
  param?: string;
  /** 滑条拖动单独走的指令（激光功率 M325 与进入激光模式 M321 不同指令） */
  sliderOp?: string;
  /** 设备当前开关状态（诊断回读） */
  state: () => boolean | null | undefined;
  /** 中间实时数值（主轴当前转速、输出功率等） */
  live?: () => number | null | undefined;
}

const diagControls: DiagControl[] = [
  {
    key: "spindle", label: "主轴", hint: "M3 S / M5", onOp: "spindle_on", offOp: "spindle_off",
    min: 0, max: 14000, step: 100, unit: " rpm", param: "rpm",
    state: () => diag.value?.spindle?.on, live: () => status.value?.spindle?.current,
  },
  {
    key: "spindle_fan", label: "主轴风扇", hint: "M811 S / M812（20~100）", onOp: "spindle_fan_on", offOp: "spindle_fan_off",
    min: 20, max: 100, step: 5, unit: "%", param: "percent",
    state: () => diag.value?.fan?.on, live: () => diag.value?.fan?.power,
  },
  {
    key: "laser", label: "激光", hint: "M321 / M322 · 功率 M325（10~100）", onOp: "laser_enter", offOp: "laser_exit", sliderOp: "set_laser_power",
    min: 10, max: 100, step: 5, unit: "%", param: "percent",
    state: () => diag.value?.laser?.on, live: () => diag.value?.laser?.power,
  },
  {
    key: "ext_out", label: "扩展输出", hint: "M851 S / M852（0~100）", onOp: "ext_out_on", offOp: "ext_out_off",
    min: 0, max: 100, step: 5, unit: "%", param: "percent",
    state: () => diag.value?.misc?.ext_out, live: () => diag.value?.misc?.ext_out_level,
  },
  {
    key: "vacuum", label: "sw_enclosureFan", hint: "M801 S / M802（集尘/电控箱风扇）", onOp: "vacuum_on", offOp: "vacuum_off",
    min: 0, max: 100, step: 5, unit: "%", param: "percent",
    state: () => diag.value?.vacuum?.on, live: () => diag.value?.vacuum?.power,
  },
  { key: "light", label: "照明灯", hint: "M821 / M822", onOp: "light_on", offOp: "light_off", state: () => diag.value?.misc?.light },
  { key: "air", label: "sw_a1s_air", hint: "M7 / M9（吹气）", onOp: "air_blow_on", offOp: "air_blow_off", state: () => diag.value?.air },
  { key: "probe_charge", label: "无线探针充电", hint: "M841 / M842", onOp: "wp_change_power_on", offOp: "wp_change_power_off", state: () => diag.value?.probe_charge },
];

/** 开关的显示状态：设备回读 + 3 秒内的目标值覆盖（掩盖诊断回读滞后，避免开关弹回）。 */
function controlOn(c: DiagControl): boolean {
  const device = Boolean(c.state());
  const pending = pendingControl[c.key];
  if (pending && pending.value !== device && Date.now() - pending.at < 3000) return pending.value;
  return device;
}

function liveValue(c: DiagControl): string {
  const value = c.live?.();
  return value === undefined || value === null ? "—" : `${value}${c.unit || ""}`;
}

/** 诊断回读跟上目标值（或超过 3 秒）后撤销覆盖。 */
function prunePendingControl() {
  for (const [key, pending] of Object.entries(pendingControl)) {
    const control = diagControls.find((item) => item.key === key);
    const device = control ? Boolean(control.state()) : null;
    if (Date.now() - pending.at >= 3000 || device === pending.value) delete pendingControl[key];
  }
}

/** 切换基本控制开关：开启时带滑条设定值（主轴为 0 时不下发，提示先设转速）。 */
async function toggleControl(c: DiagControl) {
  const target = !controlOn(c);
  const op = target ? c.onOp : c.offOp;
  if (!op) return;
  const params: Record<string, any> = {};
  if (target && c.param) {
    const value = Math.min(Math.max(setpoints[c.key] ?? 0, c.min ?? 0), c.max ?? Number.MAX_SAFE_INTEGER);
    if (c.key === "spindle" && value <= 0) {
      toast("请先把主轴滑条拖到目标转速（0 rpm 不会转动）", "error");
      return;
    }
    params[c.param] = value;
  }
  pendingControl[c.key] = { value: target, at: Date.now() };
  const outcome = await executeOp(op, params);
  if (!outcome.ok) {
    delete pendingControl[c.key];
    toast(`${c.label} ${target ? "开启" : "关闭"}失败：${outcome.message}`, "error");
  }
}

/** 滑条拖动提交（@change）：开关打开时立即下发；关闭状态只记录设定值，开启后生效。 */
async function onSliderCommit(c: DiagControl) {
  if (c.max === undefined) return;
  const op = c.sliderOp || c.onOp;
  if (!op || !controlOn(c)) return;
  const value = Math.min(Math.max(setpoints[c.key] ?? 0, c.min ?? 0), c.max);
  const outcome = await executeOp(op, { [c.param ?? "percent"]: value });
  if (!outcome.ok) toast(`${c.label} 设定失败：${outcome.message}`, "error");
}

// ---------- 状态监测与设备信息 ----------

interface DiagMonitor {
  key: string;
  label: string;
  hint: string;
  /** 触发时按告警色显示（急停） */
  danger?: boolean;
  value: () => number | null | undefined;
}

const diagMonitors: DiagMonitor[] = [
  { key: "x_plus", label: "X+ 限位", hint: "limits.x_plus", value: () => diag.value?.limits?.x_plus },
  { key: "y_plus", label: "Y+ 限位", hint: "limits.y_plus", value: () => diag.value?.limits?.y_plus },
  { key: "z_plus", label: "Z+ 限位", hint: "limits.z_plus", value: () => diag.value?.limits?.z_plus },
  { key: "a_plus", label: "A+ 限位", hint: "limits.a_plus", value: () => diag.value?.limits?.a_plus },
  { key: "probe", label: "探针", hint: "probe", value: () => diag.value?.probe?.probe },
  { key: "calib", label: "校准", hint: "calib", value: () => diag.value?.probe?.calib },
  { key: "estop", label: "急停", hint: "estop", danger: true, value: () => diag.value?.estop },
  { key: "cover", label: "上盖开关", hint: "limits.cover", value: () => diag.value?.limits?.cover },
];

function monitorState(m: DiagMonitor): "on" | "off" | "unknown" {
  const value = m.value();
  if (value === undefined || value === null) return "unknown";
  return Number(value) === 1 ? "on" : "off";
}

function monitorText(m: DiagMonitor): string {
  const state = monitorState(m);
  if (state === "unknown") return "—";
  if (state === "on") return m.danger ? "已触发" : "触发";
  return m.danger ? "正常" : "未触发";
}

/** 设备信息数值：缺数据显示 “—”。 */
function infoText(value: unknown, unit: string): string {
  return value === undefined || value === null || value === "" ? "—" : `${value}${unit}`;
}

// ---------- 页面动作 ----------

async function onConnect() {
  if (await connect()) toast(`已连接 ${connectionLabel.value}`, "success");
  else if (connError.value) toast(connError.value, "error");
}

async function onConnectSimulator() {
  if (await connectSimulator()) toast(`已连接 内置仿真`, "success");
  else if (connError.value) toast(connError.value, "error");
}

async function onDisconnect() {
  try {
    await disconnect();
    toast("已断开连接", "success");
  } catch (error) {
    toast((error as Error).message, "error");
  }
}

async function estop() {
  const outcome = await executeOp("estop", {});
  toast(outcome.ok ? "已下发急停" : `急停失败：${outcome.message}`, outcome.ok ? "success" : "error");
}

function onTransportChange(value: CarveraTransport) {
  transport.value = value;
  saveSettings();
}
</script>

<template>
  <div>
    <div class="page-toolbar">
      <div>
        <h2>设备诊断</h2>
        <p>像设备诊断页一样直接开关主轴、风扇、照明、吹气等，并实时查看限位、急停、温度与信号强度；连接与手动控制页共享，离开页面即释放。</p>
      </div>
      <div class="toolbar-actions">
        <span class="badge" :class="connBadge.className">{{ connBadge.text }}</span>
        <button class="btn btn-ghost" :disabled="!connected" @click="refreshAll">刷新</button>
        <button class="btn btn-danger" :disabled="!connected" @click="estop">急停</button>
      </div>
    </div>

    <!-- 未连接：紧凑连接条（连接参数与手动控制页共用记忆） -->
    <article v-if="!connected" class="card diag-connect-card">
      <div class="diag-connect">
        <div class="diag-segment" role="tablist" aria-label="连接方式">
          <button
            v-for="[value, label] in transports"
            :key="value"
            type="button"
            role="tab"
            class="diag-segment-item"
            :class="{ active: transport === value }"
            :aria-selected="transport === value"
            :disabled="connecting"
            @click="onTransportChange(value)"
          >{{ label }}</button>
        </div>

        <template v-if="transport === 'usb'">
          <p class="diag-connect-hint">
            连接整机的 MakeraZ1 (USB) 接口（VID 303A / PID 4002，WinUSB）：插上 USB 即可，不需要 COM 口。
          </p>
        </template>
        <template v-else-if="transport === 'serial'">
          <label class="diag-connect-field">
            串口
            <span class="diag-connect-pick">
              <select v-model="selectedPort" :disabled="connecting">
                <option value="">自动识别 MakeraZ1{{ detectedPort ? `（${detectedPort}）` : "" }}</option>
                <option v-if="portMissing" :value="selectedPort">{{ selectedPort }}（本次未检测到）</option>
                <option v-for="item in ports" :key="item.device" :value="item.device">{{ portLabel(item) }}{{ item.device === detectedPort ? "（MakeraZ1）" : "" }}</option>
              </select>
              <button type="button" class="btn btn-small btn-secondary" :disabled="portsLoading || connecting" @click="loadPorts">刷新</button>
            </span>
          </label>
          <label class="diag-connect-field">波特率
            <select v-model.number="baudrate" :disabled="connecting">
              <option v-for="rate in baudrates" :key="rate" :value="rate">{{ rate }}</option>
            </select>
          </label>
        </template>
        <template v-else>
          <label class="diag-connect-field">
            设备 IP
            <span class="diag-connect-pick">
              <input v-model="wifiHost" class="input" list="diag-wifi-devices" placeholder="扫描选择或直接填写" spellcheck="false" :disabled="connecting">
              <button type="button" class="btn btn-small btn-secondary" :disabled="scanning || connecting" @click="scanDevices">{{ scanning ? "扫描中…" : "扫描" }}</button>
            </span>
          </label>
          <label class="diag-connect-field">TCP 端口
            <input v-model.number="wifiPort" class="input" type="number" min="1" max="65535" :disabled="connecting">
          </label>
          <datalist id="diag-wifi-devices">
            <option v-for="device in devices" :key="device.ip" :value="device.ip">{{ device.name }}{{ device.busy ? "（忙）" : "" }}</option>
          </datalist>
        </template>

        <div class="diag-connect-actions">
          <button type="button" class="btn btn-primary" :disabled="!canConnect" @click="onConnect">{{ connecting ? "连接中…" : "连接" }}</button>
          <button type="button" class="text-button" :disabled="connecting" @click="onConnectSimulator">使用内置仿真（无需设备）</button>
        </div>
      </div>
      <p v-if="connError" class="diag-connect-error">{{ connError }}</p>
      <p v-if="scanMessage && transport === 'tcp'" class="diag-connect-hint">{{ scanMessage }}</p>
      <p v-if="portsMessage && transport === 'serial'" class="diag-connect-hint">{{ portsMessage }}</p>
    </article>

    <!-- 已连接：三块诊断区 -->
    <template v-else>
      <p class="diag-connected-note">
        已连接 <strong>{{ connectionLabel }}</strong><template v-if="displayModel"> · {{ displayModel }}</template><template v-if="connection.connected_at"> · 连接于 {{ formatTime(connection.connected_at) }}</template>
        ；与手动控制页共享连接，切到手动控制页不用重连。
        <button type="button" class="text-button" @click="onDisconnect">断开</button>
      </p>

      <article class="card diag-card">
        <div class="card-header">
          <div><span class="eyebrow">BASIC CONTROL</span><h2>基本控制</h2></div>
          <span class="diag-updated">{{ diagUpdatedAt }}</span>
        </div>
        <p v-if="diagError" class="empty-row">{{ diagError }}</p>
        <div v-else class="diag-grid diag-control-grid">
          <div v-for="c in diagControls" :key="c.key" class="diag-control">
            <label class="toggle-row diag-toggle">
              <span><strong>{{ c.label }}</strong><small>{{ c.hint }}</small></span>
              <input type="checkbox" :checked="controlOn(c)" :aria-label="`${c.label}开关`" @change="toggleControl(c)">
              <i />
            </label>
            <div v-if="c.max !== undefined" class="diag-slider">
              <input
                v-model.number="setpoints[c.key]"
                type="range"
                :min="c.min"
                :max="c.max"
                :step="c.step"
                :aria-label="`${c.label}设定值`"
                @change="onSliderCommit(c)"
              >
              <div class="diag-slider-scale">
                <span>{{ c.min }}</span>
                <strong>{{ liveValue(c) }}</strong>
                <span>{{ c.max }}</span>
              </div>
            </div>
          </div>
        </div>
      </article>

      <article class="card diag-card">
        <div class="card-header">
          <div><span class="eyebrow">STATUS MONITOR</span><h2>状态监测</h2></div>
        </div>
        <div class="diag-grid diag-monitor-grid">
          <div v-for="m in diagMonitors" :key="m.key" class="diag-monitor">
            <span class="diag-monitor-label">{{ m.label }} <small>{{ m.hint }}</small></span>
            <span class="diag-monitor-state" :class="{ on: monitorState(m) === 'on', danger: m.danger && monitorState(m) === 'on' }">
              <small>{{ monitorText(m) }}</small>
              <i class="diag-dot" />
            </span>
          </div>
        </div>
      </article>

      <article class="card diag-card">
        <div class="card-header">
          <div><span class="eyebrow">DEVICE INFO</span><h2>设备信息</h2></div>
        </div>
        <div class="diag-grid diag-info-grid">
          <div class="diag-info">
            <span>主轴温度 <small>S.temp</small></span>
            <strong>{{ infoText(status?.spindle?.temp, "℃") }}</strong>
          </div>
          <div class="diag-info">
            <span>st_enclosure_temp <small>S.cabinet_temp</small></span>
            <strong>{{ infoText(status?.spindle?.cabinet_temp, "℃") }}</strong>
          </div>
          <div class="diag-info">
            <span>信号强度 <small>diagnose RSSI</small></span>
            <strong>{{ infoText(diag?.rssi, " dBm") }}</strong>
          </div>
        </div>
      </article>
    </template>
  </div>
</template>

<style scoped>
/* 连接条：分段选择 + 紧凑字段一行排开 */
.diag-connect-card { margin-bottom: 16px; }
.diag-connect { display: flex; flex-wrap: wrap; align-items: flex-end; gap: 12px; padding: 14px 18px; }
.diag-segment { display: inline-flex; gap: 3px; padding: 3px; border: 1px solid var(--border); border-radius: 9px; background: var(--surface-2); }
.diag-segment-item { padding: 6px 16px; border-radius: 7px; color: var(--text-2); font-size: 12.5px; font-weight: 600; transition: background .12s, color .12s; }
.diag-segment-item:disabled { opacity: .5; cursor: not-allowed; }
.diag-segment-item.active { background: var(--surface); color: var(--primary-strong); box-shadow: 0 1px 4px rgba(0, 0, 0, .18); }
.diag-connect-field { display: flex; flex-direction: column; gap: 4px; color: var(--text-3); font-size: 10.5px; min-width: 170px; }
.diag-connect-field select, .diag-connect-field input { min-width: 0; padding: 7px 9px; border: 1px solid var(--border-strong); border-radius: 6px; background: var(--input-bg); color: var(--text); font-size: 12.5px; }
.diag-connect-pick { display: flex; flex: 1; gap: 6px; align-items: center; }
.diag-connect-pick select, .diag-connect-pick input { flex: 1; }
.diag-connect-actions { display: flex; align-items: center; gap: 14px; }
.diag-connect-error { margin: 0 18px 12px; padding: 7px 10px; border-radius: 6px; background: var(--fail-soft); color: var(--fail); font-size: 12px; word-break: break-all; }
.diag-connect-hint { flex: 1 1 100%; margin: 0 18px 12px; color: var(--text-3); font-size: 11.5px; line-height: 1.6; }
.diag-connect-card .diag-connect + .diag-connect-hint { margin-top: -6px; }

.diag-connected-note { margin: 0 0 14px; padding: 10px 14px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--surface-2); color: var(--text-2); font-size: 12.5px; }
.diag-connected-note strong { color: var(--text); }

/* 诊断卡：三张卡纵向排布，内部网格自适应列数 */
.diag-card { margin-bottom: 16px; }
.diag-updated { color: var(--text-3); font-size: 11.5px; }
.diag-grid { display: grid; gap: 12px; padding: 14px 18px 18px; }
.diag-control-grid { grid-template-columns: repeat(auto-fill, minmax(300px, 1fr)); }
.diag-monitor-grid { grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); padding-top: 4px; }
.diag-info-grid { grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); padding-top: 4px; }

.diag-control { padding: 12px 14px 14px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--input-bg); }
.diag-toggle span strong { font-size: 13.5px; }
.diag-toggle span small { font-family: var(--mono); font-size: 10.5px; }
.diag-slider { margin-top: 12px; }
.diag-slider input[type="range"] { width: 100%; accent-color: var(--primary); }
.diag-slider-scale { display: flex; align-items: baseline; justify-content: space-between; margin-top: 3px; color: var(--text-3); font-size: 11.5px; }
.diag-slider-scale strong { color: var(--text); font-size: 13px; font-family: var(--mono); }

.diag-monitor, .diag-info { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 12px 14px; border: 1px solid var(--border); border-radius: var(--radius); background: var(--input-bg); font-size: 12.5px; }
.diag-monitor-label small, .diag-info span small { margin-left: 5px; color: var(--text-3); font-size: 10.5px; font-family: var(--mono); }
.diag-monitor-state { display: inline-flex; align-items: center; gap: 6px; color: var(--text-3); font-size: 11px; }
.diag-dot { width: 9px; height: 9px; border-radius: 50%; background: var(--border-strong); }
.diag-monitor-state.on .diag-dot { background: var(--primary); box-shadow: 0 0 0 3px var(--primary-soft); }
.diag-monitor-state.on.danger { color: var(--fail); }
.diag-monitor-state.on.danger .diag-dot { background: var(--fail); box-shadow: 0 0 0 3px var(--fail-soft); }
.diag-info span { color: var(--text-2); }
.diag-info strong { font-family: var(--mono); font-size: 13.5px; }
</style>
