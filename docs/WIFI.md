# 机器 WiFi 双模式与通讯文档（STA 客户端 / SoftAP 被连 + 测试流程切换）

Makera 机器（A1S / A1SATC / MakeraZ1，固件 A1S v0.0.13.0.0.9 与 MakeraZ1 1.1.4 代）的 WiFi 是 **APSTA 并存**的双模式：

-   **模式 A —— 机器作为客户端（STA）**：通过蓝牙配网（BluFi）或 `wlan` 指令把机器连到工厂热点 （产线用 `MakerA_Test` / `12345678`），机器在热点网络里拿 IP，供产线内网访问（摄像头、远程控制）；
-   **模式 B —— 机器作为 SoftAP 被电脑连接**：机器自己广播热点（名字 = `wifi.machine_name`， 默认 IP `192.168.4.1`），工控电脑直连这个热点后经 TCP 与机器通讯——**测试流程第 48 项起 就是这么切的**（`switch_transport`）。

两种模式**同时工作**（APSTA），互不抢占。蓝牙配网的协议细节（BluFi 帧格式、加密、踩坑记录） 见 [BLUFI.md](BLUFI.md)，本文不重复；本文是 WiFi 侧的唯一权威说明，依据为固件源码 （CarveraFirmware 1.0.9 `WifiProvider.cpp`）、A1S v0.0.13 ESP32 镜像字符串反推 （`src/data/firmware/blobs/692ab4ff….bin`）与真机实测，与《通讯规约 v0.16》不一致处以本文为准。

---

## 1. 双模式对照

模式 A：STA 客户端

模式 B：SoftAP 被连

谁连谁

机器 → 工厂热点（`MakerA_Test`）

电脑 → 机器热点（名字 = `wifi.machine_name`）

机器地址

热点分配（如真机实测 `192.168.0.114`）

默认 `192.168.4.1`（ESP32 AP 默认网段）

名字来源

——（连别人的热点）

`wifi.machine_name`（机器命名项写入），未配置回退 `Makera_XX_XXXX`（末 4 位 MAC）

主要用途

产线内网访问机器（摄像头、远程控制、MES）

工位电脑与机器点对点通讯（测试流程 48 项起）

进入方式

蓝牙配网 `ble_provision` / 指令 `wlan <ssid> <pwd>`

电脑选热点输入密码（员工手动，流程 48 项提示）

退出方式

`wifi_disconnect` / 断电清（NVS 凭据保留，开机会自动重连）

电脑断开热点 / 机器断电

通讯入口

同一套 TCP 控制台（2222）+ UDP 广播 + ws_video(82)

同左

固件依据：A1S blob `/main/app_wifi.c` 字符串 `enable SoftAP set_mode APSTA`、 `esp_wifi_set_mode(WIFI_MODE_APSTA)` + `esp_wifi_set_config(WIFI_IF_AP, &ap_config)`； 另有「SoftAP disabled by NVS, start in STA」——SoftAP 可用 `ap disable` 关掉（默认开）。

---

## 2. 模式 A：机器作为客户端连 WiFi

### 2.1 三条配网途径

途径

入口

适用

**蓝牙配网 `ble_provision`（生产标准做法）**

测试流程动作，全自动

产线批量（id=13 第 46 项）；协议与踩坑见 [BLUFI.md](BLUFI.md)

指令直连

`execute wifi_connect`（串口/TCP 均可发）/ 手动控制页

调试、单人单机

开机自动重连

无需操作（NVS 已存凭据）

已配过网的机器上电即连

### 2.2 配网后的状态确认（三种手段）

1.  **`diagnose` 的 `rssi`**：未连上热点时固件报 `0`，连上报负值——流程里用 `wait_for diagnose rssi < 0` 做机器侧独立复核（id=13 第 46 项的断言链）；
2.  **UDP 3333 广播**（见 §3.3）：STA 连上后广播里的 IP 字段变成热点分配的地址（STA 网段广播）；
3.  **BluFi 状态 TLV**：配网会话内 GET_WIFI_STATUS 应答解出 BSSID/SSID/IP（见 BLUFI.md §5）。

### 2.3 断开与重测

-   `execute wifi_disconnect`（固件 `wlan -d disconnect -e`）：**重复执行安全**（未连接也回 「WiFi Disconnected!」）；已连接状态下发 BluFi 连接请求会被固件拒绝报 FAIL——所以 配网前先断开是标准前置（BLUFI.md 坑 8）。
-   凭据保存在机器 NVS：断开只断当前连接，不清凭据；开机自动重连上次的热点。

---

## 3. 模式 B：机器作为 SoftAP 被电脑连接

### 3.1 热点参数

参数

值

说明

热点名（SSID）

`wifi.machine_name`（机器命名项写入，产线即 `Makera-A1SATC-xxxxxx`）

未配置回退 `Makera_XX_%02X%02X`（MAC 两字节）；改名后**热点名可免断电 `ap disable`→`ap enable` 立即刷新（`softap_refresh`），断电重启同样加载新名（见 §7 第 5 条）**

机器 IP

`192.168.4.1`（ESP32 AP 默认）

AP 网段广播地址 `192.168.4.255` 写死在固件（blob 实证）

频段/信道

2.4GHz；`ap channel <1-14>` 可改（**保存后重启生效**）

STA 连上外部热点时固件跟随切换信道——实测 SoftAP ch1、热点 ch3 也能连

加密/密码

`ap password` / `ap enable

disable` 可配

> `ap` 指令族（`ap ssid/password/channel/enable/disable`）经控制台下发，见 BLUFI.md §5。

### 3.2 电脑连接流程（员工操作）

1.  电脑 WiFi 列表找到机器热点（名字 = 机器命名后的名字）并连接（2.4GHz；电脑不能只留 5GHz 网卡）；
2.  连上后电脑在该网段拿到 `192.168.4.x`，机器在 `192.168.4.1`；
3.  通讯入口：TCP `192.168.4.1:2222`（控制台，见 §3.4）；地址不确定时听 UDP 广播（§3.3）。

### 3.3 发现机器：UDP 广播（规约 §3.6）

机器**每秒**广播一份，格式 `名称,IP,TCP端口,busy[,运行状态]`（第 5 段是新一代固件加的运行状态）：

-   **STA 已连上**：向 STA 网段的广播地址发一份（IP = 热点分配的机器地址）；
-   **始终**：向自身 AP 网段广播地址（`192.168.4.255`）发一份（IP = `192.168.4.1`）—— 1.0.9 源码 `WifiProvider.cpp` 两条 `Send_Udp_Data` 实证；A1S blob 有独立 `udp_broadcast` 任务， 广播串 `%s,%s,%d,%d,%s` 与 `192.168.4.255` 字面量；
-   **`busy` = 已有 TCP 客户端连接（>0 为 1）**——手动控制页占着连接时会广播 busy=1；
-   监听端口 `3333`（`wifi.udp_send_port`；上位机 `discover_carvera_devices` 绑 0.0.0.0:3333 收包， 按名称去重返回）。注意 STA 断开后 STA 网段那份广播消失，AP 网段那份仍在。

### 3.4 TCP 控制台（端口 2222）

-   指令/应答与串口、USB 是**同一套 0x8668 帧协议**（`?` 状态、`diagnose`、G/M 代码、wlan、 文件传输 0xB0~B6…）；控制台**多路并出**（串口/USB/TCP 同时在线各自收应答）；
-   **空闲 10 秒设备端自动断开**（`wifi.tcp_timeout_s` 默认 10）——上位机驱动 `_CarveraTcpIO` 在空闲 8 秒后发送前自动重连、发送失败重连一次再试，流程无感；
-   **多客户端有上限**（占满后新连接收到「The maximum number of client connections has been reached. Please close other client first.」）——手动控制页的连接记得断开，别占着坑；
-   文件传输单帧长度 WiFi 是 **8192**（串口/USB 128）——驱动按传输层自动选（`file_frame_size`）；
-   CRC16 变体沿用通讯项配置（现场核对为 xmodem）。

### 3.5 同网段的其它服务

-   摄像头实时流 `ws://机器IP:82/ws_video`（流程 `camera_view` 弹窗、手动控制页画面）—— 电脑连机器热点后 `camera_view` 直连该地址拉流（流程 49 项即如此）。

---

## 4. 测试流程编排（id=13「Makera A1S 功能初测」v29 第 45~48 项实录）

这一段完成「命名 → 配网 → 机器扫描测试热点 → 切 WiFi 通讯」的完整衔接，49 项起全部走 WiFi 通讯：

项

名称

动作要点

45

机器命名

人工确认改名（ATC 机型 `Makera-A1SATC-${machine_code6}`、快换 `Makera-A1SQTC-…`）→ `config_get wifi.machine_name` 存 **`cfg_name`** → 断言含 `Makera-A1S` 与机器编号后 6 位

46

蓝牙配网

`wifi_disconnect`（清自动重连）→ `config_get` 核对广播名 → `ble_provision MakerA_Test/12345678`（`device_name=${bt_name}` 防误连）→ 断言 `sta_conn==0` + `diagnose rssi<0`（协议细节见 BLUFI.md）

47

机器 WiFi 扫描与信号强度

`wifi_ap_info ssid=MakerA_Test`（**机器自己的 `wlan -e`** 扫描周边热点并按名字找产线测试热点，v29 起；扫描不需要密码——密码只在 46 项配网时用）→ 打印热点名称/扫描结果/信号强度 → 断言 **`found` 为真** + **RSSI ∈ [-70, -20] dBm**（固件扫描行输出的就是 dBm）；找不到时 message 带机器扫到的热点名单。本项不引用 `${cfg_name}`，单步调试可直接跑。v28 曾用电脑侧 `host_wifi_ap_info` 扫机器自己的热点，2026-12-22 按用户要求改为机器自己扫测试热点

48

电脑连接机器 WiFi（切换 WiFi 通讯）

input 弹窗「请将电脑 WiFi 连接到机器热点：`${cfg_name}`，已连接成功？」（是/否）→ **`switch_transport {transport:"tcp", match_name:"${cfg_name}"}`** → 断言返回 `transport == "tcp"`。2026-12-27 起可用 **`host_wifi_connect {ssid: "${cfg_name}"}`** 把前半段「员工手动点热点」也自动化（成功后紧接 `switch_transport`，把 input 弹窗拿掉），见 §4.3

49~56

摄像头、标定、LED、重置出厂、收尾

与机器的通讯已全部经 WiFi TCP（同一条 run 级连接，自动重连兜底）

流程结束（56 项）后把电脑切回工厂网：Hub 同步/在线更新的积压自动续传（见 §7.3）。

### 4.1 `switch_transport` 切换细节（通讯过程）

执行顺序（`protocols.py _switch_transport`）：

1.  **仿真放行**：当前传输层是 simulator 时只记录参数返回成功（仿真环境没有真实网络， 流程要能走完后续项；真机串口/USB 才真正切）；
2.  **地址解析**（host 参数 > match_name 广播匹配 > 通讯项配置地址）：
    -   `host` 参数显式填了 IP（支持 `${变量}`）→ 直接用；
    -   否则听 UDP 3333 广播 ≤5 秒；**`match_name` 填了机器名（流程里 = `${cfg_name}`）时按广播名 精确匹配**——匹配到唯一一台用它的 IP/端口；**匹配不到绝不连广播里的其它设备**， 退回通讯项配置的 `host`（电脑连着机器热点时即 `192.168.4.1`，仍正确）；
    -   没填 `match_name` 且广播到多台 → 直接报错要求明确 host（**不猜**——防切到别家机器）；
3.  **切换**：关旧链路（串口/USB 句柄释放）→ 按新配置重建 TCP（建连超时封顶 10 秒， 不吃通讯项可能配到 800 秒的应答预算）→ 发 `?` 状态探测验证；
4.  **失败即报错**：连不上/无应答报「已连到 WiFi x.x.x.x:2222 但设备无应答…请确认电脑已连上 机器热点」，测试项失败走 retry_ask 重测；
5.  切换只改**本次运行的协议对象配置**，不落库、不影响通讯配置页与其它运行。

### 4.2 `host_wifi_ap_info` / `wifi_ap_info` 细节

**机器扫不到自己的热点（2026-12-22 真机实测，推翻了早先「AP+STA 同射频能看到自己」的假设）**： 机器 `Makera-A1SATC-0100017` 自己 `wlan -e` 扫到 17 个热点里没有它自己，同一时刻电脑的 WiFi 列表里能扫到它。 原因在固件：扫描函数就是 `esp_wifi_scan_start` → `esp_wifi_scan_get_ap_records` 原样输出（A1S blob 字符串 `Failed to get AP records`、`%s,%d,%d,%d`）， ESP32 的 STA 收不到自己 SoftAP 发的 beacon；旧 1.0.9 `WifiProvider.cpp` 同理（M8266 STA 扫描结果直出）。 所以断言机器热点信号强度只能**电脑侧扫**：

-   `host_wifi_ap_info`（`protocols.py _host_wifi_ap_info` + `hostwifi.py`）：走 Windows Native WiFi API（wlanapi，ctypes，无第三方依赖）—— 触发一次扫描并轮询到扫到该热点或超时（Windows 只在扫描后才填 BSS 列表，不触发扫描缓存里往往只有当前连着的那一个）， 按 `ssid` 精确匹配（支持 `${变量}`），同名多条取信号最强的；
-   返回 `{ssid, found, rssi, rssi_estimated, signal_pct, bssid, channel, band, auth, scan_count, message}`， **`rssi` 是网卡给的真实 dBm**（网卡没给时按信号百分比折算并标 `rssi_estimated=true`），**找不到不抛错** （`found=False`，message 带电脑扫到的前 10 个热点名——现场一眼看出是「没扫到」还是「信号弱」）； 电脑没有无线网卡 / WLAN 服务没跑 / 非 Windows → 报「电脑侧 WiFi 扫描失败：…」测试项失败；
-   `wifi_ap_info`（`_wifi_ap_info`）是**设备侧**扫描：发 `wlan -e` 收集热点行按名字找，适合断言「机器能扫到工厂热点 `MakerA_Test` 及其信号」——**id=13 的 47 项（v29 起）就是这么用**：扫的是普通热点，机器扫得到，测的是机器 WiFi 模块/天线的接收能力； 固件在列表最前面先回一行扫描状态（「正在扫描WiFi网…」，按 SSID 长度截断），不算热点；
-   RSSI 断言阈值 `[-70, -20]` 是流程护栏值（越接近 0 越强；-70 以下 WiFi 通讯明显不稳）， 可在流程编辑器按现场调整。

### 4.3 `host_wifi_connect` 电脑自动连机器热点（2026-12-27 新增）

把「员工在电脑 WiFi 列表里点机器热点」自动化：`execute {operation:"host_wifi_connect", params:{ssid:"${cfg_name}", timeout_ms:20000}}`（`protocols.py _host_wifi_connect` + `hostwifi.py connect_hotspot`）。

1.  **参数**：`ssid`（必填，支持 `${变量}`；空卡机器用 `ap get` 读出的 `Makera_XX_XXXX` 或 `${cfg_name}`）、`password`（留空=机器默认的开放热点；设了 AP 密码才填 WPA2 密码 8~63 位）、`timeout_ms`（默认 20000，含写配置、建连与等 DHCP）、`ip_prefix`（本机要拿到的网段前缀，默认 `192.168.4.`）、`interface`（可选，netsh 的无线网卡接口名，如 `WLAN`；单网卡不用填）；
2.  **步骤**：已经是目标热点且有 `192.168.4.x` 地址 → 直接返回（`already=true`，不重写配置）；否则生成 WLAN 配置文件 XML（开放网络 `open/none` 或 `WPA2PSK/AES`，SSID 写 `<hex>`+`<name>`）→ 临时目录里以相对文件名 `netsh wlan add profile filename=… user=current` 写入（同名覆盖；文件名/输出路径带空格也不会拆坏）→ `netsh wlan connect name=<配置> ssid=<热点>`（未连上每 3 秒重发）→ 每 0.5 秒轮询：WlanQueryInterface（opcode 7，`WLAN_CONNECTION_ATTRIBUTES`）看当前连接是否为目标 SSID，再 `ipconfig` 解析本机 IPv4 是否拿到 `ip_prefix` 网段地址；
3.  **返回** `{connected: true, already, ssid, ip, profile, interface, signal_quality, bssid, elapsed_ms, message}`；**失败抛 ProtocolError**「电脑连接 WiFi 热点失败：…」，超时文案带最后连接状态、本机 IPv4 列表、当前可见热点（不含目标时会提示）与最近一次 netsh 报错——测试项失败走 retry_ask；
4.  **纯电脑侧操作、不依赖设备链路**（与 `ble_scan` 一样在协议 `connect` 之前分发），在 USB/串口链路下调用即可；连上后照旧 `switch_transport {transport:"tcp", host:"192.168.4.1", tcp_port:2222}`（或 `match_name`）；
5.  **只支持 Windows**（wlanapi + netsh + ipconfig，无第三方依赖，控制台调用隐藏窗口）；非 Windows / 没有无线网卡报「电脑连接 WiFi 热点失败：…」；
6.  **仿真传输**下不切真实 WiFi：按仿真器当前 `ap_enabled` / `active_ap_ssid` 校验，名称不符或 AP 关闭直接报错（与 `host_wifi_ap_info` 同语义），匹配返回 `connected=true`、`ip=192.168.4.2`；
7.  **实测（2026-12-27）**：0.0.14.0.0.9 / 0.0.14.0.0.10 真机，`host_wifi_connect` 从工厂 WiFi 切到机器热点并拿到 `192.168.4.x` 约 1.6~2.3 s（含 DHCP）。
8.  **热点名怎么拿**：控制台 `ap get` 真机回 `AP enable=<0|1> ssid=<名> password=<密码或 NULL> channel=<1-11>`（流程用 `execute {operation:"raw", params:{command:"ap get"}}`，正则取 `ssid[=:\s]+(\S+)`）；空卡/无 config.txt 的机器名是 `Makera_XX_%02X%02X`（STA MAC 第 5、6 字节，如 MAC `…:a6:4c` → `Makera_XX_A64C`；电脑扫描列表里该热点的 BSSID 末字节 = MAC 末字节 + 1）。同名机器（多台都叫 TF 模板默认名 `Makera_A1SATC_01001`）没法靠名字区分，USB 直连的那台用 `ap get` 认。
9.  **速度实测（2026-12-27，同一台 0.0.14.0.0.9、同一 3.97 MB / 486 帧文件，8192 字节停等帧）**：机器热点 TCP `192.168.4.1` 与工厂局域网 TCP 都是约 **50 s（≈77 KB/s、103 ms/帧）**；USB 约 31 s（≈128 KB/s、64 ms/帧，12-25 0.0.13 日志）。TCP `?` 往返 ~80 ms（含发送前 20 ms 清滞留帧）比 USB 慢。**大文件上传走 USB 更快**（升级包走 USB），WiFi 只用于切过去后的测试项（摄像头、标定等小指令）。

---

## 5. 上位机驱动操作参考（execute 操作）

操作

参数

返回

用途

`wifi_scan`

`timeout_ms`

热点数组 `[{ssid, auth, rssi, connected, raw}]`

机器周边热点扫描

`wifi_ap_info`

`ssid`、`timeout_ms`

`{ssid, found, rssi, auth, connected, scan_count, message}`

设备侧扫描找指定热点（扫不到机器自己的热点，见 §4.2）；找别的热点用它，如产线测试热点 `MakerA_Test`（id=13 的 47 项）

`host_wifi_ap_info`

`ssid`、`timeout_ms`

`{ssid, found, rssi, rssi_estimated, signal_pct, bssid, channel, band, auth, scan_count, message}`

电脑侧扫描找机器自身热点并断言信号强度（§4.2；id=13 v28 的 47 项用过，v29 起改回设备侧扫 `MakerA_Test`）

`host_wifi_connect`

`ssid`（必填）、`password`（留空=开放热点）、`timeout_ms`（默认 20000）、`ip_prefix`（默认 `192.168.4.`）、`interface`（可选）

`{connected, already, ssid, ip, profile, interface, signal_quality, bssid, elapsed_ms, message}`

电脑自动连机器热点（生成 WLAN profile → `netsh wlan connect` → 轮询到连上目标热点且本机拿到 `192.168.4.x` 地址才返回），把人工点 WiFi 自动化；失败抛「电脑连接 WiFi 热点失败：…」（§4.3）

`wifi_connect`

`ssid`、`password`

`{message, ip}`

机器直连热点（调试用，产线走 ble_provision）

`wifi_disconnect`

`timeout_ms`

文本

断开 STA（配网前清自动重连；重复执行安全）

`discover`

`timeout_ms`、`udp_port`

设备数组 `[{name, ip, port, busy, state}]`

听 UDP 广播发现局域网机器

`switch_transport`

`transport`(=tcp)、`match_name`、`host`、`tcp_port`、`timeout_ms`

`{message, transport, host, port, state}`

测试中段切换上位机链路到 WiFi（见 §4.1；连机器热点时建议显式 `host: "192.168.4.1"`、`tcp_port: 2222`，绕开 UDP 3333 占用与 STA/AP 双 IP 广播同名覆盖）

`softap_refresh`

`timeout_ms`（默认 8000）、`settle_ms`（默认 600）

`{ok, ssid, disable_reply, enable_reply, message}`

USB/串口下依次发 `ap disable` / `ap enable`，**免断电**按当前 `wifi.machine_name` 重配 SoftAP（当前走 TCP 时拒绝执行防自断链路）

`ble_scan`

`device_name`、`timeout_ms`（默认 15000）、`scan_window_ms`（默认 5000）

`{found, target, device_name, address, rssi, nearby_names, message}`

电脑蓝牙轮询扫目标广播名（纯电脑侧、不依赖串口已重连）；找不到不抛错，`nearby_names` 列出附近 Makera 蓝牙名便于识别「还是旧名」

蓝牙配网走独立动作 `ble_provision`（不占通讯项），见 [BLUFI.md](BLUFI.md)。建议先用 `ble_scan` 确认目标广播名在线并拿 `address`，再传 `device_address` 直连（跳过配网内部二次扫描、防止误连同名邻近机器）。

### 5.1 内置仿真器行为（仿真验证用）

-   `wlan -e` 扫描结果**不含机器自身热点**，且列表首行是固件的扫描状态行（残缺 UTF-8）——与真机一致（机器扫不到自己的热点，§4.2）；
-   `host_wifi_ap_info` 在仿真传输下没有真实网卡：按仿真器当前热点名 `active_ap_ssid` 与 `ap_enabled` 状态模拟「电脑扫到了机器热点」（`config-set` 只改 `config_store` 不改 `active_ap_ssid`，需 `softap_refresh`/`ap enable` 后热点名才刷新），信号取 `self_ap_rssi` 配置（默认 -42），`wifi_list` 里的热点同样能被「电脑」扫到；
-   `ble_scan` 在仿真传输下不扫真蓝牙：默认广播名取 `MK_<当前 wifi.machine_name>`；通讯配置显式预置 `ble_broadcast_name` 时可模拟「改名后未断电重启、蓝牙仍是旧广播名」的场景；
-   通讯项配置可带 `config_store` 预置 Config 参数（如把机器名种成命名后的值，模拟 45 项人工改名）；
-   `switch_transport` 在仿真传输下只记录参数返回 `transport=tcp`（不切真实链路），流程可走完后续项。
-   `host_wifi_connect` 在仿真传输下不切真实 WiFi：按仿真器当前 `ap_enabled` / `active_ap_ssid` 校验（`config-set` 改名后、`softap_refresh` 前仍按旧名匹配，与真机一致），名称相符返回 `connected=true, simulated=true, ip=192.168.4.2`，名称不符 / AP 关闭直接报错；
-   仿真器 `ap get` 应答与固件原文一致：`AP enable=<0|1> ssid=<名> password=<密码或 NULL> channel=<信道>`（通讯配置可预置 `ap_password` / `ap_channel`，默认空 / 1；未设密码打印 `NULL`），改配置后同样要 `softap_refresh` 才刷新热点名。

---

## 6. 通讯配置（通讯项）要不要改？

**为「测试中段切 WiFi」不需要改任何通讯配置**——切换参数在流程动作里，`host/tcp_port` 的 默认值（`192.168.4.1:2222`）与机器 AP 默认一致。通讯项 `carvera` 的相关字段：

字段

默认

说明

`transport`

simulator / serial / usb

前段链路；真机产线选 `serial`（COM 口）或 `usb`（WinUSB 303A:4002）。流程 48 项运行时切到 tcp，通讯项本身不用动

`host` / `tcp_port`

`192.168.4.1` / `2222`

机器 AP 地址；**只有站点改过机器 AP 网段/端口**（`ap` 指令族）才需要改

`timeout_ms`

现场 800000

**指令应答预算**（长指令如 M490 需要）；不是建连超时——TCP 建连固定封顶 10 秒

`crc16_variant`

xmodem

帧校验变体，真机已核对

`file_frame_size`

0=按传输层自动

WiFi 8192 / 串口 128

---

## 7. 注意事项与坑

1.  **USB → WiFi 切换不断联（机器侧）**：控制台多路并出、命令应答式、切换发生在动作边界 （上一条已应答，无在途指令），关串口/USB 不重启机器、不掉状态——已由固件源码与 blob 双重核实。上位机侧切换失败是显式报错（状态探测兜底），不会「假成功」。
2.  **TCP 空闲 10 秒设备自动断开**：驱动空闲 8 秒后发送前自动重连。长 sleep 后第一条指令 多一次重连耗时（毫秒级），流程无感；看到「TCP 重新连接」日志属正常。
3.  **连机器热点期间电脑没有互联网**：该网卡不在工厂网——终端到 Hub 的同步、在线更新、 MES 上传在 48~56 项期间暂停，测完切回工厂网后积压自动续传。需要持续 Hub 看板的工位， 可用第二张网卡/热点分流。
4.  **多机同场的广播混串**：电脑同时连工厂网 + 机器热点时，UDP 广播里会混进别家机器—— `switch_transport` **务必带 `match_name`**（流程已带 `${cfg_name}`）；匹配不到退回配置地址 绝不乱连，多台且无 match_name 直接报错。
5.  **改名后：蓝牙名必须整机重启才生效；AP 热点名可免断电刷新（v0.0.13.0.0.9 ESP32 反汇编核实）**：Studio 改名发 `config-set sd wifi.machine_name <名>`，其 `config-set` 处理函数（`0x4202177c`）只更新配置源并回 `sd: ... has been set to ...`，**不做任何 WiFi/BLE 重载或重启调用**（Studio 弹窗的 Restart 提示虽是通用参数页固定文案，但对蓝牙广播名这条确实适用）：
    - **蓝牙广播名（`MK_` + `wifi.machine_name`）**：名字构造函数 `0x4201e3a4`（读 `config.txt` 的 `wifi.machine_name`、截断 23 字节、拼 `MK_` 前缀，未配置回退 `MK_Makera_XX_%02X%02X`）全固件只在 BluFi GAP 回调的 `BLUFI init finish` 分支（`0x4201e7a7`）调用一次来设广播名——**不是改完立马就能搜到新名**，只在开机初始化锁定一次，必须重启 ESP32。产线操作即**整机断电 5 秒重上电**（LPC 软复位 `NVIC_SystemReset()` 只复位 LPC；USB 发 `reset` 被 ESP32 路由器转给 OTA 升级任务 `0x42022a3c`，也不是干净的 ESP32 重初始化）。
    - **机器 AP 热点名**：SoftAP 默认 SSID 构造函数 `0x4201a014` 优先读 `wifi.machine_name`，原本也只在 `app_wifi_initialise`（`0x42011270`，仅 `app_main` 调用一次）写入 AP 配置；但 ESP32 路由自带 `ap disable` / `ap enable`（`0x4201a4a8`）命令，重新 enable 时（`0x4201a438`→`0x4201a014`→`0x42010fb8`）会立即用当前 `wifi.machine_name` 拼 SSID 并调 `esp_wifi_set_mode(APSTA)` / `esp_wifi_set_config(AP)`，回 `AP disabled` / `AP enabled`——**不用断电就能搜到新热点名**（开关瞬间旧热点上的客户端会断开，所以要在 USB/串口下执行，对应操作 `softap_refresh`）。`ap ssid <名>` **不是存 NVS**（2026-12-27 反汇编更正）：它调用与 `config-set sd` 同一个 config.txt 写入函数，键就是 `wifi.machine_name`（0.0.13：`0x4201a67d`→`0x42021a00`→`0x4202098c`；0.0.14 同构 `0x4201a7f5`→`0x42021b78`→`0x42020b04`），成功回 `AP ssid saved, apply on reboot`（要重启是因为蓝牙名只在开机锁定），失败回 `Failed to save AP ssid`。NVS 的 `softap` 命名空间只存 AP 信道 / 密码 / 开关（`ap channel` / `ap password` / `ap enable` / `ap disable`），**不存机器名**。
    - **流程落点（17 v7 / 13 v47 / 16 v10 / 14 v43）**：命名项先 `softap_refresh` 免断电刷新热点，再弹窗要求整机断电重上电，随后用 `ble_scan`（最长 60s）**真实蓝牙扫描验证 `MK_<新名>` 已出现**（员工没断电只点继续会失败，不再靠 `config_get`/`state=Idle` 假通过）；蓝牙配网项先 `wifi_disconnect` 后用 `ble_scan` 确认目标在线并拿 MAC，再 `ble_provision` 传 `device_address` 按 MAC 直连；WiFi 连接项确认后用 `host_wifi_ap_info` 验证电脑网卡能扫到新 SSID，再 `switch_transport` 直连 `192.168.4.1:2222`。
6.  **RSSI 阈值**：47 项护栏 `-70 ~ -20 dBm`（机器 `wlan -e` 扫描行里的 dBm）；-70 以下通讯明显不稳，真机报「信号强度超出」 先确认测试热点 `MakerA_Test` 开着、离机器不远，再检查机器 WiFi 天线，最后才考虑调阈值。
7.  **TCP 客户端占满**：机器 TCP 有客户端数上限；手动控制页/浏览器工具的残留连接会让 新连接被拒（广播 busy=1 是信号）。切换失败报「maximum number of client connections」时 先断开多余客户端。
8.  **扫描结果不含自身热点**：机器的 `wifi_scan`/`wlan -e` **扫不到机器自己的 SoftAP**（真机实测，§4.2；固件只输出 ESP32 扫描记录，STA 收不到自己的 beacon）——早先文档/仿真器写的「能看到自己」是错的，已纠正。断言机器热点信号一律用 `host_wifi_ap_info`（电脑侧扫描）；`wifi_ap_info` 只用来找别的热点（如产线测试热点 `MakerA_Test`，id=13 的 47 项）。
9.  **热点频段**：机器 2.4GHz——工厂热点必须 2.4G（5GHz-only 连不上）；WPA3-only 需为 WPA2/WPA3 过渡模式（实测过渡可用）；STA 连上热点后信道会跟随切换，SoftAP 与热点异信道 不影响电脑连机器热点（实测）。
10.  **`wlan` 指令的结束帧**：`wlan` 只有带 `-e`（`wlan -e` / `wlan <ssid> <pwd> -e` / `wlan -d disconnect -e`）才回 0x84 结束帧，裸发会等到超时——流程一律用结构化操作 （驱动已带 `-e`）。
11.  **驱动版本**：`wifi_ap_info` / `switch_transport` 是 2026-12-21/22 新增操作、`host_wifi_ap_info` 是 2026-12-22 新增、`ble_scan` / `softap_refresh` 是 2026-12-23 新增、`host_wifi_connect` 是 2026-12-27 新增——**上位机服务实例必须重启**才会认识（老进程跑新流程会把操作名当未知指令）。
12.  **电脑侧扫描的前提**：工位电脑要有无线网卡且 WLAN AutoConfig 服务在跑（连机器热点本来就需要）；扫描时电脑连着工厂热点不受影响（网卡短暂离信道）。网卡报的中心频率有偏差，信道号取自信标里的主信道字段。
13.  **仿真验证搭法**：拷用户库 → 通讯项 `wifi_list` 里要有 `MakerA_Test`（仿真器默认名单没有，47 项会按「没有找到测试热点」失败）、`config_store` 种机器名 → 假 `provision_wifi` 替身 → retry_ask 自动答「继续」。物理按键类项在仿真必然失败， 判定看 45~57 项。
14.  **单步调试只跑某一项时前序变量不存在**：47 项（v29 起）用字面量 `MakerA_Test`，单步可直接跑；仍引用前序变量的项（如 48 项的 `${cfg_name}`，45 项写入）单步时占位符会渲染成 null，设备操作明确报「缺少参数：ssid（取到的是 null：引用的变量未定义）」，不再拿 "None" 当热点名去扫——要单测这类项，把参数临时写成字面量，或在流程初始变量里种上该变量。
15.  **机器没有 TF 卡内容（无卡，或空卡上没有 config.txt）时的 WiFi 行为（2026-12-27 按 0.0.13 / 0.0.14 镜像反汇编核实，两版一致）**：
    - **设 AP 能**：`app_main` 里 SD 挂载结果只影响日志，`app_wifi_initialise`（0.0.13 `0x42011270`）与 BluFi 初始化照常执行。SoftAP 照常起，热点名读不到 `wifi.machine_name` 时回退 `Makera_XX_%02X%02X`（MAC 末两字节），蓝牙广播名回退 `MK_Makera_XX_%02X%02X`，UDP 发现广播名 = 热点名（同一个 `wifi_config.ap.ssid` 缓冲区）；AP 密码 / 信道 / 开关取自 NVS。
    - **连 WiFi 能**：`wlan <ssid> <pwd>` 与蓝牙配网都走 `esp_wifi_set_config(STA)`，凭据由 ESP-IDF 存在 flash NVS（命名空间 `nvs.net80211`），开机由 `app_wifi_initialise` 回读并自动重连，与卡无关。
    - **写机器名不能**：`config-set sd wifi.machine_name <名>` 与 `ap ssid <名>` 都写 `/sd/config.txt`，写入函数（0.0.13 `0x4202098c` / 0.0.14 `0x42020b04`）开头先 `fopen("/sd/config.txt","r")`，卡不在或卡上没有 config.txt 直接返回失败，**没有 NVS 回退**。前者控制台回 `sd: wifi.machine_name not enough space to overwrite existing key/value`（文案有误导性，其实是文件打不开；上位机 `config_set` 报「设备返回错误」），后者回 `Failed to save AP ssid`。`config_get` 此时干净地回 `sd: wifi.machine_name is not in config`（上位机报「Config 参数不存在」）。空卡要命名，必须先让卡上有 config.txt（TF 整包上传，或单文件上传 `/sd/config.txt`）——固件没有任何路径会在空卡上凭空创建它（`config-restore` 要求 config.default 已存在）。
16.  **拿机器当前热点名（含 MAC 默认名）/ `ap get` 原文（2026-12-27 真机 0.0.14.0.0.9 与 0.0.14.0.0.10 实测）**：控制台 `ap get` 回 `AP enable=<0|1> ssid=<名> password=<密码或 NULL> channel=<1-11>`（空卡那台实测 `AP enable=1 ssid=Makera_XX_A64C password=NULL channel=1`，BSSID `38:44:be:c1:a6:4d`，STA MAC `…:a6:4c`）；流程用 `execute {operation:"raw", params:{command:"ap get"}}`，正则 `ssid[=:\s]+(\S+)`。空卡 / 无 config.txt 时热点名是 `Makera_XX_%02X%02X`（STA MAC 第 5、6 字节），电脑扫描的同名热点 BSSID 末字节 = MAC 末字节 + 1。多台插同版本 TF 卡的机器会用同一个默认机器名（模板 config.txt 的 `Makera_A1SATC_01001`），按名字分不出机器——USB 直连的那台用 `ap get` 认。
17.  **上传速度实测（2026-12-27）**：同一 3.97 MB / 486 帧文件（8192 字节停等帧，`upload_file` 固定帧长），0.0.14.0.0.9 机器 **WiFi（机器热点 192.168.4.1 与工厂局域网 TCP 完全一致）≈50 s（≈77 KB/s、103 ms/帧）**，USB ≈31 s（≈128 KB/s、64 ms/帧，12-25 0.0.13 日志）；TCP `?` 往返 ~80 ms（含每次发送前 20 ms 清滞留帧）比 USB 慢。瓶颈在 TCP 路径每帧往返而非 SoftAP 信号（两台路径同速），**升级包/大文件走 USB 更快**，WiFi 只用于切过去后的摄像头、标定等小指令项；`host_wifi_connect` 切热点约 1.6~2.3 s。

---

## 8. 故障排查表

现象

原因

处理

47 项报「机器扫描周边 WiFi 时没有找到测试热点「MakerA_Test」」

测试热点没开 / 热点离机器太远 / 机器 WiFi 天线没接好或模块异常

确认 `MakerA_Test` 开启且在覆盖范围内后重测；message 里有机器扫到的热点名单可对照——一个热点都没有时查机器 WiFi 模块与天线

某项报「缺少参数：ssid（取到的是 null：引用的变量未定义）」

单步调试只跑了该项，它引用的前序变量（如 48 项的 `${cfg_name}`，45 项写入）不存在（47 项 v29 起用字面量，已不会出现）

把参数临时写成字面量，或在流程初始变量里种上该变量（§7 第 14 条）

用 `host_wifi_ap_info` 的测试项报「电脑侧 WiFi 扫描失败：…」

电脑没有无线网卡 / 被禁用或飞行模式 / WLAN AutoConfig 服务没跑 / 返回数据布局认不出

启用网卡与服务后重测；报「布局没见过」时把系统版本反馈给维护人员

47 项报「信号强度超出 -70~-20 dBm」

测试热点离机器太远 / 遮挡 / 机器 WiFi 天线异常

确认测试热点位置后检查机器 WiFi 天线再重测；现场确认后再调阈值

48 项报「已连到 WiFi x.x.x.x 但设备无应答」

电脑没连上机器热点 / IP 不对 / TCP 客户端占满

确认电脑已连热点；核对 `host`；断开多余客户端（手动页）

48 项报「当前网络里发现多台设备」

电脑同时在工厂网与机器热点，广播混串且未填 `match_name`

流程带上 `match_name`（id=13 已带）或 `host` 填明确 IP

48 项报「广播里没有名为 X 的设备」并退回配置地址

热点名未刷新（改名滞后）或电脑没连机器热点

连旧名热点即可（退回地址仍正确）；确认 `wifi.machine_name`

切换后第一條指令偶发慢/日志见「TCP 重新连接」

空闲 10 秒设备自动断开后的自动重连

正常现象，无需处理

49 项摄像头弹窗「unavailable」

电脑不在机器热点/同网段，取不到 IP

连上机器热点后重测；或通讯项 `host` 填机器 IP

测试期间 Hub 看板数据不更新

电脑连机器热点期间无互联网

属预期；测完切回工厂网自动续传

TCP 连接被拒「maximum number of client connections」

客户端占满（残留连接）

断开手动页/工具的连接后重测

蓝牙配网相关报错

——

见 [BLUFI.md](BLUFI.md) §4 排查表

---

## 9. 证据与代码索引

**固件证据**

-   CarveraFirmware 1.0.9（`D:downloadfeishudownloadCarveraFirmware-master`） `src/modules/utils/wifi/WifiProvider.cpp`：`tcp_port` 默认 2222、`udp_send_port` 3333、 `udp_recv_port` 4444、`tcp_timeout_s` 默认 10、`machine_name` 默认 CARVERA（112116 行）；每秒向 STA 网段（status==5 时）与 AP 网段各广播一份 `机器名,IP,端口,busy`（389427 行）；控制台 `streams->append_stream(this)` 多路并出（137~138 行）。
-   A1S v0.0.13 ESP32 镜像 `src/data/firmware/blobs/692ab4ff….bin`（字符串偏移）： `192.168.4.255`@162652、`set_mode APSTA`/`esp_wifi_set_config AP`@161250~161300、 广播串 `%s,%s,%d,%d,%s`@159780、TCP 客户端上限提示@160862、`BLE broadcast name from config (wifi.machine_name)`@181632、SoftAP 默认名 `Makera_XX_%02X%02X`@161173； 扫描函数（`Failed to start WiFi scan` / `Failed to get AP count` / `Failed to get AP records` / `Ignoring duplicate SSID '%s'` / 输出格式 `%s,%d,%d,%d`@163296 附近）只输出 `esp_wifi_scan_get_ap_records` 的结果、不补自身热点——真机实测机器扫不到自己（§4.2）。
-   真机实测（2026-12-22，`Makera-A1SATC-0100017`）：机器 `wlan -e` 17 个热点无自身；电脑侧 wlanapi 扫描 3 次都在 3 秒内找到自身热点（-41/-39/-42 dBm、信号 93%、信道 9、2.4G、开放）。

**上位机实现**

-   ESP32-S3 v0.0.13.0.0.9 反汇编（`xtensa-esp32s3-elf-objdump`，应用镜像文件偏移 `0x20000` 起）：`config-set` 回调 `0x4202177c` 无重载/重启调用；蓝牙名构造 `0x4201e3a4` 仅在 `0x4201e7a7`（`BLUFI init finish`）调用设名；SoftAP 默认 SSID `0x4201a014`（优先 `wifi.machine_name`）；`ap` 命令处理 `0x4201a4a8`（`disable` 分支 `0x4201a7f1`/`0x4201a1d0(0)`/`0x4201a490` 回 `AP disabled`，`enable` 分支 `0x4201a7a2`/`0x4201a438` 重读 `wifi.machine_name` 设 APSTA+AP config 回 `AP enabled`）；`reset` 命令 `0x42028852`→`0x42022a3c` 走 OTA 任务；NVS `wifi.machine_name` / `config.txt` 读取走 `config_get`（`0x42021a40`）。
-   `src/testsystem/protocols.py`：`_ble_scan`（电脑蓝牙轮询扫描）、`_softap_refresh`（`ap disable`/`ap enable` 多帧兼容收取）、`_host_wifi_ap_info` / `_simulated_host_wifi` / `_host_wifi_result`（电脑侧扫描 + 仿真分支）、`_wifi_ap_info`（设备侧扫描，过滤固件状态行）、`_switch_transport`（地址解析顺序、 match_name 精确匹配、状态探测）、`_CarveraTcpIO`（空闲重连 `IDLE_RECONNECT_S=8`、 建连超时 `CONNECT_TIMEOUT_S=10`）、`discover_carvera_devices`（UDP 3333 监听去重）、 `parse_wifi_entry` / `parse_udp_broadcast`；
-   `src/testsystem/hostwifi.py`：电脑侧扫描（wlanapi ctypes 封装 `_WlanApi`、`parse_bss_list` 两种记录布局自检解析、`scan_networks` 触发扫描 + 轮询、`find_network` / `strongest`）；
-   `src/testsystem/carvera.py`：仿真器 `CarveraDeviceSim`（`wlan -e` 不含自身热点 + 首行扫描状态、 `config_store`/`self_ap_rssi` 预置、`_wlan` 指令语义）；
-   `src/testsystem/blufi.py` + `executor._execute_ble_provision`：蓝牙配网（BLUFI.md）；
-   前端：`src/testsystem/frontend/src/lib/constants.ts`（操作标签/参数规格/手动页分组）。

**流程与测试**

-   流程 `scripts.id=13`「Makera A1S 功能初测」v29（45~48 项，§4 实录；47 项 = 机器 `wlan -e` 扫 `MakerA_Test`）；
-   单测 `tests/test_hostwifi.py`（两种记录布局解析、信道/加密判定、真实扫描集成）、 `tests/test_carvera_protocol.py`：`test_host_wifi_ap_info_simulated`、`test_host_wifi_ap_info_real_transport`、 `test_wifi_ap_info_cannot_see_own_ap`、 `test_wifi_ap_info_null_param_is_not_literal_none`、 `test_switch_transport_sim_is_noop`、 `test_switch_transport_match_name_and_fallback`、`test_wifi_and_directory_operations`；
-   整流程 / 单步的仿真端到端验证用的是一次性脚本（放 `%TEMP%\zcode-patches\`，不进仓库；验证库是临时拷贝，用完即删）；长期回归靠上一行的单测。

**相关文档**

-   [BLUFI.md](BLUFI.md) —— 蓝牙配网协议与踩坑（本文模式 A 的配网细节）；
-   [PROJECT_GUIDE.md](PROJECT_GUIDE.md) §7.5 —— Carvera 驱动操作表（含本文两个新操作）。