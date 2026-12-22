# 数据架构与中心化存储设计

> 状态：长期演进方案（第一版实现见 [HUB_ARCHITECTURE.md](HUB_ARCHITECTURE.md)：Hub 使用 SQLite 单进程 + 本地制品目录；本文件描述规模化到 PostgreSQL/对象存储的目标形态）
> 适用版本：0.9.0
> 目标：评估现有数据库设计，给出「边缘执行 + 中心存储」的拆分方案，使测试报告与测试流程可以在局域网/互联网间互通
> 原则：边缘自治、事实单向汇聚、主数据版本化、不共享数据库文件
>
> **2026-12 现状**：本文的「边缘-中心同步」提案已在 SQLite 形态落地第一版——`hubsync/` 五个后台线程 + `sync_outbox` 发件箱（业务事务内入队）、`device_profile` 设备身份、**双向**主数据同步（revision 冲突检测，冲突入 `sync_conflicts` 人工处理）、固件下载队列（`sync_firmware`/`sync_waiting`）与更新包分发；中心侧是 `hub/` 的 SQLite（结构版本 6，33+ 张表），不是 PostgreSQL。本文 §7/§8/§12 的提案表名 / 端点 / 事件名与落地实现有出入（实际端点 `/api/v1/ingest/<kind>` 与 `/api/v1/master/*`，kind 为 `master.*` / `run` / `report.state` / `flash.batch` / `aging.batch` / `scan.batch` / `audit`），以 [HUB_ARCHITECTURE.md](HUB_ARCHITECTURE.md) 与代码为准；PostgreSQL / 对象存储仍是规模化时的演进方向。

## 目录

- [1. 结论摘要](#1-结论摘要)
- [2. 现状评估](#2-现状评估)
  - [2.1 当前拓扑与数据流](#21-当前拓扑与数据流)
  - [2.2 值得保留的设计](#22-值得保留的设计)
  - [2.3 问题清单](#23-问题清单)
- [3. 设计目标与原则](#3-设计目标与原则)
- [4. 目标架构](#4-目标架构)
  - [4.1 拓扑](#41-拓扑)
  - [4.2 部署形态](#42-部署形态)
  - [4.3 技术选型](#43-技术选型)
  - [4.4 非目标](#44-非目标)
- [5. 数据归属与同步边界](#5-数据归属与同步边界)
  - [5.1 数据分类](#51-数据分类)
  - [5.2 流程语义与硬件绑定分离](#52-流程语义与硬件绑定分离)
- [6. 中心库设计](#6-中心库设计)
  - [6.1 领域划分](#61-领域划分)
  - [6.2 关键表结构](#62-关键表结构)
  - [6.3 报告与制品](#63-报告与制品)
  - [6.4 容量估算与保留策略](#64-容量估算与保留策略)
- [7. 边缘库改造](#7-边缘库改造)
  - [7.1 新增表](#71-新增表)
  - [7.2 单写者与事务性 outbox](#72-单写者与事务性-outbox)
  - [7.3 ID、时间与迁移](#73-id时间与迁移)
  - [7.4 settings 拆分](#74-settings-拆分)
- [8. 同步协议](#8-同步协议)
  - [8.1 事件模型](#81-事件模型)
  - [8.2 上行与确认](#82-上行与确认)
  - [8.3 下行与版本](#83-下行与版本)
  - [8.4 断网、幂等与时钟](#84-断网幂等与时钟)
  - [8.5 删除与更正](#85-删除与更正)
- [9. 安全设计](#9-安全设计)
- [10. 分阶段落地路线](#10-分阶段落地路线)
- [11. 需要决策的问题](#11-需要决策的问题)
- [12. 附录：现有表去向映射](#12-附录现有表去向映射)

---

## 1. 结论摘要

现有的 `testsystem.db` 是一份**合格的单机边缘库**，但不是一份可以支撑多工位、跨网络的数据底座。它缺的不是表结构细节，而是三个维度：

1. **设备身份**——没有 `device_id` / `site_id`，工站只是报告上的一个字符串；
2. **同步模型**——当时没有 outbox、全局 ID、幂等键、接收时间和删除墓碑（0.10.0 起已在 SQLite 形态落地第一版：`sync_outbox` 发件箱 + 批次幂等 + `device_profile`，见文首「2026-12 现状」；全局 ID / 删除墓碑仍属 PostgreSQL 目标态）；
3. **主数据版本**——流程被就地覆盖（`scripts.version + 1`），没有不可变版本表。

因此，正确做法不是把 `testsystem.db` 搬到服务器上，也不是让多台工位共享同一个 `.db` 文件，而是：

- **边缘**：继续用 SQLite，作为执行事实的本地唯一写入口，断网可用；
- **中间**：用 outbox + HTTPS 把事实单向汇聚到中心；
- **中心**：PostgreSQL 存索引化事实与主数据，MinIO/S3 存报告、固件等大对象；
- **流程/配置/固件**：由中心权威发布，边缘只读缓存，版本化下发；
- **MES**：改为由中心统一代传，凭据不再散落在工位。

一句话：**把「执行」和「数据管理」沿 HTTP 边界切开，而不是沿数据库文件切开。**

---

## 2. 现状评估

### 2.1 当前拓扑与数据流

```text
┌──────────────── 单台测试工位（一个进程）────────────────┐
│  浏览器 UI -> FastAPI(app.py) -> 执行器(executor/control_flow)
│                          │                              │
│                          │ 裸 SQL                       │
│                          ▼                              │
│                 data/testsystem.db (SQLite, WAL)        │
│                          │                              │
│     ┌────────────────────┼────────────────────┐         │
│     │                    │                    │         │
│  固件仓 data/firmware  NC 文件 data/nc   备份 data/backups
│                                                         │
│  老化：每通道一个 multiprocessing 子进程，结果回传父进程后落库
└─────────────────────────────────────────────────────────┘
```

- 部署单位是「一台工位一个进程 + 一个数据目录」；
- 所有业务表都在同一个 SQLite 文件里；
- 目前唯一的对外数据出口是 MES 报告上传；
- 跨工位交换数据的唯一手段是备份 zip 或人工拷库。

当前实测数据量很小：整个库 444 KB、111 页、4 条运行记录。**现阶段不存在性能问题**，要解决的是架构边界问题。

### 2.2 值得保留的设计

| 设计 | 说明 |
| --- | --- |
| SQLite + WAL + 短连接 + `BEGIN IMMEDIATE` + 15s busy_timeout | 对单工位边缘是正确选型；8 路并行测试 + 老化父进程单写者足够 |
| 老化子进程只回传结果，由父进程落库 | 天然满足「单写者」，这是 SQLite 稳定的前提，应作为铁律 |
| `test_runs.script_snapshot_json` 保存流程快照 | 报告可复现，方向正确（中心化时要改成引用不可变版本） |
| `UNIQUE INDEX ... WHERE status = 'RUNNING'` 按工站防并发 | 业务约束下沉到数据库，很好 |
| MES 上传幂等键 + `mes_upload_logs` 逐次留痕 | 已经是 outbox 思想的雏形 |
| 固件按 sha256 内容寻址 | 中心化后可直接复用为对象存储 key |
| 全系统 UTC ISO 时间、审计日志、在线备份 | 运维基础合格 |

### 2.3 问题清单

按对「中心化」目标的阻塞程度排序。

#### P0：不解决就无法做中心汇聚

**1）没有设备/工站身份维度**

`station` 只是报告行上的字符串，来自 `settings.station_id`（当前为 `STATION-01`）。没有任何行带 `device_id` / `site_id`，也没有设备注册与设备凭据。多台设备把数据汇到中心后，无法可靠去重、归属和追责。

**2）没有同步模型**

无 outbox、无全局 ID、无幂等键、无接收时间、无删除墓碑、无批次游标。报告和流程只能靠备份包或人工拷贝交换，且无法回答「哪些数据已经到中心、哪些还差」。

**3）多工位共享 SQLite 文件不可行**

如果「本地一台电脑存数据」指各工位直接访问同一个 `.db` 文件（SMB/NFS 共享），必须否决：

- SQLite 的 WAL 锁依赖本地文件系统语义，网络共享上锁会失效，可能损坏库；
- 没有网络鉴权，任何能访问共享目录的人都能改库；
- 并发写会频繁 `SQLITE_BUSY`，产线节拍不可接受；
- 备份/恢复时无法保证一致性。

正确形态是**中心跑一个服务，工位通过 HTTP 访问**。

**4）流程没有不可变版本**

`src/testsystem/app.py` 保存流程时执行 `UPDATE scripts SET ... version = version + 1`，直接覆盖旧定义。流程历史只存在于各次运行的快照里。中心要下发流程、回答「当时跑的是哪一版」，必须有不可变的 `flow_versions`。

#### P1：数据模型的结构性缺陷

**5）大 JSON 重复进库**

真实 A1S 流程定义可达 57 KB；`test_runs.script_snapshot_json` 每次运行存一整份，`reports.report_json` 又把测试项结果再包一份。数据量随「运行次数 × 流程大小」膨胀，同一流程版本被重复存储上千次。

**6）`settings` 是万能 KV**

`station_id`（设备身份）、`flasher_profiles`（硬件配置）、`mes`（可能含凭据）、`auth_secret`（密钥）全部塞在一张键值表里，值是 JSON：

- 无类型、无 schema 校验；
- 无法按工位区分；
- 无法审计 diff；
- 无法从中心下发；
- 密钥与普通配置混在一起。

**7）报告「事实」与「投递状态」耦合**

`reports.mes_status / mes_attempts / mes_response` 让一行不可变事实带上了可变工作流状态。中心化后 MES 应由中心统一投递，这些字段会成为多写冲突点。

**8）硬件绑定与流程语义混在同一个 JSON**

`protocol_configs` 的一个配置同时包含：

- 本机绑定：`port: COM3`、`baudrate`、`host`、MQTT 用户名/密码；
- 协议语义：`send_format`、`send_type`、`byte_order`、`scale`、超时。

中心分发流程时，前者绝不能跟着走，后者必须走。MQTT 配置里还有明文密码，更不能进同步事件。

**9）制品没有对象化**

固件在本地目录、报告 JSON 在库里、NC 文件在 `data/nc/`，没有统一的内容寻址、哈希校验、生命周期管理和跨机分发。

#### P2：会逐渐咬人的问题

| 问题 | 影响 |
| --- | --- |
| 迁移全靠手写 `PRAGMA` + `ALTER`，没有 `schema_version` 表 | 边缘/中心版本错开时，升级顺序会成为事故源 |
| ID 体系混用（TEXT UUID 与 INTEGER 自增） | 跨系统引用不稳定；自增 ID 在边缘离线生成时可能撞号 |
| 报告号 `RPT-{日期}-{8位随机}` 无站点前缀 | 全局唯一性偏弱，中心合并时可能冲突 |
| `products` 每台工位各自维护 | 同一 SN 跨工位无法形成生产谱系（genealogy） |
| `aging_cycles` 无界增长，只按天数清理 | 长期运行后库体积和查询变慢 |
| `flash_auto_numbers` 每烧一片插一行 | 退化的计数器，行数无意义增长 |
| 审计日志不汇总、报告永不归档 | 中心化后无法做统一追溯与合规留存 |

---

## 3. 设计目标与原则

1. **一个进程 = 一个工位 = 一个 `device_id`**
   当前架构天然如此，把它显式化、注册化、可认证。
2. **边缘是执行事实的唯一写入方，中心是配置主数据的唯一权威**
   不做双向字段级同步，避免冲突解决。
3. **跨边界只走 HTTP(S) API**
   不共享数据库文件，不让工位直连中心数据库。
4. **事实只追加，主数据不可变版本化**
   删除用墓碑事件，更正用新事件；已上报的运行和报告不允许原地修改。
5. **大对象走对象存储**
   库里只留索引、摘要和 sha256。
6. **离线优先**
   网络故障不影响测试执行；同步是最终一致的补偿过程。
7. **凭据与硬件绑定留在边缘**
   中心只下发语义，不下发设备密码和串口号。

---

## 4. 目标架构

### 4.1 拓扑

```text
┌──────────────── 边缘：每台测试工位 ─────────────────┐
│  浏览器 UI ── FastAPI ── 执行器（串口/USB/CAN/TCP）  │
│                    │                                │
│                    ▼                                │
│          SQLite（本地事实 + outbox + 缓存）          │
│                    │                                │
│            Sync Worker（后台线程）                   │
└────────────────────┼────────────────────────────────┘
                     │ HTTPS：批量事实上行 / 增量配置下行
                     ▼
┌──────────────── 中心 Hub ───────────────────────────┐
│  hub-api：设备鉴权、事件校验、幂等、批次、审计        │
│      ├── PostgreSQL：索引化事实 + 主数据             │
│      ├── MinIO / S3：报告 JSON、固件、NC、附件       │
│      ├── MES 投递器：统一出口、统一凭据、统一重试    │
│      └── 查询 API / 看板：产量、良率、谱系、失败分布 │
└────────────────────┬────────────────────────────────┘
                     │ 可选：多厂/异地
                     ▼
           云端 PostgreSQL + 对象存储（二级中心）
```

关键点：

- 边缘 UI 仍可单独使用，操作员不依赖中心；
- 中心不反向写边缘执行表，只下发配置与流程；
- 报告、固件等大对象通过预签名 URL 直传对象存储，Hub 只做校验与索引；
- 多厂场景下，厂内 Hub 与云中心之间复用同一套同步协议。

### 4.2 部署形态

| 形态 | 适用场景 | 组成 | 评价 |
| --- | --- | --- | --- |
| **A. 厂内 LAN Hub** | 单厂，几台到几十台工位 | 一台工控机/服务器，Docker Compose：`postgres` + `minio` + `hub-api` | **推荐作为第一步**，简单、可控、断外网不影响生产 |
| **B. 云中心** | 无厂内服务器、需要远程看板 | 云服务器 + 托管 PostgreSQL + 对象存储，TLS 暴露 | 工位只需出站 HTTPS，无需公网 IP |
| **C. 两级混合** | 多厂区 / 网络不稳定 | 厂内 Hub 本地汇聚，再异步 uplink 到云 | 最终形态，协议与 A 复用 |

选型建议：

- **中心用 PostgreSQL，不用 SQLite**：多写、分区、JSONB、备份、网络访问全面占优；
- **边缘坚定保留 SQLite**，不要为了「统一」把边缘换成 PostgreSQL——那会把硬件交互绑到网络上，是倒退；
- 即使 IT 只允许 Windows 单机，PostgreSQL 也有 Windows 安装包，照样可用。

### 4.3 技术选型

| 组件 | 推荐 | 说明 |
| --- | --- | --- |
| 中心关系库 | PostgreSQL 16 | 月分区、JSONB、部分索引、成熟的备份工具链 |
| 对象存储 | MinIO（厂内）/ S3、OSS、COS（云） | 内容寻址，按 sha256 命名 |
| Hub 服务 | Python + FastAPI | 与现有技术栈一致，可复用流程校验/编译器代码 |
| 迁移 | 编号 SQL + `schema_migrations` | 前后端各自独立、只向前迁移；不引入 ORM 依赖 |
| 消息队列 | 不需要 | outbox + HTTP 批量在几十台工位规模足够，规模上来再评估 |
| 看板 | Metabase / Grafana / 自研页面 | 先直连只读库或物化视图，避免复杂 ETL |

关于 Hub 的代码组织：

- 建议在同一个仓库新增 `src/hub/`，复用 `compiler.py`（流程校验）、`protocol_definitions.py`、`utils.py`；
- 边缘继续使用 `sqlite3`，Hub 使用 `psycopg`，各自保留显式 SQL 风格，不强行统一 ORM；
- 不要把 Hub 做成边缘程序的「远程模式」，否则两种运行模型会互相污染。

### 4.4 非目标

- **不替代 MES**：MES 仍是下游系统，Hub 只是统一出口；
- **不做实时遥测平台**：测试项级数据是业务事实，不是毫秒级时序；
- **不做多租户 SaaS**：当前是单厂/多厂自用，权限模型按站点和角色即可；
- **不把边缘改成无状态**：离线执行能力是产线的基本要求。

---

## 5. 数据归属与同步边界

### 5.1 数据分类

这张表是整个方案的核心：每一类数据必须能回答「谁是权威、往哪个方向走、什么时候走、怎么去重」。

| 数据 | 权威方 | 方向 | 同步时机 | 策略 |
| --- | --- | --- | --- | --- |
| 流程定义 / 版本 | 中心 | 中心 → 边缘 | 发布/变更 | 不可变版本 + hash 校验，边缘只读 |
| 工站绑定、逻辑通道映射 | 中心 | 中心 → 边缘 | 变更 | 见 5.2 |
| 固件元数据 | 中心 | 中心 → 边缘 | 变更 | 二进制按需下载，sha256 校验 |
| 用户与角色 | 中心 | 中心 → 边缘 | 变更 | 边缘缓存，支持离线登录 |
| 测试运行 + 测试项 | 边缘 | 边缘 → 中心 | 每次运行结束 | **以「一次运行」为原子单元**打包上行 |
| 报告（索引 + 摘要） | 边缘生成，中心保存 | 边缘 → 中心 | 报告生成后 | 大 JSON 进对象存储，库内存索引 |
| 烧录记录 | 边缘 | 边缘 → 中心 | 每片或批量 | 随运行包或独立小包 |
| 老化轮次 | 边缘 | 边缘 → 中心 | 每 N 分钟 / 任务结束 | 失败轮全量 + 每通道日聚合 |
| 审计日志 | 边缘 | 边缘 → 中心 | 批量 | 只增 |
| SN 扫码事件 | 边缘 | 边缘 → 中心 | 扫码/随运行包 | 中心合并成 SN 谱系 |
| 运行中状态、调试会话 | 边缘 | **不同步** | — | 纯运行时态，中心经心跳展示 |
| 烧录队列（烧录台任务） | 边缘 | **状态快照上行** | `/api/v1/ingest/flash` 的 `job` | 提交 / 开始 / 结束 / 取消各一份快照（`seq` 单调，旧的丢弃）；无运行的手动烧录记录走 `flash.batch`；串口等连接参数与任务级 options 留在边缘 |
| 串口/波特率/MQTT 凭据 | 边缘 | **不同步** | — | 本机硬件绑定，绝不进中心 |
| 备份文件、NC 文件 | 边缘 | 按需 | 手动/发布 | NC 作为流程附件走对象存储；备份不上中心 |

### 5.2 流程语义与硬件绑定分离

当前 `protocol_configs` 把两者混在一个 JSON 里。中心分发时必须拆成两层：

**A. 协议语义模板（中心管理，随流程版本走）**

- `send_format`、`send_type`、`byte_order`、`scale`
- 超时、重试、帧格式
- 逻辑通道名（`serial_1`、`can_1`、`carvera`）

**B. 工位通道绑定（本机管理，不上行）**

- `port`（COM5、/dev/ttyUSB0）、`baudrate`
- `host`、`tcp_port`
- MQTT 用户名/密码、J-Link DLL 路径
- USB 设备匹配规则（MakeraZ1 等）

中心维护 `flow_versions.requires_json`，声明该流程需要：

- 哪些逻辑通道；
- 哪些固件组件与最低版本；
- 最低脚本 `schema_version`；
- 是否需要摄像头、烧录后端等能力。

工站注册时上报自己的能力和绑定，Hub 在发布时做**可部署性校验**：通道对不上就不允许发布到该工站。这样同一份流程能安全下发到接口配置不同的多台机器。

---

## 6. 中心库设计

### 6.1 领域划分

中心库按领域分 Schema（或表前缀），不要复制边缘库的 18 张表：

```text
identity   sites / lines / stations / users / roles
catalog    product_models / firmware_artifacts
flow       flows / flow_versions / flow_station_bindings / flow_releases
execution  test_runs / test_items / control_events / sn_registry
report     reports / report_deliveries / report_artifacts
flashing   flash_records
aging      aging_jobs / aging_channels / aging_cycles
ops        audit_logs / sync_batches / schema_migrations
```

### 6.2 关键表结构

以下为字段级草案，实际实现时再补约束、索引和分区。

#### 身份与站点

```sql
CREATE TABLE sites (
  id            uuid PRIMARY KEY,
  code          text NOT NULL UNIQUE,
  name          text NOT NULL,
  timezone      text NOT NULL DEFAULT 'Asia/Shanghai'
);

CREATE TABLE lines (
  id      uuid PRIMARY KEY,
  site_id uuid NOT NULL REFERENCES sites(id),
  code    text NOT NULL,
  name    text NOT NULL,
  UNIQUE (site_id, code)
);

CREATE TABLE stations (
  id              uuid PRIMARY KEY,
  site_id         uuid NOT NULL REFERENCES sites(id),
  line_id         uuid REFERENCES lines(id),
  code            text NOT NULL,
  name            text NOT NULL,
  model           text,
  app_version     text,
  capability_json jsonb NOT NULL DEFAULT '{}',
  status          text NOT NULL DEFAULT 'active',  -- active | disabled | retired
  last_seen_at    timestamptz,
  created_at      timestamptz NOT NULL DEFAULT now(),
  UNIQUE (site_id, code)
);
```

#### 流程版本

```sql
CREATE TABLE flows (
  id                 uuid PRIMARY KEY,
  code               text NOT NULL UNIQUE,
  name               text NOT NULL,
  product_model      text NOT NULL,
  current_version_id uuid,
  status             text NOT NULL DEFAULT 'draft',  -- draft | released | archived
  created_at         timestamptz NOT NULL DEFAULT now(),
  updated_at         timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE flow_versions (
  id              uuid PRIMARY KEY,
  flow_id         uuid NOT NULL REFERENCES flows(id),
  version         integer NOT NULL,
  schema_version  integer NOT NULL,          -- 兼容 v1/v2 脚本
  definition_json jsonb NOT NULL,
  requires_json   jsonb NOT NULL DEFAULT '{}', -- 逻辑通道、固件组件、最低版本
  content_hash    text NOT NULL,
  created_by      text NOT NULL,
  created_at      timestamptz NOT NULL DEFAULT now(),
  UNIQUE (flow_id, version),
  UNIQUE (flow_id, content_hash)
);

CREATE TABLE flow_station_bindings (
  flow_id              uuid NOT NULL REFERENCES flows(id),
  station_id           uuid NOT NULL REFERENCES stations(id),
  enabled              boolean NOT NULL DEFAULT true,
  config_override_json jsonb NOT NULL DEFAULT '{}',
  PRIMARY KEY (flow_id, station_id)
);
```

要点：

- `flow_versions` 一旦发布不可修改，编辑产生新版本；
- `content_hash` 用于边缘校验与去重；
- 运行只引用 `flow_version_id`，不再每次存整份定义；
- 需要完整快照时，从 `flow_versions` 取，天然可复现。

#### 执行事实

```sql
-- 说明：按月分区时主键必须包含分区键，因此实际主键为 (id, finished_at)；
-- 未定义分区前无法插入，部署时由迁移脚本按月预建分区。
CREATE TABLE test_runs (
  id                uuid NOT NULL,             -- 边缘生成的 UUIDv7
  station_id        uuid NOT NULL REFERENCES stations(id),
  edge_run_id       uuid NOT NULL,
  sn                text NOT NULL,
  product_model     text NOT NULL,
  flow_version_id   uuid NOT NULL REFERENCES flow_versions(id),
  flow_hash         text NOT NULL,
  operator_name     text NOT NULL,
  status            text NOT NULL,             -- RUNNING | PASS | FAIL | ABORTED
  started_at        timestamptz NOT NULL,
  finished_at       timestamptz,
  clock_skew_ms     integer NOT NULL DEFAULT 0,
  received_at       timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (id, finished_at),
  UNIQUE (station_id, edge_run_id)
) PARTITION BY RANGE (finished_at);

CREATE TABLE test_items (
  run_id        uuid NOT NULL,
  seq           integer NOT NULL,
  item_id       text NOT NULL,
  node_id       text,
  path          text,
  iteration     integer,
  item_name     text NOT NULL,
  status        text NOT NULL,                 -- PENDING | RUNNING | PASS | FAIL | SKIPPED
  expected      text,
  actual        text,
  message       text,
  attempts      integer NOT NULL DEFAULT 0,
  duration_ms   integer NOT NULL DEFAULT 0,
  details_json  jsonb NOT NULL DEFAULT '[]',
  prints_json   jsonb NOT NULL DEFAULT '[]',
  PRIMARY KEY (run_id, item_id)
);
```

分区说明：

- `test_runs` 按月分区，主键需包含分区键（实际实现为 `PRIMARY KEY (id, finished_at)`）；
- `test_items` 按月分区或按 `run_id` 哈希分区；
- 超过约 5000 万行后，历史明细转 Parquet/对象存储，只保留失败项与汇总。

#### 报告与投递状态

```sql
CREATE TABLE reports (
  id               uuid PRIMARY KEY,
  report_no        text NOT NULL UNIQUE,
  run_id           uuid NOT NULL UNIQUE,
  station_id       uuid NOT NULL,
  sn               text NOT NULL,
  product_model    text NOT NULL,
  flow_version_id  uuid NOT NULL,
  status           text NOT NULL CHECK (status IN ('PASS', 'FAIL')),
  summary_json     jsonb NOT NULL,
  artifact_uri     text NOT NULL,
  artifact_sha256  text NOT NULL,
  artifact_bytes   bigint NOT NULL,
  created_at       timestamptz NOT NULL,
  received_at      timestamptz NOT NULL DEFAULT now(),
  deleted_at       timestamptz,
  deleted_by       text
);

CREATE TABLE report_deliveries (
  report_id     uuid NOT NULL REFERENCES reports(id),
  channel       text NOT NULL,        -- mes | sftp | webhook ...
  status        text NOT NULL,        -- pending | uploading | success | failed
  attempts      integer NOT NULL DEFAULT 0,
  last_response text,
  updated_at    timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (report_id, channel)
);

CREATE TABLE report_delivery_attempts (
  id         bigserial PRIMARY KEY,
  report_id  uuid NOT NULL,
  channel    text NOT NULL,
  attempt    integer NOT NULL,
  request    jsonb NOT NULL,
  success    boolean NOT NULL,
  response   text,
  created_at timestamptz NOT NULL DEFAULT now()
);
```

**报告事实与投递状态必须分表**：报告行只描述「测了什么、结果如何」，投递状态描述「送到 MES 没有」，后者可以反复变化。

#### SN 谱系

```sql
CREATE TABLE sn_registry (
  sn               text PRIMARY KEY,
  product_model    text NOT NULL,
  site_id          uuid NOT NULL,
  first_seen_at    timestamptz NOT NULL,
  first_station_id uuid,
  last_station_id  uuid,
  last_seen_at     timestamptz
);
```

由各工站的扫码事件与运行包合并而来。中心不依赖边缘的 `products` 表，因为每台工位只知道自己见过的 SN。

#### 同步元数据

```sql
CREATE TABLE sync_batches (
  station_id  uuid NOT NULL,
  batch_id    uuid NOT NULL,
  seq_from    bigint NOT NULL,
  seq_to      bigint NOT NULL,
  event_count integer NOT NULL,
  sha256      text NOT NULL,
  received_at timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (station_id, batch_id)
);
```

用于幂等、追溯和「中心到底收到了哪些」。

### 6.3 报告与制品

**报告生成的职责留在边缘**，因为报告依赖本地执行细节和实时上下文。中心只负责：

1. 接收报告索引与摘要；
2. 保存完整报告 JSON（对象存储）；
3. 统一投递 MES；
4. 提供跨站查询与下载。

对象命名建议：

```text
reports/{yyyy}/{mm}/{station_code}/{report_no}.json.gz
firmware/{product_model}/{component}/{version}/{sha256}.bin
flows/{flow_code}/{version}/{content_hash}.json
nc/{flow_code}/{version}/{sha256}.nc
```

所有对象以 sha256 校验；数据库中只存 `uri + sha256 + bytes`。边缘上传流程：

1. 生成报告 JSON → gzip → 计算 sha256；
2. 写本地制品目录；
3. 用预签名 URL 直传对象存储；
4. 在运行包事件中带上 `artifact_uri` 与 `sha256`；
5. Hub 校验对象存在且哈希一致后落库。

这样 Hub 不承担大文件流量，边缘也能在断网时先把制品留在本地。

### 6.4 容量估算与保留策略

假设：单工位 200 次测试/天、每次 60 项、报告 JSON 80 KB（gzip 后约 20 KB）。

| 数据 | 4 工位 / 年 | 30 工位 / 年 |
| --- | --- | --- |
| `test_runs` | ~29 万行 | ~220 万行 |
| `test_items` | ~1750 万行 | ~1.3 亿行 |
| 报告制品（gzip） | ~1.5 GB | ~11 GB |
| 老化轮次（8 通道/台） | ~120 万行 | ~900 万行 |

结论：**PostgreSQL 单实例 + 按月分区完全吃得下**，不需要消息队列，也不需要数据湖。到 30 工位以上再考虑把测试项明细归档到 Parquet，用 DuckDB/ClickHouse 做分析。

保留策略建议：

| 数据 | 中心 | 边缘 |
| --- | --- | --- |
| 报告索引 | 永久 | 与本地运行一致 |
| 报告制品 | 3 年（可配置） | 90 天 |
| 测试项明细 | 热存 13 个月，之后归档 | 90 天 |
| 老化成功轮次 | 90 天 | 90 天 |
| 老化失败轮次 | 永久 | 永久（本地） |
| 审计日志 | 2 年 | 1 年 |
| 已确认 outbox | — | 7 天 |

---

## 7. 边缘库改造

边缘不重写，只增加边界。核心是四件事：设备身份、outbox、制品出库、迁移正式化。

### 7.1 新增表

```sql
CREATE TABLE schema_meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);

-- 设备身份：安装时生成一次，之后不可变
CREATE TABLE device_profile (
  device_id             TEXT PRIMARY KEY,   -- UUIDv7
  site_code             TEXT NOT NULL,
  station_code          TEXT NOT NULL,
  line_code             TEXT NOT NULL DEFAULT '',
  hardware_fingerprint  TEXT NOT NULL DEFAULT '',
  registered_at         TEXT,
  token_id              TEXT NOT NULL DEFAULT ''  -- 只存凭证编号，密钥存 DPAPI/受限文件
);

-- 事务性 outbox：所有需要上行的写入与业务写入同事务
CREATE TABLE outbox (
  seq             INTEGER PRIMARY KEY AUTOINCREMENT,
  entity          TEXT NOT NULL,            -- run | report | flash | aging | audit | sn
  natural_key     TEXT NOT NULL,            -- 幂等键，如 device_id + run_uuid
  event_schema    INTEGER NOT NULL DEFAULT 1,
  payload_json    TEXT NOT NULL,
  artifact_path   TEXT,                     -- 大对象本地路径（按 sha256 命名）
  created_at      TEXT NOT NULL,
  attempts        INTEGER NOT NULL DEFAULT 0,
  next_attempt_at TEXT,
  acked_at        TEXT,
  last_error      TEXT
);

CREATE UNIQUE INDEX ux_outbox_pending
  ON outbox(entity, natural_key)
  WHERE acked_at IS NULL;

CREATE INDEX ix_outbox_due ON outbox(acked_at, next_attempt_at, seq);
```

设计要点：

- `natural_key` 是幂等键，Hub 按它 upsert；
- 同一事实在未确认前只排队一次（部分唯一索引）；
- `event_schema` 让 Hub 能兼容旧版边缘；
- 成功确认后不立即删除，保留 7 天便于排查，再由维护任务清理。

### 7.2 单写者与事务性 outbox

**铁律：只有 FastAPI 主进程写 SQLite。**

- 老化子进程、烧录线程、协议线程一律把结果回传给主进程；
- 目前老化已经这样做了，扩展到其他后台任务时不要破坏；
- 如果未来必须多进程，先引入单独的写入进程/队列，不要让多个进程直接开 SQLite 连接。

**outbox 必须与业务写入同事务。** 例如报告落库：

```text
BEGIN IMMEDIATE
  INSERT INTO reports ...
  INSERT INTO outbox(entity='run', natural_key=..., payload_json=...)
COMMIT
```

否则会出现「有报告但没同步」的黑洞。反过来，同步器只读 outbox、不反向修改业务表（除了更新 `acked_at`）。

### 7.3 ID、时间与迁移

**ID：**

- 边缘生成的业务主键统一用 **UUIDv7**：离线可生成、按时间有序、中心可直接做主键；
- 现有的自增表（`flash_jobs`、`flash_records`、`audit_logs`）补 `edge_uid TEXT UNIQUE` 作为同步自然键；
- 报告号改为 `{site}-{station}-{YYYYMMDD}-{当日序号}`，离线可生成且全局唯一，Hub 只校验不分配。

**时间：**

- 业务时间统一 UTC ISO-8601（现有 `utc_now()` 已是这个格式）；
- 同步事件额外记录设备时间与 `clock_skew_ms`；
- 中心以 `received_at` 兜底排序，避免设备时钟漂移导致乱序。

**迁移：**

- 新增 `schema_migrations(version, checksum, applied_at)`；
- 迁移脚本编号、只向前、幂等；
- 边缘启动时检查版本，太旧要求先升级，太新拒绝启动（防止旧程序打开新库）；
- Hub 侧独立迁移，事件里带 `event_schema`，不要求边缘与 Hub 同版本。

### 7.4 settings 拆分

把现有 `settings` 拆成三类：

| 类别 | 存放位置 | 内容 | 是否上云 |
| --- | --- | --- | --- |
| 设备身份与硬件绑定 | `device.yaml` + 系统安全存储 | `device_id`、站点、串口、波特率、MQTT 凭据、烧录器路径 | 否 |
| 中心下发配置 | 本地缓存表（带版本） | 流程绑定、业务策略、MES 开关 | 由中心下发 |
| 本地运维配置 | `settings` 保留 | 备份周期、日志级别、保留天数 | 否 |

密钥处理：

- `auth_secret`、MQTT 密码、MES 凭据不应以明文 JSON 存在普通表；
- Windows 下用 DPAPI 加密，或存到受限 ACL 的独立文件；
- 中心只保存 MES 凭据（集中投递），不下发给工位。

---

## 8. 同步协议

### 8.1 事件模型

以「一次运行」为同步原子单元，避免逐项事件的乱序问题。

| 事件 | 自然键 | 载荷 | 时机 |
| --- | --- | --- | --- |
| `run.completed` | `station_id + edge_run_id` | 运行 + 全部测试项 + 报告索引 + 制品引用 | 运行结束、报告生成后 |
| `flash.recorded` | `station_id + edge_uid` | 烧录记录 | 每片或批量 |
| `aging.job.completed` | `station_id + job_uuid` | 任务、通道汇总、失败轮次 | 任务结束 |
| `aging.cycles.batch` | `station_id + job_uuid + channel_no + 批次号` | 增量轮次 | 每 N 分钟 |
| `audit.appended` | `station_id + edge_uid` | 审计条目 | 批量 |
| `sn.scanned` | `station_id + seq` | SN、型号、时间 | 扫码时（可并入运行包） |
| `heartbeat` | `station_id + 时间窗` | 版本、在线状态、队列长度 | 每 30–60 秒 |

事件信封：

```json
{
  "event_schema": 1,
  "event_type": "run.completed",
  "device_id": "0193...",
  "natural_key": "0193...:f0a2...",
  "occurred_at": "2026-12-11T02:31:45.123Z",
  "clock_skew_ms": 120,
  "payload": {},
  "artifact": {
    "uri": "reports/2026/12/ST-01/RPT-....json.gz",
    "sha256": "...",
    "bytes": 20480
  }
}
```

### 8.2 上行与确认

```text
POST /api/v1/ingest/batch
{
  "device_id": "...",
  "batch_id": "...",
  "seq_from": 1024,
  "seq_to": 1031,
  "events": [ ... ]
}
```

响应：

```json
{
  "accepted": ["natural_key_1", "natural_key_2"],
  "rejected": [{"natural_key": "...", "reason": "schema_invalid"}],
  "acked_seq": 1031
}
```

规则：

- Hub 逐事件幂等 upsert，重复自然键不产生重复行；
- 边缘收到 `accepted` 才写 `acked_at`；
- `rejected` 不重试（除非是临时错误），标记 `last_error` 供人工处理；
- 批次级 sha256 记入 `sync_batches`，便于对账。

### 8.3 下行与版本

```text
GET /api/v1/edge/manifest?since={cursor}&app_version=0.9.0
```

返回：

- 新增/下架的流程版本（含 `content_hash`、`requires_json`）；
- 工站绑定与配置；
- 固件目录（只含元数据，不含二进制）；
- 用户与角色变更；
- 需要撤销的本地缓存项。

边缘按 hash 校验后落缓存，记录已应用游标。固件二进制和 NC 文件按需通过预签名 URL 下载。

**流程发布制**：边缘不能直接改中心流程。现场需要修改时：

1. 边缘生成草稿（本地，不参与执行）；
2. 提交到 Hub，成为新的 `flow_version`（draft）；
3. 工程师在 Hub 审核、发布；
4. 各工站按 manifest 拉取。

如果现场必须「改完立刻跑」，允许本地草稿直接执行，但运行包要标记 `flow_source: local_draft` 和 `content_hash`，中心据此识别未发布版本。这是一致性与灵活性之间的折中，需明确开关和审计。

### 8.4 断网、幂等与时钟

**断网：**

- 测试执行零依赖网络；
- outbox 持续堆积，按指数退避重试（1s → 5min 上限）；
- 超过阈值（如 50 万条或 30 天）在 UI 告警；
- 网络恢复后按 `seq` 顺序批量补传，支持断点续传。

**幂等：**

- 所有事件以 `(station_id, natural_key)` 去重；
- Hub 层再做一次唯一约束兜底；
- 重复批次直接返回已确认结果，不重复写库。

**时钟：**

- 业务时间用设备时间（UTC）；
- Hub 记录 `received_at` 与心跳估算的偏差；
- 跨设备报表以 `received_at` 或运行结束时间排序，并标注偏差；
- 设备启动时做 NTP 校时，偏差过大时在 UI 提示。

### 8.5 删除与更正

已上报的事实不允许原地修改，统一用墓碑事件：

| 操作 | 事件 | 中心行为 |
| --- | --- | --- |
| 报告移入回收站 | `report.deleted` | 置 `deleted_at`，不物理删除 |
| 报告恢复 | `report.restored` | 清空 `deleted_at` |
| 报告彻底删除 | `report.purged` | 标记 `purged_at`，对象按保留策略延迟清理 |
| 运行结果更正 | 不允许 | 通过「复测」产生新运行，旧运行保留 |

中心侧的物理清理由保留策略统一执行，边缘不主动发删除指令。

---

## 9. 安全设计

| 项 | 方案 |
| --- | --- |
| 传输 | 全程 TLS；厂内也建议启用，避免内网嗅探 |
| 设备认证 | 每台设备独立 token 或 mTLS 证书；Hub 校验 `device_id` 与站点绑定 |
| 权限 | 设备只能写自己的 `station_id` 数据；跨站查询走用户权限 |
| 凭据 | MES 凭据只存中心；串口/MQTT 密码只存边缘安全存储，不进事件 |
| 审计 | Hub 记录设备接入、配置发布、报告删除、用户变更 |
| 数据分级 | SN/操作员姓名按内部数据管理；报告制品加密存储（对象存储 SSE） |
| 备份 | Hub：PostgreSQL 每日全量 + WAL 归档；MinIO 版本化 + 异地副本 |
| 边缘备份 | 保留现有 zip 备份；额外保证 outbox 未确认数据不被清理 |

---

## 10. 分阶段落地路线

| 阶段 | 内容 | 产出 | 验收标准 |
| --- | --- | --- | --- |
| **0. 定规矩**（约 1 周） | 事件目录、自然键、ID/时间规则、数据归属表、`schema_migrations` | 本文档 + 事件清单 | 每类数据能回答「谁是权威、怎么去重」 |
| **1. 边缘可剥离**（2–3 周） | 裸 SQL 收进 repository；新增 `device_profile` + `outbox`；报告制品出库；ID 改 UUIDv7 | 行为不变的边缘库 | 断网 72h 后恢复，0 丢失；重复上报不产生重复行 |
| **2. Hub MVP**（3–4 周） | `hub-api` + PostgreSQL + MinIO；运行包上行、流程/配置下行、设备鉴权、批次幂等 | 可用的 LAN Hub | 一台机器发布流程，另一台拉取并跑通；拔网线不影响测试 |
| **3. 中心读模型**（3–4 周） | 报表/看板、SN 谱系、失败 Pareto、MES 改中心代传 | 中心查询与投递 | 报告从边缘到 MES 只经中心一条链路 |
| **4. 规模与多厂**（按需） | 分区/归档、两级 uplink、SSO、审计集中 | 多厂架构 | 厂内断外网，云上仍能看历史 |

关键点：**阶段 1 不改变任何硬件行为和 UI**，只是把写路径收口。这是风险最低、收益最大的一步。

阶段 1 的具体拆法：

1. 定义 repository 接口：`RunRepository`、`ReportRepository`、`ScriptRepository`、`FlashRepository`、`AgingRepository`、`SettingsRepository`、`AuditRepository`；
2. 把 `app.py` / `executor.py` / `control_flow.py` 中的裸 SQL 逐个搬进实现；
3. 在报告落库、烧录记录、老化汇总、审计写入处加 outbox；
4. 新增同步器骨架（只写日志、不联网），验证 outbox 不丢、不重；
5. 最后再接入 Hub。

---

## 11. 需要决策的问题

| # | 问题 | 推荐默认值 | 影响 |
| --- | --- | --- | --- |
| 1 | 中心部署在哪 | 厂内 LAN Hub（Docker Compose 一台机器），预留云 uplink | 决定阶段 2 的交付形态 |
| 2 | 中心数据库 | PostgreSQL 16 + MinIO | 不建议中心用 SQLite |
| 3 | 流程编辑权 | 中心发布制，边缘只读；本地草稿需提交审核 | 决定流程编辑器改造范围 |
| 4 | MES 投递位置 | 统一由 Hub 代传，边缘保留离线兜底开关 | 影响凭据管理与网络规划 |
| 5 | 老化原始轮次 | 中心只收失败轮全量 + 每日聚合，原始留边缘 90 天 | 影响中心存储量 |
| 6 | 报告保留年限 | 索引永久、制品 3 年、明细 13 个月 | 影响合规与存储成本 |
| 7 | 是否多厂 | 先单厂，协议按多厂设计 | 影响 Hub 的 uplink 设计 |

---

## 12. 附录：现有表去向映射

| 现有表 | 边缘 | 中心 | 同步策略 |
| --- | --- | --- | --- |
| `products` | 保留（本地先扫码后测试） | `products`（主数据）+ `sn_registry`（SN 谱系）两张都在 | 随运行包 / 扫码事件上行；主数据**双向同步**（终端可改，冲突 409 入 `sync_conflicts`） |
| `scripts` | 保留（可编辑，带 `uid` / `hub_revision` / `sync_state` / `content_hash`） | `flows` + `flow_versions` + `flow_drafts` | **双向**：终端可改并 `master/push`，Hub 控制台草稿 → 发布版本化下发（`changes` 日志） |
| `protocol_configs` | 保留（含本机绑定） | 拆为协议语义模板 + 工站绑定 | 语义下发，绑定不上行 |
| `settings` | 拆分：`device.yaml` + 本地运维 + 中心配置缓存 | 只存中心级配置 | 按类别处理 |
| `users` | 保留（离线登录缓存） | 中心账号 + 角色 | 中心下发，本地缓存 |
| `test_runs` | 保留 | `test_runs` | 运行包上行 |
| `test_items` | 保留 | `test_items` | 随运行包上行 |
| `control_events` | 保留 | `control_events`（失败/异常优先） | 随运行包上行，可裁剪 |
| `reports` | 保留（含制品路径） | `reports` + `report_deliveries` | 索引上行，制品进对象存储 |
| `mes_upload_logs` | 保留（本地尝试记录） | `report_delivery_attempts` | 中心统一投递后以中心为准 |
| `flash_records` | 保留 | `flash_records` | 独立事件或随运行包 |
| `flash_jobs` | 保留（任务级 `options_json` 留边缘） | `flash_jobs`（Hub 同名表） | 状态快照上行（`/api/v1/ingest/flash` 的 `job`），完成仍写 `flash_records`（`item_path=flash-job:<id>`） |
| `flash_auto_numbers` | 保留 | 不需要 | 本地计数器，建议改为单行计数 |
| `aging_jobs` | 保留 | `aging_jobs` | 任务结束上行 |
| `aging_channels` | 保留 | `aging_channels` | 任务结束/周期上行 |
| `aging_cycles` | 保留 | `aging_cycles`（失败全量 + 聚合） | 批量上行 |
| `audit_logs` | 保留 | `audit_logs` | 批量上行 |
| `mes_products` / `mes_stations` | 保留（主数据缓存） | 可由 Hub 或 MES 统一维护 | 中心下发或 MES 同步 |
| `backups`（文件） | 保留 | 不需要 | 边缘运维数据 |
| `scan_events` | 保留 | `scan_events` | 批量上行（`scan.batch`，按 id 游标） |
| `probe_addresses` | 保留（无线探针地址台账，工位语义） | 暂不上行 | — |
| `repair_records` | —（Hub 下发只读） | `repair_records` + `repair_codes` | 控制台登记，随主数据下发 |
| `device_profile` | 保留（一台一条） | 握手登记到设备表 | 接入 / 握手时上报 |
| `sync_outbox` / `sync_state` / `sync_errors` / `sync_conflicts` | 保留 | 不需要 | 同步基础设施与冲突处理页 |
| `sync_firmware` / `sync_waiting` | 保留 | 不需要 | 固件下载重试队列与「流程等固件」等待队列 |
| `update_packages`（Hub/云端） | — | 更新包仓库表 | 在线更新分发（不涉及边缘表） |

---

## 附：为什么不在局域网共享 SQLite

| 方案 | 结果 |
| --- | --- |
| 多台工位挂载同一个 `.db` 文件 | WAL 锁在网络文件系统上不可靠，可能损坏；并发写频繁 `SQLITE_BUSY` |
| 一台电脑跑服务、其他工位远程访问其数据库端口 | SQLite 没有网络协议和鉴权，等于把文件系统暴露出去 |
| 定期把各工位的 `.db` 拷到中心再合并 | 无全局 ID、无冲突解决、无法增量，且合并脚本会越来越复杂 |

**正确做法**：中心跑 Hub 服务，工位通过 HTTP 提交事实；需要查数据时查 Hub，而不是连边缘的库。
