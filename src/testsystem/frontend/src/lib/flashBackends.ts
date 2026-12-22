/** 烧录后端的中文名与连接参数字段（固件烧录/烧录台共用）。
 *
 * 烧录台的行内“烧录方式 + 串口”直接按这里的主参数生成配置；命名通道卡片
 * （流程烧录用）也用同一份字段定义，避免两处配置项漂移。
 */

export const backendLabels: Record<string, string> = {
  simulator: "内置仿真器",
  esptool: "ESP32（esptool）",
  pyocd: "SWD（pyOCD）",
  forge_writer: "峰岹 ForgeWriter",
  flashmagic: "Flash Magic（LPC 系列）",
  cc2530: "CC2530（SmartRF）",
  jlink: "SEGGER J-Link",
  external_tool: "外部命令行工具",
};

export interface BackendField {
  key: string;
  label: string;
  type: "text" | "number" | "checkbox" | "select";
  default?: any;
  options?: { value: string; label: string }[];
  placeholder?: string;
  help?: string;
  required?: boolean;
  serialPort?: boolean;
  /** 收进「高级参数」：默认收起，少占版面 */
  advanced?: boolean;
}

export const BACKEND_FIELDS: Record<string, BackendField[]> = {
  simulator: [
    { key: "step_delay_ms", label: "每阶段仿真延迟 ms", type: "number", default: 50 },
    { key: "fail_at_stage", label: "注入失败的阶段（测试用）", type: "text", placeholder: "如：写入固件" },
  ],
  flashmagic: [
    { key: "serialport", label: "串口号", type: "text", default: "", required: true, serialPort: true },
    { key: "baudrate", label: "波特率", type: "number", default: 57600,
      help: "LPC1768 实测只在 57600 下 autobaud 可靠（115200/9600/38400 均失败）" },
    { key: "device", label: "器件名", type: "text", default: "LPC1768",
      help: "Flash Magic 器件名，如 LPC1768 / LPC1769（--device 参数）" },
    { key: "tool_path", label: "fm.exe 路径（可选）", type: "text", advanced: true,
      placeholder: "留空 = 用程序自带的 vendor/flash_magic 工具" },
    { key: "verify_device", label: "烧录后读回向量表校验（设备级）", type: "checkbox", default: true, advanced: true,
      help: "文件校验后再读回 0x0 的向量表：引导程序缺失/空片/复位向量异常会判失败，避免「显示成功但板子不启动」。与烧录选项 verify 开关独立——verify=false 快速模式下仍会执行" },
    { key: "full_erase", label: "整片擦除（--erasedevice）", type: "checkbox", default: false, advanced: true,
      help: "默认只擦固件覆盖的扇区：烧应用保留引导程序、烧引导程序保留应用，两者可以分别选、分别烧。勾选后整片擦除（两半都清空，之后要按顺序分别烧）" },
    { key: "app_base_address", label: "应用链接基址（可选）", type: "text", advanced: true,
      placeholder: "LPC1768 默认 0x4000（前 16KB 是 bootloader 区）",
      help: "应用固件的链接基址，支持 0x 十六进制或十进制；特殊链接布局才需要改" },
    { key: "flash_size_kb", label: "Flash 容量 KB（向量表校验用）", type: "number", default: 512, advanced: true,
      help: "设备级读回校验按这个容量判复位向量是否越界；非 512KB 器件按实际容量填" },
    { key: "retries", label: "通讯中断自动重试次数", type: "number", default: 2, advanced: true,
      help: "真机写中途偶发丢通讯时重进 ISP 再来一遍，默认 2；0 = 不重试" },
    { key: "extra_args", label: "追加命令行参数（可选）", type: "text", advanced: true,
      help: "追加在 fm.exe 命令末尾，可带 --startapplication 之类的收尾参数（烧后读回任务排在它之前执行）" },
    { key: "timeout_ms", label: "超时 ms（留空自动）", type: "number", advanced: true,
      placeholder: "留空 = 按固件大小自动估算（≥5 分钟，约 4 分钟 + 2 秒/KB）；填写后按保存值原样执行",
      help: "整片擦除+烧录+校验总超时。~500KB 应用固件实测 6~8 分钟，留空自动估算约 18 分钟；填了就严格用填的值" },
  ],
  cc2530: [
    { key: "action", label: "烧录动作", type: "select", default: "auto", options: [
      { value: "auto", label: "auto · 按擦除/校验选项自动选" },
      { value: "EPV", label: "EPV · 擦除 + 烧录 + 校验" },
      { value: "EP", label: "EP · 擦除 + 烧录" },
      { value: "PV", label: "PV · 追加烧录 + 校验" },
      { value: "P", label: "P · 只烧录" },
      { value: "V", label: "V · 只校验" },
      { value: "CE", label: "CE · 整片擦除" },
    ], help: "SmartRF Flash Programmer 的动作；默认 auto 与流程/烧录台的擦除、校验选项一致" },
    { key: "board_id", label: "EB 板号（可选）", type: "number", advanced: true,
      help: "同时接多块 EB 时填板号（S(n)）；留空由工具任选一块" },
    { key: "tool_path", label: "SmartRF 安装目录 / exe（可选）", type: "text", advanced: true,
      placeholder: "留空 = 项目自带的 vendor/cc_tool/smartrf_flash_programmer" },
    { key: "timeout_ms", label: "超时 ms（留空自动）", type: "number", advanced: true,
      placeholder: "留空 = 60 秒；填写后按保存值原样执行",
      help: "单次 SmartRF 调用总超时；实际烧录约 1 秒，默认 60 秒足够工具启动与重试" },
    { key: "extra_args", label: "追加命令行参数（可选）", type: "text", advanced: true },
  ],
  esptool: [
    { key: "port", label: "串口号", type: "text", default: "", required: true, serialPort: true },
    { key: "baudrate", label: "波特率", type: "number", default: 921600 },
    { key: "base_address", label: "烧录基地址", type: "text", default: "0x0", help: "merge-bin 整包烧 0x0；只烧应用镜像填 0x10000" },
    { key: "connect_mode", label: "进下载模式", type: "select", default: "default_reset", options: [
      { value: "default_reset", label: "default_reset · DTR/RTS 自动复位" }, { value: "no_reset", label: "no_reset · 手动进 boot" },
    ] },
    { key: "no_stub", label: "不走 stub（慢速兼容模式）", type: "checkbox", default: false },
    { key: "erase_guard", label: "Flash 加密/安全启动时拒绝擦除", type: "checkbox", default: true },
    { key: "full_erase", label: "整片擦除（慢，默认关）", type: "checkbox", default: false, advanced: true,
      help: "默认写入时按扇区擦镜像覆盖的区域（esptool CLI 同款行为），省掉大容量芯片整片擦的 1~2 分钟；勾选后先整片擦再写入，仅在需要清空整片时勾选" },
    { key: "verify_boot", label: "启动镜像健康检查（读回 0x0 魔数）", type: "checkbox", default: true, advanced: true,
      help: "烧完读回 0x0 的 ESP 镜像头（magic 0xE9）：只烧了应用镜像而 bootloader 缺失/损坏时文件校验照样通过但板子起不来，这里判失败拦住假成功；特殊固件布局可关" },
    { key: "retries", label: "通讯失败自动重试次数", type: "number", default: 1, advanced: true,
      help: "USB-Serial/JTAG 原生 USB 偶发掉包/超时时整包重烧；0 = 不重试（最多 5 次）" },
    { key: "timeout_ms", label: "总超时 ms（留空自动）", type: "number", advanced: true,
      placeholder: "留空 = 按固件大小自动估算（≥3 分钟，16MB 约 10.5 分钟）",
      help: "连接+擦除+写入+校验+复位总超时。留空自动按大小估算（16MB 整包实测约 2.5 分钟）；填写后按保存值原样执行" },
  ],
  pyocd: [
    { key: "target", label: "目标器件", type: "text", default: "", required: true, placeholder: "如 STM32G431VBTx / stm32f103rc / lpc1768",
      help: "填厂商器件名（大小写不敏感）。STM32G431VBTx 等 STM32G4 型号由随包的 vendor/cmsis_pack 器件包支持；其它型号把对应 .pack 放进该目录或下方「CMSIS Pack 路径」" },
    { key: "probe_serial", label: "探针序列号（多探针时填）", type: "text", advanced: true },
    { key: "frequency", label: "SWD 频率 Hz", type: "number", default: 4000000, advanced: true },
    { key: "base_address", label: "基地址（.bin）", type: "text", placeholder: "留空 = Flash 起始", advanced: true },
    { key: "pack", label: "CMSIS Pack 路径（可选）", type: "text", placeholder: "留空 = 自动用 vendor/cmsis_pack 随包器件包", advanced: true,
      help: "填 .pack 文件或放 .pack 的目录；随包已带 STM32G4（Keil.STM32G4xx_DFP），内置型号（STM32F1/LPC1768 等）和随包能认出的型号无需填写" },
    { key: "chip_erase", label: "擦除方式", type: "select", default: "auto", advanced: true, options: [
      { value: "auto", label: "auto · 自动选最快" }, { value: "sector", label: "sector · 按扇区" }, { value: "chip", label: "chip · 整片" },
    ] },
    { key: "connect_mode", label: "连接方式", type: "select", default: "halt", advanced: true, options: [
      { value: "halt", label: "halt · 停在复位向量（默认）" }, { value: "under_reset", label: "under_reset · 复位下连接（个别板子）" },
    ], help: "烧前连接目标的方式；个别板子 halt 连不上时换 under_reset" },
    { key: "smart_flash", label: "托管编程（smart_flash）", type: "checkbox", default: true, advanced: true,
      help: "pyOCD 按需擦写的快速路径，默认开；个别芯片兼容性异常时关闭，改为整片擦+逐页写" },
    { key: "timeout_ms", label: "总超时 ms", type: "number", default: 180000, advanced: true,
      help: "连接+擦除+编程+回读校验+复位总超时，默认 180 秒；填写后按保存值原样执行" },
  ],
  forge_writer: [
    { key: "chip_index", label: "芯片型号索引（-F）", type: "number", default: 7,
      help: "对照工具界面 Chip Type 下拉顺序（文档：F0=FU68XX、F1=FU6812、F2=FU6813…）；本台架 FU6861L 实测 7" },
    { key: "timeout_ms", label: "烧录总超时 ms（擦除+烧录+校验）", type: "number", default: 120000, advanced: true,
      help: "擦除+烧录+校验三次工具调用共用这一份总预算，默认 120 秒；填写后按保存值原样执行" },
    { key: "usb_vid", label: "烧录器 USB VID", type: "text", default: "1B3F", advanced: true,
      help: "USB Debug Adapter 的 VID（默认 1B3F）；烧录期间每秒检查，设备被拔掉/掉线立即判失败" },
    { key: "tool_stall_s", label: "工具无活动超时（秒，0=关）", type: "number", default: 60, advanced: true,
      help: "工具连续这么久没有任何日志/弹窗活动就判定通讯中断并结束烧录" },
    { key: "tool_path", label: "FTMcuForgeWriter.exe 路径（可选）", type: "text", advanced: true,
      placeholder: "留空 = 用程序自带的 vendor/forge_writer 工具" },
    { key: "extra_args", label: "追加命令行参数（可选）", type: "text", advanced: true },
    { key: "usb_check", label: "烧录前 USB 在位预检", type: "checkbox", default: true, advanced: true,
      help: "烧录前按 VID 确认 USB Debug Adapter 在位，不在位直接判失败（不发任务给工具）；个别虚拟化环境检测异常时可关" },
  ],
  jlink: [
    { key: "chip_name", label: "器件名", type: "text", default: "Cortex-M4", required: true },
    { key: "interface", label: "接口", type: "select", default: "SWD", options: [{ value: "SWD", label: "SWD" }, { value: "JTAG", label: "JTAG" }] },
    { key: "speed_khz", label: "速度 kHz", type: "number", default: 4000, advanced: true },
    { key: "base_address", label: "基地址", type: "text", default: "0x0", advanced: true },
    { key: "dll_path", label: "J-Link DLL 路径（可选）", type: "text", advanced: true,
      placeholder: "留空 = 默认安装的 JLink_x64.dll",
      help: "非默认安装位置或便携版 J-Link 软件包时，指定 DLL 完整路径" },
    { key: "timeout_ms", label: "总超时 ms", type: "number", default: 120000, advanced: true,
      help: "连接+擦除+下载+校验+复位总超时，默认 120 秒；填写后按保存值原样执行" },
  ],
  external_tool: [
    { key: "command", label: "命令模板", type: "text", required: true, placeholder: "如 STM32_Programmer_CLI -c port=COM7 -w ${firmware} -v -rst", help: "支持 ${firmware} ${sn} ${target} 变量" },
    { key: "timeout_ms", label: "超时 ms", type: "number", default: 120000, advanced: true,
      help: "外部命令总超时，默认 120 秒；填写后按保存值原样执行" },
    { key: "success_text", label: "成功关键字（可选）", type: "text", advanced: true, help: "返回码 0 且输出包含该文本才算成功" },
  ],
};

/** 烧录台行内只展示一个“主连接参数”：串口类选串口，其余填必要的目标/索引。 */
export interface PrimaryField {
  key: string;
  label: string;
  kind: "serialPort" | "text" | "number";
  placeholder?: string;
}

export const PRIMARY_FIELDS: Record<string, PrimaryField> = {
  flashmagic: { key: "serialport", label: "串口", kind: "serialPort" },
  cc2530: { key: "", label: "", kind: "text" },
  esptool: { key: "port", label: "串口", kind: "serialPort" },
  pyocd: { key: "target", label: "目标器件", kind: "text", placeholder: "STM32G431VBTx / stm32f103rc" },
  forge_writer: { key: "chip_index", label: "芯片索引", kind: "number", placeholder: "7" },
  jlink: { key: "chip_name", label: "器件名", kind: "text", placeholder: "Cortex-M4" },
  external_tool: { key: "command", label: "命令模板", kind: "text", placeholder: "烧录命令（含 ${firmware}）" },
  simulator: { key: "", label: "", kind: "text" },
};

/** 后端默认配置（含高级项默认值）；主参数由调用方覆盖。 */
export function backendDefaults(backend: string): Record<string, any> {
  const config: Record<string, any> = {};
  (BACKEND_FIELDS[backend] ?? []).forEach((field) => {
    if (field.default !== undefined) config[field.key] = field.default;
  });
  return config;
}
