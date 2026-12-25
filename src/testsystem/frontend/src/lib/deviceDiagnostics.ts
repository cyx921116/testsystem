/**
 * 「设备操控 → 设备诊断」变量目录：设备诊断页与人工交互弹窗共用同一套定义。
 *
 * 每个变量说明标签、提示（对应规约字段/指令）以及在 status / diagnose 回读里的取值路径；
 * 两边都从这里取值与命名，设备诊断页新增/改名变量时人工弹窗里的诊断状态自动同步。
 */

/** 后端随交互描述下发的设备诊断快照（Carvera：? 状态查询 + diagnose 诊断查询的解析结果）。 */
export interface DiagnosticSnapshot {
  status?: any;
  diag?: any;
  /** 快照读取时间（ISO 字符串） */
  updated_at?: string;
  /** 读取失败的说明（部分成功时仍带已有数据） */
  error?: string;
}

export interface DiagControlDef {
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
  state: (snapshot: DiagnosticSnapshot) => unknown;
  /** 中间实时数值（主轴当前转速、输出功率等） */
  live?: (snapshot: DiagnosticSnapshot) => number | null | undefined;
}

export interface DiagMonitorDef {
  key: string;
  label: string;
  hint: string;
  /** 触发时按告警色显示（急停） */
  danger?: boolean;
  value: (snapshot: DiagnosticSnapshot) => unknown;
}

export interface DiagInfoDef {
  key: string;
  label: string;
  hint: string;
  unit: string;
  value: (snapshot: DiagnosticSnapshot) => unknown;
}

/** 基本控制：开关状态 + 滑条实时值 */
export const DIAG_CONTROLS: DiagControlDef[] = [
  {
    key: "spindle", label: "主轴", hint: "M3 S / M5", onOp: "spindle_on", offOp: "spindle_off",
    min: 0, max: 14000, step: 100, unit: " rpm", param: "rpm",
    state: ({ diag }) => diag?.spindle?.on, live: ({ status }) => status?.spindle?.current,
  },
  {
    key: "spindle_fan", label: "主轴风扇", hint: "M811 S / M812（20~100）", onOp: "spindle_fan_on", offOp: "spindle_fan_off",
    min: 20, max: 100, step: 5, unit: "%", param: "percent",
    state: ({ diag }) => diag?.fan?.on, live: ({ diag }) => diag?.fan?.power,
  },
  {
    key: "laser", label: "激光", hint: "M321 / M322 · 功率 M325（10~100）", onOp: "laser_enter", offOp: "laser_exit", sliderOp: "set_laser_power",
    min: 10, max: 100, step: 5, unit: "%", param: "percent",
    state: ({ diag }) => diag?.laser?.on, live: ({ diag }) => diag?.laser?.power,
  },
  {
    key: "ext_out", label: "扩展输出", hint: "M851 S / M852（0~100）", onOp: "ext_out_on", offOp: "ext_out_off",
    min: 0, max: 100, step: 5, unit: "%", param: "percent",
    state: ({ diag }) => diag?.misc?.ext_out, live: ({ diag }) => diag?.misc?.ext_out_level,
  },
  {
    key: "machinefan", label: "机舱风扇", hint: "M871 S / M872（0~100）", onOp: "machine_fan_on", offOp: "machine_fan_off",
    min: 0, max: 100, step: 5, unit: "%", param: "percent",
    state: ({ diag }) => diag?.machinefan?.on, live: ({ diag }) => diag?.machinefan?.power,
  },
  {
    key: "vacuum", label: "sw_enclosureFan", hint: "M801 S / M802（集尘/电控箱风扇）", onOp: "vacuum_on", offOp: "vacuum_off",
    min: 0, max: 100, step: 5, unit: "%", param: "percent",
    state: ({ diag }) => diag?.vacuum?.on, live: ({ diag }) => diag?.vacuum?.power,
  },
  {
    key: "light", label: "照明灯", hint: "M821 / M822", onOp: "light_on", offOp: "light_off",
    state: ({ diag }) => diag?.misc?.light,
  },
  {
    key: "air", label: "sw_a1s_air", hint: "M7 / M9（吹气）", onOp: "air_blow_on", offOp: "air_blow_off",
    state: ({ diag }) => diag?.air,
  },
  {
    key: "probe_charge", label: "无线探针充电", hint: "M841 / M842", onOp: "wp_change_power_on", offOp: "wp_change_power_off",
    state: ({ diag }) => diag?.probe_charge,
  },
];

/** 状态监测：限位、探针、急停、上盖、扩展输入 */
export const DIAG_MONITORS: DiagMonitorDef[] = [
  { key: "x_plus", label: "X+ 限位", hint: "limits.x_plus", value: ({ diag }) => diag?.limits?.x_plus },
  { key: "y_plus", label: "Y+ 限位", hint: "limits.y_plus", value: ({ diag }) => diag?.limits?.y_plus },
  { key: "z_plus", label: "Z+ 限位", hint: "limits.z_plus", value: ({ diag }) => diag?.limits?.z_plus },
  { key: "a_plus", label: "A+ 限位", hint: "limits.a_plus", value: ({ diag }) => diag?.limits?.a_plus },
  { key: "probe", label: "探针", hint: "probe", value: ({ diag }) => diag?.probe?.probe },
  { key: "calib", label: "校准", hint: "calib", value: ({ diag }) => diag?.probe?.calib },
  { key: "estop", label: "急停", hint: "estop", danger: true, value: ({ diag }) => diag?.estop },
  { key: "cover", label: "上盖开关", hint: "limits.cover", value: ({ diag }) => diag?.limits?.cover },
  { key: "mql", label: "MQL 微量润滑", hint: "diagnose MQL", value: ({ diag }) => diag?.mql },
  // diagnose 的 G 段第 3 位（固件 switch.extendin，P0.21 输入口）：外接集尘器 / 吸尘器的反馈输入，取下滤芯等告警时触发
  { key: "ext_in", label: "扩展输入（集尘器）", hint: "misc.ext_in", value: ({ diag }) => diag?.misc?.ext_in },
  // 主按钮物理引脚不导出到 diagnose：短按主按钮的真实上报是状态帧 state=Alarm + H:1（MANUAL，Studio 显示 Halt Manually）
  {
    key: "main_button_halt", label: "主按钮停机信号", hint: "status H:1（MANUAL，非急停）", danger: true,
    value: ({ status }) => (Number(status?.halt_reason) === 1 ? 1 : 0),
  },
  {
    key: "alarm_state", label: "Alarm 告警状态", hint: "status state == Alarm", danger: true,
    value: ({ status }) => (String(status?.state || "").toLowerCase() === "alarm" ? 1 : 0),
  },
];

/** 设备信息：温度、停机原因与信号强度 */
export const DIAG_INFOS: DiagInfoDef[] = [
  { key: "spindle_temp", label: "主轴温度", hint: "S.temp", unit: "℃", value: ({ status }) => status?.spindle?.temp },
  {
    key: "halt_reason", label: "停机原因码 H", hint: "status H（1=主按钮MANUAL，13=急停）", unit: "",
    value: ({ status }) => status?.halt_reason,
  },
  {
    key: "cabinet_temp", label: "st_enclosure_temp", hint: "S.cabinet_temp", unit: "℃",
    value: ({ status }) => status?.spindle?.cabinet_temp,
  },
  { key: "rssi", label: "信号强度", hint: "diagnose RSSI", unit: " dBm", value: ({ diag }) => diag?.rssi },
];

/** 二值状态：0/1 或 true/false → on/off，缺数据为 unknown。 */
export function diagMonitorState(value: unknown): "on" | "off" | "unknown" {
  if (value === undefined || value === null) return "unknown";
  return Number(value) === 1 ? "on" : "off";
}
