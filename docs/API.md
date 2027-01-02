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

### 操作台写入的统一要求

终端和厂内 Hub 的下列接口必须带请求头 `X-Change-Note`。将变更说明按 UTF-8 百分号编码，例如浏览器使用 `encodeURIComponent(note)`，Python 使用 `urllib.parse.quote(note, safe="")`。不要使用表单编码中的加号代替空格。去掉首尾空白后限 1 至 500 字，至少含一个文字或数字。编码错误、说明无效或缺失返回 422。前置登记无法落库返回 503，业务写入被阻止。详见[变更登记与审计](EDITOR_CHANGE_CONTROL.md)。

| 适用范围 | 请求 |
| --- | --- |
| 两端 | `POST /api/scripts`、`PUT /api/scripts/{script_id}`、`POST /api/scripts/{script_id}/move` |
| 两端 | `POST /api/firmware/upload`、`POST /api/firmware/{entry_id}/activate` |
| 仅终端 | `POST /api/firmware` |
| 仅厂内 Hub | `POST /api/scripts/{script_id}/publish` |

替换导入与普通保存使用相同接口。只读校验、表格预览和设备自动同步不需要人工填写。此请求头不改变身份或权限要求。

**并发编辑**　两端更新和移动请求的 JSON 可带整数 `expected_version`。Hub 另带 `expected_draft_at`，取详情 `draft.saved_at` 或列表 `draft_saved_at`，打开时无草稿传空字符串。Hub 发布与放弃草稿使用同名查询参数。比较失败返回 409，重新读取并核对修改后再提交。省略参数时无法判断调用方打开页面后发生的变更，外部工具应一并传入。处理过期基线时先对比，再在保存草稿的 PUT 请求体中传 `rebase: true`，最后发布新保存的草稿。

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
| `sync` | 数据同步 | — | ✔ |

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
| GET | `/api/auth/login-hints` | 公开 | → `{quick_fill: bool, accounts: [{username, display_name, role, password}]}`。只列出**仍在用初始密码**的账号（登录页的快捷入口用），全部改过密码后 `accounts` 为空、`quick_fill` 为 false。**缺省关闭**（v0.13.1 起）：要在配置里显式写 `security.login_hints = true`（或环境变量 `TESTSYSTEM_LOGIN_HINTS=true`）才开启；`security.login_hints = false`（或 `TESTSYSTEM_LOGIN_HINTS=false`）时固定返回空列表——跨网段 / 非可信网络部署保持关闭 | — |
| GET | `/api/auth/me` | 登录即可 | → `{user: 用户对象}` | 401 |
| POST | `/api/auth/password` | 登录即可 | `{current_password, new_password(8~128 位)}` → `{message}`。改完后旧会话全部失效，需要重新登录 | 422 `当前密码不正确` / `密码长度必须为 8~128 位` |
| GET | `/api/auth/users` | 管理员 | → `用户对象[]` | 401 / 403 |
| POST | `/api/auth/users` | 管理员 | `{username(字母开头 2~32 位), display_name(≤64), role: admin\|engineer\|operator, password(8~128), features?: 功能键[]}` → 201 `用户对象`。不传 `features` 按角色默认功能 | 409 `用户名已存在`；422 用户名 / 显示名 / 角色不合法 |
| GET | `/api/auth/features` | 管理员 | → `{features: [{key, label}], role_defaults: {operator: [功能键], engineer: [功能键]}}`（账号页“分配功能”的候选） | 401 / 403 |
| PUT | `/api/auth/users/{username}/features` | 管理员 | `{features: 功能键[]}`（**整体覆盖**）→ `用户对象`。只对工程师和操作工有效 | 404 `用户不存在`；422 `未知功能：…` / `管理员拥有全部功能，无需分配` |
| PUT | `/api/auth/users/{username}/enabled` | 管理员 | `{enabled: bool}` → `用户对象`。停用后对方立即下线 | 404；422 `不能停用当前登录账号` / `至少需要保留一个可用的管理员账号` |
| PUT | `/api/auth/users/{username}/password` | 管理员 | `{password(8~128)}` → `{message}`。对方的所有会话随即失效 | 404；422 密码长度 |
| DELETE | `/api/auth/users/{username}` | 管理员 | 无请求体 → `{message, username}`。只能删**已停用**的账号（启用中的先停用）；内置默认账号（admin / operator）只能停用、不能删。历史报告与操作日志按用户名保留；同名账号可以再建，被删账号的旧 Cookie 不会因此重新生效 | 404 `用户不存在`；422 `启用中的账号不能删除，请先停用` / `内置默认账号不能删除，只能停用` |

**用户对象**：`{username, display_name, role, features: [功能键], enabled, deletable, created_at, updated_at}`，不含密码；`deletable` 表示这个账号现在能不能删（已停用且不是内置默认账号）。

## 3. 基础接口

| 方法 | 路径 | 权限 | 请求 → 返回 | 错误 |
| --- | --- | --- | --- | --- |
| GET | `/api/health` | 公开 | → `{status: "ok", service: "testsystem", version, time, station, master_revision, debug_mode}`。启动器用它判断端口上是不是本系统；`master_revision` 是本机主数据版本，主服务端下发了新的流程 / 产品 / 工站 / 固件时会变，页面据此自动刷新列表；`debug_mode` 给页面顶部的调试横幅用（随健康检查轮询刷新） | — |
| GET | `/api/dashboard` | 登录即可 | → `{total, passed, failed, today, today_passed, today_failed, today_yield, yield, active_run_id, recent_reports: 报告列表项[], fail_ranking: [{name, count, products}], fail_ranking_days}`。只统计未删除的报告；`active_run_id` 不含调试运行 | 401 |

## 4. 流程 `/api/scripts`

流程定义（v1 步骤式 / v2 控制流）的字段见[项目开发说明 §9](PROJECT_GUIDE.md) 和[控制流说明](CONTROL_FLOW.md)；Excel 表格格式见[用户使用手册 4.5](USER_MANUAL.md)。流程 JSON 的下载、导出全部在前端完成（下载/复制按 id 取详情，导出全部走 `?include=definition`）；步骤式（v1）流程另有 Excel 导出接口（详细表格格式，一行一个动作，可原样再导入）。

| 方法 | 路径 | 权限 | 请求 → 返回 | 错误 |
| --- | --- | --- | --- | --- |
| GET | `/api/scripts` | 登录即可 | → `流程摘要对象[]`（启用的在前，按更新时间倒序）。执行台和流程库共用。**默认只发摘要不含 `definition`**（完整定义按需走 `GET /api/scripts/{id}`：几百个流程的全量定义是几十 MB，下拉和列表用不到）；`?include=definition` 返回带完整定义的全量（导出全部流程用） | 401；422 `include 仅支持 definition` |
| GET | `/api/scripts/{script_id}` | 登录即可 | → `流程对象`（含完整 `definition`）。流程编辑器打开、执行台测试项预览按需取这一个；已停用的也能取（可编辑） | 404 `测试脚本不存在或已停用` |
| POST | `/api/scripts` | 流程编排 | `{definition: 流程定义}` → 201 `流程对象`（版本 1）。先编译，再校验产品 / 工站绑定。**一个工站可以绑定多个流程**，不再限制同产品同工站只能有一个启用流程 | 422 编译失败 `{message, errors[]}`；422 产品 / 工站不在主数据或已停用 |
| POST | `/api/scripts/validate` | 流程编排 | `{definition}` → `{valid: true, message, compiled}` 或 `{valid: false, errors: [逐条错误]}`。只校验不保存 | 401 / 403 |
| PUT | `/api/scripts/{script_id}` | 流程编排 | `{definition}` → `流程对象`（版本号 +1，已停用的会重新启用）。历史报告仍引用各自的快照 | 404 `测试脚本不存在或已停用`；422 编译 / 绑定校验不通过 |
| POST | `/api/scripts/{script_id}/move` | 流程编排 | `{product_model, station_code?}` → 终端 `{message, flow, changed}` / 主服务端 `{message, flow, revision, changed}`。只改流程归属的产品与工站，不改步骤内容；保留原启用/停用状态。终端：版本号 +1、同步入队，返回 `flow` 为 `流程对象`；主服务端：已发布流程立即升版本并下发各终端（不进草稿，返回 `flow` 为控制台流程摘要/详情），未发布流程直接改草稿与列表归属（version=0，发布后才下发）；已有草稿时同步草稿归属并把草稿基线对齐到新正式版本。`station_code` 留空 = 不限工站 | 404；422 产品/工站不在主数据、已停用或专属工站与目标产品不一致；403 云端只读 |
| POST | `/api/scripts/{script_id}/disable` | 流程编排 | → `{message}`。停用（执行台不再索引），历史报告保留；可重新启用 | 404 `测试脚本不存在或已停用` |
| DELETE | `/api/scripts/{script_id}` | 流程编排 | → `{ok, message}`。**删除**流程（从流程库移除，`deleted_at` 标记），历史运行与报告保留脚本快照不受影响 | 409 `流程 … 正被进行中的老化任务「…」引用，请先停止该老化任务再删除`；404 `测试脚本不存在或已停用` |
| GET | `/api/scripts/import-table/template` | 登录即可 | → `.xlsx` 文件（示例行 + 「流程信息」+ 「说明」三张工作表） | — |
| GET | `/api/scripts/{script_id}/export-table` | 登录即可 | → `.xlsx` 附件：把已保存的 v1 步骤式流程导出成详细表格（「测试流程」含测试项信息与逐行动作、「流程信息」+「说明」；可原样再导入）；停用的流程也能导出 | 404 `测试脚本不存在或已停用`；422 控制流（v2）流程不支持导出 Excel |
| POST | `/api/scripts/export-table` | 流程编排 | `{definition}`（编辑器当前草稿，含未保存修改）→ `.xlsx` 附件；先编译校验再导出，不落库 | 422 编译失败 `{message, errors[]}`；422 控制流（v2）或空流程 |
| POST | `/api/scripts/import-table` | 流程编排 | 请求体 = `.xlsx` 原始字节（≤ 5 MB），可选 `?sheet=工作表名` → `{sheet, sheets: [], meta: {name, product_model, station_code, max_retests, variables}, rows: [{row, name, summary}], comm_items: [{name, protocol, label, exists}], definition, valid, errors: [{row, column, message}], warnings: []}`。**只解析不保存**：确认后把 `definition` 交给新建 / 更新接口。支持导入模板的简易格式（一行一个测试项）与导出接口生成的详细格式（表头含「动作序号」列，一个测试项可占多行动作） | 422 空文件 / 超过 5 MB / 不是 xlsx / 找不到表头 / 工作表不存在 |

**流程摘要对象**：`{id, name, product_model, station_code, version, enabled, step_count, uid, sync_state, created_at, updated_at}`，不含 `definition`。

**流程对象**：摘要字段 + `{definition}`（完整定义）。`step_count` 是顶层测试项 / 节点数（流程库显示“N 项”用），落库时算好；老数据由启动迁移回填。

## 5. 通讯配置

| 方法 | 路径 | 权限 | 请求 → 返回 | 错误 |
| --- | --- | --- | --- | --- |
| GET | `/api/protocols` | 通讯配置 | → `通讯项[]`：内置项在前、自定义项按创建顺序 | 401 / 403 |
| POST | `/api/protocols` | 通讯配置 | `{protocol: 协议类型, label: 显示名(≤40)}` → 201 `通讯项`。配置从该协议的默认值开始；名字自动生成（`serial_2`、`serial_3`…） | 409 `串口 Serial 下已有名为“…”的通讯项`；422 `不支持的协议类型：…` |
| PATCH | `/api/protocols/{name}` | 通讯配置 | `{label}` → `通讯项` | 404 `通讯项不存在`；409 `内置通讯项不能改名`；422 `显示名不能为空` |
| DELETE | `/api/protocols/{name}` | 通讯配置 | → `{message, name}` | 404；409 `内置通讯项不能删除`，或被启用中的流程 / 老化任务引用（`detail: {message, scripts: [流程名]}`） |
| PUT | `/api/protocols/{name}` | 通讯配置 | `{config: 连接参数对象}` → `{message, name, config}`。先过编解码与信号点表预检（`config.signals` 会规范化后保存）；密码字段带占位符表示不修改 | 404；422 编解码配置 / 信号点表不合法 |
| POST | `/api/protocols/{name}/test` | 通讯配置 | `{config}` → `{ok, message}`。用请求体里的参数**实际连接一次**，不保存 | 404；409 `无法测试连接：…正被…占用`；422 参数不合法 / 连接失败 |
| POST | `/api/protocols/{name}/signals/test` | 通讯配置 | `{config: 连接参数对象（含 signals 点表）, keys: [信号键名](1~64)}` → `{ok, values: {键名: 值}}`。用请求体里的参数**临时连接试读**，不保存；同一来源只查询一次 | 404；409 `无法试读信号：…正被…占用`；422 配置 / 点表不合法、信号不存在或取不到值 |
| GET | `/api/comm-items` | 流程编排或通讯配置 | → `[{name, label, protocol, protocol_label, builtin, driver_available, summary: {connection, send, receive}}]`。给流程编辑器用，不含原始配置（不会带出密码） | 401 / 403 |
| GET | `/api/comm-items/{name}/signals` | 流程编排或通讯配置 | → `{name, protocol, items: [{key, label, group, unit, type, description, builtin, source: {kind, operation?, command?, path?, regex?, params?}}]}`。内置信号（目前 Carvera 有 83 个）+ 该通讯项的自定义点表；不含连接参数/密码 | 404 `通讯项不存在`；422 点表配置不合法 |
| POST | `/api/comm/frame-preview` | 流程编排 | `{frame: 结构化帧定义, variables?: {名: 示例值}}` → `{hex, length, error}`。算不出时 `error` 是原因、`hex` 为空，**状态码仍是 200** | 401 / 403 |

**通讯项**：`{name, protocol, protocol_label, label, builtin, description, fields: [{key, label, type, default, required, options, placeholder, group, help, depends_on}], driver_available, config, summary: {connection, send, receive}}`。`fields` 是表单字段定义，前端按它动态生成页面。

## 6. 手动控制与设备文件 `/api/manual`、`/api/protocols/carvera/files`、`/api/local-files`

| 方法 | 路径 | 权限 | 请求 → 返回 | 错误 |
| --- | --- | --- | --- | --- |
| POST | `/api/manual/carvera/connect` | 手动控制 | `{transport: serial\|usb\|tcp\|simulator, port?, baudrate?(默认 115200), host?, tcp_port?(默认 2222), timeout_ms?(默认 2000)}` → `{ok, message, connection, status}`。已有连接先释放，再建连并按 Makera Studio 初始化：初始 `?`（5s 窗口）→ 下载解析 `/sd/config.txt`（软限位等，失败降级默认值不挡连接）→ 拉取 model/version/sn 等身份并做时间同步，随后启动后台状态/诊断轮询。**串口的 `port` 可以留空**：自动识别 MakeraZ1（识别结果写进连接配置的 `port`）。`transport: "usb"` 走整机 MakeraZ1 的 WinUSB bulk 接口（VID 303A / PID 4002），不需要 COM 口 | 409 `无法连接：…正被…占用`；422 `连接失败：…` / 参数不合法 / 未识别到 MakeraZ1 且没有配置串口 / 未检测到 USB 设备或设备被其他程序占用 |
| POST | `/api/manual/carvera/disconnect` | 手动控制 | → `{message, connection: {connected: false}}` | — |
| GET | `/api/manual/carvera/connection` | 手动控制 | → `{connected: false}`，或 `{connected, transport, port, baudrate, host, tcp_port, connected_at}`。只读，不会触发连接 | — |
| GET | `/api/manual/carvera/state` | 手动控制 | → `{connected: true, status, diag, machine_config, device_info, busy, current_op, current_op_elapsed_ms, current_op_progress, heartbeat: {ok, age_ms, timeout_ms, grace_ms}, diagnose_polling, comm_error, poll_failures, stats}`，未连接时 `{connected: false}`。`current_op_progress` 是当前长操作（文件上传 / 下载、TF 卡整包上传、固件升级）的进度 `{percent: 0~100, message}`，没有进行中的长操作时为 `null`。**纯内存快照**：读取会话后台轮询（默认 `?` 500ms / `diagnose` 700ms）缓存，不占用串口也不向机器发帧，前端每 500ms 拉取一次 | — |
| POST | `/api/manual/carvera/polling` | 手动控制 | `{diagnose?: bool}` → 同 `/state` 的最新快照。开关后台 `diagnose` 轮询（`?` 状态轮询保持开启） | 409 未连接 |
| POST | `/api/manual/carvera/refresh` | 手动控制 | `{}` → 同 `/state` 的最新快照。立即尝试一次 `?` 与 `diagnose` 轮询（指令持有设备锁时安全跳过返回缓存） | 409 未连接 |
| GET | `/api/manual/carvera/ports` | 手动控制、通讯配置、流程编排 | → `{driver_available, ports: [{device, description, hwid}], makera, auto_port, auto_reason, usb_devices: [{name, device_id, service}]}`。`makera` 是按描述/硬件 ID 识别到的 MakeraZ1 串口（没有为 `null`）；`auto_port`/`auto_reason` 是“串口号留空时”最终会用的口与原因；`usb_devices` 是 Windows 上名字含 Makera 的 USB 设备（整机 MakeraZ1 是 WinUSB、没有 COM 口，页面据此提示改用 USB 直连）。只枚举不连接 | — |
| GET | `/api/manual/carvera/discover` | 手动控制 | `?timeout_ms=`（默认 3000）→ `{devices: [{name, ip, port, busy}]}`（UDP 3333 广播发现） | 422 `UDP 发现设备失败：…` |
| POST | `/api/manual/carvera/execute` | 手动控制 | `{operation, params?: {}}` → `{ok, operation, result}`。只在已连接的会话上执行，不会自动建连。手动会话层增加：单条指令互斥忙门禁（jog 等立即报「设备忙」）、`jog`/`move` 的 Alarm 与 XYZ 软限位下发前预检、`estop` 走 `0x18` 实时直写不等长指令锁。`operation="raw"` 下发文本指令（`{command}`）；`operation="raw_frame"` 按固件收包格式校验后原样下发完整帧（`{frame: HEX 文本}`，返回 `{sent, received: [{type, type_name, text, payload_hex, parsed?}], timeout_ms}`） | 409 `设备未连接…`；422 操作名 / 参数不合法、设备返回错误、帧校验失败 |
| POST | `/api/manual/carvera/frame` | 手动控制 | `{mode: text\|hex, data}` → `{ok, mode, frame_hex, length, type, type_name, payload_hex, payload_text}`。**只解析不下发、不需要连接**：`text` 按 0x8668 格式自动组帧（单字节指令 0xA1 / 多字节 0xA2，XMODEM CRC16）；`hex` 解析完整帧并校验帧头/长度/帧尾/CRC16 | 422 指令为空、HEX 不合法、CRC/帧尾校验失败 |
| GET | `/api/manual/carvera/comm-log` | 手动控制或通讯配置 | `?limit=`（默认 200）→ `{entries: [{time, direction, summary, detail}], total}`。内存里的最近 500 条 | — |
| DELETE | `/api/manual/carvera/comm-log` | 手动控制或通讯配置 | → `{message}` | — |
| GET | `/api/protocols/carvera/files` | 手动控制、流程编排或通讯配置 | `?path=`（默认 `/sd/gcodes`）→ `{path, entries: [{name, raw, directory, size, date, path}]}` | 422 `设备路径必须以 /sd 开头` |
| GET | `/api/manual/carvera/files` | 手动控制 | `?path=`（默认 `/sd/gcodes`；末尾 `/` 与不带开头 `/` 的写法会被规范）→ `{path, entries: [{name, raw, directory, size, date, path}]}`，手动页「文件」标签的文件管理器用。**只用当前手动连接**：没连接回 409，不会像 `/api/protocols/carvera/files` 那样拿通讯配置页保存的配置临时建连 | 409 `设备未连接…`；422 `设备路径必须以 /sd 开头` / `设备路径不能包含 ..` / 设备打不开目录（`设备返回错误：…`）/ 设备正忙（文件传输占用设备） |
| POST | `/api/manual/carvera/files/upload` | 手动控制 | `?path=`（目标目录，默认 `/sd/gcodes`）`&name=`（设备端文件名，只取最后一段）`&timeout_ms=`（握手 / 单帧阶段超时，默认 30000）→ `{ok, path, size, result}`。**请求体是文件原始字节**（同 `/api/firmware/upload`，不走 multipart），单文件上限 64 MB；内容先落服务端临时目录，再用手动会话的 `upload_file` 传给设备，传完即删。设备上的同名文件会被直接覆盖（是否覆盖由页面在上传前弹窗确认）。**接口返回前会等设备回 `Info: upload success`**：固件是先回 0xB4、再 `fclose` 落盘、最后才打印这一行，0xB4 时目录里还没有这个文件；等待预算按文件大小 1~10 秒，没等到按收齐处理，`result.finalized`（`true` / `false`）标明是否等到——返回后紧接着列目录即可看到文件 | 409 未连接（传输中途断开同样回 409）；413 超过 64 MB；422 空文件 / 文件名不合法（点开头，或含 `/ \ : < > " \| ? *` 与控制字符）/ 目标目录不合法 / 设备拒绝（忙、目录不可写、Alarm 等 `upload_file` 原有报错） |
| GET | `/api/local-files` | **仅管理员** | `?path=`（空 = 盘符 / 根目录）→ `{path, parent, entries: [{name, path, directory, size}]}`，目录在前，最多 500 条。它能枚举服务器上任意目录，不开放给普通功能角色（固件登记、烧录工具路径等页面选服务器文件时由管理员操作） | 403；422 `目录不存在或不可访问：…` |

## 7. 固件与烧录后端

| 方法 | 路径 | 权限 | 请求 → 返回 | 错误 |
| --- | --- | --- | --- | --- |
| GET | `/api/firmware` | 固件烧录、烧录台 | → `固件[]`（**同名固件的全部版本各一条**，`active: true` 是当前版本；Intel HEX 带 `start_address`/`end_address` 地址范围，用于区分引导程序/应用；.bin 无）。固件以文件名为身份做版本管理：同名重新登记 = 新增版本条目，旧版本与文件保留 | 409 `…请修复或移除固件仓目录下的 firmware.json 后重试`（清单损坏） |
| POST | `/api/firmware` | 固件烧录 | `{source: 工作站本地路径(≤500), version(≤64), product_model?, component?, description?, set_active?（默认 true）}` → 201 `固件`。复制进固件仓（内容寻址 `blobs/<sha256><扩展名>`，同内容同扩展名去重）并记录 SHA-256；同名同内容 = 只更新那条登记的元信息不另增历史；**版本号唯一**：同名同版本号已被另一份内容占用时拒绝（改标签也不能占用）；`set_active=false` 只入库不动当前版本 | 422 文件不存在 / 版本为空 / `版本号已存在：…` 等 |
| POST | `/api/firmware/upload` | 固件烧录 | 请求体 = 固件原始字节（≤ 256 MB）；查询参数 `name`、`version` 必填，`product_model`、`component`、`description`、`set_active`（默认 true）可选 → 201 `固件`。`component` 按本机部件名单校验（固件页「部件管理」维护；主服务端上自由填写，终端按各自名单过滤——名单里的原样入库，名单外按通用）。版本号唯一约束同 `POST /api/firmware` | 422 `固件文件名不能为空` / 版本缺失 / 超过上限 / `版本号已存在：…` / 部件不在名单 |
| POST | `/api/firmware/{name}/verify` | 固件烧录 | → `{ok, message, firmware}`。文件存在且 SHA-256 与登记一致才算通过。参数可以是固件名（校验**当前版本**）、条目 ID 或 `名称@版本`（校验钉住的版本） | 422 固件不存在 / 文件缺失 / 校验和不符 |
| POST | `/api/firmware/{entry_id}/activate` | 固件烧录 | → `{ok, message, firmware}`。把一个历史版本设回当前版本（回滚）：流程与烧录台里没钉版本的引用从此烧这一版 | 404 `固件未登记：…` |
| DELETE | `/api/firmware/{name}` | 固件烧录 | → `{ok, message, firmware, removed[]}`。按条目 ID 或 `名称@版本` 删**单个版本**；按裸固件名删该固件名的**全部版本**。删掉当前版本且还剩其他版本时，当前版本自动移到剩余最新的一版（消息里说明）。历史 flash_records 保存快照，删除不影响追溯 | 409 `固件 … 正被流程引用（…）`（钉住被删版本、或按名引用当前版本/整固件）/ `有 N 条排队/执行中的烧录任务正在使用`；404 `固件未登记：…` |
| GET | `/api/firmware/components` | 固件烧录、烧录台 | → `{components: 部件名[], usage: {部件: 引用数}}`。固件部件名单（固件页「部件管理」维护，存 settings）与各部件在固件仓里被多少个版本引用；登记/筛选/烧录台分组的下拉数据源。主服务端控制台的 `/api/firmware` 提供同路径同形的部件接口（写操作要有固件管理功能，写动作进控制台操作日志；改名只跟随主服务端清单，各终端已登记的部件是它们自己的口径） | 401 / 403 |
| POST | `/api/firmware/components` | 固件烧录 | `{name(≤64)}` → 201 `{ok, message, components}`。追加部件到名单末尾（名字按 trim 后入库）；`通用` 是未指定部件的展示口径，不能作为部件名 | 409 部件已存在；422 名称为空 / `通用` 保留字 |
| PUT | `/api/firmware/components/{name}` | 固件烧录 | `{name: 新名(≤64)}` → `{ok, message, components}`。部件改名：固件仓里引用该部件的版本条目一并更新（消息里说明改了几条） | 404 部件不存在；409 新名已存在；422 名称为空 / `通用` 保留字 |
| DELETE | `/api/firmware/components/{name}` | 固件烧录 | → `{ok, message, components}`。从名单删除部件；仍有固件版本登记在该部件下时拒绝，先修改这些固件的部件或删除固件 | 409 `正被 N 个固件版本使用`；404 部件不存在 |
| GET | `/api/flashers` | 固件烧录、烧录台 | → `[{name, description, driver_available}]`（simulator / esptool / pyocd / forge_writer / flashmagic / cc2530 / jlink / external_tool） | 401 / 403 |
| GET | `/api/flasher/profiles` | 固件烧录、烧录台、流程编排 | → `{default: 通道名, profiles: [{name, backend, config}]}`（烧录通道：流程 flash 动作按名字选用；**通道不保存串口**，串口在烧录台每行或流程动作的 `serialport` 里运行时指定；旧配置里的 `serialport`/`port` 仍兼容） | 401 / 403 |
| PUT | `/api/flasher/profiles` | 固件烧录、烧录台 | `{default, profiles: [{name(≤40), backend, config?}]}` → 同结构；整体保存，名字唯一、backend 必须在注册表内、default 必须在列表里；旧 `flasher` 键同步默认通道 | 422 `烧录通道配置…`（名字重复/后端不支持等） |
| GET | `/api/flasher/config` | 固件烧录 | → `{backend, config}`（视图 = 通道配置里的默认通道，兼容旧字段） | 401 / 403 |
| PUT | `/api/flasher/config` | 固件烧录 | `{backend, config?: 参数对象}` → `{backend, config}`；同步成通道配置的默认通道（兼容旧接口） | 422 `不支持的烧录后端：…` |
| POST | `/api/flasher/test` | 固件烧录 | `{backend, config?}` → `{ok, message}`。用请求体里的参数探测，不保存 | 422 `不支持的烧录后端：…` |
| GET | `/api/serial-ports` | 固件烧录、烧录台、通讯配置、手动控制、老化测试 | → `[{device, description, hwid}]`（本机串口枚举，不连接） | 409 缺 pyserial |
| GET | `/api/flash-bench` | 烧录台 | → `{rows: [{uid?, backend, param, product, firmware, sn, target, config, options}], row_job_ids: [(int\|null)], revision, client_id, exists, updated_at?}`。烧录台上次保存的工位、每行参数、任务级烧录选项与各工位绑定的任务 ID；`revision` 为服务端单调递增版本号，`exists=false` 表示从未保存（`rows=[]` 空状态与从未保存可区分） | 401 / 403 |
| PUT | `/api/flash-bench` | 烧录台 | `{rows: [...] (≤64), row_job_ids?: [(int\|null)] (≤64), base_revision?, client_id?}` → 保存后的状态 + `revision` + `updated_at`。整体保存烧录台状态；带 `base_revision` 时原子比较当前版本，不一致返回 409（`detail.code="flash_bench_conflict"`，`detail.state` 带服务端最新快照），防止旧防抖/卸载请求晚到覆盖新工位；不带 `base_revision` 兼容旧调用方直接覆盖 | 409 `base_revision` 冲突；422 超过 64KB |
| POST | `/api/flash-jobs` | 烧录台（手动自定义 `external_tool` 命令另需固件管理/管理员权限） | `{items: [{profile? 或 backend?+config?, firmware, sn?, target?, product_model?, options?}] (1–32), station?}` → 201 `任务[]`。烧录台批量提交：行内手动烧录传 `backend` + 本行 `config`（串口随任务保存在 `flash_jobs.config_json`，不会写进通道），按命名通道提交只传 `profile`；`product_model` 为产品主索引（烧录台行选产品随任务/追溯记录留痕，固件登记的产品与所选不一致时拒绝，通用固件放行）；`options` 为任务级烧录选项（见下方「烧录任务」，不传走默认），随任务存 `flash_jobs.options_json` 并在执行时与后端默认合并；每条任务独立执行，并行上限 = 设置 `flash_job_parallel`；提交前校验通道/固件/串口占用 | 409 `烧录通道…不存在` / `固件未登记` / `未选择串口` / `串口 … 正被 … 占用` / `同一批里被选了两次`；422 `固件 … 登记的产品是 … 与所选产品 … 不一致` |
| GET | `/api/flash-jobs/active` | 烧录台 | → `任务[]`（QUEUED/RUNNING，烧录台轮询进度） | 401 / 403 |
| GET | `/api/flash-jobs` | 烧录台 | 查询参数 `limit`（默认 50，≤200）→ 最近完成的 `任务[]`（按完成时间倒序，含失败与取消） | 401 / 403 |
| GET | `/api/flash-jobs/{job_id}` | 烧录台 | → 单条 `任务`。按 ID 精确查询，不受最近历史条数截断影响，烧录台工位卡片轮询据此钉住已完成进度 | 404 任务不存在 |
| POST | `/api/flash-jobs/{job_id}/cancel` | 烧录台 | → `任务`。只能取消还在排队的任务（RUNNING 不支持中断，防半砖） | 409 `任务 #… 已在执行…` / `不存在` |
| DELETE | `/api/flash-jobs/{job_id}` | 烧录台 | → `{ok, message, job}`。从烧录台历史删除一条已结束的任务；flash_records 追溯保留 | 409 排队/执行中 / 不存在 |
| DELETE | `/api/flash-jobs` | 烧录台 | → `{ok, cleared, message}`。清空全部已结束的历史任务行；flash_records 追溯保留 | 401 / 403 |
| GET | `/api/flash-records` | 烧录台 / 报告中心 / 固件烧录 | 查询参数 `sn`（模糊）、`product`（产品型号精确；`-` = 通用/未指定）、`ok`（`1`/`0`）、`date_from`/`date_to`（本地日期）、`limit`（≤200）、`offset` → `{total, items}`；item 含 SN/产品/固件/版本/SHA-256/后端/结果/耗时/完成时间/`has_log`（自动编号的 SN 形如 `AUTO-000001`） | 422 日期或结果筛选值无效 |
| GET | `/api/flash-records/export.csv` | 同上 | 同筛选条件 → CSV（带 BOM，Excel 可直接打开） | 422 |
| GET | `/api/flash-records/{record_id}/log` | 同上 | → 该条记录的厂商工具完整日志（text/plain 下载）；升级前的老记录没有日志文件 | 404 记录不存在 / 没有日志 / 日志文件已被清理 |
| DELETE | `/api/flash-records/{record_id}` | 同上 | → `{ok, message, record}`。删除一条烧录记录（烧录台追溯页单条删除）；只删终端本地，已同步到主服务端（Hub）的副本保留；记录引用的工具日志文件一并清理 | 404 记录不存在 |
| DELETE | `/api/flash-records` | 烧录台（`reports` / `firmware` 角色只读不可删） | 查询参数同 `GET` 的筛选部分（`sn`/`product`/`ok`/`date_from`/`date_to`）→ `{ok, cleared, message}`。按筛选条件批量删除，**不带筛选参数 = 删除全部**（页面有二次确认）；只删终端本地，Hub 副本保留 | 422 日期或结果筛选值无效 |

**固件**：`{id, name, version, active?, product_model, component?, description, size, sha256, stored_name?, registered_at, start_address?, end_address?}`（校验接口的返回里另带 `path`）。`id` 是版本条目标识：烧录任务提交即钉住 ID，登记新版本/切换当前版本不影响已提交任务。

**烧录任务**：`{id, profile, backend, firmware_name, firmware_id, firmware_version, firmware_sha256, sn, target, station, operator, status(QUEUED/RUNNING/OK/FAIL/CANCELLED), progress(0–100), message, details, options, created_at, updated_at, finished_at}`。`options` 为任务级烧录选项 `{erase, verify, reset, timeout_ms?}`（布尔项缺省按 true；`timeout_ms` 缺省/非正数不生效，由后端配置或按固件大小估算；保存时与默认值合并，原样随任务下发）。提交时把选中的固件版本钉成 `firmware_id`：执行按 ID 解析（老任务为空按名称回退），排队期间登记新版本/切换当前版本不偷换这一单要烧的内容。完成的任务（含失败）同步写一条 `flash_records`（`run_id` 为空、`item_path` 为 `flash-job:<id>`），报告中心按 SN 可追溯。

## 8. 系统设置与 MES

| 方法 | 路径 | 权限 | 请求 → 返回 | 错误 |
| --- | --- | --- | --- | --- |
| GET | `/api/settings` | 登录即可 | → 设置对象（20 个字段，见下） | 401 |
| PUT | `/api/settings` | 管理员 | 设置对象里**要改的字段**（支持部分更新，可写 18 个；`firmware_components` 走固件部件接口、`auth_secret`/内部态不开放）→ 更新后的设置对象。`station_id` / `operator` / `sn_pattern` 必填项 strip 后不能为空（纯空白按 422 拒收） | 422 取值越界 / `终端工位不能为空` 等 / `SN 正则表达式无效：…` / 正则有灾难性回溯风险 |
| GET | `/api/mes/config` | MES 集成 | → `{endpoint, method, timeout_seconds, headers, idempotency_header, payload_mode, payload_mapping, repeat_test_guard: {enabled}, master_data: {mode, simulator_enabled, products: {url, method, headers, items_path, field_map, enabled}, stations: {…}}}` | 401 / 403 |
| PUT | `/api/mes/config` | MES 集成 | `{config: 同上结构}` → 保存后的配置 + `purged_simulator`（关闭模拟数据时清掉的模拟同步行条数，未清理为 0）。`master_data.simulator_enabled`（默认 true）关闭后模拟器不能同步，保存时自动清掉模拟器同步来的产品/工站行（本地行与 HTTP 同步行不动）；`repeat_test_guard.enabled`（默认 true）关闭后扫码 / 开始测试不再拦「已合格」与复测次数上限（任何 SN 可用任意流程反复测试） | 422 地址 / 方法 / 超时 / 报文模式不合法 / `simulator_enabled 必须是布尔值` / `repeat_test_guard.enabled 必须是布尔值` |
| GET | `/api/mes/preview` | MES 集成 | → `{event, idempotencyKey, data: 报告}`。用最新一份报告（没有就用内置示例）渲染，不发送 | — |
| GET | `/api/mes/products` | 登录即可 | `?include_disabled=`（默认 true）→ `{mode, simulator_enabled, last_sync, items: 产品[]}` | 401 |
| GET | `/api/mes/stations` | 登录即可 | `?include_disabled=` → `{mode, simulator_enabled, last_sync, items: 工站[]}` | 401 |
| POST | `/api/mes/sync` | MES 集成 | `{target?: "products"\|"stations"\|"both"}`（默认 both）→ `{products: {total, added, updated, disabled, synced_at}, stations: {…}}`。只同步一项时只有那一个键 | 422 `target` 不合法 / 模拟数据已关闭；502 上游同步失败 |
| POST | `/api/mes/products` | MES 集成 | `{code?, name?, spec?, enabled?}` → 201 `{message, item: 产品}`。本地产品 | 409 `编号已存在：…`；422 `编号不能为空` / `名称不能为空` |
| PUT | `/api/mes/products/{code}` | MES 集成 | 只更新请求里带上的字段：本地行可发完整对象，也可只发 `{enabled}` 启停；MES 同步来的行只能改 `enabled` | 404 `编号不存在`；422 `名称不能为空` / `MES 同步的数据仅支持启用/停用…` |
| DELETE | `/api/mes/products/{code}` | MES 集成 | → `{message}` | 404；409 `该数据来自 MES 同步，不能本地删除…`；409 `产品 … 仍被 N 个流程引用，不能删除：…` / `产品 … 仍被工站 … 绑定，不能删除`（被未删除的流程或工站引用时拒绝） |
| POST | `/api/mes/stations` | MES 集成 | `{code?, name?, line?, station_type?, enabled?}` → 201 `{message, item: 工站}` | 409 `编号已存在`；422 |
| PUT | `/api/mes/stations/{code}` | MES 集成 | 只更新请求里带上的字段（同产品） | 404；422 同产品 |
| DELETE | `/api/mes/stations/{code}` | MES 集成 | → `{message}` | 404；409 同产品 |

**设置对象**：`station_id`（终端工位）、`operator`（默认操作员）、`sn_pattern`（SN 正则）、`auto_upload`（报告完成后自动上传 MES）、`report_save_dir`（测试报告本地归档目录：每次正式测试结束自动把报告存成 PDF 文件，合格与不合格都保存，按「产品型号_SN_测试结束时间」命名、分 PASS / FAIL 子目录存放；相对路径按数据目录解析，空 = 关闭）、`max_retests`（失败复测上限 0~20）、`auto_start`（扫码即测）、`max_parallel_tests`（最大并行测试数 1~32，默认 8：全部工位同时 RUNNING 的运行总数上限）、`flash_job_parallel`（烧录台并行数 1~16，默认 4：同时执行的手动烧录任务上限）、`flash_stall_timeout_s`（烧录卡死判定秒数 30~3600，默认 180：连续无进度回调判失败）、`update_auto_check`（在线更新后台自动检查新版本，默认开）、`firmware_components`（固件部件名单，走 `/api/firmware/components` 维护）、`aging_keep_days`（老化“通过”轮次保留天数，0 = 不清理）、`auto_backup`、`backup_interval_hours`（1~720）、`backup_keep`（1~100）、`audit_keep_days`（操作日志保留天数）。烧录台工作台另有内部键 `flash_bench_state`，不在本接口返回里。

**产品** `{code, name, spec, source: "mes"|"local", enabled, synced_at, updated_at}`；**工站** `{code, name, line, station_type, source, enabled, synced_at, updated_at}`。`source` 是数据来源：`mes` = HTTP 同步来的（只能改启停用），`local` = 本地维护的（前端显示为「MES」「本地」）。

## 9. 生产测试与单步调试 `/api/test-runs`

| 方法 | 路径 | 权限 | 请求 → 返回 | 错误 |
| --- | --- | --- | --- | --- |
| POST | `/api/test-runs/scan` | 生产测试（正式测试的预检；“流程编排”权限不能借它跑正式测试） | `{sn(≤128), script_id, station?}` → `{sn, product_model, can_start, report, active_run_id, attempt, max_attempts, message}`。`station` 是执行台选的工站，不传用终端工位。不写运行记录。**合格与复测按「SN + 流程」判定**：`report` 只带本流程最近一份报告（给“查看已有报告”用），`attempt` / `max_attempts` 也只数本流程；MES 配置关掉 `repeat_test_guard` 时这两条不拦截，`max_attempts` 返回 0（表示不限） | 404 流程不存在或已停用；422 `SN 格式不符合规则：…`；500 SN 规则本身配置错了，或规则有回溯风险（只有升级前保存的规则才会走到这里，提示去系统设置里简化）。SN 已绑定别的产品型号时 `can_start: false`，`message` 说明已绑型号（绑定只在首次扫码建立，不会被改写） |
| POST | `/api/test-runs` | 正式测试需要生产测试；带 `debug` 时必须流程编排 | `{sn, script_id, station?, operator?(兼容保留，实际取登录用户), ask_on_fail?, debug?: {mode?: "breakpoint"\|"only"\|"from", breakpoints?: [节点ID], target?: 节点ID, step_unit?: "item"\|"action", action_breakpoints?: ["节点ID#动作序号"]}}` → **201** `运行详情`（状态 RUNNING）。创建后立即返回，之后轮询运行详情。`debug.mode` 省略时是 `breakpoint`（从头执行、按断点暂停）；`only` 只执行 `target` 一个测试项；`from` 跳过 `target` 之前的测试项、从它开始执行到结束（`only`/`from` 必须带 `target`，且目标必须在流程里）。`debug.step_unit` 是「单步」的初始粒度：省略 / `item` 按测试项，`action` 按动作（`only`/`from` 以 `action` 启动才有暂停点：先停在目标测试项前，逐动作执行；不带动作为 `item` 时执行完自动结束）；`debug.action_breakpoints` 是动作断点（写成 `节点ID#动作序号`，序号从 0 起、与该测试项 `actions` 的下标一致；仅 `breakpoint` 模式可用），「继续」运行到这些动作前暂停。`ask_on_fail: true`（生产执行台发起时默认带）：未勾 `retry_ask` 且 `on_fail=stop` 的测试项失败、后面还有测试项时弹 `continue_ask` 询问是否继续后续测试；调试运行忽略该字段。**多工位并行**：不同工位的运行同时在跑（上限见工位策略 `max_parallel_tests`），同一工位同时仍只有一台 | 404；422 `请先扫描并绑定 SN，再开始测试`（正式测试必须先扫码）；422 `debug.mode 只能是 breakpoint / only / from` / `只执行/从选中步骤执行时必须指定 debug.target（测试节点 ID）` / `调试目标测试项 X 不在流程里` / `debug.step_unit 只能是 item（按测试项）/ action（按动作）` / `动作断点 只在断点单步模式（debug.mode = breakpoint）下可用` / `动作断点 X 不合法：应写成 测试节点ID#动作序号，且测试项要在流程里` / `动作断点 X 超出该测试项的动作数量（共 N 个，序号从 0 起）`；403 `单步调试需要流程编排功能权限`；403 `正式测试需要生产测试功能权限`；409 `该 SN 在本流程已测试合格…` / `该 SN 在本流程复测次数已用完…` / `该 SN 已绑定产品型号 X，与当前流程的产品 Y 不一致…` / `当前工位有测试正在执行` / `当前工位有单步调试尚未结束（SN …）…` / `该 SN 正在其他工位（X）测试中…` / `已达最大并行测试数（N/M）…` / `已有调试运行在进行（SN …）…` / `该流程绑定工站 X，与所选测试工站 Y 不一致…` / `无法开始测试：…正被…占用` |
| GET | `/api/test-runs/active` | 生产测试或流程编排 | → `运行详情[]`（**列表**，全部工位的活动正式运行，按开始时间倒序）。多工位并行时一台电脑只取自己工位的那条，**调试运行不在内** | — |
| GET | `/api/test-runs/debug-active` | 流程编排 | → 未结束的调试运行详情，或 `null`。流程编排页刷新后找回调试窗口用 | 401 / 403 |
| GET | `/api/test-runs/{run_id}` | 生产测试或流程编排 | → `运行详情`。执行中前端每 450 ms 轮询一次。调试运行详情里的 `debug.actions`（当前测试项的动作列表，属于流程内容）只带给有「流程编排」权限的调用方，其余账号为空列表。新增 `run_kind`（`FULL`/`PARTIAL`）、`chain_root_run_id`、`chain_seq`、`scope`（补测范围摘要，不含继承上下文原值）；当本次为局部补运行时 `chain` 返回完整链有效结果对象，否则为 `null` | 404 运行不存在 |
| POST | `/api/test-runs/{run_id}/partial-plan` | 生产测试（`{run_id}` 可为补测链根或任一子运行 ID） | `{mode: "only"\|"from"\|"selected", target_item_id?, item_ids?: [测试项item_id], include_prerequisites?: bool=false, inherit_variables?: [变量名]}` → 范围与预检计划 `{chain_root_run_id, mode, target_item_id, target_name, target_index, items: [{item_id, node_id, name, sequence, index, origin, effective_status}], resolved_item_ids, resolved_node_ids, prerequisite_item_ids, prerequisite_names, skipped_count, missing_variables: [{variable, producer_item_id, producer_item_ids, producer_name, message}], inherit_candidates: [{variable, value, source_run_id, source_item_id, source_time}], inherited_variables, passed_rerun_count, out_of_scope_untested_count, closing_item_missing, warnings, hardware_checks: [{code, ok, blocking, message}], before_summary, after_if_pass, can_start, block_reasons}`。只计算不写库；`include_prerequisites=true` 自动补齐缺失变量的前序生产者闭包；`inherit_variables` 只从链历史 `context_json` 取值（忽略客户端传值） | 403 无生产测试权限；404 运行或链根不存在；422 根为调试运行、mode/目标不合法或 selected 为空 |
| POST | `/api/test-runs/{run_id}/partial` | 生产测试（操作员默认可执行 `only/from/selected`） | `{mode: "only"\|"from"\|"selected", target_item_id?, item_ids?: [], include_prerequisites?: bool=false, inherit_variables?: [变量名], confirm_hardware: bool（必须为 true）, reason?: string(≤500)}` → **201** `运行详情`（`run_kind='PARTIAL'`、`debug=0`，带 `scope` 与完整 `chain`，复用原 450 ms 轮询与 `/stop`）。使用根运行 `script_snapshot_json` 快照，`chain_root_run_id` 指向根运行，`chain_seq` 递增；服务端重算范围、变量依赖和硬件只读预检，事务内复检工位/同 SN 互斥与补测上限。部分补测自身 PASS 只代表本次范围：链仍 `INCOMPLETE` 时生成 `PARTIAL` 报告（不单独自动上传 MES、不提前同步 Hub、不计 FPY/复测次数）；链首次全部闭环为 `PASS` 时生成完整合并报告（`report_kind='CHAIN'`，含全部有效项与 `supersedes_report_nos`）并沿用 `auto_upload`、PDF 归档与 Hub 同步 | 403 无生产测试权限；404 运行不存在；422 `confirm_hardware` 未勾选 / 变量依赖未解决 / 目标或范围非法 / 根已合格或调试运行；409 补测链已闭环（`chain_closed_at`）/ 链内或同工位正在运行 / 达局部补测上限（设置键 `partial_retest_limit`，默认 10）/ 硬件只读预检阻断（Alarm、通讯异常或资源冲突） |
| GET | `/api/test-runs/{run_id}/chain` | 生产测试（`{run_id}` 可为链内任意运行 ID） | → 补测链 `ChainInfo` `{root_run_id, chain_root_run_id, sn, station, operator, script_id, script_name, script_version, root_status, root_report_id, root_report_no, closed_at, effective_status: "PASS"\|"FAIL"\|"INCOMPLETE"\|"RUNNING", latest_run_status, latest_run_kind, active_run_id, partial_count, total_required, passed, failed, untested, skipped, runs: [各次运行与报告摘要], items: [按每项最新真实执行结果聚合的完整视图（含 untested、in_scope_current、source_run_kind、execution_count 等）]}`。从未执行占位（`PENDING` 或 `FAIL` 且 `attempts=0` 含“未执行”）不覆盖历史已测结果 | 403 无生产测试权限；404 运行或链根不存在 |
| POST | `/api/test-runs/{run_id}/debug` | 流程编排 | `{command: "continue"\|"step"\|"step_action"\|"stop"}` → `运行详情`。`continue` 继续到下一个断点（测试项断点或动作断点）或结束；`step` 执行下一个测试项（整项跑完）后暂停；`step_action` 只执行下一个动作后暂停（单步粒度切到按动作，`step` 切回按测试项）；`stop` 中止调试。前三条只在**调试暂停中、且没有待执行的命令**时受理——返回 200 的命令一定会被执行。`stop` 运行中随时受理：立即生效（不等当前测试项跑完），已受理、执行线程还在收尾时再点幂等受理（状态里 `aborting: true`）。以 `step_unit: "action"` 启动的 `only`/`from` 同样有暂停点；没勾逐动作暂停的 `only`/`from` 没有暂停点，只受理 `stop`。调试中止按「调试已手动中止」收尾，调试运行不生成报告 | 403；409 `该调试运行当前不受理命令（已结束、已中止或命令交接中）`（没暂停、已结束、上一条还没被执行） |
| POST | `/api/test-runs/{run_id}/stop` | 生产测试或流程编排 | → `运行详情`。操作员手动停止一次执行中的测试（生产执行台「停止测试」按钮，设备动作异常时用）：与人工弹窗上的「终止测试」同一套终止机制——置终止标记并唤醒待处理弹窗，正在执行的设备动作返回（或超时）后运行按“人为终止”落库，整体判 FAIL 并照常生成报告（占一次复测次数）。已受理、执行线程还在收尾时再点幂等受理（运行详情 `aborting: true` 表示终止已受理还没收尾完） | 404 运行不存在；409 `单步调试请在流程编排页里中止` / `该测试已结束，无需停止` |
| POST | `/api/test-runs/{run_id}/jog` | 生产测试或流程编排（同 `/api/test-runs` 通配规则） | `{interaction_id, command: "status"\|"move"\|"unlock"\|"home"\|"resume"\|"hold", params?}` → `{ok, status}`。通用 `manual_jog` 弹窗（手动点动调节）打开期间，复用本次运行的设备连接做点动（`params`：`axis`、`distance`（单次绝对值 ≤50mm）、`feed`）与状态/解锁/回零/恢复/暂停；弹窗关闭后失效 | 404 运行不存在；422 弹窗不存在或已关闭 / 超软限位 / 非 Idle 状态拒绝点动 / 设备执行失败 |
| POST | `/api/test-runs/{run_id}/interaction` | 生产测试或流程编排（弹窗等谁，谁就能确认；产线操作工不需要流程编排权限） | `{interaction_id, action: "confirm"\|"input"\|"camera_view"\|"abort"\|"retry"\|"skip"\|"retry_ask"\|"continue", value?}` → `运行详情`。受理员工在人工确认 / 人工输入 / 失败询问弹窗上的操作：`confirm` / `camera_view` 确认继续；`input` 提交输入值——非文本模式 `value` 必须是 JSON 数字（整数保持整数；按流程里配置的最小 / 最大值校验；是 / 否 按钮弹窗点「是」/「否」即提交 `1` / `0`），`input_mode="text"` 时 `value` 必须是字符串（去首尾空白、非空、最长 128 字符）；`retry` 重新测试此测试项；`retry_ask` / `skip` / `continue` 用于失败询问弹窗（重测 / 按失败策略 / 本项失败后继续后续测试）；`abort` 终止整次测试。**返回 200 的操作一定会被执行**（与调试命令同一套防丢规则）；并行分支里一处 `abort`，这次运行其余的弹窗一并终止 | 404 运行不存在；409 `该交互不存在或已被处理`（交互 ID 不属于这次运行、已被处理、已超时、上一条还没被执行）/ `该交互已受理，请等待执行`；422 `请输入数字` / `请输入有效数字` / `请输入文本内容` / `请输入内容（不能为空或全是空白）` / `输入内容过长（最多 128 个字符）` / `输入值不能小于 X` / `输入值不能大于 X` / `操作类型与弹窗不符`（弹窗继续等，改了重提） |
| POST | `/api/camera-inspect-frame` | 生产测试或流程编排 | `{profile: profile名称或内联对象, image_base64: JPEG/PNG图片的base64, overrides?: 按check名覆盖判据的对象}` → `{pass, suggest: 1\|0, judge: 1\|0, verdict: "PASS"\|"FAIL", verdict_label: "建议正常"\|"建议异常", summary, profile, profile_hash, passed_count, total_count, checks: [{name, label, pass, skipped, value, expected_text, text}], note, width, height}`。供 `camera_view` 实时画面弹窗周期性把浏览器**已拉到的当前帧**发给终端纯离线分析（numpy/OpenCV），在实时视频下方显示算法判定依据；不另连摄像头 WebSocket、不抢占 `/ws_video` 拉流，也不改变流程的 `input` / `assert` 判定。详见 [CAMERA_ALGORITHM.md](CAMERA_ALGORITHM.md) | 401 / 403；413 图片超过 10 MB；422 `image_base64 不是有效的 base64 字符串` / 图片解码失败 / profile 不存在或格式非法（在弹窗建议区显示原因，不影响继续看画面） |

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
  aborting,              // 终止已受理、还没落库收尾（「停止测试」点过、当前动作还没返回）；非终止中为 false
  debug,                 // 调试状态，见下；非调试运行为 null
  interactions,          // 待处理的人工交互弹窗，见下；没有待处理的为 []
  items: [{item_id, node_id, path, iteration, name, sequence, status, skipped, expected, actual,
           assertions: [{actual, operator, expected, pass, message}],
           attempts, duration_ms,   // duration_ms 不含等员工确认 / 输入的时间
           message,
           prints: [{label, value, attempt, snapshot?}],      // “打印变量”的输出（人工确认 / 人工输入也记在这里；camera_view 自动抓图带 snapshot: {path, filename, bytes}）
           started_at, finished_at}],
  controls,              // v2 控制流的执行轨迹
  flash_records          // 固件烧录记录
}
```

**测试项状态**：`PENDING` / `RUNNING` / `PASS` / `FAIL` / `SKIP`。`SKIP` 表示流程里把该项设为 `disabled: true`：没有执行、不计入合格判定（`skipped: true`，`attempts=0`、`duration_ms=0`，`message` 为「已屏蔽（流程设置）」）。

**调试状态** `{paused, paused_at, paused_action, mode: "step"|"continue", step_unit: "item"|"action", start_mode: "breakpoint"|"only"|"from", target, target_done, pausable, breakpoints: [步骤ID], action_breakpoints: ["节点ID#动作序号"], variables, prints: [{label, value, attempt, step}], actions_at, actions: [动作], action_results: {动作序号: 文本}, aborting, finished}`。`start_mode` 是执行范围（`breakpoint` 断点单步 / `only` 只执行选中步骤 / `from` 从选中步骤开始）；`target` 是 `only`/`from` 的目标测试节点 ID，`target_done` 表示目标是否真的执行到（`from` 可能被前置条件跳过，此时运行 `error` 会说明）。`paused_at` 是暂停位置（测试节点 ID）；`paused_action` 是暂停在测试项的哪个动作前（动作序号从 0 起），`null` 表示停在测试项边界——也就是第 1 个动作之前。`mode` 为 `step`（单步模式：每个粒度单位都停）或 `continue`（只停在断点）；`step_unit` 是「单步」的粒度：`item` 按测试项、`action` 按动作，由最近一次 `step` / `step_action` 决定（开始调试时取 `debug.step_unit`）。`pausable` 表示这次调试有没有暂停点：断点模式恒为 `true`；`only`/`from` 默认 `false`（执行完自动结束，没有单步 / 继续命令），以 `step_unit: "action"` 启动时为 `true`。`breakpoints` / `action_breakpoints` 是测试项断点与动作断点。`actions_at` / `actions` 是最近进入的测试项节点 ID 与它的动作列表（取自调试运行的流程版本，不是编辑中的草稿），`actions` 只带给有「流程编排」权限的调用方，其余账号为 `[]`；`action_results` 是暂停所在的那次尝试里已执行动作的结果摘要（如 `{"0": "1"}`：有产出变量的动作取变量值，设备收发 / 操作取最近一次设备结果 `last_response`，等待 / 下发 / 断言 / 人工确认给出「已等待 N ms」这类说明；重试或换测试项后清空）。`variables` 暂停时是即将执行的那个测试项 / 动作**执行前**的变量，每个动作、每个测试项执行完立刻刷新为执行后的值；调试暂停的时间**不计入**测试项的 `timeout_ms` 时限与 `duration_ms`。调试结束后仍返回最终状态（`finished: true`）。被跳过的 v1 测试项保持 `PENDING`，`message` 为「未执行（调试：…）」。

**人工交互**（流程里的 `confirm` 人工确认 / `input` 人工输入数值 / `camera_view` 摄像头实时画面动作，以及测试项失败询问弹窗）`interactions: [{id, run_id, kind: "confirm"|"input"|"camera_view"|"retry_ask"|"continue_ask", message, detail?, item_path, on_fail?, unit, min, max, input_mode?, timeout_ms, created_at, diagnostics?, diagnostics_params?}]`。`retry_ask` = 测试项勾了「失败后询问是否重测」；`continue_ask` = 运行带 `ask_on_fail: true`、测试项 `on_fail=stop` 且后面还有测试项，失败后询问是否继续后续测试；失败询问弹窗带 `on_fail: "stop"|"continue"` 供前端显示按钮文案。`diagnostics` 可选：仅当测试项勾选了 `diagnostic_params` 且当前测试项的通讯项是 Carvera 协议时带上设备诊断快照 `{status, diag, updated_at, error?}`（`status` 为 `?` 状态查询的解析结果、`diag` 为 `diagnose` 的解析结果，等待弹窗期间每秒刷新；`error` 是读取失败的说明，只用于弹窗提示，不拦截流程）；未勾选诊断参数或其它协议不带该字段（也不查询设备诊断）。`diagnostics_params` 可选：测试项编辑时勾选的诊断参数 key 列表（如 `["monitor:estop", "info:rssi"]`，对应 `control:`/`monitor:`/`info:` 分组；勾选整个设备诊断状态或整个分组时展开为该范围内的全部 key）；未配置时不带该字段，弹窗不显示设备诊断区。执行线程停在动作上等员工操作，前端轮询到非空列表就弹窗（必须操作才继续），处理完用 `POST …/interaction` 受理。`message` 里的 `${变量}` 已替换成当时的值，`detail`（动作配置了折叠详细说明时出现，`${变量}` 同样已替换；≤2000 字）由前端默认折叠在「查看详细说明」里；两者都可能含轻量高亮标记（`**强调**` / `[颜色]文字[/颜色]`，由前端按纯文本分段渲染，不是 HTML）。`min` / `max` / `timeout_ms` 为 `null` 表示没配置（不限制 / 一直等）。`input` 弹窗另带 `input_mode`：流程里显式配置的弹窗形式（`"yes_no"` 是 / 否 按钮 / `"number"` 数值输入框 / `"text"` 文本输入框），没配置为 `null`，由前端按范围、单位、提示文字自动判断（规则见[控制流说明](CONTROL_FLOW.md)）；是 / 否 按钮提交的就是 `action: "input"` 加 `value: 1`（是）/ `0`（否），`input_mode="text"` 时提交字符串 `value`（最长 128 字符）。`camera_view` 弹窗确认后执行端自动抓一帧保存，往该项 `prints` 追加带 `snapshot` 的 `自动抓图` 记录（不影响人工判定，失败只记打印；动作 `save_snapshot: false` 可关闭）。前端弹窗在发确认请求前先关闭实时流并等 500ms 让设备释放单观众会话；后端非仿真再按 `snapshot_settle_ms`（默认 400ms）短等后对取流/握手阶段失败按 `snapshot_retries`（默认 2 次，退避 800ms）重抓（TCP 未连上不重试），抓图与重试耗时均计入暂停预算、不占测试项 `timeout_ms` 与 `duration_ms`。配了 `timeout_ms` 时 `created_at + timeout_ms` 就是截止时刻，超时该测试项按失败处理（有重试次数会重新弹一次）。等待员工的时间**不计入**测试项的 `timeout_ms` 时限与 `duration_ms`。失败询问弹窗的 `continue` 动作让本项记 FAIL、后续测试项照常执行（覆盖本项 `on_fail=stop`，整体运行仍判 FAIL）；`skip` 按本项 `on_fail` 处理；`retry_ask` 整项从头重跑。`abort` 之后运行判 FAIL：`error` 为 `操作员终止了测试`，正在执行的测试项 `message` 为 `操作员终止测试`，后面的项为 `操作员终止测试，本项未执行`。含 `confirm` / `input` / `camera_view` 动作或 `retry_ask` 的流程不能用于老化（无人值守，通道会一直等）。

**扫码预检的判定顺序**（`message` 按先命中的那条给出）：本流程已有合格报告 → 本流程复测次数用完 → 本工位有正式测试在跑（`active_run_id` 是它，执行台据此恢复）→ 本工位被暂停的单步调试占着（`active_run_id` 仍为 `null`，不交给执行台）→ 该 SN 正在其他工位测试中 → 流程要用的串口 / 设备被占用 → 全部工位 RUNNING 总数达到并行上限（`max_parallel_tests`）→ 上次失败允许复测 → 可以开始。前两条按「SN + 流程」判定，MES 配置关掉 `repeat_test_guard` 时整体跳过（任何 SN 可用任意流程反复测试）。

## 10. 报告 `/api/reports`

| 方法 | 路径 | 权限 | 请求 → 返回 | 错误 |
| --- | --- | --- | --- | --- |
| GET | `/api/reports` | 生产测试或报告中心（`deleted=true` 仅管理员） | 查询参数：`sn`（模糊）、`status`、`mes_status`、`product_model`、`station`、`date_from`、`date_to`（`YYYY-MM-DD`，按本地日期）、`deleted`（回收站）、`include_partial`（默认 `false`，默认列表含首轮 `FULL` 与补测闭环合并 `CHAIN` 报告，不含中间局部范围 `PARTIAL` 报告）、`report_kind`（`FULL`/`PARTIAL`/`CHAIN`，指定时优先按该类型查）、`limit`（≤ 200，默认 50）、`offset` → `{total, items: 报告列表项[]}`（列表项带 `report_kind`、`chain_root_run_id`、`scope`） | 422 筛选值不合法；403 非管理员查回收站 |
| GET | `/api/reports/export.csv` | 生产测试或报告中心 | 同上筛选条件（不分页）→ CSV 文件（带 BOM，Excel 可直接打开；不含回收站） | 422 |
| GET | `/api/reports/{report_id}` | 生产测试或报告中心 | → `报告`（完整 JSON） | 404 |
| GET | `/api/reports/{report_id}/download` | 生产测试或报告中心 | → 报告 JSON 文件（文件名 = 报告编号） | 404 |
| GET | `/api/reports/{report_id}/upload-logs` | 生产测试或报告中心 | → `[{attempt, success, request, response, created_at}]` | 404 |
| POST | `/api/reports/{report_id}/upload` | MES 集成 | → `{status, response, attempt}`。手动上传或失败重试 | 404；409 `报告已在回收站里，请先恢复再上传 MES` / 正在上传；502 MES 拒绝或不可达（保留响应原文，报告不丢） |
| DELETE | `/api/reports/{report_id}` | 管理员 | → `{message, report}`。移入回收站，可恢复 | 404；409 `报告已经在回收站里` |
| POST | `/api/reports/{report_id}/restore` | 管理员 | → `{message, report}` | 404；409 `报告不在回收站里` |
| DELETE | `/api/reports/{report_id}/purge` | 管理员 | → `{message}`。连同逐项结果一起删除，**不可恢复** | 404；409 `只能彻底删除回收站里的报告` |
| POST | `/api/reports/empty-trash` | 管理员 | → `{message, count}`（删除份数） | — |

**报告列表项** `{id, report_no, run_id, sn, product_model, station, operator, script_id, script_name, script_version, status, summary: {total, passed, failed, skipped?}, started_at, finished_at, duration_ms, mes_status, mes_uploaded}`。`total` 只统计参与判定的项（`passed + failed`），流程里屏蔽的测试项单独计入 `skipped`，不影响 `status`。

**报告** `{schema_version, id, report_no, sn, run_id, product_model, station, operator, script: {id, name, version, definition…}, status, started_at, finished_at, duration_ms, summary, items: [测试项结果，同运行详情], controls, flash_records, mes_status, mes_uploaded…}`。屏蔽项在 `items` 里 `status: "SKIP"`、`skipped: true`、`message: "已屏蔽（流程设置）"`。每次测试各一份报告；复测时旧报告全部保留。

## 11. 老化测试 `/api/aging`

整组接口都需要“老化测试”功能。业务错误统一来自 `AgingError`：422 参数不合法、404 任务 / 通道 / 轮次不存在、409 状态冲突（通道在运行、SN 已完成老化、通讯资源被占等），`detail` 是具体原因。

**老化参数** `{scan_mode: bool, interval_s: 1~3600 秒, duration_minutes: 0~525600（0 = 不限）, max_cycles: 0~1e8（0 = 不限）, fail_policy: "stop"|"continue", fail_limit: 0~1e6, metrics: [变量名，最多 32 个], stop_conditions: {mode: "any"|"all", cycles: 1~10000, rules: [{variable, operator: "gte"|"lte", value}]}}`。`stop_conditions` 是"按变量值停止"：每轮结束后按本轮采集的变量值评估，任一（`any`）或全部（`all`）规则满足且连续 `cycles` 轮都满足时，该通道提前正常结束（最终说明含触发条件与实测值，如 `停止条件满足：voltage ≤ 10.5（实测 9.9）`）；`rules` 为空 = 不启用；条件变量自动并入监控变量一起记录。

| 方法 | 路径 | 权限 | 请求 → 返回 | 错误 |
| --- | --- | --- | --- | --- |
| GET | `/api/aging/flow-preview` | 老化测试 | `?script_id=` → `{script_id, name, version, enabled, supported, message, steps: [{id, name, protocol, comm}], comms: [{name, protocol, label}], variables: [可作监控变量的变量名]}` | 404 |
| GET | `/api/aging/jobs` | 老化测试 | → `[{id, name, product_model, script_id, script_version, script_name, operator, created_at, total, running, idle, pass, fail, stopped}]` | — |
| POST | `/api/aging/jobs` | 老化测试 | `{name(≤64), script_id, channels?(默认 4), config?: 老化参数}` → 201 `任务详情`。固化流程快照并建通道。`script_id` / `channels` 与老化参数里的数值都是**严格整数**（JSON `true`/`false` 与文本数字按 422 拒收） | 404 流程不存在；422 流程不能用于老化（含控制节点或烧录动作）/ 参数越界 |
| GET | `/api/aging/jobs/{job_id}` | 老化测试 | → `任务详情`（通道实时状态与 `endpoint` 连接方式，页面每 2 秒轮询；`aging_channels` 新增 `endpoint_json` 列，老库启动自动补列） | 404 |
| PATCH | `/api/aging/jobs/{job_id}` | 老化测试 | `{name?, config?}` → `任务详情`。**传了 `config` 就是整体替换**，请带上全部参数；运行中的通道按启动时的参数跑完 | 404；422 |
| DELETE | `/api/aging/jobs/{job_id}` | 老化测试 | → `{message}`。连同通道与轮次记录一起删 | 404；409 还有通道在运行 |
| POST | `/api/aging/jobs/{job_id}/channels` | 老化测试 | `{count?(默认 1)}` → `任务详情`（通道总数 ≤ 64） | 404；422 超过上限 |
| DELETE | `/api/aging/jobs/{job_id}/channels/{channel_no}` | 老化测试 | → `任务详情`。只能删从未启动过的通道 | 404；409 已启动过 |
| PUT | `/api/aging/jobs/{job_id}/channels/{channel_no}/comm` | 老化测试 | `{mapping: {流程里的通讯项名: 实际使用的通讯项名}}` → `任务详情`。类型必须一致；映射按通道生效的流程校验（通道另选了流程就按它的快照）。通道设了 `endpoint` 连接方式时，被覆盖的目标通讯引用以 `endpoint` 为准 | 404；409 通道运行中；422 通讯项不存在 / 类型不一致 |
| PUT | `/api/aging/jobs/{job_id}/channels/{channel_no}/endpoint` | 老化测试 | `{mode: ""\|"usb"\|"serial"\|"tcp", port?, host?, tcp_port?, baudrate?, usb_serial?}` → `任务详情`（通道 `endpoint` 返回保存值）。通道级物理连接覆盖：**不改流程、各通道仍共用任务默认流程快照**。`usb`=WinUSB 直连（仅流程含 Carvera 通讯项时可选；`usb_serial` 可选，多台同 VID/PID 时用于按 USB 描述符序列号选设备并参与资源互斥）；`serial` 必填 `port`（如 `COM5`，`baudrate` 省略则沿用流程通讯项）；`tcp` 必填 `host`，`tcp_port` 省略时取流程通讯项端口或 2222。作用范围：流程含 Carvera 通讯项时覆盖这些 Carvera 引用（底层仍是 `carvera` 协议，`config.transport` 分别为 `usb`/`serial`/`tcp`）；否则覆盖流程的通用 `serial`/`tcp`/`wifi` 引用（串口模式转 `serial` 驱动、IP 模式转 `tcp` 驱动，测试项 `protocol` 与 `comm` 同步解析，`serial` 编解码/超时等公共设置保留；非 Carvera 流程选 `usb` 报 422）。通道绑定 SN 且目标为 `carvera` 时启动快照自动写入 `expected_sn = 通道 SN`。`mode: ""` 清除覆盖并恢复通讯项映射/流程自带 | 404；409 通道运行中（含并发启动守卫）；422 参数缺失/越界、流程不支持所选方式 |
| PUT | `/api/aging/jobs/{job_id}/channels/{channel_no}/script` | 老化测试 | `{script_id: int \| null}` → `任务详情`。给通道单独另选流程（`null` = 清除，回到跟随任务流程）；设置时固化流程快照，换了流程会清空该通道的通讯项映射。通道详情里 `flow`（`{script_id, script_name, script_version, custom}`）与 `flow_comms`（仅 `custom` 时下发，跟随任务时为 `null`，用任务级的 `flow_comms`） | 404；409 通道运行中；422 流程不能用于老化（含控制节点等） |
| POST | `/api/aging/jobs/{job_id}/channels/{channel_no}/sn` | 老化测试 | `{sn}` → `任务详情`。换 SN 会清掉上一台的统计 | 404；409 |
| POST | `/api/aging/jobs/{job_id}/channels/{channel_no}/reset` | 老化测试 | → `任务详情`。解绑 SN、统计清零、回到未开始；轮次记录不删 | 404；409 通道运行中 |
| POST | `/api/aging/jobs/{job_id}/channels/{channel_no}/start` | 老化测试 | → `任务详情`。已结束的通道再启动即继续老化 | 404；409 扫码模式没绑 SN / 通讯项不存在 / 资源被占 / 已在运行 |
| POST | `/api/aging/jobs/{job_id}/channels/{channel_no}/stop` | 老化测试 | → `任务详情`。子进程收尾后变为已停止 | 404 |
| POST | `/api/aging/jobs/{job_id}/start-all` | 老化测试 | → `{started: [通道号], skipped: [{channel_no, reason}]}` | 404；409 |
| POST | `/api/aging/jobs/{job_id}/stop-all` | 老化测试 | → `任务详情` | 404 |
| POST | `/api/aging/jobs/{job_id}/scan` | 老化测试 | `{sn}` → `任务详情`。SN 绑定到第一个空闲通道并启动 | 404；409 该 SN 已在本任务完成老化 / 没有空闲通道 |
| GET | `/api/aging/jobs/{job_id}/channels/{channel_no}/cycles` | 老化测试 | `?status=PASS\|FAIL\|STOPPED&limit=(≤ 5000，默认 200)&offset=` → `{total, failed, items: [{id, cycle_no, sn, status, started_at, duration_ms, message, values}]}`（新的在前） | 404；422 `status` 不合法 |
| GET | `/api/aging/jobs/{job_id}/cycles/{cycle_id}` | 老化测试 | → `{id, channel_no, cycle_no, sn, status, started_at, duration_ms, message, values, steps: [测试项结果] \| null}`。失败 / 停止的轮次带测试项明细，**通过的轮次只存监控值（`steps` 为 `null`）**——几十万条通过轮次的明细会把数据库撑大 | 404 |
| GET | `/api/aging/jobs/{job_id}/export` | 老化测试 | `?channel_no=&sn=&status=` → CSV（每轮一行，监控变量各占一列） | 404；422 |

**任务详情** `{id, name, product_model, script_id, script_version, script_name, operator, created_at, script: {id, name, version}, config: 老化参数, summary: {total, running, idle, pass, fail, stopped}, cycles, fails, channels: [通道]}`。

**通道** `{channel_no, sn, status: IDLE|RUNNING|PASS|FAIL|STOPPED|ERROR|INTERRUPTED, pid, cycle_count, pass_count, fail_count, first_fail_at, first_fail_cycle, last_cycle_at, last_message, started_at, finished_at, elapsed_s, comm: {流程通讯项: 实际通讯项}, values: {变量: 最近一轮的值}, stats: {变量: {min, max, avg, count}}, steps: [最近一轮的测试项结果], running, pending, current_step, current_step_name, stopping}`。`running` / `pending` / `stopping` 是实时状态（进程是否在、是否还在“启动中”、是否正在停止）。

## 12. 运维（备份 / 维护 / 操作日志）——均为管理员

| 方法 | 路径 | 权限 | 请求 → 返回 | 错误 |
| --- | --- | --- | --- | --- |
| GET | `/api/backup` | 管理员 | → `[{name, size, created_at(本地时间), auto, kind(manual\|auto\|pre-update), db_bytes, firmware_files, dirs: [带进了哪些数据目录], skipped: 快照里没带的目录数, broken?}]`（新的在前）。`kind` 区分手动备份 / 自动备份 / 安装更新前的数据快照 | 401 / 403 |
| POST | `/api/backup` | 管理员 | → 201 `{…同上, path}`。数据库在线备份 + 数据目录下的**全部现网数据**（除 `backups/`、`logs/`、`updates/`、`restore-previous/` 外的每个子目录：固件仓、运行包、NC 文件、报告、摄像头图片…）+ 数据目录下的其它文件 + 生效配置文件的副本（放在 `conf/`，只留存），打成一份 zip（清单 `format: 2`），服务运行中即可 | 401 / 403；422 数据库还不存在 / 磁盘空间不够（带原因） |
| GET | `/api/backup/{name}/download` | 管理员 | → zip 文件 | 404 `备份文件不存在` |
| DELETE | `/api/backup/{name}` | 管理员 | → `{message}` | 404 |
| POST | `/api/maintenance/purge` | 管理员 | → `{cycles, logs, backup, errors: []}`。立即执行一轮维护：清理过期的老化轮次记录与操作日志，按设置自动备份 | 401 / 403 |
| GET | `/api/audit-logs` | 管理员 | `?username=&action=&limit=(默认 50)&offset=` → `{total, actions: [可筛选的操作名], items: [{id, created_at, username, role, action, target, ip, status_code, success, detail}]}`（新的在前） | 401 / 403 |

恢复备份没有接口（必须停服务）：`testsystem --restore <备份文件.zip>`，见[部署手册](DEPLOY.md)。恢复前校验备份与数据库的完整性，
清单里登记的每个数据目录整份换成备份里的那一份（当前数据先挪到 `restore-previous/<时间>/`，不会直接丢掉）；配置文件只留档，
不覆盖现网的。格式 1 的旧备份（只有数据库与固件仓）照样能恢复。

### 12.1 在线更新 `/api/update`——均为管理员

更新包就是 CI 发布的整包（`testsystem-<版本>-<平台>.zip` / `.tar.gz`），**包里只有程序，不带任何数据**——流程、固件、账号、
测试记录都不在包里（产线数据以主数据服务端为准），升级只换程序目录，数据目录与配置文件在程序目录旁边、不受影响。
包有两种来源：主数据服务端统一发布（见 13.2 节的控制台接口），或没接主服务端的终端在本机上传（`POST /api/update/upload`）。
终端后台每 30 分钟向主服务端问一次有没有新版本（`update_auto_check` 设置可关），发现后**自动下载并校验 SHA-256**；
两种来源的包都解包到程序目录外的 `.update/<版本>/`，**安装**始终由管理员在页面一键触发。
安装只发生在打包版上：先自动留一份数据快照（`kind: pre-update`，备份不了就不装）→ 服务优雅停机 → 随包生成的更新脚本
换掉程序目录并重新拉起 → 健康检查确认版本切换；新版本起不来会自动回滚到旧版本并用快照还原数据，原因写在
`last_install.detail`。源码运行的终端安装时会被拒绝（开发机请用 git pull）。有测试在执行、烧录台有排队/执行中的任务或
老化通道在运行时，安装会被拒绝并说明在等谁。
更新留下的目录列在 `leftovers` 里：上一版程序目录（`testsystem.old`）与启动失败已回滚的那一版（`testsystem.failed-*`）
确认新版没问题后可以在页面删除；里面还有数据或配置的旧目录（`testsystem.old-kept-*`）不在这里删（409），要人核对过再手工删。

| 方法 | 路径 | 权限 | 请求 → 返回 | 错误 |
| --- | --- | --- | --- | --- |
| GET | `/api/update/status` | 管理员 | → `{version, platform, frozen, auto_check, phase(idle\|downloading\|extracting\|ready\|installing), error, last_check_at, available: {version, platform, size, sha256, notes, published_at, source(hub\|local)}\|null, staged: {version, platform, filename, archive, dir, staged_at}\|null, last_install: {status(ok\|failed), target, reason, at, backup?, detail?}\|null, program_dir, data_dir, leftovers: [{kind(previous\|kept\|failed), path, note}]}`。当前版本与平台、可用新版本（`source` 是主服务端分发的还是本地上传的）、下载/解包进度、最近一次安装结果（`reason` 原因码、`detail` 人话说明、`backup` 安装前快照的路径）、程序目录与数据目录的位置、更新留下的目录 | 401 / 403 |
| POST | `/api/update/check` | 管理员 | → `{available, message}`。立即询问一次主服务端；发现新版本后后台自动下载解包 | 409 `尚未接入主服务端…` / 检查或下载失败（带原因） |
| POST | `/api/update/install` | 管理员 | → `{message, target_version, backup}`。安装已就绪的更新包并重启服务：先留一份数据快照（`backup` 是它的路径），响应先返回，随后服务优雅停机，由更新脚本换掉程序目录（数据目录与配置在旁边不动）并拉起新版本，起不来自动回滚；页面在响应后轮询 `/api/health` 等版本切换 | 409 没有就绪的更新包 / 有任务在执行（带是谁） / 源码运行不支持 / 暂存文件丢失 / 平台不符 / 版本不比当前新 / 程序目录的上一级不可写 / 安装前的数据备份没有成功 / 上一轮的旧程序目录被占用 |
| POST | `/api/update/upload` | 管理员 | `?name=(更新包文件名)&notes=`，请求体是包的原始字节。**终端**（没接主服务端也能在线更新）→ 201 同 GET `/api/update/status`（`phase: ready`、`available.source: "local"`）：边收边落到数据目录的 `updates/`，收完校验压缩包并解包到程序目录外的暂存目录，之后「安装并重启」与主服务端分发的包走同一条流程。**主服务端 / 云端** → 201 `{message, package}`：发布更新包——校验命名规则、压缩包内容与文件名一致后按内容哈希入库，替换该平台旧包并清掉没人引用的旧文件，各终端下次检查更新时自动下载（云端上传的包只给自己装） | 422 文件名不符合命名规则 / 平台与本机不符（终端）/ 压缩包内容与文件名不符 / 超过 2 GB / 包是空的；409 版本不比当前新（终端）；401 / 403 |
| DELETE | `/api/update/local` | 管理员 | → 同 GET `/api/update/status`。丢掉本地上传的更新包（暂存目录与上传的文件一并删掉），回到空闲状态；当前就绪的包来自主服务端时什么都不删 | 401 / 403 |
| DELETE | `/api/update/leftovers` | 管理员 | `?path=(状态接口列出的目录)` → `{message, path, name}`。删除一个更新留下的目录：只删上一版程序目录（`kind: previous`）与启动失败已回滚的那一版（`kind: failed`）；里面还有数据或配置的旧目录（`kind: kept`）拒绝 | 409 `…里可能还有数据或配置，不能在这里删除` / 不是更新留下的目录 / 没删干净（被别的程序占用）；401 / 403 |
| PUT | `/api/update/config` | 管理员 | `{auto_check}` → 同 GET `/api/update/status`。开/关后台自动检查（关掉后仍可手动检查） | 401 / 403 |

## 13. 页面与接口文档（不在 `/api/` 下）

| 方法 | 路径 | 权限 | 说明 |
| --- | --- | --- | --- |
| GET | `/` | 公开 | 前端入口 `index.html`（no-cache）；前端路由由页面自己处理，未登录会跳到登录页 |
| GET | `/docs` | 登录即可 | 交互式接口文档（Swagger UI）。未登录 401 |
| GET | `/redoc` | 登录即可 | 另一种排版的接口文档。未登录 401 |
| GET | `/openapi.json` | 登录即可 | OpenAPI 清单。未登录 401 |

静态资源在 `/static/assets/` 下（带哈希文件名，长期缓存），公开。

## 13.1 主数据同步 `/api/hub`

终端把流程、产品、工站推送到主数据服务端（Hub），把测试数据上传过去，并从那里接收下发的主数据与固件。
同步配置保存在终端 settings 的 `hub` 键里；token 与接入码只写不读。终端第一次接入（或 token 失效后）凭接入码在主服务端上自助登记（`POST /api/v1/enroll`，见 13.2 节），不用人填 token；配置文件 `testsystem.conf` 的 `[hub]` 段与 `TESTSYSTEM_HUB_*` 环境变量可以预置这些项。

- **主数据秒级下发**：终端开一条长轮询等着主服务端的变更通知（`GET /api/v1/master/changes?wait=25`），
  发布后通常一秒左右就应用到本机；`/api/health` 里的 `master_revision` 随之变化，页面自动刷新流程 / 主数据 / 固件列表；
- **心跳**：在测 / 调试 / 老化 / 烧录时每 3 秒、空闲时每 30 秒上报一次状态，主服务端的实时看板和工站效率靠它；
- **固件**：主服务端释放固件后，终端自动下载、校验 SHA-256 并登记进本机固件仓（`status` 里的 `firmware_pending`
  列出还没到位的）；
- **自动补传**：断网期间的数据留在发件箱里，恢复后自动上传，不需要人工干预。

Hub 侧的 `/api/v1/*` 设备接口使用 Bearer token，不在浏览器会话体系内，详见 [HUB_ARCHITECTURE.md](HUB_ARCHITECTURE.md)。

> 本节列的是**终端**上的接口（请求发给终端）。主数据服务端（Hub）和云端汇总服务自己的接口见下面 13.2 节
> （总览、终端、站点、云端上报、看板、统计等），其中不少路径与终端同名但含义不同。

| 方法 | 路径 | 权限 | 说明 |
| --- | --- | --- | --- |
| GET | `/api/hub/status` | 数据同步 | `{config, device_id, debug_mode, station_code, hub_version, site_code, hub_id, enrolled_at, discovering, master_cursor, latest_revision, last_success_at, last_error, last_error_kind, pending, pending_total, firmware_pending, conflicts, errors, …}`：连接、游标、待上传数量、冲突与失败数量、还没到位的固件等。`debug_mode` 为真表示终端调试模式开着（同步与自动查找被强制停用，页面上显示提示）。`last_error_kind` 是最近一次失败的性质：`unreachable` 连不上主服务端（页面显示「连接异常」）/ `rejected` 被主服务端拒绝（「同步被拒」）/ 其他为「同步错误」。`config` 是 `{enabled, url, station_code, interval_seconds, timeout_seconds, verify_tls, discovery, discovery_port, has_token, has_enroll_code, managed}`——不含 token / 接入码明文，`managed` 是由配置文件预置（页面上锁定）的项；`discovering` 为真表示正在局域网里找主服务端；`hub_id` 是记住的主服务端标识 |
| PUT | `/api/hub/config` | 管理员 | `{enabled?, url?, token?, enroll_code?, station_code?, interval_seconds?, timeout_seconds?, verify_tls?, discovery?, discovery_port?}` → `{config, message}`。保存连接配置，只改传了的项；`token` / `enroll_code` 传空字符串表示清除。`enroll_code` 是终端自助接入用的接入码：手里没有 token（或 token 失效）时终端凭它在主服务端上自己登记。改到由配置文件 `testsystem.conf` 的 `[hub]` 段（或 `TESTSYSTEM_HUB_*`）预置的项返回 409 |
| POST | `/api/hub/test` | 数据同步 | 强制握手一次，返回 `{hub_version, station_code, site_code, device_id, latest_revision, server_time, hub_id, enrolled}`；手里没有可用的 token 时先自助接入，`enrolled` 表示这次是不是顺带登记的。没启用、没填地址时 502 |
| POST | `/api/hub/sync-now` | 数据同步 | 唤醒后台同步线程立即执行一轮 |
| POST | `/api/hub/backfill` | 数据同步 | 首次上传现有产品/工站/流程（MES 来源的产品/工站也会发给 Hub 供校验） |
| POST | `/api/hub/backfill-data` | 数据同步 | 补传历史运行/报告、烧录与烧录台记录、老化轮次、扫码与审计日志；可选 `since`/`until` 本地日期 |
| GET | `/api/hub/conflicts` | 数据同步 | 未处理的主数据冲突（本地与远端载荷） |
| POST | `/api/hub/conflicts/{conflict_id}/resolve` | 数据同步 | `action=discard` 放弃本地改动；`action=fork` 另存为本地副本 |
| GET | `/api/hub/errors` | 数据同步 | 未处理的同步失败（如远端流程校验不通过） |
| POST | `/api/hub/errors/{error_id}/retry` | 数据同步 | 把失败重新排入上传队列 |
| POST | `/api/hub/errors/{error_id}/discard` | 数据同步 | 放弃这条失败：不再重试；运行包数据连同它的 bundle 文件一并清掉 |

## 13.2 主数据服务端与云端汇总服务的接口

下面是 `testsystem --hub` / `testsystem --cloud` 自己的接口（请求发给服务端）。很多路径与终端**同名同形**（认证、流程库、
产品 / 工站、固件、报告），服务端的控制台因此能直接复用终端的页面组件。同名接口不重复列，只说差别：

| 同名接口 | 在服务端上的不同 |
| --- | --- |
| `POST /api/scripts`、`PUT /api/scripts/{script_id}` | 新建 / 保存的都是**草稿**：不升版本、不下发（发布走下面的 `publish`）；`PUT` 可带 `expected_draft_at`（打开时的草稿保存时间，别人在这期间保存过则 409） |
| `GET /api/scripts/{script_id}` | 有草稿时 `definition` 是草稿的内容；`?view=published` 取正式版本（对比用） |
| `POST /api/scripts/validate` | 多校验一项：烧录步骤引用的固件是否已在服务端释放 |
| `GET` 类列表接口 | 云端角色支持 `?site=`（省略 = 全部站点合并）；下面的表格不再逐个写 |
| 写接口（产品 / 工站 / 通讯项 / 固件 / 回收站） | 保存即下发到全部终端；在云端角色上一律 403 `云端汇总服务是只读的：请在厂内的主服务端上修改` |
| `GET /api/health` | 多一个 `role`（`hub` / `cloud`），`service` 固定为 `hub` |
| 权限 | 看数据不需要功能；改数据按服务端自己的功能目录裁决——`scripts` 流程编排、`firmware` 固件管理、`reports` 报告与维修（工程师默认三项全有，操作工只读），不是终端那套功能键 |

**设备侧**（`/api/v1`，请求头 `Authorization: Bearer <设备 token>`，不走会话 Cookie；在云端用站点 token，数据写进所属站点库）：

| 方法 | 路径 | 权限 | 请求 → 返回 | 错误 |
| --- | --- | --- | --- | --- |
| POST | `/api/v1/handshake` | 设备 token | `{device_id(8~64), app_version?, station_code?}` → `{hub_version, station_code, site_code, device_id, latest_revision, server_time, hub_id}`。把 token 绑定到这台终端；`hub_id` 是本服务端的固定标识（终端自动发现服务端时只认它） | 401 `缺少设备 token（Authorization: Bearer ...）` / token 无效或设备已停用；409 token 已绑定到另一台终端，或请求里的工站编号与 token 的不一致 |
| POST | `/api/v1/enroll` | 接入码（或开放接入） | `{station_code(1~64), device_id(8~64), code?, app_version?, name?}（电脑名，终端在服务端上的显示名）}` → `{token, device, hub_version, hub_id, server_time, created}`。终端自助接入：不需要设备 token，凭接入码（服务端是开放接入时不用码）用自己的工站编号登记，换回这台终端的设备 token，之后照常用它。**`token` 只在这次响应里出现**；`hub_id` 与握手返回的一致。已停用的终端任何方式都不能接入；每次接入（成功或被拒）记一条操作日志「终端自助接入」（等管理员处理的被拒——被停用、编号被占用、还没开放自助接入——同一终端同一原因 10 分钟内只记第一条）。仅厂内服务端 | 403 `主服务端没有开放终端自助接入` / `主服务端要求接入码` / 接入码不正确、已失效、只能用于别的工站、已被另一台终端使用 / 终端已被管理员停用 / 云端汇总服务不接受终端接入；409 `detail.code = station_taken`：工站编号已被另一台终端占用（开放接入与通用接入码不顶替；专属接入码第一次被使用时可以），`detail` 另带 `station_code`、`last_seen_at`；422 工站编号为空或是 `*`；429 同一来源接入码连续错 8 次，锁定 10 分钟（被拒的 `detail` 都是 `{message, code, …}`） |
| POST | `/api/v1/master/push` | 设备 token | `{entity: flow\|product\|station\|user, key, op: upsert\|delete, base_revision, payload, merge_latest?: bool}` → `{revision, entity, key, …}`。默认 `base_revision` 与当前一致才接受；终端同步传 `merge_latest=true` 时按 `payload.updated_at` 最新修改时间优先自动收敛（流程版本号自动递增留档），本地更旧才 409；内容相同幂等返回不新增版本 | 409 版本冲突（`detail` 带远端实体）/ 仍被流程引用不能删；422 流程编译、产品工站绑定、固件未释放；403 云端的站点接入账号不能直接推送 |
| GET | `/api/v1/master/changes` | 设备 token | `?since=&limit=(默认 200，≤500)&wait=(秒，≤60)` → `{latest, next_since, has_more, changes: [{revision, entity, key, op, payload}]}`（`payload` 是实体**当前**内容，删除为墓碑）。带 `wait` 且没有新变更时在服务端挂起，一有变更立即返回 | 401 |
| GET | `/api/v1/firmware/{name}/download` | 设备 token | `?version=(可选，默认当前发布版；给了就下载该具体版本，用于流程钉住 名称@版本)` → 固件文件（流式），响应头 `X-Firmware-Sha256`、`X-Firmware-Size`。仅厂内服务端 | 401；404 `固件 … 没有发布到服务器`；410 仓库里的文件缺失 |
| GET | `/api/v1/firmware/{name}/manifest` | 设备 token | `?version=(可选，默认当前发布版)` → `{name, version, active, size, sha256, product_model, component, description}`。设备侧只读固件清单：终端补拉缺失固件前取版本号 / 哈希 / 大小，或核对指定版本。仅厂内服务端 | 401；404 `固件 … 没有发布到服务器` |
| GET | `/api/v1/update/latest` | 设备 token | `?platform=(windows-x64 等)` → `{package: {id, version, platform, filename, size, sha256, notes, published_at}\|null}`。当前发布给该平台的更新包清单；没有发布过时 `package` 为 null（终端当作已是最新）。仅厂内服务端 | 401 |
| GET | `/api/v1/update/download/{package_id}` | 设备 token | → 更新包文件（流式），响应头 `X-Update-Sha256`、`X-Update-Size`。仅厂内服务端 | 404 更新包没有发布到服务器（可能已被替换）；410 仓库里的文件缺失 |
| POST | `/api/v1/status` | 设备 token | 心跳：`{device_id, app_version?, master_cursor, run?: {run_id, sn, product_model, flow_uid, flow_name, started_at, elapsed_ms, total, done, passed, failed, skipped}, debug?: bool, aging?: {job_id, name, started_at, channels: [{channel_no, sn, status, cycle, cycles}]}, flash?: 烧录台任务数, pending?: 待上传数量}` → `{ok, server_time, latest_revision}`（终端发现比自己的新就立刻去拉） | 401；409 token 已绑定到另一台终端；403 云端的站点接入账号 |
| POST | `/api/v1/ingest/run` | 设备 token | 运行包 `{station, run: {id, …}, items: [测试项], images?: [{item_id, name, bytes?, sha256?, data: base64}], controls?: [控制事件], flash_records?: [烧录记录], report: {report_no, report_json}, debug?}` → `{ok, run_id, report_no}`。可选 `images` 为 `camera_snapshot` 抓图（jpg/jpeg/png，单张 ≤10 MB、总量 ≤32 MB、最多 24 张），存到报告 JSON 旁的 `*_images/` 目录，不改动 `report_json` 与报告哈希，重复上传仍按幂等返回。按报告号幂等：重复上行（同报告号、同运行号且同内容）返回 `{ok, duplicate: true}`；判重与 `run.id` 冲突检查都在写事务里做，并发首传同一份新报告不会撞唯一约束。`run.id` 只能包含字母、数字、下划线、连字符（最长 100 位）：它会被当作上报文件名；它全局唯一，被**别的工站**占用或已对应**别的报告号**时按 409 拒收（`detail.code` 为 `run_station_conflict` / `run_report_conflict`，终端按冲突处理不再重试）。单步调试没有报告，按 `debug` 放行 | 422 `运行包缺少 run.id` / `运行包 run.id 不合法…` / `运行包缺少 report.report_no / report.report_json`；409 `报告 … 已存在且内容不同（报告不可修改）`；409 `run_station_conflict`（运行已由别的工站上传）/ `run_report_conflict`（运行已对应别的报告）；409 工站不在主数据（主数据不为空时） |
| POST | `/api/v1/ingest/report-state` | 设备 token | `{report_no, action: delete\|restore\|purge\|mes, at?, username?, mes?, logs?}` → `{ok}`。`username` 是做这个操作的人，记在报告的 `deleted_by` 上。终端只能改**本工站的报告和自己传上来的报告**（一台终端服务多个工位时，它替别的工站传的也算；站点接入账号不受此限）。报告还没到、报告不归这台设备管、`purge` 的报告不在回收站时，都返回 `{ok, ignored: true}` 且不改任何数据；越权的尝试记进操作日志 | 422 `缺少 report_no 或 action 非法` |
| POST | `/api/v1/ingest/flash` | 设备 token | `{station, batch_id, seq?, records?: [烧录记录], job?: {烧录台任务}, jobs?: [烧录台任务]}` → `{ok, count}`。按批次幂等，状态快照按 `seq` 丢弃旧的；`job` 是单个任务对象（终端上行用的口径），`jobs` 是任务数组（逐个处理，兼容历史文档口径）；`count` = records + jobs 处理条数 | 401；422 `records 必须是数组` / `job 必须是对象` / `jobs 必须是数组` / `jobs 的元素必须是对象` / `job.id 必须是整数` / `seq 必须是整数` |
| POST | `/api/v1/ingest/aging` | 设备 token | `{station, batch_id, seq?, job, channels: [通道快照], cycles?: [轮次], complete?, deleted?}` → `{ok, channels, cycles, dropped}` | 422 `缺少老化任务 id` |
| POST | `/api/v1/ingest/scan` | 设备 token | `{station, batch_id, events: [扫码预检结果]}` → `{ok, count}`。放行的扫码并入 SN 谱系；这个 SN 已经绑定过别的型号时不改写（型号绑定只认第一次，与终端一致） | 401 |
| POST | `/api/v1/ingest/audit` | 设备 token | `{station, batch_id, records: [操作日志]}` → `{ok, count}` | 401 |
| POST | `/api/v1/uplink/master` | 站点 token（仅云端） | `{since, latest, changes: [{revision, entity, key, op, payload}]}` → `{ok, applied, skipped, failed: […], applied_to, latest}`。只应用比云端已有的版本更新的变更 | 401 |

**管理**（浏览器会话；查询登录即可，写操作仅管理员）：

| 方法 | 路径 | 权限 | 请求 → 返回 | 错误 |
| --- | --- | --- | --- | --- |
| GET | `/api/hub/overview` | 登录即可 | 厂内 → `{role, site_code, hub_version, devices, master, reports, runs, flash_records, aging_cycles, audit_logs}`；云端 → `{role, hub_version, sites, by_site, totals}`（`?site=` 指定时是该站点的明细） | 401 |
| GET | `/api/hub/devices` | 登录即可 | → `[{id, station_code, name, device_id, app_version, enabled, last_seen_at, site_code, created_at}]`，不含 token。同一工站编号可有多台终端设备行，按设备 `id`/`device_id` 区分。仅厂内服务端 | 401 |
| POST | `/api/hub/devices` | 管理员 | `{station_code(≤64), name(≤120)}` → 201 `{device, token}`。手动登记一台终端（不靠接入码的方式）；同一工站可登记多台各自独立 token 的终端；**`token` 只在这次响应里出现** | 422 工站编号非法 |
| POST | `/api/hub/devices/{station_code}/token` | 管理员 | `?device_pk=` 或 `?device_id=`（同工站多台时必填其一）→ `{device, token}`。重置**指定那一台**终端的 token：旧 token 立即失效并解绑该行 `device_id`（同工站其它终端不受影响，该终端一分钟内自动重新接入） | 404 设备不存在；409 未指定具体哪台 |
| PUT | `/api/hub/devices/{station_code}/enabled` | 管理员 | `{enabled}` + `?device_pk=` 或 `?device_id=`（同工站多台时指定设备）→ 设备对象。只停用/启用指定那一台终端，其它同站终端不受影响 | 404；409 未指定具体哪台 |
| GET | `/api/hub/enrollment` | 登录即可 | → `{mode, discovery, discovery_listening, discovery_port, discovery_error, discovery_local_only, discovery_url, updated_at, global_code, station_codes: [{id, station_code, note, enabled, expired, expires_at, uses, device_id, created_by, created_at, last_used_at}]}`。终端自助接入的全貌：`mode` 是接入方式（`off` 关闭 / `open` 开放接入 / `code` 接入码），`discovery` 是「允许终端自动发现本服务端」，`discovery_listening` 表示 UDP 应答是否真的在监听，`discovery_port` / `discovery_error` 是应答端口和没监听上的原因（开关开着却为 false：端口被占、被防火墙或杀毒软件拦了）；`discovery_local_only` 为 true 表示网页服务只监听本机地址，只有同一台电脑上的终端能发现并连上；`discovery_url` 是配置里写死的对外网址（`[hub] advertise_url`，Docker 部署用；没配是空串）；`global_code` 是当前通用接入码的信息（没有为 `null`），`station_codes` 是发出去的专属接入码（新的在前，含已作废、已过期的）。**不含接入码明文**。仅厂内服务端 | 401 |
| PUT | `/api/hub/enrollment` | 管理员 | `{mode?, discovery?}` → 同上。改接入方式与自动发现开关，没传的项保留原值。`open`：能访问到服务端的终端装上程序就能登记（只适合可信的厂内网络）；`code`：要通用接入码或专属接入码。仅厂内服务端 | 401 / 403；422 `mode` 不合法 |
| POST | `/api/hub/enrollment` | 管理员 | → 同上，另带 `enroll_code`。生成（或重新生成）通用接入码：全厂共用，任何工站编号都能用；接入方式切到 `code`。**明文只在这次响应里出现**，旧的通用接入码立即作废。仅厂内服务端 | 401 / 403 |
| DELETE | `/api/hub/enrollment` | 管理员 | → 同上。关闭终端自助接入（方式改回 `off`）并作废通用接入码；已接入的终端不受影响，专属接入码留着。仅厂内服务端 | 401 / 403 |
| POST | `/api/hub/enrollment/codes` | 管理员 | `{station_code(1~64), note?(≤120), days?(1~365，默认 30)}` → 201 `{item, enroll_code, mode: "code"}`。为一个工站编号生成专属接入码：一码只给一台终端（第一次被谁使用就归谁），到期没用失效；工站编号已被别的终端占用时，这个码**第一次被使用时允许顶替**（旧 token 立即失效）；用过的专属接入码只认它自己那台终端，不能再顶替。**明文只在这次响应里出现**；接入方式切到 `code`。仅厂内服务端 | 401 / 403；422 工站编号为空或是 `*` |
| DELETE | `/api/hub/enrollment/codes/{code_id}` | 管理员 | → 接入码信息（`enabled: false`）。作废一个专属接入码，重复作废不出错。仅厂内服务端 | 401 / 403；404 接入码不存在 |
| GET | `/api/hub/sites` | 管理员 | → `[{code, name, enabled, device_id, last_seen_at, online, …}]`（含在线状态，不含 token）。仅云端 | 401 / 403 |
| POST | `/api/hub/sites` | 管理员 | `{code(字母 / 数字开头，字母数字下划线点横线，≤64), name(≤120)}` → 201 `{site, token}`（只显示一次）。仅云端 | 409 站点编号已存在；422 编号不合法 |
| POST | `/api/hub/sites/{site_code}/token` | 管理员 | → `{site, token}`。重置站点 token | 404 |
| PUT | `/api/hub/sites/{site_code}/enabled` | 管理员 | `{enabled}` → 站点对象。停用后该厂的上报被拒 | 404 |
| PUT | `/api/hub/sites/{site_code}` | 管理员 | `{name(≤120)}` → 站点对象。改站点名称 | 404 |
| GET | `/api/hub/reports` | 登录即可 | `?sn=&station=&status=&site=&limit=(≤200)&offset=` → `{total, items: [报告列表项]}`。精简版报告查询（旧版管理页用），完整筛选用 `/api/reports` | 401 |
| GET | `/api/hub/reports/{report_no}/download` | 登录即可 | `?site=` → 报告 JSON 文件。回收站里的报告只有管理员能下载（与 `/api/reports/{report_no}/download` 一致） | 404 报告不存在（含非管理员下载回收站里的报告）；410 报告文件缺失 |
| GET | `/api/hub/master` | 登录即可 | `?site=` → `{products: […], stations: […], flows: [{…, version, revision, enabled}]}` | 401 |
| GET | `/api/hub/batches` | 登录即可 | `?limit=(≤200)&site=` → `[最近收到的数据批次]`（排障用） | 401 |
| GET | `/api/hub/uplink` | 管理员 | → `{config(不含 token), device_id, cloud_version, site_code, master_cursor, master_latest, pending, pending_total, reports_unsynced, oldest_pending, last_success_at, last_error, last_error_at, errors}`。仅厂内服务端。`master_latest` 与 `master_cursor` 同口径：只数会上报到云端的主数据（产品 / 工站 / 流程 / 维修），固件与终端账号的变更不计入——两者相等即主数据已追平云端 | 401 / 403 |
| PUT | `/api/hub/uplink/config` | 管理员 | `{enabled?, url?(≤300), token?(≤200), interval_seconds?(5~600), timeout_seconds?(3~300), verify_tls?}` → 同状态接口。启用时地址与 token 必须齐全 | 422 |
| POST | `/api/hub/uplink/test` | 管理员 | → 立即和云端握手的结果（云端版本、所属站点）；没启用也能测 | 连不上时返回失败信息 |
| POST | `/api/hub/uplink/sync` | 管理员 | → 让上报线程立刻跑一轮，返回状态 | — |
| POST | `/api/hub/uplink/backfill` | 管理员 | `{days?(0~3650), limit?(1~20000，默认 5000)}` → 加入队列的数量等。把还没有云端确认标记的历史报告加入上报队列，可重复执行 | — |
| GET | `/api/hub/uplink/errors` | 管理员 | `?limit=(≤500)` → `[上报失败记录]` | 401 / 403 |
| DELETE | `/api/hub/uplink/errors/{error_id}` | 管理员 | → 忽略一条上报失败记录 | 404 |
| GET | `/api/hub/backup` | 登录即可 | → `[{name, size, created_at(本地时间), auto, kind(manual\|auto\|pre-update), db_bytes, firmware_files, dirs, skipped, broken?}]`（新的在前，字段同终端 `GET /api/backup`）。仅厂内服务端。服务每天按设置自动备份（保留最近 7 份），在线安装更新前另留数据快照（保留最近 3 份）；恢复用启动器 `--hub --restore` | 401 |
| POST | `/api/hub/backup` | 管理员 | → 201 `{…同上, path}`。hub.db 在线备份 + `hub-data` 下全部现网数据（固件仓、各终端上报的运行包与报告图片…）+ 配置文件副本打成 zip（清单 `format: 2`，与终端同一个 BackupManager），服务运行中即可 | 401 / 403；422 数据库还不存在等 |
| GET | `/api/hub/backup/{name}/download` | 登录即可 | → zip 文件 | 404 `备份文件不存在` / 文件名不合法 |
| DELETE | `/api/hub/backup/{name}` | 管理员 | → `{message}` | 404 |
| POST | `/api/hub/maintenance/purge` | 管理员 | → `{cycles, logs, backup, errors: []}`。立即执行一轮维护：按看板设置的保留天数清理超期的老化通过轮次明细、清超期操作日志、按需自动备份（服务启动时与之后每 6 小时也自动跑一轮）。仅厂内服务端 | 401 / 403 |
| GET | `/api/update` | 登录即可 | → `{version, platform, frozen, packages: [{id, platform, version, filename, size, sha256, notes, published_by, published_at}], installable: package\|null, github: {repo, proxy, has_token}, data_dir, leftovers: [{kind(previous\|kept\|failed), path, note}], last_install: {status(ok\|failed), target, reason, at, backup?, detail?}\|null}`。每个平台只留一份当前发布的包（包里只有程序、不带数据）；`installable` 是本机平台上比自己新的那份（没有为 null）；`data_dir` 是安装前留数据快照的地方，`leftovers` / `last_install` 与终端 `GET /api/update/status` 同形 | 401 |
| DELETE | `/api/update/{platform}` | 管理员 | → `{ok, package}`。撤销该平台的更新包：终端下次检查回到「已是最新」，已下载未安装的包留在终端上不动 | 404 该平台没有发布过更新包；401 / 403 |
| GET | `/api/update/github/config` | 登录即可 | → `{repo, proxy, has_token}`（token 只写不读）。存在 hub 库 settings 的 `update_github` 键里 | 401 |
| PUT | `/api/update/github/config` | 管理员 | `{repo?(owner/name), token?(没传=保留原值，空串=清除), proxy?(http(s)://…，可选)}` → 同上。从 GitHub Releases 拉更新包要用的私仓配置 | 422 repo 不是 owner/name 形式 / 代理地址协议不对；401 / 403 |
| POST | `/api/update/github/pull` | 管理员 | `{tag?(不填=最新发布), platform?(缺省本机平台，要给另一种平台的终端发包时再拉一次)}` → 201 `{message, package}`。从 GitHub Releases 找到该平台的 `testsystem-<版本>-<平台>` 资产，按 302 签名地址断点续传下载，校验后发布。网络不稳时可能要几十秒到几分钟 | 409 未配置 repo 或 token；404 该发布上没有这个平台的更新包；502 GitHub API 或下载失败（带原因）；401 / 403 |
| POST | `/api/update/install-self` | 管理员 | → `{message, target_version, backup}`。用本平台已发布的包安装服务端自己（流程与终端一致：先留一份数据快照 → 优雅停机 → 更新脚本只换程序目录，`hub-data` 与配置不动 → 重启 → 健康检查，起不来自动回滚并用快照还原数据；仅打包版支持，Linux 上由非 root 的 systemd 服务运行时拒绝）。服务端是厂内 Hub 时各终端不受影响，重启期间它们的同步请求短暂失败后会自动恢复 | 404 本平台没有发布过更新包；409 版本不比当前新 / 源码运行 / 容器里运行 / 暂存失败 / 程序目录的上一级不可写 / 备份没有成功；401 / 403 |

上传发布 `POST /api/update/upload`（请求体是包的原始字节，`?name=&notes=`，201 `{message, package}`）与删除更新留下的目录 `DELETE /api/update/leftovers`（含数据的旧目录 409）都和终端同路径，表写在 12.1 节。

**看板、实时与统计**（都是 `GET`、登录即可；`range` 取 `today` / `24h` / `7d` / `30d`，云端角色另有 `?site=`）：

| 方法 | 路径 | 权限 | 请求 → 返回 | 错误 |
| --- | --- | --- | --- | --- |
| GET | `/api/hub/dashboard` | 登录即可 | `?range=today&product=&station=&site=` → `{range, product, station, site, offset_minutes, generated_at, cache_age_s, data_revision, period, kpis, previous, trend, by_station, by_product, by_operator, by_flow, fail_ranking, repairs, latest, hourly, aborted, abnormal, debug, mes, scans, flash, aging}`。口径见 [HUB_ARCHITECTURE.md](HUB_ARCHITECTURE.md) 第 8 节；`data_revision` 是算这份看板时的统计数据代数（有测试数据落库才变），与 `/api/hub/live` 的一致说明已是最新 | 401；422 `range 只能是 today / 24h / 7d / 30d` |
| GET | `/api/hub/dashboard/settings` | 登录即可 | → `{daily_target, aging_pass_keep_days}` | 401 |
| PUT | `/api/hub/dashboard/settings` | 管理员 | `{daily_target?(0~10⁷), aging_pass_keep_days?(0~3650)}` → 同上。没传的项保留原值 | 401 / 403；422 |
| GET | `/api/hub/live` | 登录即可 | → `{supported, server_time, offline_after_s, latest_revision, data_revision, terminals, summary, testing: [在测产品], aging: [老化概况]}`。云端 `supported: false`；`data_revision` 是统计数据代数，每有一批测试数据落库就变（心跳不算） | 401 |
| GET | `/api/hub/stats/aging` | 登录即可 | `?range=&product=&station=&site=` → `{summary, by_job, by_product, by_station, first_fail, fail_reasons, trend}` | 401；422 |
| GET | `/api/hub/stats/aging/metrics` | 登录即可 | `?station=&job=&channel=&points=(10~2000)&rows=(10~20000)&site=` → 一个老化任务（或其中一个通道）最近若干轮的监控变量：统计值、趋势序列与停机限值 | 401；422 |
| GET | `/api/hub/stats/flash` | 登录即可 | 同筛选 → `{summary, by_firmware, by_backend, by_target, by_product, by_station, by_operator, by_status, reasons, job_reasons, active_jobs, trend}` | 401；422 |
| GET | `/api/hub/stats/items` | 登录即可 | 同筛选，另有 `?item=`（测试项名；给了就出该测试项的明细与 SPC 序列，否则是全部测试项的排行）→ `{summary, items, trend}` | 401；422 |
| GET | `/api/hub/stats/sn-duration` | 需 `items` 功能（同测试项分析） | 同筛选，另有 `?flow_uid=`（流程 uid）→ 跑完全部测试项的 SN 整机时长统计 `{summary: {runs, sns, flows, pass, pass_rate, avg_ms, p50_ms, p90_ms, min_ms, max_ms}, histogram, flow_options, flows, sns, sn_total, truncated}` | 401；403；422 |
| GET | `/api/hub/stats/stations` | 登录即可 | 同筛选 → `{summary, stations: [{在线 / 有活 / 在测 / 调试 / 老化 / 烧录时长, 利用率, 节拍, 测试量, 良率}], distribution, activity_supported}` | 401；422 |
| GET | `/api/hub/stats/audit` | 登录即可 | `?range=&username=&action=&q=&site=(云端单站筛选)&source=(all\|terminal\|console)&logins=(是否含登录事件)&limit=(≤500)` → `{site, summary, by_action, by_user, by_station, failures, events, actions, users, trend}` | 401；404；422 |
| GET | `/api/hub/audit` | 登录即可 | `?username=&action=&limit=&offset=` → `{total, items: [控制台操作日志], actions: [可筛选的操作名]}` | 401 |
| GET | `/api/hub/sn/{sn}` | 登录即可 | `?site=` → 这个 SN 的扫码、测试、烧录、老化、维修、调试时间线与各类明细。云端不指定站点时逐站点查找 | 404 |

**流程编排**：

| 方法 | 路径 | 权限 | 请求 → 返回 | 错误 |
| --- | --- | --- | --- | --- |
| POST | `/api/scripts/{script_id}/publish` | 流程编排 | 查询参数 `expected_draft_at` → `{message, flow, revision, changed}`。完整校验，内容变化时升版本并启用，写变更日志并消费草稿。内容未变只清理已复核的草稿 | 404；409 无草稿、草稿或正式版本已变更；422 校验不通过 |
| POST | `/api/scripts/{script_id}/draft/discard` | 流程编排 | 已发布流程放弃草稿 → `{ok, flow}`，正式版本不受影响；从未发布过的流程（version=0）连同草稿行一起移除 → `{ok, deleted: true, id, name, message}`（不留空壳流程） | 401 / 403；404 流程不存在 |
| POST | `/api/scripts/{script_id}/enable` | 流程编排 | → `{message, …}`。重新启用已停用的流程，不升版本；下发到各终端 | 404；409 `流程还没有发布，先发布再启用 / 停用` |
| GET | `/api/scripts/{script_id}/distribution` | 登录即可 | `?site=` → 这份流程下发到各终端的进度：哪几台已经拿到、哪几台还没拉（离线 / 版本落后） | 404 |
| POST | `/api/comm-items` | 流程编排 | `{name?(≤40，留空自动生成), protocol(≤32), label(≤40)}` → 201 `{message, …}`。只登记名字 / 协议类型 / 显示名，不含连接配置 | 422 `不支持的协议类型：…` / 名字不合法；409 是内置通讯项的名字 / `通讯项 … 已存在` |
| PUT | `/api/comm-items/{name}` | 流程编排 | `{label(≤40)}` → `{message, name, label}`（只改显示名，引用它的流程不受影响） | 404 `通讯项 … 没有在目录里登记` |
| DELETE | `/api/comm-items/{name}` | 流程编排 | → `{ok, name, label, message}`。从目录移除 | 404；409 `通讯项 … 仍被流程引用（…），请先改这些流程` |

**维修登记**：

| 方法 | 路径 | 权限 | 请求 → 返回 | 错误 |
| --- | --- | --- | --- | --- |
| GET | `/api/repairs` | 登录即可 | `?sn=&product_model=&station=&result=&defect_code=&date_from=&date_to=&site=&limit=(≤200)&offset=` → `{total, items: [维修记录]}` | 401 |
| POST | `/api/repairs` | 报告与维修 | `{sn?, product_model?, station_code?, flow_uid?, report_no?, defect_code?, phenomenon?, cause?, action?, parts?, operator?, result?: FIXED\|SCRAP\|PENDING}` → 201 维修记录。带 `report_no` 时产品 / 工站 / 流程按报告自动填。`defect_code` 若填必须是不良代码字典（`/api/repair-codes`）里已有的编码 | 422 `SN 不能为空` / `不良代码 … 不在字典里`；404 `报告 … 不存在` |
| GET | `/api/repairs/{repair_id}` | 登录即可 | `?site=` → 维修记录 | 404 |
| PUT | `/api/repairs/{repair_id}` | 报告与维修 | 同登记字段（只更新带上的；登记人与登记时间不变） → 维修记录 | 404 |
| DELETE | `/api/repairs/{repair_id}` | 报告与维修 | → `{ok, …}`。各终端与云端同步删除 | 404 |
| GET | `/api/repair-codes` | 登录即可 | `?site=` → `[{code, name, category, sort, in_use, updated_at}]` | 401 |
| PUT | `/api/repair-codes` | 报告与维修 | `{items: [{code, name, category?, sort?}]}`（**全量**，最多 200 条） → 同上。不在列表里且没被维修记录用到的编码删除 | 422 编码不合法（大写字母开头，字母 / 数字 / 下划线，≤64） |

**多终端并线补充**　新生产报告增加 `device_id` 和 `flow_uid`，报告号为 45 个字符。Hub 报告列表与详情返回这两个标识，历史记录可能为空。烧录记录、烧录任务和老化轮次按工站、设备和本地流水号判重。厂内 Hub 用已登记设备身份区分来源，站点转发时保留原设备标识。状态快照需要递增的 `seq`。详见[上线验收](LINE_COMMISSIONING.md)。

**报告**（服务端按**报告号**操作；终端上是按报告 id）：

| 方法 | 路径 | 权限 | 请求 → 返回 | 错误 |
| --- | --- | --- | --- | --- |
| GET | `/api/reports/{report_no}` | 登录即可 | `?site=` → `{…列表字段, images: [{filename, name, item_id, bytes, sha256, quality}], 其余为完整报告 JSON}`（`images` 为随报告上传的摄像头抓图清单，`quality` 为 Hub 入库时用 Pillow 算出的画质指标，老报告无画质数据时为 `{}`，清单本身老报告为 `[]`） | 404 |
| GET | `/api/reports/{report_no}/download` | 登录即可 | `?site=` → 报告 JSON 文件（文件名即报告编号） | 404；410 报告文件缺失 |
| GET | `/api/reports/{report_no}/images/{filename}` | 登录即可 | `?site=` → 报告抓图图片文件（`image/jpeg` / `image/png`），`filename` 取详情 `images[].filename` | 404 报告或图片不存在（含非管理员访问回收站报告） |
| GET | `/api/reports/{report_no}/attachments/{filename}` | 登录即可 | `?site=` → 报告随附 Excel 附件下载（`.xlsx` 文件流），`filename` 取详情 `attachments[].filename` | 404 报告或附件不存在（含非管理员访问回收站报告） |
| GET | `/api/hub/stats/camera` | 登录即可 | `?range=today\|24h\|7d\|30d&product=&station=&site=&prefix=摄像头测试&failure_limit=24` → 摄像头专项统计：`{quality_labels, summary: {runs, pass_rate, fail_rate, fpy_rate, avg_duration_ms, p95_duration_ms, …}, steps: [{item, tests, pass, fail, pass_rate, fail_rate, first_pass_rate, retry_rate, avg_duration_ms, p95_duration_ms, quality: {sharpness: {n, mean, std, min, p10, p50, p90, max}, …}, fail_messages}], trend, by_station, by_operator, by_product, failures: [{report_no, site, item_id, item_name, sn, station, finished_at, message, images, quality}]}`（`prefix` 按测试项名前缀聚合，一次通过指 `attempts<=1` 且 PASS；画质指标由 Hub 对上传抓图计算并随 `index.json` 保存，只统计分布不参与合格判定） | 401；422 `range` 非法或 `failure_limit` 越界 |
| DELETE | `/api/reports/{report_no}` | 管理员 | `?site=` → `{message, report}`。进回收站，可恢复 | 404；409 `报告已经在回收站里` |
| POST | `/api/reports/{report_no}/restore` | 管理员 | `?site=` → `{message, report}`。从回收站恢复 | 404；409 `报告不在回收站里` |
| DELETE | `/api/reports/{report_no}/purge` | 管理员 | `?site=` → `{ok, report_no, message}`。连同报告文件一起删除，不可恢复 | 404；409 `只能彻底删除回收站里的报告` |

**页面**：`GET /` 是控制台入口 `hub.html`（构建产物缺失时回退到随包的轻量管理页）；`GET /legacy` 始终是旧版轻量管理页；
`/static/` 提供控制台的脚本与样式（每次都向服务端确认一次，没有就 304）。控制台是单页应用（哈希路由）：`#/` 看板、
`#/stats/*` 统计、`#/flows` 流程编排、`#/master` 产品与工站、`#/firmware` 固件仓库、`#/repairs` 维修登记、
`#/reports` 测试报告、`#/terminals` 终端管理、`#/sites` 站点管理（云端）、`#/uplink` 云端上报、`#/users` 账号权限、
`#/update` 系统更新、`#/system` 系统概览。使用说明见 [HUB_CONSOLE.md](HUB_CONSOLE.md)。

## 13.3 终端账号集中管理与 SN 集中判定接口

以下接口用于「终端账号与权限双向同步、固件双向同步、SN 已测记录由 Hub 统一判定」。

### 13.3.1 Hub 控制台的终端账号管理（下发给所有生产测试终端登录用）

Hub 控制台「账号权限 → 终端登录账号」页签使用这组接口。账号存于 Hub 的 `terminal_accounts` 表（与 Hub 控制台自身 `users` 分开），经主数据 `user` 实体（`changes` 流）下发到终端 `users` 表；终端本地也可修改并推送回 Hub，冲突时以 `updated_at` 最后修改时间最新者收敛。口令以 PBKDF2 盐+哈希存储与下发，终端离线也能校验登录。`user` 实体不参与上报云端。

| 方法 | 路径 | 权限 | 请求 → 响应 | 主要错误 |
| --- | --- | --- | --- | --- |
| GET | `/api/hub/terminal-users` | 管理员 | → 终端账号公开对象数组 `[{username, display_name, role, features, enabled, deletable, revision, created_at, updated_at}]`（不含口令哈希/盐） | 401 / 403 |
| POST | `/api/hub/terminal-users` | 管理员 | `{username, display_name, role, password, features?}` → 201 终端账号对象。创建后经 `ctx.apply` 写 `changes` 并长轮询广播到各终端 | 409 `用户名已存在`；422 用户名/角色/密码/功能不合法 |
| PUT | `/api/hub/terminal-users/{username}/features` | 管理员 | `{features: 终端功能键[]}` → 终端账号对象（管理员角色恒全部功能） | 404 终端账号不存在；422 角色为 admin 或未知功能键 |
| PUT | `/api/hub/terminal-users/{username}/enabled` | 管理员 | `{enabled}` → 终端账号对象；停用时至少保留一个启用的 admin 终端账号；下发后终端旧会话失效 | 404；422 至少保留一个 admin |
| PUT | `/api/hub/terminal-users/{username}/password` | 管理员 | `{password(8~128)}` → `{message}`。生成新盐与 PBKDF2 哈希并下发，终端旧会话失效 | 404；422 密码长度 |
| DELETE | `/api/hub/terminal-users/{username}` | 管理员 | → `{message, username}`。只能删已停用的非内置账号；删除墓碑同步到各终端 | 404；422 启用中不可删 / 内置默认不可删 |
| GET | `/api/hub/terminal-user-features` | 管理员 | → `{features: [{key, label}], role_defaults}`（**终端**功能目录与角色默认功能，区别于 Hub 控制台功能目录） | 401 / 403 |

### 13.3.2 设备侧账号快照、固件上传与 SN 集中校验接口（设备 token 认证）

| 方法 | 路径 | 权限 | 请求 → 响应 | 主要错误 |
| --- | --- | --- | --- | --- |
| GET | `/api/v1/master/terminal-users` | 设备 token | → `{hub_id, users: [终端账号全量载荷含 password_salt/password_hash], server_time}`。供终端首次同步对齐初始 `revision=0` 默认账号（站点接入账号 `*` 不可调用） | 401；403 站点账号不可拉 |
| POST | `/api/v1/firmware/upload` | 设备 token | 请求体为固件原始字节，`?name=&version=&product_model=&component=&description=&set_active=` → `{revision, sha256, size}`。终端把本地登记的固件传进 Hub 固件仓并经 `ctx.apply(merge_latest=True)` 发布广播到各终端 | 401；422 文件名/大小不合法 |
| POST | `/api/v1/firmware/activate-sha` | 设备 token | `{name, sha256}` → `{ok, version}`。终端把指定已存在于 Hub 固件仓的版本设为当前版本并广播下发 | 401；404 版本不在 Hub 固件仓 |
| DELETE | `/api/v1/firmware/{name}` | 设备 token | → `{ok, deleted}`。终端删除固件后同步到 Hub（仍被流程引用时拒绝），经 `changes` 分发删除 | 401；409 仍被流程引用 |
| POST | `/api/v1/sn-guard/check` | 设备 token | `{sn, flow_uid, product_model, repeat_guard, max_attempts}` → `{ok, allowed, reason, message, passed, attempts, server_time}`。只查不锁：按 Hub 全部未删除正式报告按「SN + flow_uid」判合格/次数，并查未过期在测租约与型号绑定 | 401；403 站点账号 |
| POST | `/api/v1/sn-guard/claim` | 设备 token | 同上 + `{run_id, operator, station_code, lease_ttl_s?}` → 同上（允许时带 `expires_at`）。在 `BEGIN IMMEDIATE` 事务内原子判定并占用 `sn_test_leases`（同 SN 全局互斥），同一 `run_id` 重试幂等 | 401；403；422 缺 run_id/SN |
| POST | `/api/v1/sn-guard/release` | 设备 token | `{run_id}` → `{ok, released}`。主动释放本运行持有的租约（运行包上传 `/api/v1/ingest/run` 时 Hub 也会按 `run_id` 自动释放） | 401 |
| POST | `/api/v1/sn-guard/renew` | 设备 token | `{run_ids: [...], lease_ttl_s?}` → `{ok, renewed}`。测试进行中终端心跳周期为未过期的在测租约延长有效期；死机断网不再续约到期自动解锁 | 401 |

终端侧与 SN 策略相关的设置项（`GET/PUT /api/settings`，管理员可改）：`sn_hub_guard`（bool，默认 true，连上 Hub 时由 Hub 集中判定已测 SN 与在测占用）、`sn_offline_policy`（`local` 默认按本机本地规则 / `allow` 断网放行联网补传 / `forbid` 强制开启集中守卫，未配置、停用或失联均禁止正式开测）。SN 格式正则 `sn_pattern` 始终在本机校验。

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

导出 v1 步骤式流程为 Excel（已保存流程或编辑器草稿）：

```bash
curl -s -b cookie.txt -o "流程.xlsx" "http://127.0.0.1:8000/api/scripts/12/export-table"
curl -s -b cookie.txt -H "Content-Type: application/json" \
  -d '{"definition": {"schema_version": 1, "name": "导出测试", "product_model": "PM-1", "steps": [...]}}' \
  "http://127.0.0.1:8000/api/scripts/export-table"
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

## 18. 0.6.0 的改动（相对提交 `2db834f`）

0.6.0 相对 0.5.0 变更记录定稿的提交 `2db834f`（2026-12-07）没有新增接口，3 组已有接口的行为有变化。来历和升级注意事项见[变更记录](CHANGELOG.md)，这里只列接口层面的对照，方便对接时逐条核对。

**行为有变化的已有接口**

| 接口 | 变化 |
| --- | --- |
| `PUT /api/mes/config` | `master_data` 新增 `simulator_enabled`（布尔，默认 true，非布尔 422）；关闭时保存会顺带清掉模拟器同步来的主数据行，响应在配置对象上追加 `purged_simulator`（本次清理条数，未清理为 0） |
| `GET /api/mes/products`、`GET /api/mes/stations` | 响应新增 `simulator_enabled`（当前模拟数据开关状态） |
| `POST /api/mes/sync` | 模拟数据关闭且数据来源为模拟器时返回 422 `模拟数据已关闭，无法从模拟器同步…`（以前模拟器模式总是可同步） |

**没有新增数据表**，`mes_products` / `mes_stations` 补了 `sync_mode` 列（服务启动时自动补，不需要手工迁移）。
## 19. 0.7.0 的改动（相对提交 `1fc8af6`）

0.7.0 相对 0.6.0（合并提交 `1fc8af6`，2026-12-08）新增 5 组接口、改动 2 组已有接口，另有烧录后端目录与权限模型扩容。来历和升级注意事项见[变更记录](CHANGELOG.md)。

**新增接口**（每组接口的字段、权限与错误码以第 4 / 7 节的表格为准，这里只列清单）

- 烧录通道：`GET|PUT /api/flasher/profiles`（读取放宽给烧录台与流程编排；保存仅固件管理/管理员，同步旧 `flasher` 键）
- 本机串口：`GET /api/serial-ports`（烧录通道 / 通讯配置 / 手动控制的串口下拉）
- 烧录台任务：`POST /api/flash-jobs`（批量提交，跨提交的同串口任务排队执行）、`GET /api/flash-jobs/active`（轮询进度）、`GET /api/flash-jobs`（历史）、`GET /api/flash-jobs/{job_id}`（按 ID 单查）、`POST /api/flash-jobs/{job_id}/cancel`（只取消排队中的）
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

## 20. 0.7.1 的改动（相对提交 `45a943a`）

纯打包修复，接口无变化：`GET /api/flashers` 在 0.7.0 的 Windows 发布包里因 flashers 子包未被打进程序而 500（后端类型下拉为空的根因）；0.7.1 起 `flasher_catalog()` 对单个后端模块加载失败降级标记为不可用。详见[变更记录](CHANGELOG.md)。

---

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

## 23. 0.10.0 的改动（相对提交 `d9ef77c`）

0.10.0 相对 0.9.0（合并提交 `d9ef77c`，2026-12-10）的主要变化：主数据服务端（Hub）与云端汇总整套落地（接口见第 13.1 / 13.2 节）、系统在线更新（服务端与终端，12.1 节与设备接口）、设备信号点表、账号删除，以及两轮黑盒测试报告 21 个缺陷的修复——其中 `/api/v1/ingest/run` 的冲突行为有契约级变化，见下表。来历与升级注意事项见[变更记录](CHANGELOG.md)。

**新增接口**（字段与错误码以对应章节为准，这里只列分组）

| 模块 | 接口 |
| --- | --- |
| 主数据服务端与云端 | `/api/hub/…` 与 `/api/v1/…` 整组（主数据同步、终端登记 / 自助接入、心跳、测试数据上行、看板与统计），见第 13.1 / 13.2 节 |
| 在线更新（服务端 / 云端） | `GET /api/update`、`POST /api/update/upload`、`DELETE /api/update/{platform}`、`GET/PUT /api/update/github/config`、`POST /api/update/github/pull`、`POST /api/update/install-self`（12.1 节） |
| 在线更新（终端与设备） | 终端本机 `GET /api/update/status`、`POST /api/update/check`、`POST /api/update/install`、`PUT /api/update/config`；设备 token `GET /api/v1/update/latest`、`GET /api/v1/update/download/{package_id}` |
| 设备信号（点表） | `GET /api/comm-items/{name}/signals`、`POST /api/protocols/{name}/signals/test`（内置信号目录只读展示，自定义信号增删改与试读） |
| 手动控制 | `POST /api/manual/carvera/frame`（文本 / HEX 指令按固件收包格式组帧下发并回显应答） |
| 账号 | `DELETE /api/auth/users/{username}`（已停用的账号可删；内置 admin / operator 只能停用） |

**有变化的接口**

| 接口 | 变化 |
| --- | --- |
| `POST /api/v1/ingest/run` | 判重与 `run.id` 冲突检查移进写事务：并发首传同一份新报告不再撞唯一约束冒 500，后到的按 `{ok, duplicate: true}` 幂等返回；`run.id` 被别的工站占用回 409 `run_station_conflict`、已对应别的报告号回 409 `run_report_conflict`（终端发件箱把 400/409/422 记进同步错误后确认，不再无限重试）。批量数组与整数字段类型不对一律 422 并带字段名 |
| `POST /api/v1/ingest/report-state` | 终端只能改本工站的报告和自己传上来的报告，越权按 `{ok, ignored: true}` 返回并记操作日志「终端越权上报（已拒绝）」；事件带 `username` 记入 `deleted_by`；`purge` 只对回收站里的报告生效 |
| `POST /api/v1/ingest/*` | 批量数组必须是对象数组、整数字段必须是数字，类型不对 422（不再 500），终端同步队列不再反复重试坏数据 |
| `GET /api/scripts` | 默认不再带 `definition`（改发摘要与 `step_count`）；按需取 `GET /api/scripts/{script_id}`，导出全部用 `?include=definition` |
| `GET /api/dashboard` | 新增 `failed`、`today_failed`、`today_yield`、`fail_ranking`、`fail_ranking_days`；只统计未删除的报告；`active_run_id` 不含调试运行 |
| `GET /api/reports/{id}/download`、`GET /api/hub/reports/{report_no}/download` | 回收站里的报告仅管理员可下载；库里有记录但文件缺失返回 410（原 500） |
| `GET /api/aging/jobs/{job_id}/export` | 任务不存在返回 404（存在性校验提前到响应头写出之前） |
| `POST /api/test-runs/{run_id}/interaction` | 对不存在的运行返回 404（原 409，分不出「运行不存在」与「交互已处理」） |
| `POST /api/repairs`、`PUT /api/repairs/{id}` | `defect_code` 必须在不良代码字典里（留空放行） |
| 系统设置 | 工位 / 默认操作员 / SN 规则不接受纯空白（strip 后为空 422） |
| `GET /api/hub/reports`（Hub 控制台） | 回收站口径：`deleted=true/false` 精确筛选；彻底删除从库里消失 |

**数据与迁移**

- Hub 库结构 v3→v5（启动自动迁移）：v3 流程数字 id 与草稿、固件仓库、维修登记、终端心跳活动时长、报告的 MES 结果与回收站信息、老化 / 烧录台 / 调试 / 扫码明细；v4 终端自助接入码；v5 在线更新包 `update_packages`。
- 终端库：`reports` 新增 `fail_names_json` 与覆盖索引 `idx_reports_deleted_finished`（启动自动补，老报告看板按需回填）。
- 仓库新增 `src/data`（产线流程库、加工文件与固件仓）；CI 发版包自动注入这份数据（默认脱敏：账号与会话密钥不进包，首启重建 `admin / operator` 默认账号）。

## 24. 0.11.0 的改动（相对提交 `3fafd90`）

0.11.0 相对 0.10.0（tag 提交 `3fafd90`，2026-12-13）的变化很小：烧录记录删除的两个新接口、全站密码输入框的「显示密码」切换（纯前端）、数据同步页开关的可视化（纯前端）。字段与错误码以第 7 节的表格为准。

**新增接口**

| 接口 | 说明 |
| --- | --- |
| `DELETE /api/flash-records/{record_id}` | 删除一条烧录记录（烧录台追溯页单条删除）；只删终端本地，已同步到主服务端的副本保留；记录引用的工具日志文件一并清理。404 记录不存在 |
| `DELETE /api/flash-records` | 按筛选条件批量删除（`sn`/`product`/`ok`/`date_from`/`date_to`），**不带筛选 = 删除全部**（页面二次确认）；口径同上。422 日期或结果筛选值无效 |

**界面变化（接口不变）**

- 全站密码与密钥输入框（登录、改密、账号管理、接入码 / 设备 token、站点 token、GitHub token）右侧新增「显示密码」眼睛按钮（新组件 `PasswordInput`）。
- 数据同步页「启用同步 / 自动查找主服务端 / 校验 HTTPS 证书」补上可见的滑动开关（以前只有文字，看不出是开关）。

## 25. 0.12.0 的改动（相对提交 `87def15`）

0.12.0 相对 0.11.0（tag 提交 `87def15`，2026-12-16）的主要变化：固件仓版本化（内容寻址 + 多版本 + 激活回滚）、设备操控三合一页（新「机器配置」标签）、人工弹窗带上设备诊断快照（`interactions[].diagnostics`）、测试项失败重测询问与人工弹窗重测、动作级屏蔽、蓝牙配网动作、Carvera 全指令异步结果行与忙态处理。字段与错误码以对应章节的表格为准。

**新增接口**

| 模块 | 接口 |
| --- | --- |
| 固件 | `POST /api/firmware/{entry_id}/activate`（把一个历史版本设回当前版本 / 回滚；流程与烧录台里没钉版本的引用从此烧这一版）。404 `固件未登记：…` |

**有变化的接口**

| 接口 | 变化 |
| --- | --- |
| `GET /api/firmware` | 同名固件的**全部版本**各一条，`active: true` 是当前版本；固件以文件名为身份做版本管理（同名重新登记 = 新增版本条目，旧版本与文件保留） |
| `POST /api/firmware`、`POST /api/firmware/upload` | 新增 `component`、`set_active`（默认 true）；内容寻址存 `blobs/<sha256><扩展名>`；**同名同版本号唯一**：被另一份内容占用时拒绝登记（422 `版本号已存在：…`；Hub 409 回滚不留变更日志） |
| `POST /api/firmware/{name}/verify` | 参数可为固件名（校验**当前版本**）、条目 ID 或 `名称@版本`（校验钉住的版本） |
| `DELETE /api/firmware/{name}` | 按条目 ID 或 `名称@版本` 删**单个版本**；按裸固件名删该固件名的**全部版本**；删当前版本且还有剩余时当前版本自动移到剩余最新一版；返回多 `removed[]`；引用检查覆盖钉住被删版本与排队 / 执行中任务 |
| `POST /api/v1/ingest/flash` | 新增 `job`（单个任务对象，终端上行口径；`jobs` 数组仍兼容并存）；非法元素 / 字段类型 422 并带字段名（修复 Hub 原先静默丢弃 `jobs` 数组） |
| `GET /api/test-runs/{run_id}`（运行详情） | `interactions[]` 新增可选 `diagnostics`（当前测试项通讯项为 Carvera 协议时带 `{status, diag, updated_at, error?}`，弹窗等待期间每秒刷新；读取失败只用于弹窗提示、不拦截流程）；`interactions[].kind` 增加 `retry_ask`（测试项失败后的重测询问弹窗） |

**流程与数据**

- 流程动作新增 `"disabled": true`（动作级屏蔽：执行时跳过、不占测试项时限与通讯）；测试项新增 `"retry_ask": true`（失败弹窗询问是否重测，老化流程禁用）；新动作 `ble_provision`（蓝牙 BluFi 配网：SSID / 密码 / 设备名 / MAC 支持 `${变量}`，自带蓝牙链路不占通讯项）。
- 数据迁移（启动自动，无需手工）：终端库 `flash_jobs` 补 `firmware_id` 列；Hub 库结构 v5→v6（`firmware` 表主键改为 `id`、加 `active`，同名多版本并存）；固件仓文件迁入内容寻址 `blobs/<sha256><扩展名>`，老 `firmware.json` 条目自动补 `stored_name` / `active`。
- 设备操控页：`/manual`、`/diagnostics` 旧路径重定向到 `/device?tab=…`。

## 26. 0.12.0 之后的改动（相对 0.12.0，工作区提交 `f999eca`）

0.12.0 之后（2026-12-17 ~ 12-22，随后随 0.13.0～0.15.1 发布）的接口变化，字段与错误码以对应章节为准；完整的功能叙述见 [CHANGELOG](CHANGELOG.md) 的对应版本节。

**新增接口**

| 模块 | 接口 |
| --- | --- |
| 生产测试 | `POST /api/test-runs/{run_id}/stop`（操作员手动停止执行中的测试，生产台「停止测试」按钮；与人工弹窗「终止测试」同一终止机制，运行按“人为终止”判 FAIL 并照常出报告。404 运行不存在；409 已结束 / 调试运行请走 `/debug` 的 `stop`） |
| 固件部件 | `GET /api/firmware/components`（名单 + 引用数）、`POST /api/firmware/components`（新增）、`PUT /api/firmware/components/{name}`（改名，引用条目跟随）、`DELETE /api/firmware/components/{name}`（被固件版本引用时 409） |
| 流程 | `POST /api/scripts/export-table`（导出**当前草稿**为 Excel 详细格式）、`GET /api/scripts/{id}/export-table`（导出已保存版本；v2 / 校验失败 422） |
| 手动控制 | `GET /api/manual/carvera/files`（手动页「文件」标签文件管理器列目录：只用当前手动连接，未连接 409）、`POST /api/manual/carvera/files/upload`（浏览器选的文件直传到设备目录，请求体为文件原始字节） |

**有变化的接口**

| 接口 | 变化 |
| --- | --- |
| `POST /api/flash-jobs` | `items[]` 新增 `options`（任务级烧录选项 `{erase, verify, reset, timeout_ms?}`，与默认值合并后存 `flash_jobs.options_json`，执行时优先于通道/后端默认） |
| `GET` / `PUT /api/flash-bench` | `rows[]` 新增 `options`（行内保存的任务级烧录选项，随工作台状态持久化） |
| `GET` / `PUT /api/settings` | 返回与可写字段新增 `report_save_dir`（默认 `reports`，报告 PDF 归档目录）、`flash_job_parallel`（默认 4）、`flash_stall_timeout_s`（默认 180）、`update_auto_check`（默认 true）、`firmware_components`（名单，维护走部件接口） |
| `POST /api/scripts/import-table` | 支持**详细格式**（含「动作序号」列、一行一个动作的导出格式）导入，与简易格式自动区分 |
| `GET /api/test-runs/{run_id}` | `interactions[].kind` 增加 `continue_ask`（运行带 `ask_on_fail` 时步骤失败后的「继续后续测试」问询） |
| `list_files`（`POST /api/manual/carvera/execute`、`GET /api/protocols/carvera/files`、流程 `execute` 动作） | 设备上带空格的文件名不再被截断：名称按行尾的「大小 日期」切出，`size` / `date` 不再错位（如 `Y-0-280 (Min-210) - 副本.NC 283 20261223141020`）；不带 `-s` 的目录项整行按名称处理 |

**流程与数据**

- 新动作 `probe_alloc`（无线探针地址分配：SN 的 R 后 7 位批次非零位+序列去一零拼接 5 位地址 + 台账防重复不共用，`mode` 为 `batch_serial_drop_zero`；Excel 详细格式已支持导出/导入）；`input` 动作新增 `optional_if_set`（变量已有值跳过弹窗）与 `input_mode` 显式取值（`yes_no` / `number` / `text`）；`execute` 的 Carvera 操作新增 `raw_frame`（下发完整 0x8668 帧）与裸文本 `model` / `sys_time`。
- 测试项新增 `diagnostic_params`（人工弹窗显示哪些设备诊断参数，key 数组最多 64 项；不勾 = 弹窗不显示诊断区、后端不查设备）。
- 数据迁移（启动自动，无需手工）：终端库 `flash_jobs` 补 `options_json` 列。
- 内置 Carvera 信号目录 80 → 83 个（`GET /api/comm-items/{name}/signals`）。
- 内置仿真（Carvera `transport: simulator`）：`mkdir` 建出的空目录现在也会出现在 `ls` 里（与真机一致，之前目录只由文件路径隐含，空目录列不出来），`rm` 能删掉这种空目录。

## 27. 0.16.0 的改动（相对 0.15.1）

0.15.1 之后（2026-12-27，0.16.0 发布）的接口变化。这一轮是发布与数据布局的改版——**发布包里只有程序，不带任何数据**，程序目录与数据目录彻底分开，在线更新只换程序目录。字段与错误码以对应章节的表格为准；完整的功能叙述见 [CHANGELOG](CHANGELOG.md) 的 0.16.0 节。

**新增接口**

| 模块 | 接口 |
| --- | --- |
| 在线更新（终端） | `POST /api/update/upload`（没接主服务端的终端把本地更新包上传给本机安装，201 返回更新状态）、`DELETE /api/update/local`（丢掉本地上传的包） |
| 在线更新（终端 / 主服务端 / 云端同路径） | `DELETE /api/update/leftovers?path=`（删除更新留下的目录：只删上一版程序目录与启动失败已回滚的那一版；含数据或配置的旧目录 409） |

**有变化的接口**

| 接口 | 变化 |
| --- | --- |
| `GET /api/update/status` | `available` 新增 `source`（`hub` 主服务端分发的 / `local` 本地上传的）；`staged` 新增 `platform`、`filename`、`archive`（去掉 `release`）；`last_install` 新增 `backup`（安装前数据快照的路径）、`detail`（失败原因的人话说明）；新增 `program_dir`、`data_dir`（程序目录与数据目录的位置）与 `leftovers[]`（`kind`：`previous` 上一版程序目录 / `kept` 含数据或配置的旧目录 / `failed` 启动失败已回滚的那一版） |
| `POST /api/update/install` | 安装前先留一份数据快照（备份不了就不装，409）；返回新增 `backup`；409 的原因新增「暂存文件丢失」「程序目录的上一级不可写」「安装前的数据备份没有成功」「上一轮的旧程序目录被占用」 |
| `GET /api/update`、`POST /api/update/install-self`（主服务端 / 云端） | 总览新增 `data_dir`、`leftovers`、`last_install`（与终端同形）；自更新同样先留数据快照，返回新增 `backup` |
| `GET` / `POST /api/backup`、`GET` / `POST /api/hub/backup` | 备份对象新增 `kind`（`manual` / `auto` / `pre-update`）、`dirs`（带进了哪些数据目录）、`skipped`（快照里没带的目录数）；备份内容从「数据库 + 固件仓」扩大为数据库 + 数据目录下全部现网数据 + 配置文件副本（清单 `format: 2`，格式 1 的旧备份照样能恢复） |

**配置与部署**

- 配置文件与数据目录默认在程序目录**外面**：打包版按 `TESTSYSTEM_CONFIG` → 程序目录的上一级 `testsystem*.conf` → 程序目录内（旧布局）的顺序找配置；`[paths] data_dir` 的相对路径以程序目录的上一级为基准（终端 `data/`、主服务端 `hub-data/`、云端 `cloud-data/`）。接口里出现的绝对路径（`program_dir` / `data_dir`、报告归档目录等）相应变化。源码运行时位置不变。
- 从 0.15.1 及更早的版本升级：第一次要手动，并把旧的 `data/`、`*.conf` 从程序目录挪到程序目录旁边（新版本首次启动发现程序目录里还留着旧布局且不产生歧义时也会自动挪），见[部署手册](DEPLOY.md) 3.4。
- `[hub] discovery_port` 允许填 `0`（由系统随机分配端口；仅用于本机多实例并行调试）。

## 28. 0.16.0 的改动（相对 0.15.1）：测试收尾与编译提醒

0.15.1 之后（2026-12-27，0.16.0 发布）测试收尾这一块的接口变化，与第 27 节同一基线。没有新增接口；完整的功能叙述见 [CHANGELOG](CHANGELOG.md) 的 0.16.0 节。

**有变化的接口**

| 接口 | 变化 |
| --- | --- |
| `POST /api/scripts/validate`（终端与主服务端同路径） | 响应新增 `warnings`（字符串数组，编译提醒，**不改变 `valid` 的结论**）：Carvera 测试项里动作类指令后紧跟读状态、中间没有等待动作的位置。每条以节点路径开头（`steps[3].actions[5]：…`，与校验错误同一套写法，可定位），编译没通过时同样返回；没有提醒时为 `[]` |
| `POST` / `PUT /api/scripts`（保存流程） | 流程定义新增可选的流程级字段 `finish_actions`（见下）；编译校验新增 `finish_actions …` 类错误（不是数组 / 超过 20 条 / 交互弹窗动作 / `comm` 不存在 / 动作本身不合法） |
| `POST /api/scripts/import-table`、`POST /api/scripts/export-table`、`GET /api/scripts/{id}/export-table` | 「流程信息」表新增一行「运行收尾动作」（JSON 数组）：导出时原样写出（没写该字段留空，`[]` 写 `[]`）；导入时按 JSON 解析，不是合法 JSON 时按编译错误（`row: null`）报出 |
| `GET /api/test-runs/{run_id}`、报告 | `items[].prints` 可能多出两类记录：`设备落定`（收尾屏障等过设备、或升级 abort / 急停时的结论，`attempt` 为当次尝试序号）与 `运行收尾` / `运行收尾第 N 个动作未成功`（整场运行结束执行的收尾动作及结果，追加在最后一个执行过的测试项上） |
| `POST /api/manual/carvera/execute`、`GET /api/manual/carvera/files` | 只读查询（`ManualCarveraSession.READ_OPS`：`status`、`diagnose`、`config_get`、`version`、`model`、`model_info`、`sn`、`sys_time`、`sys_time_info`、`ftype`、`query_time`、`playing_file`、`list_files`、`wifi_ap_info`、`host_wifi_ap_info`、`ble_scan`、`discover`、`camera_snapshot`、`tfcard_check`）被另一条指令占着设备时等它收尾（最多 30 秒）再执行，不再立即 422；等满仍是 422，文案改为「设备忙：指令（…）仍在执行中，已等待 30 秒放弃本次 <操作>；请等它完成后再读取」。会改设备的指令照旧立即 422「…已拦截本次 <操作> 避免排队堆积…」。文件传输期间只读查询也立即 422，文案「设备正在传输文件，暂不受理 <操作>；等传输结束后再试」 |

**流程与数据**

- 流程定义（v1 步骤式与 v2 控制流）新增流程级可选字段 `finish_actions`：整场运行结束（通过 / 失败 / 终止 / 异常）后、关闭连接之前执行的动作数组。
  - 不写：流程里有 Carvera 测试项时默认执行 `spindle_off`（M5）、`laser_exit`（M322）、`ext_out_off`（M852），通讯项取第一个 Carvera 测试项的（没写就是内置项 `carvera`）；没有 Carvera 测试项则什么都不做。
  - `[]`：运行结束什么都不做。
  - 自定义：每条是普通动作对象（同 `cleanup_actions`），可带 `"comm": "<通讯项名>"` 单独指定通讯项；禁 `confirm` / `input` / `camera_view`，最多 20 条，`"disabled": true` 的跳过。
  - 执行口径：先对本次运行已建立的连接做收尾屏障（等设备把在执行的指令做完，最多 30 秒，等满仍忙发 `abort`；操作员终止 / 调试中止时可升级急停 `0x18`），再逐条执行，每条单独限时 10 秒、单条失败不影响其余；**只走本次运行已经建立的连接**（运行没连上设备的通讯项不临时建连，对应动作记「未下发」）。
- 测试项收尾清理（`cleanup_actions`）之前的收尾屏障：测试项没通过（超时 / 断言失败 / 操作员终止 / 调试中止）时先等设备落定再执行清理动作；只在归零 / 换刀脚本进行中、或上一条指令没回 ok 且状态仍忙时等。
- `warnings` 的判定口径：动作类指令 = Carvera 的 `goto` / `home` / `jog` / `config_and_run` 与开关量操作（`light_*`、`beep_*`、`air_blow_*`、`vacuum_*`、`*_fan_*`、`ext_out_*`、`tool_sensor_power_*`、`wp_change_power_*`、`set_aux_mode`、`set_work_position` 等），以及原始指令里的 `G0`~`G3`（可带 `G90`/`G91`/`G20`/`G21` 前缀）、`G28`、`G92`/`G10`、`M496.x`、`$H`、`M7xx`/`M8xx`（不含 `M89x`）、`M494.x`、`M322`~`M325`；读状态 = `status` / `diagnose` / `config_get` / `read_signals`，以及原始指令 `?` / `diagnose` / `config-get`；等待动作 = `wait_for` / `wait_motion` / `move` / `move_machine` / 换刀对刀探测类（驱动内部等到完成）/ `confirm` / `input` 等人工弹窗，延时 ≥ 0.5 秒只认可开关量、≥ 2 秒都认可。换刀 / 对刀 / `play` 这类驱动内部已等待完成的操作不当作动作类指令。

## 29. 0.18.0 之后的改动（未发布，feat/flow-station-redesign 分支）

流程脚本资产管理（P1）、工站部署页（P2）、终端调试副本（P2+）、身份与策略模板（P3/P4b）、自助更新（P4）、导出中心（P6）、机器文件库（P8）与 TF 卡清单同步动作（P7）的接口变化。功能叙述见 [CHANGELOG](CHANGELOG.md) 的「未发布」节。

**新增接口（主服务端控制台，浏览器会话鉴权）**

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/hub/policy-template` | 读全局策略模板（`{template, revision}`）：Hub 下发的执行策略默认值（SN 正则 / 复测上限 / 防重 / 离线策略 / 并行数），PUT 走同路径 |
| PUT | `/api/hub/policy-template` | `{template}` 保存并推进 revision；校验 SN 正则可编译、复测 0~20、并行 1~32、离线策略枚举；权限同终端管理（terminals） |
| PUT | `/api/hub/devices/{station_code}/identity` | 终端身份指派：`{station_code, name, flow_scope}`（`all`=全量下发 / `station`=仅本工站流程）；要求主工站存在且启用 |
| GET | `/api/exports/types` | 数据导出中心支持的类型键 → 展示文案（report-zip / report-pdf / items / calibration / images / flash / aging） |
| GET | `/api/exports` | 导出任务清单（新→旧，含进行中的进度；文件保留 7 天自动清理） |
| POST | `/api/exports` | `{type, filters}` 创建导出任务（后台生成；filters：date_from/date_to/sn 前缀/status/include_debug/format）；未知类型 422；云端 403；权限挂 reports 功能 |
| GET | `/api/exports/{task_id}` | 任务详情（status: queued/running/done/failed/expired + progress + result） |
| GET | `/api/exports/{task_id}/download` | 下载产物（仅 done 状态有文件，未完成 404） |
| DELETE | `/api/exports/{task_id}` | 删除任务与产物目录 |
| GET | `/api/hub/machine-files` | 机器文件库全部机型清单（`[{model, revision, updated_at, files: [{path, sha256, bytes}]}]`） |
| GET | `/api/hub/machine-files/{model}` | 单个机型库清单；不存在 404 |
| PUT | `/api/hub/machine-files/{model}/file` | 上传单个文件：`?path=<库内相对路径>`，请求体是文件原始字节（与固件上传同形）；超过 512 MB 413 |
| POST | `/api/hub/machine-files/{model}/zip` | 上传 zip 压缩包（请求体原始字节），成员路径逐个清洗后解包进库 |
| DELETE | `/api/hub/machine-files/{model}` | 删除整个机型库 |
| DELETE | `/api/hub/machine-files/{model}/file` | `?path=` 删除单文件并重建清单 |

**新增接口（终端 ↔ 主服务端，设备 token）**

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| POST | `/api/v1/flows/{flow_uid}/draft` | 终端调试副本提交为 Hub 草稿：`{definition, base_revision, saved_by}` 写 `flow_drafts`（不进 changes 流）；base_revision 与当前不符 409（过时） |
| DELETE | `/api/v1/flows/{flow_uid}/draft` | 撤回已提交的调试草稿 |
| GET | `/api/v1/machine-files/manifest` | 全部机型库清单（终端按 sha256 比对只拉缺失/不一致） |
| GET | `/api/v1/machine-files/file` | `?model=&path=` 下载库内一个文件；路径必须在清单内（防借道读任意文件），响应头 `X-Machine-File-Sha256` / `X-Machine-File-Size` |

**新增接口（终端本机，浏览器会话鉴权）**

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/script-copies` | 调试副本列表（摘要，`?flow_uid=` 按流程过滤） |
| POST | `/api/script-copies` | `{flow_uid, name}` 建副本（每流程唯一，重复 409）；Hub 离线 409 |
| GET | `/api/script-copies/{copy_id}` | 副本详情（含 definition_json） |
| PUT | `/api/script-copies/{copy_id}` | 保存副本内容（不动生产脚本） |
| DELETE | `/api/script-copies/{copy_id}` | 放弃副本（已提交的先撤回 Hub 草稿） |
| POST | `/api/script-copies/{copy_id}/submit` | 提交副本为 Hub 草稿（在线才能提交，离线 409） |
| GET | `/api/policy-sources` | 六个工位策略字段的来源标注（`hub` 模板下发 / `local` 本机覆盖），登录即可读 |

**变化的接口**

| 接口 | 变化 |
| --- | --- |
| `POST /api/v1/status`（心跳） | 回包新增 `identity`（工站编号 / 名称 / `flow_scope`）与 `policy_template` / `policy_revision`；终端据此更新本机工站标识与策略默认值（本机覆盖过的字段不受模板影响） |
| `PUT /api/settings`（终端） | 写入时按字段记录来源标记（`policy_source_<key>` = hub/local），`GET /api/settings` 原样返回 |
| `POST /api/scripts/{id}/start` | 负载新增 `copy_id`：调试副本运行（executor 读副本 `script_snapshot_json`，不落生产脚本版本） |
| `GET /api/update/status`、`POST /api/update/check`、`POST /api/update/install` | 权限从「仅管理员」放宽为 `update` 功能键（操作员 / 工程师默认都有；上传包 / 清理残留 / 自动检查开关仍仅管理员） |

**黑盒路由表**

- `blackbox_test/routes_main.json` 172 个接口、`routes_hub.json` 166 个、`routes_cloud.json` 111 个（`blackbox_test/export_routes.py` 重导）。

