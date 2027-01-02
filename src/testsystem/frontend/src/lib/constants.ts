/** 共享常量：协议图标、动作/断言文案、Carvera 设备操作与参数规格、手动控制指令分组。 */

/** 协议缩写图标（通讯配置页左侧导航）。 */
export const protocolSymbols: Record<string, string> = {
  simulator: "SIM", serial: "COM", can: "CAN", tcp: "TCP", modbus: "MB",
  bluetooth: "BLE", wifi: "WiFi", mqtt: "MQTT", jlink: "JLK", carvera: "CVR",
};

/** 协议类型 → 中文名（与后端 protocol_definitions 的 label 一致）。 */
export const protocolLabels: Record<string, string> = {
  simulator: "内置仿真器", serial: "串口 Serial", can: "CAN 总线", tcp: "TCP", modbus: "Modbus",
  bluetooth: "蓝牙 BLE", wifi: "WiFi（TCP）", mqtt: "MQTT", jlink: "SEGGER J-Link", carvera: "Carvera/Makera 设备",
};
/** 全部协议类型（流程编辑器的通讯协议下拉顺序）。 */
export const protocolTypes = Object.keys(protocolLabels);
/** 使用通用编解码（文本 / 十进制）的协议：动作里可以单独设置数据转换；其余协议走各自的设备操作或专有帧格式。 */
export const codecProtocols: ReadonlySet<string> = new Set(["serial", "can", "tcp", "wifi", "bluetooth", "mqtt"]);

export function protocolLabel(protocol?: string): string {
  return protocolLabels[protocol || ""] || protocol || "";
}

/** 数值类型选项（十进制 ⇄ 二进制、结构化帧字段、按字段拆分共用）。 */
export const valueTypeOptions = [
  { value: "uint8", label: "uint8 · 无符号 8 位" },
  { value: "int8", label: "int8 · 有符号 8 位" },
  { value: "uint16", label: "uint16 · 无符号 16 位" },
  { value: "int16", label: "int16 · 有符号 16 位" },
  { value: "uint32", label: "uint32 · 无符号 32 位" },
  { value: "int32", label: "int32 · 有符号 32 位" },
  { value: "float32", label: "float32 · 32 位浮点" },
  { value: "float64", label: "float64 · 64 位浮点" },
];
export const byteOrderOptions = [
  { value: "big", label: "大端（高字节在前）" },
  { value: "little", label: "小端（低字节在前）" },
];
/** 校验算法选项：累加和 / 异或 / CRC16 各变体。 */
export const checksumOptions = [
  { value: "sum8", label: "累加和 sum8（1 字节）" },
  { value: "xor8", label: "异或 xor8（1 字节）" },
  { value: "crc16_modbus", label: "CRC16-Modbus（2 字节）" },
  { value: "crc16_xmodem", label: "CRC16-XMODEM（2 字节）" },
  { value: "crc16_ccitt_false", label: "CRC16-CCITT-FALSE（2 字节）" },
  { value: "crc16_arc", label: "CRC16-ARC（2 字节）" },
];
/** 结构化帧的字段类型：数值类型 + HEX 字节 + 自动计算的两类。 */
export const frameTypeOptions = [
  ...valueTypeOptions,
  { value: "hex", label: "HEX 字节（如 AA 55）" },
  { value: "checksum", label: "校验（自动计算）" },
  { value: "length", label: "长度（自动计算）" },
];

/** 动作里可选的下发格式；config 表示沿用通讯项里的配置。 */
export const sendModeLabels: Record<string, string> = {
  config: "沿用通讯配置", decimal: "十进制数值 → 二进制", frame: "结构化帧（帧头 + 多个字段 + 校验）",
  text: "文本", json: "JSON",
};
/** 动作里可选的响应解析；config 表示沿用通讯项里的配置。 */
export const receiveModeLabels: Record<string, string> = {
  config: "沿用通讯配置", decimal: "二进制 → 十进制数值", fields: "按字段拆分（帧头 / 校验 / 多个字段）",
  text: "文本", json: "JSON", hex: "原始 HEX（诊断）",
};

/** 动作类型 → 中文名。 */
export const actionLabels: Record<string, string> = {
  request: "发送并等待响应", send: "仅发送", receive: "等待接收", execute: "设备操作",
  read_signals: "读取设备信号", set: "设置变量", calc: "计算表达式", extract: "文本提数", assert: "结果断言",
  probe_alloc: "探针地址分配（批次+序列去零不重复）",
  sleep: "延时等待", flash: "固件烧录", print: "打印变量",
  confirm: "人工确认（弹窗）", input: "人工输入数值（弹窗）", camera_view: "摄像头实时画面（弹窗）",
  ble_provision: "蓝牙配网",
};

/** 动作类型 → 节点角标缩写。 */
export const actionSymbols: Record<string, string> = {
  request: "REQ", send: "TX", receive: "RX", execute: "EXE", read_signals: "SIG",
  set: "SET", calc: "CALC", extract: "RE", probe_alloc: "WP", assert: "IF", sleep: "WAIT", flash: "FLASH", print: "LOG",
  confirm: "ACK", input: "IN", camera_view: "CAM", ble_provision: "BLE",
};

/** 断言操作符 → 中文名。 */
export const operatorLabels: Record<string, string> = {
  equals: "等于", not_equals: "不等于", contains: "包含", not_contains: "不包含",
  regex: "正则匹配", gt: "大于", gte: "大于等于", lt: "小于", lte: "小于等于",
  between: "数值区间", truthy: "为真", exists: "存在且非空",
};

/** 状态帧 H: 停机原因代码 → 中文说明（固件 Kernel.h 的 HALT_REASON 枚举，与 protocols.py 同表）。 */
export const carveraHaltReasons: Record<number, string> = {
  1: "主按钮手动停机(MANUAL)", 2: "回零失败", 3: "探测失败", 4: "标定失败",
  5: "换刀回零失败", 6: "刀号无效", 7: "无刀具", 8: "主轴上已有刀具",
  9: "主轴过热", 10: "软限位", 11: "舱盖打开", 12: "探针无效",
  13: "急停触发", 14: "电源过热", 15: "未回零",
  21: "硬限位", 22: "X 轴电机错误", 23: "Y 轴电机错误", 24: "Z 轴电机错误",
  25: "主轴堵转", 26: "SD 卡错误", 41: "主轴报警（需断电重启）",
};

export function haltReasonText(reason: unknown): string {
  const code = Number(reason);
  if (!Number.isFinite(code)) return String(reason ?? "");
  return carveraHaltReasons[code] ? `${carveraHaltReasons[code]}（${code}）` : `代码 ${code}`;
}

/** Carvera/Makera 设备操作（与 protocols.py 的 execute 分支一一对应）。 */
export const carveraOperations: Record<string, string> = {
  status: "查询机器状态",
  diagnose: "查询诊断数据",
  version: "查询固件版本",
  model: "查询机器型号（文本）",
  model_info: "查询机器型号（结构化）",
  sn: "查询出厂 SN",
  sys_time: "查询机器时间（文本）",
  sys_time_info: "查询运行时间（结构化）",
  ftype: "查询支持的文件类型",
  query_time: "查询机器时间",
  play: "加工文件",
  suspend: "暂停加工",
  resume: "恢复加工",
  abort: "停止加工",
  estop: "急停",
  hold: "Hold 暂停",
  resume_hold: "解除 Hold",
  unlock: "解除故障锁定",
  reset: "重启 MCU",
  home: "归零",
  jog: "点动轴",
  move: "相对移动并等待到位",
  wait_for: "等待设备条件（轮询）",
  wait_motion: "等待运动停止",
  set_work_position: "设置轴工作坐标",
  set_work_origin: "设置工作原点",
  probe_work_origin: "XYZ 探测工作原点",
  goto: "Goto 定位",
  change_tool: "换刀",
  drop_tool: "卸下当前刀具",
  calibrate_tool: "校准刀具长度",
  set_tool_number: "指定当前刀具号",
  laser_enter: "进入激光模式",
  laser_exit: "退出激光模式",
  laser_test_enter: "进入激光测试",
  laser_test_exit: "退出激光测试",
  set_laser_power: "设置激光输出比率",
  probe_pair: "无线探针配对",
  probe_laser_on: "无线探针激光输出",
  probe_address: "无线探针地址（M470 / get wp 回读校验）",
  set_feed_override: "设置进给倍率",
  set_spindle_override: "设置转速倍率",
  set_aux_mode: "自动功能开关（外部输出/吹气/清理/静电/MQL）",
  spindle_on: "打开主轴",
  spindle_speed: "设置主轴转速并等待稳定（固件反馈）",
  spindle_off: "关闭主轴",
  spindle_fan_on: "打开主轴风扇",
  spindle_fan_off: "关闭主轴风扇",
  machine_fan_on: "打开机舱风扇",
  machine_fan_off: "关闭机舱风扇",
  vacuum_on: "打开内置集尘",
  vacuum_off: "关闭内置集尘",
  light_on: "打开照明灯",
  light_off: "关闭照明灯",
  air_blow_on: "打开吹气",
  air_blow_off: "关闭吹气",
  tool_sensor_power_on: "ToolSensorPWR 开",
  tool_sensor_power_off: "ToolSensorPWR 关",
  wp_change_power_on: "WPChangePWR 开",
  wp_change_power_off: "WPChangePWR 关",
  ext_out_on: "打开外部输出",
  ext_out_off: "关闭外部输出",
  beep_on: "蜂鸣器开",
  beep_off: "蜂鸣器关",
  timelapse_on: "开启自动延时录像",
  timelapse_off: "关闭自动延时录像",
  clear_leveling: "清除调平数据",
  do_margin: "扫描加工边界",
  do_zprobe: "Z 轴高度探测",
  do_leveling: "自动调平",
  config_and_run: "Config and Run 加工",
  sync_time: "同步时间",
  list_files: "列出文件目录",
  mkdir: "创建目录",
  remove: "删除文件/目录",
  rename: "重命名",
  wifi_scan: "扫描 WiFi 热点",
  wifi_connect: "连接 WiFi",
  wifi_disconnect: "断开 WiFi",
  wifi_ap_info: "设备侧扫描查找 WiFi 热点",
  host_wifi_ap_info: "电脑侧扫描查找 WiFi 热点（测机器热点信号）",
  host_wifi_connect: "电脑连接 WiFi 热点（自动写配置，等拿到 192.168.4.x）",
  camera_snapshot: "摄像头抓图自动保存（按 SN 后 7 位命名）",
  camera_inspect: "摄像头图像算法检测（按 profile 输出建议指标，供取值/断言）",
  ble_scan: "电脑侧蓝牙扫描目标广播名（验证 MK_ 新名生效）",
  softap_refresh: "免断电刷新机器热点（ap disable/enable）",
  firmware_upgrade: "固件在线升级（从固件仓调取或本地包，版本不符自动刷写）",
  signal_check: "信号一次动作自动判定（触发与复位/防抖/防粘连）",
  monitor_motion: "疲劳运行监测与停机（报警停机码捕获）",
  set_machine_name: "机器命名（按 SN 计算并写入机器名）",
  write_sn: "SN 写入与读取校验（NVS 一次写入并回读核对）",
  move_machine: "绝对机械坐标移动（软限位预检）",
  probe_charge_test: "无线探针充电开关测试（M841/M842 防滞环误判）",
  vcal_wait: "摄像头标定结果等待（VCalStatus 判定）",
  write_local_file: "写本地标定文本文件（x_calidata 目录）",
  write_excel: "生成 Excel 表格块（合并单元格/增量写入 xlsx）",
  switch_transport: "切换通讯链路（WiFi）",
  config_set: "修改 Config 参数",
  config_get: "读取 Config 参数",
  config_restore: "从默认恢复 Config",
  config_default: "保存为默认 Config",
  playing_file: "查询当前加工文件",
  download_file: "下载设备文件",
  upload_file: "上传文件到设备",
  upload_tfcard_bundle: "TF卡文件包覆盖上传（整包替换到 SD 卡）",
  tfcard_sync: "TF 卡清单同步（扫描 machine_files/<机型>/ 逐文件 md5 比对，差异才上传）",
  tfcard_verify: "TF 卡全量校验（清单内逐文件 md5sum 读回比对，不做任何写入）",
  tfcard_check: "TF 卡快速检测（ls 验证卡已挂载可读，空卡也算通过）",
  discover: "UDP 发现设备",
  raw: "原始指令",
  raw_frame: "原始帧直发（HEX 完整帧）",
};

/** 光栅尺 SAD350 中文设备操作（挂在 Modbus 协议类型下，通讯项“光栅尺通讯”；键与后端 SAD350_OPERATIONS 一致）。 */
export const sad350Operations: Record<string, string> = {
  "读取全部坐标（0x41 大端）": "读取全部坐标（0x41 大端，状态+X/Y/Z）",
  "读取全部坐标（0x43 小端）": "读取全部坐标（0x43 小端，状态+X/Y/Z）",
  "读取多轴坐标（0x45）": "读取多轴坐标（0x45，按设备返回轴数）",
  "读取X轴坐标": "读取X轴坐标（十进制）",
  "读取Y轴坐标": "读取Y轴坐标（十进制）",
  "读取Z轴坐标": "读取Z轴坐标（十进制）",
  "读取U轴坐标": "读取U轴坐标（十进制，0x45）",
  "读取W轴坐标": "读取W轴坐标（十进制，0x45）",
  "读取状态字": "读取状态字（十进制）",
  "读取状态解码": "读取状态解码（单位/直径/各轴小数位）",
  "读取单位": "读取单位（0=毫米，1=英寸）",
  "读取直径标志": "读取直径标志（0=无，1=X轴直径）",
  "读取各轴小数位": "读取各轴小数位（X/Y/Z/U/W）",
  "清零X轴": "清零X轴（0x42 + 回读校验）",
  "清零Y轴": "清零Y轴（0x42 + 回读校验）",
  "清零Z轴": "清零Z轴（0x42 + 回读校验）",
  "清零U轴": "清零U轴（0x42 + 回读校验）",
  "清零W轴": "清零W轴（0x42 + 回读校验）",
};

/** 各 Carvera 操作的参数输入项规格：number 数字框、bool 是/否下拉、options 枚举下拉、picker 设备文件下拉、localPicker 工作站文件浏览。 */
export interface CarveraParamSpec {
  key: string;
  label: string;
  number?: boolean;
  bool?: boolean;
  boolDefault?: boolean;
  /** 提交前必填（空值不发给后端） */
  required?: boolean;
  /** 某个布尔开关参数为 true 时本字段必填（如扫描边界开启后 xmax/ymax 必填） */
  requiredWhen?: string;
  options?: { value: string; label: string }[];
  picker?: "file" | "dir" | "any";
  localPicker?: "open" | "save";
}

export const carveraAxisOptions = ["X", "Y", "Z", "A"].map((axis) => ({ value: axis, label: axis }));

const carveraXYParams: CarveraParamSpec[] = [
  { key: "x", label: "X 坐标（刀路最小值）", number: true },
  { key: "y", label: "Y 坐标（刀路最小值）", number: true },
];

const carveraLevelingParams: CarveraParamSpec[] = [
  { key: "width", label: "调平宽度 X（xmax-xmin）", number: true },
  { key: "height", label: "调平高度 Y（ymax-ymin）", number: true },
  { key: "x_points", label: "X 方向探测点数", number: true },
  { key: "y_points", label: "Y 方向探测点数", number: true },
  { key: "clearance", label: "Clearance Height", number: true },
];

export const carveraParamSpecs: Record<string, CarveraParamSpec[]> = {
  play: [
    { key: "path", label: "G 代码路径（设备端，如 /sd/gcodes/a.nc）", required: true, picker: "file" },
    { key: "local_path", label: "本地 G 代码（可选，选择后先上传到设备）", localPicker: "open" },
  ],
  jog: [{ key: "axis", label: "轴", options: carveraAxisOptions }, { key: "distance", label: "步长（带符号，非 0）", number: true, required: true }],
  move: [
    { key: "axis", label: "轴", options: carveraAxisOptions },
    { key: "distance", label: "相对距离（带符号，非 0）", number: true, required: true },
    { key: "feed", label: "进给 F（留空为 G0 快速移动）", number: true },
    { key: "timeout_ms", label: "超时 ms（等待回 ok 并到位）", number: true },
    { key: "poll_ms", label: "轮询间隔 ms（默认 100）", number: true },
    { key: "tolerance", label: "到位容差（默认 0.2）", number: true },
  ],
  wait_for: [
    { key: "source", label: "数据来源", options: [
      { value: "status", label: "状态查询（?）" },
      { value: "diagnose", label: "诊断查询（diagnose）" },
    ] },
    { key: "path", label: "字段路径（如 state、spindle.current、probe.probe）" },
    { key: "operator", label: "比较方式", options: [
      { value: "equals", label: "等于" }, { value: "not_equals", label: "不等于" },
      { value: "contains", label: "包含" }, { value: "not_contains", label: "不包含" },
      { value: "gt", label: "大于" }, { value: "gte", label: "大于等于" },
      { value: "lt", label: "小于" }, { value: "lte", label: "小于等于" },
      { value: "between", label: "数值区间" }, { value: "truthy", label: "为真" }, { value: "exists", label: "存在且非空" },
    ] },
    { key: "expected", label: "期望值（数字 / 文本；区间写 [下限, 上限]）" },
    { key: "timeout_ms", label: "超时 ms", number: true },
    { key: "poll_ms", label: "轮询间隔 ms（默认 100）", number: true },
  ],
  wait_motion: [
    { key: "timeout_ms", label: "超时 ms", number: true },
    { key: "settle_ms", label: "先等待运动开始 ms（默认 250）", number: true },
    { key: "poll_ms", label: "轮询间隔 ms（默认 100）", number: true },
    { key: "tolerance", label: "位置稳定容差（默认 0.01）", number: true },
  ],
  probe_address: [
    { key: "address", label: "探针地址（1~99999，固件按 16 位截断；留空仅回读）", number: true },
    { key: "verify_receiver", label: "写后回读校验接收端地址（可选）", bool: true },
    { key: "timeout_ms", label: "超时 ms（默认 5000）", number: true },
  ],
  set_work_position: [{ key: "axis", label: "轴", options: carveraAxisOptions }, { key: "value", label: "工作坐标值", number: true, required: true }],
  set_work_origin: [{ key: "x", label: "工作原点 X", number: true, required: true }, { key: "y", label: "工作原点 Y", number: true, required: true }],
  probe_work_origin: [{ key: "probe_height", label: "Probe Height", number: true, required: true }, { key: "tool_diameter", label: "Tool Diameter", number: true, required: true }],
  goto: [
    { key: "target", label: "目标位置", options: [
      { value: "clearance", label: "Clearance" },
      { value: "work_origin", label: "工作原点" },
      { value: "anchor1", label: "锚点 1" },
      { value: "anchor2", label: "锚点 2" },
      { value: "path_origin", label: "路径起点（需 X/Y）" },
    ] },
    { key: "x", label: "X（仅路径起点）", number: true },
    { key: "y", label: "Y（仅路径起点）", number: true },
  ],
  change_tool: [{ key: "tool", label: "刀具号（0~1000，8888 激光，9999 探针模式，-1 卸刀）", number: true, required: true }],
  set_tool_number: [{ key: "tool", label: "刀具号（0~1000，8888 激光，9999 探针模式，-1 空刀）", number: true, required: true }],
  set_laser_power: [{ key: "percent", label: "激光输出比率 %（10~100）", number: true }],
  spindle_on: [{ key: "rpm", label: "主轴转速（0~15000）", number: true }],
  spindle_speed: [
    { key: "rpm", label: "目标转速（0~30000）", number: true, required: true },
    { key: "expected", label: "稳定后允许范围（留空按 ±5%；如 [22800, 26200]）" },
    { key: "tolerance", label: "抖动容差（连续样本极差，留空按目标 2%）", number: true },
    { key: "samples", label: "连续稳定样本数（默认 3）", number: true },
    { key: "poll_ms", label: "轮询间隔 ms（默认 500）", number: true },
    { key: "timeout_ms", label: "超时 ms（默认 60000）", number: true },
  ],
  spindle_fan_on: [{ key: "percent", label: "风扇功率 %（20~100）", number: true }],
  machine_fan_on: [{ key: "percent", label: "机舱风扇功率 %（0~100）", number: true }],
  vacuum_on: [{ key: "percent", label: "集尘功率 %（0~100）", number: true }],
  ext_out_on: [{ key: "percent", label: "外部输出功率 %（0~100）", number: true }],
  set_aux_mode: [
    { key: "feature", label: "功能", options: [
      { value: "extout", label: "外部输出模式（A1S/A1SATC）" },
      { value: "vacuum", label: "集尘模式（Air）" },
      { value: "blow", label: "自动主轴吹气" },
      { value: "bed_clean", label: "台面自动清理" },
      { value: "esd", label: "静电清除模式" },
      { value: "mql", label: "MQL 微量润滑模式" },
      { value: "mql_prestart", label: "MQL 预启动" },
    ] },
    { key: "enabled", label: "开启", bool: true, boolDefault: true },
  ],
  do_margin: [
    ...carveraXYParams.map((s) => ({ ...s, required: true })),
    { key: "scan_margin", label: "扫描边界（Scan Margin）", bool: true },
    { key: "xmax", label: "X 最大值（勾选扫描时）", number: true, requiredWhen: "scan_margin" },
    { key: "ymax", label: "Y 最大值（勾选扫描时）", number: true, requiredWhen: "scan_margin" },
  ],
  do_zprobe: [...carveraXYParams.map((s) => ({ ...s, required: true })), { key: "probe_x", label: "探测点 X 偏移", number: true, required: true }, { key: "probe_y", label: "探测点 Y 偏移", number: true, required: true }],
  do_leveling: [
    ...carveraXYParams.map((s) => ({ ...s, required: true })),
    ...carveraLevelingParams.map((s) => ({ ...s, required: true })),
  ],
  config_and_run: [
    { key: "path", label: "G 代码路径（设备端）", required: true, picker: "file" },
    { key: "local_path", label: "本地 G 代码（可选，选择后先上传到设备）", localPicker: "open" },
    ...carveraXYParams.map((s) => ({ ...s, required: true })),
    { key: "scan_margin", label: "扫描加工边界", bool: true },
    { key: "xmax", label: "X 最大值（扫描时）", number: true, requiredWhen: "scan_margin" },
    { key: "ymax", label: "Y 最大值（扫描时）", number: true, requiredWhen: "scan_margin" },
    { key: "z_probe", label: "Z 轴高度探测", bool: true },
    { key: "probe_x", label: "探测点 X 偏移（Z 探测时）", number: true, requiredWhen: "z_probe" },
    { key: "probe_y", label: "探测点 Y 偏移（Z 探测时）", number: true, requiredWhen: "z_probe" },
    { key: "leveling", label: "自动调平", bool: true },
    ...carveraLevelingParams.map((s) => ({ ...s, requiredWhen: "leveling" })),
  ],
  set_feed_override: [{ key: "percent", label: "进给倍率 %（50~200）", number: true }],
  set_spindle_override: [{ key: "percent", label: "转速倍率 %（50~200）", number: true }],
  sync_time: [{ key: "timestamp", label: "Unix 时间戳（留空为当前时间）", number: true }],
  list_files: [{ key: "path", label: "目录路径（默认 /sd/gcodes）", picker: "dir" }],
  mkdir: [{ key: "path", label: "目录路径", required: true }],
  remove: [{ key: "path", label: "文件/目录路径", required: true, picker: "any" }],
  rename: [{ key: "src", label: "原路径", required: true, picker: "any" }, { key: "dst", label: "新路径", required: true }],
  wifi_connect: [{ key: "ssid", label: "热点名称", required: true }, { key: "password", label: "密码" }],
  wifi_ap_info: [{ key: "ssid", label: "热点名称（支持 ${变量}）", required: true }, { key: "timeout_ms", label: "超时 ms（默认 15000）", number: true }],
  host_wifi_ap_info: [{ key: "ssid", label: "热点名称（支持 ${变量}，如 ${cfg_name}）", required: true }, { key: "timeout_ms", label: "超时 ms（默认 15000，含触发扫描与轮询）", number: true }],
  host_wifi_connect: [
    { key: "ssid", label: "热点名称（支持 ${变量}，如 ${cfg_name}）", required: true },
    { key: "password", label: "热点密码（留空=机器默认开放热点）" },
    { key: "timeout_ms", label: "超时 ms（默认 20000，含建连与等 DHCP）", number: true },
    { key: "ip_prefix", label: "期望本机网段前缀（默认 192.168.4.）" },
  ],
  ble_scan: [
    { key: "device_name", label: "目标机器名或 MK_ 广播名（支持 ${变量}，留空扫任意 Makera 设备）" },
    { key: "timeout_ms", label: "总扫描上限 ms（默认 15000，轮询直到找到或超时）", number: true },
    { key: "scan_window_ms", label: "单轮扫描时长 ms（默认 5000）", number: true },
    { key: "poll_ms", label: "轮询间隔 ms（默认 300）", number: true },
    { key: "min_rssi", label: "最低信号强度 RSSI dBm（默认 -100）", number: true },
  ],
  softap_refresh: [
    { key: "timeout_ms", label: "单步超时 ms（默认 8000，USB/串口链路下执行）", number: true },
    { key: "settle_ms", label: "重开热点后等待稳定 ms（默认 600）", number: true },
  ],
  firmware_upgrade: [
    { key: "firmware", label: "固件仓登记固件（名称 / 名称@版本 / fw_ ID，推荐钉版本如 name.bin@0.0.14.0.0.10）" },
    { key: "target_version", label: "目标固件版本（已是该版本跳过升级；留空且填 firmware 时取登记版本）" },
    { key: "package_path", label: "本地聚合包路径（可选：仅在未填 firmware 时使用）", localPicker: "open" },
    { key: "timeout_ms", label: "升级总超时 ms（含重启与刷运动板，默认 540000）", number: true },
  ],
  signal_check: [
    { key: "path", label: "信号路径（probe.probe / limits.cover / probe.calib / estop / misc.ext_in）", required: true },
    { key: "baseline", label: "基线值（留空自动读取稳定基线）", number: true },
    { key: "active_value", label: "触发目标值（留空表示偏离基线即触发）", number: true },
    { key: "timeout_ms", label: "监测总窗口 ms（默认 30000）", number: true },
    { key: "poll_ms", label: "采样间隔 ms（默认 50）", number: true },
    { key: "hold_ms", label: "最短稳定触发保持 ms（默认 200，防抖）", number: true },
    { key: "max_trigger_drops", label: "允许触发掉回最大次数（默认 6，拦截接触抖动）", number: true },
    { key: "max_transitions", label: "允许全程信号跳变最大次数（默认 30）", number: true },
    { key: "check_halt", label: "核对机器 Alarm/停机码并在复位后自动解锁（急停项开启）", bool: true },
    { key: "expect_halt_reason", label: "预期停机原因码 H（急停为 13）", number: true },
    { key: "label", label: "信号显示名（用于报告结论文字，可选）" },
  ],
  monitor_motion: [
    { key: "duration_ms", label: "观测时长 ms（默认 120000 = 2 分钟）", number: true },
    { key: "require_running", label: "开始后必须进入 Run（超时未进 Run 判失败）", bool: true, boolDefault: true },
    { key: "start_timeout_ms", label: "启动进 Run 最长等待 ms（默认 10000）", number: true },
    { key: "poll_ms", label: "内部状态轮询间隔 ms（默认 1500）", number: true },
    { key: "sample_every_ms", label: "进度快照记录间隔 ms（默认 20000）", number: true },
    { key: "stop_at_end", label: "观测结束自动停机", bool: true, boolDefault: true },
    { key: "exit_check_led", label: "观测结束立即退出 check_led 自检（否=人工判定后再关）", bool: true, boolDefault: true },
    { key: "stop_timeout_ms", label: "停机后等待 Idle 超时 ms（默认 45000）", number: true },
  ],
  set_machine_name: [
    { key: "sn", label: "机器 SN（支持 ${sn}）", required: true },
    { key: "write", label: "写入 SD 配置（否=仅计算目标机器名预览）", bool: true, boolDefault: true },
    { key: "separator", label: "机器名分隔符（可选，默认 _；填 - 则生成 Makera-A1SATC-xxx）" },
    { key: "prefix", label: "自定义机器名前缀（可选，默认 Makera+分隔符+A1SATC/A1SQTC）" },
    { key: "timeout_ms", label: "超时 ms（默认 15000）", number: true },
  ],
  write_sn: [
    { key: "sn", label: "目标 SN（支持 ${sn}，1~32 位非空格可打印 ASCII）", required: true },
    { key: "timeout_ms", label: "单次指令超时 ms（默认 15000）", number: true },
  ],
  move_machine: [
    { key: "axis", label: "轴", options: carveraAxisOptions },
    { key: "position", label: "目标机械坐标 mm（按 TFcard 软限位预检）", number: true },
    { key: "feed", label: "进给速度（可选）", number: true },
    { key: "tolerance", label: "到位容差 mm（默认 0.1）", number: true },
    { key: "poll_ms", label: "轮询间隔 ms（默认 50）", number: true },
    { key: "timeout_ms", label: "超时 ms", number: true },
  ],
  probe_charge_test: [
    { key: "sample_ms", label: "每轮采样窗口 ms（默认 300）", number: true },
    { key: "attempts", label: "每阶段重试次数（默认 4）", number: true },
    { key: "timeout_ms", label: "单次指令超时 ms（默认 5000）", number: true },
  ],
  vcal_wait: [
    { key: "timeout_ms", label: "标定终态等待超时 ms", number: true },
    { key: "poll_ms", label: "轮询间隔 ms（默认 1000）", number: true },
  ],
  write_local_file: [
    { key: "path", label: "相对路径（存到 x_calidata 目录内，.txt）" },
    { key: "content", label: "写入的文本内容（支持 ${变量}）" },
  ],
  write_excel: [
    { key: "path", label: "相对路径 .xlsx（存到数据目录 excel_tables 内，支持 ${sn}）", required: true },
    { key: "sheet", label: "工作表名称（默认 机台号）" },
    { key: "start_row", label: "起始行号（从 1 开始）", number: true },
    { key: "start_col", label: "起始列号（1=A 列，4=D 列）", number: true },
    { key: "title_row", label: "大标题所在绝对行号（可选，0 表示无）", number: true },
    { key: "number_format", label: "浮点数显示格式（默认 0.0000）" },
  ],
  camera_snapshot: [
    { key: "host", label: "摄像头设备 IP（默认 192.168.4.1）" },
    { key: "port", label: "摄像头流端口（默认 82）", number: true },
    { key: "sn", label: "机器 SN（取最后 7 位命名，支持 ${变量}）" },
    { key: "filename", label: "指定文件名（可选，填了则优先于 sn 后 7 位）" },
    { key: "save_dir", label: "保存目录（留空存数据目录 camera_images，相对路径按数据目录解析）" },
    { key: "skip_frames", label: "丢弃开头旧帧数（默认 1，取更新的一帧）", number: true },
    { key: "min_bytes", label: "最小有效 JPEG 字节数（默认 512）", number: true },
    { key: "timeout_ms", label: "连接与抓帧超时 ms（默认 15000）", number: true },
    { key: "open_file", label: "保存后自动打开图片（仿真模式不弹窗）", bool: true, boolDefault: true },
    { key: "inspect", label: "算法建议 profile 名（可选，如 a1s_cam_6_chart；填了保存后顺带算建议写入打印）" },
  ],
  camera_inspect: [
    { key: "profile", label: "算法 profile 名或内联 JSON 对象（内置 a1s_cam_1_clear ~ a1s_cam_6_chart）", required: true },
    { key: "image_path", label: "待判图片路径（选填，填了直接判这张图、不重新抓摄像头）" },
    { key: "host", label: "摄像头设备 IP（不填 image_path 时现场抓帧用）" },
    { key: "port", label: "摄像头流端口（默认 82）", number: true },
    { key: "sn", label: "机器 SN（抓帧保存取后 7 位命名，支持 ${变量}）" },
    { key: "filename", label: "抓帧保存文件名（选填，优先于 sn）" },
    { key: "save_dir", label: "抓帧保存目录（留空存数据目录 camera_images）" },
    { key: "annotate", label: "本地保存 *_annotated.jpg 标注图（不上传 Hub）", bool: true, boolDefault: true },
    { key: "open_file", label: "抓帧保存后自动打开图片（默认关闭）", bool: true, boolDefault: false },
    { key: "timeout_ms", label: "抓帧超时 ms（默认 15000）", number: true },
  ],
  switch_transport: [
    { key: "transport", label: "目标通讯类型", options: [{ value: "tcp", label: "WiFi / TCP（当前仅支持）" }] },
    { key: "match_name", label: "机器名（按广播名精确匹配，支持 ${变量}，建议填）" },
    { key: "host", label: "设备 IP（留空先按名字匹配广播，再用通讯项配置）" },
    { key: "tcp_port", label: "TCP 端口（默认 2222）", number: true },
    { key: "timeout_ms", label: "超时 ms（默认 15000）", number: true },
  ],
  config_set: [{ key: "key", label: "参数键名", required: true }, { key: "value", label: "参数值", required: true }, { key: "timeout_ms", label: "超时 ms（可选）", number: true }],
  config_get: [{ key: "key", label: "参数键名", required: true }, { key: "timeout_ms", label: "超时 ms（可选）", number: true }],
  download_file: [{ key: "path", label: "设备文件路径（仅文件，不含目录）", required: true, picker: "file" }, { key: "local_path", label: "本地保存路径（填目录会自动补文件名）", required: true, localPicker: "save" }, { key: "timeout_ms", label: "单帧/握手超时 ms（留空取连接配置）", number: true }],
  upload_file: [{ key: "local_path", label: "本地文件路径", required: true, localPicker: "open" }, { key: "path", label: "设备保存路径", required: true }, { key: "timeout_ms", label: "单帧/握手超时 ms（留空取连接配置）", number: true }],
  upload_tfcard_bundle: [
    { key: "bundle", label: "TF 卡 zip 包文件名（默认在数据目录 tfcard/ 下查找，留空按 variant 匹配）" },
    { key: "variant", label: "机型目录变体（如 A1SATC / A1S，默认 A1SATC）" },
    { key: "remote_root", label: "SD 卡目标根目录（默认 /sd，已有同名文件直接覆盖）" },
    { key: "per_file_timeout_ms", label: "单文件上传超时 ms（默认 180000）", number: true },
    { key: "timeout_ms", label: "整包上传总预算 ms（默认 1500000）", number: true },
  ],
  tfcard_check: [
    { key: "path", label: "检测目录（默认 /sd；对它发 ls，可读即通过）" },
    { key: "label", label: "检测标签（写入结果原因文案，默认「TF 卡检测」，可填「升级前检测」等）" },
    { key: "timeout_ms", label: "检测超时 ms（默认 8000，卡未挂载时按此超时快速失败）", number: true },
  ],
  tfcard_sync: [
    { key: "variant", label: "机型（machine_files 下的子目录名，默认 A1SATC）" },
    { key: "source_dir", label: "源目录覆盖（默认留空：数据目录 machine_files/<机型>/ 优先，其次程序内置）" },
    { key: "remote_root", label: "卡上目标根目录（默认 /sd）" },
    { key: "timeout_ms", label: "总预算 ms（默认 1500000）", number: true },
    { key: "per_file_timeout_ms", label: "单文件超时 ms（默认 180000）", number: true },
  ],
  tfcard_verify: [
    { key: "variant", label: "机型（machine_files 下的子目录名，默认 A1SATC）" },
    { key: "source_dir", label: "源目录覆盖（默认留空）" },
    { key: "remote_root", label: "卡上目标根目录（默认 /sd）" },
    { key: "per_file_timeout_ms", label: "单文件校验超时 ms（默认 60000）", number: true },
  ],
  discover: [{ key: "timeout_ms", label: "监听时长 ms（默认 3000）", number: true }, { key: "udp_port", label: "UDP 广播端口（默认 3333）", number: true }],
  raw: [
    { key: "command", label: "原始指令文本", required: true },
    { key: "include_info", label: "返回固件信息行（G/M 代码提示行与终帧一并返回）", bool: true },
    { key: "timeout_ms", label: "超时 ms（默认通讯项配置）", number: true },
  ],
  raw_frame: [
    { key: "frame", label: "完整帧 HEX（帧头 8668…帧尾 55AA，CRC 按当前变体校验）", required: true },
    { key: "timeout_ms", label: "收应答超时 ms（默认通讯项配置）", number: true },
  ],
};

/** 手动控制页的指令分组。carveraOperations 全部操作都在流程编辑器可选；
 *  手动页不露出 wait_for（轮询助手）与流程测试辅助操作（camera_inspect / firmware_upgrade / signal_check /
 *  monitor_motion / set_machine_name / write_sn / spindle_speed / move_machine / probe_charge_test / vcal_wait / write_local_file / tfcard_check 等）。 */
export const manualOpGroups = [
  { title: "状态与查询", ops: ["status", "diagnose", "version", "sn", "model", "model_info", "sys_time", "sys_time_info", "ftype", "query_time"] },
  { title: "加工控制", ops: ["play", "suspend", "resume", "abort", "hold", "resume_hold", "estop", "unlock", "reset", "sync_time", "playing_file", "timelapse_on", "timelapse_off"] },
  { title: "运动与原点", ops: ["jog", "move", "wait_motion", "home", "set_work_position", "set_work_origin", "probe_work_origin", "goto"] },
  { title: "刀具", ops: ["change_tool", "drop_tool", "calibrate_tool", "set_tool_number"] },
  { title: "激光与探针", ops: ["laser_enter", "laser_exit", "laser_test_enter", "laser_test_exit", "set_laser_power", "probe_pair", "probe_laser_on", "probe_address"] },
  { title: "主轴与辅助", ops: ["spindle_on", "spindle_off", "spindle_fan_on", "spindle_fan_off", "machine_fan_on", "machine_fan_off", "vacuum_on", "vacuum_off", "light_on", "light_off", "air_blow_on", "air_blow_off", "ext_out_on", "ext_out_off", "beep_on", "beep_off", "tool_sensor_power_on", "tool_sensor_power_off", "wp_change_power_on", "wp_change_power_off", "set_aux_mode", "set_feed_override", "set_spindle_override"] },
  { title: "探测与调平", ops: ["clear_leveling", "do_margin", "do_zprobe", "do_leveling", "config_and_run"] },
  { title: "文件管理", ops: ["list_files", "mkdir", "remove", "rename", "download_file", "upload_file", "upload_tfcard_bundle"] },
  { title: "网络与配置", ops: ["wifi_scan", "wifi_connect", "wifi_disconnect", "wifi_ap_info", "host_wifi_ap_info", "host_wifi_connect", "ble_scan", "camera_snapshot", "softap_refresh", "switch_transport", "discover", "config_set", "config_get", "config_restore", "config_default", "raw", "raw_frame"] },
];

/** 老化通道状态的中文说明（与后端 aging.STATUS_LABELS 一致）。 */
export const agingStatusLabels: Record<string, string> = {
  IDLE: "未开始", RUNNING: "运行中", PASS: "通过", FAIL: "失败", STOPPED: "已停止", ERROR: "异常", INTERRUPTED: "已中断",
};

/** 老化任务状态的中文说明。 */
export const agingJobStatusLabels: Record<string, string> = {
  IDLE: "未开始", RUNNING: "老化中", FINISHED: "已结束",
};

/** 循环状态码 → 徽标样式类名（badge-*）：已停止/中断/未开始按灰色，异常按红色。 */
export const agingBadgeClass: Record<string, string> = {
  IDLE: "badge-idle", RUNNING: "badge-running", PASS: "badge-pass", FAIL: "badge-fail", STOPPED: "badge-idle",
  ERROR: "badge-fail", INTERRUPTED: "badge-idle",
};

export function agingStatusText(status?: string): string {
  return agingStatusLabels[status || ""] || status || "";
}

/** 趋势图曲线配色（多条监控变量叠加时按顺序取用）。 */
export const metricColors = ["#f0b64a", "#4cc9f0", "#4ade80", "#e8833f", "#c084fc", "#f472b6", "#a3e635", "#facc15"];

/**
 * 固件部件的种子默认名单：运行时名单存后端 settings、固件管理页「部件管理」可增删改，
 * 页面下拉一律用 stores/data.ts 的 data.firmwareComponents（GET /api/firmware/components）。
 * 这份常量只作请求失败时的保底初值，与后端 flasher.DEFAULT_FIRMWARE_COMPONENTS 保持一致。
 */
export const FIRMWARE_COMPONENTS = ["运控", "主控", "主轴电机", "打刀电机", "3D探针无线通讯模块"] as const;

/**
 * 探针电压读数 0 的说明（手动页状态格 / 设备诊断页状态条共用）。
 * 机器状态里的 W: 只是「最后一次收到的探针电压上报」，开机初值 0.00、主板不轮询、也不会过期——
 * 读到 0 就是开机以来控制器没收到过探针的上报。官方排障页把「电压一直是 0.0 V」归因于探针没配对或电池故障。
 */
export const PROBE_ZERO_HINT = "机器上报探针电压 0（W:0.00）：开机以来控制器没收到过无线探针的电压上报——固件只在收到上报时才更新这个值，也不轮询。官方排障里「电压一直是 0.0 V」的首要原因是探针没和这台机器配对，其次是探针没电或电池故障。10 秒自查：① 把探针放进充电座，确认「设备诊断」页的「无线探针充电」是开的（M841），充电黄灯亮说明在充电；② 按一下探针尖端，看「设备诊断 → 状态监测 → 探针」有没有点亮——不亮就是没配对，到「指令操作 → 激光与探针 → 无线探针配对」重新配对（30 秒内把探针按住约 10 秒，绿灯快闪后慢闪 5 次即成功）。";
