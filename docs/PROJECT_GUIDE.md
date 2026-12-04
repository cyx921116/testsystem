# Pilot 生产测试系统详细开发说明

## 1. 系统定位

本项目是一个单工位生产测试工作站，核心目标是把“产品 SN、测试脚本、实际测试过程、测试报告、MES 上传记录”串成一条可追溯链路。

主要能力：

1. 产品必须先扫描 SN，后端也会强制检查，不能仅靠前端绕过。
2. SN 与产品型号、脚本版本、工位、操作员和测试运行绑定。
3. 测试脚本采用低代码 JSON，后端编译校验后执行，不运行任意 Python 代码。
4. 每个测试项独立记录实测值、期望、断言明细、重试次数、耗时和 PASS/FAIL。
5. 一个 SN 最多生成一份报告，由数据库唯一约束保证，而不是只依赖页面判断。
6. 报告可查询、打印、下载，并通过可配置 HTTP 报文上传 MES。
7. 串口、CAN、TCP、Modbus、BLE、WiFi、MQTT、J-Link、Carvera/Makera 使用统一协议接口。
8. 默认内置产品仿真器，无硬件也能验证完整业务流程。
9. v2 控制流支持条件、并行、循环和可复用子流程，复杂画布使用 Vue Flow。

当前版本适合隔离产线内网中的单进程、单工位部署，已提供登录、管理员/操作工后端权限、账号管理和会话失效控制。它仍不是包含电子签名、审计审批和多工位调度的大型 MES，而是一个可继续扩展的生产测试执行系统。

## 2. 总体架构

```text
┌─────────────────────────────────────────────────────────────┐
│ 浏览器：Vue 3 单页应用 + Vue Flow 图形画布                  │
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

SQLite 随 Python 自带，无需额外数据库服务，适合单工位工作站。项目启用了：

- 外键约束：防止报告引用不存在的 SN 或运行记录。
- WAL（Write-Ahead Logging）：改善读取与写入并发。
- `busy_timeout`：减少短时间锁竞争直接失败。
- 唯一索引：从数据库层保证 SN 报告唯一和单工位活动运行唯一。
- 显式事务：扫码、创建运行、生成报告等关键操作要么全部成功，要么全部回滚。
- 显式关闭连接：避免 Windows 上 SQLite 文件被后台连接长期占用。

如果以后需要多工位集中管理、网页远程访问、多用户权限或高并发查询，建议把数据访问层迁移到 PostgreSQL，并把执行器留在各工位边缘服务中。

### 2.2 前端架构（Vue 3 单页应用）

全部页面（登录、生产测试、流程编排、通讯配置、手动控制、固件烧录、MES、报告中心、账号权限）统一为 Vue 3 + TypeScript 单页应用，源码位于 `src/testsystem/frontend/src/`。hash 路由（`router.ts`）驱动页面切换，侧边栏导航按角色和功能授权过滤。图形流程画布使用 Vue Flow，支持条件、并行、循环和子流程。

视觉采用曜石灰 + 琥珀金深色设计系统（`styles/main.css`，v3）：中性曜石灰底色叠加琥珀金/暖橙/冰青三束环境光与暖灰细网格纹理，毛玻璃卡片、金色渐变主按钮、发光状态灯与滚动入场动效；全部颜色由 `:root` CSS 令牌驱动，页面内通过 `var()`/`color-mix()` 引用，换肤只需改令牌一处；页面卡片遵循统一的栅格布局（指标卡带 + 主内容双栏 + 窄屏单栏堆叠）。

Node.js 只负责开发构建，Vite 产物输出到 `src/testsystem/static/`（`index.html` 与 `assets/`）由 FastAPI 托管，产线运行仍只需要 Python 和浏览器。构建后的 JS/CSS 随 wheel 发布，不依赖外部 CDN。详见 [控制流与图形编辑器开发说明](CONTROL_FLOW.md)。

## 3. 目录和文件职责

```text
Testsystem/
├── .gitattributes             Git 跨平台换行和二进制文件规则
├── .gitignore                 排除数据库、密钥、虚拟环境和缓存
├── .python-version            指定 Python 3.12
├── pyproject.toml             Python 项目元数据、依赖和启动命令
├── uv.lock                    Python 依赖锁文件
├── package.json               Vue 3、Vue Flow、Vite 和构建命令
├── package-lock.json          npm 依赖锁文件
├── tsconfig.json              TypeScript 严格检查配置
├── vite.config.ts             前端构建配置（输出到 FastAPI 静态目录）
├── README.md                  快速启动和常用配置
├── docs/
│   ├── USER_MANUAL.md         用户使用手册（按页面的日常操作说明）
│   ├── BEGINNER_GUIDE.md      新手开发指南（基础 Python、无前端经验的动手改造教程）
│   ├── PROJECT_GUIDE.md       本详细开发说明
│   ├── CONTROL_FLOW.md        v2 控制流、执行语义和前端画布构建
│   ├── FIRMWARE_FLASH.md      固件烧录框架、固件仓与后端接入路线
│   └── GIT_GITHUB.md          Git、GitHub 登录与上传指南
└── src/
    ├── main.py                兼容直接运行该脚本时调用系统入口
    └── testsystem/
        ├── __init__.py        `uv run testsystem` 的主入口
        ├── app.py             FastAPI 应用、API、权限中间件、静态页面
        ├── auth.py            用户、密码哈希、签名会话和角色 API
        ├── data_codec.py      十进制数值与协议二进制编解码
        ├── compiler.py        v1 校验和 v2 编译入口
        ├── control_compiler.py 条件、并行、循环、子流程的递归校验
        ├── database.py        SQLite 表结构、迁移、默认配置、连接和事务
        ├── executor.py        运行生命周期、v1 执行、报告定稿
        ├── control_flow.py    v2 递归执行、并行、循环和控制事件
        ├── flasher.py         固件烧录框架：固件仓、烧录后端与记录
        ├── mes.py             MES 报文构造、HTTP 上传、上传日志
        ├── mes_master.py      MES 主数据同步（产品/工站）与本地维护
        ├── protocols.py       各通讯协议适配器
        ├── protocol_definitions.py 协议字段元数据和默认连接参数
        ├── utils.py           时间、ID、JSON、模板变量工具
        ├── frontend/          Vue 3 单页应用源码
        │   ├── index.html     Vite 入口页
        │   └── src/
        │       ├── main.ts        应用入口
        │       ├── App.vue        工作台骨架（侧边栏 + 顶栏）
        │       ├── router.ts      hash 路由与主导航定义
        │       ├── styles/        全局设计系统（曜石灰 + 琥珀金，令牌驱动）
        │       ├── lib/           API 封装、类型、格式化与常量
        │       ├── stores/        会话、数据缓存、弹窗与 Toast 状态
        │       ├── pages/         九个页面（生产/编排/通讯/手动/固件/MES/报告/账号/登录）
        │       ├── flow/          图形流程画布（Vue Flow）与步骤列表编辑器
        │       └── components/    弹窗、状态徽标、图标等共享组件
        └── static/
            ├── index.html     构建产物入口
            └── assets/        构建产物 JS/CSS（随 wheel 发布）
```

运行时还会出现 `data/testsystem.db`，它是本地产线数据，不属于源码，已被 `.gitignore` 排除。

## 4. 启动入口和初始化顺序

### 4.1 `src/testsystem/__init__.py`

`main()` 是项目的命令行入口：

1. 延迟导入 `uvicorn`，避免仅引用包时加载服务器。
2. 导入 `app.py` 中的 FastAPI `app`。
3. 从环境变量读取监听地址和端口。
4. 调用 `uvicorn.run()` 启动 HTTP 服务。

可用环境变量：

| 环境变量 | 默认值 | 用途 |
| --- | --- | --- |
| `TESTSYSTEM_HOST` | `127.0.0.1` | HTTP 监听地址；改成 `0.0.0.0` 才允许其他机器访问 |
| `TESTSYSTEM_PORT` | `8000` | HTTP 端口 |
| `TESTSYSTEM_DATA_DIR` | 当前目录下的 `data` | SQLite 数据目录 |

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
3. 开始接收 API 请求。

关闭：

1. `executor.shutdown()` 停止接收新任务并等待已提交任务结束。
2. 服务退出。

不要在生产环境随意强制结束 Python 进程。如果必须停止，应先停止新产品扫码，再等待当前产品测试结束。

## 5. 项目依赖和构建配置

### 5.1 `pyproject.toml`

基础依赖：

- `fastapi`：HTTP API、请求参数校验、静态文件和文档。
- `uvicorn`：ASGI HTTP 服务器。

开发依赖：

- `httpx`：API 测试客户端所需。
- `pytest`：为后续自动化测试预留。

硬件可选依赖：

| 包 | 对应能力 |
| --- | --- |
| `pyserial` | 串口 |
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

构建生成源码包和 wheel。前端构建产物（`static/index.html` 与 `static/assets/`）也属于 Python wheel 内容，否则安装包会只有 API 没有页面。

修改 Vue/TypeScript 源码后，先执行 `npm ci` 和 `npm run build`。该命令先进行 vue-tsc 严格类型检查，再由 Vite 生成 `static/index.html` 与 `static/assets/` 下的 JS/CSS。`package-lock.json` 保证 npm 依赖可复现，`node_modules/` 不提交。正常运行和安装 wheel 不需要 Node.js。

### 5.4 PyInstaller 单文件打包（产线免安装部署）

产线工控机通常不装 Python，发布时用 PyInstaller 把解释器、全部依赖（含 hardware 可选依赖）与前端构建产物打进一个 exe：

```bash
uv pip install pyinstaller   # 首次打包前安装（不写入项目依赖）
uv run pyinstaller --onefile --name testsystem \
  --add-data "src/testsystem/static;testsystem/static" \
  --paths src src/main.py
```

（上面是 Git Bash 写法；CMD/PowerShell 中把行续符 `\` 换成反引号或写为一行。）输出为 `dist/testsystem.exe`（约 19 MB，`dist/` 已被 .gitignore 排除）。要点：

- `--add-data` 把前端产物释放到解压根目录的 `testsystem/static`；`app.py` 通过 `sys.frozen` / `sys._MEIPASS` 分支在打包运行时定位该目录，源码运行时仍用包内 `static/`；
- 协议与烧录驱动（pyserial、python-can、pymodbus、bleak、paho-mqtt、pylink-square）虽在函数内延迟 import，PyInstaller 静态分析会一并收进 exe，目标机器无需再装任何 Python 包；
- 数据目录为 exe 启动目录下的 `data/`（可用 `TESTSYSTEM_DATA_DIR` 覆盖），监听地址/端口用 `TESTSYSTEM_HOST` / `TESTSYSTEM_PORT`；
- 硬件厂商驱动不属于 Python 包，不在 exe 内：CAN 适配器驱动、SEGGER J-Link Software 需在工控机上另行安装；
- 打包前先执行 `npm run build` 刷新前端产物，否则 exe 内是旧页面。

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
| `station_code` | 绑定的工站编号，引用 `mes_stations.code`；空串表示不限工站，绑定了工站的流程同产品同工站只能有一个启用版本 |
| `version` | 每次保存自动加 1 |
| `enabled` | 1 可用，0 停用 |
| `definition_json` | 编译规范化后的完整 JSON |
| `created_at` / `updated_at` | 创建和最后修改时间 |

脚本更新不是原地覆盖历史运行。`test_runs` 会额外保存启动时的 `script_snapshot_json`，所以脚本继续编辑不会改变旧报告。

### 6.3 `protocol_configs`：通讯配置表

每个协议一行：

- `name`：`serial`、`can`、`tcp` 等协议名，主键。
- `config_json`：该协议的全部连接参数。
- `updated_at`：最后保存时间。

这种设计便于增加驱动特定参数，不需要每加一个串口字段就修改数据库。

### 6.4 `settings`：工位与 MES 配置表

采用 `key + value_json`：

- `station_id`：终端默认工站，默认 `STATION-01`。生产执行台选中的测试工站即本次执行工站（扫码/开始经 `station` 参数传入），该配置作为执行台的默认选中项与“不限工站”流程的回退执行工站。
- `operator`：默认操作员。
- `sn_pattern`：SN 正则表达式。
- `auto_upload`：报告生成后是否自动上传 MES。
- `max_retests`：工位级失败复测次数上限，默认 3；0 表示失败后禁止复测。流程定义中的 `max_retests` 字段可针对单个流程覆盖该值（留空则跟随工位策略）。复测计次按 SN 跨全部测试流程累计；已合格的 SN 始终禁止重复测试。
- `mes`：MES 地址、方法、请求头、报文映射等完整 JSON，另含 `master_data` 主数据段（模式、产品/工站查询地址、列表路径、字段映射，见 `DEFAULT_MES_CONFIG`）。
- `auth_secret`：仅用于签名登录 Cookie 的本地随机密钥，不通过工位设置 API 返回。每次服务启动都会轮换该密钥，重启后所有已签发的登录 Cookie 失效，需重新登录。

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
- `status`：`PENDING`、`RUNNING`、`PASS`、`FAIL`，默认 `PENDING`。
- `expected`、`actual`：期望和实测值的文本形式。
- `message`：通过、失败、重试或未执行原因。
- `attempts`：实际执行次数，包含第一次，不只是额外重试次数。
- `details_json`：所有已执行断言的结构化明细。
- `prints_json`：「打印变量」动作的输出列表 `[{label, value, attempt}]`（老库启动时自动补列，默认 `[]`）。
- `started_at`、`finished_at`、`duration_ms`：步骤时间和耗时（调试运行的耗时从暂停结束、真正开始执行算起）。

前序步骤设置为 `stop` 且失败时，后续步骤会记录为 FAIL，消息为“前序测试失败，本项未执行”，从而保证报告中每项都明确是 PASS 或 FAIL。

v2 另外增加 `node_id`、`path` 和 `iteration`。`item_id` 表示一次实际执行的唯一路径，`node_id` 表示脚本中的逻辑节点；循环项通过路径中的迭代序号避免覆盖。v2 只记录实际到达的执行项，未选分支和未发生的迭代不创建记录。

### 6.7 `reports`：一对一正式报告

最重要的约束：

```sql
sn TEXT NOT NULL UNIQUE
run_id TEXT NOT NULL UNIQUE
report_no TEXT NOT NULL UNIQUE
```

分别保证：

- 一次运行只能生成一份报告；一个 SN 可以保留多份报告（每次测试含每次失败复测各一份，失败数据永不清除，旧库启动时自动迁移去掉 `sn` 唯一约束）。
- 报告编号不能重复，可作为 MES 幂等键。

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
- `backend`：烧录后端（simulator、jlink、external_tool）。
- `ok` / `message` / `duration_ms` / `details_json` / `finished_at`：结果、信息、耗时、结构化明细与完成时间。

运行详情 `/api/test-runs/{id}` 和正式报告 JSON 都会携带这些记录。

### 6.11 表关系

```text
products 1 ──────── N test_runs
scripts  1 ──────── N test_runs
mes_products 1 ──── 0..N scripts（product_model 引用，非外键）
mes_stations 1 ──── 0..N scripts（station_code 引用，空串表示未绑定）
test_runs 1 ─────── N test_items
test_runs 1 ─────── N control_events
test_runs 1 ─────── N flash_records
test_runs 1 ─────── 0..1 reports
products 1 ─────── 0..1 reports
reports  1 ─────── N mes_upload_logs
```

同一 SN 可能有“异常中断但未生成报告”的历史运行；一旦正式报告生成，就不能再开始新的运行。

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

### `resolve_value(value, context)`

断言/条件专用的取值入口：字符串不含 `${` 且整体是裸变量路径（如 `voltage`、`flash_result.ok`）时，先在上下文中按 `resolve_path()` 解析；解析不到或含模板时回退 `render_template()`。因此断言里变量名可以省略 `${}`，字面量（`PASS`、`1.0.0`、中文文本）不受影响。

## 7.2 `compiler.py`：低代码脚本编译器

### 常量集合

- `SUPPORTED_PROTOCOLS`：后端允许执行的协议名。
- `ACTION_TYPES`：允许的动作类型（`request`、`send`、`receive`、`execute`、`set`、`assert`、`sleep`、`flash`、`print`）。
- `ASSERT_OPERATORS`：允许的断言操作符。
- `ID_PATTERN`：步骤 ID 规则，字母开头，最长 40 位。
- `VARIABLE_PATTERN`：变量名规则。
- `DEFAULT_SCRIPT`：首次启动创建的仿真演示流程。

默认流程包含 SN 绑定核验、固件版本、电源电压、产品功能自检四个测试项。

### `ScriptValidationError`

保存一组人类可读错误，而不是遇到第一个错误就停止。API 可以把所有问题一次返回给前端编辑器。

### `_number(value, label, errors, minimum, maximum)`

内部工具，检查数字范围并拒绝布尔值。用于超时、重试、接收长度等字段。

### `_validate_action(action, path, errors)`

根据动作类型检查必填字段、编码、变量名、参数对象、正则表达式和区间格式。`path` 类似：

```text
steps[2].actions[1].expected
```

工程师可以根据路径快速定位 JSON 中的问题。

### `compile_script(source)`

脚本唯一入口，主要步骤：

1. 深拷贝输入，避免校验过程修改调用者对象。
2. 检查 `schema_version`、名称、产品型号和变量对象。
3. 检查至少一个测试项，最多 100 项。
4. 逐项检查 ID 唯一性、协议、超时、重试和失败策略。
5. 每项至少一个动作，最多 50 个动作。
6. 调用 `_validate_action()` 检查全部动作。
7. 有任何错误则抛出 `ScriptValidationError`。
8. 补齐默认值并返回规范化脚本。

这里不使用 `eval()` 或 `exec()`，因此测试工程师编写的是受控数据流，而不是可直接访问服务器文件和系统的 Python 程序。

## 7.3 `database.py`：数据库访问层

### `Database.__init__(path=None)`

- 显式传入路径时使用该路径。
- 否则读取 `TESTSYSTEM_DATA_DIR`。
- 默认数据库为当前工作目录下 `data/testsystem.db`。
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

描述九种协议的名称、说明和配置字段。前端不是把每种协议表单写死，而是读取这些元数据动态生成页面。

### `DEFAULT_PROTOCOL_CONFIGS`

从字段默认值生成首次启动的配置 JSON，写入 `protocol_configs`。

增加协议字段时，通常只需要修改这里和对应适配器，前端表单会自动出现新字段。

## 7.5 `protocols.py`：统一通讯适配层

### 通用辅助函数

`_as_int(value)`：同时接受数字和字符串，支持 `0x701` 这类十六进制输入。

`BaseProtocol.encode_data()` / `decode_data()` 调用 `data_codec.py`：

- `text`：按字符编码转换文本指令。
- `decimal`：用 `struct` 按 uint/int/float 类型和大小端转换十进制数值，支持多个值、偏移、长度和缩放。
- `json`：JSON 序列化或解析。
- `hex`：保留给旧动作和响应诊断使用，低代码新建动作不再提供 HEX 输入。

旧 `_encode()` / `_decode()` 以及动作中的 `encoding` 字段仅用于兼容既有脚本。新动作不带 `encoding` 时，执行器把 `None` 传给协议适配器，由该协议的 `send_*`、`receive_*` 配置决定实际格式。

### `ProtocolError`

协议层统一异常。执行器捕获后把它转成测试项失败原因，前端“测试连接”则显示具体连接错误。

### `BaseProtocol`

定义所有协议统一接口：

| 方法 | 作用 |
| --- | --- |
| `connect()` | 建立连接 |
| `close()` | 释放连接 |
| `send(data, encoding)` | 只发送 |
| `receive(timeout_ms, size)` | 只接收 |
| `request(data, encoding, timeout_ms)` | 默认组合 send + receive |
| `execute(operation, params)` | 寄存器、内存等协议特定操作 |
| `test_connection()` | 页面连接测试 |

执行器只依赖这个接口，不需要知道底层是串口还是网络。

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
- `receive()`：按动作指定超时读取至多给定字节数（累计够或超时即返回）。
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
- `send()`：构造仲裁 ID、扩展帧、CAN FD 和数据字节。
- `receive()`：在总超时内循环读取；配置 `response_id` 时过滤其他帧。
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

- `connect()`：按 `transport` 选择内置仿真（`CarveraDeviceSim`，无依赖）/ USB 串口 / WiFi TCP（默认 2222 端口，设备经 UDP 3333 广播地址）。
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
| `play` 不应答的情形 | 未回零、处于 HALT 状态（此时所有加工指令都被忽略） | 超时信息里附带原因 |
| 文件传输 | `download`/`upload` 后设备不发 0xB0：先 0xB1（MD5）↔ 0xB2（摘要）握手，数据帧序号从 1 开始，下载帧长由设备决定（串口 128 / WiFi 8192）；传输出错后设备盲等 1 秒 | 按该握手实现；上位机出错时发 0xB5 取消帧并等待 1 秒再放下一条指令 |
| UDP 发现广播 | 4 个字段（名称,IP,TCP端口,busy），没有运行状态 | 4/5 字段都接受 |
| WiFi TCP | 客户端 10 秒无通讯即被设备断开 | 空闲超过 8 秒后的下一次发送先重连；发送失败重连一次 |
| `set_aux_mode` 的 extout | 规约写成 M331，但固件里 M331 是自动集尘、自动外部输出是 `M331.3` | 发 `M331.3`/`M332.3` |

固件 1.0.9 **没有实现**的规约指令（设备会回 `ok` 但不执行，或直接报不支持）：`sn-get`、`sys-time`、0xB7 加工文件查询
（`playing_file`）、蜂鸣器 M861/M862（`beep_on/off`）、延时录像 M951/M952（`timelapse_on/off`）、自动吹气/清台面/
静电清除 M331.1/.2/.4（`set_aux_mode` 的 blow/bed_clean/esd）。这些功能需要更新固件；用 1.0.9 做产测时不要把它们
写成会通过的断言。

固件侧还要注意：**不要发不带来源的 `config-get <key>`**——它要加载整份配置缓存，在没有 SD 卡的板子上会让固件挂死，
10 秒后被看门狗复位重启（联机实测）。驱动只发带 `sd` 的形式，手写 `raw` 指令时也要避免。没有 SD 卡时每次 `ls`
要等约 1.5 秒才回报目录错误；`reset` 之后数秒内设备不应答。

内置仿真器（`CarveraDeviceSim`）的应答按上表的固件行为建模，仿真跑通的流程不会依赖规约里固件没实现的行为。

`execute()` 支持操作（覆盖规约 2.3~2.7 全部指令）：

| operation | 参数 | 作用 |
| --- | --- | --- |
| `status` / `diagnose` | 无 | 状态/诊断查询，返回结构化字典 |
| `version` / `sn` / `ftype` | 无 | 版本 / 出厂 SN（固件 1.0.9 不支持）/ 文件类型支持 |
| `model_info` / `sys_time_info` | 无 | 机型与运行时间（结构化字典；`sys-time` 固件 1.0.9 不支持） |
| `play` / `suspend` / `resume` / `abort` | `path`（play；`local_path` 可选，先上传本地文件到设备再加工） | 加工控制，返回固件原文（如 `Playing …`） |
| `estop` / `hold` / `resume_hold` | 无 | 急停 / Hold / 解除 Hold（`!` `~` 固件不应答，驱动用状态查询确认后返回 `ok`） |
| `unlock` / `reset` / `home` | 无 | 解除锁定（$X，仅 HALT 状态有应答）/ 重启 MCU / 归零（$H） |
| `jog` | `axis`、`distance` | 点动轴（G91G0） |
| `set_work_position` | `axis`、`value` | 设置轴工作坐标（G10L20P0） |
| `set_work_origin` | `x`、`y` | 设置工作原点（G10L2P0） |
| `probe_work_origin` | `probe_height`、`tool_diameter` | XYZ 探测工作原点（M495.3） |
| `goto` | `target`（clearance/work_origin/anchor1/anchor2/path_origin）、`x`,`y` | Goto 定位（M496.1~.5） |
| `change_tool` / `drop_tool` / `calibrate_tool` / `set_tool_number` | `tool`（change/set） | 换刀（M6Tn）/ 卸刀 / 校准刀长（M491）/ 指定刀号（M493.2） |
| `laser_enter` / `laser_exit` / `laser_test_enter` / `laser_test_exit` | 无 | 激光模式与测试模式（M321~M324） |
| `set_laser_power` | `percent`（10~100） | 激光输出比率（M325） |
| `probe_pair` / `probe_laser_on` | 无 | 无线探针配对 / 探针激光输出（M471/M472） |
| `set_feed_override` / `set_spindle_override` | `percent`（50~200） | 进给/转速倍率（M220/M223） |
| `set_aux_mode` | `feature`（vacuum/extout/blow/bed_clean/esd）、`enabled` | 自动功能开关（M331/M332 系列；extout 发 M331.3，blow/bed_clean/esd 固件 1.0.9 未实现） |
| `spindle_on` / `spindle_off` | `rpm`（0~15000，spindle_on） | 主轴开关（M3/M5，激光模式下 M3 为激光输出） |
| `spindle_fan_on` / `spindle_fan_off` | `percent`（20~100） | 主轴风扇（M811/M812） |
| `vacuum_on` / `vacuum_off` | `percent`（0~100） | 内置集尘/电源风扇（M801/M802） |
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
| `playing_file` | 无 | 当前加工文件路径与 MD5（0xB7，固件 1.0.9 未实现） |
| `download_file` / `upload_file` | `path`、`local_path` | 文件传输（0xB1~0xB6，MD5 握手、序号从 1 起，出错发取消帧） |
| `discover` | `timeout_ms` 可选 | 监听 UDP 3333 广播发现设备 |
| `raw` | `command` | 透传任意文本指令 |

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
| `regex` | Python 正则搜索 |
| `gt` / `gte` / `lt` / `lte` | 转浮点数后比较大小 |
| `between` | `下限 <= 实际值 <= 上限`，闭区间 |
| `truthy` | 真值判断 |
| `exists` | 不是 `None` 且不是空字符串 |

数字转换失败、区间长度错误或数据类型不支持时，由上层转成明确测试失败，而不是让服务进程退出。

### `TestExecutor.__init__()`

保存数据库实例，并创建单工作线程的 `ThreadPoolExecutor`。单线程意味着同一个服务实例一次只执行一个产品，避免硬件并发访问。同时初始化调试会话表 `debug_sessions`（run_id → `_DebugSession`）、已结束调试运行的最终状态缓存 `debug_history`（最多保留 `DEBUG_HISTORY_LIMIT`=32 个运行）与保护锁。

### `DebugAborted` / `_DebugSession`

单步调试支持（仅 v1 步骤式流程）：`_DebugSession` 保存断点集合、单步/继续模式、命令事件、最近一次变量快照和累计的打印输出 `prints`；起步 `mode=step`（第一个测试项前即暂停）。`DebugAborted` 在调试中止时抛出，按执行异常收尾（调试运行不生成报告）。

变量快照有两个更新点：暂停时写入该测试项**执行前**的变量；每个测试项执行完（无论成败）再刷新为**执行后**的变量，并把该项的打印输出（带测试项名）追加到 `prints`。因此断言失败、运行就此结束时，弹窗里看到的是执行后的值而不是空对象。

### `start_debug(run_id, breakpoints)` / `debug_command(run_id, command)` / `debug_state(run_id)`

- `start_debug()`：提交执行前注册调试会话，保证执行线程起步即见会话。
- `debug_command()`：API 线程下发 `continue`（到下一断点）/`step`（下一测试项）/`stop`（中止）；仅暂停中受理。
- `debug_state()`：运行详情附带暂停位置、模式、断点、变量快照与打印输出 `prints`，以及 `finished`。运行进行中取活动会话；运行结束后由 `_remember_debug()` 把最终状态存入 `debug_history`（`finished=True`、`paused=False`），所以调试结束后仍可查看，而调试命令不再受理（409）。非调试运行返回 `None`。

### `_debug_checkpoint(session, run_id, step, context)`

每个测试项执行前的检查点：单步模式或命中断点时置暂停状态、保存变量快照、更新 `current_item`，阻塞等待调试命令；`stop` 抛 `DebugAborted`，`step`/`continue` 切换模式后继续执行。测试项的计时（`started_at`/`duration_ms`）从暂停结束、真正开始执行算起，不包含暂停等待的时间。

### `submit(run_id)`

把已写入数据库的运行提交到后台线程。HTTP 请求可以立即返回运行 ID，前端随后轮询状态。

### `shutdown()`

先把所有暂停中的调试会话按中止唤醒，再停止线程池接收新任务，取消尚未开始的任务，并等待正在执行的测试结束，避免退出时数据库连接和硬件线程交叉关闭。

### `_protocol(name, cache, context)`

- 第一次使用某协议时，从数据库读取配置并调用 `create_protocol()`。
- 在一次运行内缓存协议实例，多个步骤可以复用连接。
- 如果是仿真器，更新当前 SN 等上下文。
- 运行结束后统一关闭缓存中的所有协议。

### `_execute_actions(step, context, protocols, flashers, on_progress, item_path, prints, attempt)`

按数组顺序执行一个步骤中的所有动作：

1. 每个动作前检查步骤耗时是否超过 `timeout_ms`。
2. `sleep`：延时。
3. `set`：模板渲染后写入上下文变量。
4. `print`：打印变量。`value` 按断言同一套规则取值（`${}` 模板 / 裸变量路径，对象整体转 JSON），`label` 为可选显示名（缺省用表达式原文）；结果 `{label, value, attempt}` 追加到调用方传入的 `prints` 列表。动作一执行就写入，所以后面的断言失败时之前打印的内容仍保留。`${}` 里是不存在的变量时明确标注“未定义的变量”；单条文本超过 `PRINT_MAX_CHARS`（4000）截断并注明原长度。不改变任何判定。
5. `flash`：按工位烧录配置创建/复用烧录器，执行固件烧录；进度经 `on_progress` 写入测试项消息，结果（无论成败）写入 `flash_records`，失败抛 `StepFailure` 按步骤失败处理；`save_as` 保存结果供后续断言。
6. 获取该步骤指定的协议。
7. `request`：发送并接收，保存到 `last_response` 和可选变量。
8. `send`：只发送。
9. `receive`：接收并保存变量。
10. `execute`：执行 Modbus/J-Link 等特定操作。
11. `assert`：经 `resolve_value()` 解析实际值与期望值（支持 `${}` 模板和裸变量路径），执行断言并记录明细。

返回最后一个实际值、最后一个期望值和断言数组。断言失败时抛出 `StepFailure`。调用方（v1 的 `_execute_run` 与 v2 的 `ControlFlowRunner._execute_test`）把 `prints` 写入测试项的 `prints_json`，随运行详情和报告返回。

注意：步骤超时是协作式检查。底层驱动也必须设置合理超时；如果厂商驱动自身永久阻塞，Python 无法安全地强杀其内部 C 调用。

### `_run_safely(run_id)`

后台任务最外层保护：

1. 调用 `_execute_run()`。
2. 捕获未预期异常，把未完成项标记为 FAIL，并记录运行异常。
3. 无论成功失败，最终关闭所有协议连接；调试会话移入 `debug_history`（保留最终变量快照与打印输出供弹窗查看）。
4. 调用 `_finalize()` 生成正式报告（调试运行返回空 ID，跳过报告与上传）。
5. 如果开启 `auto_upload`，创建 `MESUploader` 上传；上传失败只记录，不删除报告。

### `_execute_run(run_id, protocols)`

核心状态机：

1. 读取运行和脚本快照。
2. 建立上下文：`sn`、`station`、`operator`、`run_id`、`product_model` 和脚本变量。
3. 按顺序遍历步骤。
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
3. 把仍为 PENDING/RUNNING 的项按 FAIL 处理。
4. 统计总数、通过数和失败数。
5. 只有项目非空且全部 PASS，报告才是 PASS。
6. 调试运行（`debug=1`）到此为止：只更新运行状态与产品最后测试时间，返回空 ID——不生成报告、不进入 MES 上传与复测统计。
7. 创建报告 ID 和 `RPT-日期-随机码` 报告编号。
8. 构造完整标准报告 JSON，包括脚本、工位、操作员、明细和统计。
9. 更新运行状态与产品最后测试时间。
10. 插入 `reports`，利用唯一约束做最后防线。
11. 返回报告 ID，供自动 MES 上传使用。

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

`app.py` 的 `authenticate_request` 中间件对除健康检查和登录以外的 `/api` 请求鉴权。非管理员按“接口 → 功能”映射（`_FEATURE_RULES`）裁决：登录即可的只读基础数据（执行台产品/工站下拉等）放行，功能接口要求用户 features 含任一所需功能，未映射接口仅管理员。工程师/操作工的功能由管理员在账号权限页按账号分配（`PUT /api/auth/users/{username}/features`），未分配时按角色默认功能生效；开始测试时操作员直接取登录用户名，忽略客户端伪造的 operator 字段。

## 7.9 `app.py`：API 和页面入口

### 请求模型

- `ScriptPayload`：接收 `definition` 脚本对象。
- `SNPayload`：接收 `sn` 和 `script_id`，限制 SN 长度。
- `StartPayload`：在 SNPayload 上增加可选 `operator`。
- `ConfigPayload`：通用配置对象。
- `SettingsPayload`：工位、操作员、SN 正则和自动上传开关。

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

### 脚本 API

| 方法 | 路径 | 对应函数与作用 |
| --- | --- | --- |
| GET | `/api/scripts` | `list_scripts()`：列出流程及定义 |
| POST | `/api/scripts` | `create_script()`：编译后创建 v1 |
| POST | `/api/scripts/validate` | `validate_script()`：只校验不保存，返回全部错误 |
| PUT | `/api/scripts/{id}` | `update_script()`：编译后保存，版本自动加 1 |
| DELETE | `/api/scripts/{id}` | `disable_script()`：逻辑停用，不删除历史追溯 |

### 通讯 API

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/api/protocols` | 合并协议元数据、当前配置和驱动可用状态 |
| PUT | `/api/protocols/{name}` | 保存连接 JSON |
| POST | `/api/protocols/{name}/test` | 用提交的配置实际尝试连接，并在 finally 中关闭 |

“测试连接”会访问真实设备，只有用户点击或调用 API 时才执行；普通页面加载不会主动连接硬件。

### 固件烧录 API

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/api/firmware` | 列出固件仓清单（名称、版本、SHA-256 等） |
| POST | `/api/firmware` | 按工作站本地路径把固件复制入仓并登记 |
| POST | `/api/firmware/upload` | 浏览器文件选择上传：请求体为固件原始字节，`name`/`version` 等元信息走查询参数，上限 256 MB |
| POST | `/api/firmware/{name}/verify` | 重新校验固件文件存在且 SHA-256 与登记一致 |
| GET | `/api/flashers` | 烧录后端目录及驱动可用状态 |
| GET | `/api/flasher/config` | 读取当前烧录后端与参数 |
| PUT | `/api/flasher/config` | 保存烧录后端与参数 |
| POST | `/api/flasher/test` | 用提交的配置调用后端 `probe()` 检查可用性 |

以上接口仅管理员可用；操作工通过运行详情间接看到烧录进度与记录。

### 工位与 MES 配置 API

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/api/settings` | 读取工位策略 |
| PUT | `/api/settings` | 校验 SN 正则并保存工位策略 |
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
2. 把 SN 登记到 `products`，记录首次扫码时间。
3. 查询是否已有 PASS 报告（存在即禁止再测）；按该 SN 在 `test_runs` 中已完成（PASS/FAIL）的运行数跨全部流程计次，达到 1 + 生效 `max_retests`（流程定义优先，缺省跟随工位设置）即禁止复测。
4. 查询所选工站是否有活动运行（活动运行按工站隔离，其他工站的运行不影响本站扫码）。
5. 返回 `can_start`、已有报告、活动运行、当前次数 `attempt`/`max_attempts` 和提示消息。

`POST /api/test-runs` → `start_test()`：

1. 再次校验 SN、脚本、工站和操作员；执行工站取执行台选中的测试工站（缺省回退终端工站），脚本绑定的工站与所选工站不一致时返回 409。
2. 在一个 `BEGIN IMMEDIATE` 事务中检查正式报告（合格禁止、复测超限 409）和工位占用。
3. 检查 `products` 是否已有扫码记录，没有则拒绝，防止 API 绕过扫码。
4. 创建 RUNNING 运行和脚本快照。
5. 按脚本创建全部 PENDING 测试项。
6. 提交后台执行器并返回运行 ID。

数据库唯一索引处理极端并发（同一运行重复出报告、报告编号撞号），冲突返回 409。复测运行完成时执行器直接写入一份新报告：旧的 FAIL 报告与其 MES 上传日志全部保留，每次尝试都有独立的本地报告并各自等待/完成 MES 上传；历史尝试同时保留在 `test_runs`/`test_items`/`flash_records` 中。

`GET /api/test-runs/active`：页面刷新后恢复尚未完成的运行。

`GET /api/test-runs/{run_id}`：返回当前状态和逐项明细（每项含 `prints` 打印输出），供前端轮询；调试运行附带 `debug_run` 标记与 `debug` 状态（暂停位置、模式、断点、变量快照、打印输出 `prints`、是否已结束 `finished`；调试结束后仍返回最终状态）。

`POST /api/test-runs/{run_id}/debug`：单步调试控制（仅管理员），body `{"command": "continue"|"step"|"stop"}`；仅在调试暂停中受理，否则 409。

`POST /api/test-runs` 的 `debug` 字段（仅管理员、仅 v1 步骤式流程）：`{"breakpoints": [步骤ID]}` 创建调试运行——跳过合格/复测次数复检（工位占用限制仍生效），运行写入 `debug=1`，执行器起步即暂停在第一个测试项前；调试运行不生成报告、不计复测次数。

### 手动控制与设备文件 API（仅管理员）

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| POST | `/api/manual/carvera/connect` | 连接设备，body 三选一：`{"transport": "serial", "port", "baudrate"}` / `{"transport": "tcp", "host", "tcp_port"}` / `{"transport": "simulator"}`。校验参数（422）→ 释放已有会话 → 建连并查询一次状态；失败返回 422 `连接失败：…` 且不留会话（串口随即释放）。成功返回 `message`（含当前状态）、`connection` 快照与首屏 `status` |
| POST | `/api/manual/carvera/disconnect` | 断开并释放串口/TCP：调用协议的 `release()`，之后任何调用（含在途请求）都不会自动重连；没有连接时返回「当前没有连接」 |
| GET | `/api/manual/carvera/connection` | 当前连接快照：未连接为 `{"connected": false}`，否则含 `transport` 与 `port/baudrate` 或 `host/tcp_port`、`connected_at`。页面进入时据此恢复显示，不会触发建连 |
| POST | `/api/manual/carvera/execute` | 对当前会话执行任意设备操作（body `{"operation", "params"}`）；未连接返回 409「设备未连接…」，不会用保存的配置自动建连。会话内仿真状态在指令间保持 |
| GET | `/api/manual/carvera/ports` | 枚举工作站串口：`{"driver_available", "ports": [{"device", "description", "hwid"}]}`（按端口名自然排序） |
| GET | `/api/manual/carvera/discover?timeout_ms=` | UDP 3333 广播发现设备（默认 3000 ms）：`{"devices": [{"name", "ip", "port", "busy"}]}`；网卡不可用返回 422 |
| GET | `/api/manual/carvera/comm-log?limit=` | 通讯调试日志（`carvera.COMM_LOG` 内存环形缓冲 500 条）：TX/RX 帧（含 hex）、连接事件、丢帧计数、UDP 发现与传输进度 |
| DELETE | `/api/manual/carvera/comm-log` | 清空通讯调试日志 |
| GET | `/api/protocols/carvera/files?path=` | 列出设备文件（限 `/sd` 下），返回带完整路径的条目，供流程编辑器文件下拉与手动控制共用；手动控制已连接时复用其会话，否则用保存的 Carvera 配置临时建连、列出后立即释放 |
| GET | `/api/local-files?path=` | 浏览工作站文件系统：空路径列盘符（Windows）或根目录，目录在前排序、上限 500 条；文件下载/上传的本地路径选择弹窗数据源 |

### 报告 API

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/api/reports` | 按 SN 模糊搜索、结果、MES 状态筛选，支持 limit/offset |
| GET | `/api/reports/{id}` | 返回完整报告和 MES 状态 |
| GET | `/api/reports/{id}/download` | 下载标准 JSON，文件名使用报告编号 |
| GET | `/api/reports/{id}/upload-logs` | 查询每次 MES 请求和响应 |
| POST | `/api/reports/{id}/upload` | 手动上传或失败重试 |

`upload_report()` 把 MES 异常转换为 HTTP 502，表示上游 MES 不可用或拒绝，不是本地报告丢失。

## 7.10 `flasher.py`：固件烧录

固件烧录已接入编译器、执行器、数据库和前端：流程脚本通过 `flash` 动作烧录已登记固件，记录写入 `flash_records` 表并随运行和报告追溯。详细说明见 [固件烧录框架开发说明](FIRMWARE_FLASH.md)。

- `firmware_dir()` / `register_firmware()` / `find_firmware()`：固件仓管理。固件复制入 `data/firmware/`，清单 `firmware.json` 记录版本、型号和 SHA-256；查找时重新校验文件校验和，防止烧入被替换的固件。
- `validate_flash_request()`：规范化烧录请求，固件必须已登记，选项（擦除/校验/复位/超时）与默认值合并。
- `BaseFlasher`：烧录后端统一接口，`probe()` 检查驱动，`flash(request, on_progress)` 执行并返回统一结果 dict，`on_progress` 回调上报百分比进度。
- `SimulatorFlasher`：仿真烧录，分阶段模拟全过程，`fail_at_stage` 可注入失败，无硬件可验证烧录流程。
- `JLinkFlasher`：J-Link 烧录骨架，连接、擦除、`flash_file()` 下载、复位的流程已搭好；安全解锁和量产校验是明确标注的 TODO，需按芯片封装后才能在产线使用。
- `ExternalToolFlasher`：通过命令模板调用外部 CLI 烧录工具（如 STM32_Programmer_CLI），支持超时、返回码和输出关键字判定。
- `build_flash_record()`：生成“哪个 SN 烧了什么固件”的可追溯记录，供后续 `flash_records` 表持久化。
- `create_flasher()` / `flasher_catalog()`：后端工厂与目录，风格同 `create_protocol()` / `protocol_catalog()`。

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

`_validate_script_binding(definition, exclude_id)` 在脚本创建和更新时执行：

1. 主数据非空时，`product_model` 必须是 `mes_products` 中已启用的产品；`station_code` 非空时必须是 `mes_stations` 中已启用的工站；主数据为空则保持自由文本（demo / 离线兼容）。
2. 绑定了工站的流程，同产品同工站只允许一个启用版本（409）；未绑工站的流程保持原有自由模式，允许同产品多个启用流程。

`start_test()` 启动前额外校验：脚本绑定的 `station_code` 与当前工位 `settings.station_id` 不一致时返回 409，防止在错误工站执行流程。

## 8. 前端详细说明（Vue 3 单页应用）

前端源码位于 `src/testsystem/frontend/src/`，使用 Vue 3 `<script setup>` + TypeScript；构建产物输出到 `src/testsystem/static/` 由 FastAPI 托管。视觉为曜石灰 + 琥珀金深色设计系统（v3）：中性曜石灰底 + 琥珀金/暖橙/冰青环境光与暖灰网格纹理，毛玻璃卡片、金色渐变发光主按钮、状态呼吸灯与滚动入场动效；全部颜色令牌化（`var()`/`color-mix()` 引用），与旧版蓝黑科技风（v2 及之前）形成明显区分。

## 8.1 应用骨架

- `main.ts`：创建 Vue 应用、注册路由、引入全局样式并挂载 `#app`。
- `router.ts`：`navItems` 数组同时驱动侧边栏导航与 hash 路由注册；`meta.feature`/`meta.adminOnly` 标记功能键与仅管理员页面。全局守卫先探测会话，未登录跳 `/login`，无权限回落到第一个可见页面（`firstAllowedPath()`）。
- `App.vue`：登录页（`meta.public`）直接渲染路由；登录后展示「侧边栏 + 顶栏 + 内容区」骨架。侧边栏含品牌、当前工位卡、功能导航（按角色过滤）、用户会话与后端连通状态灯；顶栏为毛玻璃粘性定位，含页面标题、实时时钟、角色与环境徽标。健康检查每 15 秒一次，连通状态灯随结果变色。

## 8.2 设计系统 `styles/main.css`

- `:root` 设计令牌：分层表面色（`--surface` 系列）、主色琥珀金（`--primary`）与暖橙辅色（`--accent`）、渐变对（`--grad-primary`）、语义色（pass/fail/running/pending/warning）、卡片底色渐变（`--card-grad`）、输入框底色（`--input-bg`）、圆角/阴影/辉光、布局尺寸（`--sidebar-w`、`--topbar-h`）。所有组件与页面均通过 `var()`/`color-mix()` 引用令牌，禁止散落硬编码色值。
- `body` 背景：琥珀金/暖橙/冰青三束径向环境光 + 双轴暖灰细网格，`fixed` 平铺。
- 布局骨架：`.sidebar`（固定左栏，顶部金色渐变光带、激活导航项金→橙渐变胶囊 + 发光指示条）、`.topbar`（毛玻璃 sticky，标题左侧金色短棒）、`.page-container`（内容区，子元素入场动效 `rise-in`）。
- 通用组件：`.card`（曜石玻璃面板 + 顶部金色高光线）、`.btn`（主按钮金色渐变 + 辉光）、`.badge`（胶囊状态点）、`.field`/`.input`（聚焦金色外发光）、`.data-table`、`.page-toolbar`、`.modal`、`.toast` 等。
- `@media print` 隐藏导航与装饰，仅保留报告内容。

## 8.3 状态管理 `stores/`

- `session.ts`：当前登录用户、会话探测（`probeSession()`）、登录/退出、功能授权判断（`hasFeature()`）。
- `data.ts`：流程列表、主数据（产品/工站）、固件仓、工位策略的共享缓存；`reportsVersion` 作为报告列表刷新信号。
- `modals.ts`：报告详情、修改密码、本地文件选择器的全局开关。
- `toast.ts`：右下角通知队列，4.2 秒自动消失。
- `carveraFiles.ts`：Carvera 工作站文件浏览的目录缓存。

## 8.4 通用库 `lib/`

- `api.ts`：统一 `fetch` 封装——对象 body 自动 JSON 序列化；非 2xx 提取 FastAPI `detail`/编译错误抛出可读 Error；连通性变化回调驱动侧边栏状态灯。
- `types.ts`：与后端响应结构对应的 TypeScript 接口。
- `format.ts`：时间/时长/值格式化、JSON 输入解析、智能类型转换、角色与 MES 状态文案。
- `constants.ts`：协议图标、动作/断言文案、Carvera 设备操作与参数规格（`carveraOperations`、`carveraParamSpecs`）、手动控制指令分组（`manualOpGroups`）。

## 8.5 生产测试页 `pages/ProductionPage.vue`

顶部四张指标卡（今日测试/一次通过率/累计报告/累计失败，左侧色调光条 + 图标气泡，金/绿/冰青/红四色，hover 上浮）；下方左宽右窄双栏：

- 左侧执行台：产品 → 工站 → 流程三级索引（候选规则：启用主数据在前、未绑定工站保留“不限工站”、主数据外型号附加标注），流程横幅快照，扫码区（SN 校验反馈），测试项明细表（未运行时为 PENDING 预览，运行中实时刷新）。
- 右侧当前产品面板（sticky）：状态环（运行中旋转、PASS 绿光/FAIL 红光）、运行明细、只读操作员（会话用户名）、开始测试（F2）/清空、MES 状态。

运行轮询 450ms 一次，失败退避 1500ms；页面加载时探测活动运行并恢复。底部最近报告为横向芯片卡排列（最多 5 份，状态色点 + 合格/不合格标签），点击直接打开报告详情弹窗。

## 8.6 流程编排页与图形画布

`pages/ScriptsPage.vue`：左侧流程库（按产品分组、搜索、状态筛选、折叠，hover 露出“+ 新建”），右侧草稿编辑器。未保存更改通过快照对比（`savedSnapshot`）实现脏标记与切换守卫；Ctrl/Cmd+S 快捷保存；保存前调用 `/api/scripts/validate` 编译校验。

三种编辑模式共享同一份草稿：

- 图形画布（`flow/FlowEditor.vue`）：基于 Vue Flow，Dagre 自动布局，节点拖入/连线/缩放/小地图，点选节点打开右侧属性检查器（`flow/Inspector.vue`）。节点类型：test/condition/parallel/loop/subflow（`flow/types.ts`、`flow/model.ts` 提供类型与不可变路径更新；`flow/graph.ts` 把 AST 转为节点与边）。
- 步骤列表（`flow/StepListEditor.vue`）：表单化逐条编辑，动作字段由 `flow/ActionFields.vue`（按类型渲染，Carvera execute 用结构化参数表单）、`flow/AssertionFields.vue`（断言操作符与期望值）等子组件组成。
- 高级 JSON：直接编辑同一份草稿，应用后需重新校验。

`flow/preview.ts` 把嵌套流程展开为扁平测试项列表，供执行台预览与计数。单步调试由 `components/DebugModal.vue` 实现：勾选断点创建调试运行，轮询渲染暂停横幅、测试项结果（完整信息、打印值、可展开的完整数据）、变量快照（标题说明当前是执行前还是执行后的值，调试结束后保留）与打印输出面板，支持继续/单步/中止。注意 `FlowEditor.vue` 每次从画布侧（含属性面板）发出更新都会经 `normalizeDefinition()` 把流程规范成 v2，而单步调试只支持 v1。

## 8.7 手动控制与通讯配置页

- `pages/ManualPage.vue`：左上「设备连接」卡（串口/WiFi 分段选择；串口下拉 + 波特率；设备 IP/TCP 端口 + UDP 扫描；连接/断开；内置仿真入口；上次的连接参数存 `localStorage`），其下设备状态卡（状态主显、进度条、坐标表、状态芯片、点动面板，sticky），右侧指令面板（`manualOpGroups` 分组页签 + 指令行内字段与执行结果回显）与执行日志。**显式连接**：未连接时所有控制置灰、不轮询；连接后开始 2 秒状态轮询。进入页面只调 `/connection` 恢复显示（不建连）；离开页面（路由切换或 `pagehide`）用 `sendBeacon` 调 `disconnect` 释放串口；执行中收到 409 即回到未连接。
- 后端会话：`app.py` 的 `_manual_session`（`_manual_lock` 保护）保存当前协议实例，`connect` 建连、`disconnect` 调 `protocol.release()`。`release()` 置 `_released` 标记并关闭串口/TCP，之后读写一律抛「连接已断开」，因此断开后在途请求、迟到的心跳都不会触发自动重连把串口重新占住。
- `pages/ProtocolsPage.vue`：左侧协议类型导航（符号方块页签），右侧按协议元数据动态生成字段表单 + 完整 JSON + 连接测试；页底 Carvera 通讯日志（可折叠、可下载 .log）。

## 8.8 MES、固件、报告与账号页

- `pages/MesPage.vue`：顶部主数据卡（产品/工站双栏，MES 同步 + 本地维护表单），下区左接口配置（地址/方法/请求头/幂等头/报文模式/字段映射），右列主数据接口、工位策略（工位下拉来自主数据、SN 正则、复测上限、自动上传开关）与报文预览。
- `pages/FirmwarePage.vue`：左固件仓清单（SHA-256 校验），右登记固件（本地路径或上传入仓）与烧录后端配置/连接测试。
- `pages/ReportsPage.vue`：SN 模糊 + 结果 + MES 状态筛选，表格行内详情/上传/下载，执行台完成测试时经 `reportsVersion` 自动刷新。
- `pages/UsersPage.vue`（仅管理员）：角色说明卡带 + 新建用户表单（功能按角色默认带出、可调整）+ 用户列表（启停、重置密码、功能分配弹窗）。

## 8.9 共享组件 `components/`

- `AppModal.vue`：通用弹窗容器（Esc/遮罩关闭、锁定滚动）。
- `ReportModal.vue`：报告详情弹窗（逐项断言、快照、MES 上传记录、打印/下载）。
- `DebugModal.vue`：单步调试弹窗。
- `PasswordModal.vue`：修改密码。
- `LocalFilePicker.vue`：工作站本地文件浏览（open/save 两种模式）。
- `CarveraDatalist.vue`：Carvera 文件路径输入框的共享 datalist 数据源。
- `StatusBadge.vue`：状态码 → 彩色胶囊 + 中文文案。
- `NavIcon.vue`：导航与指标卡图标（SVG path 描边风格）。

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

- `schema_version` 当前固定为 1。
- `name` 和 `product_model` 会进入运行及报告快照；`product_model` 应为主数据中的产品编号。
- `station_code` 为可选的工站绑定（v1、v2 均支持），来自工站主数据；留空表示不限工站，保存时唯一性校验仅对绑定了工站的流程生效。
- `variables` 是初始上下文，可被 `set` 动作覆盖。
- `steps` 按数组顺序执行。

## 9.2 步骤字段

| 字段 | 必填 | 含义 |
| --- | --- | --- |
| `id` | 是 | 字母开头，只允许字母、数字、下划线、连字符，同一脚本唯一 |
| `name` | 是 | 页面和报告中的测试项名称 |
| `protocol` | 是 | simulator/serial/can/tcp/modbus/bluetooth/wifi/mqtt/jlink/carvera |
| `timeout_ms` | 否 | 步骤超时，默认 5000 |
| `retries` | 否 | 失败后额外重试次数，默认 0 |
| `on_fail` | 否 | `stop` 停止后续或 `continue` 继续 |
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

### send：只发送

```json
{"type": "send", "data": "1, 3, 0, 2"}
```

适合先发后收，或不需要响应的指令。十进制数据按协议配置的数值类型和字节序下发；文本协议也可以直接填写 AT 等指令。

### receive：等待接收

```json
{
  "type": "receive",
  "save_as": "response",
  "timeout_ms": 1500,
  "size": 4096
}
```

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

## 10. 标准报告和 MES 配置参考

## 10.1 标准报告字段

| 字段 | 类型 | 含义 |
| --- | --- | --- |
| `schema_version` | string | 报告结构版本 |
| `id` / `report_no` | string | 内部报告 ID / 对外唯一编号 |
| `sn` / `run_id` | string | 唯一 SN / 对应运行 |
| `product_model` | string | 型号快照 |
| `station` / `operator` | string | 工位与操作员快照 |
| `script` | object | 脚本 ID、名称、版本 |
| `status` | string | PASS 或 FAIL |
| `started_at` / `finished_at` | string | UTC 时间 |
| `duration_ms` | number | 总耗时 |
| `summary` | object | total、passed、failed |
| `items` | array | 逐项结果 |

每个 item 包含：

- `item_id`、`node_id`、`path`、`iteration`、`name`、`sequence`。
- `status`、`expected`、`actual`、`message`。
- `attempts`、`assertions`、`prints`（「打印变量」动作的输出 `{label, value, attempt}`）。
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
扫码枪 → 前端 scanSn() → POST /scan
                         → SN 正则、产品登记、报告/工位检查
用户 F2 → 前端 startTest() → POST /test-runs
                           → 再检查扫码/报告/工位
                           → 创建 RUNNING + PENDING 明细
                           → 返回 run_id
后台 TestExecutor → 逐动作通讯 → 逐项断言/重试 → 更新 SQLite
前端 pollRun() → 每 450ms GET run → 更新页面
执行结束 → _finalize() 事务 → 唯一正式报告
         → auto_upload 开启时调用 MESUploader
用户报告中心 → 查看/打印/下载/手动上传或重试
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
6. 前端 `flow/model.ts` 的 `createAction()` 补该类型的默认参数，`flow/FlowNode.vue` 的 `actionSummary()` 补节点上的摘要文案。
7. 文档和端到端验证。

不要只在执行器中增加动作而跳过编译器，否则前端无法得到明确配置错误。`print`（打印变量）是按这套步骤加入的一个完整示例，含回归测试 `tests/test_print_action.py`。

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

当前严格“一 SN 一报告”，没有页面重测入口。若业务需要重测，不建议删除唯一约束后直接重跑。更合理的设计：

- 保留首份报告不可变。
- 新增 `retest_authorizations`，记录审批人、原因、时间。
- 报告增加 `test_round` 或建立 SN 与报告的一对多版本关系。
- MES 明确是否支持更新原报告或追加新报告。
- 保留原始失败数据和全部重测历史。

这是业务模型变化，需要现场质量/MES 团队确认，不能简单删除唯一索引。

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

1. 新增烧录后端时在 `flasher.py` 扩展 `BaseFlasher` 并登记到 `FLASHER_CLASSES` / `DRIVER_MODULES`，前端目录自动生效。
2. J-Link 后端量产前必须完成芯片安全解锁和量产校验封装，见 [固件烧录框架开发说明](FIRMWARE_FLASH.md)。

## 13. 部署与安全建议

1. 使用 Windows 服务或受控进程管理器启动，避免用户误关终端。
2. 数据目录放在可备份、权限受控的磁盘，不要放在源码目录同步盘中。
3. 定期备份 SQLite，备份时采用 SQLite 在线备份或停止写入，避免直接复制不一致文件。
4. 只允许受信产线内网访问；跨网段时增加反向代理、TLS 和身份认证。
5. 系统已有登录和角色权限，但仍不应直接暴露到公网；上线前修改所有初始密码，HTTPS 环境启用安全 Cookie。
6. MQTT、MES 密码存储在本地数据库，必须限制文件访问。
7. 流程编辑、协议配置和 MES 上传已由后端限定为管理员权限，不要仅依赖隐藏前端按钮。
8. 为关键硬件设置断开恢复策略和 watchdog，但不要让 watchdog 删除失败数据。
9. 实际产品协议应增加样例记录和边界测试：超时、空响应、非法 HEX、错误 SN、重复帧、断线、重试成功等。
10. 生产升级前先备份数据库，并用仿真流程验证升级版本。

## 14. 验证记录与已知边界

当前实现已执行以下验证：

- Python 源码编译检查。
- JavaScript `node --check` 语法检查。
- `uv build` 构建，以及 wheel 内前端资源检查。
- 实际启动 HTTP 服务，访问健康接口、首页和静态 JavaScript。
- 仿真产品四个测试项全部 PASS。
- 修改仿真电压为 13.5 后对应项 FAIL，后续 continue 项仍执行。
- 未扫码直接调用开始 API 被拒绝；正常扫码后测试通过。
- 同一 SN 重复扫码和重复开始被拦截，数据库只有一份报告。
- 自定义脚本创建、编辑升到 v2、执行并生成 v2 快照报告。
- v2 条件 TRUE/FALSE、计数/while 循环、并行、子流程输出、失败继续和循环上限验证。
- 非法子流程引用、循环调用、控制事件 FAIL 对最终报告的影响验证。
- Vue 五类节点工厂、嵌套插入、不可变重排、后端编译及 Vue Flow 渲染初始化验证。
- 条件、并行、循环和子任务专用编辑面板渲染，以及子任务递归引用检查验证。
- 图形数据模型的步骤插入/排序、动作插入/跨项移动、边界检查和不可变性验证。
- 实际调用前端拖放事件生成流程，再交由后端编译、执行并生成报告。
- 本地 MES 首次返回 500，报告标记 FAILED；重试返回 201 后标记 SUCCESS。
- MES 字段映射、幂等请求头、成功后不重复发送和两条上传日志。
- Windows 下后台结束和 SQLite 临时文件清理。
- 固件烧录框架：固件登记/查找/校验和校验、仿真烧录进度与失败注入、外部工具烧录成功/失败/超时、后端工厂与目录的自动化测试。
- 固件烧录集成：编译校验（含未登记固件拦截）、固件与烧录配置 API 及权限、v1/v2 流程烧录通过、失败注入标记步骤失败并落库 `flash_records`、报告携带烧录记录。
- MES 主数据：模拟器同步产品与工站、重复同步幂等更新、本地数据增删改及与同步隔离、MES 响应缺失行自动停用、MES 行删除/改名拦截（409/422）、脚本绑定校验（未知产品/工站 422、停用 422、同工站重复 409、未绑工站保持自由模式）、启动测试工站不一致 409、执行台按所选测试工站执行（station 参数与 409 拦截）、扫码活动运行按工站隔离、操作工只读权限、旧 MES 配置自动合并 `master_data` 默认值、HTTP 模式配置校验。

尚未在真实串口、CAN、Modbus、BLE、MQTT、J-Link 硬件上联调。协议适配代码已提供，但现场仍需验证具体设备驱动、电气连接、产品协议和超时。固件烧录框架同样未在真实烧录器上联调，J-Link 后端的安全解锁和量产校验仍是 TODO，详见 [固件烧录框架开发说明](FIRMWARE_FLASH.md)。

自动化测试位于 `tests/`，覆盖控制流编译、十进制编解码、协议旧配置迁移、未登录拦截、管理员/操作工权限、用户管理、密码会话失效和操作工完整仿真测试。运行 `uv run pytest`；前端运行 `npm run typecheck` 和 `npm run build`。真实硬件和现场 MES 仍需按设备协议单独联调。

## 15. 常见问题排查

### 页面打不开

检查 `uv run testsystem` 是否仍在运行、端口是否被占用、访问地址是否与 `TESTSYSTEM_HOST/PORT` 一致。

### 扫码后不能开始

查看扫码反馈：可能是 SN 正则不匹配、已有报告或工位仍有活动运行。不要直接删除数据库；先确认质量和追溯要求。

### 测试一直 RUNNING

检查当前步骤对应硬件和驱动超时。页面刷新不会终止后台测试；服务正常重启会把中断运行标记失败。

### 串口/CAN/J-Link 驱动不可用

执行 `uv sync --extra hardware`，再检查厂商驱动、端口占用、设备管理器和连接参数。

### MES 失败但报告存在

这是预期设计。到报告中心查看响应和上传日志，修正网络或配置后重试，不要重新测试同一 SN 来“补报告”。

### 修改脚本后旧报告变了

正常不会。旧运行和报告使用启动时快照；只有脚本库当前版本会变化。

### 数据库文件被占用

确保服务已正常停止，不要同时用多个进程操作同一工位数据库。项目数据库方法会显式关闭连接，正常退出后不应长期保留锁。
