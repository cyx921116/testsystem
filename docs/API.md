# Pilot 生产测试系统 · 接口参考（API）

本文件列出后端的**全部**接口：地址、权限、请求与返回字段、可能的错误。页面怎么用这些功能见[用户使用手册](USER_MANUAL.md)；每个函数怎么实现见[项目开发说明](PROJECT_GUIDE.md)。

> 这份文件由 `tests/test_docs_coverage.py` 守着：应用里新增或删除了接口、而这里没有同步，测试会失败。**改接口时请一并改这里和 [变更记录](CHANGELOG.md)。**

## 1. 通用约定

| 项目 | 约定 |
| --- | --- |
| 地址 | `http://<主机>:<端口>`，默认端口 8000（配置见[部署手册](DEPLOY.md)）。所有接口都在 `/api/` 下 |
| 请求体 / 返回 | 都是 JSON（`Content-Type: application/json`）；文件上传接口的请求体是文件原始字节，下载接口返回文件 |
| 登录态 | 登录成功后服务端下发 Cookie `pilot_session`（HttpOnly、SameSite=strict、12 小时有效）。之后每个请求浏览器自动带上；脚本调用时先调登录接口，把返回的 Cookie 带在后续请求里 |
| 时间 | 运行、报告、日志里的时间是 **UTC**，格式 `2026-12-05T05:16:34.195Z`；页面显示时再换算成本地时间 |
| ID | 流程 ID 是整数；运行、报告、任务、轮次的 ID 是字符串（`run_…`、`RPT-…` 等） |
| 字符集 | 全部 UTF-8。中文提示原样返回，不需要再解码 |

### 1.1 错误格式

| 状态码 | 含义 | 返回体 |
| --- | --- | --- |
| 200 / 201 | 成功（创建类接口返回 201） | 各接口自己的数据 |
| 401 | 没登录，或登录已失效（改密、重置、停用、服务重启都会让旧会话失效） | `{"detail": "登录已失效，请重新登录"}` |
| 403 | 登录了但没有这个接口需要的功能权限 | `{"detail": "没有该功能的访问权限，请联系管理员分配"}`（越权尝试会记进操作日志） |
| 404 | 路径不存在，或指定的数据不存在 | `{"detail": "测试脚本不存在或已停用"}` 这类说明 |
| 409 | 状态冲突：已存在、已在回收站、工位被占、资源被占、正在上传等 | `{"detail": "说明是谁占着 / 冲突在哪"}` |
| 422 | 业务校验不通过：参数取值不对、流程编译失败、文件格式不对等 | 见下面两种 |
| 502 | 上游不可用：MES 同步 / 上传失败 | `{"detail": "上游返回的原文"}` |

422 有两种返回体，按 `detail` 的类型区分：

- **字段校验**（请求体缺字段、类型不对、超出长度）：`detail` 是数组——`[{"type": "string_too_short", "loc": ["body", "sn"], "msg": "…", "input": "…"}]`，`loc` 指出是哪个字段。
- **业务校验**：`detail` 是一段中文说明。保存流程编译失败时是对象 `{"message": "脚本校验失败", "errors": ["steps[0].actions[1].data 不能为空", …]}`；删除被引用的通讯项时是 `{"message": "…", "scripts": ["流程 A", "流程 B"]}`。

### 1.2 权限模型

三种角色，功能按账号分配（管理员拥有全部功能，工程师和操作工可以逐项调整）：

| 功能键 | 名称 | 操作工默认 | 工程师默认 |
| --- | --- | --- | --- |
| `production` | 生产测试 | ✔ | ✔ |
| `aging` | 老化测试 | ✔ | ✔ |
| `reports` | 报告中心 | ✔ | ✔ |
| `scripts` | 流程编排 | — | ✔ |
| `protocols` | 通讯配置 | — | ✔ |
| `manual` | 手动控制 | — | ✔ |
| `firmware` | 固件烧录 | — | ✔ |
| `flash` | 烧录台 | — | ✔ |
| `mes` | MES 集成 | — | — |

下文每个接口的“权限”一列取这几种值：

- **公开**：不用登录。
- **登录即可**：任何登录用户。
- **功能名**（如“流程编排”）：有这个功能就行；管理员始终可以。多个功能名用“或”连。
- **管理员**：只有管理员。账号管理、系统设置、备份、操作日志、删除 / 恢复 / 彻底删除报告都属于这一类。

有几点容易踩坑：

1. **接口文档也要登录**：`/docs`、`/redoc`、`/openapi.json` 不在 `/api/` 下，但同样要求已登录（未登录返回 401）。
2. **有的接口权限分两层**：中间件按路径前缀先判一次，处理函数里可能再判一次。例如 `POST /api/test-runs`（有“生产测试”或“流程编排”即可）带上 `debug` 字段时，要求必须有“流程编排”；`POST /api/reports/{id}/restore`、`POST /api/reports/empty-trash` 中间件按“MES 集成”放行，处理函数里再要求管理员。下表写的是**最终生效**的权限。
3. 报告在回收站里时，非管理员按 404 处理。

## 2. 认证与账号 `/api/auth`

| 方法 | 路径 | 权限 | 请求 → 返回 | 错误 |
| --- | --- | --- | --- | --- |
| POST | `/api/auth/login` | 公开 | `{username(≤64), password(≤128)}` → `{user: 用户对象}`，并下发 Cookie。`user.default_password` 为真表示这个账号还在用初始密码 | 401 `用户名或密码错误，或账号已停用` |
| POST | `/api/auth/logout` | 公开 | 无请求体 → `{message}`，清除 Cookie | — |
| GET | `/api/auth/login-hints` | 公开 | → `{quick_fill: bool, accounts: [{username, display_name, role, password}]}`。只列出**仍在用初始密码**的账号（登录页的快捷入口用），全部改过密码后 `accounts` 为空、`quick_fill` 为 false。配置 `security.login_hints = false`（或环境变量 `TESTSYSTEM_LOGIN_HINTS=false`）时固定返回空列表——跨网段 / 非可信网络部署建议关闭 | — |
| GET | `/api/auth/me` | 登录即可 | → `{user: 用户对象}` | 401 |
| POST | `/api/auth/password` | 登录即可 | `{current_password, new_password(8~128 位)}` → `{message}`。改完后旧会话全部失效，需要重新登录 | 422 `当前密码不正确` / `密码长度必须为 8~128 位` |
| GET | `/api/auth/users` | 管理员 | → `用户对象[]` | 401 / 403 |
| POST | `/api/auth/users` | 管理员 | `{username(字母开头 2~32 位), display_name(≤64), role: admin\|engineer\|operator, password(8~128), features?: 功能键[]}` → 201 `用户对象`。不传 `features` 按角色默认功能 | 409 `用户名已存在`；422 用户名 / 显示名 / 角色不合法 |
| GET | `/api/auth/features` | 管理员 | → `{features: [{key, label}], role_defaults: {operator: [功能键], engineer: [功能键]}}`（账号页“分配功能”的候选） | 401 / 403 |
| PUT | `/api/auth/users/{username}/features` | 管理员 | `{features: 功能键[]}`（**整体覆盖**）→ `用户对象`。只对工程师和操作工有效 | 404 `用户不存在`；422 `未知功能：…` / `管理员拥有全部功能，无需分配` |
| PUT | `/api/auth/users/{username}/enabled` | 管理员 | `{enabled: bool}` → `用户对象`。停用后对方立即下线 | 404；422 `不能停用当前登录账号` / `至少需要保留一个可用的管理员账号` |
| PUT | `/api/auth/users/{username}/password` | 管理员 | `{password(8~128)}` → `{message}`。对方的所有会话随即失效 | 404；422 密码长度 |

**用户对象**：`{username, display_name, role, features: [功能键], enabled, created_at, updated_at}`，不含密码。

## 3. 基础接口

| 方法 | 路径 | 权限 | 请求 → 返回 | 错误 |
| --- | --- | --- | --- | --- |
| GET | `/api/health` | 公开 | → `{status: "ok", service: "testsystem", version, time, station}`。启动器用它判断端口上是不是本系统 | — |
| GET | `/api/dashboard` | 登录即可 | → `{total, passed, failed, today, today_passed, today_failed, today_yield, yield, active_run_id, recent_reports: 报告列表项[], fail_ranking: [{name, count, products}], fail_ranking_days}`。只统计未删除的报告；`active_run_id` 不含调试运行 | 401 |

## 4. 流程 `/api/scripts`

流程定义（v1 步骤式 / v2 控制流）的字段见[项目开发说明 §9](PROJECT_GUIDE.md) 和[控制流说明](CONTROL_FLOW.md)；Excel 表格格式见[用户使用手册 4.5](USER_MANUAL.md)。流程的下载、导出全部在前端完成（流程库列表里已有完整定义），**没有**导出接口。

| 方法 | 路径 | 权限 | 请求 → 返回 | 错误 |
| --- | --- | --- | --- | --- |
| GET | `/api/scripts` | 登录即可 | → `流程对象[]`（启用的在前，按更新时间倒序）。执行台和流程库共用 | 401 |
| POST | `/api/scripts` | 流程编排 | `{definition: 流程定义}` → 201 `流程对象`（版本 1）。先编译，再校验产品 / 工站绑定。**一个工站可以绑定多个流程**，不再限制同产品同工站只能有一个启用流程 | 422 编译失败 `{message, errors[]}`；422 产品 / 工站不在主数据或已停用 |
| POST | `/api/scripts/validate` | 流程编排 | `{definition}` → `{valid: true, message, compiled}` 或 `{valid: false, errors: [逐条错误]}`。只校验不保存 | 401 / 403 |
| PUT | `/api/scripts/{script_id}` | 流程编排 | `{definition}` → `流程对象`（版本号 +1，已停用的会重新启用）。历史报告仍引用各自的快照 | 404 `测试脚本不存在或已停用`；422 编译 / 绑定校验不通过 |
| POST | `/api/scripts/{script_id}/disable` | 流程编排 | → `{message}`。停用（执行台不再索引），历史报告保留；可重新启用 | 404 `测试脚本不存在或已停用` |
| DELETE | `/api/scripts/{script_id}` | 流程编排 | → `{ok, message}`。**删除**流程（从流程库移除，`deleted_at` 标记），历史运行与报告保留脚本快照不受影响 | 409 `流程 … 正被进行中的老化任务「…」引用，请先停止该老化任务再删除`；404 `测试脚本不存在或已停用` |
| GET | `/api/scripts/import-table/template` | 登录即可 | → `.xlsx` 文件（示例行 + 「流程信息」+ 「说明」三张工作表） | — |
| POST | `/api/scripts/import-table` | 流程编排 | 请求体 = `.xlsx` 原始字节（≤ 5 MB），可选 `?sheet=工作表名` → `{sheet, sheets: [], meta: {name, product_model, station_code, max_retests}, rows: [{row, name, summary}], comm_items: [{name, protocol, label, exists}], definition, valid, errors: [{row, column, message}], warnings: []}`。**只解析不保存**：确认后把 `definition` 交给新建 / 更新接口 | 422 空文件 / 超过 5 MB / 不是 xlsx / 找不到表头 / 工作表不存在 |

**流程对象**：`{id, name, product_model, station_code, version, enabled, definition, created_at, updated_at}`。

## 5. 通讯配置

| 方法 | 路径 | 权限 | 请求 → 返回 | 错误 |
| --- | --- | --- | --- | --- |
| GET | `/api/protocols` | 通讯配置 | → `通讯项[]`：内置项在前、自定义项按创建顺序 | 401 / 403 |
| POST | `/api/protocols` | 通讯配置 | `{protocol: 协议类型, label: 显示名(≤40)}` → 201 `通讯项`。配置从该协议的默认值开始；名字自动生成（`serial_2`、`serial_3`…） | 409 `串口 Serial 下已有名为“…”的通讯项`；422 `不支持的协议类型：…` |
| PATCH | `/api/protocols/{name}` | 通讯配置 | `{label}` → `通讯项` | 404 `通讯项不存在`；409 `内置通讯项不能改名`；422 `显示名不能为空` |
| DELETE | `/api/protocols/{name}` | 通讯配置 | → `{message, name}` | 404；409 `内置通讯项不能删除`，或被启用中的流程 / 老化任务引用（`detail: {message, scripts: [流程名]}`） |
| PUT | `/api/protocols/{name}` | 通讯配置 | `{config: 连接参数对象}` → `{message, name, config}`。先过编解码预检；密码字段带占位符表示不修改 | 404；422 编解码配置不合法 |
| POST | `/api/protocols/{name}/test` | 通讯配置 | `{config}` → `{ok, message}`。用请求体里的参数**实际连接一次**，不保存 | 404；409 `无法测试连接：…正被…占用`；422 参数不合法 / 连接失败 |
| GET | `/api/comm-items` | 流程编排或通讯配置 | → `[{name, label, protocol, protocol_label, builtin, driver_available, summary: {connection, send, receive}}]`。给流程编辑器用，不含原始配置（不会带出密码） | 401 / 403 |
| POST | `/api/comm/frame-preview` | 流程编排 | `{frame: 结构化帧定义, variables?: {名: 示例值}}` → `{hex, length, error}`。算不出时 `error` 是原因、`hex` 为空，**状态码仍是 200** | 401 / 403 |

**通讯项**：`{name, protocol, protocol_label, label, builtin, description, fields: [{key, label, type, default, required, options, placeholder, group, help, depends_on}], driver_available, config, summary: {connection, send, receive}}`。`fields` 是表单字段定义，前端按它动态生成页面。

## 6. 手动控制与设备文件 `/api/manual`、`/api/protocols/carvera/files`、`/api/local-files`

| 方法 | 路径 | 权限 | 请求 → 返回 | 错误 |
| --- | --- | --- | --- | --- |
| POST | `/api/manual/carvera/connect` | 手动控制 | `{transport: serial\|usb\|tcp\|simulator, port?, baudrate?(默认 115200), host?, tcp_port?(默认 2222), timeout_ms?(默认 2000)}` → `{ok, message, connection, status}`。已有连接先释放，再建连并查一次状态。**串口的 `port` 可以留空**：自动识别 MakeraZ1（识别结果写进连接配置的 `port`）。`transport: "usb"` 走整机 MakeraZ1 的 WinUSB bulk 接口（VID 303A / PID 4002），不需要 COM 口 | 409 `无法连接：…正被…占用`；422 `连接失败：…` / 参数不合法 / 未识别到 MakeraZ1 且没有配置串口 / 未检测到 USB 设备或设备被其他程序占用 |
| POST | `/api/manual/carvera/disconnect` | 手动控制 | → `{message, connection: {connected: false}}` | — |
| GET | `/api/manual/carvera/connection` | 手动控制 | → `{connected: false}`，或 `{connected, transport, port, baudrate, host, tcp_port, connected_at}`。只读，不会触发连接 | — |
| GET | `/api/manual/carvera/ports` | 手动控制、通讯配置、流程编排 | → `{driver_available, ports: [{device, description, hwid}], makera, auto_port, auto_reason, usb_devices: [{name, device_id, service}]}`。`makera` 是按描述/硬件 ID 识别到的 MakeraZ1 串口（没有为 `null`）；`auto_port`/`auto_reason` 是“串口号留空时”最终会用的口与原因；`usb_devices` 是 Windows 上名字含 Makera 的 USB 设备（整机 MakeraZ1 是 WinUSB、没有 COM 口，页面据此提示改用 USB 直连）。只枚举不连接 | — |
| GET | `/api/manual/carvera/discover` | 手动控制 | `?timeout_ms=`（默认 3000）→ `{devices: [{name, ip, port, busy}]}`（UDP 3333 广播发现） | 422 `UDP 发现设备失败：…` |
| POST | `/api/manual/carvera/execute` | 手动控制 | `{operation, params?: {}}` → `{ok, operation, result}`。只在已连接的会话上执行，不会自动建连 | 409 `设备未连接…`；422 操作名 / 参数不合法、设备返回错误 |
| GET | `/api/manual/carvera/comm-log` | 手动控制或通讯配置 | `?limit=`（默认 200）→ `{entries: [{time, direction, summary, detail}], total}`。内存里的最近 500 条 | — |
| DELETE | `/api/manual/carvera/comm-log` | 手动控制或通讯配置 | → `{message}` | — |
| GET | `/api/protocols/carvera/files` | 手动控制、流程编排或通讯配置 | `?path=`（默认 `/sd/gcodes`）→ `{path, entries: [{name, raw, directory, size, date, path}]}` | 422 `设备路径必须以 /sd 开头` |
| GET | `/api/local-files` | **仅管理员** | `?path=`（空 = 盘符 / 根目录）→ `{path, parent, entries: [{name, path, directory, size}]}`，目录在前，最多 500 条。它能枚举服务器上任意目录，不开放给普通功能角色（固件登记、烧录工具路径等页面选服务器文件时由管理员操作） | 403；422 `目录不存在或不可访问：…` |

## 7. 固件与烧录后端

| 方法 | 路径 | 权限 | 请求 → 返回 | 错误 |
| --- | --- | --- | --- | --- |
| GET | `/api/firmware` | 固件烧录、烧录台 | → `固件[]`（Intel HEX 带 `start_address`/`end_address` 地址范围，用于区分引导程序/应用；.bin 无） | 409 `…请修复或移除固件仓目录下的 firmware.json 后重试`（清单损坏） |
| POST | `/api/firmware` | 固件烧录 | `{source: 工作站本地路径(≤500), version(≤64), product_model?, description?}` → 201 `固件`。复制进固件仓并记录 SHA-256 | 422 文件不存在 / 同名同版本已存在等 |
| POST | `/api/firmware/upload` | 固件烧录 | 请求体 = 固件原始字节（≤ 256 MB）；查询参数 `name`、`version` 必填，`product_model`、`description` 可选 → 201 `固件` | 422 `固件文件名不能为空` / 版本缺失 / 超过上限 |
| POST | `/api/firmware/{name}/verify` | 固件烧录 | → `{ok, message, firmware}`。文件存在且 SHA-256 与登记一致才算通过 | 422 固件不存在 / 文件缺失 / 校验和不符 |
| DELETE | `/api/firmware/{name}` | 固件烧录 | → `{ok, message, firmware}`。清单条目与仓里文件一并删除；按名称或 ID 均可 | 409 `固件 … 正被流程引用（…）`（启用中的流程 flash 动作按名引用）；404 `固件未登记：…` |
| GET | `/api/flashers` | 固件烧录、烧录台 | → `[{name, description, driver_available}]`（simulator / esptool / pyocd / forge_writer / flashmagic / cc2530 / jlink / external_tool） | 401 / 403 |
| GET | `/api/flasher/profiles` | 固件烧录、烧录台、流程编排 | → `{default: 通道名, profiles: [{name, backend, config}]}`（烧录通道：流程 flash 动作按名字选用；**通道不保存串口**，串口在烧录台每行或流程动作的 `serialport` 里运行时指定；旧配置里的 `serialport`/`port` 仍兼容） | 401 / 403 |
| PUT | `/api/flasher/profiles` | 固件烧录、烧录台 | `{default, profiles: [{name(≤40), backend, config?}]}` → 同结构；整体保存，名字唯一、backend 必须在注册表内、default 必须在列表里；旧 `flasher` 键同步默认通道 | 422 `烧录通道配置…`（名字重复/后端不支持等） |
| GET | `/api/flasher/config` | 固件烧录 | → `{backend, config}`（视图 = 通道配置里的默认通道，兼容旧字段） | 401 / 403 |
| PUT | `/api/flasher/config` | 固件烧录 | `{backend, config?: 参数对象}` → `{backend, config}`；同步成通道配置的默认通道（兼容旧接口） | 422 `不支持的烧录后端：…` |
| POST | `/api/flasher/test` | 固件烧录 | `{backend, config?}` → `{ok, message}`。用请求体里的参数探测，不保存 | 422 `不支持的烧录后端：…` |
| GET | `/api/serial-ports` | 固件烧录、烧录台、通讯配置、手动控制 | → `[{device, description, hwid}]`（本机串口枚举，不连接） | 409 缺 pyserial |
| POST | `/api/flash-jobs` | 烧录台 | `{items: [{profile? 或 backend?+config?, firmware, sn?, target?, product_model?}] (1–32), station?}` → 201 `任务[]`。烧录台批量提交：行内手动烧录传 `backend` + 本行 `config`（串口随任务保存在 `flash_jobs.config_json`，不会写进通道），按命名通道提交只传 `profile`；`product_model` 为产品主索引（烧录台行选产品随任务/追溯记录留痕，固件登记的产品与所选不一致时拒绝，通用固件放行）；每条任务独立执行，并行上限 = 设置 `flash_job_parallel`；提交前校验通道/固件/串口占用 | 409 `烧录通道…不存在` / `固件未登记` / `未选择串口` / `串口 … 正被 … 占用` / `同一批里被选了两次`；422 `固件 … 登记的产品是 … 与所选产品 … 不一致` |
| GET | `/api/flash-jobs/active` | 烧录台 | → `任务[]`（QUEUED/RUNNING，烧录台轮询进度） | 401 / 403 |
| GET | `/api/flash-jobs` | 烧录台 | 查询参数 `limit`（默认 50，≤200）→ 最近结束的 `任务[]`（含失败与取消） | 401 / 403 |
| POST | `/api/flash-jobs/{job_id}/cancel` | 烧录台 | → `任务`。只能取消还在排队的任务（RUNNING 不支持中断，防半砖） | 409 `任务 #… 已在执行…` / `不存在` |
| DELETE | `/api/flash-jobs/{job_id}` | 烧录台 | → `{ok, message, job}`。从烧录台历史删除一条已结束的任务；flash_records 追溯保留 | 409 排队/执行中 / 不存在 |
| DELETE | `/api/flash-jobs` | 烧录台 | → `{ok, cleared, message}`。清空全部已结束的历史任务行；flash_records 追溯保留 | 401 / 403 |
| GET | `/api/flash-records` | 烧录台 / 报告中心 / 固件烧录 | 查询参数 `sn`（模糊）、`product`（产品型号精确；`-` = 通用/未指定）、`ok`（`1`/`0`）、`date_from`/`date_to`（本地日期）、`limit`（≤200）、`offset` → `{total, items}`；item 含 SN/产品/固件/版本/SHA-256/后端/结果/耗时/完成时间/`has_log`（自动编号的 SN 形如 `AUTO-000001`） | 422 日期或结果筛选值无效 |
| GET | `/api/flash-records/export.csv` | 同上 | 同筛选条件 → CSV（带 BOM，Excel 可直接打开） | 422 |
| GET | `/api/flash-records/{record_id}/log` | 同上 | → 该条记录的厂商工具完整日志（text/plain 下载）；升级前的老记录没有日志文件 | 404 记录不存在 / 没有日志 / 日志文件已被清理 |

**固件**：`{id, name, version, product_model, description, size, sha256, registered_at}`（校验接口的返回里另带 `path`）。

**烧录任务**：`{id, profile, backend, firmware_name, firmware_version, firmware_sha256, sn, target, station, operator, status(QUEUED/RUNNING/OK/FAIL/CANCELLED), progress(0–100), message, details, created_at, updated_at, finished_at}`。完成的任务（含失败）同步写一条 `flash_records`（`run_id` 为空、`item_path` 为 `flash-job:<id>`），报告中心按 SN 可追溯。

## 8. 系统设置与 MES

| 方法 | 路径 | 权限 | 请求 → 返回 | 错误 |
| --- | --- | --- | --- | --- |
| GET | `/api/settings` | 登录即可 | → 设置对象（12 个字段，见下） | 401 |
| PUT | `/api/settings` | 管理员 | 设置对象里**要改的字段**（支持部分更新）→ 更新后的设置对象 | 422 取值越界 / `SN 正则表达式无效：…` / 正则有灾难性回溯风险 |
| GET | `/api/mes/config` | MES 集成 | → `{endpoint, method, timeout_seconds, headers, idempotency_header, payload_mode, payload_mapping, repeat_test_guard: {enabled}, master_data: {mode, simulator_enabled, products: {url, method, headers, items_path, field_map, enabled}, stations: {…}}}` | 401 / 403 |
| PUT | `/api/mes/config` | MES 集成 | `{config: 同上结构}` → 保存后的配置 + `purged_simulator`（关闭模拟数据时清掉的模拟同步行条数，未清理为 0）。`master_data.simulator_enabled`（默认 true）关闭后模拟器不能同步，保存时自动清掉模拟器同步来的产品/工站行（本地行与 HTTP 同步行不动）；`repeat_test_guard.enabled`（默认 true）关闭后扫码 / 开始测试不再拦「已合格」与复测次数上限（任何 SN 可用任意流程反复测试） | 422 地址 / 方法 / 超时 / 报文模式不合法 / `simulator_enabled 必须是布尔值` / `repeat_test_guard.enabled 必须是布尔值` |
| GET | `/api/mes/preview` | MES 集成 | → `{event, idempotencyKey, data: 报告}`。用最新一份报告（没有就用内置示例）渲染，不发送 | — |
| GET | `/api/mes/products` | 登录即可 | `?include_disabled=`（默认 true）→ `{mode, simulator_enabled, last_sync, items: 产品[]}` | 401 |
| GET | `/api/mes/stations` | 登录即可 | `?include_disabled=` → `{mode, simulator_enabled, last_sync, items: 工站[]}` | 401 |
| POST | `/api/mes/sync` | MES 集成 | `{target?: "products"\|"stations"\|"both"}`（默认 both）→ `{products: {total, added, updated, disabled, synced_at}, stations: {…}}`。只同步一项时只有那一个键 | 422 `target` 不合法 / 模拟数据已关闭；502 上游同步失败 |
| POST | `/api/mes/products` | MES 集成 | `{code?, name?, spec?, enabled?}` → 201 `{message, item: 产品}`。本地产品 | 409 `编号已存在：…`；422 `编号不能为空` / `名称不能为空` |
| PUT | `/api/mes/products/{code}` | MES 集成 | 只更新请求里带上的字段：本地行可发完整对象，也可只发 `{enabled}` 启停；MES 同步来的行只能改 `enabled` | 404 `编号不存在`；422 `名称不能为空` / `MES 同步的数据仅支持启用/停用…` |
| DELETE | `/api/mes/products/{code}` | MES 集成 | → `{message}` | 404；409 `该数据来自 MES 同步，不能本地删除…` |
| POST | `/api/mes/stations` | MES 集成 | `{code?, name?, line?, station_type?, enabled?}` → 201 `{message, item: 工站}` | 409 `编号已存在`；422 |
| PUT | `/api/mes/stations/{code}` | MES 集成 | 只更新请求里带上的字段（同产品） | 404；422 同产品 |
| DELETE | `/api/mes/stations/{code}` | MES 集成 | → `{message}` | 404；409 同产品 |

**设置对象**：`station_id`（终端工位）、`operator`（默认操作员）、`sn_pattern`（SN 正则）、`auto_upload`（报告完成后自动上传 MES）、`max_retests`（失败复测上限 0~20）、`auto_start`（扫码即测）、`aging_keep_days`（老化“通过”轮次保留天数，0 = 不清理）、`auto_backup`、`backup_interval_hours`（1~720）、`backup_keep`（1~100）、`audit_keep_days`（操作日志保留天数）、`max_parallel_tests`（最大并行测试数 1~32，默认 8：全部工位同时 RUNNING 的运行总数上限）。

**产品** `{code, name, spec, source: "MES"|"本地", enabled, synced_at, updated_at}`；**工站** `{code, name, line, station_type, source, enabled, synced_at, updated_at}`。

## 9. 生产测试与单步调试 `/api/test-runs`

| 方法 | 路径 | 权限 | 请求 → 返回 | 错误 |
| --- | --- | --- | --- | --- |
| POST | `/api/test-runs/scan` | 生产测试（正式测试的预检；“流程编排”权限不能借它跑正式测试） | `{sn(≤128), script_id, station?}` → `{sn, product_model, can_start, report, active_run_id, attempt, max_attempts, message}`。`station` 是执行台选的工站，不传用终端工位。不写运行记录。**合格与复测按「SN + 流程」判定**：`report` 只带本流程最近一份报告（给“查看已有报告”用），`attempt` / `max_attempts` 也只数本流程；MES 配置关掉 `repeat_test_guard` 时这两条不拦截，`max_attempts` 返回 0（表示不限） | 404 流程不存在或已停用；422 `SN 格式不符合规则：…`；500 SN 规则本身配置错了。SN 已绑定别的产品型号时 `can_start: false`，`message` 说明已绑型号（绑定只在首次扫码建立，不会被改写） |
| POST | `/api/test-runs` | 正式测试需要生产测试；带 `debug` 时必须流程编排 | `{sn, script_id, station?, operator?(兼容保留，实际取登录用户), debug?: {mode?: "breakpoint"\|"only"\|"from", breakpoints?: [节点ID], target?: 节点ID}}` → **201** `运行详情`（状态 RUNNING）。创建后立即返回，之后轮询运行详情。`debug.mode` 省略时是 `breakpoint`（从头执行、按断点暂停）；`only` 只执行 `target` 一个测试项；`from` 跳过 `target` 之前的测试项、从它开始执行到结束（`only`/`from` 必须带 `target`，且目标必须在流程里）。**多工位并行**：不同工位的运行同时在跑（上限见工位策略 `max_parallel_tests`），同一工位同时仍只有一台 | 404；422 `请先扫描并绑定 SN，再开始测试`（正式测试必须先扫码）；422 `debug.mode 只能是 breakpoint / only / from` / `只执行/从选中步骤执行时必须指定 debug.target（测试节点 ID）` / `调试目标测试项 X 不在流程里`；403 `单步调试需要流程编排功能权限`；403 `正式测试需要生产测试功能权限`；409 `该 SN 在本流程已测试合格…` / `该 SN 在本流程复测次数已用完…` / `该 SN 已绑定产品型号 X，与当前流程的产品 Y 不一致…` / `当前工位有测试正在执行` / `当前工位有单步调试尚未结束（SN …）…` / `该 SN 正在其他工位（X）测试中…` / `已达最大并行测试数（N/M）…` / `已有调试运行在进行（SN …）…` / `该流程绑定工站 X，与所选测试工站 Y 不一致…` / `无法开始测试：…正被…占用` |
| GET | `/api/test-runs/active` | 生产测试或流程编排 | → `运行详情[]`（**列表**，全部工位的活动正式运行，按开始时间倒序）。多工位并行时一台电脑只取自己工位的那条，**调试运行不在内** | — |
| GET | `/api/test-runs/debug-active` | 流程编排 | → 未结束的调试运行详情，或 `null`。流程编排页刷新后找回调试窗口用 | 401 / 403 |
| GET | `/api/test-runs/{run_id}` | 生产测试或流程编排 | → `运行详情`。执行中前端每 450 ms 轮询一次 | 404 运行不存在 |
| POST | `/api/test-runs/{run_id}/debug` | 流程编排 | `{command: "continue"\|"step"\|"stop"}` → `运行详情`。只在**调试暂停中、且没有待执行的命令**时受理——返回 200 的命令一定会被执行。例外：运行正停在人工确认 / 人工输入弹窗上（不在断点上）时，`stop` 同样受理；`only`/`from` 直接执行模式没有暂停点，`stop` 随时受理（当前测试项跑完后退出）。均按“操作员终止测试”收尾 | 403；409 `该运行当前未处于调试暂停状态`（没暂停、已结束、上一条还没被执行；直接执行模式除 stop 外） |
| POST | `/api/test-runs/{run_id}/interaction` | 生产测试或流程编排（弹窗等谁，谁就能确认；产线操作工不需要流程编排权限） | `{interaction_id, action: "confirm"\|"input"\|"abort", value?}` → `运行详情`。受理员工在人工确认 / 人工输入弹窗上的操作：`confirm` 确认继续；`input` 提交数值（`value` 必须是 JSON 数字，整数保持整数；按流程里配置的最小 / 最大值校验）；`abort` 终止整次测试。**返回 200 的操作一定会被执行**（与调试命令同一套防丢规则）；并行分支里一处 `abort`，这次运行其余的弹窗一并终止 | 404 运行不存在；409 `该交互不存在或已被处理`（交互 ID 不属于这次运行、已被处理、已超时、上一条还没被执行）/ `该交互已受理，请等待执行`；422 `请输入数字` / `输入值不能小于 X` / `输入值不能大于 X` / `操作类型与弹窗不符`（弹窗继续等，改了重提） |

**运行详情**：

```text
{
  id, sn, product_model, script_id, script_version, station, operator,
  status,                // RUNNING / PASS / FAIL
  current_item,          // 正在执行（或调试暂停）的测试项 ID
  error,                 // 运行级异常说明
  started_at, finished_at,
  report_id, report_no,  // 调试运行为空
  mes_status,            // PENDING / SUCCESS / FAILED …
  debug_run,             // 是否调试运行
  debug,                 // 调试状态，见下；非调试运行为 null
  interactions,          // 待处理的人工交互弹窗，见下；没有待处理的为 []
  items: [{item_id, node_id, path, iteration, name, sequence, status, skipped, expected, actual,
           assertions: [{actual, operator, expected, pass, message}],
           attempts, duration_ms,   // duration_ms 不含等员工确认 / 输入的时间
           message,
           prints: [{label, value, attempt}],      // “打印变量”的输出（人工确认 / 人工输入也记在这里）
           started_at, finished_at}],
  controls,              // v2 控制流的执行轨迹
  flash_records          // 固件烧录记录
}
```

**测试项状态**：`PENDING` / `RUNNING` / `PASS` / `FAIL` / `SKIP`。`SKIP` 表示流程里把该项设为 `disabled: true`：没有执行、不计入合格判定（`skipped: true`，`attempts=0`、`duration_ms=0`，`message` 为「已屏蔽（流程设置）」）。

**调试状态** `{paused, paused_at, mode: "step"|"continue", start_mode: "breakpoint"|"only"|"from", target, target_done, breakpoints: [步骤ID], variables, prints: [{label, value, attempt, step}], finished}`。`start_mode` 是执行范围（`breakpoint` 断点单步 / `only` 只执行选中步骤 / `from` 从选中步骤开始）；`target` 是 `only`/`from` 的目标测试节点 ID，`target_done` 表示目标是否真的执行到（`from` 可能被前置条件跳过，此时运行 `error` 会说明）。`variables` 暂停时是即将执行的那个测试项**执行前**的变量，执行完立刻刷新为执行后的值；调试结束后仍返回最终状态（`finished: true`）。`only`/`from` 不暂停，没有单步/继续命令；被跳过的 v1 测试项保持 `PENDING`，`message` 为「未执行（调试：…）」。

**人工交互**（流程里的 `confirm` 人工确认 / `input` 人工输入数值动作）`interactions: [{id, run_id, kind: "confirm"|"input", message, item_path, unit, min, max, timeout_ms, created_at}]`。执行线程停在动作上等员工操作，前端轮询到非空列表就弹窗（必须操作才继续），处理完用 `POST …/interaction` 受理。`message` 里的 `${变量}` 已替换成当时的值；`min` / `max` / `timeout_ms` 为 `null` 表示没配置（不限制 / 一直等）。配了 `timeout_ms` 时 `created_at + timeout_ms` 就是截止时刻，超时该测试项按失败处理（有重试次数会重新弹一次）。等待员工的时间**不计入**测试项的 `timeout_ms` 时限与 `duration_ms`。`abort` 之后运行判 FAIL：`error` 为 `操作员终止了测试`，正在执行的测试项 `message` 为 `操作员终止测试（人工确认/输入弹窗）`，后面的项为 `操作员终止测试，本项未执行`。含这两个动作的流程不能用于老化（无人值守，通道会一直等）。

**扫码预检的判定顺序**（`message` 按先命中的那条给出）：本流程已有合格报告 → 本流程复测次数用完 → 本工位有正式测试在跑（`active_run_id` 是它，执行台据此恢复）→ 本工位被暂停的单步调试占着（`active_run_id` 仍为 `null`，不交给执行台）→ 该 SN 正在其他工位测试中 → 流程要用的串口 / 设备被占用 → 全部工位 RUNNING 总数达到并行上限（`max_parallel_tests`）→ 上次失败允许复测 → 可以开始。前两条按「SN + 流程」判定，MES 配置关掉 `repeat_test_guard` 时整体跳过（任何 SN 可用任意流程反复测试）。

## 10. 报告 `/api/reports`

| 方法 | 路径 | 权限 | 请求 → 返回 | 错误 |
| --- | --- | --- | --- | --- |
| GET | `/api/reports` | 生产测试或报告中心（`deleted=true` 仅管理员） | 查询参数：`sn`（模糊）、`status`、`mes_status`、`product_model`、`station`、`date_from`、`date_to`（`YYYY-MM-DD`，按本地日期）、`deleted`（回收站）、`limit`（≤ 200，默认 50）、`offset` → `{total, items: 报告列表项[]}` | 422 筛选值不合法；403 非管理员查回收站 |
| GET | `/api/reports/export.csv` | 生产测试或报告中心 | 同上筛选条件（不分页）→ CSV 文件（带 BOM，Excel 可直接打开；不含回收站） | 422 |
| GET | `/api/reports/{report_id}` | 生产测试或报告中心 | → `报告`（完整 JSON） | 404 |
| GET | `/api/reports/{report_id}/download` | 生产测试或报告中心 | → 报告 JSON 文件（文件名 = 报告编号） | 404 |
| GET | `/api/reports/{report_id}/upload-logs` | 生产测试或报告中心 | → `[{attempt, success, request, response, created_at}]` | 404 |
| POST | `/api/reports/{report_id}/upload` | MES 集成 | → `{status, response, attempt}`。手动上传或失败重试 | 404；409 `报告已在回收站里，请先恢复再上传 MES` / 正在上传；502 MES 拒绝或不可达（保留响应原文，报告不丢） |
| DELETE | `/api/reports/{report_id}` | 管理员 | → `{message, report}`。移入回收站，可恢复 | 404；409 `报告已经在回收站里` |
| POST | `/api/reports/{report_id}/restore` | 管理员 | → `{message, report}` | 404；409 `报告不在回收站里` |
| DELETE | `/api/reports/{report_id}/purge` | 管理员 | → `{message}`。连同逐项结果一起删除，**不可恢复** | 404；409 `只能彻底删除回收站里的报告` |
| POST | `/api/reports/empty-trash` | 管理员 | → `{message, count}`（删除份数） | — |

**报告列表项** `{id, report_no, run_id, sn, product_model, station, operator, script_name, script_version, status, summary: {total, passed, failed, skipped?}, started_at, finished_at, duration_ms, mes_status, mes_uploaded}`。`total` 只统计参与判定的项（`passed + failed`），流程里屏蔽的测试项单独计入 `skipped`，不影响 `status`。

**报告** `{schema_version, id, report_no, sn, run_id, product_model, station, operator, script: {id, name, version, definition…}, status, started_at, finished_at, duration_ms, summary, items: [测试项结果，同运行详情], controls, flash_records, mes_status, mes_uploaded…}`。屏蔽项在 `items` 里 `status: "SKIP"`、`skipped: true`、`message: "已屏蔽（流程设置）"`。每次测试各一份报告；复测时旧报告全部保留。

## 11. 老化测试 `/api/aging`

整组接口都需要“老化测试”功能。业务错误统一来自 `AgingError`：422 参数不合法、404 任务 / 通道 / 轮次不存在、409 状态冲突（通道在运行、SN 已完成老化、通讯资源被占等），`detail` 是具体原因。

**老化参数** `{scan_mode: bool, interval_s: 1~3600 秒, duration_minutes: 0~525600（0 = 不限）, max_cycles: 0~1e8（0 = 不限）, fail_policy: "stop"|"continue", fail_limit: 0~1e6, metrics: [变量名，最多 32 个], stop_conditions: {mode: "any"|"all", cycles: 1~10000, rules: [{variable, operator: "gte"|"lte", value}]}}`。`stop_conditions` 是"按变量值停止"：每轮结束后按本轮采集的变量值评估，任一（`any`）或全部（`all`）规则满足且连续 `cycles` 轮都满足时，该通道提前正常结束（最终说明含触发条件与实测值，如 `停止条件满足：voltage ≤ 10.5（实测 9.9）`）；`rules` 为空 = 不启用；条件变量自动并入监控变量一起记录。

| 方法 | 路径 | 权限 | 请求 → 返回 | 错误 |
| --- | --- | --- | --- | --- |
| GET | `/api/aging/flow-preview` | 老化测试 | `?script_id=` → `{script_id, name, version, enabled, supported, message, steps: [{id, name, protocol, comm}], comms: [{name, protocol, label}], variables: [可作监控变量的变量名]}` | 404 |
| GET | `/api/aging/jobs` | 老化测试 | → `[{id, name, product_model, script_id, script_version, script_name, operator, created_at, total, running, idle, pass, fail, stopped}]` | — |
| POST | `/api/aging/jobs` | 老化测试 | `{name(≤64), script_id, channels?(默认 4), config?: 老化参数}` → 201 `任务详情`。固化流程快照并建通道 | 404 流程不存在；422 流程不能用于老化（含控制节点或烧录动作）/ 参数越界 |
| GET | `/api/aging/jobs/{job_id}` | 老化测试 | → `任务详情`（通道实时状态，页面每 2 秒轮询） | 404 |
| PATCH | `/api/aging/jobs/{job_id}` | 老化测试 | `{name?, config?}` → `任务详情`。**传了 `config` 就是整体替换**，请带上全部参数；运行中的通道按启动时的参数跑完 | 404；422 |
| DELETE | `/api/aging/jobs/{job_id}` | 老化测试 | → `{message}`。连同通道与轮次记录一起删 | 404；409 还有通道在运行 |
| POST | `/api/aging/jobs/{job_id}/channels` | 老化测试 | `{count?(默认 1)}` → `任务详情`（通道总数 ≤ 64） | 404；422 超过上限 |
| DELETE | `/api/aging/jobs/{job_id}/channels/{channel_no}` | 老化测试 | → `任务详情`。只能删从未启动过的通道 | 404；409 已启动过 |
| PUT | `/api/aging/jobs/{job_id}/channels/{channel_no}/comm` | 老化测试 | `{mapping: {流程里的通讯项名: 实际使用的通讯项名}}` → `任务详情`。类型必须一致；映射按通道生效的流程校验（通道另选了流程就按它的快照） | 404；409 通道运行中；422 通讯项不存在 / 类型不一致 |
| PUT | `/api/aging/jobs/{job_id}/channels/{channel_no}/script` | 老化测试 | `{script_id: int \| null}` → `任务详情`。给通道单独另选流程（`null` = 清除，回到跟随任务流程）；设置时固化流程快照，换了流程会清空该通道的通讯项映射。通道详情里 `flow`（`{script_id, script_name, script_version, custom}`）与 `flow_comms`（仅 `custom` 时下发，跟随任务时为 `null`，用任务级的 `flow_comms`） | 404；409 通道运行中；422 流程不能用于老化（含控制节点等） |
| POST | `/api/aging/jobs/{job_id}/channels/{channel_no}/sn` | 老化测试 | `{sn}` → `任务详情`。换 SN 会清掉上一台的统计 | 404；409 |
| POST | `/api/aging/jobs/{job_id}/channels/{channel_no}/reset` | 老化测试 | → `任务详情`。解绑 SN、统计清零、回到未开始；轮次记录不删 | 404；409 通道运行中 |
| POST | `/api/aging/jobs/{job_id}/channels/{channel_no}/start` | 老化测试 | → `任务详情`。已结束的通道再启动即继续老化 | 404；409 扫码模式没绑 SN / 通讯项不存在 / 资源被占 / 已在运行 |
| POST | `/api/aging/jobs/{job_id}/channels/{channel_no}/stop` | 老化测试 | → `任务详情`。子进程收尾后变为已停止 | 404 |
| POST | `/api/aging/jobs/{job_id}/start-all` | 老化测试 | → `{started: [通道号], skipped: [{channel_no, reason}]}` | 404；409 |
| POST | `/api/aging/jobs/{job_id}/stop-all` | 老化测试 | → `任务详情` | 404 |
| POST | `/api/aging/jobs/{job_id}/scan` | 老化测试 | `{sn}` → `任务详情`。SN 绑定到第一个空闲通道并启动 | 404；409 该 SN 已在本任务完成老化 / 没有空闲通道 |
| GET | `/api/aging/jobs/{job_id}/channels/{channel_no}/cycles` | 老化测试 | `?status=PASS\|FAIL\|STOPPED&limit=(≤ 5000，默认 200)&offset=` → `{total, failed, items: [{id, cycle_no, sn, status, started_at, duration_ms, message, values}]}`（新的在前） | 404；422 `status` 不合法 |
| GET | `/api/aging/jobs/{job_id}/cycles/{cycle_id}` | 老化测试 | → `{id, channel_no, cycle_no, sn, status, started_at, duration_ms, message, values, steps: [测试项结果]}`。通过 / 失败 / 停止的轮次都带明细 | 404 |
| GET | `/api/aging/jobs/{job_id}/export` | 老化测试 | `?channel_no=&sn=&status=` → CSV（每轮一行，监控变量各占一列） | 404；422 |

**任务详情** `{id, name, product_model, script_id, script_version, script_name, operator, created_at, script: {id, name, version}, config: 老化参数, summary: {total, running, idle, pass, fail, stopped}, cycles, fails, channels: [通道]}`。

**通道** `{channel_no, sn, status: IDLE|RUNNING|PASS|FAIL|STOPPED|ERROR|INTERRUPTED, pid, cycle_count, pass_count, fail_count, first_fail_at, first_fail_cycle, last_cycle_at, last_message, started_at, finished_at, elapsed_s, comm: {流程通讯项: 实际通讯项}, values: {变量: 最近一轮的值}, stats: {变量: {min, max, avg, count}}, steps: [最近一轮的测试项结果], running, pending, current_step, current_step_name, stopping}`。`running` / `pending` / `stopping` 是实时状态（进程是否在、是否还在“启动中”、是否正在停止）。

## 12. 运维（备份 / 维护 / 操作日志）——均为管理员

| 方法 | 路径 | 权限 | 请求 → 返回 | 错误 |
| --- | --- | --- | --- | --- |
| GET | `/api/backup` | 管理员 | → `[{name, size, created_at(本地时间), auto, db_bytes, firmware_files}]`（新的在前） | 401 / 403 |
| POST | `/api/backup` | 管理员 | → 201 备份对象。数据库在线备份 + 固件仓打成 zip，服务运行中即可 | 401 / 403 |
| GET | `/api/backup/{name}/download` | 管理员 | → zip 文件 | 404 `备份文件不存在` |
| DELETE | `/api/backup/{name}` | 管理员 | → `{message}` | 404 |
| POST | `/api/maintenance/purge` | 管理员 | → `{cycles, logs, backup, errors: []}`。立即执行一轮维护：清理过期的老化轮次记录与操作日志，按设置自动备份 | 401 / 403 |
| GET | `/api/audit-logs` | 管理员 | `?username=&action=&limit=(默认 50)&offset=` → `{total, actions: [可筛选的操作名], items: [{id, created_at, username, role, action, target, ip, status_code, success, detail}]}`（新的在前） | 401 / 403 |

恢复备份没有接口（必须停服务）：`testsystem --restore <备份文件.zip>`，见[部署手册](DEPLOY.md)。

## 13. 页面与接口文档（不在 `/api/` 下）

| 方法 | 路径 | 权限 | 说明 |
| --- | --- | --- | --- |
| GET | `/` | 公开 | 前端入口 `index.html`（no-cache）；前端路由由页面自己处理，未登录会跳到登录页 |
| GET | `/docs` | 登录即可 | 交互式接口文档（Swagger UI）。未登录 401 |
| GET | `/redoc` | 登录即可 | 另一种排版的接口文档。未登录 401 |
| GET | `/openapi.json` | 登录即可 | OpenAPI 清单。未登录 401 |

静态资源在 `/static/assets/` 下（带哈希文件名，长期缓存），公开。

## 14. 调用示例

用 `curl` 走一遍“登录 → 扫码 → 开始测试 → 轮询 → 取报告”：

```bash
# 登录，Cookie 存到 cookie.txt
curl -s -c cookie.txt -H "Content-Type: application/json" \
  -d '{"username":"admin","password":"你的密码"}' http://127.0.0.1:8000/api/auth/login

# 扫码预检：能不能开始、是第几次
curl -s -b cookie.txt -H "Content-Type: application/json" \
  -d '{"sn":"SN-0001","script_id":1}' http://127.0.0.1:8000/api/test-runs/scan

# 开始测试（注意成功返回的是 201）
curl -s -b cookie.txt -H "Content-Type: application/json" \
  -d '{"sn":"SN-0001","script_id":1}' http://127.0.0.1:8000/api/test-runs

# 用返回的 id 轮询，直到 status 不是 RUNNING
curl -s -b cookie.txt http://127.0.0.1:8000/api/test-runs/<run_id>

# 下载这份运行的报告
curl -s -b cookie.txt -OJ http://127.0.0.1:8000/api/reports/<report_id>/download
```

Python（`requests`）：

```python
import time
import requests

base = "http://127.0.0.1:8000"
session = requests.Session()
session.post(f"{base}/api/auth/login", json={"username": "admin", "password": "你的密码"}).raise_for_status()

scan = session.post(f"{base}/api/test-runs/scan", json={"sn": "SN-0001", "script_id": 1}).json()
if not scan["can_start"]:
    raise SystemExit(f"不能开始：{scan['message']}")

run = session.post(f"{base}/api/test-runs", json={"sn": "SN-0001", "script_id": 1}).json()
while run["status"] == "RUNNING":
    time.sleep(0.5)
    run = session.get(f"{base}/api/test-runs/{run['id']}").json()

print(run["status"], [f"{item['name']}: {item['status']}" for item in run["items"]])
if run["status"] == "FAIL":
    for item in run["items"]:
        if item["status"] == "FAIL":
            print("  ", item["name"], "→", item["message"])
```

上传 Excel 表格做导入预览（请求体是文件原始字节，不是 multipart）：

```bash
curl -s -b cookie.txt -H "Content-Type: application/octet-stream" \
  --data-binary @流程表格.xlsx "http://127.0.0.1:8000/api/scripts/import-table"
```

## 15. 0.3.0 的改动（相对提交 `f9a15cb`）

0.3.0 相对上一次有变更记录的提交 `f9a15cb`（2026-12-04）新增了 39 个接口，另有 8 组已有接口的行为有变化。来历和升级注意事项见[变更记录](CHANGELOG.md)，这里只列接口层面的对照，方便对接时逐条核对。

**新增接口（39 个）**

| 模块 | 接口 |
| --- | --- |
| 登录 | `GET /api/auth/login-hints`（登录页快捷入口：仍在用初始密码的账号） |
| 流程导入 | `GET /api/scripts/import-table/template`、`POST /api/scripts/import-table`（Excel 表格 → 流程定义，只解析不保存） |
| 通讯项 | `POST /api/protocols`、`PATCH /api/protocols/{name}`、`DELETE /api/protocols/{name}`（自定义通讯项的增 / 改名 / 删）、`GET /api/comm-items`（摘要）、`POST /api/comm/frame-preview`（结构化帧预览） |
| 报告 | `GET /api/reports/export.csv`、`DELETE /api/reports/{report_id}`（进回收站）、`POST /api/reports/{report_id}/restore`、`DELETE /api/reports/{report_id}/purge`、`POST /api/reports/empty-trash` |
| 老化测试 | `/api/aging/…` 整组 19 个接口 |
| 运维 | `GET /api/backup`、`POST /api/backup`、`GET /api/backup/{name}/download`、`DELETE /api/backup/{name}`、`POST /api/maintenance/purge`、`GET /api/audit-logs` |
| 单步调试 | `GET /api/test-runs/debug-active`（找回未结束的调试运行） |

**行为有变化的已有接口**

| 接口 | 变化 |
| --- | --- |
| `POST /api/test-runs/scan` | 工位被暂停的单步调试占着时 `can_start: false` 并在 `message` 里说明是谁占的，**不再**把它当作 `active_run_id` 返回（以前执行台会把别人的调试运行当成自己的运行恢复显示）；流程用到的串口 / 设备被占用时同样 `can_start: false` |
| `POST /api/test-runs` | 同工位已有运行时 409 的说明区分“正式测试在跑”和“单步调试未结束”；开始前先登记本次运行要用的串口 / 设备，被老化通道、手动控制或别的运行占着时 409 并说明是谁 |
| `POST /api/test-runs/{run_id}/debug` | 只在“暂停中且没有待执行的命令”时受理，**返回 200 的命令一定会被执行**（以前在命令交接的瞬间受理的新命令会被弄丢，运行停在下一个测试项并堵住后面所有测试）；没有“流程编排”功能返回 403（以前有“生产测试”权限就能控制别人的调试） |
| `GET /api/scripts`、`POST /api/scripts`、`PUT /api/scripts/{script_id}`、`POST /api/scripts/validate` | 流程定义里新增 `extract`（文本提数）动作和动作级数据转换字段（`send_mode`、`receive_mode`、`codec`、`frame`、`parse`、`can_id` / `response_id`），编译时一并校验；测试项可以用 `comm` 选用自定义通讯项 |
| `PUT /api/settings` | 字段从 5 个必填扩展到 11 个可选，并支持**部分更新**（只改请求里带上的键）；`PUT /api/settings {"station_id": …}` 设的是运行默认使用的终端工位 |
| `GET /api/dashboard` | 新增 `failed`、`today_failed`、`today_yield`、`fail_ranking`、`fail_ranking_days`；只统计未删除的报告；`active_run_id` 不含调试运行 |
| `GET /api/reports` | 回收站里的报告不出现在列表里（`deleted=true` 才查回收站），也不计入看板、失败排行和复测次数 |
| `POST /api/protocols/{name}/test`、`POST /api/manual/carvera/connect` | 要连的串口 / 设备正被生产测试、单步调试、老化通道或别处占用时返回 409，并说明是谁在用 |
| `/docs`、`/redoc`、`/openapi.json` | 从免登录改为要求登录 |

**新增的数据表**：`aging_jobs` / `aging_channels` / `aging_cycles`（老化测试）、`audit_logs`（操作日志）。已有的表补了列：`reports.deleted_at` / `deleted_by`（回收站）、`protocol_configs` 的自定义通讯项字段。服务启动时自动补，不需要手工迁移。

## 16. 0.4.0 的改动（相对提交 `7d34045`）

0.4.0 相对 0.3.0 变更记录定稿的提交 `7d34045`（2026-12-05）新增了 1 个接口，另有 10 组已有接口的行为有变化。来历和升级注意事项见[变更记录](CHANGELOG.md)，这里只列接口层面的对照，方便对接时逐条核对。

**新增接口（1 个）**

| 模块 | 接口 |
| --- | --- |
| 人工交互 | `POST /api/test-runs/{run_id}/interaction`（受理人工确认 / 人工输入弹窗上的操作：`confirm` / `input` / `abort`） |

**行为有变化的已有接口**

| 接口 | 变化 |
| --- | --- |
| `GET /api/test-runs/active` | 从单个 `运行详情` 或 `null` 改为**列表**（全部工位的活动正式运行，按开始时间倒序）；多工位并行时执行台只恢复自己所选工位的那条 |
| `POST /api/test-runs` | 多工位并行：请求里的 `station` 决定执行工站，不同工位的运行同时跑（上限见 `max_parallel_tests`）。新增 409：`该 SN 正在其他工位（X）测试中…` / `已达最大并行测试数（N/M）…` / `已有调试运行在进行（SN …）…` |
| `POST /api/test-runs/scan` | 判定顺序多了两条：该 SN 正在其他工位测试中、全部工位 RUNNING 总数达到并行上限；命中时 `can_start: false`，`message` 说明原因 |
| `GET /api/test-runs/{run_id}` | 运行详情新增 `interactions`（待处理的人工交互弹窗）；`items[].duration_ms` 不含等员工确认 / 输入的时间 |
| `POST /api/test-runs/{run_id}/debug` | `stop` 对正停在人工确认 / 人工输入弹窗上的调试运行（不在断点上）同样受理，按“操作员终止测试”收尾 |
| `GET /api/settings`、`PUT /api/settings` | 新增 `max_parallel_tests`（最大并行测试数，1~32，默认 8）；老库启动时自动补这个键 |
| `GET /api/auth/login-hints` | 配置 `security.login_hints = false`（或环境变量 `TESTSYSTEM_LOGIN_HINTS=false`）时固定返回空列表 |
| `GET /api/local-files` | 从“手动控制、流程编排、通讯配置或固件烧录任一功能”收紧为**仅管理员**（其他角色 403） |
| `POST /api/scripts`、`PUT /api/scripts/{script_id}`、`POST /api/scripts/validate` | 流程定义新增 `confirm`（人工确认）/ `input`（人工输入数值）两种动作，编译时校验字段 |
| `GET /api/aging/flow-preview`、`POST /api/aging/jobs` | 含 `confirm` / `input` 动作的流程不能用于老化：预览返回 `supported: false` 并说明是哪个测试项，新建任务返回 422 |

**没有新增数据表**，只多了设置键 `max_parallel_tests`（服务启动时自动补，不需要手工迁移）。

## 17. 0.5.0 的改动（相对提交 `9043cf7`）

0.5.0 相对 0.4.0 变更记录定稿的提交 `9043cf7`（2026-12-07）新增了 1 个接口，另有 4 组已有接口的行为有变化。来历和升级注意事项见[变更记录](CHANGELOG.md)，这里只列接口层面的对照，方便对接时逐条核对。

**新增接口（1 个）**

| 模块 | 接口 |
| --- | --- |
| 老化测试 | `PUT /api/aging/jobs/{job_id}/channels/{channel_no}/script`（通道单独另选流程，`{script_id: int \| null}`，null = 恢复跟随任务；设置时固化流程快照并清空该通道通讯项映射） |

**行为有变化的已有接口**

| 接口 | 变化 |
| --- | --- |
| `GET /api/aging/jobs/{job_id}` | 通道对象新增 `flow`（`{script_id, script_name, script_version, custom}`）与 `flow_comms`（通道另选了流程时为该流程的通讯项与可替换项；跟随任务时为 `null`，用任务级 `flow_comms`） |
| `POST /api/aging/jobs`、`PATCH /api/aging/jobs/{job_id}` | 老化参数新增 `stop_conditions: {mode: "any"\|"all", cycles: 1~10000, rules: [{variable, operator: "gte"\|"lte", value}]（最多 8 条）}`；不传 = 不启用。规则满足且连续 `cycles` 轮时通道提前正常结束 |
| `PUT /api/aging/jobs/{job_id}/channels/{channel_no}/comm` | 映射按通道**生效流程**校验（通道另选了流程就按它的快照）；并发的通道启动插队时守卫 409 |
| 所有带参数校验的接口 | 参数不合法的 422 详情里，非法输入为 NaN / Infinity 时 `input` 字段从数字改为文本标记 `"NaN"` / `"Infinity"` / `"-Infinity"`（以前整个响应序列化失败变成 500） |
| `POST /api/test-runs`（流程断言） | 断言「等于 / 不等于」在两侧都是数值时按近似相等比较（相对容差 1e-9、绝对容差 1e-12）；文本与数值仍严格区分，其余判定方式不变 |

**没有新增数据表**，`aging_channels` 补了 `script_id` / `script_name` / `script_version` / `flow_json` 四列（服务启动时自动补，不需要手工迁移）。

## 22. 0.9.0 的改动（相对提交 `d728379`）

0.9.0 相对 0.8.0（合并提交 `d728379`，2026-12-09）的主要变化：一个工站可以绑定多个流程、合格与复测按「SN + 流程」判定并可由 MES 配置整体关闭、MES 集成页与工站筛选、流程编排页重构（纯前端，接口不变）。来历与升级注意事项见[变更记录](CHANGELOG.md)。

**有变化的接口**（字段、权限与错误码以第 4 / 9 / 11 节的表格为准，这里只列变化点）

| 接口 | 变化 |
| --- | --- |
| `POST /api/scripts`、`PUT /api/scripts/{id}` | 测试项（v1 步骤 / v2 `test` 节点）新增可选 `disabled`（布尔，true = 屏蔽该项：执行时跳过、不参与判定；编译时把 false 规范化掉，非布尔 422）；**不再**因「同产品同工站已有启用流程」返回 409；`station_code` 只校验主数据存在且启用 |
| `GET /api/test-runs/{id}`、报告接口 | 测试项新增 `skipped`；屏蔽项 `status` 为 `SKIP`。报告 `summary` 新增 `skipped`，`total` 改为只统计参与判定的项（`passed + failed`）；筛选字段不变 |
| `POST /api/test-runs/scan` | 合格与复测判定按「SN + 流程」：`report` 只带本流程最近一份报告，`attempt` / `max_attempts` 只数本流程；MES 配置关闭 `repeat_test_guard` 时返回 `max_attempts: 0`（不限），`message` 说明限制已关闭 |
| `POST /api/test-runs` | 事务内复检同样按「SN + 流程」；关闭 `repeat_test_guard` 时跳过「已合格」与次数上限（其余工位/资源/并行限制不变）。`debug` 新增 `mode` / `target`：`only` 只执行选中测试项、`from` 从选中测试项开始往后执行；省略 `mode` 仍是原来的断点单步。调试状态新增 `start_mode` / `target` / `target_done` |
| `GET / PUT /api/mes/config` | 新增 `repeat_test_guard: {enabled}`（默认 `{enabled: true}`）；`enabled` 非布尔 422 |
| `GET /api/reports`、`GET /api/reports/export.csv` 等 | 报告新增 `script_id`（所属流程）；筛选与分页字段不变 |

**数据与迁移**

- `reports` 新增 `script_id` 列：服务启动时自动补列，并从每份报告的 `report_json.script.id` 回填；同时建索引 `idx_reports_sn_script(sn, script_id)`。回填不到的老报告 `script_id` 为 `NULL`，不计入任何流程的合格/复测次数。
- MES 配置 `repeat_test_guard` 缺省开启（与 0.8.0 行为一致），无需手工迁移。

## 21. 0.8.0 的改动（相对提交 `6c944a7`）

0.8.0 相对 0.7.1（合并提交 `6c944a7`，2026-12-08）没有新增接口，主要是烧录域的字段与行为变化：CC2530 烧录后端、烧录通道与串口解耦、产品主索引贯穿固件/流程/老化/运行/报告。来历和升级注意事项见[变更记录](CHANGELOG.md)。

**有变化的接口**（每组接口的字段、权限与错误码以第 7 / 8 节的表格为准，这里只列变化点）

| 接口 | 变化 |
| --- | --- |
| `GET /api/flashers` | 后端目录新增 `cc2530`（TI SmartRF Flash Programmer，资源标识 `cc2530:local`，固件要求 Intel HEX） |
| `GET / PUT /api/flasher/profiles` | **通道不再保存串口**：串口改在烧录台每行或流程 `flash` 动作的 `serialport` 运行时指定；旧配置里的 `serialport`/`port` 仍兼容（没有运行时指定时沿用） |
| `POST /api/flash-jobs` | items 支持 `backend` + `config`（与 `profile` 二选一，完整参数随任务存 `flash_jobs.config_json`，不写回通道）；新增 `product_model`（产品主索引随任务/追溯留痕；固件登记的产品与所选不一致时 422，通用固件放行） |
| `GET /api/flash-records` | 新增 `product` 筛选参数（产品型号精确，`-` = 通用/未指定）；item 新增产品字段 |
| `POST /api/firmware/upload`、`GET /api/firmware` | 固件登记新增 `component` 部件字段（运控 / 主控 / 主轴电机 / 打刀电机 / 3D探针无线通讯模块），清单按产品与部件分组 |
| `GET / POST /api/mes/stations` | 工站新增 `product_model`（所属产品，空 = 通用工站） |

**数据与依赖**

- `scripts` / `flash_jobs` / `flash_records` / `test_runs` 补 `product_model` 产品索引，`mes_stations` 补 `product_model`，固件索引新增 `component`——全部服务启动时自动迁移，不需要手工改库。
- 打包发布包支持携带现网数据（`packaging/build.py --inject-data`，构建脚本能力，接口无变化）。

## 20. 0.7.1 的改动（相对提交 `45a943a`）

纯打包修复，接口无变化：`GET /api/flashers` 在 0.7.0 的 Windows 发布包里因 flashers 子包未被打进程序而 500（后端类型下拉为空的根因）；0.7.1 起 `flasher_catalog()` 对单个后端模块加载失败降级标记为不可用。详见[变更记录](CHANGELOG.md)。

---

## 19. 0.7.0 的改动（相对提交 `1fc8af6`）

0.7.0 相对 0.6.0（合并提交 `1fc8af6`，2026-12-08）新增 5 组接口、改动 2 组已有接口，另有烧录后端目录与权限模型扩容。来历和升级注意事项见[变更记录](CHANGELOG.md)。

**新增接口**（每组接口的字段、权限与错误码以第 4 / 7 节的表格为准，这里只列清单）

- 烧录通道：`GET|PUT /api/flasher/profiles`（读取放宽给烧录台与流程编排；保存同步旧 `flasher` 键）
- 本机串口：`GET /api/serial-ports`（烧录通道 / 通讯配置 / 手动控制的串口下拉）
- 烧录台任务：`POST /api/flash-jobs`（批量提交）、`GET /api/flash-jobs/active`（轮询进度）、`GET /api/flash-jobs`（历史）、`POST /api/flash-jobs/{job_id}/cancel`（只取消排队中的）
- 流程：`POST /api/scripts/{script_id}/disable`（停用，原 `DELETE` 的语义拆分）、`DELETE /api/firmware/{name}`（删除固件，被启用流程引用时 409）

**行为有变化的已有接口**

| 接口 | 变化 |
| --- | --- |
| `DELETE /api/scripts/{script_id}` | 语义从“停用”改为“**删除**”：从流程库移除（`deleted_at` 标记），列表不再返回；被进行中的老化任务引用时 409。停用改调 `POST /api/scripts/{script_id}/disable` |
| `GET /api/scripts` | 已删除的流程不再出现在列表里 |

**数据与依赖**

- `scripts` 表补 `deleted_at` 列（服务启动自动迁移）；settings 表新增 `flasher_profiles`（旧 `flasher` 键自动迁移成 `default` 通道）与 `flasher_profiles` 相关的 `flash_job_parallel` 设置项。
- 权限模型新增功能键 `flash`（烧录台），工程师默认功能包含；`/api/firmware`、`/api/flasher/profiles`、`/api/serial-ports` 的 GET 对 `flash` / `scripts` 放宽（见第 1.2 节表）。
- hardware 可选依赖新增 `esptool>=4.7,<5` 与 `pyocd>=0.36,<1`。

---

## 18. 0.6.0 的改动（相对提交 `2db834f`）

0.6.0 相对 0.5.0 变更记录定稿的提交 `2db834f`（2026-12-07）没有新增接口，3 组已有接口的行为有变化。来历和升级注意事项见[变更记录](CHANGELOG.md)，这里只列接口层面的对照，方便对接时逐条核对。

**行为有变化的已有接口**

| 接口 | 变化 |
| --- | --- |
| `PUT /api/mes/config` | `master_data` 新增 `simulator_enabled`（布尔，默认 true，非布尔 422）；关闭时保存会顺带清掉模拟器同步来的主数据行，响应在配置对象上追加 `purged_simulator`（本次清理条数，未清理为 0） |
| `GET /api/mes/products`、`GET /api/mes/stations` | 响应新增 `simulator_enabled`（当前模拟数据开关状态） |
| `POST /api/mes/sync` | 模拟数据关闭且数据来源为模拟器时返回 422 `模拟数据已关闭，无法从模拟器同步…`（以前模拟器模式总是可同步） |

**没有新增数据表**，`mes_products` / `mes_stations` 补了 `sync_mode` 列（服务启动时自动补，不需要手工迁移）。
