# 蓝牙配网（BluFi）与蓝牙 BLE 通讯标准化文档

Makera 机器的蓝牙配网（BluFi）功能已标准化封装：协议栈在 `src/testsystem/blufi.py`，
流程动作 `ble_provision` 已接入编译器（v1/v2）、执行器、前端流程编辑器与 Excel 导入，
**测试流程里直接添加动作即可调用**，全自动无弹窗。本文档是唯一权威说明——
《Carvera-Controller 通讯规约设计 v0.16》第 4 章与固件实现有不符之处，一律以本文档第 3/4 节为准。
**§8 附「蓝牙配网」与通讯配置页「蓝牙 BLE」通讯项的对照与用法**——两者都用 PC 蓝牙适配器
（bleak），但互不依赖、配置互不相通。
配网成功之后机器 WiFi 的两种工作模式（STA 客户端 / SoftAP 被电脑连接）、UDP 广播、TCP 控制
台、测试流程中段切换 WiFi 通讯（`switch_transport`）与注意事项，见 [WIFI.md](WIFI.md)。

- 协议栈：`blufi.py`（帧编解码、CRC16、AES-128-CFB8、DH 安全协商、分片重组、扫描过滤）
- 流程动作：`ble_provision`（executor `_execute_ble_provision` → `provision_wifi`）
- 前端：流程编排「添加动作 → 蓝牙配网」（`constants.ts` / `ActionFields.vue` 已有表单）
- 测试：`tests/test_blufi_provision.py`（33 项：协议层 + 假设备端到端 + 流程接入）
- 真机验证：2026-12-21 于 A1S v0.0.13.0.0.9（MK_Makera_A1SATC_0100017，MTU 517）全链路打通，
  配网 MakerA_Test 成功（RSSI -36、IP 192.168.0.114）

## 1. 流程里直接调用

### 1.1 编辑器操作

流程编排 → 选中测试项 → 「添加动作 → 蓝牙配网」，填 SSID / 密码 / 设备名（均支持 `${变量}`）。
保存时编译器校验字段与超时范围；执行时进度实时写测试项 message（`蓝牙配网：…`），前端轮询可见。

### 1.2 动作字段

```json
{"type": "ble_provision", "ssid": "MakerA_Test", "password": "12345678",
 "device_name": "${bt_name}", "device_address": "", "save_as": "bt_result",
 "options": {"scan_timeout_ms": 20000, "connect_timeout_ms": 15000,
             "negotiate_timeout_ms": 20000, "status_timeout_ms": 60000}}
```

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `ssid` | 是 | 热点名（UTF-8 ≤32 字节），支持 `${变量}` |
| `password` | 否 | 热点密码（≤64 字节；开放网络留空） |
| `device_name` | 否 | 按蓝牙名定位目标机器（见 §3.4 广播名构成；建议填机器名，多机同场防误连） |
| `device_address` | 否 | 按 MAC 直连，跳过扫描（不会再次重扫蓝牙，也不查 GATT 名；`result.device.name` 直接回填传入的 `device_name`，建议传已用 `ble_scan` 扫到的真实广播名） |
| `save_as` | 否 | 结果对象：`ok` / `sta_conn`（0 成功获取 IP）/ `sta_conn_text` / `op_mode` / `device`（name/address/rssi）/ `elapsed_ms` / `attempts`（实际完整会话尝试次数） |
| `options.*_timeout_ms` | 否 | 扫描 / 蓝牙连接 / 安全协商 / 等待连上 WiFi 四阶段超时；总耗时封顶在测试项 `timeout_ms` 内 |
| `options.max_attempts` | 否 | 瞬态链路故障（连上后断链、Unreachable、写入/订阅超时、协商超时等）时的完整会话自动重连次数上限（默认 3，含首次；带设备错误码的业务失败不重试） |

### 1.3 推荐断言链（真机实测可用，id=13 v21 / id=14 v40 即此结构）

配网动作前后各一步机器侧配合，测试项 `timeout_ms` 建议 ≥240000：

```json
{"type": "execute", "operation": "wifi_disconnect", "params": {"timeout_ms": 15000}}
{"type": "execute", "operation": "config_get", "params": {"key": "wifi.machine_name"}, "save_as": "bt_name"}
{"type": "assert", "actual": "${bt_name}", "operator": "contains", "expected": "${machine_code6}"}
{"type": "ble_provision", "ssid": "MakerA_Test", "password": "12345678",
 "device_name": "${bt_name}", "save_as": "bt_result", "options": {…}}
{"type": "print", "value": "蓝牙设备名：${bt_result.device.name}", "label": "蓝牙配网结果"}
{"type": "assert", "actual": "${bt_result.sta_conn}", "operator": "equals", "expected": 0}
{"type": "execute", "operation": "wait_for", "params": {"source": "diagnose", "path": "rssi",
 "operator": "lt", "expected": 0, "timeout_ms": 30000, "poll_ms": 500}, "save_as": "bt_diag"}
{"type": "assert", "actual": "${bt_diag.rssi}", "operator": "lt", "expected": 0}
```

- **配网前 `wifi_disconnect`**：已配过网的机器开机自动重连（NVS 有配置），BluFi 连接请求在
  已连接状态下会被固件拒绝并报 FAIL（实际连接不受影响）——先断开保证重测也能过；
  未连接的机器执行它也安全（返回「WiFi Disconnected!」，重复执行无副作用）。
- **配网后 `diagnose RSSI < 0`**：机器侧独立复核（未连上热点时固件报 0），不依赖 BluFi 状态。

## 2. 协议实现要点（与规约冲突处以本节为准）

- **帧格式**：`[Type][FrameCtrl][Seq][DataLen][数据][CRC16 可选]`；Type = (子类型<<2)|包类型；
  CRC16 = 输出取反的 CCITT（校验 "123456789"=0xD64E），范围 = Seq+DataLen+**明文**数据，小端。
- **发送序号从 0x00 起逐帧递增**（0xFF 后循环）：设备严格校验 `hdr->seq == 期望值`，
  不符报 ESP_BLUFI_SEQUENCE_ERROR(0)。
- **FrameCtrl 位**：Bit0 加密 / Bit1 校验 / Bit2 方向 / Bit3 要 ACK / Bit4 分片。
- **加密**：AES-128-**CFB8**（8 位分段），IV 16 字节、首字节 = 帧序号、其余 0。
- **安全协商**：DH 1024 位（P/G/Y），共享密钥逐字节异或固定盐值（`Z1_BLUFI_SALT_2025`+14 字节，
  模 32 循环）后 MD5 → AES-128 密钥；协商完成发 SET_SEC_MODE [0x03]（校验+加密）。
- **凭据下发**：SSID（DATA 0x02）→ 密码（DATA 0x03）→ CONNECT（CTRL 0x03，不加密不校验），
  均加密+校验。
- **状态语义**：GET_WIFI_STATUS 回 `[op_mode, sta_conn, softap_conn]` + TLV（BSSID/SSID/IP）；
  sta_conn：0 成功获取 IP / 1 失败 / 2 连接中 / 3 已连未获取 IP。

### 2.1 分片（esp-idf 原版语义，规约 4.2.2 的描述是错的）

- 负载超过单帧上限时分片：**每个分片帧数据区前 2 字节都会被设备端跳过**——
  首帧 = 总长度（小端 LE 2 字节）+ 负载片；中间帧 = 剩余长度（LE 2 字节，值无关紧要）+ 负载片；
  **尾帧不带分片位、数据区 = 尾片原样**。设备端累计各片（跳过前 2 字节），
  完成 = `累计 + 尾帧长 == 总长`。全部带分片位的序列永远不会被派发（静默）。
- 单帧装得下就整包单帧发送（不带前缀、无分片位）。
- 帧数据长 ≤255（Data Length 1 字节）；整帧 ≤ MTU-3。片上限 = `min(253, MTU-9-校验2)`。

### 2.2 设备名与广播

- **广播名 = `MK_` + config `wifi.machine_name`**（A1S v0.0.13.0.0.9 固件，真机核实：
  产线机器名 `Makera_A1SATC_0100017` 在 Windows 蓝牙列表显示为 `MK_Makera_A1SATC_0100017`）；
  未配置时回退默认名 `Makera_XX_XXXX`（末 4 位为 MAC 两字节）。旧固件直接广播 `MAKERA_Z1_` 前缀。
- 扫描过滤前缀 `MK_` / `MAKERA_Z1_` / `Makera`，**大小写不敏感**；指定 `device_name`
  按「广播名 = 目标名或以目标名结尾」匹配（目标填配置机器名、不带 `MK_` 即可）。
- **机器名（wifi.machine_name）≤26 字节**：BLE 广播包名字段上限 29 字节，超长截断会让按名定位失配。

## 3. 踩坑全记录（现象 → 根因 → 修复 → 验证）

以下坑全部在 A1S v0.0.13.0.0.9 真机（MK_Makera_A1SATC_0100017，BLE MTU 517）上逐帧抓包定位，
修复后均通过真机回归；`blufi.py` 内的注释与本文档同步。

1. **首帧序列号从 1 起报「序列号错误（ESP_BLUFI_SEQUENCE_ERROR，错误码 0）」**
   根因：实现先自增再用（首帧 seq=1）；设备严格校验 `hdr->seq == 期望值`（期望从 0 起）。
   修复：`_next_seq` 改为先取后增。验证：真机 TX 帧 seq 0,1,2,3 被接受。
2. **「帧数据长度 513 超过 1 字节上限（应先分片）」**
   根因：真机 BLE MTU 协商到 517，分片按 MTU 算出每片 511，首片加 2 字节总长前缀 = 513
   超 BluFi 1 字节 Data Length 上限 255。
   修复：片上限统一钳 253（`min(253, MTU-9-校验2)`）。验证：519 字节 DH 包在 MTU 517/260 正常编帧。
3. **「安全协商失败：数据格式错误（ESP_BLUFI_DATA_FORMAT_ERROR，错误码 9）」**
   根因：规约 4.2.2 写「首片带总长、中间片仅含数据」，而设备（esp-idf 原版 blufi_prf.c）
   对**每个**分片帧都剥数据区前 2 字节——中间帧缺 2 字节占位导致参数少 2 字节 → 长度校验失败。
   修复：分片编解码全部改为原版语义（见 §2.1）。验证：DH 参数 520 字节真机重组成功。
4. **「安全协商失败：DH 参数错误（ESP_BLUFI_DH_PARAM_ERROR，错误码 6）」（2048 位）**
   根因：设备 DHM 模数上限 128 字节（1024 位），规约写「P 2048 位」与固件不符。
   修复：默认 `key_size=1024`。验证：真机协商成功、设备回 128 字节公钥。
   （512 位能过解析但 `dhm_make_public` 失败——错误码 8，也不要用。）
5. **「配网失败：设备报告连接失败（STA_CONN_FAIL）」但机器其实连上了**
   根因：固件 WiFi 事件带自动重连（blob 日志「WiFi连接失败（原因%d），1秒后重连」），
   首次握手失败 1 秒后重试成功；轮询在 FAIL 瞬间判死就误报。
   另：**已连接状态下再发 CTRL_CONNECT_WIFI 会报 FAIL 但实际连接不受影响**
   （UDP 广播全程无变化）。
   修复：FAIL 只记录、轮询到超时才判死；超时消息带排查建议。
   验证：干净状态 BLE 配网一次成功（中途出现一次 FAIL 后翻回 SUCCESS）。
6. **设备主动报 ERROR 的原因（如 201 未找到 AP）丢失**
   根因：轮询循环顶部先 `clear()` 错误事件再检查，把配网阶段收到的 ERROR 清掉了。
   修复：先检查后清零。验证：单测 `test_provision_wifi_no_ap_found`。
7. **扫描按机器名找不到设备**：广播名带 `MK_` 前缀且大小写随固件变化。
   修复：前缀过滤加 `Makera`、匹配不分大小写；`device_name` 按「广播名 = 目标名或以目标名结尾」。
   验证：真机扫描 `MK_Makera_A1SATC_0100017` 命中配置名 `Makera_A1SATC_0100017`。
8. **重跑流程时配网失败**：已配网机器开机自动重连（NVS 配置），BluFi 连接请求在
   已连接状态下被固件拒绝。修复：配网前先 `wifi_disconnect`（重复执行安全）。
9. **v2（控制流）流程没有 raw 动作**：断开 STA 不能用 raw 写 `wlan -d`，
   要用结构化操作 `execute wifi_disconnect`（v1 的 raw/Excel 链路不受影响）。
10. **测试项报 `Could not get GATT services: Unreachable`（2026-12-26 现场反馈）**：不是配置错。bleak 的
    `connect()` 分两步——先扫广播，没扫到报 `Device with address … was not found`（地址错 / 设备没在广播）；
    扫到了才建链并读 GATT 服务，这一步失败 Windows 回 `Unreachable`，含义是「地址对、设备在广播，但电脑
    此刻连不上它」：信号弱到收得到广播、建不了链（开发机被动扫描实测：产线 Z1 机器普遍 -89~-100 dBm，
    桌面 A1S -58 dBm）、设备正被手机 App 或另一台终端连着、设备刚重启或上一条连接刚断、电脑蓝牙适配器异常。
    修复：① `BleakGattLink.connect` 把 bleak 原生异常翻成带排查方向的中文 `BluFiError`，`Unreachable`
    隔 2 秒自动重试 2 次（进度写进测试项 message，重试时间计入配网总预算）；② 配网过程中链路的任何原生
    异常都只判本测试项失败——之前原生 `BleakError` 一路外泄到运行外壳，整场运行被标「测试执行异常」、
    后续项全判失败且不弹重测；③ 通讯项「蓝牙 BLE」的测试连接 / 收发报错同样中文化（§8）。
    验证：`tests/test_blufi_provision.py` 用假 bleak 覆盖四类报错、重试成功 / 重试用尽、整场运行继续执行。
11. **高失败率加固（2027-01-01 现场 `Unreachable` 与协商中断链交替出现）**：原实现存在几处程序侧问题——
    `session.open()` 在 `try/finally` 之外（连上但订阅通知失败时不调用 close，残留半开 GATT 占用设备蓝牙，下一次重测
    就连不上）；连接重试复用同一个 `BleakClient` 且不先断开；所有 `write` / `start_notify` 无超时上限，外层超时直接
    丢弃后台线程，僵尸线程继续占着蓝牙连接与下一次重测抢设备；中途断链（`Not connected`、`WinError -2147023673`）
    不触发会话重连，且 `BluFiError` 只弹窗不写 log（`testsystem.log` 里查不到 `Unreachable`）。加固：
    ① 每次连接尝试独立新建 `BleakClient`、失败先 `_dispose_client` 清理（WinRT `disconnect` 异常时兜底关闭底层
    session/requester 句柄），Windows 禁用 GATT 缓存；`open` 纳入 `try/finally` 必关会话；单次写/订阅加超时。
    ② 瞬态链路故障自动整会话重连（`max_attempts` 默认 3，间隔 3 秒退避），带设备错误码的业务失败不盲重试；进程内
    互斥锁保证同一时间只有一路配网占用蓝牙适配器，后一路等前一路释放后再连。
    ③ `budget_s` 软预算 + `cancel_event` 外部取消：执行器硬超时先置位取消信号让后台线程主动断链收尾；所有
    `BluFiError` 失败与意外断链也写入 `testsystem.log`（WARNING），便于现场复盘。

## 4. 故障排查表

| 现象（测试项 message） | 原因 | 处理 |
| --- | --- | --- |
| 蓝牙扫描未发现名为「X」的配网设备 | 机器名未写入 / 广播名未生效 / 不在配网范围 | 核对 `wifi.machine_name`（机器命名项）；广播名 = `MK_`+机器名；确认设备通电且 PC 蓝牙能收到 |
| 蓝牙配网失败：蓝牙已扫到设备 … 的广播，但连接不上（原始报错 `Could not get GATT services: Unreachable`） | 地址对、设备在广播，但建链失败：信号弱（收得到广播、建不了链）/ 设备正被手机 App 或另一台终端连着 / 设备刚重启或上一条连接刚断 / 电脑蓝牙适配器异常 | 已自动做链路层重试 2 次 + 整会话重连（默认共 3 个完整会话）并清理旧连接后才报，且写入 `testsystem.log`。按 `ble_scan` 的 RSSI 看信号（建议优于 -80 dBm），把设备移近、别隔着金属罩；确认没被其它设备连着；仍不行把电脑蓝牙关开一次 |
| 蓝牙配网失败：蓝牙没有扫到设备 … 的广播 | 地址填错 / 设备没在广播 / 电脑蓝牙没开 | 核对地址是这台机器的蓝牙 MAC（`ble_scan` 输出或 Windows 蓝牙列表）、设备已上电、电脑蓝牙适配器已开启 |
| 蓝牙配网失败：蓝牙连接超时：N 秒内没有完成连接 | 信号弱或设备无响应，建链 / 服务发现没在时限内完成 | 移近设备；动作参数调大 `connect_timeout_ms` |
| 蓝牙配网失败：蓝牙链路异常（配网过程中连接中断或特征值不可用） | 连上之后非瞬态的断链 / 特征值不可用（瞬态断链如 `Not connected`、`WinError -2147023673` 会先自动整会话重连） | 看服务日志里的完整调用栈（`testsystem.log` 已记录）；多为信号弱或设备被占用，重测即可；持续出现核对固件 GATT 表 |
| 序列号错误（ESP_BLUFI_SEQUENCE_ERROR，错误码 0） | 上位机帧序号不符（应为从 0 递增） | 升级上位机（本仓库已修）；不要手写协议栈 |
| 帧数据长度 NNN 超过 1 字节上限 | 分片未按原版语义（中间帧缺 2 字节占位 / 未钳 255） | 升级上位机（本仓库已修） |
| 数据格式错误（ESP_BLUFI_DATA_FORMAT_ERROR，错误码 9） | 分片重组长度不符（尾帧长+累计 ≠ 总长） | 升级上位机（本仓库已修）；自查分片帧是否每片带 2 字节前缀、尾帧不带 |
| DH 参数错误（错误码 6） | DH 位长超设备上限（2048 位被拒） | 用 1024 位（默认已改） |
| 生成 DH 公钥失败（错误码 8） | DH 位长过小（512 位） | 用 1024 位 |
| 设备报告连接失败（STA_CONN_FAIL…多次尝试未成功） | 热点密码错 / 5GHz / WPA3 / 客户端数满 | 核对热点：名称、密码、2.4GHz 频段、WPA2、连接数；重试 |
| 配网超时：N 秒内 WiFi 仍未连接成功 | 热点不可达或固件重连一直失败 | 同上；用 §5 调试手段确认热点可达性 |
| 蓝牙适配器/设备可能无响应 | BLE 链路卡死 | 重插蓝牙适配器；重启机器；看 `blufi.py` 连接超时配置 |

## 5. 调试手段（真机联调工具箱）

- **UDP 3333 广播监听**：机器每秒广播 `机器名,IP,TCP端口,忙标志,状态`（规约 §3.6）。
  监听 0.0.0.0:3333 即可实时看到机器实际 WiFi 连接与状态——验证配网结果、
  判断 BluFi 报告的 FAIL 是否影响实际连接（实测连接全程无变化）。
- **串口 `wlan` 命令交叉验证**：`wlan`（扫描）/ `wlan <ssid> <pwd>`（连接，成功回
  `Wifi connected, ip: …`）/ `wlan -d disconnect`（断开，重复执行安全）。同一凭据串口能连、
  BluFi 不能连 → 上位机协议问题；串口也连不上 → 凭据/热点问题（生产系统的
  手动控制页/`wifi_connect` 操作可直接发）。
- **`ap` 命令**：`ap channel <1-14>`（机器 SoftAP 信道，保存后**重启生效**）、
  `ap ssid/password/enable/disable`。实测 SoftAP ch1、热点 ch3 也能连上
  （STA 连接时固件跟随切换信道），出厂机器无需对信道。
- **BluFi 状态 TLV 解密**：GET_WIFI_STATUS 应答（加密）解出 TLV：0x01=BSSID、0x02=SSID——
  可确认设备实际在连哪个 AP。PC 端 `netsh wlan show networks mode=bssid` 交叉核对
  热点的频段/信道/加密方式。
- **逐帧日志**：`BluFiSession` 传入自定义 Link（包一层 `BleakGattLink`）打印
  `[TX/RX] fc=… type=… sub=… seq=… len=… frag=…`，所有上位机侧联调都在这条路上。

## 6. 测试与验证记录

- 单测：`tests/test_blufi_provision.py` 53 项——CRC 基准向量、编解码回环、分片规则
  （含 MTU 517 大帧）、密钥派生、扫描过滤（MK_/Makera/大小写/相邻 SN 不误配）、
  FakeBlufiDevice 端到端（成功 / 设备报错 / 协商超时 / 中间态 / 凭据校验）、
  编译校验、执行器分发与超时。
- 真机：2026-12-21，A1S v0.0.13.0.0.9 全链路打通并配网成功（见文首）；
  出厂等价状态（SoftAP ch1 + STA 干净）同验证。

## 7. 已知边界

- 真机 BLE 广播名截断行为未测（产线机器名 ≤26 字节不会触发）。
- Wi-Fi Direct（DIRECT-*）网络部分是 5GHz 单频——机器 2.4GHz 无法连接，选热点时注意频段。
- WPA3-only 热点：机器按 WPA2 接入，需热点为 WPA2/WPA3 过渡模式（实测过渡模式可用）。
- 设备端 ESP 日志（Recv STA SSID / WiFi 连接失败原因码）不走 USB 控制台协议帧，
  远程联调时看不到；需现场接 ESP32 日志 UART 才能抓固件内部原因码。

## 8. 蓝牙配网（ble_provision）vs 通讯配置页「蓝牙 BLE」通讯项

两个功能都走 PC 的蓝牙适配器（bleak），**除此之外互不相关**：配置互不相通、互不依赖、
不共享连接。一句话结论：

> **`ble_provision` 不需要、也不读取通讯配置里的任何蓝牙参数。**
> 通讯配置页的「蓝牙 BLE」通讯项是给 `request` / `send` / `receive` 动作对 BLE 设备做
> 通用特征值读写用的；配网动作自带独立链路（烧录、摄像头动作同理，都不占通讯项）。

### 8.1 对照表

| | 蓝牙配网 `ble_provision` | 蓝牙 BLE 通讯项 |
| --- | --- | --- |
| 用途 | 给 Makera 机器配 WiFi 凭据（BluFi 协议） | 对 BLE 设备做通用 GATT 特征值读写（应用数据收发） |
| 目标设备 | Makera 机器的 BluFi 配网服务（固定：服务 `ffff`、写 `ff01`、通知 `ff02`） | 通讯项里自己填的 `address` + 读/写特征 UUID |
| 协议栈 | `blufi.py`（自建：CRC16、AES-CFB8、DH、分片重组、状态机） | `BluetoothProtocol`（通用写→读透传，编解码按通讯项/动作配置） |
| 链路生命周期 | **有会话**：连一次 → DH 协商 → 下发 → 触发连接 → 轮询状态 → 关闭 | **无会话**：每个 request/send/receive 动作单独「连接→写→读→断开」 |
| 配置来源 | 动作字段自身（ssid/password/device_name/options） | 通讯配置页「蓝牙 BLE」通讯项（address、读写特征 UUID、超时、编解码） |
| 测试项的 protocol/comm 字段 | 仍要选一个协议/通讯项（供同测试项其他动作与系统校验用），**配网动作本身不使用** | 必须选「蓝牙 BLE」通讯项（动作就靠它收发） |
| 依赖 | bleak（hardware 依赖组） | bleak（hardware 依赖组） |
| 与机器后续通讯 | 配网成功后机器有 WiFi——后续用 WiFi/TCP 通讯（或 switch_transport 切换）访问机器 | 不涉及 |

### 8.2 蓝牙 BLE 通讯项怎么配（通讯配置页 → 新建通讯项 → 协议选「蓝牙 BLE」）

| 字段 | 说明 | 默认 |
| --- | --- | --- |
| 设备 MAC / 标识（address） | 目标 BLE 设备地址（bleak 接受的 MAC/UUID 标识），必填 | AA:BB:CC:DD:EE:FF |
| 写入特征 UUID（write_characteristic） | `send` / `request` 动作写数据的特征值，必填 | `0000ffe1-…`（Nordic UART 风格透传常见值） |
| 读取特征 UUID（read_characteristic） | `request` / `receive` 动作读响应的特征值，必填 | 同上 |
| 写入后等待应答（write_with_response） | true=带响应写（可靠），false=无响应写 | true |
| 通讯超时（timeout_ms） | 建连+收发的总时限 | 5000 |
| 编码 / 编解码字段 | 发送/接收的数据转换（文本/HEX/数值、字节序、缩放等），与串口通讯项同一套 | utf-8 |

用法（测试项协议选「蓝牙 BLE」、通讯项选上面建的那一条）：

```json
{"type": "request", "data": "AT+VERSION?", "receive_format": "text"}
{"type": "send", "data": "${cmd_hex}", "send_format": "hex"}
{"type": "receive", "timeout_ms": 3000}
```

注意：每个动作都是独立的一次 BLE 连接（连接→写→读→断开），适合低频指令收发；
需要持续会话/订阅通知的设备不适用（那是配网栈或专用驱动的领域）。
「测试连接」与收发动作遇到连接类报错时给中文排查方向（没扫到广播 / 扫得到但连不上 / 超时），与配网同一套说法，见 §4 排查表。
经典蓝牙 SPP 设备不走这里——先在操作系统配对成虚拟串口，用「串口」协议。

### 8.3 什么时候用哪个（决策）

1. 要给 **Makera 机器**配 WiFi → 测试项里加 `ble_provision`（§1），与通讯配置无关。
2. 要通过蓝牙**收发业务数据**（读传感器、发指令给 BLE 模块/外设）→ 建一条
   「蓝牙 BLE」通讯项，测试项的 `request`/`send`/`receive` 动作引用它。
3. 两者都要 → 同一个测试项里可以共存：`ble_provision` 不占通讯项，其他动作照常用
   该项的通讯项（例如配网成功后 `switch_transport` 切到 WiFi/TCP 继续测）。
4. 经典蓝牙 SPP（非 BLE GATT）→ 操作系统配对成虚拟串口 + 「串口」协议，两者都不用。






