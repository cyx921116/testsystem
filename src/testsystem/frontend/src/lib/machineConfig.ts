/**
 * 机器配置目录：设备 SD 卡 config.txt 的键值清单（与官方控制器 config_ca1.json 同源）。
 *
 * - `type` 决定编辑控件：bool 开关 / numeric 数字 / options 下拉 / string 文本；
 * - 分组（group）按官方设置页的标题行切分，section 分「基础 / 高级」两档，恢复页单独交互；
 * - 值一律是字符串（config-get 原样），bool 用 "true"/"false"，数值保持设备侧原样。
 */

export interface MachineConfigEntry {
  type: "bool" | "numeric" | "options" | "string";
  /** config.txt 的键名（config-get sd <key> / config-set sd <key> <value>） */
  key: string;
  title: string;
  desc?: string;
  options?: string[];
  /** 出厂默认值（只用于展示参考，实际值以设备返回为准） */
  default?: string;
}

export interface MachineConfigGroup {
  section: "basic" | "advanced";
  group: string;
  entries: MachineConfigEntry[];
}

export const MACHINE_CONFIG_GROUPS: MachineConfigGroup[] = [
  {
    section: "basic",
    group: "照明灯",
    entries: [
      { type: "bool", key: "switch.light.startup_state", title: "开启照明灯", desc: "是否默认开启照明灯", default: "true" },
      { type: "numeric", key: "light.turn_off_min", title: "照明灯关闭分钟数", desc: "空闲指定分钟后关闭照明灯（0 表示永不关闭）", default: "0.0" },
    ],
  },
  {
    section: "basic",
    group: "安全",
    entries: [
      { type: "bool", key: "stop_on_cover_open", title: "开启时停止", desc: "加工过程中打开盖子时停止", default: "false" },
    ],
  },
  {
    section: "basic",
    group: "电源管理",
    entries: [
      { type: "bool", key: "power.auto_sleep", title: "自动休眠", desc: "允许机器自动进入休眠模式", default: "false" },
      { type: "numeric", key: "power.auto_sleep_min", title: "自动休眠分钟数", desc: "空闲指定分钟后进入休眠模式（1 - 30）", default: "5" },
    ],
  },
  {
    section: "basic",
    group: "主按钮",
    entries: [
      {
        type: "options",
        key: "main_button_long_press_enable",
        title: "主按钮长按功能",
        desc: "按下3秒后触发：None 不执行任何操作；Sleep 进入休眠模式；Repeat 重复上一个任务；ToolChange 夹爪开合换刀（社区固件）",
        options: ["None", "Sleep", "Repeat", "ToolChange"],
        default: "None",
      },
    ],
  },
  {
    section: "basic",
    group: "蜂鸣器",
    entries: [
      { type: "bool", key: "switch.beep.enable", title: "蜂鸣器开关", desc: "是否启用蜂鸣器", default: "true" },
    ],
  },
  {
    section: "advanced",
    group: "坐标",
    entries: [
      { type: "numeric", key: "coordinate.anchor1_x", title: "基准点1 X坐标", desc: "基准点1的 X 机器坐标", default: "-291.0" },
      { type: "numeric", key: "coordinate.anchor1_y", title: "基准点1 Y坐标", desc: "基准点1的 Y 机器坐标", default: "-203.0" },
      { type: "numeric", key: "coordinate.anchor2_offset_x", title: "基准点2 X相对偏移", desc: "基准点2相对基准点1的 X 偏移", default: "88.5" },
      { type: "numeric", key: "coordinate.anchor2_offset_y", title: "基准点2 Y相对偏移", desc: "基准点2相对基准点1的 Y 偏移", default: "45.0" },
      { type: "numeric", key: "coordinate.reference_tool_mz", title: "参考刀具 Z 机器坐标", desc: "空夹刀探测时的 Z 机器坐标", default: "-115.34" },
      { type: "numeric", key: "coordinate.rotation_offset_x", title: "旋转模块 X 相对偏移", desc: "旋转模块相对基准点1的 X 偏移", default: "41.5" },
      { type: "numeric", key: "coordinate.rotation_offset_y", title: "旋转模块 Y 相对偏移", desc: "旋转模块相对基准点1的 Y 偏移", default: "82.5" },
      { type: "numeric", key: "coordinate.rotation_offset_z", title: "旋转模块 Z 相对偏移", desc: "旋转模块相对卡盘中心的 Z 偏移", default: "23.0" },
      { type: "numeric", key: "coordinate.anchor_width", title: "基准点宽度", desc: "基准点的宽度", default: "15.0" },
      { type: "numeric", key: "coordinate.anchor_length", title: "基准点长度", desc: "基准点的长度", default: "100.0" },
      { type: "numeric", key: "coordinate.worksize_x", title: "X轴工作范围", desc: "工作区域宽度", default: "300.0" },
      { type: "numeric", key: "coordinate.worksize_y", title: "Y轴工作范围", desc: "工作区域高度", default: "200.0" },
      { type: "numeric", key: "coordinate.clearance_x", title: "X安全高度", desc: "安全位置的 X 机器坐标", default: "-5.0" },
      { type: "numeric", key: "coordinate.clearance_y", title: "Y安全高度", desc: "安全位置的 Y 机器坐标", default: "-21.0" },
      { type: "numeric", key: "coordinate.clearance_z", title: "Z安全高度", desc: "安全位置的 Z 机器坐标", default: "-3.0" },
      { type: "bool", key: "soft_endstop.enable", title: "软限位", desc: "开启后预检 G 代码是否会超出行程限制", default: "false" },
      { type: "numeric", key: "soft_endstop.x_min", title: "X最小坐标", desc: "X 轴最小坐标", default: "-302.0" },
      { type: "numeric", key: "soft_endstop.y_min", title: "Y最小坐标", desc: "Y 轴最小坐标", default: "-212.0" },
      { type: "numeric", key: "soft_endstop.z_min", title: "Z最小坐标", desc: "Z 轴最小坐标", default: "-121.0" },
      { type: "numeric", key: "delta_steps_per_mm", title: "A轴每度微步数", desc: "旋转轴每度的微步数（更换 A 轴齿轮后需调整）", default: "888.888889" },
    ],
  },
  {
    section: "advanced",
    group: "运动",
    entries: [
      { type: "numeric", key: "default_feed_rate", title: "默认进给速度", desc: "未指定 F 参数时的进给速度（mm/min）", default: "1000" },
      { type: "numeric", key: "default_seek_rate", title: "默认空移速度", desc: "G0 快速移动速度（mm/min）", default: "3000" },
      { type: "numeric", key: "alpha_max_rate", title: "X轴最大速度", desc: "X 轴最大进给速度（mm/min）", default: "3000.0" },
      { type: "numeric", key: "beta_max_rate", title: "Y轴最大速度", desc: "Y 轴最大进给速度（mm/min）", default: "3000.0" },
      { type: "numeric", key: "gamma_max_rate", title: "Z轴最大速度", desc: "Z 轴最大进给速度（mm/min）", default: "2000.0" },
      { type: "numeric", key: "delta_max_rate", title: "旋转轴最大速度", desc: "A 轴最大旋转速度（度/min）", default: "1800.0" },
      { type: "numeric", key: "acceleration", title: "XYZ加速度", desc: "X/Y/Z 轴加速度（mm/s²）", default: "150" },
      { type: "numeric", key: "delta_acceleration", title: "旋转加速度", desc: "旋转轴加速度（度/s²）", default: "360.0" },
      { type: "bool", key: "atc.skip_path_origin", title: "加工开始跳过路径原点", desc: "开启后加工开始只移动到安全高度再执行，不先回路径原点", default: "false" },
    ],
  },
  {
    section: "advanced",
    group: "WiFi",
    entries: [
      { type: "string", key: "wifi.machine_name", title: "机器 WiFi 名称", desc: "WiFi 列表里显示的机器名", default: "CARVERA_AIR_01001" },
    ],
  },
  {
    section: "advanced",
    group: "激光",
    entries: [
      { type: "numeric", key: "laser_module_test_power", title: "激光测试功率", desc: "激光测试时的功率（0 - 1）", default: "0.01" },
      { type: "numeric", key: "laser_module_maximum_power", title: "激光最大功率", desc: "激光最大功率（0 - 1）", default: "1.0" },
      { type: "numeric", key: "laser_module_minimum_power", title: "激光最小功率", desc: "激光最小功率（0 - 1）", default: "0.0" },
      { type: "numeric", key: "laser_module_offset_x", title: "激光 X 相对偏移", desc: "激光模块相对主轴的 X 偏移", default: "0" },
      { type: "numeric", key: "laser_module_offset_y", title: "激光 Y 相对偏移", desc: "激光模块相对主轴的 Y 偏移", default: "0" },
      { type: "numeric", key: "laser_module_offset_z", title: "激光 Z 相对偏移", desc: "激光模块相对主轴的 Z 偏移", default: "-7.0" },
      { type: "numeric", key: "temperatureswitch.spindle.cooldown_power_laser", title: "激光冷却功率", desc: "激光模块冷却功率", default: "30.0" },
      { type: "bool", key: "laser_module_clustering", title: "激光聚类修复", desc: "开启后修复高清激光雕刻的随机偏差问题（LightBurn 场景）", default: "false" },
    ],
  },
  {
    section: "advanced",
    group: "自动调平探针",
    entries: [
      { type: "numeric", key: "zprobe.slow_feedrate", title: "探测慢速", desc: "Z 探针慢速（mm/s）", default: "0.8" },
      { type: "numeric", key: "zprobe.fast_feedrate", title: "探测快速", desc: "Z 探针快速（mm/s）", default: "5" },
      { type: "numeric", key: "zprobe.return_feedrate", title: "探测回退速度", desc: "Z 探针回退速度（mm/s）", default: "20" },
      { type: "numeric", key: "zprobe.probe_height", title: "探测高度", desc: "探测起始点离工作台的高度", default: "2" },
      { type: "numeric", key: "zprobe.max_z", title: "最大探测距离", desc: "Z 探针最大动作距离", default: "100" },
    ],
  },
  {
    section: "advanced",
    group: "主轴",
    entries: [
      { type: "numeric", key: "spindle.default_rpm", title: "默认转速", desc: "未指定转速时的默认值", default: "10000" },
      { type: "numeric", key: "spindle.max_rpm", title: "最大转速", desc: "机器允许的最大转速", default: "13000" },
      { type: "numeric", key: "temperatureswitch.spindle.threshold_temp", title: "冷却风扇启动温度", desc: "主轴风扇开/关的温度阈值", default: "35.0" },
      { type: "numeric", key: "temperatureswitch.spindle.cooldown_power_init", title: "冷却风扇起始功率", desc: "冷却风扇起始功率百分比（50 - 100）", default: "50.0" },
      { type: "numeric", key: "temperatureswitch.spindle.cooldown_power_step", title: "冷却风扇功率步进", desc: "每升温一度的冷却风扇功率增加步进", default: "10.0" },
      { type: "numeric", key: "temperatureswitch.spindle.cooldown_delay", title: "冷却延时（秒）", desc: "冷却在指定秒数后停止", default: "180" },
      { type: "numeric", key: "temperature_control.spindle.max_temp", title: "温度报警阈值", desc: "过热时告警并停机", default: "70" },
    ],
  },
];

/** 全部可读写的配置键（机器配置标签页批量取值用）。 */
export const MACHINE_CONFIG_KEYS: string[] = MACHINE_CONFIG_GROUPS.flatMap((group) => group.entries.map((entry) => entry.key));
