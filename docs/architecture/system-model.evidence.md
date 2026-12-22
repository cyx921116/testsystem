# 架构模型证据索引（system-model.evidence.md）

- 生成日期：2026-12-19；对应版本：testsystem 0.12.0（pyproject.toml:3）
- 场景技能：`system-modeler`；格式基础：`c4model`（Structurizr DSL）+ `graphviz`（DOT）
- 所有 sourceRefs 相对于仓库根 `D:\PythonPro\PythonPro-test`
- 置信度：**high** = 代码/配置直接证据；**medium** = 文档+部分代码信号；**low** = 命名/结构推断；**unknown** = 待验证

## 1. 系统级节点

| 节点 | 类型 | 证据 sourceRefs | 置信度 |
| --- | --- | --- | --- |
| 测试终端 testsystem（:8000） | service | pyproject.toml:35-38；src/testsystem/__init__.py:571；README.md:39-48 | high |
| 主数据服务端 Hub（--hub，:8100） | service | src/testsystem/__init__.py:8-9,52-58,436-439；docs/PROJECT_GUIDE.md:95 | high |
| 云端汇总服务（--cloud，:8200，可选） | service | src/testsystem/__init__.py:62-67；src/testsystem/hub/context.py:4-11；docs/CLOUD_HUB.md | high |
| 三种角色 admin/engineer/operator | actor | src/testsystem/auth.py:40,58-60,67-68 | high |
| 按功能授权（users.features） | 权限边界 | src/testsystem/auth.py:10-11,121-132 | high |
| 外部 MES 系统 | external-system | src/testsystem/mes.py:71-172（urllib HTTP 上传）；mes_master.py | high（存在性）；实际端点地址为配置项，**unknown**（部署相关） |
| 产品硬件/仿真器 | external-system | src/testsystem/protocols.py:347-977（Simulator/Serial/Tcp/Can/Modbus/Bluetooth/Mqtt/JLink/Carvera 九类适配器）；README.md:65 | high |
| 同一 exe 按命令行区分三种角色 | 部署事实 | src/testsystem/__init__.py:296-310,436-439；packaging/build.py | high |

## 2. 终端容器/组件

| 节点 | 证据 sourceRefs | 置信度 |
| --- | --- | --- |
| Vue3 SPA（static/index.html，FastAPI 托管） | src/testsystem/app.py:3934-3945；vite.config.ts；docs/PROJECT_GUIDE.md:67-73 | high |
| FastAPI 单进程服务（app.py 3956 行） | src/testsystem/app.py:177-179,284；README.md:63（生产单进程） | high |
| SQLite 终端库（28+ 表，WAL/外键/事务） | src/testsystem/database.py:55-524（CREATE TABLE 清单）；docs/PROJECT_GUIDE.md:54-63 | high |
| 老化通道子进程（spawn，1~64，不连库，管道通信） | src/testsystem/aging.py:22-30,243-251；aging_worker.py:20-21；docs/PROJECT_GUIDE.md:75-89 | high |
| 数据目录文件（firmware/backups/logs/updates） | docs/PROJECT_GUIDE.md:199；README.md:65 | high |
| 认证授权组件 auth.py | src/testsystem/auth.py:40-68 | high |
| 审计中间件 audit.py | src/testsystem/app.py:179；audit.py:17 | high |
| 编译器 compiler/control_compiler/flow_table | src/testsystem/compiler.py:15-26；app.py:64；docs/CONTROL_FLOW.md | high |
| 执行器 executor/control_flow | src/testsystem/executor.py:26-39；control_flow.py:20-29 | high |
| 通讯适配层 protocols/data_codec/carvera/serial_ports | src/testsystem/protocols.py:290-3506；app.py:52-71 | high |
| 老化管理器 AgingManager | src/testsystem/aging.py:30-33,243 | high |
| 烧录 flasher/flash_jobs/flashers | src/testsystem/flasher.py:22；flash_jobs.py:25-26；flashers/（esp/pyocd/cc2530/flashmagic/forge_writer） | high |
| MES 集成 mes/mes_master | src/testsystem/mes.py:16-17,71-78；mes_master.py:22-23 | high |
| 同步管理器 SyncManager（五线程） | src/testsystem/hubsync/manager.py:96-110,334,376,408,453,491（_master/_pull/_status/_ingest/_discovery_loop） | high |
| 资源占用登记 comm_resources | src/testsystem/comm_resources.py；app.py:63；docs/PROJECT_GUIDE.md:91 | high |
| 运维 backup/maintenance/updater/server_runtime | src/testsystem/updater.py:32-34；maintenance.py:11-12；app.py:51,72 | high |

## 3. Hub / 云端容器

| 节点 | 证据 sourceRefs | 置信度 |
| --- | --- | --- |
| Hub FastAPI 应用（不导入执行器/硬件驱动） | src/testsystem/hub/app.py:33-47；docs/PROJECT_GUIDE.md:95 | high |
| 控制台 hub.html（第二 Vite 入口） | docs/PROJECT_GUIDE.md:100,180,195；src/testsystem/frontend/src/hub/ | high |
| apply_change 主数据唯一写入 | src/testsystem/hub/master.py:28-33；docs/HUB_ARCHITECTURE.md:79 | high |
| 上行落库 ingest（5 种 INGEST_KINDS） | src/testsystem/hubsync/ingest.py:40（run/report.state/flash.batch/aging.batch/scan.batch）；hub/ingest.py:33-39 | high |
| 制品/固件/更新包仓库 | src/testsystem/hub/storage.py、firmware.py、update.py；docs/PROJECT_GUIDE.md:98 | high |
| 云端按站点分库 | src/testsystem/hub/context.py:4-11,35-56（cloud-data/sites/<站点>/hub.db） | high |
| Hub→云端 uplink / 云端 relay | src/testsystem/hub/uplink.py:27-30；relay.py:14-16；docs/CLOUD_HUB.md | high |

## 4. 关键边（关系）

| 边 | 类型/协议 | 证据 sourceRefs | 置信度 |
| --- | --- | --- | --- |
| SPA → FastAPI | HTTP JSON + HttpOnly Cookie | app.py:177-179；README.md:54 | high |
| FastAPI → SQLite | 读写/事务 | database.py；app.py:69 | high |
| AgingManager → 通道子进程 | spawn + 管道（结果上行/stop 下行） | aging.py:22-30,243-251 | high |
| 通道子进程 → 硬件 | 直接设备操作（复用执行器） | aging_worker.py:20-21 | high |
| 终端 → MES | HTTP（urllib，禁跟随重定向） | mes.py:37-42,146-156 | high |
| outbox 与业务写入同事务入队 | in-process SQL | docs/PROJECT_GUIDE.md:97；database.py:434（sync_outbox 表）；hubsync/outbox.py | high |
| 终端 → Hub：推送/长轮询/上行/心跳/enroll | HTTP + token | hubsync/manager.py:334-491；client.py；hub/enrollment.py、devices.py | high |
| Hub → 终端：长轮询下发（约 1s） | HTTP 长轮询 | hub/notify.py；docs/HUB_ARCHITECTURE.md:103；docs/PROJECT_GUIDE.md:99 | high（周期数值来自文档，medium） |
| 冲突：服务端为准 + 本地副本 | 同步策略 | database.py:468（sync_conflicts）；docs/PROJECT_GUIDE.md:99；docs/HUB_ARCHITECTURE.md:227 | high |
| 固件：下载→SHA-256 校验→登记；未到位挂 sync_waiting | 同步策略 | database.py:497,511；hubsync/firmware.py；docs/PROJECT_GUIDE.md:97 | high |
| Hub → 云端：uplink 主动上报 | HTTP | hub/uplink.py:27-30；docs/CLOUD_HUB.md | high |
| 模块 import 边（module-map.dot 全部实线） | depends-on | 逐文件 grep `from .` 验证（2026-12-19），如 app.py:48-73、executor.py:26-39、hub/uplink.py:27-30 | high |

## 5. 推断与待验证项（low / unknown）

| 项 | 现状 | 验证任务 |
| --- | --- | --- |
| module-map.dot 的职责分组（cluster） | 分组为绘图聚类，非代码包边界（low） | 无需验证；节点与边本身均有 import 证据 |
| 实际部署形态（单机一体 / 主从 / 两级上云） | 三种形态均有代码与部署文档支持，但**本仓库无法确认用户产线实际采用哪种**（unknown） | 询问用户或查看现场 testsystem.conf / hub-data 是否存在 |
| MES 实际端点与报文格式 | 代码支持可配置 HTTP 上传；具体对接的 MES 厂商/地址未知（unknown） | 查 data/ 下 settings 表 mes 配置 |
| 长轮询周期“约 1 秒” | 文档描述（medium），未逐行核对超时参数 | 读 hub/notify.py 与 hubsync/manager.py:_pull_loop 的 timeout |
| 硬件协议在生产中的实际使用分布 | 九类适配器均存在；默认仿真器（high 存在性，使用分布 unknown） | 查 protocol_configs 表实际数据 |
| 前端页面 ↔ 后端路由逐一对应 | 未逐页核对（medium，整体由 docs/API.md 覆盖） | 需要时按 docs/API.md 抽查 |

## 6. 证据来源清单

- 代码：src/testsystem/（app、auth、database、aging、executor、protocols、mes、hubsync/*、hub/*）
- 配置：pyproject.toml、package.json、vite.config.ts、packaging/*.conf.example
- 文档：README.md、docs/PROJECT_GUIDE.md（§2 总体架构）、docs/HUB_ARCHITECTURE.md、docs/CLOUD_HUB.md、docs/DATA_ARCHITECTURE.md（演进方案，**未纳入当前架构模型**）
- 运行时数据：未采集（本模型为静态当前架构，非运行时观测）