# Pilot 生产测试系统详细开发说明

## 1. 系统定位

本项目是一个生产测试工作站，核心目标是把“产品 SN、测试脚本、实际测试过程、测试报告、MES 上传记录”串成一条可追溯链路。支持**多工位并行**：一台服务器同时服务多台工位电脑，不同工位的测试并行执行（工位策略可设并行上限），同一工位仍串行。

主要能力：

1. 产品必须先扫描 SN，后端也会强制检查，不能仅靠前端绕过。
2. SN 与产品型号、脚本版本、工位、操作员和测试运行绑定。
3. 测试脚本采用低代码 JSON，后端编译校验后执行，不运行任意 Python 代码。
4. 每个测试项独立记录实测值、期望、断言明细、重试次数、耗时和 PASS/FAIL。
5. 每次测试生成一份独立报告，由数据库唯一约束（一次运行一份、报告编号不重复）保证，而不是只依赖页面判断；已合格的 SN 禁止再测，失败后可在复测上限内复测，历史报告全部保留。
6. 报告可查询、筛选、导出 CSV、打印、下载，并通过可配置 HTTP 报文上传 MES；管理员可删除报告（先进回收站，可恢复）。
7. 串口、CAN、TCP、Modbus、BLE、WiFi、MQTT、J-Link、Carvera/Makera 使用统一协议接口。
8. 默认内置产品仿真器，无硬件也能验证完整业务流程。
9. v2 控制流支持条件、并行、循环和可复用子流程，流程编排用可折叠大纲树编辑。
10. 老化测试：同一套低代码流程多通道并行循环执行，每个通道一个独立子进程（各跑各的、互不影响），支持扫码 / 不扫码，逐轮记录与监控变量曲线按 SN 留档。
11. 横向支撑：操作日志（谁在何时做了什么）、数据备份与命令行恢复、后台定期清理与自动备份、通讯资源占用登记（串口 / 设备同一时刻只归一方，冲突时说明是谁在用）。

当前版本适合隔离产线内网中的单进程部署（一台服务器、多台电脑各选工位并行测试），已提供登录、管理员/工程师/操作工三种角色与按功能授权的后端权限、账号管理、会话失效控制和操作日志。它仍不是包含电子签名、审计审批和中心式多工位调度的大型 MES，而是一个可继续扩展的生产测试执行系统。

## 2. 总体架构

```text
┌─────────────────────────────────────────────────────────────┐
│ 浏览器：Vue 3 单页应用 + 流程大纲树编辑器                   │
│ 生产测试 / 复杂流程编排 / 通讯配置 / MES 集成 / 报告中心     │
└──────────────────────────┬──────────────────────────────────┘
                           │ HTTP JSON API
┌──────────────────────────▼──────────────────────────────────┐
│ FastAPI：app.py                                             │
│ 参数校验、扫码、启动测试、配置管理、报告查询、静态页面       │
└───────────────┬───────────────────────┬─────────────────────┘
                │                       │
       ┌────────▼────────┐     ┌────────▼────────────────────┐
       │ compiler.py     │     │ executor.py                 │
       │ JSON 编译与校验 │────▶│ 后台执行、断言、重试、报告   │
       └─────────────────┘     └────────┬────────────────────┘
                                        │
                           ┌────────────▼─────────────┐
                           │ protocols.py             │
                           │ 统一产品通讯适配器        │
                           └────────────┬─────────────┘
                                        │
             ┌──────────────────────────┼──────────────────────────┐
             │                          │                          │
      ┌──────▼──────┐          ┌────────▼────────┐        ┌───────▼──────┐
      │ SQLite      │          │ 产品硬件/仿真器  │        │ mes.py       │
      │ 追溯与配置  │          │ 串口/CAN/网络等  │        │ MES HTTP     │
      └─────────────┘          └─────────────────┘        └──────────────┘
```

### 2.1 为什么使用 SQLite

SQLite 随 Python 自带，无需额外数据库服务，适合单机工作站（多台电脑浏览器访问、多工位并行测试仍是这一个进程在写库）。项目启用了：

- 外键约束：防止报告引用不存在的 SN 或运行记录。
- WAL（Write-Ahead Logging）：改善读取与写入并发。
- `busy_timeout`：减少短时间锁竞争直接失败。
- 唯一索引：从数据库层保证一次运行只有一份报告、报告编号不重复和单工位活动运行唯一。
- 显式事务：扫码、创建运行、生成报告等关键操作要么全部成功，要么全部回滚。
- 显式关闭连接：避免 Windows 上 SQLite 文件被后台连接长期占用。

需要跨工位汇总主数据与报告时，可启用主数据服务端（Hub，见 2.4）：终端仍用 SQLite 自治执行，通过 HTTP 把流程/工站/产品与测试数据同步到 Hub；更高并发或云上多实例时再按[数据架构](DATA_ARCHITECTURE.md)迁移到 PostgreSQL。

### 2.2 前端架构（Vue 3 单页应用）

全部页面（登录、生产测试、老化测试、报告中心、流程编排、通讯配置、手动控制、设备诊断、固件烧录、MES 集成、系统设置、账号权限、未分配功能）统一为 Vue 3 + TypeScript 单页应用，源码位于 `src/testsystem/frontend/src/`。hash 路由（`router.ts`）驱动页面切换；侧边栏导航按“生产执行 / 工程配置 / 系统”三组排列，并按角色和功能授权过滤，可收起成图标栏给执行台让出宽度；一个功能都没分配的账号落到“未分配功能”页。流程编排页用可折叠大纲树编辑流程，支持条件、并行、循环和子流程。手动控制与设备诊断两页共享 Carvera 连接仓库（`stores/carveraConnection.ts`：连接表单、2 秒状态/诊断轮询、离开两页自动释放），互切不断开。

视觉采用曜石灰 + 琥珀金深色设计系统（`styles/main.css`，v4）：中性曜石灰分层表面做底，保留琥珀金主色与暖橙辅色，背景只留左上角一束很淡的暖光；相对 v3 **做减法**——金色只留给主按钮和当前所在的导航项，链接、眉题、开关改用中性色，次要文字对比度提到 4.6:1 以上，字号 / 圆角 / 间距收敛成少数几档，数字统一等宽对齐，去掉网格纹理与大部分辉光，补齐键盘焦点环（`:focus-visible`）和减少动效（`prefers-reduced-motion`）；全部颜色由 `:root` CSS 令牌驱动，页面内通过 `var()`/`color-mix()` 引用，换肤只需改令牌一处；页面卡片遵循统一的栅格布局（指标卡带 + 主内容双栏 + 窄屏单栏堆叠）。

Node.js 只负责开发构建，Vite 产物输出到 `src/testsystem/static/`（`index.html` 与 `assets/`）由 FastAPI 托管，产线运行仍只需要 Python 和浏览器。构建后的 JS/CSS 随 wheel 发布，不依赖外部 CDN。详见 [控制流与图形编辑器开发说明](CONTROL_FLOW.md)。

### 2.3 老化测试的进程模型

老化测试不在 FastAPI 进程里跑流程。`app.py` 持有一个 `AgingManager`（`aging.py`），每启动一个通道就拉起一个 `multiprocessing`（spawn）子进程，目标函数是 `aging_worker.channel_worker_main`：

```text
FastAPI 进程                                每个通道一个子进程
┌──────────────────────────────┐            ┌──────────────────────────────┐
│ AgingManager                 │   管道     │ channel_worker_main           │
│  · 任务/通道数据（SQLite）    │◀──消息─────│  · 循环执行流程（复用执行器）  │
│  · 监视线程：收消息、落库     │───stop ───▶│  · 累计轮次/失败/监控变量统计  │
│  · 看门狗、停止、重启恢复     │            │  · 不连数据库                 │
└──────────────────────────────┘            └──────────────────────────────┘
```

子进程启动时拿到一份快照（流程步骤、通讯项配置、老化参数、通道的 SN 与映射），每轮把结果经管道报给管理器统一落库；管理器只发 `stop` 命令。这样某个通道的驱动卡死或进程崩溃不会拖垮服务端和其他通道；服务端退出时管道断开，子进程自行结束，不留孤儿进程。详见 7.13。

除主链路外还有四个横向支撑模块（见 7.14）：`audit.py`（操作日志）、`backup.py`（备份与恢复）、`maintenance.py`（后台清理与自动备份）、`comm_resources.py`（通讯资源占用登记——生产测试、单步调试、手动控制和老化通道在启动前互相检查“谁占着串口 / 设备”）。

### 2.4 主数据服务端（Hub）

`testsystem --hub` 用同一个可执行文件启动独立的 FastAPI 应用（默认 8100 端口、`hub-data/` 数据目录、`testsystem-hub.conf`），不导入执行器与硬件驱动，可单独部署在厂内一台电脑或云服务器：

- **终端侧**（`src/testsystem/hubsync/`）：`outbox.py` 把主数据/运行包与业务写入同事务入队；`manager.py` 五个后台线程——主数据推送（严格顺序）、长轮询拉取（顺带处理排队的固件下载）、测试数据上行、状态心跳、在局域网里查找主服务端（`discovery.py` 负责探测）；没有 token 时由 `manager.py` 凭配置里的接入码自助登记（`hub_settings.py` 存配置）；`master.py` 负责推送、拉取、冲突与副本；`firmware.py` 应用固件变更（下载 → 校验 SHA-256 → 登记，引用了还没到位的固件的流程变更先挂到 `sync_waiting`）；`ingest.py` 打包运行、烧录、老化、扫码、审计与 MES 结果；`status.py` 整理心跳负载。
- **Hub 侧**（`src/testsystem/hub/`）：`app.py` 应用与鉴权中间件（看数据不需要授权，改数据按功能裁决，规则在 `features.py`）；`devices.py` 设备 token 与握手；`enrollment.py` 终端自助接入（接入方式、通用 / 专属接入码、`POST /api/v1/enroll`）；`discovery.py` 终端自动发现的 UDP 应答；`master.py` 主数据的唯一写入入口 `apply_change`（校验复用 `compile_script`、并发基线、变更日志），`notify.py` 提交后唤醒长轮询中的终端；`ingest.py` 运行包/报告状态/烧录/老化/扫码/审计落库；`storage.py` 报告 JSON 制品；`console.py` 控制台写接口（流程草稿 → 发布、产品工站、通讯项目录、报告回收站）；`firmware.py` 固件仓库与分发；`repairs.py` 维修登记；`live.py` 终端心跳与实时状态；`dashboard.py` / `dashboard_parts.py` / `stats*.py` 看板与六个统计页（逐站点算原始计数、合并后再算比率）；`audit.py` 控制台操作日志。`static/` 是无需二次构建的旧版轻量管理页（保留在 `/legacy`）；控制台本身是前端构建产物 `static/hub.html`。
- **数据流**：流程/产品/工站/固件/维修在任一终端或控制台修改后先到 Hub，再分发到所有终端（长轮询，约 1 秒）；测试产生的全部数据单向汇总。冲突按“服务端为准 + 本地另存副本”处理，不静默覆盖。
- 终端「数据同步」页配置地址/token、查看队列与冲突；控制台（前端源码 `frontend/src/hub/`，第二个 Vite 入口 `hub.html`）做生产看板、统计、流程发布与下发进度、固件、维修、终端与账号管理，用法见 [HUB_CONSOLE.md](HUB_CONSOLE.md)。
- **云端汇总服务**：同一个应用以 `testsystem --cloud` 启动（默认 8200 端口、`cloud-data/`、`testsystem-cloud.conf`），接收各厂 Hub 的主动上报，供异地远程查看。`context.py` 按角色路由数据源（Hub：一个库；云端：账号库 + 每个站点一个库）；`devices.py` 里的站点接入账号（`station_code = "*"`，不绑定工站）；`relay.py` 接收 Hub 转发来的主数据变更；`uplink.py` 是 Hub 侧的上报线程——主数据按变更日志游标转发，测试数据复用 `sync_outbox` 表做上行日志，并支持补传启用前的历史报告。方案与安全要求见 [CLOUD_HUB.md](CLOUD_HUB.md)。

协议、表结构、冲突规则与上云扩展设计见 [HUB_ARCHITECTURE.md](HUB_ARCHITECTURE.md)，部署（含 Docker）与备份见 [HUB_DEPLOY.md](HUB_DEPLOY.md)。

## 3. 目录和文件职责

```text
Testsystem/
├── .gitattributes             Git 跨平台换行和二进制文件规则
├── .gitignore                 排除数据库、密钥、虚拟环境和缓存
├── .python-version            指定 Python 3.12
├── pyproject.toml             Python 项目元数据、依赖和启动命令
├── uv.lock                    Python 依赖锁文件
├── package.json               Vue 3、CodeMirror、Vite 和构建命令
├── package-lock.json          npm 依赖锁文件
├── tsconfig.json              TypeScript 严格检查配置
├── vite.config.ts             前端构建配置（输出到 FastAPI 静态目录）
├── README.md                  快速启动和常用配置
├── docs/
│   ├── USER_MANUAL.md         用户使用手册（按页面的日常操作说明）
│   ├── DEPLOY.md              部署手册：构建发布包、Windows / Linux 安装、配置文件、自检、日志、升级与迁移
│   ├── API.md                 后端接口参考：全部接口的地址、权限、请求 / 返回字段、错误码
│   ├── CHANGELOG.md           变更记录：每个版本改了什么、接口和流程格式怎么变、升级要注意什么
│   ├── BEGINNER_GUIDE.md      新手开发指南（基础 Python、无前端经验的动手改造教程）
│   ├── PROJECT_GUIDE.md       本详细开发说明
│   ├── CONTROL_FLOW.md        v2 控制流、执行语义和前端大纲编辑器
│   ├── HUB_CONSOLE.md        主数据服务端控制台使用手册：看板、统计、流程发布、固件、维修、终端与账号
│   ├── HUB_ARCHITECTURE.md   主数据服务端（Hub）协议、表结构、上云扩展设计
│   ├── HUB_DEPLOY.md         主数据服务端部署（Windows / Linux / Docker）、网络做法、备份与排障
│   ├── CLOUD_HUB.md          可选的两级部署：云端汇总服务（异地只读查看与多厂汇总）
│   ├── DATA_ARCHITECTURE.md  中心化存储的长期演进方案（PostgreSQL/对象存储）
│   ├── FIRMWARE_FLASH.md      固件烧录框架、固件仓与后端接入路线
│   ├── A1S_TFCARD_UPGRADE.md  A1S 机载固件升级与 TF 卡机制（聚合包格式、OTA 状态机、空卡行为，固件反汇编摸底）
│   ├── BLUFI.md               蓝牙配网（BluFi）标准化：ble_provision 动作、协议语义与真机踩坑
│   ├── TROUBLESHOOTING.md     按现象查的故障排查手册
│   ├── LOWER_MACHINE_PITFALLS.md 下位机与真机联调踩坑记录（丝杆首次缺参/配置覆盖/协议时序/光栅/烧录）
│   ├── CI_CD.md               CI/CD 与版本管理（push 检查、tag 发版）
│   ├── ROADMAP.md             现状能力边界与规划预留
│   ├── DEPLOY_NO_CLOUD.md     无云服务器的产线部署操作手册
│   ├── PYCHARM.md             PyCharm 开发环境指南
│   ├── PROBE_CC2530_PROTOCOL.md 无线探针空中协议与接收端串口协议逆向笔记
│   ├── architecture/          系统架构模型（summary / evidence / 图源）
│   ├── CODE_REVIEW.md         代码审阅记录与修复结论（历史存档）
│   ├── BUG_REPORT_2026-12-05.md 2026-12-05 缺陷报告与回归结论（历史存档）
│   └── GIT_GITHUB.md          Git、GitHub 登录与上传指南
├── packaging/                 发布包构建（Windows / Linux 共用，见 5.4）
│   ├── build.py               一条命令出包：PyInstaller 目录式打包 + 部署脚本 → dist/ 下的 zip / tar.gz
│   ├── testsystem.spec        PyInstaller 说明：入口、前端产物、按磁盘扫描出的隐藏导入
│   ├── entry.py               打包入口（调用 testsystem.main）
│   ├── testsystem.conf.example 终端运行配置示例（随包放在程序旁边）
│   ├── testsystem-hub.conf.example 主数据服务端配置示例（随包放在程序旁边）
│   ├── testsystem-cloud.conf.example 云端汇总服务配置示例（给 NAS 容器部署用，不随发布包分发）
│   ├── docker/               主数据服务端 / 云端的容器镜像：Dockerfile、两份 compose、健康检查脚本
│   ├── windows/               终端启动脚本：启动.bat、安装 / 取消开机自启.bat、选择本机工站.bat（仓库里是 UTF-8，打包时转成 GBK + CRLF）；Hub / 云端的启动脚本已删除（Hub 在 NAS 容器里跑，发布包只带终端脚本）
│   └── linux/                 install.sh、uninstall.sh、testsystem.service（systemd）
├── tests/                    自动化测试（pytest，`uv run pytest`）
├── tools/
│   └── sandbox.py             演练环境：虚拟设备 + 虚拟 MES + 演示数据，不接真实设备跑通全流程
└── src/
    ├── main.py                兼容直接运行该脚本时调用系统入口
    └── testsystem/
        ├── __init__.py        `uv run testsystem` 的主入口：读配置、--check 自检、日志、端口占用处理、PID 文件、--restore 恢复备份
        ├── config.py          运行配置：testsystem.conf（TOML）+ 环境变量 + 命令行的合并，数据目录解析，日志初始化
        ├── version.py         程序版本号（APP_VERSION，唯一出处）
        ├── app.py             FastAPI 应用、API、权限中间件、静态页面
        ├── aging.py           老化测试：任务/通道数据、通道子进程的拉起/监视/落库
        ├── aging_worker.py    老化通道子进程：循环执行流程、统计、响应停止
        ├── audit.py           操作日志：ASGI 中间件记录写请求与越权访问
        ├── auth.py            用户、密码哈希、签名会话和角色 API
        ├── backup.py          数据备份与恢复（数据库 + 数据目录下全部现网数据 + 配置留档打成 zip，清单格式 2）
        ├── carvera.py         Carvera/Makera 通讯规约：帧编解码、状态解析、设备仿真
        ├── comm_resources.py  通讯资源标识与占用登记（串口/设备同一时刻只归一方）
        ├── data_codec.py      十进制数值与协议二进制编解码
        ├── compiler.py        v1 校验和 v2 编译入口
        ├── control_compiler.py 条件、并行、循环、子流程的递归校验
        ├── database.py        SQLite 表结构、迁移、默认配置、连接和事务
        ├── executor.py        运行生命周期、v1 执行、报告定稿
        ├── control_flow.py    v2 递归执行、并行、循环和控制事件
        ├── flasher.py         固件烧录框架：固件仓、烧录后端与记录
        ├── flash_jobs.py      烧录台任务：批量提交、并行槽位、任务级烧录选项与进度
        ├── flashers/          烧录后端子包：esptool / pyocd / 峰岹 ForgeWriter / Flash Magic / CC2530（按需导入）
        ├── blufi.py           蓝牙配网（BluFi）：加密握手、分片与帧编解码（`ble_provision` 动作）
        ├── signals.py         设备信号（点表）读取：按来源分组一次查询
        ├── serial_ports.py    本机串口枚举
        ├── report_export.py   测试报告 PDF 渲染与本地归档（`report_save_dir`）
        ├── flow_table.py      Excel 表格导入：列定义与别名、xlsx 读取、表格 → v1 流程、模板生成
        ├── maintenance.py     后台维护：清理过期轮次记录/操作日志、按设置自动备份
        ├── manual_session.py  手动控制会话：后台状态/诊断轮询、指令串行与忙门禁（只读查询等锁）、点动安全预检
        ├── updater.py         在线更新：版本/包名解析、检查下载与本地上传、安全解包、安装（安装前数据快照 → 更新脚本只换程序目录、失败回滚）、残留目录管理、终端侧检查线程
        ├── server_runtime.py  运行中的 uvicorn server 句柄：更新安装完请求优雅停机
        ├── mes.py             MES 报文构造、HTTP 上传、上传日志
        ├── mes_master.py      MES 主数据同步（产品/工站）与本地维护
        ├── hub/               主数据服务端：设备 token、主数据分发、数据上行、报告制品、管理页、更新包仓库与分发（update.py）
        ├── hubsync/           终端同步：outbox、五个后台线程、自助接入与查找服务端、主数据推送 / 长轮询拉取、固件下载登记、更新包下载（client.py）、运行包打包、心跳
        ├── protocols.py       各通讯协议适配器
        ├── protocol_definitions.py 协议字段元数据和默认连接参数
        ├── utils.py           时间、ID、JSON、模板变量、附件下载头工具
        ├── frontend/          Vue 3 单页应用源码（两个入口：终端 index.html、控制台 hub.html）
        │   ├── index.html     Vite 入口页
        │   └── src/
        │       ├── main.ts        应用入口
        │       ├── App.vue        工作台骨架（侧边栏 + 顶栏）
        │       ├── router.ts      hash 路由与主导航定义
        │       ├── styles/        全局设计系统（曜石灰 + 琥珀金，令牌驱动）
        │       ├── lib/           API 封装、类型、格式化、常量与提示音
        │       ├── stores/        会话、数据缓存、弹窗、确认框与 Toast 状态
        │       ├── pages/         页面（生产/老化/报告/编排/通讯/手动/设备诊断/固件/MES/数据同步/设置/账号/登录/未分配功能）
        │       ├── flow/          流程编辑器（步骤列表 / 大纲树 / 流程图时间线 / JSON 四模式）与节点属性面板
        │       ├── hub/           主数据服务端控制台：看板与统计页、流程发布条、固件 / 维修 / 终端 / 站点等管理页
        │       └── components/    弹窗、状态徽标、图标等共享组件
        └── static/
            ├── index.html     构建产物入口（终端界面）
            ├── hub.html       构建产物入口（主数据服务端 / 云端控制台）
            └── assets/        构建产物 JS/CSS（随 wheel 发布）
```

运行时还会在数据目录里出现 `testsystem.db`（数据库）、`firmware/`（固件仓）、`backups/`（备份）、`logs/`（运行日志）和 `testsystem.pid`（服务进程 PID），它们是本地产线数据，不属于源码，整个 `data/` 已被 `.gitignore` 排除。数据目录的位置由 `config.py` 解析（源码运行默认是当前目录的 `data/`；打包版默认在程序目录的**上一级**、与 `testsystem` 文件夹并列——程序与数据分开，在线更新只换程序目录；可用配置文件、环境变量或命令行改到别处，见 7.15）。

## 4. 启动入口和初始化顺序

### 4.1 `src/testsystem/__init__.py`

`main()` 是项目的命令行入口（源码运行的 `uv run testsystem`、发布包里的 `testsystem.exe` 都走它）：

1. 先调 `multiprocessing.freeze_support()`：打包后老化通道的子进程会带着 `--multiprocessing-fork` 参数重新启动本程序，由它接管，后面的步骤都不会走到；源码运行时这一行什么都不做。
2. `_parse_overrides()` 从命令行里取出 `--config / --host / --port / --data-dir / --log-level`，交给 `config.load_settings()` 合并出本次运行的 `Settings`（优先级：命令行 > 环境变量 > 配置文件 > 默认值，见 7.15）。配置文件写错、`--config` 指向的文件不存在时打印 `配置错误：…` 并以非零码退出，不会带着错误的配置启动。
3. 命令行带 `--restore <备份文件>` 时不启动服务，转去 `restore_main()`：用备份恢复数据目录（服务必须已停止；数据目录按第 2 步解析出来的算，`--data-dir` 仍然可用），恢复前的数据挪到 `restore-previous/`。
4. 命令行带 `--check` 时转去 `check_main(settings)`：自检——生效的配置、前端页面文件、数据目录可读写、数据库能打开、Excel 库和各硬件驱动库能否导入、端口是否空闲，逐项打印，退出码 0（通过）或 1（有问题），不启动服务。
5. `config.set_active_settings(settings)` 把合并好的配置登记为本次运行生效的配置；之后 `database.py`、`flasher.py`、`auth.py` 经 `config.data_dir()` / `config.secure_cookie()` 取值，`--data-dir` 这类命令行覆盖因此对整条链路都生效。
6. `config.configure_logging(settings)`：根 logger 同时输出到控制台和数据目录的 `logs/testsystem.log`（5 MB 一份、保留 5 份，UTF-8），并用 `config.describe()` 把生效的配置记进日志。
7. 延迟导入 `uvicorn` 和 `app.py` 的 FastAPI `app`（导入 `app` 时才打开数据库），避免仅引用包时加载服务器。
8. 调 `_release_stale_server()` 处理端口占用（见下）。
9. `_write_pid_file()` 把当前进程 PID 写到数据目录的 `testsystem.pid`，供下次启动识别残留进程。
10. 调用 `uvicorn.run(app, host, port, timeout_graceful_shutdown=3, log_config=None)` 启动 HTTP 服务——`log_config=None` 让 uvicorn 沿用第 6 步的根 logger，访问日志和错误日志一起进文件。退出时删除 PID 文件，`finally` 里撤掉日志配置、清掉登记的配置。

`_release_stale_server()`：端口空闲直接返回；被占用时分三种情况——

1. 占用者能应答本系统的健康检查（`GET /api/health` 返回 `service=testsystem`）：上一次启动的服务还在运行，**不重复启动也不结束它**（否则正在跑的测试和老化通道会被打断），打印访问地址后退出。
2. 占用者不响应，但 PID 文件记录的、或经命令行 / 可执行文件名确认是本系统的进程：上次异常退出留下的残留，结束它并等端口释放后继续启动。
3. 无法确认归属（其他程序，或结束后端口仍不释放）：不结束任何进程，打印 `netstat`/`taskkill`（Linux 为 `lsof`/`kill`）的手动处理命令后退出。

源码运行时只凭“是 python 进程”不会结束——命令行里必须带本项目入口（`testsystem`、`src/main.py`），避免误杀占用同一端口的其他 Python 服务。

配置来源（优先级：命令行 > 环境变量 > 配置文件 > 默认值；实现见 7.15）：

| 配置项 | 环境变量 | 命令行 | 默认值 |
| --- | --- | --- | --- |
| 监听地址 | `TESTSYSTEM_HOST` | `--host` | `127.0.0.1`；改成 `0.0.0.0` 才允许其他机器访问 |
| HTTP 端口 | `TESTSYSTEM_PORT` | `--port` | `8000` |
| 数据目录 | `TESTSYSTEM_DATA_DIR` | `--data-dir` | 发布包：程序目录的**上一级**的 `data`（与 `testsystem` 文件夹并列）；源码运行：当前目录的 `data` |
| 配置文件 | `TESTSYSTEM_CONFIG` | `--config` | 发布包：先找程序目录的上一级（与启动脚本同级）的 `testsystem.conf`，再找程序目录里的（旧布局）；源码运行：当前目录的 `testsystem.conf`；都没有就全用默认值 |
| 安全 Cookie | `TESTSYSTEM_SECURE_COOKIE` | — | `false` |
| 日志级别 | — | `--log-level` | `info` |

源码运行时通常没有配置文件，行为和以前一样（环境变量照旧有效）；发布包的程序目录里带 `testsystem.conf.example`，部署时复制成解压目录下的 `testsystem.conf`（与 `testsystem` 文件夹并列，Windows 包也可以用根目录的 `选择本机工站.bat` 直接套用工站预置配置），把地址、端口、数据目录写在那里。TOML 写法和部署示例见[部署手册](DEPLOY.md)第五节。`TESTSYSTEM_ADMIN_PASSWORD` / `TESTSYSTEM_OPERATOR_PASSWORD` 只在首次建库时决定初始密码，不属于运行配置。

`pyproject.toml` 中：

```toml
[project.scripts]
testsystem = "testsystem:main"
```

因此 `uv run testsystem` 实际调用上述 `main()`。

### 4.2 `src/main.py`

只保留：

```python
from testsystem import main

if __name__ == "__main__":
    main()
```

它用于兼容在 IDE 中直接运行 `main.py`，不包含独立业务逻辑。

### 4.3 FastAPI 生命周期

`app.py` 的 `lifespan()` 在服务启动和关闭时执行：

启动：

1. `database.initialize()` 创建表和默认配置。
2. `database.recover_interrupted_runs()` 处理上次异常退出留下的运行。
3. `aging_manager.start()` 把上次残留的 RUNNING 老化通道标为 INTERRUPTED，并启动监视线程。
4. `maintenance.start()` 起后台维护线程（启动后先跑一轮，之后每 6 小时一轮）。
5. 开始接收 API 请求。

关闭：

1. `maintenance.stop()` 结束维护线程（最多等 2 秒）。
2. `aging_manager.shutdown()` 请所有老化通道停止并等待片刻，仍不结束的子进程强制结束。
3. `executor.shutdown()` 停止接收新任务并等待已提交任务结束。
4. 服务退出。

不要在生产环境随意强制结束 Python 进程。如果必须停止，应先停止新产品扫码，再等待当前产品测试结束。

## 5. 项目依赖和构建配置

### 5.1 `pyproject.toml`

基础依赖：

- `fastapi`：HTTP API、请求参数校验、静态文件和文档。
- `uvicorn`：ASGI HTTP 服务器。
- `openpyxl`：Excel 表格导入与模板生成（`flow_table.py`；纯 Python，Windows / Linux 通用）。

开发依赖：

- `httpx`：API 测试客户端所需。
- `pytest`：为后续自动化测试预留。

硬件可选依赖：

| 包 | 对应能力 |
| --- | --- |
| `pyserial` | 串口 |
| `pyusb` + `libusb-package` | Carvera/MakeraZ1 整机 USB 直连（WinUSB，`libusb_package` 自带 libusb-1.0.dll） |
| `python-can` | CAN 接口 |
| `pymodbus` | Modbus TCP/RTU |
| `bleak` | 跨平台 BLE GATT |
| `paho-mqtt` | MQTT Client |
| `pylink-square` | SEGGER J-Link Python 接口 |

只运行仿真器：

```bash
uv sync
```

安装所有硬件 Python 依赖：

```bash
uv sync --extra hardware
```

Python 包不等于全部硬件驱动。例如 PCAN 还需要厂商驱动，J-Link 还需要 SEGGER J-Link Software。

### 5.2 `uv.lock`

锁文件记录实际解析的依赖版本，应提交 Git。其他工程师使用 `uv sync` 时可以还原一致环境，避免“我的电脑可以运行”的依赖漂移。

### 5.3 构建

```bash
uv build
```

构建生成源码包和 wheel。前端构建产物（`static/index.html` 与 `static/assets/`）也属于 Python wheel 内容，否则安装包会只有 API 没有页面（`uv build` 默认收进模块目录下的非 Python 文件，已核对 wheel 里有 `testsystem/static/`）。

修改 Vue/TypeScript 源码后，先执行 `npm ci` 和 `npm run build`。该命令先进行 vue-tsc 严格类型检查，再由 Vite 生成 `static/index.html` 与 `static/assets/` 下的 JS/CSS。`package-lock.json` 保证 npm 依赖可复现，`node_modules/` 不提交。正常运行和安装 wheel 不需要 Node.js。

### 5.4 发布包（PyInstaller 目录式打包）

产线工控机和服务器通常不装 Python。发布时用 PyInstaller 把解释器、全部依赖（含 hardware 可选依赖）与前端构建产物打成**目录式**程序（`testsystem.exe` + `_internal/`），再和部署脚本一起压成一个包（目录式启动快、老化通道子进程不用每次解压，也对杀毒软件友好）：

```bash
uv run --extra hardware --with pyinstaller python packaging/build.py
```

产物在 `dist/` 下（已被 .gitignore 排除）：Windows 是 `testsystem-<版本>-windows-x64.zip`，Linux 是 `testsystem-<版本>-linux-x64.tar.gz`——在哪个系统上构建就得到哪个系统的包，PyInstaller 不能交叉打包。**包里只有程序，不带任何数据、数据库与现网配置**（产线数据以主数据服务端为准，终端装好接入后自动同步）：解压后 Windows 双击「启动.bat」，Linux 执行 `sudo ./install.sh`；安装、升级、开机自启、配置文件的完整说明见[部署手册](DEPLOY.md)。

- `packaging/build.py`：构建脚本。先做两项检查——前端产物不比前端源码旧（旧了就报错，防止把旧页面打进包；确认前端是最新的可加 `--allow-stale-frontend`）、构建环境装齐了 hardware 可选依赖和 openpyxl（`--extra hardware` 不能省，缺了 PyInstaller 只打一行警告、出来的包却没有对应驱动，所以直接报错），并核对 `version.py` 与 `pyproject.toml` 的版本号一致；然后调用 PyInstaller，把三份 `*.conf.example` 放进 `testsystem/`、把 `docs/DEPLOY.md`、启动脚本和对应平台的脚本组装到发布包根目录（Windows 包另有 `station-config/` 工站预置配置与 `选择本机工站.bat`），压成 `dist/testsystem-<版本>-<平台>.zip / .tar.gz`；**最后一道闸 `check_release_is_clean()`**：发布包的前两层里不许有 `data/`、`hub-data/`、`*.db`、PID 文件和现网 `*.conf`（样例只能是 `.conf.example`），混进数据就中止——这条同时拦本地打包和 CI 出包；最后删掉 PyInstaller 的中间目录。
- `packaging/testsystem.spec`：PyInstaller 说明。入口是 `packaging/entry.py`，`pathex` 指向 `src/`，前端产物作为数据文件放到 `testsystem/static`（`app.py` 经 `config.static_dir()` 在打包运行时定位 `sys._MEIPASS` 下的这个目录，源码运行仍用包内 `static/`）。uvicorn（按 `"auto"` 这类配置名动态选实现）、python-can 和 bleak（按名字选各厂商后端）的子模块静态分析找不到，spec **扫磁盘上的 `.py` 文件**生成隐藏导入——不能用 `pkgutil.walk_packages`，它会逐个 import，有的厂商后端（如 python-can 的 ETAS 接口）一导入就加载本机的驱动 DLL，构建机器上没装会直接报错。排除 tkinter、pytest、httpx。
- `packaging/windows/*.bat`：仓库里是 UTF-8，`build.py` 打包时转成 **GBK + CRLF**。cmd 在 `chcp 65001` 下读含中文的批处理会算错文件位置（把半行当成命令执行，实测可复现），所以批处理不能用“UTF-8 + 65001”的写法，脚本里统一 `chcp 936 >nul`。
- `packaging/linux/`：`install.sh`（建系统用户并加入 `dialout` 组、程序装到 `/opt/testsystem`、数据 `/var/lib/testsystem`、配置 `/etc/testsystem/testsystem.conf`、systemd 服务）、`uninstall.sh`（`--purge` 连数据一起删）、`testsystem.service`（`Restart=on-failure`；`TimeoutStopSec=40` 覆盖老化的停止宽限期）。

其他要点：

- 硬件厂商驱动不属于 Python 包，不在包内：CAN 适配器驱动、SEGGER J-Link Software 需在目标机器上另行安装；
- 数据目录与配置文件默认在程序目录的**上一级**（与 `testsystem` 文件夹并列），由 `config.py` 统一解析（见 7.15）——程序与数据分开，在线更新只换程序目录；
- `main()` 开头的 `multiprocessing.freeze_support()` 必须保留（见 4.1），否则打包后每个老化通道子进程都会再启动一个服务；
- 实测情况：Windows 发布包已在打包产物上跑过自检、配置文件启动、Excel 导入流程、2 通道老化（每个通道一个子进程）和 `--restore`；**Linux 包没有在真实 Linux 上构建和运行过**（开发机没有 WSL / Docker，只做了脚本语法、换行符和 systemd 单元的静态检查），第一次部署到 Linux 服务器时请按部署手册走一遍并留意 `install.sh` 的输出。

## 6. 数据库详细设计

数据库结构和默认数据位于 `database.py` 的 `SCHEMA`、`DEFAULT_MES_CONFIG`、`DEFAULT_SETTINGS`。

### 6.1 `products`：产品 SN 主表

| 字段 | 含义 |
| --- | --- |
| `sn` | 产品序列号，主键 |
| `product_model` | 最近绑定的产品型号 |
| `first_seen_at` | 第一次扫码时间 |
| `last_tested_at` | 最近报告完成时间 |

作用：证明 SN 先经过扫码登记，再允许创建测试运行。报告中的产品型号使用自己的快照，不受后续产品主表变化影响。

### 6.2 `scripts`：测试脚本表

| 字段 | 含义 |
| --- | --- |
| `id` | 自增脚本 ID |
| `name` | 脚本名称 |
| `product_model` | 对应产品型号，引用 `mes_products.code`（主数据非空时必须是已启用产品） |
| `station_code` | 绑定的工站编号，引用 `mes_stations.code`；空串表示不限工站。一个工站可以绑定多个流程（如功能测试 + 疲劳测试），执行台按「产品 + 工站」列出全部候选 |
| `version` | 每次保存自动加 1 |
| `enabled` | 1 可用，0 停用 |
| `definition_json` | 编译规范化后的完整 JSON |
| `created_at` / `updated_at` | 创建和最后修改时间 |

脚本更新不是原地覆盖历史运行。`test_runs` 会额外保存启动时的 `script_snapshot_json`，所以脚本继续编辑不会改变旧报告。

### 6.3 `protocol_configs`：通讯项表

每个**通讯项**一行。内置通讯项每个协议一行（名字即协议类型），用户还可以为同一协议新建多个自定义通讯项（如两个串口各一项）：

- `name`：主键。内置项是 `serial`、`can`、`tcp` 等协议名；自定义项由系统生成，如 `serial_2`（流程的测试项用 `comm` 引用它）。
- `protocol`：所属的协议类型（驱动、字段定义按它取）。内置项等于 `name`。
- `label`：显示名。内置项为空时取协议类型的中文名；自定义项由用户填写（如“串口-主板”），同一类型下不能重名。
- `config_json`：这一项的全部连接参数与编解码配置（自定义项从该类型的默认值开始）。
- `updated_at`：最后保存时间。

老库升级：`initialize()` 自动补 `label` / `protocol` 两列，并把内置项的 `protocol` 填成名字；随后每项的已保存配置都与所属类型的默认值合并（`merge_protocol_config`），协议新增字段自动获得默认值。

这种设计便于增加驱动特定参数，不需要每加一个串口字段就修改数据库。

### 6.4 `settings`：工位与 MES 配置表

采用 `key + value_json`：

- `station_id`：终端默认工站，默认 `STATION-01`。生产执行台选中的测试工站即本次执行工站（扫码/开始经 `station` 参数传入），该配置作为执行台的默认选中项与“不限工站”流程的回退执行工站。
- `operator`：默认操作员。
- `sn_pattern`：SN 正则表达式。
- `auto_upload`：报告生成后是否自动上传 MES。
- `report_save_dir`：测试报告本地归档目录，默认 `reports`（数据目录下）。每次正式测试结束自动把报告存成 PDF 文件（`report_export.py` 用 reportlab 渲染，中文优先用系统字体、缺字体时退回内置 CID 字体），合格与不合格都保存：按「产品型号_SN_测试结束时间」命名（非法字符替换成下划线，同一秒重测追加 -2），分 PASS / FAIL 子目录存放；相对路径按数据目录解析，空 = 关闭。归档投递给独立的 `archive_pool` 线程（单 worker 串行写），写盘失败只记日志，不影响产线。
- `max_retests`：工位级失败复测次数上限，默认 3；0 表示失败后禁止复测。流程定义中的 `max_retests` 字段可针对单个流程覆盖该值（留空则跟随工位策略）。复测计次**按「SN + 流程」分别累计**（一个工站可以绑定多个流程，各流程的次数各算各的），数的是该流程下**未删除的报告**（管理员删除进回收站的那次不再计入，恢复后重新计入）；某个流程已有该 SN 的未删除 PASS 报告时，该流程禁止再测，但同一台产品仍可以接着测别的流程。MES 配置里的 `repeat_test_guard.enabled` 可以整体关掉这两条限制（任何 SN 可用任意流程反复测试）。
- `max_parallel_tests`：多工位并行的上限，默认 8（1–32）。全部工位同时 RUNNING 的运行总数（含调试）达到上限时，新测试的扫码预检直接提示、开始接口返回 409；与运行 INSERT 同事务检查，并发提交不会挤破上限。
- `flash_job_parallel`：烧录台同时执行的手动烧录任务数上限，默认 4（1–16）。LPC / ESP / SWD 类后端可多工位并行；CC2530 / 峰岹 / J-Link 独占本机烧录工具，同后端任务自动排队串行。
- `flash_stall_timeout_s`：烧录卡死判定秒数，默认 180（30–3600）——连续这么久没有进度回调就断开烧录器、把任务判失败（防厂商工具挂死拖死队列）。
- `auto_start`：扫码即测，默认 `false`。打开后扫码预检通过就直接开始测试。
- `aging_keep_days`：老化“通过”轮次记录的保留天数，默认 30；0 表示不清理。失败和手动停止的轮次一直保留到删除任务。
- `auto_backup` / `backup_interval_hours` / `backup_keep`：自动备份开关（默认开）、间隔小时（默认 24）、自动备份保留份数（默认 7）；手动备份不受份数限制。
- `audit_keep_days`：操作日志保留天数，默认 365；0 表示不清理。
- `mes`：MES 地址、方法、请求头、报文映射等完整 JSON，另含 `repeat_test_guard`（合格与复测总开关，`{enabled: true}` 缺省开启）与 `master_data` 主数据段（模式、产品/工站查询地址、列表路径、字段映射，见 `DEFAULT_MES_CONFIG`）。
- `auth_secret`：仅用于签名登录 Cookie 的本地随机密钥，不通过工位设置 API 返回。每次服务启动都会轮换该密钥，重启后所有已签发的登录 Cookie 失效，需重新登录。
- `update_auto_check`：在线更新后台自动向主服务端检查新版本，默认开（30 分钟一次；发现后自动下载，安装仍由管理员在「系统更新」页触发）。
- `firmware_components`：固件部件名单，固件仓「部件管理」可增删改名（种子值 `flasher.DEFAULT_FIRMWARE_COMPONENTS`）；是登记/筛选固件时部件下拉的数据源，「通用」是未指定部件的保留展示口径。
- `flash_bench_state`（内部键，不在 `DEFAULT_SETTINGS` 里、`GET /api/settings` 不返回）：烧录台工作台状态——每行的连接/固件/SN/参数、任务级烧录选项与各工位绑定的任务 ID（`row_job_ids`），单终端一份，切页/重启后恢复。

`GET /api/settings` 只返回 `DEFAULT_SETTINGS` 里的键（不含 `mes` 和 `auth_secret`）；`PUT /api/settings` 支持**部分更新**——请求体里的键都可选，只改带上的键，其余保持原值（系统设置页的“工位策略”和“备份策略”两张表单各提交自己那一部分）。

### 6.4.1 `users`：登录账号与角色

保存用户名、显示名称、`admin/engineer/operator` 角色、功能分配（`features` JSON 数组，NULL 时按角色默认功能）、随机盐、PBKDF2-HMAC-SHA256 密码哈希、启用状态和会话版本。修改或重置密码、启停账号会递增会话版本，使旧 Cookie 失效。默认账号只在首次初始化时创建，重启不会重置密码。数据库中不保存明文密码。

### 6.4.2 `mes_products` / `mes_stations`：产品与工站主数据

MES 是产品型号和工站编号的权威来源，测试系统本地缓存这两张表，断网也能扫码和执行：

| 字段 | 含义 |
| --- | --- |
| `code` | 产品型号 / 工站编号，主键 |
| `name` | 显示名称 |
| `spec` / `line` + `station_type` | 产品规格；工站所属产线与类型 |
| `source` | `mes`（同步而来）或 `local`（本地添加） |
| `enabled` | 1 启用，0 停用；同步时 MES 中消失的数据自动置 0，不物理删除 |
| `raw_json` | 同步时的原始报文，便于追溯映射问题 |
| `synced_at` | 最近一次由同步写入的时间 |

同步规则：以 MES 返回为准按 `code` upsert，`source='mes'`；本地添加的行（`source='local'`）同步时不受任何影响；同编号冲突时以 MES 数据覆盖。本地行可编辑、删除；MES 行只能启用/停用，不能本地删除或改名称。主数据为空时，脚本产品型号和工站保持原有自由文本模式，便于 demo 和离线使用。

### 6.5 `test_runs`：一次测试运行

关键字段：

- `id`：`run_` 加随机 UUID，主键。
- `sn`：关联产品。
- `product_model`：本次运行型号快照。
- `script_id`、`script_version`：脚本追溯。
- `script_snapshot_json`：本次实际执行脚本快照。
- `station`、`operator`：工位和操作员快照。
- `status`：`RUNNING`、`PASS` 或 `FAIL`。
- `current_item`：当前步骤 ID，供页面显示。
- `error`：执行器或系统异常。
- `debug`：单步调试运行标记（1 时复测统计排除本运行、定稿不生成报告）。
- `ask_on_fail`：生产执行台发起的运行置 1 时，测试项失败先弹「继续后续测试」问询（`kind=continue_ask`），操作员选继续则覆盖该步骤的 `on_fail=stop` 继续跑，选终止按人为终止收尾。
- `started_at`、`finished_at`：开始与完成时间。

部分唯一索引：

```sql
CREATE UNIQUE INDEX idx_active_station
ON test_runs(station) WHERE status = 'RUNNING';
```

它表示同一个工位最多只有一条 `RUNNING`，防止两个产品同时争用同一套硬件。

### 6.6 `test_items`：逐项测试明细

每条记录对应运行中的一个步骤：

- `run_id + item_id` 唯一，防止同一运行插入重复步骤。
- `sequence`：页面和报告中的执行顺序。
- `status`：`PENDING`、`RUNNING`、`PASS`、`FAIL`，默认 `PENDING`。屏蔽项在库里保持 `PENDING` 且 `skipped=1`，报告/运行详情里映射为 `SKIP`。
- `skipped`：流程里把该测试项设为 `disabled: true` 时为 1——没有执行，不计入报告 `passed/failed`（老库启动时自动补列，默认 0）。
- `expected`、`actual`：期望和实测值的文本形式。
- `message`：通过、失败、重试或未执行原因。
- `attempts`：实际执行次数，包含第一次，不只是额外重试次数。
- `details_json`：所有已执行断言的结构化明细。
- `prints_json`：「打印变量」动作的输出列表 `[{label, value, attempt}]`（老库启动时自动补列，默认 `[]`）。
- `started_at`、`finished_at`、`duration_ms`：步骤时间和耗时（调试运行的耗时从暂停结束、真正开始执行算起）。

前序步骤设置为 `stop` 且失败时，后续步骤会记录为 FAIL，消息为“前序测试失败，本项未执行”，从而保证报告中每项都明确是 PASS 或 FAIL。

v2 另外增加 `node_id`、`path` 和 `iteration`。`item_id` 表示一次实际执行的唯一路径，`node_id` 表示脚本中的逻辑节点；循环项通过路径中的迭代序号避免覆盖。v2 只记录实际到达的执行项，未选分支和未发生的迭代不创建记录。

### 6.7 `reports`：正式报告与回收站

最重要的约束：

```sql
run_id TEXT NOT NULL UNIQUE
report_no TEXT NOT NULL UNIQUE
```

分别保证：

- 一次运行只能生成一份报告。`sn` 上没有唯一约束——一个 SN 可以保留多份报告（每次测试含每次失败复测各一份，失败数据永不清除）；旧库启动时自动迁移去掉早期的 `sn` 唯一约束。
- 报告编号不能重复，可作为 MES 幂等键。

`script_id` 记录这份报告属于哪个流程（合格与复测按「SN + 流程」判定、扫码结果里的“查看已有报告”都靠它）；旧库启动时补列，并从每份报告的 `report_json.script.id` 回填，索引 `idx_reports_sn_script(sn, script_id)`。回填不到的老报告 `script_id` 为空，不计入任何流程的复测次数与合格判定。

**回收站**：`deleted_at`（删除时刻）和 `deleted_by`（删除人）非空表示报告在回收站里。管理员删除报告只是打标记，随时可恢复；回收站里的报告不计入复测次数、看板统计、MES 预览和 CSV 导出，对非管理员按“不存在”处理。只有「彻底删除 / 清空回收站」才真正删除数据——连同这次运行的 `test_runs` / `test_items` / `control_events` / `flash_records` 一起删（上传日志随外键级联删除），该 SN 没有其他引用时 `products` 记录一并删除。已上传到 MES 的数据不受本地删除影响。

其他字段保存产品、工位、操作员、脚本、状态、统计、完整 JSON、起止时间、耗时，以及 MES 状态：

- `PENDING`：待上传。
- `UPLOADING`：正在上传。
- `SUCCESS`：HTTP 上传成功。
- `FAILED`：上传失败，可重试。

`mes_attempts`、`mes_response`、`uploaded_at` 用于追溯上传次数、响应和成功时间。

### 6.8 `mes_upload_logs`：每次上传尝试

每次成功或失败都追加一行，不覆盖历史：

- `report_id`：对应报告。
- `attempt`：第几次尝试。
- `request_json`：实际发送报文。
- `success`：是否成功。
- `response`：MES 响应或异常。
- `created_at`：上传时间。

### 6.9 `control_events`：v2 控制事件

记录条件、并行、循环和子流程调用。字段包括节点 ID、名称、类型、执行路径、状态、JSON 明细和起止时间。状态为 RUNNING、TRUE、FALSE、PASS、FAIL 或 INTERRUPTED。条件 FALSE 是正常分支结果，不会误判为测试失败。启动时自动创建该表，并为旧 test_items 补充 v2 字段。

### 6.10 `flash_records`：固件烧录记录

每次 `flash` 动作执行（无论成败）追加一行，回答“哪个 SN 在什么时间烧了什么版本固件”：

- `run_id` / `item_path`：所属运行与测试项路径，运行删除时级联删除。
- `sn` / `station` / `operator`：产品、工位与操作员。
- `firmware_name` / `firmware_version` / `firmware_sha256`：固件名称、版本与入仓校验和。
- `backend`：烧录后端（simulator、esptool、pyocd、forge_writer、flashmagic、cc2530、jlink、external_tool）。
- `ok` / `message` / `duration_ms` / `details_json` / `finished_at`：结果、信息、耗时、结构化明细与完成时间。

运行详情 `/api/test-runs/{id}` 和正式报告 JSON 都会携带这些记录。

### 6.10.1 `flash_jobs`：烧录台任务

烧录台「开始烧录」逐行提交的独立任务（不依赖测试运行），与 `flash_records` 并行存在：任务完成（含失败）后仍写一条 `flash_records`（`run_id` 为空、`item_path` 为 `flash-job:<id>`），报告中心按 SN 可追溯。

- `profile` / `backend` / `manual`：按命名通道提交（`manual=0`）或行内手动任务（`manual=1`，串口等连接参数随任务存 `config_json`，不写进通道）。
- `options_json`：任务级烧录选项 `{erase, verify, reset, timeout_ms?}`，提交时已与默认值合并规范化；空 = 全走后端默认。行参数弹窗的「任务烧录选项」与 `POST /api/flash-jobs` 的 `options` 都落到这里。
- `firmware_name` / `firmware_id` / `firmware_version` / `firmware_sha256`：提交时钉住的固件版本条目 ID（执行按 ID 解析，老任务为空按名称回退），排队期间登记新版本/切换当前版本不偷换这一单要烧的内容。
- `sn` / `target` / `station` / `operator`：追溯字段；`status` 取 `QUEUED / RUNNING / OK / FAIL / CANCELLED`，`progress` 0–100，`details_json` 存进度明细（排队耗时 = `details.started_at` − 提交时间）。SN 留空时按 `AUTO-%06d` 自动编号。
- 并行：`_wait_slot()` 按设置 `flash_job_parallel`（默认 4）轮询槽位（0.3 秒一查，改配置即时生效）；后端独占资源（`cc2530:local` 等本机工具、同一串口）经通讯资源登记排队，天然串行。
- 取消：只能取消还在排队的任务（RUNNING 不支持中断，防半砖）；任务状态每次变化都会向主服务端同步一份快照（`enqueue_flash_job`）。

### 6.11 `aging_jobs` / `aging_channels` / `aging_cycles`：老化测试

老化任务建立时固化流程快照，通道和逐轮记录跟着任务走（删除任务时级联删除）：

- `aging_jobs`：一个老化任务。`steps_json` 是规范化的测试项快照（`extract_steps()` 的结果，每项只留 `id/name/protocol/comm/timeout_ms/retries/on_fail/actions`），`variables_json` 是流程变量，`config_json` 是老化参数（`scan_mode`、`interval_s`、`duration_minutes`、`max_cycles`、`fail_policy`、`fail_limit`、`metrics`）；`script_id/version/name` 记录流程来源。
- `aging_channels`：任务的一个通道，`(job_id, channel_no)` 为主键。`sn` 是绑定的产品 SN（不扫码模式为空），`comm_json` 是通讯项映射（流程里的通讯项名字 → 本通道实际用的通讯项名字），`status` 取 `IDLE / RUNNING / PASS / FAIL / STOPPED / ERROR / INTERRUPTED`，其余是累计（轮次、通过、失败、首个失败、运行时长）、最近一轮的监控变量（`last_values_json`）、统计（`stats_json`：每个变量的 min/max/sum/count）和测试项结果（`steps_json`）。`pid` 是通道子进程的进程号（拉起时写入，通道结束或被标为 INTERRUPTED 时清空）；“正在执行的测试项”只在内存里（`AgingManager._active`），接口返回时叠加。
- `aging_cycles`：每通道每轮一条——轮次号、SN、状态（`PASS / FAIL / STOPPED`）、开始时间、耗时、消息和监控变量（`values_json`）；失败和停止的轮次另存测试项明细（`steps_json`），通过的轮次只存数值，控制长时间老化的数据量。`sn` 上有索引，可按 SN 追溯。

### 6.11.1 `audit_logs`：操作日志

只增不改，由 `audit.py` 的 ASGI 中间件在响应发出后写入：

- `created_at`、`username`、`role`、`ip`：谁、何时、从哪个地址。
- `action`：操作名（`ACTION_LABELS` 把“方法 + 路由模板”翻译成中文，如“保存流程”“删除报告”；没列的接口按 `方法 路径` 显示）。
- `target`：操作对象——从路径参数和响应里摘出的标识 / 名称（流程名、报告编号、账号名、SN 等）。
- `detail_json`：路径参数与响应摘要，**不含请求体**（里面可能有密码），响应最多保留 16 KB。
- `status_code`、`success`：HTTP 状态与是否成功（2xx / 3xx 为成功）。

记录范围：所有改动数据的请求（POST / PUT / PATCH / DELETE；登录由登录接口自己记，含登录失败），以及已登录但功能不足被拦下的请求（403，记为“越权访问（已拒绝）”）。不记只读请求和高频的只读型 POST（扫码预检、组帧预览）。按 `audit_keep_days` 由后台维护清理。

### 6.12 表关系

```text
products 1 ──────── N test_runs
scripts  1 ──────── N test_runs
mes_products 1 ──── 0..N scripts（product_model 引用，非外键）
mes_stations 1 ──── 0..N scripts（station_code 引用，空串表示未绑定）
test_runs 1 ─────── N test_items
test_runs 1 ─────── N control_events
test_runs 1 ─────── N flash_records
test_runs 1 ─────── 0..1 reports
products 1 ─────── 0..N reports
reports  1 ─────── N mes_upload_logs
aging_jobs 1 ───── N aging_channels
aging_channels 1 ─ N aging_cycles
audit_logs（独立表，不与业务表建外键）
```

同一 SN 可能有“异常中断但未生成报告”的历史运行，也可以有多份报告（失败后复测）。能不能再开始新的运行由扫码预检决定：有未删除的 PASS 报告禁止，未删除的报告数达到“1 + 复测上限”禁止。

## 7. 后端逐文件、逐函数说明

## 7.1 `utils.py`：通用工具

### `utc_now()`

返回 UTC ISO 8601 时间，毫秒精度，以 `Z` 结尾。例如：

```text
2026-11-16T08:30:15.123Z
```

数据库统一存 UTC，前端 `formatTime()` 再转换为浏览器本地时间，避免服务器和浏览器时区不一致导致原始数据混乱。

### `new_id(prefix)`

使用 UUID4 生成无连字符随机 ID，并加业务前缀。例如 `run_...`、`report_...`。随机 ID 避免暴露连续业务量，也避免多线程生成主键冲突。

### `json_dumps(value)`

统一 JSON 序列化：

- `ensure_ascii=False`：中文不转换成 Unicode 转义。
- 紧凑分隔符：减少数据库存储和 HTTP 报文体积。
- `default=str`：无法直接序列化的对象退化为字符串。

### `resolve_path(context, path)`

按点号读取模板路径：

```text
sn
script.name
summary.total
registers.0
```

字典按 key 读取，列表允许数字下标。路径不存在时抛出 `KeyError`。

### `render_template(value, context)`

递归处理字典、数组和字符串中的 `${...}`：

- 字符串整体就是 `${items}` 时，保留原对象的数组类型。
- 字符串整体就是 `${duration_ms}` 时，保留数字类型。
- 嵌入文本时，例如 `"SN=${sn}"`，替换为字符串。
- 对象和数组嵌入普通字符串时，先转换为 JSON 文本。
- 未找到的完整占位符返回 `None`；嵌入文本中的未知占位符保留原文，便于排查配置。

该函数同时用于测试脚本变量和 MES 报文映射。

### `attachment_headers(filename, fallback="download")`

文件下载响应的 `Content-Disposition` 头：中文等非 ASCII 文件名按 RFC 5987 写成 `filename*=UTF-8''…`，同时给一个纯 ASCII 的 `filename="…"` 兜底（老浏览器和不支持 RFC 5987 的客户端用它）。Excel 导入模板下载用这个函数，文件名「测试流程导入模板.xlsx」在各浏览器里都能正确显示。

### `log_exception()`

后台任务（维护线程、老化监视线程等）出错时的统一出口：根 logger 已经有处理器（服务启动时 `config.configure_logging()` 装上的）就走 `logging` 记 ERROR 带堆栈，进控制台和日志文件；没有处理器（测试、`--check` 这类没启动服务的路径）时退回 `traceback.print_exc()` 输出到 stderr。

### `resolve_value(value, context)`

断言/条件专用的取值入口：字符串不含 `${` 且整体是裸变量路径（如 `voltage`、`flash_result.ok`）时，先在上下文中按 `resolve_path()` 解析；解析不到或含模板时回退 `render_template()`。因此断言里变量名可以省略 `${}`，字面量（`PASS`、`1.0.0`、中文文本）不受影响。

## 7.2 `compiler.py`：低代码脚本编译器

### 常量集合

- `SUPPORTED_PROTOCOLS`：后端允许执行的协议名。
- `ACTION_TYPES`：允许的动作类型共 17 种（`request`、`send`、`receive`、`execute`、`read_signals`、`set`、`calc`、`extract`、`probe_alloc`、`assert`、`sleep`、`flash`、`print`、`confirm`、`input`、`camera_view`、`ble_provision`）；`INPUT_MODES`（`auto` / `yes_no` / `number` / `text`）约束 input 弹窗形态。Excel 表格（`flow_table.py` 详细格式）支持全部 17 种动作无损往返（含 `probe_alloc`，以及 `confirm` / `input` 的 `detail` 折叠说明）。
- `EXTRACT_VALUE_TYPES`：「文本提数」存入变量的方式（`auto` / `number` / `text`）；`_validate_extract()` 校验`source` / `pattern` / `variable` 必填、正则合法、捕获组在范围内，并用 `utils.regex_backtracking_risk()` 拦下回溯量会失控的写法（判法见 [控制流说明](CONTROL_FLOW.md) 的「正则回溯检查」）。
- `ASSERT_OPERATORS`：允许的断言操作符。`regex` 的期望值同样要合法且没有回溯失控的写法（保存时拦下；执行时 `_regex_search()` 先看实际值长度和这个正则的安全长度，升级前存的流程里回溯量会失控的正则不去匹配）。
- `ID_PATTERN`：步骤 ID 规则，字母开头，最长 40 位。
- `VARIABLE_PATTERN`：变量名规则。
- `DEFAULT_SCRIPT`：首次启动创建的仿真演示流程。

默认流程包含 SN 绑定核验、固件版本、电源电压、产品功能自检四个测试项。

### `ScriptValidationError`

保存一组人类可读错误，而不是遇到第一个错误就停止。API 可以把所有问题一次返回给前端编辑器。

### `_number(value, label, errors, minimum, maximum)`

内部工具，检查数字范围并拒绝布尔值。用于超时、重试、接收长度等字段。

### `_validate_action(action, path, errors, protocol=None, comm=None, comm_configs=None)`

根据动作类型检查必填字段、编码、变量名、参数对象、正则表达式和区间格式。`protocol` 为所属测试项的协议类型，用于校验 CAN ID 这类协议专属设置；`comm` / `comm_configs` 为所选通讯项名字与配置（名字 → 配置），传入时校验 `read_signals` 勾选的信号在该通讯项目录（内置 + 自定义点表）里存在。`path` 类似：

```text
steps[2].actions[1].expected
```

工程师可以根据路径快速定位 JSON 中的问题。

`request` / `send` / `receive` 动作另外经过 `_validate_transfer()`：校验 `send_mode` / `receive_mode` 的取值（`send` 动作不能带响应解析、`receive` 动作不能带下发格式）、`codec` 覆盖项（按“十进制”复用 `validate_codec_config`，并拒绝未知键）、`frame`（`validate_frame_spec`，固定值会试算一次，提前暴露超范围 / 非整数）、`parse`（`validate_parse_spec`）、CAN ID（十进制或 `0x` 十六进制，≤ 0x1FFFFFFF）。选“结构化帧”时 `data` 可以不填；选 JSON 时 `data` 允许对象 / 数组。

`read_signals` 的 `signals` 是 1~64 个信号键名（重复项编译期去掉）。`signals.py` 是信号目录的唯一来源：`BUILTIN_SIGNALS["carvera"]` 内置 83 个信号（status/diagnose 的字段，坐标按轴拆开）；通讯项配置里的 `signals` 数组是自定义点表（request 指令 / execute 操作 + path 或 regex 取值）。`signal_catalog()` 给 API 和编译器用，`read_signals()` 给执行器用：按来源分组（同一 status/diagnose/指令只查一次）、path/regex 提取、`auto/number/text` 转换，任一信号取不到值抛 `SignalError`（带中文名与响应预览）。保存通讯配置时 `normalize_signals()` 校验键名唯一且不与内置重名、正则合法无灾难性回溯、path 与 regex 只能选一个。

### `_validate_comm(step, path, errors, comm_items)` 与 `iter_test_nodes(definition)`

`comm` 是测试项引用的通讯项名字：必须符合 `ID_PATTERN`；保存流程时（传入 `comm_items`：名字 → 协议类型）还必须存在且类型与 `protocol` 一致。不填表示用内置通讯项。`iter_test_nodes()` 遍历流程里的全部测试节点（v1 为各步骤，v2 含嵌套的分支、循环体和子流程），删除通讯项前用它检查是否被启用中的流程引用。

### `compile_script(source, comm_items=None, comm_configs=None)`

脚本唯一入口，主要步骤：

1. 深拷贝输入，避免校验过程修改调用者对象。
2. 检查 `schema_version`、名称、产品型号和变量对象。
3. 检查至少一个测试项，最多 100 项。
4. 逐项检查 ID 唯一性、协议、通讯项（`comm`）、超时、重试和失败策略。
5. 每项至少一个动作，最多 50 个动作。
6. 调用 `_validate_action()` 检查全部动作。
7. 有任何错误则抛出 `ScriptValidationError`。
8. 补齐默认值并返回规范化脚本。

`comm_items` 不传时（如初始化写入演示流程）只检查 `comm` 的名字格式。v2 控制流原样转交 `compile_control_script(source, comm_items)`。

这里不使用 `eval()` 或 `exec()`，因此测试工程师编写的是受控数据流，而不是可直接访问服务器文件和系统的 Python 程序。

### 流程级 `finish_actions`（`resolve_finish_actions()` / `_validate_finish_actions()`）与编译提醒 `lint_script()`

- `DEFAULT_FINISH_ACTIONS`：流程没写 `finish_actions` 且含 Carvera 测试项时的默认运行收尾三条——`spindle_off` / `laser_exit` / `ext_out_off`（M5 / M322 / M852）。
- `_first_carvera_comm(script)`：`iter_test_nodes()` 里第一个 `protocol == "carvera"` 的测试节点的 `comm`（没写就是内置项 `carvera`）；没有这样的节点返回空串。
- `resolve_finish_actions(script) -> (actions, comm)`：执行期取收尾动作的唯一出口（`executor._run_finish_actions()` 调用，见 7.6）。字段缺省 / `None` → 有 Carvera 通讯项时给默认三条的拷贝、否则空列表；`[]` → 空列表（显式不执行）；数组 → 原样返回。第二个返回值是动作没单独写 `comm` 时用的通讯项（没有时退回 `carvera`）。
- `_validate_finish_actions(script, errors, comm_items, comm_configs, firmware_resolver)`：v1 的 `compile_script()` 与 v2 的 `compile_control_script()` 在 `_normalize_max_retests()` 之后各调一次。`None` 从脚本里删掉；不是数组、超过 20 条、单条动作不合法（复用 `_validate_action()`，错误路径 `finish_actions[i] …`）、动作里显式写的 `comm` 不存在、类型落在 `CLEANUP_FORBIDDEN_TYPES`（`confirm` / `input` / `camera_view`，整场结束时自动执行、没人守着弹窗）里都报错；`[]` 原样保留。
- `lint_script(definition) -> list[str]`：**编译提醒**——纯启发式，不改脚本、不抛错，不改变 `valid` 的结论；定义不是字典时返回空列表。只看 `protocol == "carvera"` 且未屏蔽的测试节点（`iter_test_nodes()` 的范围：v1 各步骤，v2 含条件分支 / 并行分支 / 循环体 / 子流程），逐个测试节点的动作序列扫（屏蔽的动作跳过），维护一个“未等完的动作”`pending`（动作路径、说明、类别）：
  - 分类（`_lint_classify()`）：`execute` 的 `home` / `goto` / `jog` / `config_and_run`（`_LINT_MOTION_OPS`）与开关量操作（`_LINT_SWITCH_OPS`：照明 / 蜂鸣 / 吹气 / 集尘 / 风扇 / 外部输出 / 探针供电 / 倍率 / 工件坐标等）记为待落定（运动类 / 开关量类）；`send` / `request` 的 `data` 与 `execute(raw)` 的 `command` 按文本匹配（可多行，忽略 `;` 后的注释）——`_LINT_RAW_MOTION_RE`（`G0`~`G3` 可带 `G90` / `G91` / `G20` / `G21` 前缀、`G28`、`G92` / `G10`、`M496.x`、`$H`）优先，其次 `_LINT_RAW_SWITCH_RE`（`M7xx` / `M8xx` 开关、`M494.x`、`M322`~`M325`），只匹配到 `_LINT_RAW_READING_RE`（`?` / `diagnose` / `config-get`）的算读状态；`status` / `diagnose` / `config_get` / `read_signals`（`_LINT_READING_OPS`）是读状态；`wait_for` / `wait_motion` / `move` / `move_machine` / 换刀对刀探测类（驱动内部等到完成，`_LINT_WAITING_OPS`）与 `confirm` / `input` / `camera_view` / `flash` / `ble_provision`（`_LINT_SLOW_ACTION_TYPES`）返回时设备已落定，清掉 `pending`；`sleep` ≥ 2 秒全清、≥ 0.5 秒只清开关量类（回读滞后只有零点几秒，运动类不认短延时）。换刀 / 对刀 / `play` 这类驱动内部已等待完成的操作不算动作类指令；`home` 归待落定（进 `home` 会先等前面的运动停下，返回后自己去间隙位的移动又是后台的，所以它只是把前面的待落定换成自己，不清除）。
  - 待落定之后碰到读状态就报一条、同一个待落定只报一次；`pending` 沿**兄弟**节点往下带（上一步归零、下一步一上来就读状态同样读到旧值，提醒里写「上一步 `steps[2]` 的 home」），进条件分支与循环体时带进去（第一轮 / 所选分支的第一个节点看得到），条件、并行、循环之后不带出（不知道实际走了哪一支、跑了几轮），并行分支内部从空开始。
  - 文案与校验错误同一套路径写法（`steps[3].actions[5]：…`、`steps[0].then[1].actions[2]：…`、`subflows.x.steps[0].actions[1]：…`），前端 `locateError` 直接能解析；开关量类说明“真机回读滞后约 0.1~0.5 秒”并建议 `wait_for` 或延时 ≥ 0.5 秒，运动类说明“固件先回 ok、动作可能还在执行”并建议 `wait_for` / `wait_motion`。上限 `_LINT_MAX_WARNINGS`（50 条）。
  - 调用点：`app.py` 的 `validate_script()` 与 `hub/console.py` 的 `/scripts/validate`——对**提交的原始定义**跑（编译没过时提醒照样能出），编译通过与失败两种响应都带 `warnings`。保存接口（`POST` / `PUT /api/scripts`）不跑提醒，只在显式校验时给。

### `control_compiler.py`：v2 控制流编译

`compile_control_script(source, comm_items=None)` 是 `schema_version: 2` 流程的编译入口（`compile_script()` 按版本分派）。节点类型 `NODE_TYPES`：`test`（测试项，与 v1 步骤同构，动作和断言复用 `_validate_action()` 的规则）、`condition`（`condition` 是一条断言，`then` / `else` 是两段子节点序列）、`parallel`（2~8 个分支，`max_workers` 控制并发度）、`loop`（`count` 固定次数或 `while` 条件循环，都有 `max_iterations` 保险丝）、`subflow`（用 `call` 引用脚本级 `subflows` 字典里的子流程，`inputs` 传参）。编译期保证：

- 节点 ID 全局唯一：`_register_id()` 把主流程和全部子流程的 ID 放在一个集合里查重。
- 嵌套不超过 6 层、节点总数不超过 500：`_sequence()` 递归时用 `depth` 和计数器限制，防止失控的深层嵌套拖垮执行器。
- 子流程引用必须存在、没有循环调用、里面必须有测试节点：`_subflow_graph()` 建调用图，`_check_subflow_calls()` 沿调用链检测环，`_contains_test()` 兜住空子流程。
- 整个流程至少含一个 `test` 节点；流程级 `max_retests` 由 `_normalize_max_retests()` 校验（与 v1 共用），流程级 `finish_actions` 由 `_validate_finish_actions()` 校验（与 v1 共用，见上）。

详细的结构、字段与示例见 [控制流说明](CONTROL_FLOW.md)。

### `control_flow.py`：v2 控制流执行

`ControlFlowRunner` 是一次运行的控制流执行器（`TestExecutor._execute_run()` 对 v2 流程创建它并调用 `execute()`）：

- 变量上下文贯穿整个运行：流程变量 + 内置变量（`sn`、`station`、`operator`、`run_id`、`product_model`）+ 两个聚合入口 `branches`（并行分支的结果）和 `subflows`（子流程的结果）。循环体内另有 `iteration`（从 1 起）和 `iteration0`（从 0 起）。
- `_sequence()` 顺序执行一段节点序列，任一节点失败且 `on_fail = stop` 时中断；`_execute_node()` 按类型分派到 `_execute_test()`（复用 `TestExecutor._execute_actions()`）、`_execute_condition()`、`_execute_parallel()`、`_execute_loop()`、`_execute_subflow()`。
- 并行分支各用独立线程、独立的协议 / 烧录连接（串口这类硬件句柄不能跨线程共享），分支上下文深拷贝隔离，结果按分支 ID 回写主上下文；测试项序号由带锁的 `_next_sequence()` 发放，并发写入时仍然唯一。
- 控制节点每执行一次写一条 `control_events`（路径唯一，重试覆盖），供报告回放。

## 7.3 `database.py`：数据库访问层

### `Database.__init__(path=None)`

- 显式传入路径时使用该路径。
- 否则取数据目录下的 `testsystem.db`。数据目录经 `config.data_dir()` 解析（启动时登记的配置 > `TESTSYSTEM_DATA_DIR` > 配置文件 > 默认值），默认是程序目录的 `data/`（源码运行时是当前目录）。固件仓（`flasher.firmware_dir()`）同样从这里取，不再各自读环境变量。
- 自动创建父目录。

### `connect()`

每次创建新的 SQLite 连接，并设置：

- `row_factory=sqlite3.Row`：查询结果既能按索引，也能按列名读取。
- `PRAGMA foreign_keys=ON`：SQLite 默认不开外键，必须每个连接开启。
- `busy_timeout=15000`：锁竞争时最多等待 15 秒。
- 连接超时 15 秒。

### `session()`

上下文管理器，负责事务提交/回滚和最终关闭连接。`one()`、`all()`、`execute()` 等短操作使用它，避免 Windows 文件句柄残留。

### `initialize()`

启动时执行：

1. 设置 WAL。
2. 创建不存在的表和索引。
3. 用 `INSERT OR IGNORE` 写入各协议默认配置。
4. 写入工位和 MES 默认配置。
5. 只有脚本表为空时才创建默认仿真脚本。

已有配置不会因为服务重启而被默认值覆盖。

### `transaction()`

用于多步写入：

- `BEGIN IMMEDIATE` 提前获取写锁，避免关键检查与写入之间发生竞争。
- 正常结束提交。
- 任何异常回滚。
- 最终关闭连接。

扫码、启动测试、报告定稿和 MES 状态更新都依赖事务。

### `one()` / `all()`

参数化查询一行或多行。业务代码使用 `?` 占位符传参，不拼接用户输入，降低 SQL 注入风险。

### `execute()`

执行单行更新、插入或删除，返回受影响行数。

### `setting()` / `save_setting()`

读取和保存 JSON 设置。保存使用 SQLite UPSERT：键存在就更新，不存在就插入。

### `recover_interrupted_runs()`

服务重启时：

1. 找出仍为 `RUNNING` 的运行。
2. 将未完成的测试项标记为 FAIL，注明服务重启中断。
3. 将运行标记为 FAIL。
4. 不生成不完整正式报告。

由于还没有正式报告，该 SN 可以重新扫码测试。

## 7.4 `protocol_definitions.py`：协议元数据

### `field(...)`

生成一个前端配置字段的描述，包括：

- `key`：保存到 JSON 的键。
- `label`：页面中文名称。
- `type`：文本、数字、密码、下拉、复选框或 JSON。
- `default`：首次启动默认值。
- `required`：是否提示必填。
- `options`：下拉选项。
- `placeholder`：输入示例。

### `PROTOCOL_DEFINITIONS`

描述十种协议（仿真器、串口、CAN、TCP、WiFi、Carvera、Modbus、蓝牙、MQTT、J-Link）的名称、说明和配置字段。前端不是把每种协议表单写死，而是读取这些元数据动态生成页面。

### `DEFAULT_PROTOCOL_CONFIGS`

从字段默认值生成首次启动的配置 JSON，写入 `protocol_configs`。

增加协议字段时，通常只需要修改这里和对应适配器，前端表单会自动出现新字段。

### 通讯项摘要

`describe_comm_config(protocol, config)` 返回 `{connection, send, receive}` 三句话（如 `COM3 @ 115200`、`十进制 → uint16 · 大端 · ×10`），供流程编辑器显示所选通讯项；不返回原始配置，避免把 MQTT 密码带进摘要。不使用通用编解码的协议（Modbus、J-Link、Carvera）后两句为空串。

### `data_codec.py`：编解码与结构化帧

`encode_payload(data, config, legacy_encoding)` / `decode_payload(data, config, legacy_format)` 按配置转换单个动作的数据（文本 / 十进制 / JSON / HEX）；`data` 已是 `bytes` 时原样返回，内部格式 `raw` 原样返回字节。

- `CODEC_OVERRIDE_KEYS`：动作级可覆盖的配置键（`send_*` / `receive_*`，与通讯配置页同名）。`ACTION_SEND_MODES` / `ACTION_RECEIVE_MODES`：动作可选的下发 / 响应格式。
- `build_frame(frame, context)`：按字段表组帧。字段类型为数值（`uint8…float64`，可设字节序、缩放）、`hex`、`checksum`（累加和 / 异或 / CRC16 四种变体，CRC 复用 `carvera.crc16`；`from` 指定从第几字节算）、`length`（自 `from` 起的字节数）。`value` 支持 `${变量}`，变量未定义抛 `DataCodecError`。
- `parse_frame(data, spec)`：核对帧头与校验后，按字段表把响应解成 `{字段名: 数值, …, raw_hex}`；`offset` 为绝对字节位置，留空则紧接上一个字段。帧头 / 校验不符、字段越界都抛 `DataCodecError`（消息即失败原因）。
- `validate_frame_spec()` / `validate_parse_spec()`：保存流程时的预检。
- 缩放还原按十进制相乘（`_scaled_value`），避免 `123 × 0.1 = 12.300000000000001` 让“等于 12.3”的断言误判。

## 7.5 `protocols.py`：统一通讯适配层

### 通用辅助函数

`_as_int(value)`：同时接受数字和字符串，支持 `0x701` 这类十六进制输入。

`BaseProtocol.encode_data()` / `decode_data()` 调用 `data_codec.py`：

- `text`：按字符编码转换文本指令。
- `decimal`：用 `struct` 按 uint/int/float 类型和大小端转换十进制数值，支持多个值、偏移、长度和缩放。
- `json`：JSON 序列化或解析。
- `hex`：保留给旧动作和响应诊断使用，低代码新建动作不再提供 HEX 输入。

旧 `_encode()` / `_decode()` 以及动作中的 `encoding` 字段仅用于兼容既有脚本。新动作不带 `encoding` 时，执行器把 `None` 传给协议适配器，由该协议的 `send_*`、`receive_*` 配置决定实际格式。

**动作级覆盖项 `options`**：`send` / `receive` / `request` 末尾都有可选参数 `options`（None 或字典）。`BaseProtocol.encode_data()` / `decode_data()` 用 `_merged_config()` 把其中属于 `CODEC_OVERRIDE_KEYS` 的键（`send_type`、`receive_scale`…）盖到协议配置上，再交给 `data_codec`；CAN 另外从里面读 `can_id` / `response_id`。执行器按动作的 `send_mode` / `receive_mode` 组装 `options`（见 7.6），不填则为空、完全沿用通讯项配置。`BaseProtocol.request()` 在没有覆盖项时按旧参数形式调用 `send` / `receive`，兼容未加 `options` 形参的旧版子类。

### `ProtocolError`

协议层统一异常。执行器捕获后把它转成测试项失败原因，前端“测试连接”则显示具体连接错误。

### `BaseProtocol`

定义所有协议统一接口：

| 方法 | 作用 |
| --- | --- |
| `connect()` | 建立连接 |
| `close()` | 释放连接 |
| `send(data, encoding, options)` | 只发送 |
| `receive(timeout_ms, size, options)` | 只接收 |
| `request(data, encoding, timeout_ms, options)` | 默认组合 send + receive（`options` 同时作用于两端） |
| `execute(operation, params)` | 寄存器、内存等协议特定操作 |
| `test_connection()` | 页面连接测试 |

`encoding` 与 `options` 都可省略。执行器只依赖这个接口，不需要知道底层是串口还是网络。

### `SimulatorProtocol`

内置仿真产品：

- `set_context()` 注入当前 SN 等运行变量。
- `request()` 根据请求返回仿真响应，并模拟延迟。
- `send()` 模拟接受数据。
- `receive()` 返回默认响应。
- `execute()` 从 `values` 映射读取操作结果。

内置请求：

| 请求 | 默认响应 |
| --- | --- |
| `AT+SN?` | 当前运行 SN |
| `AT+VERSION?` | `1.0.0` |
| `AT+VOLTAGE?` | `12.0` |
| `AT+SELFTEST?` | `PASS` |

`responses` 可覆盖请求映射，例如把 `AT+VOLTAGE?` 改成 `13.5` 来验证 FAIL。`loopback=true` 时未匹配请求原样返回。

### `SerialProtocol`

- `connect()`：延迟导入 `serial`，按端口、波特率、数据位、校验、停止位打开串口（非阻塞模式，`timeout=0`）。
- `send()`：编码并写入，随后 `flush()`。
- `receive()`：读回一条完整应答（至多给定字节数）。收到数据后线上连续 `idle_gap_ms`（配置项“帧间隔”，默认 30 ms）没有新字节即认为一帧结束、立即返回；不能等满 `timeout_ms`——执行器把测试项的剩余时限作为 `request` 的超时传进来，读满超时会让同一测试项里后面的断言必然报“超过超时限制”。
- 读写实现约束：写串口之后不再改动串口配置。Windows 上 pyserial 给 `serial.timeout` 赋值会触发
  `SetCommState`，FTDI 驱动会把刚写入、尚未发完的字节丢弃（Carvera COM5 联机实测约 2/3 的请求
  因此没发到设备，表现为「设备响应超时」）；所以读超时统一由 `_read_serial()` 轮询非阻塞读实现，
  新增串口相关代码请沿用，不要直接给 `timeout` 赋值（回归用例见 `tests/test_serial_read_timing.py`）。
- `close()`：关闭串口。
- `test_connection()`：确认端口可打开。
- 自动重连：读写时句柄已被系统销毁（USB 选择性暂停/重新枚举等）则丢弃旧句柄，按
  `RECONNECT_DELAYS`（0.5s/1s/2s）退避重连并重发/续读一次；重连仍失败抛 `ProtocolError`，
  无需人工断开再连。Carvera 的 USB 串口传输（`_CarveraSerialIO`）同样具备该能力，
  重连事件写入通讯调试日志（手动控制页可见）。

真实 AT 设备通常需要 `\r\n` 结束符，应在脚本 `data` 中明确写出。

### `TcpProtocol`

- `connect()`：创建 TCP Client 并设置超时。
- `send()`：`sendall()` 保证全部字节提交给 socket。
- `receive()`：读取一次响应，处理超时和对端关闭。
- `close()`：关闭 socket。
- `test_connection()`：验证地址和端口可连接。

WiFi 复用该类，只额外保存 SSID 等追溯信息。它不负责修改 Windows 的 WiFi 连接。

### `CanProtocol`

- `connect()`：通过 `python-can` 打开指定接口和通道。
- `send()`：构造仲裁 ID、扩展帧、CAN FD 和数据字节；动作带了 `options.can_id` 就用它，否则用配置的 `arbitration_id`。
- `receive()`：在总超时内循环读取；按 `options.response_id`（其次配置 `response_id`）过滤其他帧。
- `close()`：关闭总线。

新流程的 CAN ID 和数据均按十进制编辑，默认按 `uint16 + 大端` 编解码，可在协议配置中修改。旧 HEX 动作仍可执行。实际 CANopen、UDS 等上层协议可在动作组合或新适配器中扩展，本类提供 CAN 帧收发基础。

### `ModbusProtocol`

- `connect()`：按 `mode` 创建 `ModbusTcpClient` 或 `ModbusSerialClient`。
- `execute()`：执行具体操作并统一处理 `isError()`。
- `close()`：释放客户端。

支持操作：

| operation | 返回 |
| --- | --- |
| `read_holding_registers` | 寄存器数组 |
| `read_input_registers` | 寄存器数组 |
| `read_coils` | 线圈布尔数组 |
| `read_discrete_inputs` | 离散输入布尔数组 |
| `write_register` | 成功时 `OK` |
| `write_coil` | 成功时 `OK` |

常用参数为 `address`、`count`、`value`，从站地址来自协议的 `unit_id`。

### `BluetoothProtocol`

面向 BLE GATT：

- `_run()`：把异步 bleak 调用转换为同步执行器可调用形式。
- `_request()`：连接设备、写特征、按需读特征，并关闭本次连接。
- `request()`：写入后读取。
- `send()`：只写入。
- `receive()`：只读取特征。
- `test_connection()`：确认 BLE 能连接。

经典蓝牙 SPP 不属于 GATT，应先在操作系统配对形成虚拟串口，然后使用 Serial 协议。

### `MqttProtocol`

- `connect()`：配置客户端 ID、账号、TLS，连接 Broker，启动网络循环并订阅响应主题。
- `send()`：向请求主题发布消息并等待发布完成。
- `receive()`：等待响应主题消息。
- `request()`：清空旧事件，发布请求，在超时内等待本次响应。
- `close()`：停止网络循环并断开。

响应通过线程锁和 `threading.Event` 在网络回调与测试线程之间传递。设备端必须把应答发布到配置的 `response_topic`。

### `JLinkProtocol`

- `connect()`：加载 J-Link DLL，选择 SWD/JTAG，按芯片型号和速率连接。
- `execute()`：执行调试器操作。
- `close()`：关闭设备。
- `test_connection()`：连接并读取 Core ID。

支持操作：

| operation | 参数 | 作用 |
| --- | --- | --- |
| `read_memory` | `address`、`size` | 读取内存，返回 HEX |
| `write_memory` | `address`、`data` | 写内存；data 可为数组或 HEX |
| `read_register` | `register` | 读寄存器 |
| `write_register` | `register`、`value` | 写寄存器 |
| `reset` / `halt` / `go` | 无 | 复位、暂停、运行 |

烧录算法、量产 Flash 下载和安全解锁需要按具体芯片进一步封装，不应把当前内存读写误认为完整烧录方案。

### `CarveraProtocol`

Carvera/Makera 雕刻机通讯规约（V0.16）：`0x8668` 帧头 + 长度 + 报文类型 + 数据 + CRC16 + `0x55AA` 帧尾，帧编解码与设备仿真在 `carvera.py`。

- `connect()`：按 `transport` 选择内置仿真（`CarveraDeviceSim`，无依赖）/ **USB 直连（`_CarveraUsbIO`）** / USB 串口 / WiFi TCP（默认 2222 端口，设备经 UDP 3333 广播地址）。
- **USB 直连（整机 MakeraZ1，`transport: "usb"`）**：整机的 MakeraZ1 (USB) 是 ESP32 TinyUSB 的厂商自定义接口（VID 303A / PID 4002、WinUSB、Class_FF），Windows 不会为它建 COM 口——所以串口自动识别不可能命中。该接口的 bulk 端点（接口 0，OUT `0x01` / IN `0x81`，64 字节包）上跑的就是同一套 0x8668 帧（现场联机实测：发 `?` 收到 0x81 状态帧）。`_CarveraUsbIO` 用 pyusb + `libusb_package` 自带的 libusb-1.0.dll 打开设备、`set_configuration`、`claim_interface`，写失败（设备重枚举/超时）自动重连重发；`usb_vid`/`usb_pid` 配置可覆盖默认值。设备被官方上位机（Makera Studio）占用时 `claim_interface` 报 Resource busy，驱动转成「被其他程序占用」。文件传输帧长按 USB 通道取 128（与串口一致）。资源键为 `usb:VID:PID`。
- **串口号自动识别**（`serial_ports.py`）：Carvera 串口的 `port` 可以留空——按串口描述/硬件 ID 里是否含 `Makera`/`Carvera` 找到设备对应的 COM 口（设备管理器里的 MakeraZ1）；识别到就优先用它（设备换 USB 口、COM 号变了也不用改配置），识别不到才用配置里显式的口；配置留空且没识别到时，`describe_serial_error()` 会带上本机串口列表。`_CarveraSerialIO._open()` 每次（重）连都重新识别，掉线重连能跟上 USB 重枚举；`comm_resources.resource_key()` 也按解析后的实际串口登记，两个“自动”通讯项仍互斥。`makera_usb_devices()` 用只读 WMI 查询列出名字含 Makera 的 USB 设备，供页面区分“设备在、但它不是串口”（提示改用 USB 直连）。
- `request()`：`?`/`diagnose` 返回解析后的状态/诊断字典；G/M 代码行等到固件分发器补充的终帧（通常为 `ok`）才返回；
  `version`、`time` 等返回 0x90 信息文本；`ls`/`mkdir`/`rm`/`mv`/`wlan` 为收集模式，把 0x83 信息帧按行拆开、
  聚合到 0x84 结束。设备以 `error`/`ALARM` 开头的应答、0x85 错误帧、0x91 告警帧一律按 `ProtocolError` 抛出。
- `send()`：单字节指令（`?` `!` `~` 0x18）走 0xA1 帧，其余走 0xA2 帧。
- `test_connection()`：连接并查询状态，返回机器运行状态。
- CRC16 变体由 `crc16_variant` 配置（已联机核对固件 1.0.9 实际使用 XMODEM，默认 `xmodem`，其余变体保留备用）。
- USB 串口联机实测（固件 1.0.9，FT4232H 四通道之一，2026-12-04）：状态查询应答 15~30 ms；设备只应答
  CRC 正确的完整帧，其它 CRC 变体不应答也无报错。若一帧在传输中被截断，设备端解析器会吞掉其后的请求
  再自行恢复（截在帧头 2 字节后：吞 1 个请求；截在 3 字节处：约再收 130 字节），期间表现为连续超时；
  向设备发送 `0x00` 填充无害，可让被截断的帧立即凑满而恢复。
- **摄像头实时画面**（A1S，不走 0x8668 帧、走 WiFi）：A1S 主板的 ESP32 模块直接驱动摄像头，实时流由它
  的 HTTP 服务提供——浏览器直连 `ws://<设备IP>:82/ws_video`，连上后发一条文本 `start_stream`，设备持续回
  **二进制 WebSocket 帧 = 完整 JPEG**（固件与设备内置 Web UI 的 `vlive` 通道，从固件
  `A1SFirmware-v0.0.12.0.0.8/Mainboard-flash.bin` 的字符串与内置 UI 代码逆向确认）；断开即停，新观众抢占
  旧观众。系统不代理该流：`camera_view` 动作在执行端解析设备 IP（动作 `host` → 通讯项 tcp 配置 →
  UDP 3333 广播发现，`executor._camera_target()`），把 `{host, port: 82, mode}` 放进交互描述，前端
  `CameraLiveView.vue` 直连拉流。`/ws_preview` 是 `/sd/videos` 录像回放通道，与实时画面无关。`camera_view` 员工确认后的自动留图与流程里单独使用的 `camera_snapshot` 操作共享 `capture_camera_snapshot()`：纯电脑侧拉流抓一帧 JPEG 原子保存到 `<data_dir>/camera_images/` 或指定 `save_dir`，不改动指令通道、不计算画质指标（画质分析在 Hub 入库时统一做）；运行收尾组包时把图片读成 base64 放进运行包 `images` 随报告上传。

**与 Carvera 固件 1.0.9 的对照结论**（固件源码 `CarveraFirmware-1.0.9` 逐文件对照 + 联机实测；回归用例见
`tests/test_carvera_firmware_compat.py`）。规约 V0.16 没写清楚或与固件不一致的地方，驱动一律按固件行为处理：

| 差异点 | 固件 1.0.9 的实际行为 | 驱动的处理 |
| --- | --- | --- |
| G/M 代码应答 | 各模块可能先打印若干 0x90 信息帧（如 M6 的 `Start atc…`、M220 的 `Speed factor…`），分发器最后统一补一行 `ok`/`error` | 等到终帧再返回（通常为 `ok`）；信息帧以 error/ALARM 开头即判失败 |
| 设备错误应答 | SimpleShell 回 `error:Unsupported command - xxx` 等 | 按 `ProtocolError` 抛出，不再当查询结果返回 |
| `!` / `~` | 不应答（`!` 后状态为 `Hold`） | 只发不等，用状态查询确认；状态没变则报错 |
| `time <ts>` | 只设置时钟，不应答 | 发完用 `time` 回读校验 |
| `$X` | 仅 HALT（状态 `Alarm`）时应答 `[Caution: Unlocked]\nok`，其余静默 | 先查状态：已锁定才等应答，否则只发不等 |
| `ls` | 多条目录项（`\r\n` 结尾）攒进同一个 0x83 帧，名称里的空格换成 `0x01`，日期 `YYYYMMDDhhmmss`；空目录只回结束帧 | 按行拆分、还原空格；空目录返回空列表 |
| `rm`/`mv`/`mkdir` 失败 | 0x85 的负载只是 `ok`，真正原因在相邻的 0x90（rm 在前，mv/mkdir 在后） | 把原因带进错误信息 |
| `wlan -d disconnect` | 不带 `-e` 时没有 0x84 结束帧 | 发 `wlan -d disconnect -e` |
| `config-get sd k` | 应答 `sd: k is set to v` / `is not in config`；无 SD 卡时不应答 | 解析句子格式；超时提示检查 SD 卡 |
| `config-set sd k v` | 应答 `sd: k has been set to v`，失败另有说明文字 | 成功归一为 `ok`，失败抛错 |
| `play` / `abort` / `reset` | 回固件原文（`Playing …` / `Aborted playing or paused file.` / `Rebooting machine in 3 seconds...`），不是 `ok` | 原样返回；断言请按原文写 |
| `play` 不应答的情形 | 未回零（此时固件打印 `ERROR:Machine has not been homed…` 并把机器置为 HALT）、处于 HALT 状态 | 超时信息里附带原因；play/config_and_run/download_file/upload_file 执行前先查状态，Alarm 时直接报「设备处于 Alarm 状态（停机原因）」并附解锁/回零指引 |
| HALT 时 Player 指令被静默丢弃 | `Player::on_console_line_received` 开头 `if is_halted(): return`——HALT 状态下 play/download/upload/abort 等全部**无应答**（连 0xB5 取消帧都不回） | play/config_and_run/download_file/upload_file 先做 HALT 预检（一次约 20ms 的状态查询），把真实原因报出来而不是等超时；状态帧 `H:` 停机原因代码已按固件 `Kernel.h` 枚举译成中文（前后端同一张表） |
| **新一代固件 play 成功时不应答**（A1S v0.0.13 / MakeraZ1 1.1.4 起的架构：ESP32 接管 SD，`download`/`upload`/`ls` 的 LPC1768 处理函数被清空成空函数，play 由 ESP32 打开文件后经 0xF1~0xF3 帧把 G 代码喂给 LPC1768） | 1.0.9 会回 `Playing <路径>`；新一代固件整个镜像里**没有 `Playing %s` 应答字符串**（反推自 A1S v0.0.13 固件包，2026-12-14），成功时一句不回；失败回错误帧（`Error:open file failed[P0]` 文件打不开、`ERROR:Machine has not been homed…` 未回零、`Currently printing…` 正在加工） | `play`/`config_and_run` 先等 1 秒收应答（错误帧/`Playing` 都在这个窗口内出现），静默则轮询状态确认：state→Run/Hold/… 报「加工已开始」，Alarm 报停机原因，一直 Idle 报「未开始加工（核对文件路径与回零）」——不再把"成功但不应答"误报成超时 |
| 新一代固件的文件传输/目录（ESP32 实现） | 握手仍是 0xB1(MD5)↔0xB2(摘要)+0xB3 序号帧（字符串反推），MD5 旁路文件 `.md5`、压缩缓存 `.lz` 布局不变；**`/sd` 就是卡根目录、没有机型 chroot**（2026-12-27 反汇编证实，旧「`/sd` = 卡上 `<机型>/` 文件夹」结论有误——`/sd/A1S` 等路径在固件里不存在，机型文件夹只是官方 TFcard 包的摆放习惯，详见 [A1S_TFCARD_UPGRADE.md](A1S_TFCARD_UPGRADE.md) §5）；驱动仍用 `/sd/gcodes/…` 即可，但**固件不会自动建上传目标的父目录**（只按需建 `.md5`/`.lz` 记录目录且 mkdir 非递归），空卡传 `/sd/gcodes/…` 前要先 `mkdir`；忙的文案是 `machine or file transfer busy`、`Other client is currently uploading/downloading files…`（传输槽独占，上次传输卡死会一直占着，需重启机器恢复） | 握手代码不变；HALT 预检 + 0xB5 原因透传已覆盖忙碌/占用的报错显示 |
| 文件传输 | `download`/`upload` 后设备不发 0xB0：先 0xB1（MD5）↔ 0xB2（摘要）握手，数据帧序号从 1 开始，下载帧长由设备决定（串口 128 / WiFi 8192）；传输出错后设备盲等 1 秒 | 按该握手实现；上位机出错时发 0xB5 取消帧并等待 1 秒再放下一条指令 |
| UDP 发现广播 | 4 个字段（名称,IP,TCP端口,busy），没有运行状态 | 4/5 字段都接受 |
| WiFi TCP | 客户端 10 秒无通讯即被设备断开 | 空闲超过 8 秒后的下一次发送先重连；发送失败重连一次 |
| `set_aux_mode` 的 vacuum / extout | A1S v0.0.13 起 `M331`/`M332`（.0）按机型生效：model 1 = 自动集尘，A1S/A1SATC = 自动外部输出模式；旧固件的 .3（外部输出）已取消，发 `M331.3` 回 `error:Unsupported command` | `vacuum` 与 `extout` 都发 `M331`/`M332`；blow/bed_clean/esd/mql/mql_prestart 发 .1/.2/.4/.5/.6 |
| **迟到/异步的结果行**（固件在 ok 之后才推的结果行，1.0.9 / 1.1.4 / A1S v0.0.13 一致） | M471 配对：ok 后等接收端回 `P` 行再打印 `WP PAIR SUCCESS!/TIMEOUT!`；M6T/M491/M495 等 ATC 脚本：ok 只是入队确认，`ATCHandler::on_main_loop` 逐步执行脚本（脚本行与各自 ok 打到控制台），结束时打印 `Done ATC`（中断 `Kernel is halted!` / `Abort from ATC`）；`$H`/G28：ok 后打印 `G28 means goto clearance position on CARVERA` 并去间隙位；abort 内部派发 M5 先出一帧 `ok` 再回终行，suspend/resume 先出进度行再出终行（`Suspended, resume to continue playing` / `Playing file resumed`，中断 `Aborted by halt` / `Suspend aborted by halt` / `Resume aborted by kill`） | 专项封装等异步终行：`probe_pair` 等 `WP PAIR…`（35s 窗口）；ATC 指令等 `Done ATC`（300s，`ATC_RESULT_WAIT_S`；无脚本入队标记时不干等；等到后再用 0.15s 短窗口吸收尾部 `0x90` 行，若出现 `Aborted by halt` / `error` / `ALARM` 等失败或中断行则抛错并并入回显，防 Studio 日志中 `Done ATC` 同毫秒紧跟错误的场景污染下一条指令；raw M321 触发的换刀以 NullStream 派发、没有起始标记行，改按 ok 后 5s 内有没有脚本行跟出来、状态有没有离开 Idle 判断）；`$H`/G28 收掉 G28 尾行（等不到放过）；abort/suspend/resume 等到终行返回；中断/ERROR 行按设备错误抛出 |
| 异步推送的 0x90 文本行 | 2.4G 无线探针接收端随时可能推 `WP voltage: […], start/end charging`、`WP power: […], addr: […]`、`RF Received Data`；Player 推 `Aborted by halt` / `Suspend cleared` / `Job restarted` / `Done printing file`；新代 play 的 `File size N`；ATC 的 `Done ATC` / `G28 means…` / `Kernel is halted!` | 等普通文本应答时跳过并记日志（`ASYNC_PUSH_PATTERNS`）；`get wp` 专门等到带地址的应答行（跳过 ok/无关行，`Probe Addr:[%u]` 与旧固件 `WP power: […], addr: [%u]` 都认）；`?` / `diagnose` 只认 0x81/0x82 帧，0x90 文本帧一律跳过继续等对应帧 |

固件 1.0.9 **没有实现**的规约指令（设备会回 `ok` 但不执行，或直接报不支持）：`sn-get`、`sys-time`、0xB7 加工文件查询
（`playing_file`）、蜂鸣器 M861/M862（`beep_on/off`）、延时录像 M951/M952（`timelapse_on/off`）、自动吹气/清台面/
静电清除 M331.1/.2/.4（`set_aux_mode` 的 blow/bed_clean/esd）。这些功能需要更新固件；用 1.0.9 做产测时不要把它们
写成会通过的断言。

固件侧还要注意：**不要发不带来源的 `config-get <key>`**——它要加载整份配置缓存，在没有 SD 卡的板子上会让固件挂死，
10 秒后被看门狗复位重启（联机实测）。驱动只发带 `sd` 的形式，手写 `raw` 指令时也要避免。没有 SD 卡时每次 `ls`
要等约 1.5 秒才回报目录错误；`reset` 之后数秒内设备不应答。

**真机的回读有滞后，而且滞后在固件侧**（A1SATC，固件 0.0.13.0.0.10，2026-12-19 逐条实测；`?` / `diagnose`
本身往返稳定 20ms、一问一答）：指令的 ok 回来之后，状态串 / 诊断串要过一会儿才反映——`M493.2` 的刀号、
`M32x` 的激光位、`G10 L20` 的工作坐标 20~140ms；照明、蜂鸣、主轴 / 电源风扇、扩展输出、吹气、探针供电 /
充电这类开关量 110~450ms（多数 290~320ms）。流程里「发指令 → 立刻读状态 → 断言」约一半概率读到旧值。
驱动兜了三处：`M493.2T<n>`（操作或 raw）、`laser_enter` / `laser_exit` / `laser_test_enter` /
`laser_test_exit` 等回读与期望一致再返回（最多 `READBACK_SETTLE_MS` = 3s，迟迟不刷新直接报错并带上最后读到
的值）；换刀 / 校准 / 调平类指令收到 `Done ATC` 后隔 0.2s 读两次、状态与刀号 / TLO 一致才返回
（`_settle_atc_readback`，内置仿真器状态即时生效所以不等）；`unlock` 容忍刚解锁时的滞后。其余开关量驱动
不代等，流程里一律用 `wait_for` 轮询（超时给到秒级），不要发完立即读。另：`diagnose` 的 `machinefan`
字段不反映 `M871`（实测 4s 内不变），机舱风扇状态用 `switch machinefan` 的文本回读（应答是即时的）。

**收尾屏障 `settle_device(timeout_ms, *, hard=False)`**（2026-12-27）：超时放弃等待不等于设备执行完了——测试项超时后上一条指令可能还在设备上跑，这时下发的收尾动作要么被 `_settle_unacked` 拦住不发、要么躺在固件接收缓冲里没有应答。测试项的 `cleanup_actions` 与整场运行的 `finish_actions` 之前先调它等一等（调用方见 7.6 的“收尾屏障与两级收尾动作”）：

- 只在“固件此刻不受理新指令”时等：归零（`HOME`）/ 换刀脚本（`TOOL`）进行中（`SETTLE_ALWAYS_BLOCKING`——归零由串口线程内联执行、换刀脚本在后台逐步执行，收尾动作发过去要么没应答要么插进脚本中间），或上一条指令还没回 ok（`_unacked_command` 非空）且状态仍忙（`_settle_blocking()`）。主轴旋转、规划器排空、SD 播放期间的 `Run` 控制台是空闲的，指令照常受理，不等。
- 每 `SETTLE_POLL_S`（0.1 秒）探测一次（`_settle_probe()` 走常规 `request(?)`，顺带把上一条迟到的 ok 收掉）。等满 `timeout_ms` 仍忙先发 `abort`（`_settle_abort()`：停 SD 播放；对归零、夹刀这类内联指令没有作用但无害）再留 `SETTLE_ABORT_GRACE_S`（3 秒）；仍不停时 `hard=True`（操作员终止 / 调试中止）经 `_settle_estop()` 下发实时急停 0x18 并等设备进 Alarm（最多 `SETTLE_ESTOP_WAIT_S`，2 秒），否则放弃等待交回收尾动作。
- 返回 `{"state", "pending", "waited_ms", "escalated", "settled"}`，任何情况不抛错：状态探测失败、等待中被 `CommandInterrupted` 打断都按 `settled=False` 返回。`BaseProtocol` 没有这个方法，其它协议的收尾直接跳过屏障。
- 流程编辑侧的配套是编译提醒 `compiler.lint_script()`（见 7.2）：把“动作类指令后紧跟读状态、中间没有等待”的位置在保存前指出来，避免流程自己制造“读到旧值”和“指令没执行完就进入下一项”。

内置仿真器（`CarveraDeviceSim`）的应答按上表的固件行为建模，仿真跑通的流程不会依赖规约里固件没实现的行为。

`execute()` 支持操作（覆盖规约 2.3~2.7 全部指令）：

| operation | 参数 | 作用 |
| --- | --- | --- |
| `status` / `diagnose` | 无 | 状态/诊断查询，返回结构化字典 |
| `version` / `sn` / `ftype` | 无 | 版本 / 出厂 SN（固件 1.0.9 不支持）/ 文件类型支持 |
| `model_info` / `sys_time_info` | 无 | 机型与运行时间（结构化字典；`sys-time` 固件 1.0.9 不支持） |
| `model` / `sys_time` | 无 | 裸文本操作：返回固件应答 `k v` 键值对的值部分（如机型名字符串），`execute` 下拉里与结构化版本并列 |
| `play` / `suspend` / `resume` / `abort` | `path`（play；`local_path` 可选，先上传本地文件到设备再加工） | 加工控制，返回固件原文（如 `Playing …`） |
| `estop` / `hold` / `resume_hold` | 无 | 急停 / Hold / 解除 Hold（`!` `~` 固件不应答，驱动用状态查询确认后返回 `ok`） |
| `unlock` / `reset` / `home` | 无 | 解除锁定（$X，仅 HALT 状态有应答；回读还报 Alarm 但其实已解锁时不再干等）/ 重启 MCU / 归零（$H） |
| `jog` | `axis`、`distance` | 点动轴（G91G0，只等到 ok，不等到位） |
| `move` | `axis`、`distance`、可选 `feed`（有则 G91G1 进给移动，无则 G91G0 快速移动）、`timeout_ms`、`poll_ms`、`tolerance` | 相对移动并等到位：先读初始机械坐标，再发移动指令等 ok，最后轮询状态到 Idle 且该轴到达目标（含报警/超时提示）；`distance` 不能为 0 |
| `move_machine` | `axis`、`position`（目标机械坐标 mm）、`feed`、`tolerance`（默认 0.1）、`timeout_ms`、`poll_ms` | 绝对机械坐标到位：读当前 `mpos` 自行计算相对差值，已处于目标容差内直接返回当前状态（不发零位移 G 代码），否则按差值走 `_move` 等到位；X/Y/Z 目标先按 TFcard 软限位（X −302~0、Y −212~0、Z −121~0）预检，越界直接报错不下发 |
| `wait_for` | `source`（status/diagnose）、`path`（如 `state`、`spindle.current`、`probe.probe`）、`operator`（equals/not_equals/between/gt/gte/lt/lte/contains/truthy/exists）、`expected`、`timeout_ms`、`poll_ms` | 轮询状态/诊断直到字段满足条件，返回满足时的完整快照（用于诊断回读滞后的开关量、主轴升速等） |
| `wait_motion` | `timeout_ms`、可选 `settle_ms`（默认 250）、`poll_ms`、`tolerance` | 等运动停止：先等运动开始，再轮询到状态 Idle 且相邻两次机械坐标一致（用于 home / goto 这类 ok 后才真正运动的指令） |
| `set_work_position` | `axis`、`value` | 设置轴工作坐标（G10L20P0） |
| `set_work_origin` | `x`、`y` | 设置工作原点（G10L2P0；固件 L2 语义是把 G54 X/Y 机械坐标偏移写为该值并存 EEPROM，所以要设 Anchor1 为原点应传回读的 `anchor1_x/y`，传 0,0 是设到机械零点） |
| `probe_work_origin` | `probe_height`、`tool_diameter` | XYZ 探测工作原点（M495.3） |
| `goto` | `target`（clearance/work_origin/anchor1/anchor2/path_origin）、`x`,`y` | Goto 定位（M496.1~.5） |
| `change_tool` / `drop_tool` / `calibrate_tool` / `set_tool_number` | `tool`（change/set：0~1000，或 8888 激光 / 9999 探针模式 / -1 卸刀·空刀，两个操作口径相同） | 换刀（M6Tn）/ 卸刀 / 校准刀长（M491）/ 指定刀号（M493.2）。`M493.2T<n>`（操作或 raw）应答后等 `?` 的刀号回读一致再返回；等到 `Done ATC` 的操作再等一次回读稳定（状态、刀号 / TLO 不再变化）才返回（见上文“回读滞后”） |
| `laser_enter` / `laser_exit` / `laser_test_enter` / `laser_test_exit` | 无 | 激光模式与测试模式（M321~M324）。**`laser_enter` 下发前先查状态，刀号不是 T8888 就先发 `M493.2T8888`**：固件在 M321 里附带下发 `M6T8888`，刀号不是 8888 时会排一段换刀脚本（手动换刀机型：松刀 → 等操作员按主按钮 → 夹刀 → 对刀测长，约 80s；测试中途终止后机器会一直卡在 Tool 状态等主按钮），刀号已是 8888 时 M6T 是空操作、M321 当即完成。已在激光模式时不再下发 M321（直接返回 ok）。`raw M321` 才是固件原行为：驱动在 ok 后观察 5s（`_wait_laser_atc`），见到脚本行 / 状态离开 Idle 就跟到 `Done ATC` 才返回 |
| `set_laser_power` | `percent`（10~100） | 激光输出比率（M325） |
| `probe_pair` / `probe_laser_on` | 无 | 无线探针配对 / 探针激光输出（M471/M472） |
| `probe_address` | `address`（可选，1~65534 安全地址；留空仅回读）、`timeout_ms`、`verify_receiver`（可选，默认 false） | 无线探针地址设置并回读校验：发 M470 S… 后轮询回读，固件按 16 位截断（`effective`/`wrapped`）。会拒发保留地址 0/0xFFFF 及低/高字节含 0x23(`#`)、0x0A、0x0D 的地址（`#` 会提前终止接收端 S 帧使其静默丢弃改址）。A1S 新固件 `get wp` 只读主板本地 RAM；`verify_receiver=true` 时额外等接收端 `S` 落盘后回报的 `WP power` 地址与期望一致才通过（返回 `receiver_address`/`receiver_response`） |
| `write_sn` | `sn`（必填，1~32 位非空格可打印 ASCII，支持 `${变量}`）、`timeout_ms`（默认 15000） | 走固件 `sn-set`/`sn-get` 写入并回读校验出厂 SN（ESP32 NVS `factory:machine_sn`，固件规则一次写入不可覆盖）：空机先 `sn-set` 再独立 `sn-get` 回读比对；机器内 SN 已等于目标直接通过（复测免重写）；已存其它非空 SN 拒绝覆盖并给核对提示。返回 `ok`/`expected`/`before`/`after`/`wrote`/`write_response`/`summary` |
| `set_machine_name` | `sn`（必填，取末尾 7 位数字作编号）、`write`（可选，默认 true；false 只计算不写配置）、`separator`（可选分隔符，默认 `_`；传 `-` 则生成 `Makera-A1SATC-<SN末7位>`）、`prefix`（可选自定义前缀，不含空白）、`timeout_ms` | 按规则生成/写入机器名：`atc.operating_mode=1`（或缺省回退判为 ATC）默认 `Makera_A1SATC_<SN末7位>`，`=0`（QTC）默认 `Makera_A1SQTC_<SN末7位>`；改 `separator`/`prefix` 即可换命名风格，无需改后端。机器名限 ≤26 字节以容纳蓝牙 `MK_` 广播名（≤29 字节）。`write=true` 执行 `config-set sd wifi.machine_name` 并 `config-get` 复核一致（SD 文件读写立即生效，ESP32 热点名与蓝牙广播名需断电重启整机后加载）；`write=false` 供蓝牙配网项独立核对应有目标名 |
| `probe_charge_test` | `timeout_ms`（默认 5000）、`sample_ms`（每轮采样窗口默认 300）、`attempts`（每阶段重试默认 4） | 无线探针充电开关 M841/M842 测试：每轮清滞留后下发并立即连读 `diagnose.probe_charge`，或由固件自动回执（`end charging` 反证已开、`start charging` 反证已关）避开 3.6/4.1V 滞环抢状态；结束恢复 M841 开充电。返回 `ok`/`on_verified`/`off_verified`/`on_detail`/`off_detail`/`on_samples`/`off_samples`/`probe_voltage`/`summary` |
| `vcal_wait` | `timeout_ms`、`poll_ms`（可选） | 摄像头标定自动判定：轮询 `VCalStatus` 并核对 `VCalStart` 后缓存/新到的 `VCAL succeeded`、`VCAL failed`/`cancelled` 终态行（运动状态轮询期间到达的异步结果行也已缓存），成功返回 `{state: "succeeded", response}`，失败或超时抛错 |
| `signal_check` | `path`（必填，`diagnose` 信号路径如 `probe.probe` / `limits.cover` / `probe.calib` / `estop` / `misc.ext_in`）、`baseline`、`active_value`、`timeout_ms`（默认 30000，2000~120000）、`poll_ms`（默认 50）、`hold_ms`（默认 200）、`release_hold_ms`（默认 100）、`baseline_ms`（默认 600）、`max_trigger_drops`（默认 6）、`max_transitions`（默认 30）、`check_halt`、`expect_halt_reason`（默认 13）、`label` | 一次人工动作的信号质量自动判定：同一窗口内自动抓「基线稳定 → 稳定触发 → 松开复位」，按基线占比 / 最短保持 / 触发掉回次数 / 总跳变次数拦截不触发、触点抖动与粘连不复位；`check_halt=True`（急停）另核对 `state=Alarm` 且 `H=expect_halt_reason`，复位后自动 `$X` 解锁回 Idle。返回 `ok=False` 不抛错（通讯断 / 参数错才抛），`reason` / `stage` 与采样统计供断言与打印 |
| `firmware_upgrade` | `firmware`（固件仓引用：名称 / `名称@版本` / `fw_` ID，校验 SHA-256 取 blob）、`target_version`、`package_path`（本地聚合包兼容写法，仅未填 `firmware` 时用）、`remote_path`（默认 `/sd/firmware.bin`）、`timeout_ms`（默认 600000，最小 120000） | 固件版本在线升级：版本已等于 `target_version` 直接返回 `upgraded=false`；不一致则上传聚合包到设备并显式发 `upgrade`，跨 ESP32 重启自动重连并轮询状态帧 `OTA:state,progress`（0 空闲/1 刷 ESP32/2 刷 LPC/3 失败/4 成功），最后独立回读 `version` 复核；返回 `ok`/`before_version`/`after_version`/`upgraded`/`reason`/`summary` |
| `monitor_motion` | `duration_ms`（默认 120000）、`require_running`（默认 true）、`start_timeout_ms`（默认 10000）、`poll_ms`（默认 1500）、`sample_every_ms`（进度快照默认 20000）、`stop_at_end`（默认 true）、`exit_check_led`（默认 true）、`stop_timeout_ms`（等 Idle 默认 45000） | 疲劳运行观测：定时查状态并记进度快照，一旦进 Alarm 立即返回 `ok=False` 与 `halt_reason`/中文原因（H=10 加工 Y 区 / 软限位、H=11 上盖打开等）；到点 `stop_at_end=true` 时发 `abort` 等回 Idle（`exit_check_led=true` 再发 `check_led off`）；**`stop_at_end=false` 只计时观测、不停机不关自检灯**（给后续人工判定后再停机关灯，`ok` 按未报警 / 未超时判）。返回 `ok`/`final_state`/`halt_reason`/`halt_text`/`checkpoints`/`reason`/`summary`/`elapsed_ms` |
| `write_local_file` | `path`（相对 `x_calidata` 目录的 `.txt` 相对路径）、`content` | 把标定结果文本写入本机 `data/x_calidata/` 下（`local_export_root` 可配根目录；路径沙箱限制在该目录内，防 `..`/绝对路径越界），UTF-8 编码、自动补末尾换行，返回 `{path, bytes}`。用于校准标定流程自动归档 M376 `Total Points` 到按 SN 分目录的 `x_calidata.txt` 及最新副本 |
| `set_feed_override` / `set_spindle_override` | `percent`（50~200） | 进给/转速倍率（M220/M223） |
| `set_aux_mode` | `feature`（vacuum/extout/blow/bed_clean/esd/mql/mql_prestart）、`enabled` | 自动功能开关（M331/M332 系列；vacuum 与 extout 都发 M331/M332，.0 按机型生效——A1S/A1SATC 为自动外部输出；blow .1 / bed_clean .2 / esd .4 / mql .5 / mql_prestart .6，其中 mql/mql_prestart 仅部分机型支持，blow/bed_clean/esd 固件 1.0.9 未实现） |
| `spindle_on` / `spindle_off` | `rpm`（0~15000，spindle_on） | 主轴开关（M3/M5，激光模式下 M3 为激光输出） |
| `spindle_speed` | `rpm`（0~30000）、`expected`（`[下限, 上限]`，留空按 ±5%）、`tolerance`（抖动容差，留空按目标 2%）、`samples`（默认 3）、`poll_ms`、`timeout_ms` | 发 M3 后轮询 `spindle.current` 直到连续 `samples` 次落在范围内且极差 ≤ tolerance（稳定后才判定，避免升速途中首次入区误判），返回稳定转速、抖动、首次入区耗时 `first_ms` 与稳定耗时 `stable_ms/stable_s` |
| `spindle_fan_on` / `spindle_fan_off` | `percent`（20~100） | 主轴风扇（M811/M812） |
| `vacuum_on` / `vacuum_off` | `percent`（0~100） | 内置集尘/电源风扇（M801/M802） |
| `machine_fan_on` / `machine_fan_off` | `percent`（0~100，machine_fan_on） | 机舱风扇（M871/M872，A1S v0.0.13）；`diagnose` 的 `machinefan` 字段不反映它，要回读状态用 `raw` 发 `switch machinefan`（应答即时） |
| `light_on` / `light_off` / `air_blow_on` / `air_blow_off` / `beep_on` / `beep_off` | 无 | 照明（M821/M822）/ 吹气（M7/M9）/ 蜂鸣器（M861/M862，固件 1.0.9 未实现） |
| `tool_sensor_power_on` / `tool_sensor_power_off` / `wp_change_power_on` / `wp_change_power_off` | 无 | ToolSensorPWR（M831/M832）/ WPChangePWR（M841/M842） |
| `ext_out_on` / `ext_out_off` | `percent`（0~100，ext_out_on） | 外部输出（M851/M852） |
| `timelapse_on` / `timelapse_off` | 无 | 加工自动延时录像（M951/M952，固件 1.0.9 未实现） |
| `clear_leveling` | 无 | 清除调平数据（M370） |
| `do_margin` | `x`,`y`（`scan_margin`+`xmax`,`ymax` 可选） | 扫描加工边界（M495…P1/CiDj） |
| `do_zprobe` | `x`,`y`,`probe_x`,`probe_y` | Z 轴高度探测（M495…OiFj） |
| `do_leveling` | `x`,`y`,`width`,`height`,`x_points`,`y_points`,`clearance` | 自动调平（M495…O0F0AaBbIiJjHh） |
| `config_and_run` | `path`,`x`,`y` + 可选 `local_path`（先上传本地文件）与 scan_margin/z_probe/leveling 组 | buffer 预置 + play（Config and Run，规约 3.5） |
| `sync_time` / `query_time` | `timestamp` 可选 | 时间同步（返回下发值与设备回读值）/ 查询机器时间 |
| `config_set` / `config_get` / `config_restore` / `config_default` | `key`,`value`（set/get） | Config 参数读写与恢复（规约 2.7；`config_get` 返回参数值，不存在则报错） |
| `list_files` / `mkdir` / `remove` / `rename` | `path` / `src`,`dst` | SD 卡目录管理 |
| `wifi_scan` / `wifi_connect` / `wifi_disconnect` | `ssid`,`password` | WiFi 配网 |
| `wifi_ap_info` | `ssid`、`timeout_ms` 可选 | 在设备 `wlan -e` 扫描结果里按名称找热点并返回信息（`found`/`rssi`/`auth`/`connected`/`scan_count`/`message`），找不到不抛错（`found=False`）；**设备扫不到自己的热点**（ESP32 的 STA 收不到自己 SoftAP 的 beacon，真机实测），用于找别的热点（如产线测试热点 `MakerA_Test`——id=13 功能测试的 47 项） |
| `host_wifi_ap_info` | `ssid`、`timeout_ms` 可选 | **电脑的无线网卡**扫描并按名称找热点（Windows Native WiFi API：触发扫描 + 轮询，真实 dBm），返回 `found`/`rssi`/`rssi_estimated`/`signal_pct`/`bssid`/`channel`/`band`/`auth`/`scan_count`/`message`，找不到不抛错——供流程断言**机器自身热点**（名称 = `wifi.machine_name`）的信号强度；仿真传输下按仿真器机器名模拟扫到，详见 [WIFI.md](WIFI.md) §4.2 |
| `host_wifi_connect` | `ssid`（必填）、`password`（留空=开放热点）、`timeout_ms`（默认 20000）、`ip_prefix`（默认 `192.168.4.`）、`interface` 可选 | 电脑自动连机器热点（把员工手动点 WiFi 自动化）：生成并写入 Windows WLAN 配置文件 → `netsh wlan connect` → 轮询 WLAN API 当前连接与 `ipconfig`，连上目标热点且本机拿到 `192.168.4.x` 地址才返回 `{connected, already, ssid, ip, profile, interface, signal_quality, bssid, elapsed_ms, message}`，超时抛「电脑连接 WiFi 热点失败：…」（带最后状态/本机地址/可见热点）；纯电脑侧、不依赖设备链路；只支持 Windows；仿真下按 `ap_enabled`/`active_ap_ssid` 校验，名称不符或 AP 关闭报错，详见 [WIFI.md](WIFI.md) §4.3 |
| `ble_scan` | `device_name`（可选，机器名或完整 `MK_` 广播名；留空扫任意 Makera 设备）、`timeout_ms`（默认 15000）、`scan_window_ms`（默认 5000）、`poll_ms`（默认 300）、`min_rssi`（默认 -100） | 电脑侧蓝牙扫描目标广播名（验证改名后 `MK_` 新名真的在广播）：轮询到找到或超时，找不到不抛错（`found=False`，`message` 带附近扫到的 Makera 广播名，便于识别「还是旧蓝牙名」）；返回 `found`/`target`/`device_name`/`address`/`rssi`/`nearby_names`/`elapsed_ms`/`message`。仿真传输下按仿真器当前 `ble_broadcast_name`（未锁定取 `wifi.machine_name`）模拟，详见 [WIFI.md](WIFI.md) / [BLUFI.md](BLUFI.md) |
| `softap_refresh` | `timeout_ms`（单步默认 8000）、`quiet_ms`（默认 200）、`settle_ms`（默认 600）、`force`（可选） | USB/串口链路下用 `ap disable` → `ap enable` 免断电刷新机器热点 SSID（立即按当前 `wifi.machine_name` 生效）；当前正走 WiFi TCP 时拒绝（会自断链路，除非 `force=true`）；返回 `{ok, ssid, disable_reply, enable_reply, message}` |
| `switch_transport` | `transport`（=tcp）、`match_name`、`host`、`tcp_port`、`timeout_ms` 可选 | 测试中段切换上位机链路（串口 → WiFi TCP）：host 留空先听 UDP 3333 广播发现，`match_name` 填机器名时按广播名精确匹配（匹配不到不连广播里的其它设备，退回通讯项配置地址——防止电脑同时连工厂网时切到别家机器）；多台无 match_name 报错要求明确 IP，切换后发一次状态探测验证，无应答按错误抛出；当前传输层为内置仿真时只记录参数不切链路（流程可继续走完后续项） |
| `camera_snapshot` | `host`（默认 192.168.4.1）、`port`（默认 82）、`sn`（取后 7 位命名）或 `filename`、`save_dir`（默认数据目录 `camera_images`）、`skip_frames`（默认 1）、`min_bytes`（默认 512）、`timeout_ms`（默认 15000）、`open_file`（默认 true，仿真不弹窗） | 纯电脑侧走设备 WiFi 摄像头流（`ws://host:82/ws_video`）抓一帧 JPEG，原子保存到本机（不占用串口 / TCP 指令通道）；返回 `ok`/`path`/`dir`/`filename`/`bytes`/`width`/`height`/`frames_seen`/`host`/`port`/`opened`/`message`。`camera_view` 员工确认后的自动抓图复用同一实现（见人工交互一节） |
| `playing_file` | 无 | 当前加工文件路径与 MD5（0xB7，固件 1.0.9 未实现） |
| `download_file` / `upload_file` | `path`、`local_path`、`timeout_ms` 可选 | 文件传输（0xB1~0xB6，MD5 握手、序号从 1 起，出错发取消帧）。`download_file` 的 `path` 必须是具体文件（目录路径报错）；`local_path` 指向目录时自动补远端文件名；超时错误附带当前阶段与期间收到的设备文本；手动页文件模式下拉只列文件，下载/上传默认单帧超时 30000 ms |
| `tfcard_check` | `path`（默认 /sd）、`timeout_ms`（默认 8000）可选 | TF 卡快速检测：对目标目录发 `ls`，可读即 `ok=True`（**已格式化的空卡返回空目录也算通过**）；未插卡/未格式化 FAT32 时归一成 `ok=False` + 中文原因（固件 `format_if_mount_failed=0` 不会自动格式化裸卡，需人工格式化后插回，见 [A1S_TFCARD_UPGRADE.md](A1S_TFCARD_UPGRADE.md) §5）。空卡场景在固件升级后、TF 整包上传前排一项快速失败；`upload_tfcard_bundle` 建目录前也会自动做同样检测 |
| `discover` | `timeout_ms` 可选 | 监听 UDP 3333 广播发现设备 |
| `raw` | `command`、可选 `include_info`（G/M 代码把终帧前的信息行与 ok 一并返回）、`timeout_ms` | 透传任意文本指令 |
| `raw_frame` | `frame`（完整帧 HEX 文本） | 手动控制「下发指令」HEX 模式：输入的就是下位机接收的字节（0x8668 帧），下发前按当前 CRC16 变体解析校验（坏帧报错不进设备），下发后收集应答帧 |

### 工厂和目录

- `PROTOCOL_CLASSES`：协议名到实现类的映射；`wifi` 映射到 `TcpProtocol`。
- `DRIVER_MODULES`：协议对应的 Python 模块，用于页面显示驱动是否可用。
- `create_protocol(name, config)`：根据名称创建适配器，未知名称抛出异常。
- `protocol_catalog()`：合并协议元数据和驱动可用状态，供 `/api/protocols` 返回。

## 7.6 `executor.py`：测试执行核心

### `StepFailure`

测试步骤失败时抛出，除了错误消息，还携带：

- `actual`：失败时实际值。
- `expected`：失败时期望值。
- `assertions`：失败前已经产生的断言明细。

这样即使失败发生在中间动作，也能保留足够上下文。

### `_text(value)`

把任意结果转换为数据库可保存的文本：字典和列表转换为 JSON，`None` 转为空字符串，其他值转为字符串。

完整类型仍保留在断言 `details_json` 中，因此页面显示简洁，报告明细仍可追溯。

### `_elapsed_ms(started_at)`

根据 UTC 开始时间计算总耗时，返回非负整数毫秒。

### `_assert(actual, operator, expected)`

所有断言的唯一实现：

| 操作符 | 含义 |
| --- | --- |
| `equals` / `not_equals` | 等于 / 不等于 |
| `contains` / `not_contains` | 字符串包含或容器包含 / 相反 |
| `regex` | Python 正则搜索。回溯量会失控的写法不去匹配（抛 `ValueError`，按“断言数据无法比较”失败）：指数级的一律不匹配，回溯量偏大的只在这个正则的安全长度以内匹配（`utils.regex_safe_length`）；实际值超过 `REGEX_ASSERT_MAX_CHARS`（5000）个字符同样按失败处理——正则匹配期间占着 GIL，卡住的是整个服务 |
| `gt` / `gte` / `lt` / `lte` | 转浮点数后比较大小 |
| `between` | `下限 <= 实际值 <= 上限`，闭区间 |
| `truthy` | 真值判断 |
| `exists` | 不是 `None` 且不是空字符串 |

数字转换失败、区间长度错误或数据类型不支持时，由上层转成明确测试失败，而不是让服务进程退出。

### `TestExecutor.__init__()`

保存数据库实例，并初始化**运行线程登记表** `_run_threads`（run_id → 独立工作线程）与登记锁。每次运行起一个独立线程：**不同工位的运行并行执行**，同一工位的串行由数据库唯一索引（`idx_active_station`）+ app 层事务内复检保证，串口等硬件互斥由通讯资源登记（`comm_resources`）保证——所以线程数天然有界（同时 RUNNING 的运行数 ≤ 工位数，且受工位策略 `max_parallel_tests` 上限约束），不需要线程池排队。同时初始化调试会话表 `debug_sessions`（run_id → `_DebugSession`）、已结束调试运行的最终状态缓存 `debug_history`（最多保留 `DEBUG_HISTORY_LIMIT`=32 个运行）与保护锁。MES 自动上传仍是独立单线程池（上传慢不占执行线程，多台测完的上传按顺序排队）。

### `DebugAborted` / `_DebugSession`

单步调试支持 v1 步骤式与 v2 控制流：`_DebugSession` 保存断点集合、执行范围（`start_mode`：`breakpoint` 断点单步 / `only` 只执行 target / `from` 从 target 开始）、单步/继续模式、命令事件、最近一次变量快照和累计的打印输出 `prints`；断点模式起步 `mode=step`（第一个测试项前即暂停），`only`/`from` 不暂停。v2 的测试项在执行时才登记，检查点在 `ControlFlowRunner._execute_test` 里、登记之前；断点/目标按测试节点 ID 匹配，循环/子流程里同一节点每次执行都会命中。`from` 在开始执行时按流程顺序静态收集 target 之前的测试节点 ID（`skip_ids`，并行按分支顺序、循环展开一次、子流程按调用位置展开），`_execute_test` 里跳过；第一次执行到 target 时清空跳过集合。`only` 由 `ControlFlowRunner._execute_only_target()` 直接定位节点执行，不跑外层条件/循环，因此目标在条件不成立的分支里也会执行。并行分支会在各自线程走到检查点，`pause_gate` 串行化暂停（同一时刻只有一个测试项等在暂停点上），中止后 `aborted` 让排在后面的分支直接退出。`DebugAborted` 在调试中止时抛出，按 `_run_safely` 的 `DebugAborted` 分支收尾（正在执行的测试项记「调试已手动中止」，调试运行不生成报告）。单步粒度由 `step_unit`（`item` 按测试项 / `action` 按动作）决定：`step_action` 命令切到 `action`、`step` 切回 `item`；`pausable` 标记这次调试有没有暂停点（断点模式恒有；`only`/`from` 以 `action` 粒度启动时才有，否则执行完自动结束、只受理 `stop`）；`action_breakpoints` 是动作断点（`节点ID#动作序号`，序号与该节点 `actions` 的下标一致）。

变量快照有两个更新点：暂停时写入该测试项 / 动作**执行前**的变量（按动作单步时每个动作前都停，看到的正是上一个动作执行后的值；`action_results` 另带本次尝试里已执行动作的结果摘要）；每个测试项执行完（无论成败）再刷新为**执行后**的变量，并把该项的打印输出（带测试项名）追加到 `prints`。因此断言失败、运行就此结束时，弹窗里看到的是执行后的值而不是空对象。

### `start_debug(run_id, breakpoints, start_mode, target, step_unit, action_breakpoints)` / `debug_command(run_id, command)` / `debug_state(run_id, include_actions)`

- `start_debug()`：提交执行前注册调试会话，保证执行线程起步即见会话；`start_mode` / `target` 指定执行范围（默认 `breakpoint`，`only` 只执行 target、`from` 从 target 往后执行）；`step_unit`（`item` / `action`）是「单步」的初始粒度，`action_breakpoints` 是动作断点——`only`/`from` 以 `action` 粒度启动时会话带 `pausable`，同样有测试项边界与动作级的暂停点。
- `debug_command()`：API 线程下发 `continue`（到下一断点——测试项断点或动作断点）/`step`（下一测试项，整项）/`step_action`（下一动作）/`stop`（中止）；返回是否受理（不受理时接口回 409）。暂停中的命令（含 `stop`）只在**上一条命令已被执行线程取走**时受理：会话里只放得下一条命令，这时再受理等于让后到的把先到的覆盖掉。运行中（不在暂停点）的 `stop` 随时受理：直接置 `aborted`，执行线程在**动作边界与 sleep 分段之间**抛 `DebugAborted` 立即退出——中止不再等当前测试项跑完（2 分钟观测项里点中止马上停），只有正在阻塞的单步设备通讯要等它返回/超时后才退出；并唤醒可能正等员工操作的人工交互。中止检查经 `_debug_abort_guard()` 传入 `_execute_actions`/`_sleep`（v1 与 v2 控制流同一条通道，与老化通道的 `cancel` 参数并存）。被中止时正在执行的测试项按 FAIL 落库（message「调试已手动中止」），没轮到的项注明未执行（`_run_safely` 的 `DebugAborted` 分支）。
- `debug_state()`：运行详情附带暂停位置（`paused_at` 节点 ID + `paused_action` 动作序号，`None` 表示停在测试项边界）、模式、单步粒度 `step_unit`、有没有暂停点 `pausable`、执行范围（`start_mode`/`target`/`target_done`）、测试项 / 动作断点、变量快照与打印输出 `prints`，以及 `finished`；`include_actions=True`（只有带「流程编排」权限的调用方传）时另带最近进入的测试项 `actions_at` / `actions`（动作列表，取自脚本快照）与已执行动作的结果摘要 `action_results`。运行进行中取活动会话；运行结束后由 `_remember_debug()` 把最终状态存入 `debug_history`（`finished=True`、`paused=False`），所以调试结束后仍可查看，而调试命令不再受理（409）。非调试运行返回 `None`。

### `_debug_checkpoint(session, run_id, step, context, action_index=None, results=None)`

调试检查点，返回（是否真的暂停过, 暂停等待的毫秒数）。`action_index` 为 `None` 时是**测试项边界**（整个测试项开始前；v1 在 `_execute_run`、v2 在 `_execute_test` 登记 RUNNING 之前调用，只对有暂停点的会话 `pausable` 调用）：单步模式或命中测试项断点时置暂停状态、保存变量快照、更新 `current_item`，阻塞等待调试命令。`action_index` 为动作序号时是**动作之前**（只由 `_execute_actions` 在单步粒度为 `action`、或带动作断点的会话里对每个没屏蔽的动作调用）：单步模式且 `step_unit == "action"`，或命中该动作的断点时暂停。`stop` 抛 `DebugAborted`，`step` / `step_action` / `continue` 切换模式与粒度后继续执行。

停在测试项边界的暂停就是“第 1 个动作之前”：边界暂停过之后，调用方给首次尝试的 `_execute_actions()` 传 `debug_skip_first=True`，跳过第 1 个动作前的重复暂停（自动重试从第 1 个动作重新开始，不跳过）。暂停等待的时间由 `_execute_actions()` 从测试项 `timeout_ms` 预算和落库的 `duration_ms` 里扣除（同人工交互的等待），停下来看多久变量都不会判超时；测试项的 `started_at` 也是在边界暂停结束、真正开始执行时才写。

醒来后“取命令、清事件、解除暂停”三步在 `_debug_lock` 里一次做完，和 `debug_command()` 是同一把锁——不这样做的话，一条命令可能在“读完旧命令、还没清事件”的空隙里被受理，它置起的事件随即被清掉：接口返回“已受理”，命令却永远不被执行，运行就停在下一个测试项再也不动。**中止检查与“标记暂停”也在同一把锁里**：运行中点「中止」走的是直接置 `aborted` 的路径（不置唤醒事件），中止若落在“检查完 `aborted`、还没标记暂停”的空隙里，执行线程会睡进一个等不到命令的暂停点、工位一直被占着（开始调试后立刻关窗口就会撞上）。调试运行全局只允许一个（开始接口 409 拦第二台），暂停中的调试不影响其他工位的正式测试。

### `submit(run_id)`

把已写入数据库的运行提交到后台线程。HTTP 请求可以立即返回运行 ID，前端随后轮询状态。

### `shutdown()`

先标记不再受理新运行，再把所有暂停中的调试会话按中止唤醒，然后等待全部运行线程结束（每次运行一个独立线程，没有排队任务），避免退出时数据库连接和硬件线程交叉关闭。

### `_protocol(name, cache, context)`

`name` 是测试项的通讯项名字（`step.comm`，没填时为 `step.protocol` 即内置项）。

- 第一次使用某个通讯项时，从数据库读取它的 `protocol` 与配置，按 `protocol` 类型调用 `create_protocol()`；通讯项已被删除时抛 `ProtocolError`，提示到流程编排里重新选择。
- 在一次运行内按通讯项缓存协议实例，多个步骤可以复用连接（两个串口通讯项就是两条连接）。
- 如果是仿真器，更新当前 SN 等上下文。
- 运行结束后统一关闭缓存中的所有协议。

### `_execute_actions(step, context, protocols, flashers, on_progress, item_path, prints, attempt, cancel=None, timing=None, abort=None, debug_skip_first=False)`

按数组顺序执行一个步骤中的所有动作：

1. 每个动作前检查步骤耗时是否超过 `timeout_ms`（耗时里扣除等员工确认 / 输入的时间，见下面的 `confirm` / `input`；也扣除单步调试按动作暂停的等待）。调试会话按动作单步（或带动作断点）时，每个没屏蔽的动作执行前经过 `_debug_checkpoint()`，第 1 个动作是否跳过见 `debug_skip_first`；传了 `cancel` 回调时先问它一次，返回 True 就抛 `RunCancelled`（老化通道靠这个及时响应停止，生产测试不传、行为不变）。`sleep` 由 `_sleep(seconds, cancel)` 分段睡（每段最长 0.2 秒），每段之间同样检查取消。
2. `sleep`：延时。
3. `set`：模板渲染后写入上下文变量；`extract`（文本提数）：`_extract_value()` 在 `source` 文本里按正则取一个捕获组，按 `value_type` 转成数值或文本后写入 `variable` 变量——没匹配到时填了 `default` 就存 `default`，否则抛 `StepFailure`（实测值为原文、期望值为正则）。取到的数是数值，所以能直接做数值断言、进老化的监控曲线。
4. `print`：打印变量。`value` 按断言同一套规则取值（`${}` 模板 / 裸变量路径，对象整体转 JSON），`label` 为可选显示名（缺省用表达式原文）；结果 `{label, value, attempt}` 追加到调用方传入的 `prints` 列表。动作一执行就写入，所以后面的断言失败时之前打印的内容仍保留。`${}` 里是不存在的变量时明确标注“未定义的变量”；单条文本超过 `PRINT_MAX_CHARS`（4000）截断并注明原长度。不改变任何判定。
5. `flash`：按工位烧录配置创建/复用烧录器，执行固件烧录；进度经 `on_progress` 写入测试项消息，结果（无论成败）写入 `flash_records`，失败抛 `StepFailure` 按步骤失败处理；`save_as` 保存结果供后续断言。
6. `read_signals`：读取设备信号。取本测试项的通讯项与配置，调 `signals.read_signals()`（按来源分组只查一次），结果合并进 `context["signals"]`，`last_response` 记本次值，实测值显示本次读取的字典；任一信号不存在/取不到值转 `StepFailure`（带信号中文名与响应预览）。同一来源的查询受测试项剩余时限约束。
7. 获取该步骤指定的通讯项（`_protocol()`）。
8. `request`：发送并接收，保存到 `last_response` 和可选变量。
9. `send`：只发送。
10. `receive`：接收并保存变量。
11. `execute`：执行 Modbus/J-Link 等特定操作。Carvera 的长操作（`firmware_upgrade` / `upload_tfcard_bundle` / `upload_file`）执行期间，执行器给协议挂进度回调，把进度写成测试项消息 `<标签> <n>%：<阶段>`（标签为 机器升级 / TF卡整包上传 / SD卡文件上传，与烧录的 `烧录 n%：…` 是同一约定），生产页按这个格式画出当前项的进度条；手动会话同样挂回调，进度放进状态快照的 `current_op_progress`（`{percent, message}`，操作结束清空）。
12. `assert`：经 `resolve_value()` 解析实际值与期望值（支持 `${}` 模板和裸路径），执行断言并记录明细。

**纯计算与台账动作 `calc` / `probe_alloc`**（不需要通讯项，与 `set` / `extract` 同组先执行）：`calc` 用安全求值器计算 `expression`（`${}` 模板已先渲染）写入 `variable`；`probe_alloc` 给无线探针分配地址——取 SN 中 R 后 7 位（前 2 位批次 + 后 5 位产品序列号），批次取非零位（01/10 取 1）与序列号去掉一个 0 的 4 位按序拼成 5 位候选（如 0100017 → 10017；排除 0/0xFFFF 与字节 0x0A/0x0D/0x23），查 `probe_addresses` 台账防重复、不共用（同 SN 复用未被他占的地址，撞号或旧地址不符规则时换主规则/同 7 位补充组合/哈希/全段空闲安全候选，仅 SN 为空返回空串），`source` 可选自定义 SN 来源（`${}` 模板），分配地址写入 `variable`、分配明细存 `save_as`（`mode` 目前为 `batch_serial_drop_zero`，兼容旧值 `last6_drop_zero`），供 Carvera 无线探针写地址（M470）与配对（M471）前使用。

**蓝牙配网动作 `ble_provision`**（`_execute_ble_provision()`，BLE 直连不经测试项通讯项）：给带 BluFi 的设备配 WiFi——`ssid` 必填（支持 `${变量}`）、`password` 可空（开放网络）；`device_name` / `device_address` 留空时自动扫描取信号最强的 Makera 设备（`MK_` / `MAKERA_Z1_` 前缀）。`options` 可调 `scan_timeout_ms` / `connect_timeout_ms` / `negotiate_timeout_ms` / `status_timeout_ms`（1000–300000）与 `wifi_list`（是否返回热点列表）；结果存 `save_as`。协议封装见 `blufi.py` 与 [蓝牙配网标准化文档](BLUFI.md)。

**人工交互动作 `confirm` / `input` / `camera_view`**（在取通讯项之前执行，不需要硬件）：`_wait_interaction()` 登记一个 `_Interaction`（`id` / `message` / 可选 `detail`（≤2000 字，编译器 `_validate_interaction_common()` 校验）/ 单位 / 范围 / `input_mode` / 超时）到 `TestExecutor.interactions`，执行线程停在 `event.wait(0.5)` 的循环里等 `interaction_response()` 受理员工的操作。`message` 与 `detail` 里的 `${变量}` 用 `render_template()` 渲染当时的值后原样放进交互描述（`detail` 为空时不带该字段，前端折叠在「查看详细说明」；`**强调**` / `[颜色]文字[/颜色]` 高亮由前端 `promptFormat.ts` 安全分段渲染）。`input_mode="text"` 时员工提交的字符串去首尾空白、非空、最长 128 字符（不按数值范围校验），其余输入模式仍只接受有限 JSON 数字并按 `min` / `max` 校验。受理与取命令共用 `_interaction_lock`，规则与 `debug_command()` 一致：**返回 200 的操作一定会被执行**（命令没被取走前不受理下一条；取走后标 `closed`，迟到的响应按 409 拒绝）。三种出口：`confirm` / `input` / `camera_view` 成功（`input` 把数值或文本写入 `variable` 并作为实测值，配了 `send_data` 就按 `send` 的规则经本测试项的通讯项下发；`confirm` / `camera_view` 不改变任何值）、超时抛 `StepFailure("人工确认/输入/画面查看超时（…）")`（走重试，每次重试重新登记一个弹窗）、`abort` 抛 `RunAborted`。等待毫秒数一方面从本次尝试的 `timeout_ms` 预算里扣除，一方面累加进调用方传入的 `timing["paused_ms"]`（v1 的 `_execute_run` 与 v2 的 `_execute_test` 用它从落库的 `duration_ms` 里扣掉）。每次确认 / 输入 / 画面确认记一条 `prints`（`input` 的显示标签取动作 `label`，缺省用变量名）。`camera_view`（摄像头实时画面）在登记前先经 `_camera_target()` 解析设备地址（动作 `host`（支持 `${变量}`）→ 通讯项 tcp 配置 → UDP 3333 广播发现），把 `{host, port, mode}` 并进交互描述带给前端弹窗直连设备拉流；仿真通讯项给 `mode=simulator`、解析不到 IP 给 `mode=unavailable`，都不报错（摄像头只是辅助判定，取不到也要弹窗让人工目视）。`camera_view` 员工确认后若 `save_snapshot` 不为 false，还会调用模块级 `capture_camera_snapshot()` 抓一帧存到数据目录 `camera_images/`（默认文件名 `<SN后7位>_<item_stem>.jpg`，同一项多个看图动作加 `_v{动作序号}`，可被动作 `filename` / `save_dir` / `snapshot_timeout_ms` 覆盖）并在 `prints` 追加一条 `{label: "自动抓图", value, attempt, snapshot: {path, filename, bytes}}`。防丢图时序：前端 `CameraLiveModal` 确认前先用 `CameraLiveView.stopStream()` 同步关闭弹窗 WebSocket（`closing=true` 阻断 `onclose` 2 秒自动重连）并等 500ms 再 POST 确认，后端非仿真再按 `snapshot_settle_ms`（默认 400ms）等设备释放单观众会话后抓帧；`capture_camera_snapshot` 把 `CameraWsError.stage`（`connect` / `stream`）透传到 `ProtocolError.stage`，`stage != "connect"` 的握手/取流失败按 `snapshot_retries`（默认 2，退避 800ms）重抓，TCP 未连上（`fetch_camera_jpeg` 连接超时上限 3s）不重试直接走人工兜底；抓图失败只记打印不判失败、耗时计入暂停预算，不改变人工判定与 `last_value`。`camera_view` 另支持可选 `inspect` / `overrides` 挂算法建议 profile（实时弹窗下方经 `/api/camera-inspect-frame` 用已拉到帧算建议供员工参考），`camera_snapshot` 支持 `params.inspect`，独立操作 `execute camera_inspect` 返回 `pass` / `checks` 供脚本取值断言；算法原语在 `camera_cv.py`、判据引擎在 `camera_inspect.py`、标定与样本回放工具在 `camera_calibrate.py`，完整调用/通用化/离线打包内置说明见 [CAMERA_ALGORITHM.md](CAMERA_ALGORITHM.md)。`RunAborted` 由 `_run_safely()` 单独捕获：正在执行的项记“操作员终止测试”、未执行的项记“本项未执行”、还开着的控制节点记 `INTERRUPTED`，运行带 `error = 操作员终止了测试` 判 FAIL。终止是整次运行粘性的（`aborted_runs`，运行收尾时清）：并行分支里一处终止，其余弹窗一并唤醒，还没走到弹窗的分支登记时直接按终止退出——否则主线程卡在等各分支结束，它登记的弹窗永远没有人来点。`shutdown()` 把等待中的交互全部按终止唤醒；调试的 `stop` 对停在弹窗上的调试运行同样生效。人工弹窗的设备诊断快照：`_diagnostics_reader()` 只为 Carvera 通讯项返回读取回调（其它协议返回 None），登记交互前先取一份初始快照放进交互描述的 `diagnostics`，等待循环里每 `DIAG_POLL_INTERVAL_S`（1 秒）刷新一次（`_apply_diagnostics()` 更新 `interaction.request["diagnostics"]`，前端轮询运行详情自然拿到最新值）；`status` / `diagnose` 用本次运行缓存的协议连接查询，单次超时 `DIAG_POLL_TIMEOUT_MS`（600ms），连续读取失败退避 5 秒，任何错误只写进快照的 `error` 字段，不拦截弹窗和测试流程。`retry_ask`（`_ask_retry`）同样带诊断快照；`camera_view` 由画面弹窗接管，不查询诊断。

通讯动作（8~10）的数据转换由三个模块级函数组装，都只在动作带了 `send_mode` / `receive_mode` 时生效：

- `_send_plan(action, context) -> (data, encoding, options)`：`config`（默认）原样返回数据与旧版 `encoding`；`decimal` 返回 `send_format=decimal` + `codec.send_*`（并把旧版 `encoding` 置空，免得它盖掉十进制设置）；`frame` 调 `build_frame()` 得到 `bytes`（出错抛 `StepFailure("组帧失败：…")`）；`text` / `json` 把编码换成该格式。
- `_receive_options(action) -> options`：`decimal` 带 `codec.receive_*`，`text` / `json` / `hex` 换 `receive_format`，`fields` 先取原始字节（`receive_format=raw`）。
- `_finish_receive(action, value)`：`fields` 模式调 `parse_frame()` 把原始字节解成对象；帧头 / 校验不符时抛 `StepFailure("响应拆分失败：…")`，并把收到的原始数据（HEX）作为实际值带进报告。
- CAN：动作里的 `can_id` / `response_id`（`_can_ids()`）并入 `options`，空串不传。

返回最后一个实际值、最后一个期望值和断言数组。断言失败时抛出 `StepFailure`。调用方（v1 的 `_execute_run` 与 v2 的 `ControlFlowRunner._execute_test`）把 `prints` 写入测试项的 `prints_json`，随运行详情和报告返回。

注意：步骤超时是协作式检查。底层驱动也必须设置合理超时；如果厂商驱动自身永久阻塞，Python 无法安全地强杀其内部 C 调用（老化通道靠独立进程 + 看门狗兜底：整个子进程可以被结束）。`RunCancelled` 不是测试失败，只有老化通道的子进程会捕获它。

### `_run_safely(run_id)`

后台任务最外层保护：

1. 调用 `_execute_run()`。
2. 捕获未预期异常，把未完成项标记为 FAIL，并记录运行异常。
3. 无论成功失败，最终先执行流程级运行收尾 `_run_finish_actions()`（见下），再关闭所有协议连接；调试会话移入 `debug_history`（保留最终变量快照与打印输出供弹窗查看）。
4. 调用 `_finalize()` 生成正式报告（调试运行返回空 ID，跳过报告与上传）。
5. 如果开启 `auto_upload`，把上传投递给独立的上传线程（`upload_pool`）：MES 慢或超时不占执行器工作线程，下一台照常执行；上传失败只记录，不删除报告。
6. 如果设置了 `report_save_dir`（默认数据目录下的 `reports`），把本地 PDF 归档投递给独立的 `archive_pool` 线程（单 worker 串行写）：按「产品型号_SN_测试结束时间」写进 PASS / FAIL 子目录，写盘失败只记日志，不影响产线。

### `_execute_run(run_id, protocols, flashers)`

核心状态机：

1. 读取运行和脚本快照。
2. 建立上下文：`sn`、`station`、`operator`、`run_id`、`product_model` 和脚本变量。
3. 按顺序遍历步骤；屏蔽（`disabled: true`）的步骤登记 SKIP 后直接跳过（不执行动作、不暂停、不占硬件），即使前序失败也不改成 FAIL。
4. 更新运行 `current_item` 和测试项 `RUNNING`；调试运行的会话在此进入 `_debug_checkpoint()` 暂停等待。
5. 根据 `retries` 计算最大尝试次数。
6. 每次尝试调用 `_execute_actions()`，成功则停止重试。
7. 失败后若还有次数，更新“正在重试”消息。
8. 保存最终状态、实测、期望、消息、实际尝试次数、断言和耗时。
9. 如果步骤失败且 `on_fail=stop`，后续步骤统一记录未执行 FAIL；`continue` 则继续。

### `_finalize(run_id)`

报告定稿事务：

1. 检查该运行是否已有报告，防止线程重复定稿。
2. 读取运行和全部测试项。
3. 屏蔽项（`skipped=1`）记为 SKIP，不按 FAIL；其余仍为 PENDING/RUNNING 的项按 FAIL 处理。
4. 统计通过数、失败数与屏蔽数；`summary.total = passed + failed`（屏蔽项单列 `skipped`）。
5. 至少执行过一个测试项且执行过的全部 PASS，报告才是 PASS；全部屏蔽时运行判 FAIL 并写明确错误。
6. 调试运行（`debug=1`）到此为止：只更新运行状态与产品最后测试时间，返回空 ID——不生成报告、不进入 MES 上传与复测统计。
7. 创建报告 ID 和 `RPT-日期-随机码` 报告编号。
8. 构造完整标准报告 JSON，包括脚本、工位、操作员、明细和统计。
9. 更新运行状态与产品最后测试时间。
10. 插入 `reports`，利用唯一约束做最后防线。
11. 返回报告 ID，供自动 MES 上传使用。

### 收尾屏障与两级收尾动作（`_run_cleanup_actions()` / `_settle_devices()` / `_run_finish_actions()`）

固件串行处理指令，“超时放弃等待”不等于“设备执行完了”：测试项超时、断言失败或被终止时，上一条指令可能还在设备上跑，这时下发的收尾动作会被拦住不发或得不到应答。所以收尾分两层，每层执行之前都先过一道**收尾屏障**：

- **收尾屏障**（`_settle_devices(managed, item_prints, attempt, *, hard)`）：对本次收尾要用的每个连接调 `settle_device()`（见 7.5 的 `CarveraProtocol`；没有这个方法的协议跳过），上限 `SETTLE_TIMEOUT_MS`（30 秒）。`hard=True` 表示这次运行是操作员终止 / 调试中止（`_run_aborting(run_id)`：`aborted_runs` 里有它，或调试会话已 `aborted`），等满仍不停可以升级急停。屏障绝不抛错；等过设备（≥ 0.4 秒）或升级过 abort / 急停时由 `_settle_note()` 写一条 `设备落定：…` 到该项 `prints`（急停：提示设备已进 Alarm、下次测试前先解锁回零；abort 没停下：提示本次收尾动作可能被设备忽略），设备本来就空闲时只有一次状态探测、不留痕。
- **测试项收尾清理**（`_run_cleanup_actions(step, context, protocols, flashers, item_path, item_prints, attempt, *, settle=False, run_id=None)`）：v1 重试循环与 v2 的 `_execute_test()` 在每次尝试的 `finally` 里调用，`settle=本次尝试是否没通过`。`settle=True` 时先过屏障（此时即使没配 `cleanup_actions` 也会进来——只为等设备落定），再逐条执行该测试项的 `cleanup_actions`：连接包 `begin_cleanup()` / `end_cleanup()`（收尾保护，忽略中止标记）、每条单独限时 10 秒、单独 `try/except`，失败记 `收尾清理第 N 个动作未成功`，绝不外抛、不改变 PASS / FAIL。详见[测试项收尾清理与立即中止机制](TEST_ITEM_CLEANUP_AND_ABORT.md)。
- **流程级运行收尾**（`_run_finish_actions(run_id, protocols, *, hard=False)`）：`_run_safely()` 的 `finally` 里、关闭连接之前调用（在 `_finalize()` 之前，所以运行仍是 RUNNING、工位仍占用）。动作来自 `resolve_finish_actions(脚本快照)`（见 7.2；`disabled` 的跳过），**只用本次运行已经建立的连接**——按通讯项查本次运行的 `protocols` 缓存，没建立（Carvera 测试项都被屏蔽 / 没轮到就终止）或 `connected` 为假的通讯项不临时建连，对应动作记 `未下发：…`；连接先 `begin_cleanup()`、过屏障（`hard` 取的是 `_clear_interactions()` 清终止标记**之前**的快照 `operator_stopped`），再逐条经 `_execute_actions()` 以单动作子步骤执行（`FINISH_ACTION_TIMEOUT_MS` 10 秒，`ignore_controls=True` 不受调试断点与中止检查影响），默认三个操作在打印里显示 `FINISH_ACTION_LABELS` 的中文名（关主轴 M5 / 退出激光模式 M322 / 关外部输出 M852）。上下文只有流程变量与内置变量，没有测试过程中产生的变量。全部笔记追加到 `sequence` 最大的那个已执行测试项（`status IN ('PASS','FAIL')` 且未屏蔽）的 `prints_json`：`运行收尾：已执行：…`、`运行收尾第 N 个动作未成功`、`未下发：…`、`设备落定：…`；没有这样的测试项时只留日志。

## 7.7 `mes.py`：MES 报文和上传

### `MESUploadError`

统一 MES 配置、网络和 HTTP 错误，并保存服务端响应文本，便于写入报告和上传日志。

### `build_payload(report, config)`

两种模式：

- `full`：直接发送完整标准报告。
- `mapped`：把配置中的 `payload_mapping` 递归交给 `render_template()`。

模板上下文既包含报告顶层字段，也包含 `${report}` 这个完整对象。该函数只构造数据，不执行网络请求，因此“报文预览”不会误发 MES。

### `MESUploader.upload(report_id)`

上传状态机：

1. 在事务中读取报告。
2. 报告不存在则报错；已经 SUCCESS 则直接返回，不重复发送。
3. 尝试次数加 1，状态改为 UPLOADING。
4. 读取 MES 配置并构造报文。
5. 调用 `_send()`。
6. 失败时写 FAILED、错误响应和失败日志，然后抛出异常。
7. 成功时写 SUCCESS、响应、上传时间和成功日志。

报告生成与 MES 上传解耦：MES 离线不会导致测试报告丢失。

### `MESUploader._send(payload, report, config)`

- 验证 HTTP/HTTPS 地址和 POST/PUT/PATCH 方法。
- 合并自定义请求头。
- 默认添加 JSON Content-Type。
- 按 `idempotency_header` 写入报告编号。
- 使用 Python 标准库 `urllib.request` 发送 UTF-8 JSON。
- 只有 HTTP 2xx 视为成功。
- 读取最多 64 KiB 响应，避免异常大响应占用内存。
- HTTPError 保留服务端响应，URLError 转成网络错误。
- HTTPS 默认校验证书；`verify_tls=false` 仅适合受控调试，不建议生产使用。

## 7.8 `auth.py`：登录与角色权限

`AuthService` 负责默认账号初始化、PBKDF2 密码校验、HMAC 签名 Cookie、12 小时会话、用户启停和密码重置。`create_auth_router()` 提供 `/api/auth/login`、`logout`、`me`、`password` 及管理员用户管理 API。

默认密码提醒：`GET /api/auth/login-hints`（免登录）只列出**密码仍是初始值**且未被停用的默认账号，供登录页做快捷填充，改过密码或停用后自动消失（结果缓存 30 秒，改密码 / 重置 / 停用时作废）。登录响应里 `user.default_password = true` 表示该账号仍在用初始密码，前端据此在顶栏给出“仍在使用初始密码，点击修改”的提醒。

`app.py` 的 `authenticate_request` 中间件对除健康检查和登录以外的 `/api` 请求鉴权。非管理员按“接口 → 功能”映射（`_FEATURE_RULES`）裁决：登录即可的只读基础数据（执行台产品/工站下拉等）放行，功能接口要求用户 features 含任一所需功能，未映射接口仅管理员；规则自上而下首条命中，所以更具体的规则要排在前面（例如 `GET /api/test-runs/debug-active` 排在 `/api/test-runs` 之前，才是“只给流程编排”而不是“生产测试或流程编排”）。不在 `/api` 下的交互式接口文档（`/docs`、`/redoc`、`/openapi.json`）由同一中间件单独要求登录（`_DOCS_PATHS`）。工程师/操作工的功能由管理员在账号权限页按账号分配（`PUT /api/auth/users/{username}/features`），未分配时按角色默认功能生效；开始测试时操作员直接取登录用户名，忽略客户端伪造的 operator 字段。

## 7.9 `app.py`：API 和页面入口

这一节按模块说明接口的职责和内部逻辑；**逐个接口的地址、权限、请求 / 返回字段和错误码以[接口参考](API.md)为准**（有测试保证它覆盖全部接口）。改了接口时两处一起改，并记到[变更记录](CHANGELOG.md)。

### 请求模型

- `ScriptPayload`：接收 `definition` 脚本对象。
- `SNPayload`：接收 `sn` 和 `script_id`，限制 SN 长度。
- `StartPayload`：在 SNPayload 上增加可选 `operator`（仅为兼容保留，实际取登录用户名）和 `debug`（单步调试：`{"mode": "breakpoint"|"only"|"from", "breakpoints": [步骤ID, ...], "target": 步骤ID}`；`mode` 省略为 `breakpoint`，`only`/`from` 必须带 `target`）。
- `ConfigPayload`：通用配置对象。
- `SettingsPayload`：系统设置的可选字段——工位 `station_id`、操作员 `operator`、SN 正则 `sn_pattern`、自动上传 `auto_upload`、报告本地归档目录 `report_save_dir`（空 = 关闭）、复测上限 `max_retests`（0~20）、扫码即测 `auto_start`、老化通过轮次保留天数 `aging_keep_days`、自动备份 `auto_backup` / `backup_interval_hours`（1~720）/ `backup_keep`（1~100）、操作日志保留天数 `audit_keep_days`。

Pydantic 在业务函数之前拒绝缺失或类型明显错误的请求。

### 内部辅助函数

`_script(row)`：数据库脚本行转 API 对象，解析 definition JSON 和 enabled 布尔值。

`_get_script(script_id, enabled_only=True)`：读取脚本；不存在或已停用时返回 404。

`_validate_sn(sn)`：去除首尾空白，按工位正则执行完整匹配；非法 SN 返回 422，非法正则配置返回 500。

`_run(run_id)`：组合运行、测试项和报告摘要，是启动、轮询和恢复运行共用的响应结构。

`_report_list_item(row)`：报告列表统一序列化，包括 MES 状态和统计。

`_validate_mes_config(config)`：检查 URL、方法、请求头、报文模式和 1~120 秒超时。

### 页面和基础 API

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/` | 返回前端 `index.html` |
| GET | `/static/*` | 返回 CSS、JavaScript 等静态资源 |
| GET | `/api/health` | 服务健康、当前时间和工位 |
| GET | `/api/dashboard` | 总量、今日数量、通过率、最近报告和活动运行 |
| GET | `/docs`、`/redoc`、`/openapi.json` | 交互式接口文档与 OpenAPI 清单。不在 `/api` 下，但同样要求已登录（`_DOCS_PATHS`，未登录 401），不把接口结构对外公开 |

### 脚本 API

| 方法 | 路径 | 对应函数与作用 |
| --- | --- | --- |
| GET | `/api/scripts` | `list_scripts()`：列出流程及定义 |
| POST | `/api/scripts` | `create_script()`：编译后创建 v1 |
| POST | `/api/scripts/validate` | `validate_script()`：只校验不保存，返回全部错误；编译通过与失败两种结果都另带 `warnings`（编译提醒，`compiler.lint_script()` 对提交的定义跑一遍，不改变 `valid`） |
| PUT | `/api/scripts/{id}` | `update_script()`：编译后保存，版本自动加 1 |
| DELETE | `/api/scripts/{id}` | `disable_script()`：逻辑停用，不删除历史追溯 |
| GET | `/api/scripts/import-table/template` | `download_import_template()`：下载 Excel 导入模板（流程表格 + 流程信息 + 说明三张工作表），登录即可 |
| GET | `/api/scripts/{script_id}/export-table` | `export_flow_table_by_id()`：把已保存的 v1 步骤式流程导出成详细格式 `.xlsx` 附件（停用流程也可导出；v2 返回 422），登录即可 |
| POST | `/api/scripts/export-table` | `export_flow_table_draft()`：`{definition}` 先编译校验再导出当前草稿（含未保存修改）为 `.xlsx`，不落库；v2 / 校验失败返回 422 |
| POST | `/api/scripts/import-table` | `import_flow_table()`：请求体是 `.xlsx` 文件的原始字节（可选 `?sheet=` 指定工作表），只解析和编译、**不落库**，返回流程定义、逐行动作预览、带 Excel 行号和列名的错误。支持简易模板格式与导出详细格式（表头含「动作序号」列）。空文件 / 超过 5 MB / 不是 xlsx / 找不到表头返回 422；表格里有行级错误返回 200 和 `valid: false`，前端据此列出“第 N 行「某列」：原因” |

流程 JSON 的下载 / 导出全部不经过后端（流程库列表里已经有完整定义，前端直接存成 JSON）；Excel 导出走 `GET /api/scripts/{script_id}/export-table` 与 `POST /api/scripts/export-table`（两者都返回 .xlsx 附件，实现见 7.16）；导入也不新增落库接口——单个流程和 Excel 表格确认后走 `POST /api/scripts`（另存为新流程）或 `PUT /api/scripts/{id}`（替换并存为新版本），主数据校验、同型号同工站唯一性与手动保存完全一致。文件格式见[用户使用手册 4.4 / 4.5 节](USER_MANUAL.md)，解析实现见 7.16。

### 通讯 API

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/api/protocols` | 全部通讯项（内置 + 自定义）：`name`、`protocol`、`protocol_label`、`label`、`builtin`、字段定义、驱动可用状态、已保存配置与摘要 |
| POST | `/api/protocols` | 新建自定义通讯项（`protocol` + `label`）：配置取该类型默认值，名字自动生成（`serial_2`…）；同类型显示名重复 409 |
| PATCH | `/api/protocols/{name}` | 修改自定义通讯项的显示名（内置项 409） |
| DELETE | `/api/protocols/{name}` | 删除自定义通讯项；被启用中的流程引用时 409，`detail` 带 `message` 与 `scripts`（引用它的流程名） |
| PUT | `/api/protocols/{name}` | 保存连接 JSON（先过编解码预检） |
| POST | `/api/protocols/{name}/test` | 用提交的配置实际尝试连接（驱动按该项的 `protocol` 类型创建），并在 finally 中关闭 |
| GET | `/api/comm-items` | 通讯项摘要（名字、显示名、协议类型、连接 / 下发 / 响应三句话），给流程编辑器用；不含原始配置。有“流程编排”或“通讯配置”功能即可读 |
| POST | `/api/comm/frame-preview` | 结构化帧预览：`{frame, variables}` → `{hex, length, error}`；算不出时 `error` 为原因（HTTP 仍为 200） |

“测试连接”会访问真实设备，只有用户点击或调用 API 时才执行；普通页面加载不会主动连接硬件。

### 固件烧录 API

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/api/firmware` | 列出固件仓清单（名称、版本、SHA-256、部件等） |
| POST | `/api/firmware` | 按工作站本地路径把固件复制入仓并登记 |
| POST | `/api/firmware/upload` | 浏览器文件选择上传：请求体为固件原始字节，`name`/`version`/`component`(部件) 等元信息走查询参数，上限 256 MB |
| POST | `/api/firmware/{name}/verify` | 重新校验固件文件存在且 SHA-256 与登记一致 |
| POST | `/api/firmware/{entry_id}/activate` | 切换该固件的当前版本（任务提交按 ID 钉版不受影响） |
| GET | `/api/firmware/components` | 固件部件名单与各部件引用数（「部件管理」卡片与各处部件下拉的数据源） |
| POST | `/api/firmware/components` | 新增部件（重名 409；「通用」是保留展示口径，422） |
| PUT | `/api/firmware/components/{name}` | 部件改名：名单更新，引用该部件的固件版本条目一并跟随 |
| DELETE | `/api/firmware/components/{name}` | 删除部件；仍被固件版本引用时 409（先改这些固件的部件） |
| GET | `/api/flashers` | 烧录后端目录及驱动可用状态 |
| GET | `/api/flasher/config` | 读取当前烧录后端与参数 |
| PUT | `/api/flasher/config` | 保存烧录后端与参数（同步成默认通道） |
| POST | `/api/flasher/test` | 用提交的配置调用后端 `probe()` 检查可用性 |
| GET/PUT | `/api/flash-bench` | 烧录台工作台状态整体读取/保存（行参数、任务级选项、`row_job_ids` 工位绑定任务，≤64KB） |
| POST | `/api/flash-jobs` | 烧录台批量提交任务（1–32 条；`options` 为任务级烧录选项，随任务存 `flash_jobs.options_json`） |
| GET | `/api/flash-jobs`、`/api/flash-jobs/active` | 最近结束的任务 / 进行中的任务（烧录台轮询进度） |
| POST | `/api/flash-jobs/{job_id}/cancel` | 取消排队中的任务（RUNNING 不支持中断，防半砖） |

以上接口需要有“固件烧录”功能（管理员和默认配置下的工程师都有；操作工没有）。操作工通过运行详情间接看到烧录进度与记录。

### 工位与 MES 配置 API

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/api/settings` | 读取工位策略与备份 / 清理策略（登录即可；不含 `mes`、`auth_secret`） |
| PUT | `/api/settings` | 保存系统设置（管理员）：**支持部分更新**，只改请求里带上的键；SN 正则先做编译校验并拦下会灾难性回溯的写法 |
| GET | `/api/mes/config` | 读取 MES 配置 |
| PUT | `/api/mes/config` | 校验并保存 MES 配置（含 `master_data` 主数据段） |
| GET | `/api/mes/preview` | 用最新报告或示例报告生成预览，不发送网络请求 |
| GET | `/api/mes/products` | 产品主数据列表（操作工只读，管理员可 `?include_disabled=0` 只看启用） |
| GET | `/api/mes/stations` | 工站主数据列表（操作工只读） |
| POST | `/api/mes/sync` | 手动同步主数据，body `{"target": "products"&#124;"stations"&#124;"both"}`；MES 端失败返回 502 |
| POST | `/api/mes/products` / `/api/mes/stations` | 添加本地产品/工站（管理员） |
| PUT | `/api/mes/products/{code}` / `/api/mes/stations/{code}` | 更新本地数据；MES 同步数据仅支持启用/停用（管理员） |
| DELETE | `/api/mes/products/{code}` / `/api/mes/stations/{code}` | 删除本地数据；MES 同步数据返回 409（管理员） |

### 生产执行 API

`POST /api/test-runs/scan` → `scan_sn()`：

1. 校验 SN 和脚本；`station` 为执行台选中的测试工站（可选，缺省回退到工位策略的终端工站）。
2. SN 与产品型号的绑定只在首次扫码建立（登记到 `products` 并记录首次扫码时间）；已存在的 SN 不因扫码被改绑——用另一个产品的流程扫已绑定的 SN 直接拒绝并说明已绑型号。
3. 查询**本流程**是否已有该 SN 的未删除 PASS 报告（存在即禁止再测）；按该 SN 在**本流程**下未删除的报告数计次，达到 1 + 生效 `max_retests`（流程定义优先，缺省跟随工位设置）即禁止复测。两条都按「SN + 流程」判定：功能测试合格后同一台产品仍可跑疲劳测试，各流程的复测次数互不继承。MES 配置 `repeat_test_guard.enabled` 关闭时跳过这两条（返回的 `max_attempts` 为 0，表示不限），其余限制照常生效。
4. 查询所选工站是否有活动运行（活动运行按工站隔离，其他工站的运行不影响本站扫码）。工位被**暂停中的单步调试**占着时同样不能开始：提示里说明是哪个 SN 的调试在占着，但不把它当作活动运行（`active_run_id` 仍为 `null`）——调试运行不属于执行台。
5. 检查流程用到的独占型通讯资源是否正被老化通道、手动控制或别的运行占用（见下面的“通讯资源占用”）。
6. 返回 `can_start`、最近一份报告、活动运行、当前次数 `attempt`/`max_attempts` 和提示消息（不能开始时说明原因）。

扫码预检只是给页面提示，不写运行记录，因此不进操作日志。开启“扫码即测”后，前端在 `can_start` 为真时直接调用开始接口。

`POST /api/test-runs` → `start_test()`：

1. 再次校验 SN、脚本、工站和操作员；执行工站取执行台选中的测试工站（缺省回退终端工站），脚本绑定的工站与所选工站不一致时返回 409。
2. 先登记本次运行要占用的通讯资源：老化通道、手动控制或别的运行正占着任何一个，直接 409 并说明是谁在用（事务失败时立刻释放；运行结束后由 `executor.on_finished` 释放）。
3. 在一个 `BEGIN IMMEDIATE` 事务中检查正式报告（合格禁止、复测超限 409）和工位占用（同一工位已有 RUNNING 运行时 409；占着的是调试运行时提示里带它的 SN，并指引到流程编排的单步调试里继续或中止）。
4. 检查 `products` 是否已有扫码记录，没有则拒绝，防止 API 绕过扫码。
5. 创建 RUNNING 运行和脚本快照。
6. 步骤式（v1）流程按脚本预先创建全部 PENDING 测试项；控制流（v2）流程的测试项在执行到时才写入（循环和并行会产生多条）。
7. 提交后台执行器并返回运行 ID。

数据库唯一索引处理极端并发（同一运行重复出报告、报告编号撞号），冲突返回 409。复测运行完成时执行器直接写入一份新报告：旧的 FAIL 报告与其 MES 上传日志全部保留，每次尝试都有独立的本地报告并各自等待/完成 MES 上传；历史尝试同时保留在 `test_runs`/`test_items`/`flash_records` 中。

`GET /api/test-runs/active`：页面刷新后恢复尚未完成的运行；返回**全部工位的活动正式运行列表**（按开始时间倒序，`debug = 0`），调试运行不进执行台，没有则返回 `[]`。多工位并行时执行台按自己选中的工位取用，别的工位的运行不恢复到这台电脑。

`GET /api/test-runs/debug-active`：未结束的调试运行（没有则 `null`），给流程编排页刷新 / 切页后找回调试窗口用。需要有“流程编排”功能。调试暂停多久由调试的人决定，期间一直占着工位，没有这个接口就只剩重启服务一条路能解除。

`GET /api/test-runs/{run_id}`：返回当前状态和逐项明细（每项含 `prints` 打印输出），供前端轮询；调试运行附带 `debug_run` 标记与 `debug` 状态（暂停位置、模式、单步粒度、断点、变量快照、打印输出 `prints`、是否已结束 `finished`；调试结束后仍返回最终状态）。调试状态里的 `debug.actions`（当前测试项的动作列表，流程内容）只带给有「流程编排」权限的调用方，其余账号为空列表。

`POST /api/test-runs/{run_id}/debug`：单步调试控制，body `{"command": "continue"|"step"|"step_action"|"stop"}`；需要有“流程编排”功能（管理员和默认配置下的工程师）。`continue` 到下一个断点（测试项断点或动作断点）或结束、`step` 执行下一个测试项（整项）、`step_action` 只执行下一个动作——这三条只在调试暂停中、且没有待执行的命令时受理并返回运行详情，否则 409，所以**接口返回 200 的命令一定会被执行**。`stop` 运行中随时受理并立即生效（动作边界与 sleep 分段之间），执行线程还在收尾时重复点幂等受理（状态 `aborting`）。以逐动作粒度启动的 `only`/`from` 同样有暂停点；没勾时没有暂停点，只受理 `stop`。

`POST /api/test-runs` 的 `debug` 字段（需要有“流程编排”功能；v1/v2 都支持）：`{"mode": "breakpoint"|"only"|"from", "breakpoints": [节点ID], "target": 节点ID}` 创建调试运行——跳过合格/复测次数复检（工位占用限制仍生效），运行写入 `debug=1`；调试运行不生成报告、不计复测次数。`mode=breakpoint`（默认）从头执行、起步即暂停在第一个测试项前；`only` 只执行 `target` 一个测试项（v2 直接定位节点执行，不跑外层条件/循环）；`from` 跳过 `target` 之前的测试项、从它开始正常执行到结束（`target` 被前置条件跳过时运行报错说明）。`only`/`from` 必须带存在于流程里的 `target`，服务端在创建运行前校验（422）。

`POST /api/test-runs/{run_id}/stop`：操作员手动停止一次执行中的测试（生产执行台「停止测试」按钮）。与人工弹窗上的「终止测试」同一套终止机制：置粘性终止标记并唤醒待处理弹窗，正在执行的设备动作返回（或超时）后运行按“人为终止”落库、整体判 FAIL 并照常生成报告。权限沿用 `/api/test-runs` 通配规则（谁在盯这台测试，谁就该能停）；调试运行有自己的中止入口（`/debug` 的 `stop`），不走这里。

`POST /api/test-runs` 可带 `ask_on_fail`（1/0，生产执行台勾选「失败后询问是否继续」）：置位后测试项失败时先登记 `kind=continue_ask` 的「继续后续测试」问询弹窗，操作员选继续则覆盖该步骤的 `on_fail=stop` 继续跑后面的项，选终止按人为终止收尾；v1/v2 都支持。

### 手动控制与设备文件 API（需“手动控制”功能，功能键 `manual`）

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| POST | `/api/manual/carvera/connect` | 连接设备，body 四选一：`{"transport": "serial", "port", "baudrate"}` / `{"transport": "usb"}` / `{"transport": "tcp", "host", "tcp_port"}` / `{"transport": "simulator"}`。校验参数（422）→ 释放已有会话 → 建连并查询一次状态；失败返回 422 `连接失败：…` 且不留会话（串口/USB 随即释放）。成功返回 `message`（含当前状态）、`connection` 快照与首屏 `status`。`transport: "usb"` 走整机 MakeraZ1 的 WinUSB bulk（VID 303A / PID 4002），`port` 可留空表示自动识别串口 |
| POST | `/api/manual/carvera/disconnect` | 断开并释放串口/USB/TCP：调用协议的 `release()`，之后任何调用（含在途请求）都不会自动重连；没有连接时返回「当前没有连接」 |
| GET | `/api/manual/carvera/connection` | 当前连接快照：未连接为 `{"connected": false}`，否则含 `transport` 与 `port/baudrate` 或 `host/tcp_port`、`connected_at`。页面进入时据此恢复显示，不会触发建连 |
| POST | `/api/manual/carvera/execute` | 对当前会话执行任意设备操作（body `{"operation", "params"}`）；未连接返回 409「设备未连接…」，不会用保存的配置自动建连。会话内仿真状态在指令间保持。会话一次只执行一条指令，忙门禁按读写分类：会改设备的指令在上一条未完成时立即 422「设备忙：…已拦截本次…避免排队堆积」；只读查询（`ManualCarveraSession.READ_OPS`：`status` / `diagnose` / `config_get` / `version` 等）等 `_cmd_lock` 最多 30 秒（`READ_LOCK_TIMEOUT_S`）再执行，等满才 422「设备忙：指令（…）仍在执行中，已等待 30 秒放弃本次…」；文件传输期间一律立即 422「设备正在传输文件…」；`hold` / `resume_hold` / `abort` 等控制指令照旧最多等 3 秒 |
| GET | `/api/manual/carvera/ports` | 枚举工作站串口：`{"driver_available", "ports": [{"device", "description", "hwid"}], "makera", "auto_port", "auto_reason", "usb_devices"}`（按端口名自然排序）；`usb_devices` 为名字含 Makera 的 USB 设备（整机 WinUSB 无 COM 口，页面据此提示改 USB 直连） |
| GET | `/api/manual/carvera/discover?timeout_ms=` | UDP 3333 广播发现设备（默认 3000 ms）：`{"devices": [{"name", "ip", "port", "busy"}]}`；网卡不可用返回 422 |
| GET | `/api/manual/carvera/comm-log?limit=` | 通讯调试日志（`carvera.COMM_LOG` 内存环形缓冲 500 条）：TX/RX 帧（含 hex）、连接事件、丢帧计数、UDP 发现与传输进度 |
| DELETE | `/api/manual/carvera/comm-log` | 清空通讯调试日志 |
| GET | `/api/protocols/carvera/files?path=` | 列出设备文件（限 `/sd` 下），返回带完整路径的条目，供流程编辑器文件下拉与手动控制共用；手动控制已连接时复用其会话，否则用保存的 Carvera 配置临时建连、列出后立即释放 |
| GET | `/api/local-files?path=` | 浏览工作站文件系统：空路径列盘符（Windows）或根目录，目录在前排序、上限 500 条；文件下载/上传的本地路径选择弹窗数据源 |

### 报告 API

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/api/reports` | 按 SN 模糊、结果、MES 状态、产品型号、工站、完成日期范围筛选，分页（`limit` ≤ 200、`offset`），返回 `{total, items}`；`deleted=true` 查回收站（仅管理员） |
| GET | `/api/reports/export.csv` | 按同一组筛选条件导出全部未删除报告为 CSV（带 BOM，Excel 可直接打开；不含回收站） |
| GET | `/api/reports/{id}` | 返回完整报告和 MES 状态；回收站里的报告仅管理员可见，其他人按 404 处理 |
| GET | `/api/reports/{id}/download` | 下载标准 JSON，文件名使用报告编号 |
| GET | `/api/reports/{id}/upload-logs` | 查询每次 MES 请求和响应 |
| POST | `/api/reports/{id}/upload` | 手动上传或失败重试；报告在回收站里返回 409 |
| DELETE | `/api/reports/{id}` | 删除报告（管理员）：移入回收站，返回里的 `mes_uploaded` 表示这份报告是否已上传过 MES |
| POST | `/api/reports/{id}/restore` | 从回收站恢复（管理员） |
| DELETE | `/api/reports/{id}/purge` | 彻底删除回收站里的报告（管理员，不可恢复；报告不在回收站 409） |
| POST | `/api/reports/empty-trash` | 清空回收站（管理员），返回删除份数 |

`upload_report()` 把 MES 异常转换为 HTTP 502，表示上游 MES 不可用或拒绝，不是本地报告丢失。

回收站是“两步删除”：`DELETE` 只打标记、可恢复，`purge` / `empty-trash` 才真正删除数据。删除、恢复、彻底删除的每一步都进操作日志（谁删的哪份）。功能映射（`_FEATURE_RULES`）：`DELETE /api/reports` 仅管理员；恢复与清空在处理函数里再判断角色；查看报告需要“生产测试”或“报告中心”功能，重传 MES 需要 MES 功能。

### 老化 API（需“老化测试”功能，功能键 `aging`）

接口逻辑都在 `AgingManager` 里，`app.py` 只做请求模型校验并用 `_aging_errors` 把 `AgingError.status_code` 转成 HTTP 状态码（422 参数不合法 / 404 不存在 / 409 状态冲突）。

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/api/aging/flow-preview?script_id=` | 流程能否用于老化：测试项、用到的通讯项、监控变量候选 |
| GET / POST | `/api/aging/jobs` | 任务列表（带通道汇总）/ 新建任务（固化流程快照、按通道数建通道） |
| GET / PATCH / DELETE | `/api/aging/jobs/{id}` | 任务详情（通道实时状态，页面每 2 秒轮询）/ 改名称与参数 / 删除（有通道运行时 409） |
| POST | `/api/aging/jobs/{id}/channels` | 追加通道 `{count}`（总数上限 64） |
| DELETE | `/api/aging/jobs/{id}/channels/{no}` | 移除从未启动过的通道 |
| PUT | `/api/aging/jobs/{id}/channels/{no}/comm` | 通道的通讯项映射 `{mapping: {流程里的通讯项: 实际通讯项}}`，类型必须一致 |
| POST | `/api/aging/jobs/{id}/channels/{no}/sn` | 绑定 SN（换 SN 时清掉上一台的统计） |
| POST | `/api/aging/jobs/{id}/channels/{no}/reset` | 清空通道：解绑 SN、统计清零，轮次记录不删 |
| POST | `/api/aging/jobs/{id}/channels/{no}/start` / `stop` | 启动（已结束的通道即继续老化）/ 停止 |
| POST | `/api/aging/jobs/{id}/start-all` / `stop-all` | 全部启动（返回 `started` 与跳过的 `skipped` 原因）/ 全部停止 |
| POST | `/api/aging/jobs/{id}/scan` | 扫码上通道：SN 绑定到第一个空闲通道并启动 |
| GET | `/api/aging/jobs/{id}/channels/{no}/cycles` | 轮次记录（新的在前；`status`、`limit`≤5000、`offset`） |
| GET | `/api/aging/jobs/{id}/cycles/{cycle_id}` | 某一轮的测试项明细 |
| GET | `/api/aging/jobs/{id}/export` | 轮次记录 CSV（可按 `channel_no`、`sn`、`status` 筛选） |

### 通讯资源占用

串口在 Windows 上是独占打开的，TCP 设备通常也只接受一个客户端，CAN 适配器、蓝牙、J-Link 同理。生产测试、单步调试、手动控制和老化通道都会去连产品 / 治具，以前各开各的，撞上了操作工只能看到一句系统报错（`PermissionError(13)` 之类），不知道是谁占着。现在由 `comm_resources.py` 统一管理：

- `resource_key(protocol, config)`：把通讯项配置归一成资源标识——`serial:COM5`、`tcp:192.168.1.100:5025`、`usb:303a:4002`、`can:usb0:0`、`ble:AA:BB:CC:DD:EE:FF`、`mqtt:host:1883/client_id`、`jlink:local`，Carvera 按传输方式落到串口、USB 或 TCP。不同名字的通讯项只要指向同一个串口 / 设备，就是同一个资源；`COM5` 与 `com5`、`\\.\COM10` 视为同一个口。内置仿真器不占资源；TCP / WiFi / Modbus TCP 通讯项勾选**允许多个连接共用**（`allow_shared`，用于模拟器、网关）后也不算独占。
- `ResourceRegistry`（模块级实例 `RESOURCES`）：服务进程内的占用登记。`bind(owner, label, keys)` 为占用者一次性占住一组资源——其中任何一个已被别人占用就一个都不占，并返回那个占用者的说明（接口据此拼 409 提示）；`release(owner)` 在运行结束或手动控制断开时释放。
- 老化通道在子进程里，没法共用这份登记：`AgingManager.occupied_resources()` 按运行中 / 启动中 / 待启动通道的流程快照和通讯项映射另外统计，两边在启动前互相检查。

受影响的入口：扫码预检（`can_start=false` 并说明原因）、开始测试 / 单步调试（409）、启动老化通道（`AgingError` 409）、通讯配置「测试连接」（409）、手动控制连接设备（409）。提示统一写成“… 正被 … 占用 / 使用”，占用者的说法如“老化任务「夜间老化」通道 3”“生产测试（SN …）”“单步调试（SN …）”“手动控制”。

### 系统维护 API（仅管理员）

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/api/backup` | 备份列表（新的在前）：名字、大小、本地时间、类型（手动 / 自动 / 安装更新前的快照）、库大小、固件文件数、带了哪些数据目录 |
| POST | `/api/backup` | 立即创建一份手动备份（数据库 + 数据目录下全部现网数据 + 配置留档打成 zip），服务运行中即可 |
| GET | `/api/backup/{name}/download` | 下载备份文件 |
| DELETE | `/api/backup/{name}` | 删除一份备份 |
| POST | `/api/maintenance/purge` | 立即执行一轮维护，返回 `{cycles, logs, backup, errors}` |
| GET | `/api/audit-logs?username=&action=&limit=&offset=` | 操作日志（新的在前），按账号、操作名模糊筛选，附带可筛选的操作名列表 `actions` |

恢复备份没有 API（必须在服务停止时做）：`python src/main.py --restore <备份文件.zip>`（打包版 `testsystem.exe --restore …`，主服务端带 `--hub`）。

## 7.10 `flasher.py`：固件烧录

固件烧录已接入编译器、执行器、数据库和前端：流程脚本通过 `flash` 动作烧录已登记固件，记录写入 `flash_records` 表并随运行和报告追溯。详细说明见 [固件烧录框架开发说明](FIRMWARE_FLASH.md)。

- `firmware_dir()` / `register_firmware()` / `find_firmware()`：固件仓管理。固件复制入 `data/firmware/`，清单 `firmware.json` 记录版本、型号和 SHA-256；查找时重新校验文件校验和，防止烧入被替换的固件。
- `validate_flash_request()`：规范化烧录请求，固件必须已登记，选项（擦除/校验/复位/超时）与默认值合并。
- `BaseFlasher`：烧录后端统一接口，`probe()` 检查驱动，`flash(request, on_progress)` 执行并返回统一结果 dict，`on_progress` 回调上报百分比进度。
- 后端实现分两处：`SimulatorFlasher` / `JLinkFlasher` / `ExternalToolFlasher` 就在 `flasher.py`、登记进 `FLASHER_CLASSES`；esptool / pyOCD / 峰岹 ForgeWriter / Flash Magic / CC2530 五个后端在 `flashers/` 子包，经 `LAZY_FLASHERS`（`(模块路径, 类名)`）按需导入——直接在文件底部 import 会形成循环导入，`create_flasher()` 先查前者再查后者。J-Link 仍是骨架（安全解锁与量产校验 TODO）；各后端配置字段以 `frontend/src/lib/flashBackends.ts` 为准，ESP 按需擦除 / `verify_boot` 魔数门禁、FlashMagic `--read` 内联设备校验等质量机制见 [固件烧录框架开发说明](FIRMWARE_FLASH.md)。
- `build_flash_record()`：生成“哪个 SN 烧了什么固件”的可追溯记录，供后续 `flash_records` 表持久化。
- `create_flasher()` / `flasher_catalog()`：后端工厂与目录，风格同 `create_protocol()` / `protocol_catalog()`。
- 固件部件：`firmware_components()` 读设置键名单、`count_component_usage()` 数引用、`rename_component_entries()` 改名时让固件条目跟随（接口在 `app.py`，见 7.9）。

## 7.11 `mes_master.py`：MES 主数据同步与本地维护

负责把 MES 的产品、工站主数据同步到本地缓存表，并支持本地两端维护（MES 端 + 本地端）。

### 异常分层

- `MESMasterError`：配置或本地维护错误，API 映射为 422。
- `MESMasterConflictError`：编号冲突、删除 MES 同步数据等冲突，映射为 409。
- `MESMasterMissingError`：编号不存在，映射为 404。
- `MESSyncError`：MES 端 HTTP / 网络错误，映射为 502，与报告上传的 `MESUploadError` 一致。

### 模拟器数据源

`SIMULATOR_PRODUCTS` / `SIMULATOR_STATIONS` 在未接入真实 MES 时提供示例数据（25 个产品、20 个工站，含默认脚本使用的 `DEMO-100` 和默认工位 `STATION-01`），字段与 HTTP 模式映射后的目标字段一致，便于无 MES 环境验证同步、绑定、生产台索引等完整流程。

### `MESMasterData.sync(target)`

`target` 为 `products` / `stations` / `both`。按实体读取 `settings.mes.master_data` 配置：

- `mode = simulator`：直接使用模拟器数据。
- `mode = http`：`GET`/`POST` 查询地址，按 `items_path` 从响应 JSON 中取列表，再按 `field_map` 把 MES 字段映射到 `code`/`name`/`spec`（工站另含 `line`/`station_type`），`field_map` 复用 `resolve_path()` 支持嵌套路径。

同步在单事务中按 `code` upsert：`source='mes'`、置为启用、写 `raw_json` 和 `synced_at`；上次同步存在而本次响应缺失的 MES 行置为停用（保留追溯）；`source='local'` 行完全不受影响。返回 `{total, added, updated, disabled, synced_at}`。

### 本地维护

`list_items()` / `get_item()` 供查询接口使用；`create_item()` / `update_item()` / `delete_item()` 只作用于 `source='local'` 的行（MES 行仅允许启用/停用、禁止删除，删除会抛 `MESMasterConflictError`）。所有 SQL 字段名来自 `ENTITY_FIELDS` 白名单常量，不拼接用户输入。

## 7.12 脚本绑定校验

`_validate_script_binding(definition)` 在脚本创建和更新时执行：主数据非空时，`product_model` 必须是 `mes_products` 中已启用的产品；`station_code` 非空时必须是 `mes_stations` 中已启用的工站；主数据为空则保持自由文本（demo / 离线兼容）。**不再限制同产品同工站只能有一个启用流程**——一个工站可以绑定多个流程，由执行台在扫码前选择。

`start_test()` 启动前额外校验：脚本绑定的 `station_code` 与本次运行的工站不一致时返回 409，防止在错误工站执行流程。本次运行的工站取请求里的 `station`（执行台选中的测试工站），没传时回退到工位策略的 `settings.station_id`；单步调试没指定工站时跟随流程绑定的工站，不会被终端默认工站误拦。

## 7.13 `aging.py` / `aging_worker.py`：老化测试

进程模型见 2.3，表结构见 6.11，接口见 7.9 的“老化 API”。两个文件的分工：

### `aging.py`：服务端的管理器

模块级函数：

- `extract_steps(definition)`：从流程定义取出要循环执行的测试项（深拷贝，只留执行需要的字段）。v1 直接取 `steps`；v2 要求主流程全是 `test` 节点，遇到控制节点抛 `AgingError` 并指出是哪个节点；含 `flash` 动作、没有测试项同样拒绝。屏蔽（`disabled: true`）的测试项直接跳过、不参与校验与执行——被屏蔽项里的烧录/人工动作不再拦住老化任务；全部屏蔽时抛 `AgingError`。
- `referenced_comms(steps)`：流程用到的通讯项 → 协议类型（测试项没写 `comm` 时就是该协议的内置项）。
- `watchdog_seconds(steps, interval_s)`：看门狗阈值 = max(60 秒, 2 ×（Σ 每项超时 ×（重试 + 1）+ 循环间隔）+ 30)。

`AgingManager`（`app.py` 持有一个实例 `aging_manager`）：

- 生命周期：`start()`（服务启动：`recover()` 把残留的 RUNNING 通道标为 INTERRUPTED，再 `ensure_started()` 起监视线程）、`shutdown()`（请所有通道停止、等 `STOP_GRACE_S`，仍不结束的强制结束）。测试没走 lifespan 时，首次启动通道会 `ensure_started()`。
- 任务维护：`create_job`、`update_job`、`delete_job`、`add_channels`、`remove_channel`、`set_comm`、`bind_sn`、`reset_channel`、`flow_preview`、`list_jobs`、`get_job`。
- 启动/停止：`start_channel`、`start_all`、`scan_start`、`stop_channel`、`stop_all`，核心是 `_launch()`——校验（扫码模式必须有 SN、通讯项必须存在）→ 按通道映射换掉测试项的 `comm` 并快照通讯项配置 → 组装子进程 spec → 事务内复检并标 RUNNING → 放进 `_pending` 交给监视线程拉起进程（拉起较慢，不挡接口）。
- 监视线程 `_supervise()` / `_poll_once()`：处理 `_pending`（`_spawn()`）、用 `multiprocessing.connection.wait` 等待所有子进程的管道、`_drain()` 读消息并 `_handle()` 分派、`_check()` 做看门狗。线程里兜底捕获一切异常，不会退出。
- 消息处理：`step` / `cycle_start` 只更新内存里的“正在执行”；`cycle` 调 `_record_cycle()` 在一个事务里写轮次记录并更新通道累计（`_apply_summary`）；`done` 调 `_finish()` 写最终状态、回收进程与管道。
- 异常兜底：子进程退出但没有 `done` 消息 → ERROR“通道进程异常退出（退出码 N）”；停止命令 10 秒没响应 → 强制结束；超过看门狗阈值没有消息 → 强制结束并标 ERROR；`Process.start()` 失败 → ERROR“通道进程启动失败”。`_RESET_SQL` 是清零通道统计的公共语句。

线程安全：`_active` / `_pending` 由 `RLock` 保护；扫码上通道在锁内串行选通道，两把扫码枪同时扫不会抢到同一个通道；数据库每次操作都是独立短连接。

### `aging_worker.py`：通道子进程

- `channel_worker_main(conn, spec)`：子进程入口。任何异常兜底成最终结果（ERROR）经管道报回；Ctrl+C 同时发给服务端和所有子进程，按“服务停止”收尾。
- `_Link`：管道的一端。`stop_command`（收到停止命令，本轮收尾后把结果报回去）和 `parent_gone`（管道断开，服务端已退出，直接结束）是两个独立标志；`send()` 只在后者抛 `_ParentGone`。
- `run_channel(send, stop_requested, spec)`：主循环。每轮先查停止、轮次上限、运行时长（累计运行时间，跨多次启动），再 `run_cycle()`；一轮结束把结果和累计（`pass_count` / `fail_count` / `elapsed_s` / `values` / `stats`）报给服务端；失败按 `fail_policy`（`stop` 立即停，`continue` 到 `fail_limit` 停）；循环间隔由 `_wait_interval()` 分段等待、随时响应停止。完成后只要出现过失败轮次，结果就是 FAIL。这个函数不依赖进程和管道，可以直接在进程内调用做单元测试。
- `run_cycle()`：一轮。顺序执行测试项，各项的重试与 `on_fail` 语义同 v1 执行器；被打断的测试项记为“手动停止，本项未完成”，本轮状态 STOPPED、不计入通过/失败；意外的异常记为失败轮次而不是让进程退出。连接缓存 `protocols` 由调用方创建和关闭：通过的轮次之后连接保持打开（带自动复位电路的板子重开串口会被复位，BLE / CAN / J-Link 重连也费时间），通道结束时统一释放。
- `_run_step()`：调 `TestExecutor._execute_actions(..., cancel=stop_requested)`，捕获 `RunCancelled` 转成 `_Stopped`。
- `ChannelRunner(TestExecutor)`：子进程里的执行器。`_protocol()` 用快照里的通讯项配置建连接，`_flasher()` 直接拒绝（老化不支持烧录）。
- `collect_metrics()` / `accumulate_stats()`：指定了监控变量就按名字取（支持点路径），否则自动收集数值变量（对象变量展开一层记为 `变量.字段`，上限 32 个）；统计累计 min/max/sum/count。

子进程不导入 `app.py`，所以不会在子进程里再建 FastAPI 应用或数据库初始化。

## 7.14 横向支撑：`audit.py` / `backup.py` / `maintenance.py` / `comm_resources.py`

### `audit.py`：操作日志

- `AuditMiddleware`：ASGI 中间件，压在认证中间件**内侧**（`app.add_middleware` 后注册的在里层），这样记录时能拿到已解析的登录用户。等响应发完再落库，日志写失败不影响请求本身。
- `AuditLog.attach(app)` / `template_of(scope)`：把实际路径还原成路由模板（`/api/reports/123` → `/api/reports/{report_id}`），日志里不出现具体 ID。
- `record(...)`：写一条日志（登录、越权访问和中间件都走它），任何失败都吞掉。
- `record_request(scope, status_code, response, duration_ms)`：只记 `POST/PUT/PATCH/DELETE`，跳过 `SKIPPED_PATHS`（登录由登录接口自己记；扫码预检、组帧预览是高频的只读型 POST）。不读请求体，只从路径参数和响应里按 `TARGET_KEYS`摘标识与名称；操作名查 `ACTION_LABELS`，没有的按“方法 路径”显示。
- `list(username, action, limit, offset)`、`purge(keep_days)`：查询与按天数清理。

### `backup.py`：备份与恢复

- `BackupManager.create(auto=False, kind=None)`：`sqlite3` 在线备份接口导出数据库（服务运行中也能备，拿到的是一致快照）+ 数据目录下除 `backups/`、`logs/`、`updates/`、`restore-previous/` 外的**每个**子目录（固件仓 `firmware/`、运行包、NC 文件、报告、摄像头图片……以后新增的数据目录不用改这里就自动被覆盖）+ 数据目录下的其它文件（不含 PID）+ 生效配置文件的留档副本（放在 `conf/`，恢复时不覆盖现网配置）+ `manifest.json`（格式 2：备份时间、程序版本、备份类型、库字节数、各目录的文件数与字节数、文件清单、跳过了什么），打成 `backups/testsystem-YYYYMMDD-HHMMSS.zip`（自动备份多一段 `auto-`，安装更新前的快照多一段 `pre-update-`，同一秒内撞名追加 `-2`、`-3`）。先写 `.partial` 写完再改名，中途失败不会留下半截文件；写之前按原大小的 1.2 倍检查磁盘剩余空间，不够就不写。主服务端用同一个类（`db_file_name="hub.db"`），备份的是全部终端汇总上来的数据。三种类型：手动 / 自动 / 安装更新前的快照（`pre_update` 快照只留最近 3 份，单个超过 512 MB 的目录跳过并记在清单里）。
- `list()` / `describe(path)` / `path(name)` / `delete(name)`：名字必须符合 `NAME_PATTERN`（防止 `../` 之类路径穿越）；清单读不出来的标 `broken`。
- `prune(keep)`：只删旧的**自动**备份，手动备份不受影响；`prune_pre_update(keep)`：轮换安装更新前的快照；`latest_auto_time()` 按文件名取最近一份自动备份的时间；`auto_backup_if_due(interval_hours, keep)`：距上次自动备份超过间隔才备，备完按份数轮换。
- `restore_backup(archive_path, data_dir, db_file_name, pid_file_name)`：`service_pid()` 发现 PID 文件记录的服务进程还活着就拒绝；清单里记录的库名与本次角色不一致（终端 `testsystem.db` / 主服务端 `hub.db`）也拒绝；校验 zip（必须是有效 zip、含数据库、条目不越出临时目录，只解压清单登记的数据目录与文件）→ 备份里的库必须打开并通过 `PRAGMA integrity_check` → 当前数据（库及其 `-wal/-shm/-journal`、清单登记的每个数据目录与文件）整体挪到 `restore-previous/<时间戳>/` → 换成备份里的那一份（备份时没有的目录恢复后也没有，原来的在 `restore-previous` 里）。格式 1 的老备份（只有数据库与固件仓）按原行为只恢复固件仓。任何一步出错都在动原文件之前退出。

### `maintenance.py`：后台维护

`Maintenance` 在守护线程里先跑一轮 `run_once()`，之后每 6 小时（`INTERVAL_S`）一轮：

1. `aging_manager.purge_cycles()`：删除超过 `aging_keep_days` 的“通过”轮次记录。
2. `audit_log.purge()`：删除超过 `audit_keep_days` 的操作日志。
3. `auto_backup` 打开时 `backups.auto_backup_if_due(...)`：按间隔自动备份并只保留 `backup_keep` 份。

三项互相独立，一项出错（磁盘满、目录无权限）不影响其余，也不会影响服务；后台线程与系统设置页的「立即清理过期记录」（`POST /api/maintenance/purge`）用同一把锁排队执行。`start()` 幂等，`stop()` 置停止标志并最多等线程 2 秒。

### `comm_resources.py`：通讯资源占用

`resource_key()`、`resource_label()`、`ResourceRegistry` 的说明见 7.9 的“通讯资源占用”。

## 7.15 `config.py`：运行配置与日志

要部署到服务器上，监听地址、数据目录这些不能写死在代码里，也不该每次靠环境变量。`config.py` 把配置来源收敛到一处，数据库、固件仓、会话 Cookie 都从这里取值。

### `Settings` 与 `load_settings(overrides, environ)`

- `Settings`：一次运行生效的全部配置——`host`、`port`、`data_dir`、`secure_cookie`、`log_level`、`config_path`（`None` 表示没用配置文件）；`log_dir` 是数据目录下的 `logs/`。
- `load_settings()` 按 **命令行 > 环境变量 > 配置文件 > 默认值** 合并。`overrides` 是启动器 `_parse_overrides()` 从命令行取出的键（`config / host / port / data_dir / log_level`，没传的不参与）；环境变量是 `TESTSYSTEM_CONFIG / DATA_DIR / HOST / PORT / SECURE_COOKIE`；默认值 `127.0.0.1:8000`、`secure_cookie=False`、日志级别 `info`。端口越界、日志级别不认识、`--config` 指向的文件不存在都抛 `ConfigError`，启动器打印 `配置错误：…` 后以非零码退出。

### 配置文件：`config_file_path()` / `load_file_settings(path)`

- 位置：环境变量 `TESTSYSTEM_CONFIG` 指定的文件（必须存在）；否则打包版先找程序目录的**上一级**（与启动脚本同级）的 `testsystem.conf`，再找程序目录里的（0.15.1 及更早的旧布局）；源码运行找当前目录下的 `testsystem.conf`；都没有返回 `None`。主数据服务端 / 云端换文件名（`testsystem-hub.conf` / `testsystem-cloud.conf`），规则相同。
- 格式是 TOML，用标准库 `tomllib` 读，认这些段：`[server] host / port / ssl_certfile / ssl_keyfile`、`[paths] data_dir`、`[security] secure_cookie / login_hints`、`[log] level`，以及终端预置主服务端连接的 `[hub] url / enabled / enroll_code / discovery / discovery_port`（合并成 `Settings.hub`，启动时由 `app.apply_hub_provisioning()` 写进同步配置）。主数据服务端的 `[hub]` 段另由 `hub/config.py` 读。不认识的键**忽略**（旧版本程序也能读新版本的配置文件）；认得的键类型不对、端口越界、级别不认识则抛 `ConfigError`。相对的 `data_dir` 按配置文件所在目录算——整个部署目录挪到别处不用改配置。
- `_load_toml()` 按（路径、修改时间、大小）缓存解析结果：`flasher.firmware_dir()` 这类运行中会反复调用的函数不必每次读文件，改了配置文件也会自动失效。

### 打包与源码的位置差异：`is_frozen()` / `program_dir()` / `data_dir_for()` / `default_data_dir()` / `migrate_legacy_layout()` / `static_dir()`

打包版（`sys.frozen`）的“程序目录”是可执行文件所在目录，前端页面在 `sys._MEIPASS` 下的 `testsystem/static`；源码运行的“程序目录”是当前工作目录，前端页面是包内的 `static/`。数据目录默认在程序目录的**上一级**、与程序目录并列（终端 `data`、主服务端 `hub-data`、云端 `cloud-data`；源码运行仍是当前目录的 `data`）——所以打包版不再跟着启动时的工作目录走（从“启动.bat”、快捷方式、systemd 启动都不会各建一个数据库），在线更新整个换掉程序目录时数据原地不动。

`migrate_legacy_layout()`：0.15.1 及更早的打包版把 `data/` 与 `testsystem*.conf` 放在程序目录**里面**，新版本第一次启动时把它们挪到外面，只在打包版且**没有歧义**时做——配置文件是“程序目录里有、外面没有、没用 `TESTSYSTEM_CONFIG` 显式指定”才挪；数据目录是“按配置算出的生效目录正好是新的默认位置、新位置还没有库、老位置有库”才整目录改名挪过去（同一块磁盘上瞬间完成）。配置把数据目录明确指到程序目录里面的就不动，启动时打印说明提醒改配置；挪不成（被占用）也不影响启动，沿用原位置并在重启时再试。返回（给人看的说明，启动时打印；没挪成时是这次要继续沿用的老数据目录）。

### 生效配置：`set_active_settings()` / `data_dir()` / `secure_cookie()`

`main()` 在启动服务前把合并好的 `Settings` 登记（`set_active_settings`），`database.py`、`flasher.py`、`auth.py` 经 `data_dir()`、`secure_cookie()` 取值，命令行 `--data-dir` 这类覆盖因此对整条链路生效，这三处也不必各自再读环境变量。没有登记时（测试里直接导入模块、`--restore`）退回“环境变量 > 配置文件 > 默认值”。

### 日志：`configure_logging(settings)` / `reset_logging()`

- 根 logger 同时输出到控制台（stderr）和数据目录的 `logs/testsystem.log`（`RotatingFileHandler`，5 MB 一份、保留 5 份，UTF-8），格式 `时间 级别 [记录器] 内容`。日志目录建不出来（比如只读介质）时只用控制台并打印提醒，服务照常启动。
- uvicorn 用 `log_config=None` 启动，沿用根 logger，访问日志和错误日志进同一个文件；`utils.log_exception()` 在根 logger 有处理器时走 logging，后台任务的异常也进文件。
- 自己装的处理器都打了 `_testsystem` 标记，`configure_logging()` 重复调用先撤掉上一次的，`reset_logging()` 只撤这些并还原根 logger 的级别，不碰别的库装的处理器。

### `describe(settings)` 与 `--check`

`describe()` 把生效的配置写成几行文字（版本、配置文件、监听地址与可访问范围、数据目录、日志文件、安全 Cookie），`main()` 记进日志。`__init__.check_main(settings)`（命令行 `--check`）不导入 `app`、不启动服务，逐项检查并打印：前端页面文件、数据目录可读写、数据库能打开、`openpyxl` 与各硬件驱动库能否导入（驱动缺失记为提示而不是问题——只用仿真器的部署也正常）、端口是否空闲（被本系统自己占着算通过）。有问题退出码 1，否则 0，适合写进部署脚本和巡检。

## 7.16 `flow_table.py`：Excel 表格导入 / 导出

在“一行一个测试项”的简易表格和 v1 步骤式流程之间互转，并提供流程导出（详细表格格式，一行一个动作）。表格格式见[用户使用手册 4.5 节](USER_MANUAL.md)；规则的权威出处是模块顶部的 `COLUMNS`（简易模板列）与 `DETAIL_COLUMNS`（导出详细格式列，每列的内部键、表头、别名、是否必填、帮助文字）和模板里的「说明」工作表——模板与解析共用同一份定义，改列只改 `COLUMNS`。

### `read_workbook(data, sheet=None) -> WorkbookTables`

- `_check_container()`：先确认是 zip 容器（xlsx 的外层格式），并检查解压后的总大小（上限 50 MB，防解压炸弹）。`.xls` / CSV 在这里被拦下，提示另存为 `.xlsx`。
- `openpyxl` 只在导入模板 / 表格时才延迟导入（`_openpyxl()`），缺了给出安装提示而不是一个难懂的 `ImportError`。
- `_find_header()`：在前 30 行里找含「测试项名称」的那一行当表头（表格上方可以有标题行）。表头按 `_keyword()` 归一后匹配（NFKC 全角转半角、去空白、转小写），所以「超时(ms)」「超时（毫秒）」「超时时间」都是同一列；同一列出现两次取左边那个；认不出的表头记进 `unknown_headers`（后面变成警告，列本身忽略）。
- `_cell_text()` 把单元格统一转成文本（整数不带小数点、布尔转 `true/false`、日期转时间字符串）。空行跳过，每行记住自己的 Excel 行号。
- 同时读「流程信息」工作表（两列：项目、值）里给的流程名称 / 型号 / 工站 / 复测次数默认值。`sheet` 不指定时取第一张非辅助工作表（「流程信息」「说明」不算）。

### `build_definition(tables, comm_items, comm_labels) -> BuildResult`

逐行生成测试项，行内动作顺序固定为 **主动作 → 文本提数 → 结果断言 → 打印变量**：

- 协议与通讯项：「协议」留空沿用上一行（合并单元格因此可用）；「通讯项」填显示名时经 `comm_labels` 换成名字，并据此反推协议；不存在的通讯项只报一次（后面的行沿用它，逐行重复报没有意义）。
- `infer_main_action()`：「动作」留空时按填了哪些列判断（填了发送数据且带保存为 / 判定 / 提取 / 打印 → 发送并等待响应，只有发送数据 → 仅发送，其余见用户手册）。
- 值的类型由 `_typed()` 决定：默认按文本；`json:` 前缀强制按 JSON；设备操作 / 固件烧录 / 设置变量的行（`STRUCTURED_MAIN_ACTIONS`）结果是数字或对象，按 JSON 解析（带英文双引号的当 JSON 字符串，其余如 `OK`、`1.0.0` 仍是文本）。期望值再按判定方式收口（`_expected_value()`）：区间 → `[下限, 上限]`，数值比较 → 数值，其余按文本或按内容解析。
- 「判定对象」留空取本行刚产出的变量（提取存为 / 保存为 / 设置的变量），都没有时取 `last_response`。
- 延时行的「超时(ms)」留空时放宽到 `max(5000, 延时 + 1000)`，否则会按默认 5 秒判失败。
- 行错误一次收集成 `{row, column, message}`（列名用模板表头，用户在 Excel 里找得到）；随后用 `compile_script()` 做编译校验，`_map_compile_errors()` 把 `steps[i].actions[j].字段` 换算回 Excel 行号和列名。有任何错误时不返回定义。

### `import_table(...)`、`export_workbook(...)` 与 `template_workbook()`

- `import_table(data, sheet, *, comm_items, comm_labels) -> dict`：读表 + 转换的组合，返回接口需要的全部字段（`sheet`、`sheets`、`meta`、`rows`、`comm_items`、`definition`、`valid`、`errors`、`warnings`）。`comm_items` 是“通讯项名字 → 协议类型”、`comm_labels` 是“显示名 → 名字”，由 `app.py` 从 `protocol_configs` 表取。`read_workbook()` 按表头是否有「动作序号」列区分简易/详细格式；详细格式由 `_build_detail_definition()` 解析（第一行测试项信息，后续每行动作，按 `DETAIL_STEP_KEYS`/`DETAIL_ACTION_KEYS` 归组，`_parse_detail_action()` 生成动作并把未直接映射的字段从「动作参数(JSON)」合并回来）。
- `export_workbook(definition) -> bytes`：把 v1 步骤式流程写成详细格式工作簿（「测试流程」+「流程信息」（含流程变量 JSON）+「说明」；`动作序号` 列用于导入识别；`_encode_text_cell`/`_encode_value_cell` 保证首尾空白、`json:` 前缀、数字/布尔/数组/对象等类型原样读回）。控制流（v2）与空流程抛 `FlowTableError`（接口转 422）。导出→导入可无损还原测试项字段与全部动作（17 种全部支持，包括 `probe_alloc`、`confirm`/`input`/`camera_view`/`read_signals`/`calc`/`ble_provision`、`detail` 折叠说明及高级字段）。
- `template_workbook() -> bytes`：生成简易导入模板——「测试流程」（8 行仿真器示例；动作 / 判定方式 / 失败后 / 编码 / 协议列带下拉选项）、「流程信息」、「说明」。
- 「流程信息」表的 `_INFO_KEYS` 另认「运行收尾动作」/「收尾动作」一行：`_read_info()` 按 JSON 解析成 `finish_actions`（解析不了就原样交给 `compile_script()` 报「finish_actions 必须是动作数组」，这类错误不带行号），简易与详细两种格式的构建器都把它并进定义；`export_workbook()` 的「流程信息」里原样写回（没写该字段留空、`[]` 写 `[]`、自定义写动作数组）。

上限：文件 5 MB（接口层）、解压后 50 MB、100 行（与 `compile_script` 对 v1 流程的上限一致）。表格只能表达按顺序执行的步骤；条件 / 循环 / 并行 / 子流程不在表格里，导入后在流程编排里补；结构化帧、按字段拆分、CAN 的收发 ID 等导出时写入「动作参数(JSON)」列以便无损往返。

## 7.17 `version.py`

`APP_VERSION` 是程序版本号的唯一出处：FastAPI 应用信息（`/docs` 页顶部）、`/api/health`、`--check` 和启动日志显示的都是它，`build.py` 用它给发布包命名。它与 `pyproject.toml` 的 `version` 是两处手写，改版本要一起改——`build.py` 构建前会核对，不一致直接报错。

## 8. 前端详细说明（Vue 3 单页应用）

前端源码位于 `src/testsystem/frontend/src/`，使用 Vue 3 `<script setup>` + TypeScript；构建产物输出到 `src/testsystem/static/` 由 FastAPI 托管。视觉为曜石灰 + 琥珀金深色设计系统（v4）：中性曜石灰分层表面 + 琥珀金主色，金色只留给主按钮和当前导航项，次要文字对比度 ≥ 4.6:1，字号 / 圆角 / 间距收敛，数字等宽对齐；全部颜色令牌化（`var()`/`color-mix()` 引用），与旧版蓝黑科技风（v2 及之前）形成明显区分。

两条交互约定：① 危险或不可逆的操作（删除、彻底删除、放弃未保存的修改）一律走全局确认框 `confirmDialog()`，页面里不再使用 `window.confirm / prompt / alert`（内嵌浏览器不支持 `prompt`，原生框也没法自动化）；② 跨页面的结果提示统一走右下角 Toast，页内的状态说明放在就地横幅 / 提示条里。布局按产线习惯：常用动作放在视线落点上（执行台的「开始测试」紧挨扫码框、扫完自动回焦），只有管理员用的设置收进「系统」分组。

## 8.1 应用骨架

- `main.ts`：创建 Vue 应用、注册路由、引入全局样式并挂载 `#app`。
- `router.ts`：`navItems` 数组同时驱动侧边栏导航与 hash 路由注册；`meta.feature`/`meta.adminOnly` 标记功能键与仅管理员页面。全局守卫先探测会话，未登录跳 `/login`，无权限回落到第一个可见页面（`firstAllowedPath()`）。`navItems` 的 `group` 字段决定导航项落在“生产执行 / 工程配置 / 系统”哪一组；一个功能都没有的账号落到 `/no-access`（未分配功能页）。带参数的地址由目标页面自己读取，如 `#/protocols?name=serial_2`（直达某通讯项）、`#/reports?status=FAIL`（执行台「查失败报告」）。
- `App.vue`：登录页（`meta.public`）直接渲染路由；登录后展示「侧边栏 + 顶栏 + 内容区」骨架。侧边栏自上而下是品牌、按三组分段的功能导航（按角色与功能授权过滤）、用户会话（头像、显示名、“角色 · 账号”，以及「密码」「退出」两个按钮）。顶栏左侧是收起 / 展开侧边栏的按钮（收起后成图标栏，给执行台让出宽度）和工位状态芯片（工位编号 + 后端连通灯，健康检查每 15 秒一次）；右侧依次是“仍在使用初始密码”提醒（仅当前账号还在用初始密码时出现，点击打开修改密码）、声音提示开关（所有页面共用，状态存 `localStorage`）、实时时钟和角色徽标。`App.vue` 同时挂载全局悬浮组件：Toast、确认框、报告详情弹窗、新建通讯项弹窗、本地文件选择器。
- `pages/LoginPage.vue`：左侧品牌区（产品标语 / 特性列点），右侧登录卡。`GET /api/auth/login-hints`（免登录）只对密码仍是初始值的默认账号返回凭据，有则显示「初始账号」说明和一键填充的快捷按钮，改过密码后整块自动消失；登录成功把 `default_password` 记进会话。

## 8.2 设计系统 `styles/main.css`

- `:root` 设计令牌：分层表面色（`--bg`、`--surface` / `-2` / `-3`、`--surface-glass`）、边框（`--border`、`--border-strong`）、四级文字色（`--text` 正文、`--text-2` 次级、`--text-3` 辅助——深底上对比度 ≥ 4.6:1、`--text-4` 仅禁用态与装饰）、主色琥珀金（`--primary`、`--primary-strong`、`--primary-soft`、`--on-primary`）与暖橙辅色（`--accent`）、链接色（`--link`，中性蓝）、语义色及各自的淡底（pass / fail / running / pending / warning，带 `-soft`）、圆角（`--radius` 8 控件 / `--radius-lg` 12 卡片）、阴影、字体（`--font-sans`、`--font-mono`，`--mono` 是别名）、布局尺寸（`--sidebar-w` 232，收起时 68；`--topbar-h`）。所有组件与页面均通过 `var()`/`color-mix()` 引用令牌，禁止散落硬编码色值。
- 分层结构：设计令牌 → 基础元素 → 布局骨架 → 通用组件；页面专属样式写在各 `.vue` 的 `<style scoped>` 里，打印规则单列在文件末尾。
- `body` 背景：纯色曜石灰底 + 左上角一束很淡的暖光，`fixed` 固定；不再铺网格纹理。
- 布局骨架：`.app-shell`（侧边栏 + 主区；`.collapsed` 把 `--sidebar-w` 收到 68px，文字隐藏只留图标）、`.sidebar`、`.nav-group-label`（分组小标题）、`.nav-item`（激活项淡金底 + 金色文字 + 左侧指示条——全站只有这里和主按钮用金）、`.topbar`（粘性，`--surface-glass` 毛玻璃）、`.station-chip`、`.warn-chip`、`.page-container`（页面内容淡入）。
- 通用组件：`.card` / `.card-header`（配 `.eyebrow` 眉题、`.count-badge`）、`.btn`（`btn-primary` 金色实心，一屏只放一个；`btn-secondary` 描边、`btn-ghost`、`btn-danger` / `btn-danger-ghost`、`btn-small` / `btn-large`；按钮里可用 `<kbd>` 标快捷键）、`.badge`（胶囊状态点，按 pass / fail / running / pending / stopped / interrupted / warning 着色）、`.field` / `.input`（聚焦为描边 + 焦点环）、`.toggle-row`（开关）、`.checkbox-field`、`.filter-bar`（筛选条）、`.data-table` / `.table-wrap` / `.table-actions` / `.table-footer`、`.pager`（分页）、`.section-tabs`（页内分区标签）、`.stat-strip` / `.stat`（一行数字指标）、`.notice`（提示条，`warning` / `danger`）、`.empty-state` / `.empty-row`、`.text-button` / `.icon-button`、`.role-badge`、`.skeleton`（加载骨架）、`.modal`（见 8.9）、`.toast`。
- 工具类：`.mono` / `.num`（等宽、数字对齐）、`.danger-text`、`.span-2`。
- 无障碍与动效：交互控件都有 `:focus-visible` 焦点环；系统开了“减少动画”（`prefers-reduced-motion`）时不播任何过渡与动画。没有纯装饰的循环动画，唯一的循环动效是执行台“测试中”的图标脉冲。
- `@media print`：隐藏侧边栏、顶栏、Toast 和页面内容，只保留标了 `printable` 的弹窗（报告详情），并整体切换成浅色变量、去掉边框阴影——打印出来是白底黑字的一页报告。

## 8.3 状态管理 `stores/`

- `session.ts`：当前登录用户、会话探测（`probeSession()`）、登录/退出、功能授权判断（`hasFeature()`）；`defaultPassword`（登录响应带来，存 `sessionStorage`）驱动顶栏的初始密码提醒，改密成功后 `markPasswordChanged()` 清掉它。
- `data.ts`：流程列表、主数据（产品/工站）、固件仓、工位策略的共享缓存；`reportsVersion` 作为报告列表刷新信号；工位记忆（`savedStation` / `rememberStation`，`pilot.station`）与流程记忆（`savedFlow` / `rememberFlow`，`pilot.flow`，键是 `产品|工站`）都存本机 localStorage——工位跟电脑走、流程跟「这台电脑的这个工位」走。
- `modals.ts`：报告详情、修改密码、本地文件选择器的全局开关；`modalStack` 记录弹窗的打开顺序，`AppModal` 据此给叠在上层的弹窗更高的 `z-index`。
- `toast.ts`：右下角通知队列，4.2 秒自动消失；`toastOnce(key, …)` 让同一个 key 只留一条（轮询报错时不会刷屏），`clearToastKey(key)` 清掉它。
- `confirm.ts`：全局确认框。`await confirmDialog({ title, message, confirmLabel?, cancelLabel?, danger? })` 得到 `Promise<boolean>`；`danger` 时确认按钮变红、默认焦点落在「取消」上（回车 / Esc 不会误触）。同一时刻只显示一个，新调用会先把上一个按取消结束。
- `carveraFiles.ts`：Carvera 工作站文件浏览的目录缓存。
- `commItems.ts`：通讯项摘要列表（`GET /api/comm-items`，`loadCommItems()` / `commItemsFor(protocol)`），流程编辑器按名字选用；`commItemCreator` + `openCommItemCreator()` 是全局“新建通讯项”弹窗的状态（通讯配置页与流程编辑器共用）。

## 8.4 通用库 `lib/`

- `api.ts`：统一 `fetch` 封装——对象 body 自动 JSON 序列化；非 2xx 提取 FastAPI `detail`/编译错误抛出可读 Error；连通性变化回调驱动侧边栏状态灯。
- `types.ts`：与后端响应结构对应的 TypeScript 接口。
- `format.ts`：时间/时长/值格式化、JSON 输入解析、智能类型转换、角色与 MES 状态文案。
- `promptFormat.ts`：人工弹窗提示文案的安全高亮解析——`formatPromptSegments(text)` 把 `**强调**`（暖黄底纹加粗）与 `[red|orange|yellow|green|cyan|blue]文字[/颜色]`（闭合可写 `[/]`）切成纯文本片段 + 固定色板样式，渲染端用 `{{ }}` 插值输出 `<span>`（不走 `v-html`，避免脚本导入注入），解析不了的标签原样保留；`InteractionModal.vue` 的 `message` 与 `detail` 都经它分段显示。
- `constants.ts`：协议图标与中文名（`protocolSymbols`、`protocolLabels`）、使用通用编解码的协议集合（`codecProtocols`）、动作/断言文案、数据转换选项（数值类型、字节序、校验算法、下发 / 响应格式）、Carvera 设备操作与参数规格（`carveraOperations`、`carveraParamSpecs`）、手动控制指令分组（`manualOpGroups`）。
- `stores/commSignals.ts`：通讯项信号目录缓存（`GET /api/comm-items/{name}/signals`，内置 + 自定义点表），流程编排与通讯配置共用；保存通讯配置后 `invalidateCommSignals()` 让下次重新拉取。
- `flow/SignalSelector.vue`：「读取设备信号」动作的分组多选（搜索、整组全选/清空、目录里已不存在的键标红）；`flow/VariablePicker.vue`：「＋变量」下拉，分组列出流程变量 / 已读取的设备信号 / `last_response`，点选插入 `${...}`，挂在断言实际值/期望值、设置/打印/提数、人工弹窗提示等支持模板的字段上。
- `sound.ts`：用 Web Audio 现场合成提示音，不依赖音频文件——`playPass()` 两声上行、`playFail()` 三声下行、`playAlarm()` 老化报警（三组高低双音）、`playTick()` 扫码确认音。`sound.enabled` 是全局开关（`localStorage` 键 `pilot.sound`，默认开）；浏览器要求音频上下文由用户手势解锁，所以第一次点击 / 按键时 `warmUpSound()` 预热。
- `scrollFollow.ts`：光标跟随。`revealRow(container, row, insetTop)` 把滚动容器里的某一行滚进可见范围——只改容器自己的 `scrollTop`（不用 `scrollIntoView`，那会连页面一起滚），下方留出约两行看得出“接下来还有几项”，直接跳到位不做平滑动画（平滑滚动靠动画帧推进，窗口不在前台时会停在半路）。`useScrollFollow(container, findRow, insetTop)` 在此之上管跟随状态：把返回的 `onScroll / onWheel / onTouchMove / onPointerDown` 绑到容器上，操作员用滚轮 / 触摸 / 拖滚动条滚走了就暂停（`following` 为 false），滚回来能看见光标或调用 `resume()` 时恢复；`reveal()` 只在跟随中才滚。生产测试页的明细表和单步调试窗口的步骤列表共用。

## 8.5 生产测试页 `pages/ProductionPage.vue`

按“扫完就走”的习惯重排，一屏之内只有一条从上到下的视线动线：

- 页头一行：标题说明 + 一行数字（今日 / 通过 / 不合格 / 一次通过率 / 累计，已删除的报告不计入）。
- 执行台卡片（通栏）：产品 → 工站 → 流程三级下拉（候选规则：启用主数据在前、未绑定工站保留“不限工站”、主数据外型号附加标注）→ **结果横幅**（通栏大字“合格 PASS / 不合格 FAIL / 测试中 / 等待扫码 / 不能开始”，隔几米也看得出；不能开始时直接写原因，如“该 SN 在本流程已测试合格”“串口 COM5 正被老化任务「…」通道 3 占用”）→ 扫码行（SN 输入框 + 「开始测试 F2」大按钮 + 「清空」在同一排）→ 预检反馈一行（第几次测试、能否开始、「查看已有报告」）→ 测试项明细表（进度条 + 逐项实测值 / 判定条件 / 耗时 / 结果；有「打印变量」输出的项可展开）。
  一个工站可以绑定多个流程：`matches` 列出全部候选，多于一条时流程标签带「N 选 1」、下拉描边提示“扫码前确认选对了”；默认选中这台电脑在「产品 + 工站」下上次用的那条（`stores/data.ts` 的 `savedFlow` / `rememberFlow`，localStorage 键 `pilot.flow`，键是 `产品|工站`），没有记忆时取第一条，切换即记住。`initScripts()` 先等工位策略就绪再定默认选择——流程列表比主数据先返回时，`ensureSelection` 会先收敛出“第一个产品 + 不限工站”的临时值，不能把它当成已选流程保留，否则终端工站绑定的流程永远轮不到；初始化期间的工位变化不写工位记忆（`priming` 标志）。
  **光标跟随**：`cursorIndex` 是光标所在的行——运行中是正在执行的测试项（两项之间指向下一项 / v2 刚登记的那一项），测完不合格停在第一条自己失败的项上。光标行加 `row-current`（行首 ▶、名字加粗），`watch([run.id, cursorIndex], …, { flush: "post" })` 换行时经 `lib/scrollFollow.ts` 把它滚进明细表的可视范围（表头吸顶，高度算作顶部遮挡）；换了一台运行先 `reset()`，不沿用上一台留下的“已暂停跟随”。明细表的可视高度由 `fitTable()` 按屏幕算（`clamp(96, 视口高 − 表格顶 − 16, 460)`），保证表格底边留在屏幕内——窗口缩放与每次光标换行时重算。操作员手动滚动明细表会暂停跟随，表头出现「回到当前项」（测完不合格时是「定位到失败项」）。
- 底部「测试辅助信息」折叠条（sticky 固定页底，默认收起，展开不挡明细表）：「最近测试报告」（最近 6 份，状态色点 + 合格 / 不合格，点击打开报告详情）和「失败项排行」（近 N 天失败最多的测试项及涉及的产品，天数后端可配、缺省 7 天；「查失败报告 →」跳到 `#/reports?status=FAIL`）。
- 运行中明细表右上角有「停止测试」按钮：二次确认后调 `POST /api/test-runs/{run_id}/stop`（与人工弹窗「终止测试」同一机制，见 7.9），设备动作返回或超时后按“人为终止”判 FAIL 并照常出报告。明细表**按流程完整列出测试项**：开始时即按脚本登记全部 PENDING，运行结束或终止后未执行的项按「待测」补齐，员工拉到底能看到剩余项目（v2 循环/并行动态产生的项在执行到时追加）；**条件分支一旦判定完成，未走分支下的测试节点不再占行**——`tableItems` 用 `previewRunTestNodes(currentDefinition, run.controls)` 按控制事件 `details.branch` 去掉未命中分支前缀下的测试项（条件尚未判定或正在执行时两个分支都保留），避免条件跳过的项残留永远 PENDING 的行。

键盘与焦点：光标默认停在 SN 框，扫码枪回车即预检；测试结束、点「下一台」清空后焦点自动回到 SN 框（输入框重新可用后下一拍再聚焦）；F2 开始测试（有弹窗开着时不生效）；在 SN 框里 Enter 等同「绑定 SN」。开启“扫码即测”后预检通过直接开始。上一台测完直接扫下一个 SN——新 SN 预检通过时自动清掉上一台的结果。运行轮询 450ms 一次，失败退避 1500ms；页面加载时探测活动运行并恢复。

## 8.6 流程编排页与大纲编辑器

`pages/ScriptsPage.vue`：页头一行标题与概况（「流程编排」+ 一句说明 + 流程总数 / 启用数），下面是一体式**工作台**——一块面板内左右分栏（左侧 252px 流程库 + 右侧编辑器，一条分隔线），不再是两张卡片并排。流程库头部是标题与折叠按钮（「«」折叠成窄把手，状态记 localStorage `pilot.scriptLibraryCollapsed`）；下面一行是「＋ 新建流程」（主按钮）/「导入」/「导出全部」与搜索、状态筛选；按产品分组的列表条目名称占满宽度，每条右侧的「⋯」菜单收起下载 JSON / 导出 Excel / 复制 / 停用启用 / 删除（不再在行内堆一排小按钮），组头 hover 露出「＋」。编辑器头栏分两行：第一行流程名（行内输入）+ 格式芯片（v1/v2）+ 版本芯片（脏时“● 未保存”）+ ↶ / ↷ 撤销重做 +「编译校验」「单步调试」与 v1 的「导出 Excel」（均为轻量工具按钮）+ 主按钮「保存新版本」（Hub 模式下是「保存草稿」，发布用流程发布条）；第二行是元信息行——产品型号 / 绑定工站 / 失败复测上限直接平铺成字段，加「全部项询问复测」一键勾选（一键设置流程里全部测试项的 `retry_ask`，勾选框上带 n/N 计数）与末尾的「运行收尾」下拉（默认：关主轴 · 退出激光模式 · 关外部输出 / 自定义动作 / 不执行，对应流程字段 `finish_actions` 的缺省 / 动作数组 / `[]`；选「自定义动作」时元信息行下方挂 `flow/FinishActionsEditor.vue`，首次切入预填默认三条；JSON 模式里还有没解析的输入时不允许切换档位）——右侧是简易/专家开关（只在流程图模式显示，与大纲工具行的开关共用同一记忆）和编辑模式切换（列表 / 大纲 / 流程图 / JSON）。未保存更改用修订号计数与已保存草稿引用跟踪（任何编辑递增 `draftRevision`，保存后 `markSaved()` 对齐；撤销/重做回到已保存草稿时不会误报未保存；保存防串写等需要精确对比的场景单独 stringify），Ctrl/Cmd+S 快捷保存，保存前调用 `/api/scripts/validate` 编译校验，结果以头栏下的横幅展示（报错可点击定位，流程图模式自动切过去定位到对应卡片）；响应里的 `warnings`（编译提醒）另起一条琥珀色横幅（`.validation.warn`，与错误的红色横幅分开），条目同样经 `locateError` 定位，toast 写「脚本编译校验通过（有 N 条提醒，见下方）」。导出 Excel 走 `POST /api/scripts/export-table`（当前草稿，含未保存修改）或 `GET /api/scripts/{id}/export-table`（已保存流程）。编辑区高度 `calc(100vh - 250px)`（最小 420px），随窗口撑满。

四种编辑模式共享同一份草稿（互斥挂载，任一时刻只渲染一个；默认跟随流程格式：步骤式进列表、控制流进大纲，用户手动切过之后本次会话内尊重用户的选择，格式变化不再自动跳）：

- **步骤列表**（`flow/StepListEditor.vue`，步骤式 v1 的默认模式；v2 也可手动切过来）：每一步一行摘要——默认只显示（圆形序号、名称、协议与动作数），点开就地编辑字段、通讯项与动作；行内 ↑↓ / 删除，工具行右侧「展开 / 收起」一次控制，提示收进 ⓘ 图标悬停说明。v2 控制流在列表里只列**顶层节点**：测试项照常展开编辑，条件/并行/循环/子任务显示类型与摘要、点击切到大纲继续编辑（结构编辑仍在树里做）。列表工具行「＋ 添加节点」菜单（`TypeAdder` 五类节点）与每条步骤插入线的 `＋`（测试项）/ `▾`（任意节点类型）都能插入**并行执行**、条件、循环、子任务；`model.ts` 的 `prepareNodeForInsert` 统一处理“v1 引入控制节点自动升级 v2 / 首个 subflow 补示例子任务”，列表与大纲共用。**长流程性能**：动作默认只渲染一行摘要（`flow/actionText.ts` 的 `actionSummary`），点开某个动作才创建 `ActionFields` 编辑表单（同一时刻只渲染一个）；「展开全部」按帧分批展开（每帧 4 步）；步骤卡片用 `v-memo`（只有变化的行重渲染）与 `content-visibility: auto`（屏幕外卡片跳过布局）。实测 63 步 / 664 动作：字段输入同步处理 0–0.7ms、滚动 16.5ms/帧无长任务、展开全部 ~190ms 逐步铺开。编辑走 `model.ts` 的 `moveStep` / `removeStep` / `insertActionAt` / `removeAction`（不可变更新，保持 v1）。步骤卡片之间和动作之间有细插入线（悬停相邻卡片时出现 `＋` / `▾`）：插入线可选择节点/动作类型，在任意位置插入；步骤行还有 `⧉` 复制节点（v2 容器连分支一起递归复制并重生成 ID），动作行有 `⧉` 复制动作。类型选择统一走 `TypeAdder` 的一次点击浮层菜单。
- 大纲树（`flow/OutlineEditor.vue`）：递归流程树（test/condition/parallel/loop/subflow，`flow/types.ts`、`flow/model.ts` 提供类型与不可变路径更新）渲染为可折叠缩进大纲——按折叠状态把树摊平成可见行数组（纯遍历零拷贝）。行样式是**无边框列表**：行首一个小色点表示类型（测试项不再逐行重复“测试项”字样，控制节点另有文字标签），接着是名称；V2 简易模式下每行下方显示一行自然语言摘要（选中/展开完整换行，专家模式改回行尾简短摘要），行内 ↑↓ / 复制 / 删除只在 hover 或选中时出现。工具行收成单排：左侧「＋ 添加节点」菜单、「＋ 测试项模板」、搜索；右侧子任务下拉（＋新建 / ×删除，删除带 `findSubflowReferences` 引用检查）、「流程摘要」、简易/专家切换，以及「⋯」菜单（展开全部 / 收起全部 / 键盘快捷键）。**默认不渲染右侧详情面板**（列表占满宽度）；点行选中后才在右侧展开详情面板（`flow/Inspector.vue`，条件/并行/循环/子任务的专用表单都在这里），面板右上角 × 或 Esc 可关闭。行内 ↑↓ 同层移动、复制（测试项）、删除；HTML5 拖拽排序，拖到组头（TRUE/FALSE/分支/循环体）追加进组、拖到容器行进第一个子组、拖到叶子行插到其后（`model.ts` 的 `moveNode` 带自包含校验，并修正“删除后目标路径下标前移”——只在目标序列与被删节点的父序列同级时才减）。条件的 TRUE/FALSE、并行分支、循环体渲染为组头行（文字 + 右侧淡线，不再是一整条深色块）。v1 草稿在大纲里呈现为编号步骤表，行首箭头展开该步骤的动作明细。
- **插入 / 动作就地编辑 / 键盘 / 搜索**：大纲的每个序列边界（根、TRUE/FALSE、各并行分支、循环体、子任务）都有 4px 细插入线，悬停相邻行时浮出 `＋`（直接插入测试项）和 `▾`（打开节点类型菜单）；插入线也是拖放目标，把行拖到插入线上可精确落到该位置。测试项行首箭头展开动作后，点动作行就在行下方展开 `ActionFields`（同一时刻只渲染一个表单），动作行有复制 / 删除 / 上下移，动作前和末尾有插入线，可在任意位置插入动作。`flow/Inspector.vue` 的动作区同样默认全部收起（点标题展开一个）、卡片之间有插入线、提供复制动作。键盘：`Enter` 在选中节点下方插入测试项（新节点直接进入就地改名），`Ctrl+Enter` 插入到选中容器的第一个子组，`Ctrl+D` 复制节点，`Delete` 删除并选中下一个，`Alt+↑/↓` 同层移动（移动后选中跟着节点走，可连续按），`↑/↓` 切换选中，`F2` / 双击名称就地重命名（Enter 提交 / Esc 取消），`Ctrl+Z` / `Ctrl+Shift+Z` 撤销重做，`Esc` 取消选择；输入框、弹窗（`modalStack`）或类型菜单打开时不接管按键。工具行搜索框按节点名称、动作内容、条件/子任务引用匹配，结果浮层点选后展开祖先后滚动定位（`Enter` 选第一条、`Esc` 清空）。`flow/TypeAdder.vue` 从“原生 select + 按钮”改为 Teleport 到 body 的 fixed 浮层菜单（一次点击添加、底部自动上翻、点外部/Esc/滚动关闭），节点类型与动作类型共用。
- v1 步骤列表：步骤式流程在大纲里按**编号步骤表**呈现（圆形序号 01/02… + 名称 + 协议与动作数摘要），行首箭头就地展开这条步骤的**动作明细**（动作类型 + 关键参数；点动作行就地展开 `ActionFields` 编辑）；工具行「⋯」→「展开全部 / 收起全部」一次控制所有步骤的动作明细——这是 v1 的可折叠部分（线性流程没有容器节点）。v2 大纲里的测试项行为一致（行首箭头展开动作明细），「展开全部 / 收起全部」同时作用于容器节点和测试项。折叠 / 动作展开状态放在模块作用域的 `flow/outlineState.ts`，大纲与 JSON 互斥挂载再切回来不丢失，换流程（`flowKey` 变化）时复位。
- 高级 JSON（`flow/JsonFlowEditor.vue`）：CodeMirror 6（语法高亮 / 行号 / 折叠 + one-dark 主题）直接编辑同一份草稿；文档变更防抖 300 ms 实时解析——合法即整引用替换草稿（实时生效，无需“应用”按钮），非法显示错误与行号、不写回；外部替换草稿（打开流程/保存回写）在编辑器没有正在进行的输入时同步，不打断编辑；同步文档的那次变更不当作输入回写（不标脏），并清除待解析任务，避免刚打开的流程被标成“未保存”。从 JSON 切走时还有没解析回草稿的输入会先确认（避免静默丢失）。
- **流程图时间线**（`flow/FlowTimelineEditor.vue`，控制流 v2 的默认模式，12-20 起第四种模式）：垂直时间线流程图——节点自上而下铺开成卡片（名称 + 动作摘要行），条件的 TRUE/FALSE、并行各分支、循环体渲染为常显**泳道**；点卡片就地内嵌 `Inspector` 字段编辑（复用大纲的全部字段编辑器，编译产物与后端 v2 JSON 一致）；插入线与节点调色板（`TimelinePalette.vue`）添加节点，`TimelineNode.vue` / `TimelineInsert.vue` 是卡片与插入线组件，`timelineCtl.ts` 是各时间线组件共享的控制器；简易模式同样生效（隐藏 ID 与未改动的高级项）。编译校验报错可点击、自动切到流程图定位到对应卡片；只读账号也能浏览。
- v1（步骤式）兼容：v1 草稿的常规编辑（字段 / 动作 / 排序 / 复制 / 删除）经不可变更新直接写回原始草稿、**保持 v1**（单步调试继续可用），只有添加控制节点时才 `normalizeDefinition()` 升级 v2。这条规则写在头栏的 v1 格式芯片悬停说明和步骤列表工具行的 ⓘ 图标提示里（原来占一行的提示条已去掉，页面更干净）；v1 步骤没有 `type` 字段，显示时合成 `test` 视图节点。
- 测试项的通讯项（详情面板共用 `flow/CommItemPicker.vue`）：「通讯协议」下拉显示中文类型名；「通讯项」下拉列出该类型的内置项（“默认”）与自定义项，下方是所选通讯项的连接 / 下发 / 响应摘要，以及「修改通讯配置」（`router.push('/protocols?name=…')`；跳走前由 `ScriptsPage` 的 `onBeforeRouteLeave(() => confirmDiscard())` 做未保存确认）和「+ 新建通讯项」（打开全局弹窗，创建后自动选进当前测试项）。引用的通讯项已不在列表里（`commItems.loaded` 之后仍找不到）时标红提示；切换协议类型时把 `comm` 清回默认。大纲行的摘要与详情面板显示中文协议名与自定义通讯项显示名，动作摘要会标出“结构化帧 · N 个字段”“按字段拆分”。
- 动作里的数据转换（仅 `codecProtocols` 里的协议显示）：`ActionFields.vue` 的「下发格式」「响应解析」下拉 + 三个子组件——`flow/CodecFields.vue`（数值类型 / 字节序 / 缩放，响应方向另有偏移与字节数，键名与通讯配置页一致，存在动作的 `codec` 里）、`flow/FrameFieldsEditor.vue`（结构化帧字段表：增删、上下移、按类型切换参数；防抖 300 ms 调 `/api/comm/frame-preview` 实时显示十六进制，`${变量}` 自动生成“示例值”输入框）、`flow/ParseFieldsEditor.vue`（帧头 / 校验算法与位置 / 字段表）。切回“沿用通讯配置”时清掉本方向的键，保持流程 JSON 干净；旧流程动作里的 `encoding` 字段以提示条展示并可一键清除。CAN 协议另显示「发送 ID」「响应 ID」。

`flow/preview.ts` 提供两套展开：`previewTestNodes(definition)` 把嵌套流程（条件 / 并行 / 循环 / 子流程）展开为全部测试节点列表供预览与计数；`previewRunTestNodes(definition, controls)` 在其上剔除 `controls` 里已判定条件（`type=condition` 且 `details.branch` 为 `then`/`else`）未走分支前缀下的测试节点，供生产页补齐行使用（正在执行或尚未判定的节点全部保留）。单步调试由 `components/DebugModal.vue` 实现：勾选断点创建调试运行，弹窗 940px 双栏——左列测试项进度（结果完整信息、打印值、可展开数据），右列当前动作列表与「动作输出」区（默认跟随最新执行完的动作自动滚动，点已执行动作行固定回看，「回到最新」恢复跟随），变量快照与打印输出合并为底部页签（变量标题说明当前是执行前还是执行后的值，调试结束后保留），支持继续/单步/单步（动作）/中止；暂停时动作列表光标停在即将执行的动作上、已执行的显示结果摘要。**调试会话找回**：弹窗每次打开都先查 `GET /api/test-runs/debug-active`，有未结束的调试运行就接着显示那个会话（提示“已找回暂停中的调试会话”），查完之前「开始调试」不可点——调试暂停多久由调试的人决定，期间一直占着工位，页面刷新或切走再回来后运行 ID 就没了，没有这一步就只剩重启服务一条路。`ScriptsPage` 进页面时也查一次：有未结束的调试运行就在页面顶部显示提示条（谁的调试、占着哪个工位），给出「继续调试」（直接打开调试窗口）和「中止」（确认后下发 `stop`，等运行结束再刷新）两个入口；调试窗口关闭后 `refreshActiveDebug()` 最多等 3 秒刷新提示条。调试对 v1/v2 都开放：断点候选由 `flow/model.ts` 的 `collectDebugTestNodes` 递归展开（v2 带 TRUE/FALSE、分支、循环体、子任务位置说明）；v2 起步即暂停时测试项还没登记，弹窗用 `paused_at`（节点 ID）回查定义补一行“即将执行”。

**流程文件导入导出**（`components/ScriptImportModal.vue` + `ScriptsPage.vue` 工具栏 + 条目「⋯」菜单）：流程库每个流程的「⋯」→「下载 JSON」把定义原样存成 `流程名-v版本.json`（`downloadScript()`，`safeFileName()` 去掉文件名里的非法字符），「导出全部」把启用中的流程打成 `{"format": "testsystem-flows", "exported_at": …, "scripts": […]}`（`exportAllScripts()`）；这两件 JSON 导出只在前端做。步骤式（v1）流程另有 Excel 导出：编辑器头栏「导出 Excel」走 `apiBlob()` 调 `POST /api/scripts/export-table`（导出当前草稿含未保存修改），条目「⋯」→「导出 Excel」调 `GET /api/scripts/{id}/export-table`（导出已保存版本）；下载文件名由 `downloadBlob()` 按流程名生成。控制流（v2）或校验失败由后端返回 422 并在 toast 里说明原因。「导入流程」弹窗四种模式：`pick`（选来源，并提供 Excel 模板下载链接）→ `single`（流程文件：`loadJson()` 先 `POST /api/scripts/validate`，通过后显示格式 / 测试项数 / 引用的通讯项）→ `table`（Excel：`loadTable()` 把文件作为请求体 `POST /api/scripts/import-table`，显示逐行动作摘要和带行号列名的错误，多工作表时 `switchSheet()` 切换）→ `bundle`（「导出全部」的文件：`prepareBundle()` 逐条列出，每条单独选“新建 / 替换 / 跳过”，`importBundle()` 逐条调接口并把结果写在行里，弹窗不自动关）。**导入不经过新的落库接口**：单个流程和表格在共用表单里确认名称 / 型号 / 工站 / 复测次数后，`saveOne()` 走 `POST /api/scripts`（另存为新流程）或 `PUT /api/scripts/{id}`（替换并存为新版本），主数据校验与手动保存一致；成功后发出 `imported`（页面刷新流程库并打开它）或 `changed`（只刷新流程库）。**是否“同一条流程”按「产品型号 + 工站 + 流程名称」判断**（`findMatch()`）：三者都对上才算已有流程、默认选“替换”；只是型号 + 工站相同、名称不同的，按新流程导入——一个工站可以绑定多个流程。`defaultTarget()` 在每次载入文件时重算默认目标（`findMatch()` 命中就替换，否则新建——不能只靠 `watch`，型号和工站可能与上一个文件完全相同而不触发），型号 / 工站改动时 `watch` 再跟着重选。文件里的型号不在主数据（或已停用）时下拉保留它并标注，让用户看见而不是悄悄变成空。

## 8.7 手动控制与通讯配置页

- `pages/ManualPage.vue`：一屏三段布局（`.mk-root` 容器查询，窄屏自动上下堆叠）——**顶部机器状态条**（连接标签 / 运行状态 / 刀号 F / 进给·转速 / 温度 / 进度 + 刷新 / 断开 / 回零 `$H` / 解锁 `$X` / 急停），**中部三栏**：左栏坐标 DRO（机床 G53 / 工件 G54 切换 + G54 偏置，`pilot.manual.droFrame` 记住选择）与点动面板（步距 0.01 / 0.1 / 1 / 10 / 100 mm；「连续」= 按住用 `move`（G91 G1）按进给速度分段走、松开即停、单次最多 30 mm，`pointerdown/up` + `setPointerCapture`；方向按机床行业标准坐标系标注：X+ 刀架右移、Z+ 抬刀、**Y+ 工作台前进**——编程坐标是刀具相对工件，A1S 的 X / Z 动刀架、Y 动工作台；回间隙位 / 回工件原点 / 设工件原点 / 工件 Z 清零；行程常量 `TRAVEL` = 302 / 212 / 121），中栏 3D 机床模型（`defineAsyncComponent` 懒加载 `CncModel3D.vue`，见下）与其上的工具条（视角 等轴测 / 前 / 俯 / 左、外壳 半透明 / 隐藏 / 实体、坐标系 / 刀路 / 跟随刀尖 / 摄像头开关、⟲ 回正、▶ 演示刀路、图例、「清空刀路」；工具条与图例的高度用 `ResizeObserver` 量成 `padTop` / `padBottom` 传给 3D 组件，取景与居中都避开这两块；演示提示跟在按钮后面随工具条换行；「▶ 演示刀路」只在 `machineBusy`（run/hold/jog/home）时禁用、未连接也能点，`@demo-end` 把 `demoOn` 置回 false，终端里发离线指令 `runOffline` 也会退出演示），右栏指令面板（`manualOpGroups` 分组页签用 `TAB_LABEL` 短标签 + 搜索过滤；成对的开关指令由 `TOGGLES` 合并成一个切换行——状态点优先取 `diagnose` / `status` 回读、设备不回读的按本地记录，默认参数见 `TOGGLE_DEFAULTS`，开 / 关两次执行的结果都回显在同一行；带参数指令行内字段与执行结果回显）与状态格；**底部**指令发送终端与执行日志。**连接卡是盖在 3D 视图上的浮层**（`.mk-connect`）：未连接时打开，已连接后点状态条的连接标签再打开（换连接 / 断开 / 返回手动控制）；串口 / USB / WiFi 分段选择、串口下拉 + 波特率、设备 IP / TCP 端口 + UDP 扫描、内置仿真入口，上次的连接参数存 `localStorage`。摄像头小窗（`CameraLiveView`；TCP 连接时直接用连接的 IP、否则在小窗里填 IP；摄像头走设备 WiFi 通道，与控制连接互不影响。**双击画面放大**：`.mk-pip` 加 `big` 类变成盖在 3D 视图区正中的大画面（`pipBig`，仅当有 `cameraHost` 时可放大；再双击 / `Esc` / 点 `.mk-pip-mask` 遮罩还原，关闭摄像头自动还原；标题条写「机载摄像头 · 双击画面还原」。只有 `.mk-pip-live` / `.camera-stage` 吃满剩余高度，标题条与地址表单 `flex: none`）默认关闭，随视图偏好一起记忆（`pilot.manual.viewPrefs`：外壳 / 坐标系 / 刀路 / 跟随 / 摄像头）。**指令发送终端**：文本模式把 `?` / `M3 S1000` 等按固件收包格式自动组帧（0xA1 单字节 / 0xA2 多字节，XMODEM CRC16），HEX 模式粘贴完整帧按 0x8668 结构校验后原样下发（`execute("raw_frame")`）；输入后 300ms 防抖调 `POST /api/manual/carvera/frame` 预览实际字节 / 解析结果（只解析不需要连接），回车或「发送」后应答解析进终端与执行日志，↑ / ↓ 翻历史，常用指令快捷按钮。**显式连接**：未连接时所有控制置灰、不轮询；连接后页面自身 0.8 秒状态轮询（运行 / 点动 / 回零期间约 0.25 秒；共享仓库仍是 2 秒一轮、上一轮未返回时跳过）。进入页面只调 `/connection` 恢复显示（不建连）；离开页面（路由切换或 `pagehide`）用 `sendBeacon` 调 `disconnect` 释放串口；执行中收到 409 即回到未连接。
- `components/DeviceFileManager.vue`：手动页「文件」页签顶部的**设备文件管理**（版式对齐 Makera Studio「文件存储」页：路径面包屑 + 名称 / 修改日期 / 大小三列，文件夹恒在文件前、点表头排序）。组件用 `v-show` 常驻（`ManualPage` 传 `active`），切页签不丢当前目录与上传任务；进入页签 / 连上 / 换设备时列目录，断开清空。**列目录**走 `GET /api/manual/carvera/files`（只用当前手动连接，未连接 409；后端还是旧进程没这个接口时提示「重启服务」而不是甩一句 404）；**上传**走 `POST /api/manual/carvera/files/upload`（请求体是文件原始字节），多文件排队逐个传，同名先 `confirmDialog` 确认覆盖（取消即跳过这些文件），传完刷新并核对每个文件确实出现在目录里（没有就标红——文件名不被机器支持时设备可能把它存成别的名字）；**新建文件夹**复用 `mkdir`（名称不许带空格：固件按空格分参数）。会话快照里 `current_op` 为 `upload_file` / `download_file`（含下方指令卡发起的传输）时视为设备被占用：目录导航 / 刷新 / 新建停用，传输结束后自动补一次列目录；点文件行只是回填路径（`select` 事件 → `ManualPage.onFileSelect` 写入下载 / 删除 / 重命名指令卡的参数框），不碰设备。请求序号 `loadSeq` 丢弃迟到的旧目录响应。
- 设备文件接口（`app.py`）：`GET /api/manual/carvera/files` 与 `POST /api/manual/carvera/files/upload` 经 `_manual_exec_context()` 拿当前会话的协议实例与指令入口（不持 `_manual_lock` 执行，传输跑几分钟也不挡状态查询）；上传内容先落 `TemporaryDirectory` 再走 `upload_file`，单文件上限 `MAX_MANUAL_UPLOAD_BYTES`（64 MB），设备文件名校验 `_device_file_name`、目录规范化 `_device_dir_path`（比 `/api/protocols/carvera/files` 多拦 `..`）。与 `/api/protocols/carvera/files` 的区别：未连接直接 409，不拿通讯配置页的配置临时建连。`carvera.parse_list_entry` 按行尾的「数字大小 + 日期」切名称（收集层 `_collect_load` 已把名称里的 0x01 还原成空格），带空格的设备文件名不会被截断。
- 后端会话：`app.py` 的 `_manual_session`（`_manual_lock` 保护）保存当前协议实例，`connect` 建连、`disconnect` 调 `protocol.release()`。`release()` 置 `_released` 标记并关闭串口/TCP，之后读写一律抛「连接已断开」，因此断开后在途请求、迟到的心跳都不会触发自动重连把串口重新占住。手动控制的会话实现在 `manual_session.py` 的 `ManualCarveraSession`（后台 500ms 状态 / 700ms 诊断轮询、指令串行 `_cmd_lock`、点动软限位与 Alarm 预检，见 [MANUAL_INTERACTION.md](MANUAL_INTERACTION.md)）。忙门禁按读写分类（2026-12-27）：`READ_OPS`（状态 / 诊断 / Config 读取 / 版本 / 机型等只读查询）被另一条指令挡住时等锁最多 30 秒（`READ_LOCK_TIMEOUT_S`）再执行，不再立即 422；会改设备的指令照旧立即 422「…已拦截本次…」；文件传输期间一律立即 422。机器配置页的整页读取（57 个 `config_get`）同时改成逐条串行下发（`MachineConfigTab.vue`），不再一次并发打满会话。
- `pages/ProtocolsPage.vue`：左侧通讯项导航**按协议类型分组**（组头：符号 + 类型名 + 驱动状态 + 「＋」新建；组内内置项在前、自定义项按创建顺序，`#/protocols?name=通讯项名字` 直达某一项、`?new=协议类型` 直接弹出新建，页面已打开时改地址参数同样生效），右侧按协议元数据动态生成字段表单 + 「设备信号（点表）」区（`components/SignalPointTable.vue`：内置信号只读可试读、自定义信号增删改并入 `config.signals`，试读调 `POST /api/protocols/{name}/signals/test` 用当前未保存配置临时连接）+ 完整 JSON + 连接测试；自定义通讯项在标题处就地「改名」（不用 `window.prompt`——内嵌浏览器不支持）、底部「删除」（被启用中的流程引用时后端 409 并列出流程名）；页底 Carvera 通讯日志（可折叠、可下载 .log）。右侧表单有未保存的修改时标题旁出现「有未保存的修改」标记，切换通讯项或离开页面（`onBeforeRouteLeave`）都会先确认；「测试连接」用表单里的当前参数验证但**不保存**（通过后提示“配置尚未保存”）。TCP / WiFi / Modbus TCP 的连接参数里有「允许多个连接共用」开关（`allow_shared`），默认关——这些设备按独占资源登记（见 7.9 的“通讯资源占用”）。

## 8.8 MES、固件、报告与账号页

- `pages/MesPage.vue`：按用途分成四个页内分页（`#/mes?tab=report|source|rule|master`，默认上报页不带参数）：**报告上报**（左接口连接、右报文内容，含模式 / 映射模板 / 预览）、**主数据来源**（模拟器 / HTTP 接口单选卡片，HTTP 时并排显示产品与工站的查询地址、列表路径、字段映射；模拟器时可关闭模拟数据）、**合格与复测**（`repeat_test_guard.enabled` 总开关 + 开启 / 关闭两种状态说明并排，当前生效的一侧高亮）、**产品与工站**（来源与同步时间一行 + 两张通栏表；来源以「MES / 本地」标签并入编号单元格，添加 / 编辑走 `AppModal`，弹窗里的所属产品从产品下拉选择）。前三个分页共用一个「保存配置」：`TAB_FIELDS` 按分页分组表单字段，`savedForm`（响应式）与当前表单比对出 `dirtyTabs`，页签上打小圆点、右上角显示「● 有未保存的修改」，保存成功后标记消失。产品与工站的增删改立即生效，不参与「保存配置」。
- `pages/FirmwarePage.vue`：固件仓清单（SHA-256 校验）、烧录通道（烧录方式预设，流程 flash 动作用；串口不写在通道里，在烧录台每行或流程动作里选）与登记固件（本地路径或上传入仓）；通道编辑器的「测试连接」用表单里的当前参数探测，不保存配置。固件仓还有**部件管理**：部件名单增删改名（名单存设置键 `firmware_components`，「通用」是未指定部件的保留口径），被固件版本引用的部件禁删（409）、改名时引用条目一并跟随；登记固件时选部件，清单可按部件筛选。
- `pages/FlashPage.vue`（烧录台）：每行一个工位——选烧录方式（命名通道，或行内手动后端 + 本行参数）、产品、固件、SN、目标；行内「参数」弹窗保存本行连接参数与**任务烧录选项**（擦除 / 校验 / 复位 / 总超时，随任务存 `flash_jobs.options_json`，不写进通道）；「开始烧录」逐行提交为 `flash_jobs` 任务，并行上限按设置 `flash_job_parallel`，切页 / 刷新后进度经 `row_job_ids` 恢复；槽位旁显示所选固件所属部件；完成的任务写 `flash_records` 并向主服务端同步任务快照。工作台状态（行参数 + 选项 + 工位绑定）整体存 `flash_bench_state`，单终端一份。
- `pages/ReportsPage.vue`：筛选条（SN 模糊、结果、MES 状态、产品型号、工站、完成日期范围；型号 / 工站候选 = 主数据 + 当前列表里出现过的值），「查询」生效、「清空条件」复位，分页（`Pager`，每页 50）；行内详情 / 上传 / 下载；顶部「导出 CSV」按当前筛选条件导出。管理员有「报告列表 / 回收站」两个分区：删除（确认后进回收站）、恢复、彻底删除与清空回收站（都要二次确认）。地址栏参数可直接带入筛选（`#/reports?status=FAIL`，只认已知的键和取值）；执行台跑完测试或报告弹窗里做了删除 / 恢复时经 `reportsVersion` 自动刷新。
- `pages/UsersPage.vue`（仅管理员）：顶部角色说明带（三种角色的默认功能，取自后端 `ROLE_DEFAULT_FEATURES`），下面是账号列表一张卡（搜索、「新建账号」；表格列出用户、角色徽标、可用功能芯片、状态、更新时间），行内「分配功能」「重置密码」「停用 / 启用」；新建账号、分配功能、重置密码都在 `AppModal` 里完成（重置密码要输入两遍新密码），停用账号需确认。不能停用当前登录的账号，后端还保证至少保留一个可用管理员。
- `pages/AgingPage.vue`（老化测试）：左侧任务列表（新建、状态、运行 / 失败计数、删除），右侧通道看板——任务参数标签、汇总数字带（通道数 / 运行中 / 通过 / 失败）、扫码框（扫码模式，回车即上通道；启动通道后焦点回到扫码框）、全部启动 / 停止、添加通道、导出 CSV；通道卡片网格。任务详情每 2 秒轮询、任务列表每 8 秒。对比上次轮询的通道状态：刚失败 / 异常的通道弹错误提示并响报警音（启动后不到一个刷新间隔就失败的通道也能报出来；同一个通道只报一次），刚完成（通过）的通道弹成功提示；轮询请求本身出错只用 `toastOnce` 提示一次。声音开关在顶栏，所有页面共用。清空 / 删除 / 全部停止等确认都走 `confirmDialog()`。

### 老化测试页的配套组件

- `components/AgingJobModal.vue`：新建 / 修改老化任务。选流程后调 `flow-preview` 显示能否用于老化、测试项、通讯项；扫码模式、通道数、循环间隔、运行时长、循环次数、失败处理与上限、监控变量（候选勾选 + 手填）。修改时流程固定，只改名称与参数。
- `components/AgingChannelCard.vue`：通道卡片。SN（扫码模式未绑定时可就地输入绑定）、状态徽标、轮次/通过/失败/运行时长、正在执行的测试项、监控变量最近值、通讯项映射下拉（独占型协议被两个通道同时选用时提示冲突）、启动 / 停止 / 清空 / 移除 / 详情。运行中蓝色描边（不做呼吸动画），失败 / 异常红色描边加淡红底；点了「启动」还在“启动中”时按钮就变成「停止」，可以取消启动。
- `components/AgingChannelModal.vue`：通道详情。最近一轮各测试项（含打印输出）、趋势（变量勾选 + `TrendChart` + 最小/平均/最大/次数）、轮次记录（全部 / 失败 / 已停止筛选、分页、失败轮次展开明细）、导出本通道 CSV；通道运行时每 4 秒刷新。刷新不打断正在看的内容：展开的轮次明细和筛选条件都保留；通道刚停下来时补拉一次，最后一轮记录和曲线终点不缺。用标准 `AppModal` 头部（`CHANNEL NN` 眉题 + 标题）和底部（导出本通道 CSV / 关闭），状态徽标放在信息栏里，分页用 `Pager`。
- `components/TrendChart.vue`：手写 SVG 折线图（项目没有图表库）。多条曲线共用纵轴、横轴按轮次先后，`ResizeObserver` 让 viewBox 宽跟随容器（文字和线宽不被拉伸），悬停显示参考线与各曲线的值；缺数据的点断开折线。

## 8.9 共享组件 `components/`

- `AppModal.vue`：通用弹窗容器（Esc / 遮罩关闭、锁定滚动）。标准模式用 `title` + `eyebrow`（眉题）+ `.modal-footer`（左侧 `.left` 放次要说明或危险操作，右侧放主按钮），`printable` 让它在打印时保留；`mandatory` 表示必须操作才能继续的弹窗（没有关闭按钮，Esc / 遮罩都不关，焦点圈定与弹窗栈登记照常）。不带 `title` 的旧式模式仍被单步调试、本地文件选择器、新建通讯项、老化任务弹窗使用。打开时按顺序压进 `modals.modalStack`，`z-index = 100 + 所在层`——确认框叠在报告弹窗之上时才看得见（以前两者同层，后挂载的反而被压住）。
- `ConfirmDialog.vue`：`confirm.ts` 的界面（常驻 `App.vue`）：取消在左、确认在右，Esc / 遮罩都算取消。
- `InteractionModal.vue`：人工确认 / 人工输入数值弹窗（`mandatory` 模式的 `AppModal`）。接收页面轮询到的运行详情，`interactions` 非空就弹窗：显示测试项名、提示文字与折叠详细说明（`interaction.detail` 存在时默认收在「查看详细说明」里；两者都经 `lib/promptFormat.ts` 解析 `**强调**` 与 `[颜色]文字[/颜色]` 高亮，纯文本分段渲染不走 `v-html`）、设备诊断状态面板（`interaction.diagnostics` 存在时渲染 `DeviceDiagnosticsPanel.vue`，弹窗宽度随之放宽到 640px）、倒计时（配了超时）；数值弹窗有输入框 + 单位 + 允许范围，前端先按范围拦一道，后端 422 的提示显示在弹窗里。是非题（`lib/inputMode.ts` 判断：动作显式的 `input_mode` 优先，否则允许范围恰好 0~1、没填单位、提示文字以问号结尾）不显示输入框，改成「否 / 是」两个按钮，分别提交 `input` + `0` / `1`（与手输等价，断言照常判断）；`input_mode=text` 时为文本输入框，提交字符串（去首尾空白、最长 128 字符），空值/超长在弹窗里提示。弹窗还承担执行器发起的两类问询：`kind=retry_ask`（测试项勾了 `retry_ask`，失败后问「重新测试此测试项 / 继续」）与 `kind=continue_ask`（运行带 `ask_on_fail`，步骤失败后问「继续后续测试 / 终止测试」，选继续覆盖该步骤 `on_fail=stop`）。按钮「终止测试」（二次确认后 `abort`）与「确认继续 / 提交数值 / 是 · 否」。「确认继续」与是 / 否按钮都不自动获焦（回车、扫码枪的换行不会替员工点掉确认或替员工选）；数值/文本弹窗出现或切换时焦点进输入框，窗口重新获得焦点时也把焦点放回去。409（交互已被别处处理 / 已超时）静默当作已处理。发出 `done` 后页面立刻刷新一次运行状态。生产执行台（`ProductionPage.vue`）与单步调试窗口（`DebugModal.vue`）各挂一个。`kind=camera_view` 的交互由 `CameraLiveModal.vue` 接管，这里跳过。
- `DeviceDiagnosticsPanel.vue`：人工弹窗里的「设备诊断状态」面板（`InteractionModal` 在交互带 `diagnostics` 时渲染）。分组展示「设备操控 → 设备诊断」页的变量（基本控制 / 状态监测 / 设备信息三组，只列测试项 `diagnostic_params` 勾选的那些；状态监测含 X/Y/Z/A 限位、探针、校准、急停、上盖开关、MQL、扩展输入（集尘器））；变量标签/取值定义与 `DiagnosticsPage.vue` 共用 `lib/deviceDiagnostics.ts`（新增/改名诊断变量改那一份，两处同步）。
- `MachineStatusCard.vue`：手动控制标签顶部的「机器状态」卡（设备诊断标签不再重复挂这张卡，只留基本控制 / 状态监测 / 设备信息三块）——**一行紧凑状态条**（`.status-strip`：运行状态 + 加工进度条占 1.5 份宽，刀具 T / 主轴 S / 进给 F / 激光 L / 探针 P 各一格，`flex-wrap` 窄屏自动折行），原始状态 JSON 收在右上角按钮里；与手动控制共享 `carveraConnection` 的连接与状态。探针电压为 0（机器上报 `W:0.00` = 控制器开机以来没收到无线探针的电压上报，固件只在收到上报时才更新、不轮询）时显示「无数据」并用 `title` 挂 `PROBE_ZERO_HINT`（`constants.ts`，与手动控制页状态格共用：按 Makera 官方排障首要原因是探针没和这台机器配对，附 10 秒自查步骤），不显示成「0.00 V」。
- `CameraLiveView.vue`：摄像头实时画面拉流组件（弹窗与手动控制页共用）。直连设备摄像头通道 `ws://<IP>:82/ws_video`，`onopen` 发 `start_stream`，收到二进制帧（每帧一张 JPEG）转 `URL.createObjectURL` 换 `<img>`；文本帧忽略；断线自动重连（2 秒 ×3 次），卸载 / 换 IP 即断开并 revoke 画面内存；实时 / 连接中 / 重连 / 失败状态都有角标或说明。
- `CncModel3D.vue`：手动控制页的 3D 机床模型（three.js + `OrbitControls`；与 SVG 示意图 `CncModel.vue` 是两个组件，SVG 版在 WebGL 初始化失败或网格加载失败时作兜底并附一行原因）。**模型是整机 CAD 装配体（`a1s-atc-000_asm.stp`）提取的真实网格**：脚本把 STEP 离散成 469 个零件、约 40 万三角形的网格，meshopt 压缩后作为静态资源随包分发（`lib/cncModel/a1s-atc.bin` + `a1s-atc.meta.json`，Vite `?url` 引入，打包时随 `static/assets` 收集；同一份数据也是原型片段的来源）。运行时 `lib/cncModel/machine.js`（纯 JS，类型面 `machine.d.ts`）的 `createMachineModule(THREE)` 只依赖 three 核心：内置纯 JS meshopt 解码器（宿主禁用 WebAssembly 时也能解，`lib.decodeScene`）、按桶（分组 × 材质）合并的静态网格、**运动组 `groups.{x,z,y,lid,door,shell,screen}`** 与旋转件（主轴转子 / 丝杆 / 风扇）、拖链弧长模型、效果层（灯带、照明、吹气、集尘、激光、探针状态灯与光环、浮动标签）。**外观是主题化科幻材质，不是实机涂装**：默认「曜石 · 霓虹」（`DEFAULT_THEME`；运行时另有 `holo` / `ice` / `violet` / `ember` 四套，页面只用默认）——PBR 材质 + 注入着色器的高光轮廓（fresnel rim）+ 台面全息网格 + 边光玻璃外壳（`pc`）+ 烟色亚克力（`smoke`，刀盒翻盖）+ 发光灯带 / 面板 / 状态灯，程序化柔光箱（PMREM）环境光照；**后期是自带的辉光链**（`makePost`：MSAA 半浮点渲染目标 → 阈值提亮 → 可分离高斯模糊 ×3 → ACES 合成，画布保持透明；不依赖 `EffectComposer`；帧时间 EMA 持续 > 40 ms 自动关掉后期退回直接渲染）。**运动与可见行为全部由运行时按机床状态驱动**：X 移动刀架（`groups.x`）与主轴滑块（`groups.z`，挂在 x 下）、Y 移动工作台（`groups.y`；刀库 / 探针座 / 刀盒翻盖 / 刀路都在台面坐标系里）、软限位 −302 / −212 / −121 与固件一致；**TOOLLOCKER 刀盒翻盖（`groups.lid`，挂在台面下）是纯机械联动、按工作台 Y 开合**：Y ≥ −20（工作台出来 / 回零 / 换刀位）时烟色亚克力盖板立在刀库后上方（CAD 姿态，朝前印白色 `TOOLLOCKER` 与 `12 + 1 ATC`），Y ≤ −70（工作台收进去加工）时依次抬起出槽 → 翻平 → 前移越过刀排 → 竖立盖在刀排正前方（同款烟色盖板 + 印刷字，刀具透过盖板可见），各段 smoothstep 过渡；位置来自 `A.lid = {hinge, center, closed}` 锚点（`build_scene.py` 的 `LID_HINGE / LID_CENTER / LID_CLOSED`），场景构建时把翻盖零件的实例矩阵平移到铰轴局部坐标、归入 `lid` 组（`rules.py`：面板 `smoke`、嵌入板 `rack`；原四连杆侧臂 `A1S-0018` 直接不进场景）。**刀具与无线探针**：12 支 1/8″ 短柄立铣刀（`TOOL_TOTAL = 50` mm、`TOOL_R = 1.5875`、刃长 `TOOL_FLUTE = 12` mm：钢色刀柄 + 螺旋刃纹理（CanvasTexture 斜纹，在圆柱上展开成螺旋）+ 端面倒角；刀尖落在夹座弹簧孔内、夹环上方只露约 13 mm，与实机一致，`RACK_TIP_DROP = 29.5`）按固件刀号 T1..T12（T1 最右）插在套环夹座里；无线探针（`PROBE`，62 mm：球头测针 → 锥形头 → LED 环 → 本体 → 充电带 → 顶盖 → 6 mm 尾柄；尺寸按 CAD 探针座 EDU-无线探针座 拟合的估计值）沉在座里（本体沉入座块、顶盖与夹环顶齐平），状态灯：座内充电黄、被触发 / 配对成功绿、探针激光红；换刀（`makeToolChange`，对应 M6 Tn）与探针取放（T9999）走「抬 Z → 到座上方 → 下到夹持高度 → 夹 / 放 → 抬 Z → 对刀器碰一下（刀库刀）→ 回停靠位」，`pickZ` 保证持刀刀尖正好落在就位刀尖（`slotTipY + toolLen − spindle[3]`）；激光模块 T8888 切换主轴头。**演示刀路（`makeDemo`，「▶ 演示刀路」）是整条链路的脚本演示**（不下发设备）：`makeDemo` 内部自建一个 `makeToolChange` 驱动器按阶段走完整流程——抬 Z / 台面出来（Y=0，刀盒盖打开）→ 取 T5（ATC 取放 + 对刀器对刀 + 回停靠位）→ 台面收进（Y ≤ −70，刀盒盖合上）切样件（cx −150 / cy −122，速比 1.25，主轴 12000、集尘 / 吹气 / 照明开）并在台面画刀路 → 台面出来开盖放回 T5 → 取无线探针 T9999 移到样件上方按 `PROBE_TOUCH` 点台面（探针触发灯绿）→ 抬刀、台面出来、放回探针 → 结束停在台面在外 / 刀盒打开；`start()/stop()/step(dt)` + `active` / `progress` / `segs`。组件离线 / 演示共用状态 `sim` 的初值改为 `{ x: MC.xPose, y: 0 }`（回零 + 台面在外：一打开就看到打开的刀盒盖、12 支刀与探针）；演示期间跳过 `offSim.step()` 并先 `offSim.stop()`（未连接也能演示，左栏 DRO / 刀号走离线快照跟着模型走）；演示自然走完发 `demoEnd`（父组件据此把按钮弹起），`demoEnded` 标志防止 props.demo 尚未回落时循环重播；`sim.probeTriggered` 在 `S === sim` 时按 `M.tool === -3` 且测尖贴面（+0.35 mm）计算（离线 / 演示都亮触发灯）。罩门（蛤式前罩，`door`）与 `setShell`（`glass` / `hidden` / `solid`）照旧；台面上有坐标标记（红 X / 绿 Y / 蓝 Z 三轴与机床原点 G53、行程域负向、刀具可达范围 300×200 青框与后 60 mm 刀库区橙虚线、工件原点 G54 三角架、刀尖十字与标签，按机床行业标准 ISO 841）和浮动标签。**两种驱动模式**：已连接设备时按共享仓库的实时状态 / 诊断（`status` / `diag` 与 `linkState` 合并的开关量：主轴、照明、吹气、集尘、外部输出、风扇、蜂鸣、对刀器供电、激光模式 / 测试、探针配对 / 探针激光——后两者设备不回读，按本地操作计时显示）驱动；**未连接时是离线预览**（`lib/cncModel/offline.ts` 的 `createOfflineSim`）：终端里发的文本 G 代码只在模型里走、不下发设备——支持 G0/G1/G2/G3（按直线插值）、G53/G54、G90/G91、G28、G92、G10 L20、G38.x 探测（碰到台面 / 工件 / 刀架即停回 `[PRB:…]`）、M3/M4/M5、M7/M9、M801/M802、M851/M852、M811/M812、M871/M872、M321 T8888、M6 Tn 换刀（同一套换刀序列）、`$H` / `$X` / `!` / `~` / `?`，超软限位像真机一样进报警；坐标 / 刀号 / 转速通过 `offline` 事件回传快照，左栏 DRO 跟着动。props：`x/y/z/a/wpos/rpm/tool/light/fan/laser/spindleOn/air/vacuum/extOut/machineFan/beep/toolSensorPower/probeCharge/timelapse/laserMode/laserTest/probePairing/probeLaser/stateName/door/labels/shell/axes/trail/follow/connected/view/clearSeq/demo/padTop/padBottom`；emits：`term`（终端应答）、`log`（执行日志）、`offline`（离线快照）、`demoEnd`（演示刀路自然走完）、`ready`；`defineExpose`：`setView` / `reset` / `clearTrail` / `runOffline(text)` / `probePaired()`。视角预设（`iso` / `front` / `top` / `left`，`setView()` 带补间）；`padTop` / `padBottom` 是工具条 / 图例盖住的高度，`fitDistance()` 按画幅与遮挡取景、`setViewOffset` 把注视点挪到可用区域正中，`⟲ 回正` / 双击 = `reset()`，「跟随刀尖」是软跟随；刀路轨迹与演示刀路照旧（台面坐标系里的加粗线段，预分配缓冲原位改数据）；**画布按 CSS 像素设置**（`setSize(w, h, false)`，`setViewport` / `setScissor` 传 CSS 像素），`ResizeObserver` 跟随容器，隐藏或零尺寸时跳过渲染；`prefers-reduced-motion` 下关掉舞台扫光动效；未连接且没走离线预览时根节点挂 `off` 类（画布压暗去色）。
- `CameraLiveModal.vue`：摄像头实时画面弹窗（`mandatory`，生产执行台与单步调试窗口各挂一个）。接管 `kind=camera_view` 的交互（`InteractionModal` 跳过）：`mode=device` 内嵌 `CameraLiveView` 直连设备拉流；`mode=simulator` 显示仿真占位动画（角标注明无真实摄像头）；`mode=unavailable` 说明取不到设备 IP、提示人工目视。按钮「确认（画面已检查）」（`action=camera_view`）与「终止测试」（二次确认），倒计时同人工确认弹窗。
- `Pager.vue`：分页条（上一页 / 下一页 + “第 X–Y 条，共 N 条”），`change` 事件带回新页码。
- `ToastHost.vue`：右下角 Toast 队列的渲染宿主。
- `CommItemModal.vue`：全局“新建通讯项”弹窗（选协议类型 + 填显示名），常驻 `App.vue`，由 `stores/commItems.ts` 的 `openCommItemCreator()` 打开；创建后刷新通讯项摘要并回调 `onCreated`。
- `ReportModal.vue`：报告详情弹窗。顶部结论条（合格 / 不合格、用时、报告编号、MES 状态），正文是逐项结果（断言明细、「打印变量」输出可展开）、流程快照、控制流记录、烧录记录、MES 上传记录；底部左侧「删除报告」（管理员，确认后进回收站——弹窗保持打开并提示已在回收站，可就地「恢复」），右侧「打印报告」「下载 JSON」「上传 MES」「关闭」。删除或恢复后发出 `changed`，`App.vue` 让 `reportsVersion` 加一，报告列表随之刷新。打印走 `printable` 规则，只打印这份报告。
- `DebugModal.vue`：单步调试弹窗（940px 双栏：左列测试项进度、右列动作列表 +「动作输出」区——默认跟随最新执行完的动作，点已执行行固定回看、「回到最新」恢复跟随；变量快照与打印输出合并为底部页签），含未结束调试会话的找回，见 8.6。「单步」按测试项、「单步（动作）」只执行下一个动作；暂停时列出当前测试项的动作（后端 `debug.actions`，取自已保存的流程版本），光标停在即将执行的动作上、已执行的显示结果摘要；断点列表可展开测试项给单个动作设断点（`debugActionKey()` → `节点ID#动作序号`）；只执行 / 从选中步骤开始可勾「逐动作暂停」（`debug.step_unit = action`）。有暂停点的调试（`debug.pausable`）关窗口要中止，没有的关窗口后在后台跑完。
- `ScriptImportModal.vue`：导入流程弹窗（流程文件 .json 的单个 / 全部两种文件、Excel 表格 .xlsx 三种来源），见 8.6。文件选择走隐藏的 `<input type="file">`（`pickFile()` 动态设置 `accept`，选完清空 `input.value`，同一个文件改完再选也能触发 `change`）。
- `PasswordModal.vue`：修改密码（当前用户自己改：旧密码 + 两遍新密码），成功后 `markPasswordChanged()`。
- `LocalFilePicker.vue`：工作站本地文件浏览（open/save 两种模式）。
- `CarveraDatalist.vue`：Carvera 文件路径输入框的共享 datalist 数据源。
- `StatusBadge.vue`：状态码 → 彩色胶囊 + 中文文案。
- `NavIcon.vue`：导航与指标卡图标（SVG path 描边风格）。

## 8.10 系统设置页 `pages/SettingsPage.vue`（仅管理员）

侧边栏「系统 → 系统设置」，页内三个分区标签：

- **工位策略**：工位编号（下拉来自启用的工站主数据）、默认操作员、SN 正则（旁边可用样例 SN 试规则）、失败复测次数上限、扫码即测、报告完成后自动上传 MES、老化“通过”轮次记录保留天数、操作日志保留天数。
- **数据备份**：上半是备份策略（自动备份开关、间隔小时、自动备份保留份数），下半是备份列表（立即备份 / 下载 / 删除，删除需确认）、「立即清理过期记录」和恢复说明。
- **操作日志**：按账号、操作名筛选，分页查看（`Pager`），「详情」展开请求参数与响应摘要。

每张表单用自己的快照判断有没有未保存的修改（`JSON.stringify(form) !== snapshot`，快照放在 `ref` 里，保存后重置——否则保存回来和表单一模一样时表单不变，“未保存”标记会一直亮着）。有修改时卡片标题旁出现「有未保存的修改」，「保存」只提交这张表单的键（`PUT /api/settings` 支持部分更新），「放弃修改」还原；带着未保存的修改离开本页会先确认（`onBeforeRouteLeave`）。

## 9. 低代码脚本完整参考

## 9.1 顶层结构

```json
{
  "schema_version": 1,
  "name": "示例产品生产测试",
  "product_model": "PRODUCT-100",
  "station_code": "STATION-01",
  "variables": {
    "firmware_expected": "1.0.0",
    "voltage_min": 11.5,
    "voltage_max": 12.5
  },
  "steps": []
}
```

- `schema_version` 为 1（步骤式）或 2（控制流，见 [控制流说明](CONTROL_FLOW.md)）；缺省按 1。
- `name` 和 `product_model` 会进入运行及报告快照；`product_model` 应为主数据中的产品编号。
- `station_code` 为可选的工站绑定（v1、v2 均支持），来自工站主数据；留空表示不限工站，保存时唯一性校验仅对绑定了工站的流程生效。
- `variables` 是初始上下文，可被 `set` 动作覆盖。
- `steps` 按数组顺序执行。
- `max_retests`（可选）：这个流程的失败复测次数上限，0~20 的整数；缺省时跟随工位策略里的全局设置。
```
## 9.2 步骤字段

| 字段 | 必填 | 含义 |
| --- | --- | --- |
| `id` | 是 | 字母开头，只允许字母、数字、下划线、连字符，同一脚本唯一 |
| `name` | 是 | 页面和报告中的测试项名称 |
| `protocol` | 是 | simulator/serial/can/tcp/modbus/bluetooth/wifi/mqtt/jlink/carvera |
| `comm` | 否 | 选用的通讯项名字（通讯配置页里同类型的自定义项，如 `serial_2`）；不填用该协议的内置通讯项。保存时校验存在且类型与 `protocol` 一致 |
| `timeout_ms` | 否 | 步骤超时，默认 5000 |
| `retries` | 否 | 失败后额外重试次数，默认 0 |
| `on_fail` | 否 | `stop` 停止后续或 `continue` 继续 |
| `disabled` | 否 | `true` 表示屏蔽这一项：执行时跳过、不占用通讯/烧录资源、不参与合格判定（报告里记 SKIP）。编译器只接受布尔值，false 会被去掉；v2 `test` 节点同名字段语义一致 |
| `retry_ask` | 否 | `true` 表示失败后弹窗询问操作员是否重测此测试项（`_ask_retry`，带设备诊断快照；操作员选重测则立即重跑本项，选继续按失败继续往下走） |
| `diagnostic_params` | 否 | 人工弹窗显示的设备诊断参数 key 数组（如 `monitor:estop`、`info:rssi`，最多 64 项）；不勾 = 弹窗不显示诊断区、后端也不查设备。只对 Carvera 类通讯项生效，key 见「设备诊断」页 |
| `actions` | 是 | 顺序执行的动作数组 |

## 9.3 动作字段

### request：发送并等待响应

```json
{
  "type": "request",
  "data": "AT+VERSION?\r\n",
  "save_as": "firmware"
}
```

返回同时写入 `last_response` 和 `firmware`。新动作不填写 `encoding`，由协议配置决定下发格式；旧动作的 `encoding: text/hex/json` 仍兼容。

**动作级数据转换（可选）**：`request` / `send` / `receive` 可以用 `send_mode`、`receive_mode`、`codec`、`frame`、`parse`、`can_id` / `response_id` 单独设置这一条动作怎么转，不填就沿用所选通讯项的配置。字段说明与示例见 [控制流说明 §3.1](CONTROL_FLOW.md)。

### send：只发送

```json
{"type": "send", "data": "1, 3, 0, 2"}
```

适合先发后收，或不需要响应的指令。十进制数据按协议配置的数值类型和字节序下发（也可以在本动作里用 `send_mode` 单独设置）；文本协议也可以直接填写 AT 等指令。

### receive：等待接收

```json
{
  "type": "receive",
  "save_as": "response",
  "timeout_ms": 1500,
  "size": 4096
}
```

响应格式同样可以在本动作里用 `receive_mode` 单独设置（十进制 / 按字段拆分 / 文本 / JSON / 原始 HEX）。

### execute：设备特定操作

```json
{
  "type": "execute",
  "operation": "read_holding_registers",
  "params": {"address": 0, "count": 2},
  "save_as": "registers"
}
```

### set：设置变量

```json
{"type": "set", "variable": "expected", "value": "PASS"}
```

也支持模板：

```json
{"type": "set", "variable": "command", "value": "BIND:${sn}"}
```

### extract：文本提数

```json
{"type": "extract", "source": "${reply}", "pattern": "V([\\d.]+)", "variable": "voltage"}
```

设备应答是带前缀的文本（如无线探针模块回的 `V3.85`）时，数值断言没法直接比较；`extract` 在 `source` 文本里按正则取一个捕获组，转成数值或文本后存进 `variable`。字段：`source`（要查找的文本，取值规则同「打印变量」）、`pattern`（Python `re` 语法）、`variable`、可选的 `group`（捕获组序号，0 = 整个匹配；或命名捕获组；不填取第 1 个，没有圆括号取整个匹配）、`value_type`（`auto` 缺省：像数字就转数值；`number`；`text`）、`default`（没匹配到时存的值；不填则测试项失败）。保存时校验正则合法、捕获组在范围内，并拦下灾难性回溯的写法。字段表见 [控制流说明 §3.1](CONTROL_FLOW.md)。

### print：打印变量

```json
{"type": "print", "value": "${voltage}", "label": "电源电压"}
```

`value` 必填，取值规则同断言的 `actual`（`${变量名}` 模板、裸变量路径如 `flash_result.ok`，对象整体转 JSON）；`label` 是可选的显示名，缺省用表达式原文。结果 `{label, value, attempt}` 追加到测试项的 `prints` 和调试面板的“打印输出”，不改变任何判定。想看某个变量的值，把它放在断言**之前**。

### flash：固件烧录

```json
{"type": "flash", "firmware": "app-v1.2.0.bin", "options": {"erase": true, "verify": true, "reset": true}, "save_as": "flash_result"}
```

按工位的烧录后端配置烧录已登记的固件（见 [固件烧录框架开发说明](FIRMWARE_FLASH.md)）。`firmware` 必填，填固件仓里的名称或 ID（可含 `${}`，运行时再解析）；`options` 可选（`erase` / `verify` / `reset` 布尔值；`timeout_ms` 可选 1~3600000，留空 = 用通道/后端配置或按固件大小自动估算，填了原样生效）；`variables` 可选，传给后端模板的键值；`save_as` 可选，把烧录结果存成变量供后面的断言用。测试项 `timeout_ms` 上限 1 小时，是烧录整体硬上限（烧录模板节点默认 30 分钟）。无论成败都写一条 `flash_records`，失败按测试项失败处理。

### assert：判定结果

```json
{
  "type": "assert",
  "actual": "${registers.0}",
  "operator": "between",
  "expected": [1100, 1300],
  "message": "采样电压超出允许范围"
}
```

`truthy` 和 `exists` 不需要 expected；between 需要两个元素的数组。

### sleep：等待

```json
{"type": "sleep", "duration_ms": 500}
```

用于产品启动稳定、继电器动作后等待等场景。

### input：人工输入数值

```json
{"type": "input", "message": "机器命名是否正确？", "variable": "answer", "min": 0, "max": 1, "input_mode": "yes_no", "detail": "核对机器名是否与 SN 末 7 位一致"}
```

弹窗向操作员要一个数值并写入 `variable`：`message`（提示文字）、`detail`（可选折叠详细说明，≤2000 字，支持 `${变量}` 与 `**强调**` / `[颜色]文字[/颜色]` 高亮）、`unit`（单位）、`min` / `max`（允许范围）、`label`（写入 `prints` 的显示名，缺省用变量名）按需配置；`send_data` 配了就把输入值经本测试项的通讯项下发。`input_mode` 可选：`yes_no` 是 / 否按钮（是记 1、否记 0）、`number` 数值输入框、`text` 文本输入框（提交字符串、去首尾空白、最长 128 字符），不写 / `auto` 时按“范围恰好 0~1、无单位、提示以问号结尾”自动判断是否显示「否 / 是」按钮；`optional_if_set: true` 表示变量已有值时跳过弹窗（复测沿用上次的值）。

### calc：计算表达式

```json
{"type": "calc", "expression": "${voltage} * 1000", "variable": "mv"}
```

`expression` 经安全求值器计算，结果写入 `variable`；非法写法保存时即报错。

### probe_alloc：无线探针地址分配

```json
{"type": "probe_alloc", "variable": "probe_address", "source": "${sn}", "save_as": "probe_alloc_detail"}
```

按 SN 的 R 后 7 位（批次非零位 + 序列号去一个 0）推导 5 位安全候选地址（排除 0/0xFFFF 及字节 0x0A/0x0D/0x23，补充组合与 SN 哈希/全段扫描兜底），查 `probe_addresses` 台账防重复且不共用（撞号换空闲候选），地址写入 `variable`、明细存 `save_as`；`mode` 为 `batch_serial_drop_zero`（兼容旧 `last6_drop_zero`）。供 Carvera 无线探针写地址（M470）与配对（M471）前自动分配地址。

### ble_provision：蓝牙配网

```json
{"type": "ble_provision", "ssid": "${wifi_ssid}", "password": "12345678", "save_as": "provision_result"}
```

给带 BluFi 的设备配 WiFi：`ssid` 必填（支持 `${变量}`）、`password` 可空（开放网络）；`device_name` / `device_address` 留空时自动扫描取信号最强的 Makera 设备（`MK_` / `MAKERA_Z1_` 前缀）。`options` 可调 `scan_timeout_ms` / `connect_timeout_ms` / `negotiate_timeout_ms` / `status_timeout_ms`（1000–300000）与 `wifi_list`；结果存 `save_as`。协议细节见 [蓝牙配网标准化文档](BLUFI.md)。

### confirm / camera_view / read_signals

`confirm`（人工确认）、`input`（人工输入数值）、`camera_view`（摄像头实时画面弹窗人工目视）与 `read_signals`（按点表读设备信号）在 §7.6 有完整说明；`message` / `detail` 支持 `**强调**` 与 `[颜色]文字[/颜色]` 高亮（前端 `promptFormat.ts` 安全分段渲染），字段参考同 [控制流说明 §3.1](CONTROL_FLOW.md)。

## 9.4 一个完整自定义流程

```json
{
  "schema_version": 1,
  "name": "串口产品出厂测试",
  "product_model": "UART-100",
  "variables": {"expected_version": "1.0.0"},
  "steps": [
    {
      "id": "sn_binding",
      "name": "产品 SN 绑定",
      "protocol": "serial",
      "timeout_ms": 5000,
      "retries": 1,
      "on_fail": "stop",
      "actions": [
        {"type": "request", "data": "AT+SN?\r\n", "save_as": "device_sn"},
        {"type": "assert", "actual": "${device_sn}", "operator": "equals", "expected": "${sn}"}
      ]
    },
    {
      "id": "firmware",
      "name": "固件版本",
      "protocol": "serial",
      "timeout_ms": 5000,
      "retries": 1,
      "on_fail": "continue",
      "actions": [
        {"type": "request", "data": "AT+VERSION?\r\n", "save_as": "version"},
        {"type": "assert", "actual": "${version}", "operator": "equals", "expected": "${expected_version}"}
      ]
    }
  ]
}
```

SN 绑定步骤建议同时校验产品返回 SN 与扫码 SN，避免扫了 A 产品却实际测试 B 产品。

## 9.5 运行上下文

默认可用：

- `${sn}`：扫码 SN。
- `${station}`：工位。
- `${operator}`：操作员。
- `${run_id}`：运行 ID。
- `${product_model}`：产品型号。
- `${last_response}`：最近一次协议响应。
- 顶层 variables 和 save_as/set 创建的变量。
- 仅 v2 控制流：循环体内有 `${iteration}`（本轮序号，从 1 起）和 `${iteration0}`（从 0 起）；并行分支的结果在 `${branches.分支ID}`，子流程的返回值在 `${subflows.子流程名}`。

## 10. 标准报告和 MES 配置参考

## 10.1 标准报告字段

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `schema_version` | string | 报告结构版本 |
| `id` / `report_no` | string | 内部报告 ID / 对外唯一编号 |
| `sn` / `run_id` | string | 产品 SN / 对应运行（同一 SN 每次测试各一份报告） |
| `product_model` | string | 型号快照 |
| `station` / `operator` | string | 工位与操作员快照 |
| `script` | object | 脚本 ID、名称、版本 |
| `status` | string | PASS 或 FAIL |
| `started_at` / `finished_at` | string | UTC 时间 |
| `duration_ms` | number | 总耗时 |
| `summary` | object | total、passed、failed |
| `items` | array | 逐项结果 |
| `controls` | array | 控制流执行轨迹（v2 流程才有）：每个控制节点一条，含 `path`、类型、结果与细节 |
| `flash_records` | array | 本次运行的固件烧录记录（固件名、版本、SHA-256、后端、成败与耗时） |

每个 item 包含：

- `item_id`、`node_id`、`path`、`iteration`、`name`、`sequence`。
- `status`、`expected`、`actual`、`message`。
- `attempts`、`assertions`、`prints`（「打印变量」动作的输出 `{label, value, attempt}`；`camera_view` 自动抓图记录另带 `snapshot: {path, filename, bytes}`）。
- `started_at`、`finished_at`、`duration_ms`。

## 10.2 默认 MES 包装报文

```json
{
  "event": "production_test.completed",
  "idempotencyKey": "${report_no}",
  "data": "${report}"
}
```

`${report}` 整体作为值，因此发送时是嵌套对象，不是 JSON 字符串。

## 10.2.1 默认主数据同步配置

`DEFAULT_MES_CONFIG["master_data"]` 默认使用模拟器模式，接入真实 MES 时改为 `http` 并填写地址：

```json
{
  "mode": "simulator",
  "products": {
    "url": "",
    "method": "GET",
    "headers": {},
    "items_path": "data.list",
    "field_map": {"code": "itemCode", "name": "itemName", "spec": "specification"},
    "enabled": true
  },
  "stations": {
    "url": "",
    "method": "GET",
    "headers": {},
    "items_path": "data.list",
    "field_map": {"code": "stationCode", "name": "stationName", "line": "lineCode", "station_type": "stationType"},
    "enabled": true
  }
}
```

同步为手动触发（MES 页「同步」按钮或 `POST /api/mes/sync`），不做定时轮询。`items_path` 用点号路径从响应 JSON 中取数组（复用 `resolve_path()`），`field_map` 的值为 MES 报文中的源字段路径，键为目标字段。

## 10.3 自定义 MES 字段映射示例

```json
{
  "factory": "F01",
  "line": "L02",
  "serialNumber": "${sn}",
  "result": "${status}",
  "testDate": "${finished_at}",
  "workStation": "${station}",
  "recipe": {
    "name": "${script.name}",
    "version": "${script.version}"
  },
  "measurements": "${items}"
}
```

如果 MES 要求结果只能是 1/0，目前可在后端 `build_payload()` 前增加结果转换，或扩展模板过滤器；不要通过字符串包含多个占位符来伪造数字和数组类型。

## 10.4 MES 上传要求

- MES 接收端应校验 `Idempotency-Key` 或 `idempotencyKey`，自己也要防止重复写入。
- 网络超时和 500 不应删除本地报告。
- MES 返回 2xx 才标记成功；仅返回 HTTP 200 但 body 表示业务失败时，当前版本仍会视为成功。如果现场 MES 使用这种协议，应在 `_send()` 中增加业务码校验配置。
- 上传日志可能包含 SN，应按生产数据控制访问。
- 生产环境建议 HTTPS，并校验证书。

## 11. 典型业务流程时序

```text
扫码枪 → 前端 scanSn() → POST /api/test-runs/scan
                         → SN 正则、产品登记、报告/复测次数/工位/通讯资源检查
（扫码即测：can_start 为真时直接进入下一步；否则等用户点“开始测试”或按 F2）
用户 F2 → 前端 startTest() → POST /api/test-runs
                           → 登记通讯资源（被占用 409，说明是谁在用）
                           → 再检查扫码/报告/工位
                           → 创建 RUNNING + PENDING 明细
                           → 返回 run_id
后台 TestExecutor → 逐动作通讯 → 逐项断言/重试 → 更新 SQLite
前端 pollRun() → 每 450ms GET run → 更新页面
执行结束 → _finalize() 事务 → 正式报告（每次测试一份）
         → auto_upload 开启时调用 MESUploader
         → 释放本次运行占用的通讯资源
用户报告中心 → 查看/打印/下载/导出 CSV/手动上传或重试
管理员报告中心 → 删除（进回收站）/ 恢复 / 彻底删除，每一步记入操作日志
```

## 12. 如何扩展

### 12.1 增加一种新产品

通常不需要改 Python：

1. 在通讯配置中设置实际连接。
2. 新建测试流程并填写产品型号。
3. 按产品协议组合 request/execute/assert。
4. 点击编译校验。
5. 保存流程，回到生产台选择该流程。
6. 先用样机验证 PASS/FAIL 和异常断线，再上线。

### 12.2 增加一种动作类型

需要同步修改：

1. `compiler.py` 的 `ACTION_TYPES`。
2. `_validate_action()` 增加字段规则。
3. `executor.py` 的 `_execute_actions()` 增加执行分支。
4. 前端 `flow/types.ts` 的 `actionLabels`（`lib/constants.ts` 里有一份同名的标签/角标表，一并补上）。
5. 前端动作字段组件（`flow/ActionFields.vue`）提供低代码表单。
6. 前端 `flow/model.ts` 的 `createAction()` 补该类型的默认参数，`flow/OutlineEditor.vue` 的 `summaryOf()` 补大纲行上的摘要文案。
7. 文档和端到端验证。

不要只在执行器中增加动作而跳过编译器，否则前端无法得到明确配置错误。`print`（打印变量）是按这套步骤加入的一个完整示例，含回归测试 `tests/test_print_action.py`；`extract`（文本提数）是另一个，见 `tests/test_extract_action.py`。动作要存的变量如果该进老化的「监控变量」候选，记得在 `aging.py` 的 `flow_preview()` 里把这种动作类型算进去（`set`、`extract` 用 `variable`，通讯类动作用 `save_as`）。

`confirm` / `input` / `camera_view`（人工确认 / 人工输入数值 / 摄像头实时画面）是**需要在执行中暂停等员工操作**的动作，除了上面 7 步还涉及：运行详情载荷 `interactions`（含可选 `detail`、`input_mode` 含 `text`）与受理接口 `POST /api/test-runs/{run_id}/interaction`（`camera_view` 的确认 `action` 就是类型名本身）、执行线程的等待与唤醒（`_wait_interaction` / `interaction_response`，与单步调试同一套命令交接规则）、终止的落库、前端 `components/InteractionModal.vue`（`promptFormat.ts` 渲染 `**强调**` / `[颜色]文字[/颜色]` 高亮与折叠 `detail`）与 `CameraLiveModal.vue`（执行台与调试窗口各挂一对）、提示音 `playAttention()`；`camera_view` 在执行端还要经 `_camera_target()` 解析设备地址（见 §7.5 `CarveraProtocol` 的摄像头实时画面一节），前端由 `CameraLiveView.vue` 直连设备拉流，员工确认后按 `save_snapshot`（默认开）自动抓一帧保存（`capture_camera_snapshot()`，`prints` 追加带 `snapshot` 的记录随报告上传）；因为老化无人值守，`aging.extract_steps()` 要拒绝这三类动作。回归测试 `tests/test_interaction_actions.py`，字段与语义见 [控制流说明](CONTROL_FLOW.md)。

### 12.3 增加一种协议

需要：

1. 在 `protocol_definitions.py` 增加字段元数据和默认配置。
2. 在 `protocols.py` 继承 `BaseProtocol`。
3. 实现 connect/send/receive/execute/close 中需要的接口。
4. 注册到 `PROTOCOL_CLASSES` 和 `DRIVER_MODULES`。
5. 把协议名加入 compiler 的 `SUPPORTED_PROTOCOLS`。
6. 在前端 `lib/constants.ts` 的 `protocolSymbols` 增加简称。
7. 在 `pyproject.toml` 硬件依赖中增加必要驱动。
8. 用真实设备验证连接、超时、断线和关闭。

### 12.4 增加 MES 业务响应校验

目前以 HTTP 2xx 为成功。若 MES 返回：

```json
{"code": 0, "message": "ok"}
```

可在 MES 配置增加 `success_body_path` 和 `success_body_value`，然后在 `_send()` 中解析 body 并调用 `resolve_path()` 判断。配置未设置时保持现有 2xx 行为。

### 12.5 增加重测审批

当前复测由次数控制：失败的 SN 可以复测到 `max_retests` 上限，已合格的 SN 禁止再测，每次尝试各留一份报告。如果现场要求“复测必须有人审批”（例如二次失败后要工程师确认），在现有模型上扩展即可，不要改动唯一约束（`run_id`、`report_no` 唯一保证一次运行一份报告、编号不重复）：

- 保持“每次尝试一份报告、历史不清除”的规则不变。
- 新增 `retest_authorizations`，记录审批人、原因、时间。
- 报告增加 `test_round` 或建立 SN 与报告的一对多版本关系。
- MES 明确是否支持更新原报告或追加新报告。
- 保留原始失败数据和全部重测历史。

这属于业务流程变化，需要现场质量 / MES 团队确认后再做。

### 12.6 多工位集中化

推荐边缘执行架构：

- 每个工位保留本地执行器和硬件适配。
- 中央服务使用 PostgreSQL。
- 工位通过认证 API 上报运行和报告。
- 断网时本地缓存，恢复后按报告编号幂等补传。
- 引入用户、角色、电子签名、审计日志和脚本审批。
- 不要把多个 Uvicorn worker 当成多工位调度器。

### 12.7 固件烧录的维护与扩展

固件烧录已接入主系统：`flash` 动作类型由编译器校验（固件须已登记、选项合法），执行器按协议缓存思路管理烧录器连接，烧录失败按步骤失败处理（重试/`on_fail`），结果写入 `flash_records` 表并随运行和报告追溯，前端提供烧录动作字段、进度展示和固件管理页面。后续维护注意：

1. 新增烧录后端：无第三方依赖的简单后端在 `flasher.py` 扩展 `BaseFlasher` 并登记进 `FLASHER_CLASSES`；带依赖的后端放 `flashers/` 子包并登记进 `LAZY_FLASHERS`（`(模块路径, 类名)`，按需导入避免循环导入）。前端下拉目录自动生效，参数表单在 `frontend/src/lib/flashBackends.ts` 加一份字段描述。
2. 固件部件管理：名单在设置键 `firmware_components`（固件仓「部件管理」维护），接口 `/api/firmware/components`；被引用禁删、改名引用跟随的逻辑在 `flasher.py` 的 `count_component_usage()` / `rename_component_entries()`；Hub 上传固件的部件自由填写，终端按本机名单过滤、名单外按通用收。
3. J-Link 后端量产前必须完成芯片安全解锁和量产校验封装，见 [固件烧录框架开发说明](FIRMWARE_FLASH.md)。

## 13. 部署与安全建议

1. 用发布包部署（[部署手册](DEPLOY.md)）：Windows 工控机双击「启动.bat」，需要通电即用就再运行「安装开机自启.bat」（当前用户登录后自动弹出服务窗口，关闭窗口即停止服务）；Linux 服务器用 `install.sh` 装成 systemd 服务，异常退出自动拉起、串口走 `dialout` 组。不要用多个 Uvicorn worker 共用同一个物理工位。
2. 数据目录放在可备份、权限受控的磁盘，不要放在源码目录同步盘中；发布包的数据目录在 `testsystem.conf` 的 `paths.data_dir` 里改（Windows 包默认在解压目录下、与 `testsystem` 文件夹并列的 `data\`；Linux 默认 `/var/lib/testsystem`；都与程序目录分开，升级程序不动数据）。
3. 定期备份数据：系统设置页可「立即备份」并下载，默认每天自动备份一份、保留 7 份在数据目录的 `backups/` 下（服务启动后先检查一次）。备份内容是数据库 + 数据目录下的全部现网数据（固件仓、NC 文件、报告、摄像头图片……）+ 配置文件的留档副本，用的是 SQLite 在线备份接口，服务运行中也能备；不要直接复制正在写入的库文件。备份文件要定期下载到 U 盘或网盘——和数据放在同一块盘上，盘坏了就一起没了。恢复先停服务，再执行 `testsystem --restore <备份文件.zip>`（源码运行是 `uv run testsystem --restore …` 或 `python src/main.py --restore …`；恢复前的数据会挪到 `restore-previous/`）。每台终端备份自己的数据，主服务端备份全部终端汇总上来的数据（`--hub --restore` 恢复）；在线安装更新前程序会自动再留一份数据快照（只留最近 3 份），回滚时用它还原。只搬流程不搬数据时，用流程编排页的「下载 / 导出全部 / 导入流程」。
4. 只允许受信产线内网访问；跨网段时增加反向代理、TLS 和身份认证。
5. 系统已有登录和角色权限，但仍不应直接暴露到公网；上线前修改所有初始密码（仍在用初始密码的账号登录后顶栏会一直提醒，登录页的初始账号快捷按钮也只对这类账号显示），HTTPS 环境启用安全 Cookie。
6. MQTT、MES 密码存储在本地数据库，必须限制文件访问。
7. 流程编辑、协议配置和 MES 上传已由后端限定为管理员权限，不要仅依赖隐藏前端按钮。
8. 为关键硬件设置断开恢复策略和 watchdog，但不要让 watchdog 删除失败数据。
9. 实际产品协议应增加样例记录和边界测试：超时、空响应、非法 HEX、错误 SN、重复帧、断线、重试成功等。
10. 生产升级前先备份数据库，并用仿真流程验证升级版本（`tools/sandbox.py serve` 可以在独立端口 + 临时数据目录里起一套带虚拟设备、虚拟 MES 和演示数据的演练环境，不碰产线数据）。
11. 操作日志（系统设置 → 操作日志）记录了谁改了流程 / 通讯配置 / MES、谁开始测试、谁删除了报告、谁登过录；日志只增不改、不记请求体（避免带出密码），按设置的天数保留。出现“谁动了配置”的争议先查这里。
12. 管理员删除报告是先进回收站（可恢复），但「彻底删除 / 清空回收站」不可逆且会把那一版从追溯链里抹掉——质量体系要求报告不可销毁的产线，请只用了“进回收站 + 恢复”，不要用彻底删除。
13. 部署到新机器或改完配置后先跑 `testsystem --check`：配置文件写错、数据目录没写权限、少驱动库、端口被占这些问题在启动前就能看到；运行日志在数据目录的 `logs/testsystem.log`（5 MB × 5 轮转），后台任务出错会连堆栈一起记在这里，排查时先看它。通过反向代理上 HTTPS 时把 `security.secure_cookie` 设为 `true`。

## 14. 验证记录与已知边界

当前实现已执行以下验证：

- Python 源码编译检查。
- JavaScript `node --check` 语法检查。
- `uv build` 构建，以及 wheel 内前端资源检查。
- 实际启动 HTTP 服务，访问健康接口、首页和静态 JavaScript。
- 仿真产品四个测试项全部 PASS。
- 修改仿真电压为 13.5 后对应项 FAIL，后续 continue 项仍执行。
- 未扫码直接调用开始 API 被拒绝；正常扫码后测试通过。
- 同一 SN 已合格后重复扫码和重复开始被拦截；失败后的复测受 `max_retests` 限制，每次尝试各有一份报告。
- 自定义脚本创建、编辑升到 v2、执行并生成 v2 快照报告。
- v2 条件 TRUE/FALSE、计数/while 循环、并行、子流程输出、失败继续和循环上限验证。
- 非法子流程引用、循环调用、控制事件 FAIL 对最终报告的影响验证。
- Vue 五类节点工厂、嵌套插入、不可变重排、后端编译及大纲树渲染初始化验证。
- 条件、并行、循环和子任务专用编辑面板渲染，以及子任务递归引用检查验证。
- 流程数据模型的节点插入/移动/重排、边界检查和不可变性验证。
- 实际调用前端拖放事件生成流程，再交由后端编译、执行并生成报告。
- 本地 MES 首次返回 500，报告标记 FAILED；重试返回 201 后标记 SUCCESS。
- MES 字段映射、幂等请求头、成功后不重复发送和两条上传日志。
- Windows 下后台结束和 SQLite 临时文件清理。
- 固件烧录框架：固件登记/查找/校验和校验、仿真烧录进度与失败注入、外部工具烧录成功/失败/超时、后端工厂与目录的自动化测试。
- 固件烧录集成：编译校验（含未登记固件拦截）、固件与烧录配置 API 及权限、v1/v2 流程烧录通过、失败注入标记步骤失败并落库 `flash_records`、报告携带烧录记录。
- MES 主数据：模拟器同步产品与工站、重复同步幂等更新、本地数据增删改及与同步隔离、MES 响应缺失行自动停用、MES 行删除/改名拦截（409/422）、脚本绑定校验（未知产品/工站 422、停用 422、一个工站可绑定多个流程、未绑工站保持自由模式）、启动测试工站不一致 409、执行台按所选测试工站执行（station 参数与 409 拦截）、扫码活动运行按工站隔离、操作工只读权限、旧 MES 配置自动合并 `master_data` 默认值、HTTP 模式配置校验。
- 合格与复测按「SN + 流程」（`tests/test_retest_and_variables.py`）：换流程不继承次数、一个流程合格后同一 SN 仍可测别的流程、`repeat_test_guard` 关闭后可反复测试且重新打开立即恢复、`report` 只带本流程的报告、旧库 `reports.script_id` 补列与回填。
- 老化测试（`tests/test_aging.py`）：流程能否用于老化的判定、任务/通道的建立与参数校验、通讯项映射、**真实子进程**跑仿真器通讯项——单个通道在自己的进程里跑满轮次并落库（进程 PID 确认不是服务端、结束后进程退出）、长延时中途停止（sleep 里 0.3 秒内生效）、停止后继续老化轮次接着编号、扫码把不同 SN 分到空闲通道 / 正在老化与已完成的 SN 拒绝 / 新 SN 上用过的通道统计清零、一个通道失败时另一个照常跑完、失败即停与“继续运行到上限”、服务重启后 RUNNING 通道标为中断且可继续、服务端管道关闭后子进程自行退出与 stop 命令正常收尾、拉起进程失败标 ERROR、CSV 导出、老化功能权限。浏览器实测覆盖新建任务、扫码上通道、失败报警、详情曲线、停止/清空/全部启动、服务端被强制结束后子进程自退与重启恢复。
- 报告回收站（`tests/test_report_trash.py`）：删除 / 恢复 / 彻底删除 / 清空回收站；回收站里的报告不计入复测次数与看板统计、非管理员不可见、上传返回 409；CSV 导出；操作日志记录写请求与越权访问且不含密码、扫码预检不记；系统设置部分更新。
- 通讯资源占用（`tests/test_resource_conflicts.py`）：同一个串口 / 设备在生产测试、单步调试、手动控制、老化通道之间互相 409 并说明占用者，释放后恢复；不同名字的通讯项指向同一串口视为同一资源；勾选“允许多个连接共用”的网络设备不冲突；老化通道的停止 / 重启在“启动中”窗口内也能生效、连接跨轮次保持并在设备重启后重连、服务端消失后子进程自行释放连接。
- 启动器（`tests/test_server_startup.py`）：端口空闲直接启动；端口上还有能应答健康检查的本系统实例时不结束它；占用者是不相干的 python 进程时不结束、报错退出；确认是残留（PID 文件记录 / 命令行带本项目入口）才结束并释放；PID 文件在启动时写入、正常退出和 Ctrl+C 时删除；`--restore` 走恢复而不是启动服务。
- 备份与维护（`tests/test_resource_conflicts.py`）：备份创建（服务运行中）/ 列表 / 下载 / 删除 / 自动备份轮换（手动备份不受影响）/ 恢复（旧数据挪到 restore-previous、服务未停止时拒绝、损坏的备份不动原数据）；后台维护清理过期轮次记录（只清“通过”的）与操作日志并按需自动备份；旧库启动时给 `reports` 补回收站两列。
- 登录提示（`tests/test_auth_and_permissions.py`）：`login-hints` 只对仍用初始密码且未停用的默认账号返回，改密 / 停用后消失。
- 文本提数动作（`tests/test_extract_action.py`）：编译校验（必填、正则合法性、回溯量会失控的写法、捕获组范围）、类型转换与捕获组选择、没匹配到时的 default / 失败、正式运行与报告、v2 循环节点、老化任务的监控变量候选与逐轮记录（记的是数值）。
- 正式测试报告（2026-12-12）确认的 7 个缺陷的回归用例（`tests/test_bug_report_2026_12_12.py`，在修复前的代码上全部失败）：Hub 设备 token 只能改本工站和自己上传的报告、`purge` 只对回收站里的报告生效、越权的尝试进操作日志；`run.id` 带路径时 422，发件箱文件的写入 / 读取 / 删除限定在 `sync-outbox/` 这一层；报告号清洗后重名时各用各的文件，升级前共用一个文件的两份报告删一份不带走另一份的文件；SN 的型号绑定只认第一次；回溯量会失控的断言正则保存被拒、升级前存下来的在执行时按失败处理（会卡死的写法连同最坏的输入放到子进程里限时跑）；排队中被取消的烧录任务不会烧（含取消恰好撞上开跑的竞态）；回收站里的报告只有管理员能下载、报告文件缺失返回 410。回溯估算本身另有一张行为对照表和一份耗时校准（`data/zcode_regex_behaviour.py`、`data/zcode_regex_calibrate.py`），BUG-05 的复现步骤可以对着真实服务进程复测（`data/zcode_regex_repro.py`）。
- 流程导入导出与 Excel 表格（`tests/test_flow_transfer.py`）：模板自解析与往返、表头别名 / 顺序 / 多余列、「流程信息」与工作表选择、合并单元格与协议沿用、动作推断、延时行超时放宽、期望值类型规则、行错误与编译错误回映射到行列、重复步骤 ID、行数上限、坏文件与超限的 422、模板下载的附件文件名（RFC 5987）、权限（操作工不能导入表格但能下载模板）、通讯项按名字或显示名识别、导入 → 新建 → 仿真器跑通 PASS 且报告里有打印输出；Excel 导出详细格式：模板流程往返、全部动作（17 种全部支持，含 `probe_alloc` 与 `detail`）与扩展字段/类型/变量往返、v2 与空流程拒绝、详细表格行/列错误映射、两个导出接口（已保存流程 / 编辑草稿）与权限。
- 运行配置与自检（`tests/test_config.py`）：命令行 > 环境变量 > 配置文件 > 默认值、配置文件发现顺序（环境变量 / 程序目录）、TOML 解析与错误提示、未知键忽略、相对数据目录、打包版默认数据目录（`sys.frozen` / `sys._MEIPASS`）、`--check` 通过 / 失败的退出码、`main()` 把日志写进文件并把 `log_config=None` 交给 uvicorn、启动报配置错误时不启动、端口占用处理的 POSIX（lsof）分支解析。
- Windows 发布包（PyInstaller 目录式，`packaging/`）：在构建出的 zip 解压后实测——`testsystem.exe --check`（配置文件发现、前端页面文件、全部硬件驱动库可导入）、用 `testsystem.conf` 指定端口启动、首页与静态资源、Excel 模板下载 → 导入 → 新建流程 → 仿真器 PASS、JSON 流程校验 / 新建 / 替换成 v2 / 重复绑定 409、2 通道老化各跑 3 轮 PASS（每个通道一个子进程）、`--restore`、`启动.bat --check`。同时修掉了打包脚本里的三个问题：spec 用 `pkgutil.walk_packages` 枚举 python-can 接口会触发 ETAS 驱动 DLL 加载失败、`collect_data_files` 未导入、uvicorn 的隐藏导入列表与当前版本不符；以及 `.bat` 用 UTF-8 + `chcp 65001` 时 cmd 会把半行当成命令执行（对照实验可复现，改为打包时转 GBK）。
- 在线更新沙箱实测（2026-12-27）：用真实的 0.15.1 Windows 发布包程序 + 当前更新器生成的安装脚本，在隔离目录（不碰产线数据、不弹窗口）里跑 10 个场景共 126 项断言全部通过——新布局正常安装（程序目录换成新版、根目录启动脚本换新、数据目录与配置原地不动、服务按原参数拉起、健康检查确认版本切换）、新版本起不来自动回滚并用安装前快照还原数据、主服务端角色安装（`--hub` 原参数拉起、`hub-data` 不动）、老布局（数据与配置还在程序目录里）的安装与回滚、同一程序目录里还有别的进程、程序目录改名失败、暂存文件丢失、旧进程不退出、健康检查版本不一致——后面这几种都不动程序，旧版本照常运行。配套单测：`tests/test_updater.py`（两种平台脚本的关键行、残留目录删除与端点、权限）、`tests/test_update_hub.py`、`tests/test_packaging.py`（发布包不带数据的最后一道闸）。
- Linux 发布包：只做了静态检查（`bash -n`、全部 LF、systemd 单元字段），**未在真实 Linux 上构建和运行**（开发机没有 WSL / Docker）。
- 单步调试（`tests/test_debug_and_manual.py`）：命令交接期间不受理新命令（用“清事件很慢”的事件对象把竞态放大到必然出现——修复前这条测试失败，修复后通过）；上一条命令还没被执行线程取走时不受理新命令；调试暂停期间占着工位时，扫码预检与开始测试的提示里带上是谁占的、且不把它当作活动运行，`debug-active` 能找回它（管理员可查、操作工 403），中止后工位释放。另在真实服务上用探针复核：暂停后立刻连发“单步 → 继续”各 40 轮，顺序连发 0 条丢失，两线程同时发 0 条被覆盖。按动作单步（`step_action`）：v1 / v2 / 循环 / 并行分支逐动作暂停、测试项边界不重复停、自动重试从第 1 个动作前重新暂停、动作断点（`继续` 停在指定动作前）、暂停时间不计入测试项时限与耗时、`only`/`from` 逐动作暂停、参数校验（`step_unit`、动作断点的写法 / 越界 / 直接执行模式拒绝）、动作列表只给流程编排权限；开始调试后立刻中止不会卡在暂停点上（把“检查完中止、还没标记暂停”的窗口用慢快照放大到必然撞上——修复前这条测试失败）。
- 接口文档一致性（`tests/test_docs_coverage.py`）：`docs/API.md` 必须覆盖应用里的每一个接口，也不能留着已经删掉的接口；标“公开”的接口与代码里的 `_PUBLIC_API_PATHS` 完全一致。接口清单取自 OpenAPI（这一版 FastAPI 把 `include_router` 进来的认证路由放在 `_IncludedRouter` 里，`app.routes` 顶层看不到）。
- 接口级全量业务测试：对着隔离演练环境（`tools/sandbox.py`，虚拟设备 + 虚拟 MES）跑一遍全部业务，15 个模块 473 项断言全部通过，覆盖全部 101 个接口（含权限、错误码和边界：未登录 401、越权 403、非法参数 422、工位 / 资源冲突 409、MES 不可用 502）。
- 浏览器逐页走查（同一套演练环境，桌面宽度 1440）：登录（错误密码提示、快捷填充）、生产测试（合格 / 不合格、「下一台」、报告弹窗）、老化（停止 / 重启通道、详情曲线）、报告中心（筛选、移入回收站、恢复、CSV 下载）、流程编排（搜索、四种编辑模式、Excel 与 JSON 导入、导出全部、单步调试与刷新后找回）、通讯配置、手动控制（内置仿真）、固件、MES 同步、系统设置三个页签、账号、改密全流程（旧密码失效、初始密码提醒消失），以及操作工和工程师两种受限视角（菜单范围、直接输入无权限地址被送回首页）。全程没有控制台报错或 Vue 警告。
- 浏览器联动实测（隔离实例 + `tools/sandbox.py` 的虚拟设备 / 虚拟 MES）：初始账号快捷登录与默认密码提醒；删除报告 → 回收站 → 恢复 → 复测次数随之变化 → 彻底删除；操作日志逐条落库；老化通道占着 TCP 设备时测试连接 / 生产测试 / 第二个老化通道均被拒并写明占用者，停止后恢复；通讯配置与固件后端“测试连接”不落库；流程编排与通讯配置的未保存守卫；扫码即测与 F2、测试结束后焦点回到扫码框；老化通道启动后立即失败也能弹出报警；通道详情运行中刷新不打断展开的行；弹窗叠放（确认框在报告弹窗之上）；执行台「查失败报告」直达已筛选的报告中心。

尚未在真实串口、CAN、Modbus、BLE、MQTT、J-Link 硬件上联调。协议适配代码已提供，但现场仍需验证具体设备驱动、电气连接、产品协议和超时。固件烧录框架同样未在真实烧录器上联调，J-Link 后端的安全解锁和量产校验仍是 TODO，详见 [固件烧录框架开发说明](FIRMWARE_FLASH.md)。

自动化测试位于 `tests/`，覆盖控制流编译、十进制编解码、通讯项与动作级数据转换、协议旧配置迁移、未登录拦截、三种角色与按功能授权、用户管理、密码会话失效、单步调试与调试会话找回、老化测试、回收站、资源占用、备份恢复、流程导入导出与 Excel 表格、运行配置与自检、发布包脚本、正式测试报告缺陷的回归，以及接口文档与代码的一致性，另有操作工完整仿真测试。运行 `uv run pytest`；前端运行 `npm run typecheck` 和 `npm run build`。尚未验证的：报告打印的实际纸面效果（打印样式已写，自动化里没法触发系统打印对话框，需人工打一份确认）、真实硬件（见上）、现场 MES，以及 Linux 发布包在真实 Linux 上的构建与运行。

## 15. 常见问题排查

### 页面打不开

检查 `uv run testsystem` 是否仍在运行、端口是否被占用、访问地址是否与配置里的监听地址 / 端口一致（`testsystem.conf`、环境变量或命令行参数，见 7.15）。打包版先看服务窗口和 `data/logs/testsystem.log`。

### 启动报“配置错误”，或 `--check` 不通过

启动器读不懂 `testsystem.conf`（不是合法的 TOML、键的类型不对、端口越界）或 `--config` 指向的文件不存在时，会打印 `配置错误：…` 并退出，不会带着错误的配置启动——按提示改文件。`testsystem --check` 逐项列出前端页面文件、数据目录可读写、数据库、驱动库和端口的状态，退出码 0 表示全部通过；带 `[问题]` 的行就是原因。配置的优先级是命令行 > 环境变量 > 配置文件 > 默认值，怀疑“改了配置没生效”时先看启动日志开头的“监听地址 / 数据目录 / 配置文件”三行，确认实际读到的是哪份文件。

### 扫码后不能开始

查看扫码反馈（横幅和输入框下方会写原因）：可能是 SN 正则不匹配、该 SN 已合格或复测次数用完、工位仍有活动运行，或流程要用的串口 / 设备正被老化通道、手动控制占用。不要直接删除数据库；确需重测时由管理员在报告中心删除对应报告（进回收站，可恢复），这一步会记入操作日志。

### 提示“… 正被 … 占用 / 使用”

同一个串口或设备同一时间只能被一个连接打开。提示里写明了占用者（哪个老化通道、哪次测试、手动控制），等它结束或先停掉；多台产品共用一台网络设备（模拟器、网关）时，在通讯配置里勾选「允许多个连接共用」。

### 启动提示“服务已经在运行”或“端口已被其他程序占用”

前者说明上一次启动的服务还活着，启动器不会重复启动——要重启先关掉原来的服务窗口。后者启动器不敢确认占用者是本系统，没有自动结束任何进程，按打印的 `netstat` / `taskkill` 命令手动释放。

### 误删了报告 / 换电脑怎么恢复

误删：管理员到「报告中心 → 回收站」里「恢复」。换机或数据目录损坏：停服务后执行 `testsystem --restore <备份文件.zip>`（源码运行 `python src/main.py --restore …`），恢复前的数据在数据目录的 `restore-previous/` 下。只想把流程带到另一台机器：流程编排页「导出全部」，到新机器上「导入流程」，再在新机器的通讯配置页建好同名的通讯项。

### 测试一直 RUNNING

检查当前步骤对应硬件和驱动超时。页面刷新不会终止后台测试；服务正常重启会把中断运行标记失败。

### 串口/CAN/J-Link 驱动不可用

源码运行时执行 `uv sync --extra hardware`；发布包已经带上这些驱动库，缺哪个用 `testsystem --check` 能看出来。再检查厂商驱动（PCAN、SEGGER J-Link Software 等）、端口占用、设备管理器和连接参数；Linux 上串口设备要在 `dialout` 组里（`install.sh` 已处理）。

### MES 失败但报告存在

这是预期设计。到报告中心查看响应和上传日志，修正网络或配置后重试，不要重新测试同一 SN 来“补报告”。

### 修改脚本后旧报告变了

正常不会。旧运行和报告使用启动时快照；只有脚本库当前版本会变化。

### 数据库文件被占用

确保服务已正常停止，不要同时用多个进程操作同一工位数据库。项目数据库方法会显式关闭连接，正常退出后不应长期保留锁。
