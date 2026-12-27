# 手动控制页面与机器交互逻辑梳理（对齐 Makera Studio）

本文按 Makera Studio 与机器的交互方式重新梳理手动控制页与机器的交互逻辑，并说明本项目当前的实现映射。

## 1. 依据来源（三方交叉验证）

1. **本机安装的 Makera Studio 程序本体**（`D:\Program Files\Makera Studio\MakeraStudio.exe`，Qt5 / C++ 原生应用，非 Electron）：
   - 核心类：`MachineController` 下辖 `ConnectionManager`、`CommandDispatcher`、`StateMachineManager`、`SafetyManager`、`MotionController`、`HardwareManager`、`AdvancedProcessingManager`、`FileSystemNetworkManager`，由 `CNCStatusManager` 汇总状态并发 Qt 信号给界面。
   - 通过程序字符串与反汇编核对了 `processIOOperations`、单/多字节发包、心跳定时器与检查器、点动/回零/解锁/停止/设原点函数、`SafetyManager` 限位加载和 `HardwareManager` 指令拼装。
   - 面板硬件开关与滑条映射来自随程序发布的配置文件 `config/interface_config.json`（含 `cmd_on` / `cmd_off` / `cmd` / `cmd_enable` / `value` / `machine` 字段）。
2. **Makera Studio 真机运行日志**（`%APPDATA%\MakeraStudio\logs\log_2026-12-22-*.txt`，连接对象 `MakeraA1S (USB)`、VID:PID `303a:4002`、型号 `A1SATC`）：包含连接、清残留字节、初始状态、`download /sd/config.txt` XMODEM 全过程、MD5 命中缓存取消下载、初始化指令回显、文件传输时暂停/恢复心跳等真实时间戳。
3. **固件源码**（`MakeraZ1Firmware-1.1.4` 的 `SerialConsole.cpp`、`Robot.cpp`、`Laser.cpp`、`SimpleShell.cpp`）：核对 `0xA1` 单字节实时字符、软限位判定条件与触发后果、`M3`/`M5`/`M321`~`M332` 分支行为。

## 2. Makera Studio 与机器的交互模型

### 2.1 传输与帧格式

- 连接方式：USB（`VID 0x303A` / `PID 0x4002`，IN 端点 `0x81`、OUT 端点 `0x01`）、串口、WiFi/TCP、蓝牙配网。USB 打开成功后会清空接收缓冲区残留字节（日志 `Cleared 128 bytes of residual data from USB buffer`）。
- 二进制帧：帧头 `0x8668` + 长度 + 报文类型 + 负载 + CRC16（XMODEM 变体）+ 帧尾 `0x55AA`。
- 三类指令通道：
  - `0xA1`（单字节实时指令）：`?` 状态、`!` 进给保持、`~` 恢复、`0x18` 急停。
  - `0xA2`（多字节文本指令）：`$H`、`$X`、`reset`、`G91 G0 ...`、`M` 代码、`diagnose`、文件 `upload/download`、目录与 `config-*` 等。
  - 文件传输帧：`0xB0` 启动、`0xB1`~`0xB5` XMODEM 变体握手/数据/取消，传输期间普通指令解析暂停（`?` 也不应答）。

### 2.2 固件对 `0xA1` 实时字符的处理（为什么急停不能被普通指令挡住）

`SerialConsole.cpp` 收完一帧后按类型分派：

| 单字节指令 | 负载 | 固件行为（接收层立即处理） | 上行应答 |
| --- | --- | --- | --- |
| Status Query `?` | `0x3F` | 置 `query_flag = true` | `0x81` 状态帧 `<...>`，无 `ok` |
| Feed Hold `!` | `0x21` | 若 `is_feed_hold_enabled()` 置 `feed_hold(true)` | 无应答（以状态回读确认） |
| Cycle Start / Resume `~` | `0x7E` | 若 `is_feed_hold_enabled()` 置 `feed_hold(false)` | 无应答（以状态回读确认） |
| Emergency Stop / Ctrl-X | `0x18` | 置 `halt_flag = true`（`'X' - 'A' + 1` = 24） | 告警/HALT 文本走 `0x90`，状态变 `Alarm` |

关键点：`0xA1` 不进入 G 代码队列排队。而 `0xA2` 的 `$H` 等指令要等固件执行完才回 `ok`（`$H` 最长可达数十秒），所以上位机若把所有指令和轮询串在一条“发一条等一条”的同步 RPC 锁里，长动作期间轮询和急停都会被堵住。

### 2.3 连接初始化时序

结合反汇编常量与真机日志时间戳：

1. 打开链路，进入 `Machine connected`；启动 I/O 线程。
2. **先发初始 `?` 查询状态**（`0xA1` / `0x3F`），同时启动 **5000 ms** 单次超时定时器：
   - 收到首个 `0x81` 状态帧后才继续初始化（日志：`Initial machine status received; starting configuration download...`）；
   - 5s 未收到则报 `Timed out while waiting for machine status` 并终止本次初始化。
3. **暂停心跳与其它普通 USB 操作，下载 `/sd/config.txt`**（XMODEM `download` 流程）保存到本地 `ControllerConfig.txt` 并解析：
   - 若本地缓存 MD5 与机器返回的 `0xB1` MD5 一致，发取消并用缓存（日志：`Cached download cancellation acknowledged by machine` / `This File has been downloaded before!`）；
   - 解析出的关键参数：`soft_endstop.enable`、`soft_endstop.x_min/y_min/z_min`（A1SATC 实测 `-302 / -212 / -121`）、`coordinate.anchor*`、`coordinate.clearance_*`、`spindle.default_rpm`、`default_seek_rate`、`laser_module_test_power` 等。
4. 恢复心跳，按错开的 short singleShot 定时器与延时队列下发初始化命令（日志实测返回顺序）：`time` / 时间同步（`time <epoch>`）、`model`、`version`、`sn`（`sn-get`）、`sys-time`（`sys-time-data`）、`ftype`；随后下载 `.VCal` 标定文件并列出 `/sd/gcodes` 目录。

### 2.4 状态轮询与 `canPoll` 门禁（`processIOOperations`）

- 后台 I/O 定时器每 **10 ms** 驱动一次 `processIOOperations`，内部按时间戳节流，不用独立高频定时器堆叠：
  - **状态 `?`**：每 **0.5 s（500 ms）** 一次，`0xA1` 单字节帧，`r8b=1` 静默标志（不向 MDI 命令回显广播轮询指令）。`onStatusPollDue` 带未发标志位防重入（`0x16b`）。
  - **诊断 `diagnose`**：每 **0.7 s（700 ms）** 一次，`0xA2` 负载 `"diagnose\n"`（9 字节，含换行），`r8b=1` 静默标志，同样带防重入位（`0x16c`）。**只在诊断模式开关打开时发送**（`Diagnose mode ENABLED / DISABLED`，需要开关/限位回读的界面进入时打开、离开时关闭），平时只跑 `?`。
- **`canPoll` 统一门禁**：以下任一情况成立，本轮 `?` / `diagnose` 直接不发（跳过，不报错、不堆积）：
  - 初始化未完成 / 轮询被暂停标志置位；
  - 未连接或连接管理器不在线；
  - 命令分发器忙（正在发送/执行命令）或连接管理器处于传输态；
  - 文件传输进行中（心跳和状态轮询都让位于传输）；
  - 探针 / 调平等自动流程正在执行。

### 2.5 心跳与断线重连（被动活性检测，不发专用心跳包）

- `ConnectionManager` 记录 `lastDataReceived`（最后收到机器任意数据的时刻），心跳检查定时器每 **500 ms** 检查一次：
  - 初始/恢复宽限期 **30 s**（`0x7530`）；
  - 超时阈值默认 **30 s**（成员初值 `0x7530`）：最后收包距今超过阈值即判 `Heartbeat timeout!`；
  - 判超时后关闭当前链路，**1 s 后触发重连**；自动重连有最大次数、按配置间隔重试（日志 `Will retry reconnect in %1 ms`），稳定连接满 10s 后清零重连计数；手动点「断开」不触发自动重连。
  - 文件上传/下载期间临时停用心跳检查定时器，结束后恢复。

### 2.6 指令下发模型：发后即走，状态靠持续轮询更新

- `CommandDispatcher` 的 `sendPacket` 组好帧后**立即经 `ConnectionManager` 写出**（`executeCommand(cmd, silentFlag)` 中第 2 参数是静默/不广播标志，不是优先级队列标志），UI 线程不等 `ok`：
  - 位置、机器状态、主轴/激光状态由持续的 500ms `?` 流和异步 `0x90`/`0x91` 信息帧更新；
  - 另有独立的同步发送接口（`sendCommandSync`）用于少数需要立即拿结果的内部调用。
- `MotionController` 的行为与门禁：
  - **点动**：`G91 G0 <Axis><delta>`（`G0` 快速相对移动，指令本身不带 `F`）；方向以 `"X+"`、`"Y-"` 等字符串传递；圆形点动盘步距档位为 **`0.005 / 0.01 / 0.1 / 1 / 10`**。
  - **忙/移动门禁**：点动、回零、单轴回零、解锁、设当前为原点、坐标模式切换前都检查本地 moving 标志，拒绝时抛 `Cannot jog while moving`、`Cannot home while moving`、`Cannot unlock machine while moving`、`Cannot set origin while moving`。
  - **指令映射**：
    - 回零全轴：`$H`（`0xA2`）
    - 解锁：`$X`（`0xA2`）
    - 软复位：`reset` 文本（`0xA2`）
    - 进给保持 / 恢复：`!` / `~`（`0xA1`）
    - 停止运动（`stopMotion`）：调急停（`0x18` / `0xA1`）并清运动队列、复位 moving 标志
    - 急停触发：`0x18`（`0xA1`），`SafetyManager` 进入急停激活态，主轴/激光/集尘/运动开关全部拒绝下发
    - 设当前为原点（MotionController）：`G92 X0 Y0 Z0 A0`；工作坐标/原点设置另有 `G10L20P0...` 与 `G10L2P0X%1Y%2`
- **`SafetyManager` 预检**：轴坐标上下限（`safety_limits.json` 与配置键 `motion/limits/*`）、最大进给倍率（默认上限 `max_feedrate`）、安全 Z 高度、急停激活态。点动前不过预检直接报 `Jog safety check failed` / `Jog safety check failed for axis ...` 或 `X/Y/Z coordinate out of range`，**不把超限指令发给机器**。

### 2.7 固件软限位细节（为什么上位机必须预检）

`Robot.cpp`：
- 机床坐标为负域（回零位在上限），`soft_endstop_min` 取 `soft_endstop.x_min` 等（固件默认 `-371 / -250 / -135`，A1S/A1SATC 配置为 `-302 / -212 / -121`），`soft_endstop_max` 初值为 `-1`。
- 软限位**只对已回零的轴生效**，Z 探测（`is_zprobing()`）期间豁免。
- 一旦目标坐标越限且 `soft_endstop_halt` 为真：固件打印 `Soft Endstop X was exceeded - reset or $X or M999 required`，置 `SOFT_LIMIT` 停机原因（代码 `10`）并触发 `ON_HALT` 进入 Alarm——**整条运动链被打停**，比上位机预检拒绝一次点动严重得多。

### 2.8 硬件面板开关与滑条（`config/interface_config.json`）

文件按 `machine` 字段区分机型（`all`、`C1`、`CA1,Z1,Z1Pro`、`A1S,A1SATC` 等）：
- 开关 `cmd_on` / `cmd_off` 与默认动作：

| id | 说明 | 机型 | `cmd_on` | `cmd_off` | 状态回读 `value`（diagnose 段 `KEY:索引`） |
| --- | --- | --- | --- | --- | --- |
| `sw_spindle` | 主轴开关 | all | `M3S10000` | `M5` | `S:0` |
| `sw_spindlefan` | 主轴风扇 | all | `M811S20` | `M812` | `F:0` |
| `sw_vacuum` | 内置集尘 | C1 | `M801S20` | `M802` | `V:0` |
| `sw_powerFan` | 电控箱风扇 | CA1,Z1,Z1Pro | `M801S20` | `M802` | `V:0` |
| `sw_laser` | 激光输出（快捷） | all | `M3S0.05` | `M5` | `L:0` |
| `sw_ExtOut` | 外部输出 | all | `M851S5` | `M852` | `G:3` |
| `sw_enclosureFan` | 机舱风扇 | A1S,A1SATC | `M871S20` | `M872` | `M:0` |
| `sw_light` | 照明灯 | all | `M821` | `M822` | `G:0` |
| `sw_air` | 吹气 | C1 | `M7` | `M9` | `R:0` |
| `sw_a1s_air` | 吹气 | A1SATC,A1S | `M7` | `M9` | `D:0` |
| `sw_tool_sensor_pwr` | 对刀器供电 | C1 | `M831` | `M832` | `T:0` |
| `sw_ProbeLaser` | 探针激光/对刀器供电 | CA1,Z1,Z1Pro | `M831` | `M832` | `T:0` |
| `sw_wp_charge_pwr` | 无线探针充电 | C1,A1SATC | `M841` | `M842` | `C:0` |
| `sw_anti-static` | 静电清除 | Z1,Z1Pro | `M331.4` | `M332.4` | — |

- `value` 里的 `S:0`、`F:0`、`G:3` 等是 **`diagnose` 报文的段键与数值下标**（例如 `G` 段为 `light,beep,ext_in,ext_out,ext_out_level`，所以 `G:0` 是灯、`G:3` 是外部输出；`F:0` 在 diagnose 里是主轴风扇开关，而在状态 `<...>` 里 `F` 是进给——两者不能混用）。这也解释了为什么手动操控面板需要开启 `diagnose` 回读。
- 滑条 `cmd` 模板与 `cmd_enable` 门控：
  - 主轴转速 `M3S{value}`（受 `sw_spindle.value` 门控）；激光功率 `M3S{value/100}`（受 `sw_laser.value` 门控）；
  - 主轴风扇 `M811S{value}`、内置集尘/电控箱风扇 `M801S{value}`、外部输出 `M851S{value}`、机舱风扇 `M871S{value}`，均受各自开关状态 `cmd_enable` 门控——**滑条只在对应开关打开时下发到机器**。
- 激光专用模式（与快捷激光输出区分）：进激光模式 `M321`（非 T8888 刀号会触发换刀到 T8888）、退激光模式 `M322`、测试模式 `M323`/`M324`、功率倍率 `M325 S<百分比>`；主轴倍率 `M223 S<百分比>`（0~200）、进给倍率 `M220 S<百分比>`。

## 3. 改造前手动页与 Makera Studio 的主要差异

| 环节 | 改造前本项目手动页 | 问题 |
| --- | --- | --- |
| 状态轮询 | 前端每 2s 并发 POST `status` 和 `diagnose` 两个 HTTP RPC 直达机器；ManualPage 另叠 0.8s/0.25s `refreshStatus` 定时器 | 轮询直接占用串口锁；页面还有两套轮询互相叠加 |
| 指令后刷新 | `executeOp` 每次成功后立刻再触发 `refreshStatus()` + `refreshDiag()` | 一次点动变成 jog + status + diagnose 共 3 次设备往返 |
| 长指令与锁 | `home`（最长 120s）、ATC（最长 300s）全程持 `_io_lock`；轮询等锁 10s 失败报「设备正忙」并置 `statusError` | 回零/换刀期间顶栏亮「通讯异常」；急停也走 `_io_lock` 被长指令堵住 |
| 连接初始化 | `test_connection` + 一次 `status` 即返回 | 没拉 `/sd/config.txt`（页面硬编码 302/212/121）、无 version/SN/型号预取、无时间同步 |
| 点动 | 步距 `0.01~100`；`jog` 直发 `G91G0`，无软限位/Alarm 预检；仿真器软限位只夹紧不报警 | 真机超软限位直接触发 HALT（码 10）进入 Alarm |
| 实时停止 | 无顶栏暂停/恢复快捷键；急停 `request(0x18)` 持锁等应答 | 与 Makera Studio 工具栏 `Feedhold / CycleStart / EmergencyStop` 不符 |
| 开关回读 | `spindleFan`、`wpChange` 恒为本地假态；A1S 吹气读 `R` 而非 `D`；默认功率统一 100% | 开关显示与机器实际不一致，默认开启参数与官方不同 |

## 4. 改造后的手动页交互架构（当前实现）

```
ManualPage.vue / DiagnosticsPage.vue / MachineStatusCard.vue
        │  只读内存快照：每 500ms 一次 GET /api/manual/carvera/state（不占串口）
        │  显式点「刷新」：POST /api/manual/carvera/refresh（立即做一次 ? + diagnose）
        │  指令按钮：POST /api/manual/carvera/execute（同步返回指令结果，成功后前端拉一次快照）
        ▼
app.py  ──  ManualCarveraSession（src/testsystem/manual_session.py）
            ├── 后台 I/O 线程（10~50ms 节拍）：
            │     每 500ms 发 ?（0xA1），每 700ms 发 diagnose（0xA2，可开关）
            │     canPoll：未释放、已连接、非文件传输中；用 _io_lock 非阻塞获取，拿不到就跳过本轮
            │     静默轮询：_poll_quiet=True，不刷 TX/RX 帧日志，只留事件与错误
            │     被动心跳：监测 protocol._last_rx_monotonic（任何上行帧都会刷新），30s 宽限 / 30s 超时
            ├── 指令执行：单条互斥（_cmd_lock）
            │     jog/move 立即拒绝并发（报「设备忙：…」422，不排队堆积）
            │     hold/resume_hold/abort/suspend/resume 最多等 3s 锁后执行
            │     只读查询（READ_OPS：status/diagnose/config_get/version 等）最多等 30s 锁后执行，
            │       等满才 422「设备忙：指令（…）仍在执行中，已等待 30 秒放弃本次 …」（2026-12-27 起；
            │       此前与 jog 一样立即 422，机器配置页整页并发读取时满屏「设备忙」）
            │     文件传输期间（_transferring）除急停外一律立即 422「设备正在传输文件，暂不受理 …」
            │     每条指令完成后触发后台立即补一轮 ?/diagnose，快照 50ms 内更新
            ├── SafetyManager 式预检（仅手动会话，不影响流程 execute）：
            │     jog/move 前检查 Alarm 状态、X/Y/Z 软限位（来自 /sd/config.txt），越界直接 422 拦截
            └── 急停直通：operation == "estop" 走 send_realtime("0x18")，只加 _tx_lock 写帧、不等 _io_lock，
                  立即返回并开启 2s 高频状态刷新窗口把 Alarm 刷到页面
                          │
        ▼
CarveraProtocol（src/testsystem/protocols.py，保留流程所需的完整一问一答语义）
        ├── _note_rx_frame：任何 0x81/0x82 帧都顺手更新 _last_status/_last_diag 缓存并刷新收包时刻
        │   （命令等待期间跳过的状态帧不再浪费，_sync_from_protocol_cache 并入快照）
        ├── _tx_lock：send_realtime 与常规 _tx 的单帧写入互斥，保证字节不交错
        └── request / execute / _download_file / _upload_file 等既有实现不变（流程测试行为不变）
```

### 4.1 初始化流程（`POST /api/manual/carvera/connect`）

1. 资源占用预检（被生产/老化占用直接 409）→ 释放旧会话（先停旧会话线程并 `protocol.release()`）。
2. 创建 `CarveraProtocol` 与 `ManualCarveraSession`：
   - 初始 `?` 状态查询：窗口 `min(max(timeout_ms, 200), 5000)` ms（对齐 Makera Studio 5s 初始窗口），失败则释放连接并 422 报错。
   - 下载 `/sd/config.txt` 到会话临时目录并解析 `parse_machine_config`（软限位 min/max、使能、间隙位、默认转速、seek/feed 默认速度、worksize）；失败自动降级默认参数并记事件日志，不影响连接成功。下载完成后回收临时文件目录（断开时）。
   - 依次短超时（800ms）拉取 `time`、`model`、`version`、`sys-time`、`ftype`、`sn-get`，并做 `time <ts>` 时间同步；单项失败容忍，结果放 `device_info`。
   - 初始化阶段常规 TX/RX 帧静默（只留事件摘要），不污染用户通讯日志面板（与 Makera Studio 一致）。
3. 启动会话后台轮询线程并返回 `{ ok, message, connection, status }`（保持原有响应字段与测试契约不变）。

### 4.2 HTTP 接口一览

| 方法 / 路径 | 作用 | 备注 |
| --- | --- | --- |
| `POST /api/manual/carvera/connect` | 建连 + Makera Studio 式初始化 + 启动后台轮询 | 返回 `{ok, message, connection, status}` |
| `POST /api/manual/carvera/disconnect` | 停轮询线程、释放协议与资源占用 | 断开后再发 `/execute` 返回 409 |
| `GET /api/manual/carvera/connection` | 连接参数摘要（兼容原契约） | 未连接返回 `{"connected": false}` |
| `GET /api/manual/carvera/state` | **内存快照**（status/diag 缓存、`machine_config`、`device_info`、busy/current_op、heartbeat、轮询统计） | 不向机器发帧，前端每 500ms 拉取 |
| `POST /api/manual/carvera/execute` | 执行结构化指令（经会话忙门禁、预检或急停直通） | 会改设备的指令设备忙时立即 422（不排队堆积）；只读查询（`READ_OPS`）等锁最多 30 秒；文件传输中一律立即 422；预检拒绝返回 422，未连接/释放返回 409 |
| `POST /api/manual/carvera/polling` | 开关 `diagnose` 轮询 `{diagnose: bool}` | `?` 状态轮询保持开启 |
| `POST /api/manual/carvera/refresh` | 立即执行一次状态/诊断轮询并回最新快照 | 顶栏「刷新」按钮 |
| `POST /api/manual/carvera/frame` / `/comm-log` | 帧预览与通讯日志 | 保持原逻辑 |

### 4.3 前端状态与硬件开关对齐

- `stores/carveraConnection.ts` 是唯一轮询源：500ms 一次 `GET /state` 更新 `status`、`diag`、`machineConfig`、`deviceInfo`、`sessionBusy`、`currentOp`、`heartbeat` 等；`DiagnosticsPage`、`MachineStatusCard` 无需改动即可共享同一缓存（离开 `/device` 路由仍释放连接）。
- 偶发单次轮询超时不再闪红「通讯异常」：连续失败 ≥3 次或 `heartbeat.ok == false`（超 30s 无收包）才亮告警徽标/「心跳超时」。
- `ManualPage.vue`：
  - 步距档位改为 **`0.005 / 0.01 / 0.1 / 1 / 10`**（Makera Studio 圆形点动盘档位）；默认软限位与图例行、`Z` 行程条均从 `machineConfig.soft_endstop` 动态取值（连上机器后跟随 `/sd/config.txt`）。
  - 顶栏补齐 Makera Studio 实时控制三件套：**暂停 `!`（hold）/ 恢复 `~`（resume_hold）/ 急停（0x18 实时直通）**，以及回零 `$H`、解锁 `$X`；执行长指令时显示「执行中：指令名 · 秒数」徽标。
  - 开关状态回读对齐 `interface_config.json` 的 diagnose 映射：主轴风扇改读 `F` 段（`d.fan.on`）、换刀/探针充电改读 `C` 段（`d.probe_charge`）、A1S/A1SATC 吹气读 `D` 段（其它机型读 `R` 段）；开关「开」默认参数改为 `10000 rpm`、`20%`（主轴风扇/集尘/机舱风扇）、`5%`（外部输出），失败自动回滚本地乐观状态。

## 5. 与 Makera Studio 有意保留的差异（生产测试系统场景）

- **指令完成确认**：Makera Studio 手动按钮发后即走；本项目 `/execute` 仍等固件应答终帧/校验（如 `jog` 等 `ok`、`unlock` 处理静默、ATC 等 `Done ATC`），因为测试系统需要明确的成败结果写执行日志与 toast。点动 `ok` 是入规划队列即回（毫秒级），体验上同样轻快；真正不等物理到位/不等长动作由预检、忙门禁与异步状态快照解决。
- **自动重连边界**：Makera Studio 30s 心跳超时后会主动断开并在 1s 后自动重连。当前手动会话如实上报 `heartbeat.ok=false` 并亮「心跳超时」徽标，不擅自断开用户正在排障的手动会话（TCP 断线重连底层 `CarveraProtocol` 原有机制仍保留）。
- **`config.txt` 缓存与 `.VCal` 下载**：每次手动连接只下载一次 `/sd/config.txt`（A1S USB 实测约 0.5s），未做「MD5 相同取消下载用缓存」优化；相机视觉标定 `.VCal` 文件属于 CAM/视觉识别功能，手动页未自动下载。
- **连续点动**：作为额外保留项（默认关闭），仍按进给速度分段下发 `move`（松手停止发新段，不主动发 0x18 急停）。Makera Studio 原生点动为步距式 `G91 G0`，建议日常使用步距模式。
- **只读查询等锁而不是被拒**（2026-12-27）：`ManualCarveraSession.READ_OPS`（状态 / 诊断 / Config 读取 / 版本 / 机型 / SN / 时间 / 文件列表 / WiFi 与蓝牙扫描 / 发现 / 摄像头快照 / TF 卡检测，共 20 个只读操作）被另一条指令占着设备时等 `_cmd_lock` 最多 `READ_LOCK_TIMEOUT_S`（30 秒）再执行——设备诊断页的 2 秒轮询、机器配置页的整页读取不会再因为上一条指令（点动、回零、写入配置）还没回 ok 而满屏「设备忙」；会改设备的指令照旧立即 422 不排队，文件传输期间只读查询也立即 422。配套把机器配置页的整页读取改成逐条串行下发（`MachineConfigTab.vue`，此前 57 个 `config_get` 一次并发下发自己把自己挤成「设备忙」）。用例：`tests/test_debug_and_manual.py::test_manual_read_ops_wait_for_running_command_instead_of_rejecting`。

## 6. 验证记录

- **后端测试**：
  - 新增 `tests/test_manual_interaction.py`（6 个用例）：config.txt 解析、初始化加载与后台 500ms/700ms 轮询、jog 软限位与 Alarm 预检且位置不变、忙门禁不堆积与 `diagnose` 开关切换、急停绕过 `_io_lock` 不被长指令阻塞。
  - 合并回归 `test_manual_interaction.py` + `test_debug_and_manual.py` + `test_carvera_protocol.py` + `test_serial_ports.py` + `test_interaction_actions.py`：**211 passed**。
  - `test_carvera_firmware_compat.py` / `test_resource_conflicts.py` / `test_serial_reconnect.py` / `test_upload_md5_handshake.py`：**183 passed**；仅有 2 个失败为 `test_carvera_firmware_compat.py` 中上传首帧 `0xA2` vs `0xB0` 断言差异（来自工作区既有的未提交上传改造，与本次手动会话改动无关）。
- **前端构建**：`npm run build`（含 `vue-tsc --noEmit` 类型检查 + Vite 打包）通过，已更新 `src/testsystem/static`。
- **真实浏览器端到端验证**（独立临时数据目录与端口 `18765` 起真实服务，加载构建后的静态页面，仅连内置仿真器、未触碰真实机器）：
  - 手动控制页正常渲染新控件与步距档位；连内置仿真后顶栏显示 `内置仿真 · A1S`、状态 `Idle`。
  - 点击 `X−`：X 坐标 `-1.000 → -2.000` 在快照轮询内自动刷新；选步距 `10` 点 `X+`（目标 `+8` 超上限 0）被拦截且 X 保持 `-2.000`，执行日志输出明确软限位提示。
  - 「主轴·辅助」里点开主轴风扇：按默认 `20%` 下发成功，行状态经后台 `diagnose` 回读自动变为 `on`。
  - 点「急停」：状态变为 `Alarm`；此时点动 X− 被预检拦截并提示先解锁；点「解锁 $X」后恢复 `Idle`。
