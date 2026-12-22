# Pilot 生产测试系统 — 当前架构说明（system-model.summary.md）

- 生成日期：2026-12-19 ｜ 版本：0.12.0 ｜ 范围：**当前架构**（静态代码+文档证据，非运行时观测）
- 产出技能：`system-modeler` + `c4model`（Structurizr DSL）+ `graphviz`（DOT）
- 证据索引：[system-model.evidence.md](system-model.evidence.md)

## 1. 一句话定位

一套**单机自治、可选两级汇聚**的产线生产测试系统：工位终端（FastAPI + Vue3 + SQLite）完成扫码→低代码流程测试→报告→MES 上报；厂内 Hub 汇聚主数据与测试数据；可选云端服务做跨厂只读汇总。三种服务形态共用同一个可执行文件，按 `--hub` / `--cloud` 命令行区分（src/testsystem/__init__.py:436）。

## 2. 系统边界与角色

| 角色 | 权限边界（auth.py:40-60） |
| --- | --- |
| 管理员 admin | 全部功能 + 账号管理 + 系统设置 + 报告删除/恢复 |
| 工程师 engineer | 默认含流程编排/通讯/固件/烧录/同步，按账号功能授权（users.features） |
| 操作工 operator | 默认 production / reports / aging |

外部系统：**MES**（HTTP 上传报告、同步产品/工站主数据，端点可配置）；**产品硬件/仿真器**（9 类协议适配器：Simulator/Serial/TCP/CAN/Modbus/BLE/MQTT/J-Link/Carvera，默认仿真器可无硬件跑通全流程）。

## 3. 关键架构决策（均有代码/文档证据）

1. **SQLite 单进程写库**（WAL + 外键 + 显式事务 + busy_timeout）：单机工作站定位，多工位并行仍是一个进程写库；生产禁止多 Uvicorn worker（README.md:63）。
2. **老化通道 = 独立 spawn 子进程**：每通道一个进程（1~64），持流程快照、不连数据库、经管道回报；驱动卡死/崩溃不拖垮服务端，服务端退出子进程自行结束（aging.py:243）。
3. **低代码流程是受限 JSON，不执行任意 Python**：保存前由 compiler/control_compiler 编译校验；Hub 侧 apply_change 复用同一编译器，保证两端校验一致。
4. **同步采用 outbox 模式**：业务写入与 sync_outbox 入队同事务；SyncManager 五个后台线程（推送/长轮询拉取/上行/心跳/发现）；冲突“服务端为准 + 本地另存副本”，不静默覆盖。
5. **主数据下行、测试数据上行**：流程/产品/工站/固件/维修任一终端修改先到 Hub 再长轮询分发（约 1s）；运行/报告/烧录/老化/扫码/审计单向汇总，可选 uplink 转发云端（云端按站点分库）。
6. **通讯资源互斥登记**（comm_resources.py）：生产测试/手动控制/老化通道启动前互查串口与设备占用。
7. **前端双入口单仓库**：终端 index.html 与控制台 hub.html 共用 Vue3 工程，Vite 构建产物由 FastAPI 托管，产线运行不需要 Node.js。
8. **烧录与更新是独立子系统**：`flasher.py` + `flash_jobs.py`（烧录台任务、并行槽位）+ `flashers/` 子包（8 个后端按需导入）；`updater.py`（在线更新：Hub 分发 → 终端拉取安装，换目录保留数据、失败回滚）；`flow_table.py`（v1 流程 ↔ Excel 表格互转）。

## 4. 阅读顺序与文件清单

| 顺序 | 文件 | 回答的问题 | 打开方式 |
| --- | --- | --- | --- |
| ① | [system-model.structurizr.dsl](system-model.structurizr.dsl) | 系统全景/边界/容器/组件（C4 六视图：Landscape、TerminalContext、TerminalContainers、TerminalComponents、HubContainers、CloudContainers） | Qoder 的 Structurizr DSL 查看器 |
| ② | [module-map.dot](module-map.dot) | 后端 40+ 模块谁依赖谁（import 级证据，含跨进程/跨服务运行时边） | Qoder 的 Graphviz DOT 查看器，或 `dot -Tsvg` |
| ③ | [data-sync-flow.dot](data-sync-flow.dot) | 终端↔Hub↔云端数据怎么流（outbox、五线程、长轮询、冲突、上云） | 同上 |
| ④ | [system-model.evidence.md](system-model.evidence.md) | 每个节点/边的证据出处与置信度、待验证项 | 直接阅读 |

## 5. 已知边界与待验证项

- **实际部署形态未知**：单机一体 / 主服务端+工位终端 / 两级上云三种形态代码均支持，本模型如实画出全部能力，但用户产线实际采用哪种需现场确认。
- **MES 实际端点/报文**：对接配置在 settings 表，仓库内不可见。
- **长轮询“约 1 秒”** 来自文档描述（medium），未逐行核对超时参数。
- docs/DATA_ARCHITECTURE.md 的 PostgreSQL 中心化是**演进方案（target）**，未纳入当前架构模型。
- 本模型未做质量/风险评审；如需架构评审、变更影响分析或部署拓扑细化，可分别走 `risk-quality-reviewer`、`dependency-impact-analyzer`、`deployment-topology-analyzer`。

## 6. 维护说明

- 重新生成：修改代码后按 evidence.md 的 sourceRefs 抽查节点/边是否仍成立，再更新 DSL/DOT 源文件；**源文件是唯一事实来源**，渲染预览为派生产物。
- **查看器无需另行安装**：已启用的「架构可视化」插件自带 Structurizr DSL 查看器（`.dsl`）与 Graphviz DOT 查看器（`.dot`/`.gv`，内嵌 WASM Graphviz，不依赖系统二进制）。在 Qoder 中打开对应文件即可用格式查看器预览。
- 已用插件查看器脚本验证三个源文件全部解析/渲染成功，并导出派生 SVG：[module-map.svg](module-map.svg)、[data-sync-flow.svg](data-sync-flow.svg)（2026-12-19）。
- 已知解析器限制：该 DSL 查看器在 `enterprise` 分组内会丢失元素别名，本模型已改用顶层元素 + 注释标注厂内边界；如用官方 Structurizr 工具可恢复 enterprise 分组。