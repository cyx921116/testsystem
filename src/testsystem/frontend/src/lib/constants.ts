/** 共享常量：协议图标、动作/断言文案、Carvera 设备操作与参数规格、手动控制指令分组。 */

/** 协议缩写图标（通讯配置页左侧导航）。 */
export const protocolSymbols: Record<string, string> = {
  simulator: "SIM", serial: "COM", can: "CAN", tcp: "TCP", modbus: "MB",
  bluetooth: "BLE", wifi: "WiFi", mqtt: "MQTT", jlink: "JLK", carvera: "CVR",
};

/** 动作类型 → 中文名。 */
export const actionLabels: Record<string, string> = {
  request: "发送并等待响应", send: "仅发送", receive: "等待接收", execute: "设备操作",
  set: "设置变量", assert: "结果断言", sleep: "延时等待", flash: "固件烧录", print: "打印变量",
};

/** 动作类型 → 节点角标缩写。 */
export const actionSymbols: Record<string, string> = {
  request: "REQ", send: "TX", receive: "RX", execute: "EXE",
  set: "SET", assert: "IF", sleep: "WAIT", flash: "FLASH", print: "LOG",
};

/** 断言操作符 → 中文名。 */
export const operatorLabels: Record<string, string> = {
  equals: "等于", not_equals: "不等于", contains: "包含", not_contains: "不包含",
  regex: "正则匹配", gt: "大于", gte: "大于等于", lt: "小于", lte: "小于等于",
  between: "数值区间", truthy: "为真", exists: "存在且非空",
};

/** Carvera/Makera 设备操作（与 protocols.py 的 execute 分支一一对应）。 */
export const carveraOperations: Record<string, string> = {
  status: "查询机器状态",
  diagnose: "查询诊断数据",
  version: "查询固件版本",
  model_info: "查询机器型号（结构化）",
  sn: "查询出厂 SN",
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
  set_feed_override: "设置进给倍率",
  set_spindle_override: "设置转速倍率",
  set_aux_mode: "自动功能开关（集尘/吹气/清理/静电）",
  spindle_on: "打开主轴",
  spindle_off: "关闭主轴",
  spindle_fan_on: "打开主轴风扇",
  spindle_fan_off: "关闭主轴风扇",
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
  config_set: "修改 Config 参数",
  config_get: "读取 Config 参数",
  config_restore: "从默认恢复 Config",
  config_default: "保存为默认 Config",
  playing_file: "查询当前加工文件",
  download_file: "下载设备文件",
  upload_file: "上传文件到设备",
  discover: "UDP 发现设备",
  raw: "原始指令",
};

/** 各 Carvera 操作的参数输入项规格：number 数字框、bool 是/否下拉、options 枚举下拉、picker 设备文件下拉、localPicker 工作站文件浏览。 */
export interface CarveraParamSpec {
  key: string;
  label: string;
  number?: boolean;
  bool?: boolean;
  boolDefault?: boolean;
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
    { key: "path", label: "G 代码路径（设备端，如 /sd/gcodes/a.nc）", picker: "file" },
    { key: "local_path", label: "本地 G 代码（可选，选择后先上传到设备）", localPicker: "open" },
  ],
  jog: [{ key: "axis", label: "轴", options: carveraAxisOptions }, { key: "distance", label: "步长（带符号，非 0）", number: true }],
  set_work_position: [{ key: "axis", label: "轴", options: carveraAxisOptions }, { key: "value", label: "工作坐标值", number: true }],
  set_work_origin: [{ key: "x", label: "工作原点 X", number: true }, { key: "y", label: "工作原点 Y", number: true }],
  probe_work_origin: [{ key: "probe_height", label: "Probe Height", number: true }, { key: "tool_diameter", label: "Tool Diameter", number: true }],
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
  change_tool: [{ key: "tool", label: "刀具号（0~1000，8888 激光，9999 3D 探针，-1 卸刀）", number: true }],
  set_tool_number: [{ key: "tool", label: "刀具号（0~1000）", number: true }],
  set_laser_power: [{ key: "percent", label: "激光输出比率 %（10~100）", number: true }],
  spindle_on: [{ key: "rpm", label: "主轴转速（0~15000）", number: true }],
  spindle_fan_on: [{ key: "percent", label: "风扇功率 %（20~100）", number: true }],
  vacuum_on: [{ key: "percent", label: "集尘功率 %（0~100）", number: true }],
  ext_out_on: [{ key: "percent", label: "外部输出功率 %（0~100）", number: true }],
  set_aux_mode: [
    { key: "feature", label: "功能", options: [
      { value: "extout", label: "自动外部输出（Air/Z1）" },
      { value: "vacuum", label: "自动集尘（Carvera）" },
      { value: "blow", label: "自动主轴吹气" },
      { value: "bed_clean", label: "台面自动清理" },
      { value: "esd", label: "静电清除模式" },
    ] },
    { key: "enabled", label: "开启", bool: true, boolDefault: true },
  ],
  do_margin: [...carveraXYParams, { key: "scan_margin", label: "扫描边界（Scan Margin）", bool: true }, { key: "xmax", label: "X 最大值（勾选扫描时）", number: true }, { key: "ymax", label: "Y 最大值（勾选扫描时）", number: true }],
  do_zprobe: [...carveraXYParams, { key: "probe_x", label: "探测点 X 偏移", number: true }, { key: "probe_y", label: "探测点 Y 偏移", number: true }],
  do_leveling: [...carveraXYParams, ...carveraLevelingParams],
  config_and_run: [
    { key: "path", label: "G 代码路径（设备端）", picker: "file" },
    { key: "local_path", label: "本地 G 代码（可选，选择后先上传到设备）", localPicker: "open" },
    ...carveraXYParams,
    { key: "scan_margin", label: "扫描加工边界", bool: true },
    { key: "xmax", label: "X 最大值（扫描时）", number: true },
    { key: "ymax", label: "Y 最大值（扫描时）", number: true },
    { key: "z_probe", label: "Z 轴高度探测", bool: true },
    { key: "probe_x", label: "探测点 X 偏移（Z 探测时）", number: true },
    { key: "probe_y", label: "探测点 Y 偏移（Z 探测时）", number: true },
    { key: "leveling", label: "自动调平", bool: true },
    ...carveraLevelingParams,
  ],
  set_feed_override: [{ key: "percent", label: "进给倍率 %（50~200）", number: true }],
  set_spindle_override: [{ key: "percent", label: "转速倍率 %（50~200）", number: true }],
  sync_time: [{ key: "timestamp", label: "Unix 时间戳（留空为当前时间）", number: true }],
  list_files: [{ key: "path", label: "目录路径（默认 /sd/gcodes）", picker: "dir" }],
  mkdir: [{ key: "path", label: "目录路径" }],
  remove: [{ key: "path", label: "文件/目录路径", picker: "any" }],
  rename: [{ key: "src", label: "原路径", picker: "any" }, { key: "dst", label: "新路径" }],
  wifi_connect: [{ key: "ssid", label: "热点名称" }, { key: "password", label: "密码" }],
  config_set: [{ key: "key", label: "参数键名" }, { key: "value", label: "参数值" }],
  config_get: [{ key: "key", label: "参数键名" }],
  download_file: [{ key: "path", label: "设备文件路径", picker: "file" }, { key: "local_path", label: "本地保存路径", localPicker: "save" }],
  upload_file: [{ key: "local_path", label: "本地文件路径", localPicker: "open" }, { key: "path", label: "设备保存路径" }],
  discover: [{ key: "timeout_ms", label: "监听时长 ms（默认 3000）", number: true }],
  raw: [{ key: "command", label: "原始指令文本" }],
};

/** 手动控制页的指令分组（覆盖 carveraOperations 全部规约指令）。 */
export const manualOpGroups = [
  { title: "状态与查询", ops: ["status", "diagnose", "version", "sn", "model_info", "sys_time_info", "ftype", "query_time"] },
  { title: "加工控制", ops: ["play", "suspend", "resume", "abort", "hold", "resume_hold", "estop", "unlock", "reset", "sync_time", "playing_file", "timelapse_on", "timelapse_off"] },
  { title: "运动与原点", ops: ["jog", "home", "set_work_position", "set_work_origin", "probe_work_origin", "goto"] },
  { title: "刀具", ops: ["change_tool", "drop_tool", "calibrate_tool", "set_tool_number"] },
  { title: "激光与探针", ops: ["laser_enter", "laser_exit", "laser_test_enter", "laser_test_exit", "set_laser_power", "probe_pair", "probe_laser_on"] },
  { title: "主轴与辅助", ops: ["spindle_on", "spindle_off", "spindle_fan_on", "spindle_fan_off", "vacuum_on", "vacuum_off", "light_on", "light_off", "air_blow_on", "air_blow_off", "ext_out_on", "ext_out_off", "beep_on", "beep_off", "tool_sensor_power_on", "tool_sensor_power_off", "wp_change_power_on", "wp_change_power_off", "set_aux_mode", "set_feed_override", "set_spindle_override"] },
  { title: "探测与调平", ops: ["clear_leveling", "do_margin", "do_zprobe", "do_leveling", "config_and_run"] },
  { title: "文件管理", ops: ["list_files", "mkdir", "remove", "rename", "download_file", "upload_file"] },
  { title: "网络与配置", ops: ["wifi_scan", "wifi_connect", "wifi_disconnect", "discover", "config_set", "config_get", "config_restore", "config_default", "raw"] },
];
