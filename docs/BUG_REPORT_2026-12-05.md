# Pilot 生产测试系统：代码审阅与全量测试报告

| 项目 | 内容 |
| --- | --- |
| 审阅日期 | 2026-12-05（Asia/Shanghai） |
| 代码基线 | `HEAD 3c4a676`；工作区源码未修改，仅保留仓库原有的未跟踪 `build/testsystem/*` 产物 |
| 审阅范围 | 后端 16 个 Python 模块（约 8,550 行）、前端 44 个 Vue/TS 文件（约 7,400 行）、15 个测试文件；对照 README 与 `docs/*.md` 的设计语义核对实际行为 |
| 测试环境 | Windows 11（10.0.26300）、Python 3.12.16、uv 0.13.10、FastAPI 0.163.1、Starlette 1.10.0、Pydantic 2.14.3、pytest 9.2.0、Node.js 24.21.0 |
| 自动化测试 | `uv run pytest -q`：**216 passed**，1 条 Starlette/httpx 弃用警告；首跑 44.69 s，最终复跑 65.57 s |
| 前端检查 | `vue-tsc --noEmit` 通过；Vite 生产构建成功（122 modules，JS 537.40 kB / CSS 75.83 kB） |
| 运行验证 | 源码服务、README 指向的 `dist/testsystem.exe`、`dist/testsystem-0.3.0-windows-x64` 目录版均做了启动与接口 smoke test |
| 结论 | 新增/复核 **1 严重、4 高、11 中、11 低**；另有 3 项旧审阅遗留问题仍可复现。没有修改业务源码。 |

> 严重级别：
> **严重（Critical）**：工位/服务不可用，且没有正常的页面恢复路径；
> **高（High）**：数据损坏、静默错误、发布物错版本，或可稳定绕过关键约束；
> **中（Medium）**：特定条件下结果错误、阻塞、功能不可用或安全边界不足；
> **低（Low）**：局部体验、错误码/提示、竞态或健壮性问题。

---

## 1. 执行摘要

本次在 **216 个测试全部通过**的前提下，新发现的问题集中在测试没有覆盖的“生命周期、权限矩阵、交付物和前端竞态”上：

1. **S1**：单步调试在“开始请求未返回时关闭/离开页面”或“暂停中切换页面”时，会在后端遗留一个暂停中的调试运行。该运行不出现在 `/api/test-runs/active`，却占着工位的唯一 RUNNING 索引；工位会一直提示“正在测试”，直到服务重启。
2. **H1**：README 首推的免安装程序 `dist/testsystem.exe` 是旧构建（2026-12-02），缺少“打印变量”和“手动控制显式连接”等新功能，`/api/manual/carvera/connect` 返回 404；同目录下 2026-12-05 14:09 的目录版（已验证）才是包含新功能的构建。
3. **H2**：流程编排页在保存校验/保存请求进行中仍允许切换流程；如果此时打开流程 B，保存请求可能把 A 的 JSON 写进 B，或把 `draftId` 重置回 A，属于静默覆盖数据的竞态。
4. **H3**：启动器只凭 `data/testsystem.pid` 和“镜像名含 python”就结束进程，没有校验该 PID 是否真的监听目标端口。PID 复用或重复启动时会误杀无关 Python 进程，重复启动甚至会结束正在测试的服务。
5. **H4**：SN 与产品型号的绑定不是只写一次：对已合格 SN 用另一产品流程扫码，扫码虽然被拒，`products.product_model` 仍被改写；调试运行也会改写产品绑定和 `last_tested_at`，但不生成报告。
6. **M1**：只分配了“流程编排（scripts）”的工程师可以调用生产扫码/开始接口，生成正式报告并消耗 SN 复测次数；文档写“单步调试仅管理员”，代码实际只检查 `scripts` 功能。
7. **M2**：自动上传 MES 在单线程执行器内同步执行。MES 超时（最长 120 s）会占住工作线程，下一台产品已创建运行但一直 PENDING。
8. **M3**：本地产品/工站在“启用→停用”时前端只发 `{enabled: false}`，后端 Pydantic 把未传的名称补成空字符串，更新路径随即报“名称不能为空”（422）。本地主数据实际无法停用。
9. **M4**：测试项超时只约束“下一个动作开始前”；`receive` 使用动作自身的超时（最大 300 s），`execute` 没有预算。作为最后一个动作时，100 ms 的测试项可以执行 600 ms 后仍判 PASS。
10. **M5**：`receive_length=4` 时只收到 2 字节，`decode_payload` 不会报错，而是按一个 `uint16` 返回 4660；配置的截取长度没有“必须收满”的语义。
11. **M6/M7**：v2 `loop` 缺少 `mode` 时编译通过、运行时 KeyError；零测试项的合法 v2 路径判 FAIL 并消耗复测次数（旧报告 M6 仍未修复）。
12. **M8/M9**：生产台扫码后手工改 SN，开始测试仍使用旧扫码结果；流程编辑器在编辑子流程时切换到另一流程，`currentFlow` 不重置，画布构建抛“路径不存在”。
13. **M10/M11**：无效的协议字符编码可以通过保存校验，运行时抛 `LookupError` 并中断整个运行；同时，本地文件浏览与手动 `upload_file`/`download_file` 的组合让工程师角色可读写整机文件。

问题总览见第 3 节；每项的复现、影响和修复建议见第 4～8 节。

---

## 2. 审阅与测试方法

### 2.1 实际执行的检查

| 检查 | 命令/方式 | 结果 |
| --- | --- | --- |
| 后端全量测试 | `uv run pytest -q` | 216 passed，1 warning；首跑 44.69 s，最终复跑 65.57 s |
| 前端类型检查 | `node node_modules/vue-tsc/bin/vue-tsc.js --noEmit` | 通过（无输出） |
| 前端生产构建 | `node node_modules/vite/bin/vite.js build --outDir <临时目录> --emptyOutDir` | 成功，122 modules |
| 源码服务 smoke | 临时 `TESTSYSTEM_DATA_DIR` + 8123 端口启动 `uv run testsystem` | `/api/health`、`/`、静态资源、登录、`/api/auth/me` 均 200 |
| README 单文件 exe | 临时数据目录 + 8124 端口启动 `dist/testsystem.exe` | 首页 200；旧静态资源可访问；`/api/manual/carvera/connection` 404；前端缺新功能字符串 |
| 目录版 exe | 临时数据目录 + 8125 端口启动 `dist/testsystem-0.3.0-windows-x64/testsystem/testsystem.exe` | 首页 200；连接接口 200；包含新功能字符串 |
| 定向动态复现 | 隔离临时数据库 + TestClient / 小脚本 | 见第 4～8 节各项证据 |

> 所有定向复现均使用临时目录和临时 SQLite 数据库，未写入仓库 `data/`；临时探针文件已删除。

### 2.2 覆盖范围

- 后端：`app.py`、`auth.py`、`database.py`、`executor.py`、`control_flow.py`、`compiler.py`、`control_compiler.py`、`protocols.py`、`carvera.py`、`data_codec.py`、`flasher.py`、`mes.py`、`mes_master.py`、`protocol_definitions.py`、`utils.py`、`__init__.py`。
- 前端：生产台、流程编排/画布/检查器/动作字段、报告页/报告弹窗、协议页、手动控制页、MES 页、固件页、账号页、路由、session/data/modals/toast、API 封装。
- 文档：README、`USER_MANUAL.md`、`PROJECT_GUIDE.md`、`CONTROL_FLOW.md`、`FIRMWARE_FLASH.md`、上一版 `CODE_REVIEW.md`。

---

## 3. 问题总览

| 编号 | 级别 | 模块 | 问题 | 状态 |
| --- | --- | --- | --- | --- |
| S1 | 严重 | 调试生命周期 | 关闭/离开页面会遗留暂停中的调试运行，重启前持续占用工位 | 新发现 |
| H1 | 高 | 交付物 | README 指向的 `dist/testsystem.exe` 是旧构建，缺新 API/前端 | 新发现 |
| H2 | 高 | 流程编排 | 保存期间切换流程会静默写错目标流程 | 新发现 |
| H3 | 高 | 启动器 | PID 文件不校验监听端口，可能误杀无关/活跃 Python 进程 | 新发现 |
| H4 | 高 | SN 追溯 | 被拒扫码与调试运行会改写 SN 产品绑定/last_tested_at | 新发现（旧 L13 相关） |
| M1 | 中 | 权限 | 仅有 scripts 的用户可启动正式生产测试；调试未按文档限制为管理员 | 新发现 |
| M2 | 中 | 执行器/MES | 自动上传 MES 同步占用单工作线程，阻塞下一台 | 新发现 |
| M3 | 中 | 主数据 | 本地产品/工站无法启用/停用（422 名称不能为空） | 新发现 |
| M4 | 中 | 执行器 | `receive`/`execute` 可超出测试项 timeout，尾部动作仍 PASS | 新发现 |
| M5 | 中 | 数据编解码 | `receive_length` 未收满时静默解析出错误数值 | 新发现 |
| M6 | 中 | 控制流 | v2 `loop` 缺少 `mode` 编译通过、运行时 KeyError | 新发现 |
| M7 | 中 | 控制流/报告 | 零测试项 v2 路径判 FAIL 并消耗复测次数 | 旧 M6 仍存在 |
| M8 | 中 | 生产台 | 扫码后改 SN 仍测试旧 SN；运行结束后开始按钮仍可用 | 新发现 |
| M9 | 中 | 流程编辑器 | 编辑子流程后切换流程，画布构建抛“路径不存在” | 新发现 |
| M10 | 中 | 协议配置 | 无效 `encoding` 未校验，运行期 LookupError 中断运行 | 新发现 |
| M11 | 中 | 安全/文件 | `local-files` + 手动文件操作可读写整机文件 | 旧 M15 仍存在 |
| L1 | 低 | 设置 | “默认操作员”配置对正式运行完全无效 | 新发现 |
| L2 | 低 | 生产台 | 运行中“清空/下一台”只清 UI，不停止运行 | 新发现 |
| L3 | 低 | 报告弹窗 | MES 上传响应迟到时可能显示旧报告 | 新发现 |
| L4 | 低 | 报告列表 | 快速筛选时旧查询响应覆盖新结果 | 新发现 |
| L5 | 低 | 通讯配置 | 切换协议丢弃未保存表单编辑，无提示 | 新发现 |
| L6 | 低 | 本地文件选择器 | 盘符下一级目录的“上级目录”跳到盘符列表而不是盘符根 | 新发现 |
| L7 | 低 | 固件仓 | 清单数组元素不是对象时接口/查询 500 | 新发现 |
| L8 | 低 | 控制流编译 | condition 内可覆盖 `type`，绕过断言字段校验 | 新发现 |
| L9 | 低 | 断言 | 超大数值比较抛 OverflowError，中断整个运行 | 新发现 |
| L10 | 低 | 手动控制 | 设备拒绝（File not found 等）被 API/UI 当作成功 | 新发现 |
| L11 | 低 | 固件上传 | async 端点内同步哈希/复制，阻塞事件循环 | 新发现 |
| R1 | 遗留 | 协议 | TCP `receive` 单次 `recv`，半包/截断（旧 M5） | 未修复 |
| R2 | 遗留 | 仪表盘 | “今日”按 UTC 日期统计（旧 L5） | 未修复 |
| R3 | 遗留 | 烧录 | J-Link `verify=true` 未实际校验但返回 `ok=true`（旧 H3） | 未修复 |

---

## 4. 严重问题

### S1. 关闭/离开调试弹窗会遗留暂停中的调试运行，工位持续占用（重启前无法恢复）

**位置**

- 前端：[DebugModal.vue](../src/testsystem/frontend/src/components/DebugModal.vue#L96-L163)、[ScriptsPage.vue](../src/testsystem/frontend/src/pages/ScriptsPage.vue#L459)
- 后端：[app.py](../src/testsystem/app.py#L1258-L1264)（`/api/test-runs/active` 排除 debug）、[database.py](../src/testsystem/database.py#L128-L130)（工位 RUNNING 唯一索引）

**现象与复现**

1. 打开已保存的 v1 流程，点击“单步调试”，输入 SN，点击“开始调试”。
2. 在“开始调试”的 POST 返回前立刻关闭弹窗（或直接切换到其他导航页），或等运行暂停后直接离开流程编排页。
3. 后端调试运行已经创建并在第一个测试项前暂停，但页面不再持有运行 ID，也不会再发 `stop`。
4. 重新扫码时，生产台提示“工位正在测试 …”，开始测试返回 409；`GET /api/test-runs/active` 返回 `null`，页面无法恢复或中止它。

动态证据（隔离数据库）：

```text
debug start 201
debug run: RUNNING paused=True paused_at=sn_binding
active endpoint: None
normal scan: False 工位正在测试 DBG-ORPHAN-1，请等待完成
normal start: 409 {"detail": "当前工位有测试正在执行"}
debug stop (只有知道 run_id 才能调用): 200
```

**根因**

- `DebugModal.start()`（第 96～112 行）发起 POST 后没有“提交中”锁；`sessionSeq` 只决定响应是否写回页面，不负责取消后端运行。
- `close()`（第 151～161 行）只有在 `run.value && active.value && status === RUNNING` 时才发 `stop`；请求尚未返回时 `run` 还是 `null`，直接跳过。
- 组件卸载只调用 `onUnmounted(stopPolling)`（第 163 行），不会停止后端调试会话；`ScriptsPage` 卸载时也没有兜底。
- 后端 `/api/test-runs/active` 明确排除 debug 运行（第 1261～1262 行），而工位唯一索引同样约束 debug 运行（`idx_active_station`），导致“看不见但占着工位”。

**影响**

- 单工位在本次服务进程内无法继续生产，只能重启服务（重启会把运行标记为 FAIL）或通过已知 run_id 手工调用调试接口。
- 操作员会看到“工位忙”，但无法在 UI 中定位是调试运行，排障成本高。
- 双击“开始调试”也会造成同类竞态：第一次成功的响应可能因第二次点击递增 `sessionSeq` 而被丢弃。

**修复建议**

1. `DebugModal` 增加 `starting` 锁；请求返回后如果组件已关闭/路由已卸载，立即调用 `stop`（对新建的 run_id）。
2. `onUnmounted` 和 `close()` 统一走一个 `abortSession()`：只要有 `run` 或“提交中”标记，都先发 `stop`，再清状态。
3. 后端把调试运行纳入“活动运行/可中止运行”查询，或增加管理员 `GET /api/test-runs?include_debug=1` / `abort` 接口；同时给暂停会话加超时（如 10 分钟自动 FAIL）。
4. 考虑调试运行不占用正式工位 RUNNING 唯一索引（用独立调试工位或 `debug` 字段参与索引条件），从根上避免阻塞生产。
5. 回归测试：启动调试后立即关闭、启动后立即切页、暂停后切页，断言运行最终为 FAIL/已中止且工位可再次启动。

---

## 5. 高优先级问题

### H1. README 指向的 `dist/testsystem.exe` 是旧构建，缺少新功能和新 API

**位置**

- [README.md](../README.md#L20-L24)：方式一直接运行 `dist/testsystem.exe`
- `dist/testsystem.exe`（2026-12-02 10:32:55，19,295,728 字节）
- 对照：`dist/testsystem-0.3.0-windows-x64/testsystem/testsystem.exe`（2026-12-05 14:09:32）

**现象与证据**

- 启动 `dist/testsystem.exe` 后，首页引用的资源是：

```text
/static/assets/index-COHScrIW.js
/static/assets/index-BwqNVBvE.css
```

- 该 JS 中 **不存在** “打印变量”“设备连接”“no-access” 等字符串；`/api/manual/carvera/connection`、`POST /api/manual/carvera/connect` 均返回 404。
- 同一天 14:09 构建的目录版 exe：连接接口 200，JS 中存在上述字符串，说明新构建是好的，只是 **README 指向的单文件 exe 没重建**。
- `dist/` 被 `.gitignore` 忽略，单文件 exe 的更新时间停留在 12-02，早于 12-04 的 `fde0b7f`（手动控制显式连接）和 `f9a15cb`（打印变量）。

**影响**

- 用户按 README 的“免安装”步骤运行时，得到的是旧版本：没有手动控制连接/断开、没有打印变量、没有无权限提示页等；看起来像“功能缺失/后端接口 404”，实际是发布物错版本。
- 旧 exe 的数据库 schema 与新源码也可能不一致，混用同一个 `data/testsystem.db` 时增加不可预期风险。

**修复建议**

1. 用当前 HEAD 重新构建单文件 exe（或把 README 改指向 `dist/testsystem-0.3.0-windows-x64/testsystem/testsystem.exe` / zip）。
2. 发布前增加冒烟脚本：启动 exe，断言 `/api/health`、`/api/manual/carvera/connection`、首页引用的 JS/CSS 均 200，并检查前端包含最新功能标记。
3. 在 exe 中写入构建版本/提交号，页面或 `/api/health` 返回，避免“旧构建当新版本”。
4. 若保留单文件与目录版两种产物，构建脚本应同时刷新并校验，不能只更新其中一种。

---

### H2. 流程编排保存期间切换流程，会把 A 的 JSON 写进 B（或把 B 的草稿写进 A）

**位置**

- [ScriptsPage.vue](../src/testsystem/frontend/src/pages/ScriptsPage.vue#L121-L132)（`openScript`）
- [ScriptsPage.vue](../src/testsystem/frontend/src/pages/ScriptsPage.vue#L241-L270)（`saveScript`）

**现象与根因**

`saveScript()` 先取 `submitted = JSON.stringify(draft.value)`，随后 `await validateScript(false)`，再读取 `draftId.value` 决定 PUT 目标，最后 `await api(...)`。整个过程：

- `saving` 只禁用保存按钮，左侧流程库、名称输入和模式切换仍可操作；
- `openScript()` 只用 `confirmDiscard()` 询问是否丢失未保存更改，不检查 `saving`；
- 切换流程后 `draftId`/`draft` 已经变成 B，但 `submitted` 仍是 A。

两条数据损坏路径：

1. **在 validate 期间切换**：validate 返回后 `draftId` 已是 B，`api PUT /api/scripts/B` 的 body 是 A 的 `submitted` → **A 覆盖 B**。
2. **在 save 请求期间切换**：请求已发往 A；响应返回后第 252 行 `draftId.value = saved.id` 把当前指向 B 的 `draftId` 改回 A；页面草稿仍是 B，下一次保存会把 B 写进 A。
3. `validateScript` 自身也没有请求序号，旧校验结果会显示在当前草稿上，进一步误导用户。

**影响**

- 静默覆盖另一个产品/工站的流程定义，版本号 +1，历史报告仍保留旧快照，但当前生产会执行错误逻辑。
- 由于 toast 仍提示“已保存”，用户很难发现目标被改错。

**修复建议**

1. 保存开始时捕获 `targetId = draftId.value` 和 `targetDraft = clone(draft.value)`，整个流程只操作这两个局部值；响应只更新与 `targetId` 匹配的草稿。
2. 保存/校验期间禁用流程库切换（至少 `pointer-events` + 逻辑保护），或切换前强制 await 当前保存。
3. 给 validate/save 增加请求令牌，响应返回时校验 `targetId`/草稿签名。
4. 回归测试：模拟慢 validate、慢 save，期间打开流程 B，断言 B 的定义不被 A 覆盖、`draftId` 不被重置。

---

### H3. 启动器按 PID 文件误杀无关 Python 进程，重复启动还会结束正在测试的服务

**位置**

- [__init__.py](../src/testsystem/__init__.py#L177-L207)（`_release_stale_server`）
- [__init__.py](../src/testsystem/__init__.py#L185-L199)（PID 候选人循环）
- `_read_pid_file`、`_pid_alive`、`_process_image`（同文件 36～131 行）

**机制**

```text
candidates = [PID 文件里的 PID] + [监听端口的 PID]
for pid in candidates:
    if pid == 当前进程 or not 存活: continue
    image = 进程镜像路径
    if "python" not in image.lower(): continue
    结束该进程
```

代码没有校验“PID 文件里的进程是否真的在监听目标端口”，也没有区分“活跃服务”和“上次崩溃残留”：

- PID 文件指向的 Python 进程只是因为 PID 复用而“活着”时，会被误杀；
- 用户重复启动 exe 时，PID 文件正是当前活跃服务的 PID，第二个进程会把第一个（可能正在测试）直接结束；
- 结束误杀进程后端口仍被其他程序占用，启动器才报“无法确认”，但无辜进程已经被杀。

**动态证据**

用一个临时 PID 文件写入一个“只 sleep 的 Python 子进程”PID，同时由父进程占用 45679 端口，再调用 `_release_stale_server`：

```text
pid file = 12336 alive before: True
检测到上次异常退出的服务进程仍占用端口 45679（PID 12336），正在结束该进程…
SystemExit: 错误：端口 45679 已被其他程序占用，且无法确认为本系统的残留进程，未自动结束。
decoy alive after: False returncode: 15
```

该子进程并不是端口监听者，仍被 SIGTERM 结束。

**影响**

- 可能杀掉用户机器上其他 Python 服务/脚本；
- 产线重复双击 exe 会中断正在执行的测试，运行被标记为中断 FAIL，报告不完整；
- 误杀后仍无法启动，错误提示与真实原因不符。

**修复建议**

1. PID 文件只作为候选，必须满足“该 PID 出现在 `_listening_pids(port)` 中”才允许结束；否则只提示，不杀。
2. 校验进程命令行/可执行路径是否来自本系统（如包含 `testsystem`），而不只是镜像名含 python。
3. 区分“活跃实例”和“残留实例”：PID 文件写入启动时间/随机令牌，进程启动后仍能校验；或者先尝试通过 HTTP `/api/health` 探活，活跃实例直接拒绝启动而不是杀掉。
4. 增加单测：PID 复用、端口被其他进程占用、重复启动三种场景。

---

### H4. 被拒扫码与调试运行会改写 SN-产品绑定与 `last_tested_at`

**位置**

- [app.py](../src/testsystem/app.py#L1117-L1121)（扫码时无条件 upsert `products.product_model`）
- [app.py](../src/testsystem/app.py#L1122-L1155)（之后才判断已 PASS/复测超限）
- [app.py](../src/testsystem/app.py#L1218-L1225)（开始测试更新产品型号）
- [executor.py](../src/testsystem/executor.py#L688-L697)（调试收尾更新 `last_tested_at`）

**现象与证据**

1. 先用 MODEL-A 的流程测试 `SNBIND-1` 并 PASS。
2. 再用 MODEL-B 的流程扫同一个 SN：返回 `can_start=false`、消息“该 SN 已测试合格，禁止重复测试”。
3. 但数据库中的绑定已经变成 MODEL-B：

```text
run1 PASS
rescan False 该 SN 已测试合格，禁止重复测试 model in result: MODEL-B
stored binding: MODEL-B
```

调试路径同样会改写，而且不生成报告：

```text
after debug: {'product_model': 'MODEL-B', 'last_tested_at': '2026-12-05T08:51:03.740Z'}
```

**影响**

- `products` 表与历史报告/运行记录的产品型号不一致，破坏 SN 追溯和后续 MES 主数据关联；
- 被拒绝的操作仍产生副作用，违反“预检失败不应改变状态”的直觉；
- 调试运行污染生产追溯字段（`last_tested_at`），让“最近测试时间”失真。

**修复建议**

1. 扫码先做全部限制判断，只有在允许开始测试时才 upsert；已存在的 SN 不应因扫码被改绑。若产品不同，应拒绝并提示已绑定型号。
2. 调试运行跳过 `products` 的 product_model/last_tested_at 更新，或写独立的 debug 表/字段。
3. 给 `products.product_model` 增加“首次绑定后不可变”的语义；确实需要改绑时走管理员显式接口并留审计。
4. 回归测试：PASS 后换产品扫码、FAIL 后换产品扫码、调试运行前后绑定不变。

---

## 6. 中优先级问题

### M1. 仅有 `scripts` 功能的用户可启动正式生产测试；调试未按文档限制为管理员

**位置**

- [app.py](../src/testsystem/app.py#L94-L95)：`/api/test-runs` 需要 `production` 或 `scripts`
- [app.py](../src/testsystem/app.py#L1176-L1179)：debug 分支只检查 `scripts`
- 文档：[USER_MANUAL.md](USER_MANUAL.md#L95) 写“单步调试仅管理员”；[PROJECT_GUIDE.md](PROJECT_GUIDE.md#L1180) 写“仅管理员”

**现象与证据**

创建一个 engineer 账号，只分配 `features: ["scripts"]`，登录后：

```text
login ['scripts']
scripts list 200
scan 200
start normal run 201 {"status": "RUNNING", ...}
run PASS flowonly report_b54...
```

`start_test` 没有检查 `debug` 以外的生产权限；中间件按路径放行后，正式运行直接成功。另测 engineer（production + scripts）启动 debug 也返回 201，而文档要求管理员。

**影响**

- 管理员只给“流程编排”权限时，用户仍能消耗 SN、生成正式报告、占用工位，权限矩阵形同虚设；
- 调试运行绕过 PASS/复测限制，若非管理员可启动，会扩大越权面；
- 文档与实际权限不一致，审计时难以解释。

**修复建议**

1. 在 `start_test` 内区分：`payload.debug is None` 时要求 `production` 功能；debug 时要求 `scripts`（如果确定仅管理员，则要求 `role == "admin"`）。
2. 中间件规则不能区分 body，端点级补校验；或拆分 `/api/test-runs` 与 `/api/test-runs/debug`。
3. 增加权限矩阵测试：operator、engineer（production only / scripts only）、admin 分别调用 scan/start/debug。

---

### M2. 自动上传 MES 同步占用单工作线程，阻塞下一台测试

**位置**

- [executor.py](../src/testsystem/executor.py#L176-L181)：`ThreadPoolExecutor(max_workers=1)`
- [executor.py](../src/testsystem/executor.py#L520-L529)：`_finalize()` 后同步 `MESUploader(self.db).upload(report_id)`

**现象与证据**

用 3 秒延时的本地 MES 桩、打开 `auto_upload`，第一台通过后立刻开始第二台：

```text
first run finished, report report_...
after 1.0s second run status RUNNING items [('PENDING', None), ('PENDING', None)] elapsed 1.09
second run finished after 3.31 s status PASS
```

第二台的运行已创建，但执行器线程还在等 MES；`MESUploader` 的 HTTP 超时最长可配到 120 秒。

**影响**

- 产线在“上一台报告上传”期间无法开始下一台的测试项，节拍被 MES 网络质量直接拖慢；
- MES 不可达时，操作员看到新运行一直 PENDING，容易误判为设备/系统故障；
- 与代码注释“自动上传失败不阻塞测试流程”的预期不符（报告状态确实保留，但线程被阻塞）。

**修复建议**

1. 把 MES 上传从执行器工作线程剥离：独立 `ThreadPoolExecutor`/队列/后台任务，报告先置 PENDING，上传完成后更新 SUCCESS/FAILED。
2. 或在 `_run_safely` 中只投递上传任务，不等待；对上传并发做限流（如 1 个上传线程）。
3. 保留自动上传开关，但 UI 明确“报告已生成，MES 后台上传中”。
4. 回归测试：慢 MES 桩下连续两台的开始时间差应接近第二台测试耗时，而不是 MES 超时。

---

### M3. 本地产品/工站的“启用/停用”必然 422，主数据无法停用

**位置**

- 前端：[MesPage.vue](../src/testsystem/frontend/src/pages/MesPage.vue#L217-L225)（`toggleMasterItem` 只发 `{ enabled: !item.enabled }`）
- 请求体：[app.py](../src/testsystem/app.py#L191-L198)（`MasterItemPayload` 所有字段默认空串）
- 更新：[mes_master.py](../src/testsystem/mes_master.py#L293-L324)，关键在 310 行 `data.get(field, current[field])`

**现象与证据**

```text
create 201 {'code': 'LOCAL-1', 'name': '本地产品', ...}
toggle local product 422 {"detail":"名称不能为空"}
toggle local station 422 {"detail":"名称不能为空"}
```

MES 同步行因为走“仅 enabled”分支不受影响；本地行会进入完整字段更新，未传的 `name` 被 Pydantic 补成 `""`，`data.get("name", current["name"])` 取到空串，随后 `if not values[0]` 抛错。

**影响**

- 本地添加的产品/工站无法停用，与页面按钮和文档“本地行可增删改/启停”不符；
- 停用产品/工站是执行台候选、流程绑定校验的重要治理手段，功能缺失会导致主数据只能删除不能停用；
- 相同问题影响任何“部分字段更新”的 API 调用。

**修复建议**

1. 后端用 `payload.model_fields_set`（Pydantic v2）或独立 `EnabledPayload` 区分“未传”与“传空”，未传字段沿用当前值。
2. 前端停用/启用发送完整行或专用 `PUT /api/mes/products/{code}/enabled`。
3. 增加本地行 toggle 的 API 测试（products/stations）。

---

### M4. `receive`/`execute` 不受测试项 timeout 约束，最后动作仍可 PASS

**位置**

- [executor.py](../src/testsystem/executor.py#L384-L393)：只在动作开始前检查剩余时间
- [executor.py](../src/testsystem/executor.py#L440-L449)：`receive` 用动作自身 `timeout_ms`，`execute` 没有 budget
- [executor.py](../src/testsystem/executor.py#L450-L463)：断言/后续动作才会再检查

**现象与证据**

用一个 `receive` 睡 600 ms、`execute` 睡 600 ms 的桩协议，测试项 `timeout_ms=100`：

```text
receive PASSED in 610 ms OK
execute PASSED in 593 ms OK
```

如果后面还有断言，下一个动作开始时会因剩余时间 ≤0 而失败；但当慢动作是最后一个动作时，测试项仍返回 PASS，耗时 600 ms 而配置上限是 100 ms。

**影响**

- 测试项超时语义不可靠，长阻塞的驱动/设备操作可以把单台产品的节拍拖长；
- 报告中的 PASS 不能证明在规定的 timeout 内完成；
- 与 `sleep`/`flash` 已修复的“剩余预算”逻辑不一致（旧 M10 修复漏掉了 receive/execute）。

**修复建议**

1. `receive` 的 timeout 取 `min(动作 timeout, 剩余 ms)`，并在返回后再次检查是否超时。
2. `execute` 通过协议接口接收预算/截止时间；对 Carvera 等支持 timeout 的驱动传 `min(params.timeout_ms, remaining)`。
3. 对不可中断的驱动，至少在动作返回后检查 `elapsed > step.timeout_ms` 并判失败；长期最好支持 deadline/取消。
4. 增加三种动作（sleep/receive/execute）作为最后动作的回归测试。

---

### M5. `receive_length` 未收满时静默解析出错误值

**位置**

- [data_codec.py](../src/testsystem/data_codec.py#L139-L148)

**现象与证据**

配置 `receive_format=decimal`、`receive_type=uint16`、`receive_length=4`：

```text
b'\x124Vx' -> [4660, 22136]   # 4 字节，正确
b'\x124'    -> 4660            # 只收到 2 字节，却按一个 uint16 返回
```

代码只检查 `len(payload) % item_size`，没有检查“配置了 length 就必须收满 length”。2 字节正好能被 2 字节类型整除，于是静默截断成一个值。

**影响**

- 设备半包、串口/TCP 分片或响应被截断时，断言可能拿到“看起来合法”的错误数值，产生假 PASS/假 FAIL；
- 与 `receive_offset`/`receive_length` 的设计语义（跳过帧头、解析固定字节数）不符。

**修复建议**

```python
if length and len(payload) != length:
    raise DataCodecError(
        f"响应数据不足：期望 {length} 字节，实际 {len(payload)} 字节"
    )
```

并补充“短包/半包/多包”测试。若希望容忍分片，应在协议层循环读到 length 或超时，而不是让解码器静默接受。

---

### M6. v2 `loop` 缺少 `mode` 时编译通过、运行时 KeyError，生成零项 FAIL 报告

**位置**

- [control_compiler.py](../src/testsystem/control_compiler.py#L131-L146)：`_sequence` 读取 `mode = node.get("mode", "count")`，但没有 `node.setdefault("mode", "count")`
- [control_flow.py](../src/testsystem/control_flow.py#L354)：`node["mode"]` 直接取值

**现象与证据**

构造一个只有 `type/id/name/count/steps` 的 loop 节点，编译成功（返回的 loop 中没有 `mode`）；通过 API 启动后：

```text
status FAIL error 'mode'
items []
controls [('loop', 'RUNNING', {})]
```

`_run_safely` 把 KeyError 当作执行异常，运行失败；控制事件停在 RUNNING，报告为空测试项 FAIL。

**影响**

- 合法的“默认 count”写法在运行期变成系统错误，而不是可读的校验错误；
- 产生一份零测试项 FAIL 报告，并与 M7 叠加消耗复测次数；
- 控制事件 RUNNING 使报告看起来像中断。

**修复建议**

1. 编译期 `node.setdefault("mode", "count")`，或在 `_execute_loop` 用 `node.get("mode", "count")`。
2. 无论是否默认，都在编译期拒绝未知/缺失 `mode` 的歧义写法，并给出字段路径错误。
3. 回归测试：缺省 mode、`mode=count`、`mode=while`、未知 mode。

---

### M7. 零测试项的合法 v2 路径判 FAIL 并消耗复测次数（旧 M6）

**位置**

- [executor.py](../src/testsystem/executor.py#L673-L675)：`status = "PASS" if failed == 0 and items and not run["error"] else "FAIL"`
- [control_compiler.py](../src/testsystem/control_compiler.py#L277-L282)：只要求“某个地方存在 test 节点”，不要求主流程可达

**现象与证据**

一个 condition 为假、唯一 test 在 then 里的流程：

```text
scan 1 True 1 4 SN 校验通过，可以开始测试
run FAIL items 0 report RPT-...
scan 2 True 2 4 该 SN 上次测试失败，允许复测（第 2/4 次）
run FAIL items 0 report RPT-...
```

**影响**

- 合法的“按条件跳过全部测试”路径会生成失败报告，并消耗复测额度；
- 达到上限后该 SN 无法再测，且用户无法区分“测试失败”和“什么都没执行”；
- 与旧审阅 M6 完全一致，说明该语义问题仍未处理。

**修复建议**

1. 区分独立结果（如 `SKIPPED`/`NOT_RUN`），或在零测试项时不生成正式报告、不消耗复测；
2. 若产品要求“零测试项必须失败”，至少在报告中明确 `summary.total=0` 和原因，并允许管理员清除该运行；
3. 编译器可要求主流程“可达至少一个 test”，减少纯条件跳过的歧义；同时保留合法的跳过语义。

---

### M8. 生产台扫码后改 SN 仍测试旧 SN；运行结束后开始按钮仍可用

**位置**

- [ProductionPage.vue](../src/testsystem/frontend/src/pages/ProductionPage.vue#L214-L235)（扫码结果写入 `scan`）
- [ProductionPage.vue](../src/testsystem/frontend/src/pages/ProductionPage.vue#L238-L258)（开始测试使用 `scan.value.sn`）
- [ProductionPage.vue](../src/testsystem/frontend/src/pages/ProductionPage.vue#L491-L493)（按钮禁用条件）

**现象与根因**

- 扫码 A 成功，`scan.value = {sn: "A", can_start: true}`；输入框仍可编辑。
- 操作员把输入框改成 B（未点“绑定 SN”），`scan` 仍是 A；点“开始测试”时 body 使用 `scan.value.sn`，实际测试 A。
- 测试完成后 `run.value.status` 已 PASS/FAIL，但 `scan.value.can_start` 仍是扫码时的 true；`running=false`、`starting=false`，按钮重新可用。点击会再次 POST，PASS 时后端 409，FAIL 时可能直接复测。

**影响**

- 操作员看到 SN B，系统却测试并绑定 A，报告与实物不一致，属于产线追溯风险；
- 完成一台后按钮仍可点，产生误导性 409 或未经重新扫码的复测。

**修复建议**

1. 监听 SN 输入变化，一旦 `sn.value !== scan.value.sn` 就清空 `scan` 并提示重新绑定；或开始测试直接使用 `sn.value` 并重新校验。
2. 运行结束、复位/切换产品/工站/流程时清空 `scan`；按钮增加 `!run` 或要求重新扫码。
3. 回归测试：扫码 A→改输入 B→开始；PASS 后点击开始；FAIL 后点击开始。

---

### M9. 编辑子流程后切换流程，画布 `buildGraph` 抛“路径不存在”

**位置**

- [FlowEditor.vue](../src/testsystem/frontend/src/flow/FlowEditor.vue#L40)：`currentFlow = ref("main")`
- [FlowEditor.vue](../src/testsystem/frontend/src/flow/FlowEditor.vue#L49)：`layout = computed(() => buildGraph(normalized.value, currentFlow.value))`
- [graph.ts](../src/testsystem/frontend/src/flow/graph.ts#L78)：`getAt(definition, currentStepsPath(currentFlow))`
- [ScriptsPage.vue](../src/testsystem/frontend/src/pages/ScriptsPage.vue#L121-L132)：`openScript` 只替换 `draft`，不通知 FlowEditor 重置 `currentFlow`

**现象与动态证据**

1. 打开流程 A，在画布左侧选择子流程 `sub1`（`currentFlow=sub1`）。
2. 从流程库打开流程 B（B 没有 `sub1`）。FlowEditor 未卸载（`v-show`，[ScriptsPage.vue](../src/testsystem/frontend/src/pages/ScriptsPage.vue#L443)），`currentFlow` 仍是 `sub1`。
3. `layout` 重新计算，`buildGraph(B, "sub1")` 调用 `getAt` 取 `subflows.sub1.steps`，抛错。

用 Vite SSR 直接调用 `buildGraph` 验证：

```text
buildGraph threw: 路径不存在：subflows.sub1.steps
valid subflow nodes: 0
```

同类触发：在子流程编辑状态下点击“新建流程”、JSON 中删除当前子流程、应用不含该子流程的 JSON。

**影响**

- 画布计算/渲染报错，节点库点击 `addNode` 也会再次抛错；页面可能显示旧画布或空白，用户误以为切换成功；
- 错误只出现在浏览器控制台，产线操作员无法理解。

**修复建议**

1. `FlowEditor` 监听 `props.definition`（或由父页面传入 `draftId`）：如果 `currentFlow !== "main"` 且 `subflows[currentFlow]` 不存在，立即重置为 `"main"` 并清空选中路径。
2. `buildGraph` 对无效 currentFlow 做兜底（返回空图或回退 main），不要抛给渲染层。
3. `addNode` 同样校验当前流程；切换/新建/应用 JSON 后统一 `resetEditorState()`。
4. 回归测试（可用 Vitest + @vue/test-utils）：编辑子流程→切换流程/新建/应用 JSON，断言不抛错。

---

### M10. 无效字符编码通过配置校验，运行时 LookupError 中断整个运行

**位置**

- [data_codec.py](../src/testsystem/data_codec.py#L82)（下发编码）、[data_codec.py](../src/testsystem/data_codec.py#L122)（响应解码）
- [data_codec.py](../src/testsystem/data_codec.py#L184-L206)（`validate_codec_config` 未校验 `encoding`）
- [executor.py](../src/testsystem/executor.py#L599)（只捕获 `StepFailure/ProtocolError/OSError/ValueError`）

**现象与证据**

```text
validation passed for invalid charset
decode raised LookupError unknown encoding: not-a-real-codec
encode raised LookupError unknown encoding: not-a-real-codec
```

`config.encoding = "not-a-real-codec"` 能保存；任一文本收发在 `str.encode`/`bytes.decode` 抛 `LookupError`。它不是 `ValueError`，也不在 `_execute_run` 的捕获列表，`_run_safely` 会把整个运行升级为系统错误，后续测试项全部 FAIL，而不是单个测试项失败/重试。

**影响**

- 一个可保存的配置错误导致运行时整条流程中断；
- 操作员看到的是笼统执行异常，难以定位到编码字段；
- 与项目“保存前预检、错误可读”的设计目标不一致。

**修复建议**

1. 在 `validate_codec_config` 用 `codecs.lookup(str(config.get("encoding", "utf-8")))`，失败抛 `DataCodecError("字符编码不支持")`。
2. `encode_payload`/`decode_payload` 捕获 `LookupError` 并包装为 `DataCodecError`。
3. `_execute_run` 的异常列表加入 `LookupError`（或把 `DataCodecError` 统一为 StepFailure）。
4. 补充保存配置与运行两个层面的测试。

---

### M11. `local-files` 与手动文件操作组合可读写整机文件（旧 M15）

**位置**

- [app.py](../src/testsystem/app.py#L102)：`/api/local-files` 放行 `manual/scripts/firmware/protocols`
- [app.py](../src/testsystem/app.py#L815-L854)：浏览工作站文件系统
- [app.py](../src/testsystem/app.py#L758-L772)：手动执行任意 Carvera 操作
- [protocols.py](../src/testsystem/protocols.py#L1287-L1290)、[protocols.py](../src/testsystem/protocols.py#L1525-L1536)：`download_file`/`upload_file` 接受任意 `local_path`

**现象与证据**

用一个默认工程师账号（未单独分配功能，按角色默认带 `manual` 等）连接内置仿真，读取临时目录中的文件并回写：

```text
local-files 200
connect 200
upload 200 True {'path': '/sd/gcodes/secret.txt', 'local_path': 'C:\\...\\secret.txt', ...}
download 200 True {'path': '/sd/gcodes/secret.txt', 'local_path': 'C:\\...\\out.bin', ...}
out.bin content = TOP-SECRET
```

- 默认工程师角色拥有 `manual/scripts/protocols/firmware`，可以浏览任意目录（名称、路径、大小）。
- 手动控制 API 不限制操作类型：工程师可调用 `download_file` 把设备文件写到任意本地路径，或调用 `upload_file` 读取任意本地文件并发送到设备/WiFi。
- 文档把该节描述为“仅管理员”，但实际按功能键放行，和实现不一致。
- 服务以当前 Windows 用户权限运行，读到 `data/testsystem.db`、配置、用户文件等均可外带；写到启动项/配置目录可持久化。

**修复建议**

1. 将 `/api/local-files` 与手动文件操作统一为管理员，或只允许白名单目录（`data/firmware`、上传暂存目录）。
2. `upload_file`/`download_file` 的本地路径做 `resolve()` 后的根目录约束，拒绝绝对路径/`..` 穿越。
3. 手动执行端点增加操作白名单（按角色），不要直接透传任意 `operation`。
4. 同步修正文档中的“仅管理员”描述。

---

## 7. 低优先级问题

| 编号 | 位置 | 现象/影响 | 建议 |
| --- | --- | --- | --- |
| L1 | [app.py](../src/testsystem/app.py#L951-L966)、[app.py](../src/testsystem/app.py#L1173)、[PROJECT_GUIDE.md](PROJECT_GUIDE.md#L305-L307) | UI/文档有“默认操作员”，但正式运行始终用登录用户名；设置只在 MES 预览里用到。实测配置 `OP-CONFIGURED` 后运行 `operator=admin`。 | 删除该设置并改文案，或明确它只用于 MES 预览/无人登录场景。 |
| L2 | [ProductionPage.vue](../src/testsystem/frontend/src/pages/ProductionPage.vue#L204-L211)、[ProductionPage.vue](../src/testsystem/frontend/src/pages/ProductionPage.vue#L494) | 运行中“清空/下一台”只 `stopPolling` 并清空 UI，后端运行继续占用工位；下一台扫码会提示工位忙。 | 运行中禁用该按钮，或二次确认并调用中止；至少刷新活动运行。 |
| L3 | [ReportModal.vue](../src/testsystem/frontend/src/components/ReportModal.vue#L67-L84) | 报告 A 上传中关闭并打开 B，A 的上传响应仍会写回 `report.value`/`logs`，弹窗显示 A 而 `modals.reportId` 是 B。 | 上传前记录 `id`，响应后校验 `modals.reportId === id`；或使用请求序号。 |
| L4 | [ReportsPage.vue](../src/testsystem/frontend/src/pages/ReportsPage.vue#L19-L31) | 连续修改筛选条件时没有请求序号，慢的旧响应可覆盖新结果。 | 增加 `loadSeq`，仅接受最新请求的响应。 |
| L5 | [ProtocolsPage.vue](../src/testsystem/frontend/src/pages/ProtocolsPage.vue#L52-L55) | 切换左侧协议直接 `loadFormValues()`，未保存的表单编辑无提示丢失。 | 与流程编排一致增加脏标记/确认，或在切换前自动保存。 |
| L6 | [modals.ts](../src/testsystem/frontend/src/stores/modals.ts#L46-L49) | `parentDirOf("C:\\folder")` 因 `index > 2` 返回空，上级按钮跳到盘符列表而不是 `C:\`。 | 盘符路径特判：`C:\folder` 的父目录是 `C:\`；`C:\` 再回盘符列表。 |
| L7 | [flasher.py](../src/testsystem/flasher.py#L51-L62)、[flasher.py](../src/testsystem/flasher.py#L124-L129) | `firmware.json` 只校验是数组；元素为数字时 `find_firmware` 抛 `AttributeError`（500），`GET /api/firmware` 会把非法行返回给前端。 | 逐项校验字段类型/必需键，损坏清单抛 `FlashError`；接口返回 409/可读错误。 |
| L8 | [control_compiler.py](../src/testsystem/control_compiler.py#L50-L56) | `_condition` 用 `{"type": "assert", **value}`，用户可在 condition 里写 `type: "sleep"` 等覆盖类型；编译按错误动作校验，运行时 `condition["operator"]` KeyError。 | 强制 `condition = {"type": "assert", **{k:v for k,v in value.items() if k != "type"}}`，或显式拒绝非 assert 字段。 |
| L9 | [executor.py](../src/testsystem/executor.py#L155-L159)、[executor.py](../src/testsystem/executor.py#L456-L463) | `_assert(10**400, "gt", 1)` 抛 `OverflowError`，不被 `(TypeError, ValueError, IndexError)` 捕获，整个运行中断。 | 捕获 `OverflowError` 并包装为 `StepFailure("断言数据无法比较")`；限制超大数值。 |
| L10 | [protocols.py](../src/testsystem/protocols.py#L1089-L1098)、[app.py](../src/testsystem/app.py#L758-L772) | 手动 `play` 不存在文件返回 `File not found`、`suspend` 空闲返回 `Can not suspend...`，API 仍 `ok=true`，UI 绿色成功 toast。 | `execute` 按操作识别设备错误文本/状态码并抛 `ProtocolError`，或返回 `{ok:false,...}`。 |
| L11 | [app.py](../src/testsystem/app.py#L879-L901) | `async def upload_firmware_api` 在事件循环内同步 `staged.write_bytes`、`register_firmware`（SHA-256/复制）。256 MB 文件会阻塞所有请求。 | 把磁盘/哈希/登记移到 `run_in_threadpool` 或后台任务；进一步做 Content-Length 预检。 |

---

## 8. 旧审阅遗留问题复核

对照 [CODE_REVIEW.md](CODE_REVIEW.md)（2026-12-04，39 项），大多数已修复并在 `tests/test_review_fixes.py` 有回归。本次复核仍能复现以下 3 项：

### R1. TCP `receive()` 仍只 `recv` 一次，忽略动作 `size`

- 位置：[protocols.py](../src/testsystem/protocols.py#L342-L352)
- 机制：`data = self.client.recv(int(self.config.get("read_size", size)))` 一次读取；TCP 是字节流，可能半包。文本模式会返回截断字符串，decimal 模式触发 `DataCodecError`。
- 修复：按 `size`/配置循环读到足量字节或超时；明确 `read_size` 与动作 `size` 的优先级。旧报告 M5 未修复，与本次 M5（codec 未收满）叠加时更隐蔽。

### R2. 仪表盘“今日”按 UTC 日期统计

- 位置：[app.py](../src/testsystem/app.py#L442-L446)
- 机制：`substr(finished_at, 1, 10)` 与 `utc_now()` 比较；东八区 00:00～08:00 的测试会被算到前一天。
- 修复：改为按配置时区/本地日期边界统计，或前端明确标注 UTC。

### R3. J-Link `verify=true` 未实际校验但仍返回 `ok=true`

- 位置：[flasher.py](../src/testsystem/flasher.py#L322-L326)
- 机制：只写 `details["verify_note"]` 与 message，没有 CRC/回读比对，最终 `ok=True`。
- 影响：流程断言 `flash_result.ok` 会得到“已校验”的假 PASS。旧报告 H3 的“保留 ok 语义 + 标注未校验”只解决了提示，没有解决断言语义。
- 修复：让 `ok=False`/独立 `verified=false`，或实现真实回读校验；文档与报告明确区分“烧录完成”和“校验通过”。

---

## 9. 测试盲区与补强建议

现有 216 个后端测试质量较好，但以下路径没有自动化覆盖，正是本次多数问题的来源：

**后端**

1. 调试生命周期：开始请求未返回时关闭/切页、暂停中切页、双击开始；断言工位最终释放。
2. 权限矩阵：operator、engineer（仅 production/仅 scripts）、admin 对 scan/start/debug/报告/MES 的访问。
3. 自动上传：慢 MES/超时/失败时下一台运行的启动时间与报告状态。
4. 主数据：本地行 toggle、部分字段更新、MES 行 toggle 的对照测试。
5. 编解码：`receive_length` 短包/半包、无效 `encoding`、超大数值、空 payload。
6. 控制流：loop 缺省 `mode`、condition 的 `type` 覆盖、零测试项/不可达 test、子流程调用图边界。
7. 执行器超时：sleep/receive/execute/flash 作为最后动作或中间动作的预算一致性。
8. 启动器：PID 复用、端口被其他进程占用、重复启动、非 Python 监听者。

**前端**

9. 流程编排：保存/校验期间切换流程；子流程编辑后切换/新建/应用 JSON；画布 `currentFlow` 失效。
10. 生产台：扫码后改 SN、运行中清空、完成后按钮状态、F2 连按。
11. 报告：快速切换报告/上传响应迟到；筛选快速变化。
12. 协议/手动控制：切换协议未保存、手动拒绝响应、连接/断开竞态。

建议引入 Vitest + @vue/test-utils（组件级）或 Playwright（端到端）至少覆盖 9～12；后端用 pytest 参数化覆盖 1～8。发布流程增加 exe 冒烟测试，避免 H1 再发生。

---

## 10. 修复优先级建议

| 优先级 | 项目 | 理由 |
| --- | --- | --- |
| **P0** | S1 调试遗留、H2 保存串稿、H3 启动器误杀、H1 交付物错版本 | 直接影响工位可用性、数据正确性和现场部署；H1 是“用户拿到的不是当前代码”。 |
| **P1** | H4 SN 绑定、M1 权限、M2 自动上传阻塞、M3 本地主数据停用 | 追溯数据完整性、权限边界、产线节拍和管理闭环。 |
| **P2** | M4/M5/M6/M7/M8/M9/M10/M11 | 结果正确性与可操作性；其中 M7 需要产品侧确认“零测试项”的业务语义。 |
| **P3** | L1～L11、R1～R3 | 体验/健壮性/遗留安全项；可按迭代修复并补测试。 |

建议顺序：**S1 → H3 → H1/H2 → H4 → M3 → M2 → M1 → M4/M5/M6/M8/M9/M10/M11 → 低优先级**。

---

## 11. 复现记录摘要

| 编号 | 复现方式 | 关键结果 |
| --- | --- | --- |
| S1 | 启动 debug 不恢复；查 active；再启动普通运行 | paused=True；active=None；普通运行 409“工位有测试正在执行” |
| H1 | 启动 `dist/testsystem.exe`，查 index/JS/API | 旧资源 `index-COHScrIW.js`；无打印变量/设备连接；`/api/manual/carvera/connect` 404 |
| H2 | 阅读 `saveScript`/`openScript` 时序 | 保存期间 `draftId` 可被切换改变，body 仍为旧草稿 |
| H3 | 临时 PID 文件 + 被占用端口 + 无关 Python 子进程 | 子进程被 SIGTERM，端口仍占用，启动器才报错 |
| H4 | PASS 后换产品扫码；debug 运行后查 products | 绑定从 MODEL-A 变 MODEL-B；debug 后 `last_tested_at` 被更新 |
| M1 | 创建仅 `scripts` 的 engineer 并启动正式运行 | scan/start 均 200，运行 PASS，生成报告 |
| M2 | 3 秒 MES 桩 + auto_upload + 连续两 run | 第二 run 1.0 s 仍 PENDING，3.31 s 后才执行完 |
| M3 | 本地产品/工站 PUT `{enabled:false}` | 422“名称不能为空” |
| M4 | 100 ms step + 600 ms receive/execute 桩 | 610/593 ms 后仍 PASS |
| M5 | `decode_payload`，length=4，data=2 bytes | 返回 4660，不报错 |
| M6 | v2 loop 省 mode，编译后运行 | 编译通过；运行 `error='mode'`，items=[] |
| M7 | condition 为假、唯一 test 在 then | 两次 FAIL、items=0、attempts 2/4 |
| M8 | 生产台扫码 A 后改输入 B；PASS 后点开始 | 代码路径使用 `scan.value.sn`；按钮重新可用 |
| M9 | Vite SSR 调 `buildGraph(def, "sub1")` | 抛“路径不存在：subflows.sub1.steps” |
| M10 | `validate_codec_config` 无效 encoding | 校验通过；encode/decode 抛 LookupError |
| M11 | 阅读路由/手动文件操作 + API 复现 | engineer 可浏览文件系统，`upload_file`/`download_file` 接受任意本地路径 |
| L1 | 设置 operator=OP-CONFIGURED 后启动运行 | 报告 operator=admin，配置不生效 |
| L7 | `firmware.json` 写入 `[1]` 后调用 find | `AttributeError: 'int' object has no attribute 'get'` |
| L9 | `_assert(10**400, "gt", 1)` | `OverflowError: int too large to convert to float` |
| L10 | 手动仿真执行 play 不存在文件/suspend/abort | API `ok=true`，result 为设备拒绝文本 |
| R1/R2/R3 | 代码复核 | TCP 单次 recv、UTC 今日统计、J-Link verify 未实现仍返回 ok |

---

*本报告基于静态审阅 + 全量自动化测试 + 隔离环境动态复现；所有临时数据/脚本已清理，未修改业务源码。*
