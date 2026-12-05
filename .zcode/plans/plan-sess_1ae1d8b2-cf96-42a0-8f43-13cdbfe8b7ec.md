# 方案：流程导入导出、Excel 表格导入、Linux / Windows 打包部署

## 背景

- **现状**：流程以整份定义 JSON 存在 `scripts.definition_json`（v1 步骤式 / v2 控制流），只有新建、更新、停用接口，没有任何导入导出，也没有表格解析能力。启动器只认环境变量，数据目录跟着"启动时的工作目录"走，没有日志文件；打包只有文档里的一条 PyInstaller 单文件命令，没有服务脚本。
- 代码里的 Windows 分支都已有 POSIX 对应实现（netstat/lsof、PowerShell/ps、盘符/根目录），离 Linux 可运行很近。
- **你已确认的方向**：飞书相关这轮不做；服务器按 Linux 部署，Windows 仍是单机电脑和工控机；目标是"中心服务器 + 多工位机"，本轮不做同步，只把打包、配置/数据目录外置和流程导入导出做好（流程文件就是现在把流程搬到服务器的桥梁）。

## 一、流程下载 / 上传（JSON）

**格式**：单个流程文件 = 流程定义本身，和编辑器 JSON 模式里的内容完全一致（v1/v2 原样）。全部流程 = `{"format": "testsystem-flows", "exported_at", "app_version", "scripts": [定义…]}`。导入时两者都认，手写的裸定义也能直接导入。

- **导出不加后端接口**：流程库列表里已经有完整定义，前端用现有的 `downloadText()` 直接保存（`流程名-v版本.json`）。
- **导入不加"保存"接口**：落库仍走现有 `POST /api/scripts`（新建）和 `PUT /api/scripts/{id}`（存为新版本），产品/工站主数据校验、同型号同工站唯一性冲突全部复用；JSON 内容先用现有 `/api/scripts/validate` 校验，有错误直接显示、不能保存。
- **前端**（`pages/ScriptsPage.vue` + 新组件 `components/ScriptImportModal.vue`）：工具栏加「导入流程」「导出全部」，流程库每个流程加「下载」。导入弹窗：选文件 → 预览（名称/型号/工站/格式版本/测试项数/引用的通讯项）→ 选「另存为新流程」或「替换已有流程（存为新版本）」（同型号同工站已有启用流程时默认选中它）→ 可改名称/型号/工站 → 导入后刷新流程库并打开。全部流程文件逐个列出"将新建 / 将替换哪个流程"，一键导入并显示每个的结果。

## 二、Excel 表格导入（格式我来定）

只做 **`.xlsx` 文件上传**，生成**线性流程（v1 步骤式）**，保留单步调试；条件/循环/并行/子流程导入后在画布里加。**一行 = 一个测试项**。

| 分组 | 列（表头） | 说明 |
| --- | --- | --- |
| 测试项 | 测试项名称（必填）、步骤ID、协议、通讯项、超时(ms)、重试次数、失败后 | 协议/通讯项留空沿用上一行（合并单元格也能用）；失败后填 停止/继续 |
| 主动作 | 动作、发送数据、编码、设备操作、操作参数、变量名、变量值、保存为、延时(ms)、固件 | 动作可填 发送并等待响应(默认)/仅发送/等待接收/设备操作/设置变量/文本提数/延时等待/固件烧录/打印变量/结果断言，留空按填了的列自动判断；操作参数支持 `address=0, count=2` 或 JSON |
| 后续动作 | 提取正则、提取存为、打印内容 | 行内顺序固定：主动作 → 文本提数 → 结果断言 → 打印 |
| 判定 | 判定对象、判定方式、期望值、失败提示 | 判定对象默认是本行「保存为」的变量（没有则 last_response）；判定方式填中文或英文均可；区间写 `3.6~4.2` |

- **期望值类型**：通讯应答按文本比较；设备操作/烧录/设置变量的值和期望值按 JSON 解析（数字、true/false、数组、对象）；任何单元格可用 `json:` 前缀强制按 JSON 解析；数值比较类（大于/小于/区间）一律转成数值。延时行的超时留空时自动取"延时 + 1 秒"（否则会按测试项超时判失败）。
- 流程名称、产品型号、工站、复测次数可在工作簿的「流程信息」工作表里给默认值，导入弹窗里仍可改；多工作表时可在弹窗里切换。
- **容错**：表头顺序随意、可加自己的备注列（忽略）、空行跳过、表头支持常见别名、数字单元格自动转文本、全角标点。所有行错误一次性列出（"第 7 行：…"），编译错误也换算回表格行号和列名。
- **上限**：文件 5 MB、解压后 50 MB、最多 100 行（v1 的上限）。

**后端**：新模块 `src/testsystem/flow_table.py`（列定义与别名、xlsx 读取、表格 → 定义、模板生成）。接口 `POST /api/scripts/import-table`（原始文件体，可选 `?sheet=`；只解析和编译、不落库，返回定义 + 逐行错误 + 预览信息）和 `GET /api/scripts/import-table/template`（下载模板：示例行 + 「说明」工作表 + 「流程信息」工作表，动作/判定方式/失败后等列带下拉选项）。依赖加 `openpyxl`（纯 Python，Windows/Linux 通用）。协议中文名复用 `protocol_definitions.PROTOCOL_DEFINITIONS`，编译复用 `compile_script()` 和 `_comm_item_types()`。

## 三、面向服务器部署的改造

- 新增 `src/testsystem/config.py`：支持 `testsystem.conf`（TOML，标准库解析），键为 `[server] host/port`、`[paths] data_dir`、`[security] secure_cookie`、`[log] level`。优先级：命令行 > 环境变量 > 配置文件 > 默认值；配置文件位置取 `TESTSYSTEM_CONFIG` 或程序同目录的 `testsystem.conf`。数据目录的解析收敛到这一处（`__init__.py`、`database.py`、`flasher.py` 三处现在各读一遍环境变量）；打包版默认改为**程序所在目录**的 `data/`，不再跟着工作目录走，源码运行不变。
- **日志**：启动时配置根 logger，同时输出到控制台和 `<数据目录>/logs/testsystem.log`（5 MB × 5 轮转，UTF-8）；`utils.log_exception()` 改走 logging；uvicorn 的访问/错误日志进同一个文件。
- **新命令**：`testsystem --check`（自检：版本、平台、生效的配置、静态文件、数据库可写、各硬件驱动能否导入、openpyxl）、`--config <文件>`、`--host/--port/--data-dir` 临时覆盖；`--restore` 不变。
- 核对 `uv build` 出的 wheel 是否真的带 `static/`（开发说明里声称带，但没配置过包数据），缺了就补 `pyproject.toml`。

## 四、打包

- `packaging/testsystem.spec` + `packaging/build.py`（Windows/Linux 共用，PyInstaller **目录式**打包，老化通道子进程启动快、对杀软友好；单文件命令保留在文档里）。隐藏导入补齐 uvicorn 的动态模块、python-can 各后端、bleak 各后端、pylink。产物 `dist/testsystem-<版本>-windows-x64.zip` / `testsystem-<版本>-linux-x64.tar.gz`，内含程序目录、`testsystem.conf.example`、部署说明和对应平台的辅助脚本。
- **Linux（服务器）**：`install.sh`（建系统用户、装到 `/opt/testsystem`、数据 `/var/lib/testsystem`、配置 `/etc/testsystem/testsystem.conf`、串口用户加 dialout 组、装 systemd 单元并 `enable --now`；升级时保留数据和配置）、`uninstall.sh`、`testsystem.service`（`Restart=on-failure`、`TimeoutStopSec=40`，覆盖老化的停止宽限期）。
- **Windows（单机/工控机）**：`启动.bat`；可选的「安装开机自启 / 取消开机自启」（当前用户的启动文件夹快捷方式，不需要管理员）。
- `.gitattributes` 补 `*.sh`/`*.service` 用 LF、`*.bat` 用 CRLF；`.gitignore` 加 `build/`。

## 五、测试与验证

- 新增 `tests/test_flow_transfer.py`：表格转定义（各主动作、后续动作、类型规则、继承、别名、行错误、编译错误回映射行号、100 行上限）；xlsx 读取（模板自解析、多工作表、流程信息、合并单元格、数字单元格）；接口（模板下载、权限、坏文件 422、模板导入后新建并用仿真器跑通 PASS）。
- 新增 `tests/test_config.py`：配置优先级、缺文件、TOML 写错的报错、打包版数据目录默认值、`--check` 输出；现有 `tests/test_server_startup.py` 跟着调整。
- 全量 pytest、`vue-tsc`、`vite build`；浏览器实测（独立端口沙箱）：下载 → 停用 → 导入回来；Excel 模板导入；错误行的展示。
- **Windows 包**：跑 `build.py` → `testsystem.exe --check` → 用临时端口和数据目录启动 → 健康检查、页面、导入流程并跑通仿真器流程、起一个 2 通道老化任务（验证打包版的多进程）→ 停止清理。
- **Linux 包**：实施一开始先看本机有没有 WSL。有可用发行版的话，我会在 WSL 里装 uv / Python 3.12 来实测构建、自检、启动和仿真器流程（会在 WSL 里下载安装东西；`install.sh` 需要 root 的部分只做静态检查）。没有的话 Linux 部分只能做静态检查，我会在汇报里明确写"未在 Linux 上实测"。

## 六、文档

新增 `docs/DEPLOY.md`（Linux / Windows 部署、配置项、日志、升级、备份恢复、防火墙、"中心服务器 + 多工位机"的后续路线）；`docs/USER_MANUAL.md` 加流程导入导出和 Excel 表格格式说明；`README.md` 启动一节、`docs/PROJECT_GUIDE.md` §5.4 改为用 `build.py` 打包并补新模块/接口。

## 实施顺序

1. `flow_table.py`（列定义、读取、转换、模板）+ 导入接口 + 测试
2. 前端导入弹窗与导出按钮 → 类型检查、构建、浏览器验证
3. `config.py`、日志、`--check`、数据目录收敛 + 测试
4. 打包：spec、`build.py`、Linux 服务脚本、Windows 脚本 → Windows 构建与冒烟 → Linux（视 WSL 而定）
5. 文档、全量回归、汇报（不提交不推送）

## 这次不做

- 飞书相关（接口直连、从飞书复制粘贴）。
- Docker 镜像（需要的话下一轮加）。
- 中心服务器与工位机之间的数据同步（流程下发、结果上报），需要单独设计。
- 在表格里表达条件/循环/并行/子流程，以及结构化帧、字段拆分等高级动作设置。
- Windows 系统服务（只做开机自启快捷方式）。
