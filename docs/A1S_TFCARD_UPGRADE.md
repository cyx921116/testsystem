# Makera A1S 机载固件升级与 TF 卡机制（固件摸底）

- 依据：**Makera A1S v0.0.13.0.0.9 与 v0.0.14.0.0.10 官方聚合包里的 16 MB 整片镜像**（`Mainboard-flash.bin` / `Makera_A1S_Mainboard-flash.bin`）的 ESP32-S3 应用反汇编；两版在本文涉及的机制上**行为一致**。
- 方法与工具：见 [附录 A](#附录-a分析方法与反汇编工具)（Xtensa 解码规则 + 分析脚本用法）。
- 关联文档：[FIRMWARE_FLASH.md](FIRMWARE_FLASH.md)（烧录后端与包格式）、[PROJECT_GUIDE.md](PROJECT_GUIDE.md)（总体）、[WIFI.md](WIFI.md)、[BLUFI.md](BLUFI.md)。

## 1. 结论速览

**「TF 卡开机是空的」要分两种情况：**

| TF 卡状态 | 能否上传固件更新（聚合包） | 能否上传电脑本地文件 |
| --- | --- | --- |
| **已格式化 FAT 但没有文件**（空文件系统） | ✅ 能 | ✅ 能（传 `/sd/gcodes/...` 前必须先 `mkdir /sd/gcodes`） |
| **完全空白/未格式化**（无文件系统） | ❌ 不能 | ❌ 不能（`/sd` 不存在） |
| 未格式化卡在位时开机 | 挂载失败，`tf_card_monitor` 每 ~200ms 重试；插入已格式化卡会自动挂载 | 同左 |

- `/sd` = **卡根目录**，没有机型 chroot（纠正 PROJECT_GUIDE 旧结论，见 §10.3）。
- 机载 OTA **不读 config.txt**，空文件卡照样能升级；唯一硬前提是卡要能挂载。
- 上传目标文件的**父目录不会自动创建**（固件只自动建 `.md5`/`.lz` 记录目录，且 `mkdir` 非递归）。
- 线上聚合包是 **v2 头（32 字节）**：上传成功后**不会自动触发 OTA**，必须显式发 `upgrade` 命令（测试系统已按此实现）。
- **WiFi 与卡内容的关系**：无卡 / 空卡时机器热点照常起（名字回退 `Makera_XX_XXXX`）、蓝牙配网与连 WiFi 照常可用（凭据在 flash NVS）；**只有「写机器名 `wifi.machine_name`」必须卡上有 config.txt**（§8），流程里把机器命名排在 TF 整包上传之后即可。

## 2. 整机架构（反汇编视角）

```mermaid
flowchart LR
    subgraph A1S主板["A1S 主板"]
        ESP["ESP32-S3 主控<br/>WiFi/BT/BluFi · Web 服务器<br/>文件服务 + 机载 OTA"]
        LPC["LPC1768 运动控制<br/>（通过 UART DFU 接收固件/配置）"]
        SD[("TF 卡 FAT32<br/>挂载在 /sd = 卡根")]
    end
    ESP <-->|"UART<br/>0xB1/0xB2/0xB3 文件帧<br/>PTYPE_FIRM DFU / PTYPE_CONFIG"| LPC
    ESP -->|"SDMMC 4-bit<br/>clk/cmd/d0/d1/d2/d3 = 39/38/40/1/45/48"| SD
    PC["产线电脑 / 测试系统"]
    PC -->|"USB 串口 115200<br/>usb_to_uart_task"| ESP
    PC -->|"WiFi TCP 服务器<br/>TCP_SERVERProc"| ESP
    PC -.->|"UDP 广播发现（名称,IP,TCP端口,busy）"| PC
```

- ESP32 接管 SD 后，`ls/upload/download` 的 LPC1768 处理函数已被清空成空函数（见 PROJECT_GUIDE §文件传输行）；play 由 ESP32 开文件后经 0xF1~0xF3 帧喂 G 代码给 LPC。
- Web 路由（ESP32 自带 HTTP 服务器）：`/update`（POST，esp_ota 只刷 ESP32 应用）、`/updateffs`、`/api/firmware/info`、`/ws_video`、`/ws_preview`、`/api/camera/resolution`。
- 机器自身日志：`/sd/.logs/GeneralInfo.log(.1/.2)`，开机挂载成功即建。

## 3. ESP32-S3 整片 flash 布局

| 偏移 | 分区 | 大小 | 说明 |
| --- | --- | --- | --- |
| 0x0000 | bootloader | — | 魔数 `e9 04 02 4f` = ESP32-S3 |
| 0x9000 | nvs | — | NVS（含 ota_target/ota_armed/lpc_pkg_crc/model_crc/升级 phase） |
| 0xD000 | phy_init | — | RF 校准 |
| 0xF000 | otadata | — | OTA 槽选择 |
| 0x20000 | **ota_0** | 0x480000 | 出厂应用槽（本文反汇编的应用就在这） |
| 0x4A0000 | ota_1 | — | OTA 备用槽（出厂为空） |
| 0x920000 | **model** | 0x5E0000 | `EDL2` 魔数，YOLO26 刀位检测模型；聚合包里的 model 段经 CRC 校验后写入 |
| 0xF00000 | spiffs | 0x100000 | SPIFFS |
| — | 换版差异 | — | **0.0.12：ota_0/ota_1 各 6 MB @0x20000/0x620000，spiffs@0xC20000，无 model 分区** |

## 4. 聚合升级包格式（`firmware-v<版本>.bin`）

```
偏移 0   u32 magic  = 0x4D5173EE（内存序 ee 73 51 4d）
偏移 4   u8  版本   = 2（32 字节头，线上包）/ 3（40 字节头）
偏移 5   u8  头长   = 0x20 / 0x28
偏移 6   u16 条目数 = 3（ESP32 app + LPC + model）
偏移 8   u32 ESP32 app 长度
偏移 12  u32 LPC 长度（校验时要求非 0）
偏移 16  u32 flash 容量标记（0x00800000/0x00900000/0x00A00000）
偏移 20  u32 次版本打包（minor<<16）
偏移 24  u8[8] 包校验值（存入 NVS lpc_pkg_crc，见 §7）
偏移 32  ESP32 app image（与 ota_0 内容逐字节一致）
之后     LPC1768 裸固件（与 lpc1768.hex 解码一致，自 0x4000 起）
（v3 头 40 字节：偏移 32~39 为附加字段，条目偏移整体 +8）
```

- 固件校验（`0x42018e98` 解析器 + `0x42019554`/`0x420195c4` 校验器）：magic → 版本字节选头长 → 校验值与 NVS `lpc_pkg_crc` 比对；不符 → 视为陈旧包**直接删除** `/sd/firmware.bin`。
- **自动触发规则**：只有 v3 头（`hdr[4]==3 && hdr[5]==40`）上传成功才自动开始升级；v2 包（线上 0.0.13/0.0.14 均为 v2）上传后需**显式发控制台命令 `upgrade`**。
- 官方包目录清单：`Mainboard-flash.bin`（16MB 整片）、`firmware-v*.bin`（聚合包）、`lpc1768.hex`、`ToolMotor.hex`、`TFcard/`（卡内容模板）、`更新记录.txt`。0.0.13 包里另有 bootloader/receiver hex。

## 5. TF 卡挂载与空卡行为

### 5.1 挂载

- 开机 `app_main` → `0x42029178`：`esp_vfs_fat_sdmmc_mount("/sd", …)`。
- 挂载配置（结构先 `memset` 清零再设两处）：`format_if_mount_failed = 0`、`max_files = 16`、`allocation_unit_size = 0x4000`。
- **`format_if_mount_failed=0` ⇒ 未格式化卡不会自动分区/格式化**（IDF 库里"partitioning card / formatting card"路径需该 flag=1，本机编译进来但走不到）。挂载失败只打 `E: Failed to mount SD card (…)`，mounted 标志（0x3fcb4a11）= 0。
- `/sd` **就是卡根目录**，`/sd/A1S`、`/sd/A1SATC` 这类路径在固件里根本不存在——机型文件夹只是官方 TFcard 包的摆放习惯。
- `tf_card_monitor`（0x420293d8）死循环任务：每 ~200ms 读 mounted 标志，未挂载则重试挂载；插卡即挂，挂上后自动建 `/sd/.logs` 并开日志会话（`0x4201b114`）。
- 空 FAT 卡（有文件系统、无文件）开机**完全正常**：`config.txt` 缺失 → `read_sd` 报错后用默认值；`factory.ini` 缺失 → 同样只报错继续；机器可联机、可传文件、可升级。
- **卡「能读不能写」的现场症状（2026-12-27 真机 0.0.14.0.0.10 实测，`Makera_XX_A64C` 空卡）**：`tfcard_check` 通过（`ls /sd` 空目录可读）、`wifi_scan` / 配置读取正常，但 `mkdir /sd/x` 回 `could not create directory /sd/x`、上传回 0xB5 取消帧且帧文本是 `Error: failed to open file [/sd/x.txt]!`（`_upload_file` 把它报成「设备取消了文件传输」，`_expect_frame` 只在 0x90 文本行里找原因、0xB5 帧自带的文本没并进错误文案）。这不是路径或链路问题——卡处于只读/写保护状态或卡坏，需换卡或重新格式化为 FAT32。`tfcard_check` 只验证可读，挡不住这种卡；空卡初始化时最好在整包上传前先做一次写测试（建/删临时目录）。
- **传文件走 USB 还是 WiFi（2026-12-27 实测）**：上传协议两链路同为 8192 字节停等帧（`_upload_file` 固定帧长）。同一台 0.0.14.0.0.9 机器同一文件 3.97 MB / 486 帧：WiFi（机器热点 192.168.4.1 与工厂局域网 TCP 一致）≈50 s（≈77 KB/s、103 ms/帧），USB ≈31 s（≈128 KB/s、64 ms/帧，12-25 0.0.13 日志）。瓶颈在 TCP 路径每帧往返（`?` 往返也 ~80 ms）。**升级包与大文件走 USB 更快**；WiFi 只在切过去后的测试项（摄像头、标定等小指令）用，电脑自动连热点可用 `host_wifi_connect`（见 [WIFI.md](WIFI.md) §4.3）。

### 5.2 固件会在卡上创建的目录/文件

| 路径 | 何时创建 | 由谁 |
| --- | --- | 0.0.14 地址 |
| `/sd/.logs`（+GeneralInfo.log） | 挂载成功后 | 日志会话初始化 0x4201b114 → 0x4201ada0 |
| `/sd/gcodes/.md5`、`/sd/.md5` | 任何 upload/mkdir 时按需 | md5 记录路径助手 0x42025300 |
| `/sd/gcodes/.lz` | 任何 upload/mkdir 时按需 | lz 记录路径助手 0x4202548c |
| `/sd/.VCal` | 视觉标定首次运行 | 0x42016958 |
| `/sd/videos` | 录像功能启动 | create_dir_if_not_exists 0x4201fc90 |
| `/sd/firmware.bin(.part)`、`/sd/lpc1768.bin` | 升级时 | §7 |
| `/sd/config.txt` / `.tmp` / `.default`、`/sd/factory.ini` | 配置读写时 | §8 |

注意：这些**都不是上传目标的父目录**——固件不会为上传目标自动建父目录，`mkdir` 也不递归。

## 6. 控制台文件命令（ESP32 实现）

| 命令 | 行为 | 关键文案 |
| --- | --- | --- |
| `upload <path>` | 接收上位机推来的文件（见下方时序）。目标名 `firmware.bin` 特殊：先删旧 `.part`、写 `/sd/firmware.bin.part`，成功后 rename 成 `firmware.bin` 并（仅 v3 头）自动触发 OTA | `Info: upload success: %s.` / `Error: failed to open file [%.*s]!` |
| `download <path>` | 设备把文件切成 0xB3 帧推给上位机，附 MD5/LZ 信息 | `Info: download success: %s.` |
| `mkdir <path>` | 单级建目录（非递归），同步建 .md5/.lz 记录目录 | `created directory %s` / `could not create directory %s` |
| `rm <path>` | 删文件/目录 | `Could not delete %s` |
| `mv a b` | 重命名 | `renamed %s to %s` |
| `ls [path]` | opendir 逐项 `名称 大小 yyyymmddhhmmss`，LOAD_INFO/LOAD_FINISH 块返回 | `Load directory finished.` |
| `md5sum <path>` | 文件 MD5 | `Error: file not found [%s]` |
| `time <epoch>` | 设置/读取系统时间 | `time = %lld` |
| `ftype` | 文件类型/传输槽查询 | `ftype = nc` 等 |
| `config-get/set/restore/default` | 见 §8 | |

**上传路径处理（0x420246b8 `absolute_from_relative`）**：以 `/` 开头 → 原样使用；否则 `getcwd()` + `/` + 名称。固件未见 chdir，**驱动务必用绝对路径 `/sd/...`**（测试系统均如此）。

**父目录不会自动创建**：`fopen(w)` 前只自动建 `.md5`/`.lz` 记录目录（且 `mkdir` 非递归），因此空卡上传 `/sd/gcodes/x` 前必须 `mkdir /sd/gcodes`。

### 6.1 upload 握手时序（0xB1/0xB2/0xB3/B4/B5）

```mermaid
sequenceDiagram
    participant PC as 上位机
    participant ESP as ESP32
    participant SD as TF 卡
    PC->>ESP: upload /sd/xxx（此命令无应答）
    ESP->>SD: fopen（firmware.bin→先写 .part；父目录必须已存在）
    PC->>ESP: 0xB1 文件 MD5
    ESP-->>PC: 0xB2 索取摘要确认
    PC->>ESP: 0xB2 总帧数4B+帧长2B
    PC->>ESP: 0xB3 数据帧（序号从 1）
    ESP-->>PC: 逐帧 0xB3 索取下一序号（重发即要求重传）
    PC->>ESP: 结束帧
    ESP->>SD: fclose + rename(.part→firmware.bin)（仅 firmware.bin）
    ESP-->>PC: Info: upload success: /sd/xxx.
    Note over PC,ESP: 设备忙/HALT/建不了文件 → 0xB5 取消帧带原因；<br/>传输槽独占（Other client is currently uploading/downloading files…）
```

## 7. 机载 OTA 升级流程

### 7.1 触发方式

| 入口 | 触发条件 |
| --- | --- |
| console `upload /sd/firmware.bin` | 上传成功后，仅 **v3 头**聚合包自动触发；v2 需显式 `upgrade` |
| console `upgrade` | 显式触发（与 `reset` 同分支唤醒 app_upgrade 任务） |
| HTTP `POST /update` | **只刷 ESP32 应用**（esp_ota_begin/write/end + set_boot，2 秒后重启）；不走聚合包、不刷 LPC |

### 7.2 内部机制

- app_upgrade 常驻任务 `ota_task`（0x42022a08 创建，0x42022ed4 任务体）：轮询两个触发标志（upload 自动触发的标志 + `upgrade` 命令标志），触发后执行 `0x420196f4`。
- 升级执行器（0x420196f4）：开 `/sd/firmware.bin` → 解析聚合头（magic/版本/头长/条目）→ 无效即删包报 `Invalid aggregate package`；NVS `ota_target` 不匹配当前槽 → `OTA target not running; keeping package without writing another slot`；否则 **ESP32 部分写 ota_0/ota_1 槽**、**LPC 部分写 `/sd/lpc1768.bin`**、model 段按 `model_crc` 校验写 model 分区；成功后设 NVS 并重启。
- NVS 键：`ota_target`（目标分区标识，重启后以运行槽比对判断新固件是否已跑起来）、`ota_armed`（武装标志）、`lpc_pkg_crc`（聚合包校验值，与头 24~31 字节比对）、`model_crc`（模型段校验）、升级 phase。
- 开机 reconcile（0x42022df0 + 0x42019650）：按 phase 恢复：
  - phase=1：ESP32 槽已写、待确认（W 日志）；
  - phase=2：LPC 阶段——`/sd/lpc1768.bin` 在 → 续刷 LPC（UART DFU）；不在 → W `LPC phase but bin missing`；
  - phase=3：失败态——控制台持续输出 `Error: Previous firmware upgrade failed. Please re-upload the firmware package.`，升级执行器失败时**保留聚合包供重试**（`Aggregate upgrade failed; package retained for retry`）；
  - phase=4：LPC 传输完成 → 清 NVS。
- 升级期间状态从 `?` 状态帧尾部 `|OTA:state,progress>` 读取：**0 空闲 / 1 刷 ESP32 / 2 刷 LPC / 3 复位中/失败态提示 / 4 成功**；写 4/100 后约 3 秒自动重启。
- ota_task 启动时还会用 `lpc_pkg_crc` 校验 `/sd/firmware.bin`：不符 → 删陈旧包。

### 7.3 流程图

```mermaid
stateDiagram-v2
    [*] --> 空闲: 开机 reconcile
    空闲 --> 刷ESP32: v3上传自动 / 显式 upgrade
    刷ESP32 --> 重启: ESP32 槽写入完成
    重启 --> 刷LPC: phase=2 且 /sd/lpc1768.bin 在
    重启 --> 失败态: phase=3（bin 丢失等）
    刷LPC --> 完成: DFU 完成 phase=4 清 NVS
    刷LPC --> 失败态: 失败（包保留可重试）
    失败态 --> 空闲: 重新上传聚合包
    完成 --> 空闲
```

## 8. 配置文件体系

| 文件 | 用途 | 关键行为 |
| --- | --- | 行为函数（0.0.14） |
| `/sd/config.txt` | 主配置（每行 `key value`，空白分隔，`=` 也认；`#` 注释，去 CR/LF/首尾空白） | 读 0x42020e18；写经 `/sd/config.tmp` 再 rename（0xconfig 写 0x42020b04） |
| `/sd/config.default` | 恢复出厂模板 | `config-restore`（0x420213c8）= default→txt；`config-default`（0x42021508）= txt→default |
| `/sd/config.tmp` | 写入暂存 | 写好 rename 覆盖 txt；rename 失败删除 tmp |
| `/sd/factory.ini` | LPC 出厂配置（factory_LPC1768 PTYPE 下发） | 读 0x42028f94；缺失只报错继续 |
| NVS | SoftAP 信道/密码/开关（`softap` 命名空间）、ESP-IDF STA 凭据（`nvs.net80211`）、OTA 状态、SN 等 | **不存 `wifi.machine_name`**：config.txt 缺失时机器名回退 `Makera_XX_%02X%02X`（MAC 末两字节），没有 NVS 回退（2026-12-27 更正，详见 WIFI.md §7 第 15 条） |

- 空卡：config.txt 缺失 → `read_sd` 返回失败，机器用默认值跑，**不阻断**。
- **空卡上写不了配置**：`config-set sd` 与 `ap ssid` 共用的写入函数（0.0.14 `0x42020b04`）开头先 `fopen("/sd/config.txt","r")`，打不开直接返回失败（控制台回 `sd: <key> not enough space to overwrite existing key/value`，文案有误导性）。固件没有任何路径会在空卡上凭空创建 config.txt（`config-restore` 要求 config.default 已存在），只能靠上传（TF 整包或单文件）。
- `CONFIG_MANAGER`（0x42021bb8）按 `/sd/%s` 拼路径，文件级读写给 cfg_LPC1768/PTYPE_CONFIG 命令复用。

## 9. 0.0.13 与 0.0.14 对比

- **本文涉及的机制（挂载/文件命令/聚合包/OTA/目录）完全一致**——两版同构函数、同构字符串，结论互适用。
- 0.0.14 业务差异（与本题无关）：视觉标定 VCalInput.json 新增 6 项阈值配置；A1SATC 主轴 M3 必须紧刀。
- 0.0.12 及以前：无 model 分区（ota 6MB×2、spiffs@0xC20000）；聚合包/上传/OTA 机制同代际，但未逐项核对。

## 10. 测试系统对照与建议

### 10.1 现有实现对照

| 固件行为 | 测试系统实现 | 结论 |
| --- | --- | 0.0.14 机制对照结果 |
| upload 握手（0xB1/0xB2/0xB3） | `protocols.py` `_upload_file` | ✅ 一致 |
| mkdir 收集模式（0x83/0x84/0x85） | `protocols.py` `request("mkdir …")` | ✅ |
| TF 整包上传（先建目录再传文件） | `_upload_tfcard_bundle`（目录按路径深度排序创建） | ✅ 空卡可用 |
| 聚合包升级（上传 + 显式 upgrade + OTA:state 节奏） | `_firmware_upgrade` | ✅ v2 包处理正确 |
| 单文件上传 API | `app.py` `/api/manual/carvera/files/upload` | ⚠️ **不建父目录**，空卡首次传 `/sd/gcodes` 会失败 |
| 文件列表/下载 | `ls`（LOAD_INFO/LOAD_FINISH） | ✅ |
| TF 卡检测 | `tfcard_check` 动作（`ls` 目标目录验证可读，空卡也算通过） | ✅ 固件升级后 / 整包上传前快速失败（只验证可读；卡只读写保护要等 mkdir/上传才暴露，见 §5.1） |
| 整包上传前置检测 | `upload_tfcard_bundle` 建目录前自动跑同样检测，卡没挂上直接中止 | ✅ |

### 10.2 建议

1. **空卡初始化 SOP**：格式化 FAT32 → 插卡 → 等 `tf_card_monitor` 自动挂载 → TF 整包上传（建目录+内容）→ 需要时再聚合包升级；固件升级后先排 `tfcard_check` 再传卡文件，把「卡没挂上」与「升级/上传失败」区分开。
2. **单文件上传接口补 mkdir**：`/api/manual/carvera/files/upload` 在 upload_file 前对目标目录先发 `mkdir`（已存在时报错直接吞掉——`_upload_tfcard_bundle` 已是这个容忍策略）。
3. 聚合包版本字节现在都按 v2 处理；将来固件若发 v3（头长 40）包，注意上传后会**自动开始升级**，`_firmware_upgrade` 的显式 upgrade 会变成冗余但无害。

### 10.3 文档纠错

PROJECT_GUIDE「新一代固件的文件传输/目录」一行旧称「SD 路径做了机型 chroot」——**不成立**：`/sd` 即卡根，机型文件夹只是包布局习惯（本次反汇编证实，详见 §5.1）。已随本文更正该行。

## 附录 A：分析方法与反汇编工具

- 对象：官方聚合包里的 16MB `Mainboard-flash.bin`；应用从 **ota_0（flash 偏移 0x20000）** 开始按 ESP32 app image 段表解析（段表 24 字节头 + 每段 8 字节 header）。
- 解码规则：自写 Xtensa LX7 解码器（不依赖 capstone——其 6.0 alpha 对窄指令/立即数解码不可靠），规则照 Ghidra SLEIGH 定义：
  - `call0/4/8/12`：op0=5，目标 `((PC+4)&~3) + sext18(bits6-23)*4`；`j`：op0=6,n=0 同式；`entry a1`：`36 x1 xx`（b0=0x36 且 b1 低半=1）作为函数起点；`l32r`：op0=1，目标 `((PC+3)&~3) - 0x40000 + imm16*4`（只能向后引用）；BRI8/BRI12 分支：目标 `PC+4+sext8/12`；窄指令 op0=0x8..0xD（beqz.n/bnez.n 目标 `PC+4+sext6`）。
  - 函数表：`entry a1` 站点为起点；CALL 目标仅作候选、经函数内真实解码复核后计入。
- 脚本：`xt_tool.py`（本次分析的开发机临时目录 `C:\Users\Admin\AppData\Local\Temp\a1s_fw_analysis\`，安全扫描拦其入库，仓库未收录；临时目录清空后按上文接口与解码规则可随时重建）。分析期间的派生物也在同目录：字符串表 `app_0013/0014_strings.txt`、聚合包解析 `analyze_packages.py`、分区表 `parse_partitions.py`。
- 镜像 tag 登记在脚本 IMG 表（13/14 = 0.0.13.0.0.9 / 0.0.14.0.0.10），新版本固件下载后加一行即可。

## 附录 B：关键地址速查（0.0.14，函数 → 语义）

| 地址 | 语义 |
| --- | 0.0.13 地址按同构偏移另查 |
| 0x4200fe54 | app_main |
| 0x42029178 | SD 挂载（esp_vfs_fat_sdmmc_mount("/sd")） |
| 0x420293d8 | tf_card_monitor 任务 |
| 0x420293c4 / 0x420292f4 | mounted 标志读写 |
| 0x4201b114 | 日志会话启动（建 /sd/.logs） |
| 0x420246b8 | absolute_from_relative（getcwd 拼接） |
| 0x42025300 / 0x4202548c | .md5 / .lz 记录路径助手（自动建记录目录） |
| 0x420254d8 | mkdir 命令处理 |
| 0x42026dbc | upload 命令处理 |
| 0x4201fc90 | create_dir_if_not_exists |
| 0x42020e18 / 0x42020b04 | config.txt 读 / 写（经 config.tmp） |
| 0x420213c8 / 0x42021508 | config-restore / config-default |
| 0x42021bb8 | CONFIG_MANAGER（/sd/%s 拼路径） |
| 0x42028f94 | factory.ini 读取 |
| 0x42018e98 | 聚合包头解析（magic + v2/v3 头长选择） |
| 0x42019554 | v3 自动触发校验 |
| 0x420195c4 | lpc_pkg_crc 校验（不符删包） |
| 0x42019650 | 开机 reconcile：/sd/firmware.bin + NVS 比对 |
| 0x420196f4 | 升级执行器（ESP32 OTA + /sd/lpc1768.bin + model） |
| 0x42022a08 / 0x42022ed4 | app_upgrade 任务创建 / ota_task 任务体 |
| 0x42022bb4 | 升级触发（置标志唤醒 ota_task） |
| 0x42022df0 | boot_reconcile（NVS phase 恢复） |
| 0x4202c0ec | HTTP POST /update 处理（只刷 ESP32 应用） |
| — | 0.0.13 同构函数按字符串 xref 同法定位 |
