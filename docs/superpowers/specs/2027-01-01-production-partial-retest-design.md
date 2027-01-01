# 生产测试局部补测（从当前项继续 / 只测选中项）方案设计

- 日期：2027-01-01
- 状态：方案评审稿（本轮仅交付方案与交互原型，不修改生产执行代码）
- 交互原型：[production-partial-retest-prototype.html](../../prototypes/production-partial-retest-prototype.html)（浏览器直接打开，无外部依赖）

## 1. 需求与目标

现场典型场景：一台机器前面测试项已经测完并通过，后面某一项失败（或想单独复查某一项）。操作员不希望整台从头再跑一遍，而是：

1. **从当前项往后测**：从选定测试项开始，执行它以及后面的测试项。
2. **只测选中项**：只重跑选中的一到多项，其它测试项保留原结果。
3. 补测结果能正确回到整台机器的合格判定和追溯记录中，不破坏原有报告、复测规则和 MES 数据。

### 非目标（本期不做）

- 不把正式生产测试改成可任意暂停/恢复的长会话（现有正式运行没有 pause/resume 执行接口）。
- 不覆盖或删除历史失败报告，不让补测把“一次通过率（FPY）”事后刷高。
- 不用局部补测替代“工程调试”：需要逐动作断点、观察内部变量的场景仍走现有单步调试弹窗。

## 2. 现有实现与可复用基础

### 2.1 生产页与失败处理现状

- 页面是 Vue 3 + TypeScript：`src/testsystem/frontend/src/pages/ProductionPage.vue`。
- 表格固定 6 列，只有“曲线”行内按钮，没有勾选框、行级重测或范围测试（`ProductionPage.vue:806-839`）。
- 表格行用预览节点与 `run.items` **按名称顺序匹配**，匹配不到时补 `PENDING`（`ProductionPage.vue:216-238`）。这对同名项、条件分支和历史版本不一致不够稳；做局部补测时应改为按 `item_id` / `path` 匹配。
- `cursorIndex` 是自动滚动跟随光标：运行中指 `RUNNING`/下一个 `PENDING`，失败后指第一条失败项（`ProductionPage.vue:286-297`）。它不是操作员明确选定的测试目标，不能直接拿来做“当前项”起点。
- 失败后：
  - `retry_ask` 弹窗支持“重新测试此测试项”（同一 `run_id` 内整项从头重跑）、“继续后续测试”（`force_continue=true`）和“不重测/停止”（`InteractionModal.vue:278-289`，`executor.py:3386-3443`）。
  - 若失败收场，整轮状态为 `FAIL`，横幅提供“查看报告”和“下一台”；重测同一 SN 要重新扫码并走 `scan` 预检与 `max_retests` 限制。
- 结果横幅“下一台”提示直接扫下一台会清空当前结果（`ProductionPage.vue:28-30`）。因此局部补测入口必须在当前链结果仍展示时可达，并且能清楚区分“继续处理这台”与“换下一台”。

### 2.2 已有 `only` / `from`，但属于调试模式

`DebugModal.vue:566-574` 已有“只执行选中这一步（`only`）”和“从选中步骤开始往后跑（`from`）”，通过 `POST /api/test-runs` 传 `debug={mode,target,...}` 启动。

不能直接把生产补测等同于 `debug=1` 的 `only/from`：

1. `debug=1` 不生成正式报告、不上传 MES、不计复测次数、不更新产品最近测试时间（`executor.py:3534-3604`），且仍占用工位 `RUNNING` 唯一索引并同步运行记录到 Hub。
2. v1 调试跳过项保持 `PENDING` 仅改 message（`executor.py:3284-3291, 3469-3474`）。
3. v2 `only` 直接 `_execute_only_target` 定位并执行测试节点，不执行外层 condition/loop/parallel 控制节点，因此循环变量、分支上下文等不会注入（`control_flow.py:88-99`）。
4. v2 `from` 用 `_test_ids_before` 静态收集目标前测试 ID，会把 condition 的 then/else 两支测试 ID 都收集；`skip_ids` 以 node id 匹配，循环后续轮次及分支语义容易错位（`control_flow.py:156-195`、`control_flow.py:297-299`）。

### 2.3 报告、上下文与安全边界

- 数据库约束：一次运行最多一份报告（`reports.run_id UNIQUE`），`test_items` 为 `UNIQUE(run_id, item_id)`（`database.py:176-251`）。原报告生成后应保持不可变。
- 非调试正式报告把仍为 `PENDING/RUNNING` 的项直接算成 `FAIL`（`executor.py:3504-3516`）。所以不能简单把正式运行的前项标成跳过又不改判定。
- 整 SN 复测会新建 `test_runs` 和 `reports`，旧失败报告保留；每次报告有独立 `report_no` 并上传 MES（`executor.py:3493-3715`，`mes.py:78-150`）。
- 上下文来自 `script.variables` 与内置 `sn/station/operator/run_id` 等，前序 `set/calc/extract/request(save_as)` 产出的变量只存在本次运行内存 `context` 中。缺变量时：
  - `calc` 会报未定义变量失败；
  - 部分断言或字符串命令模板可能得到误导性结果或把残留 `${var}` 发给设备（`utils.py:185-219`，`executor.py:507-517, 888-889`）。
- 编译器没有 `depends_on` 步骤依赖声明；硬件前置状态靠执行顺序保证（回零、Alarm 解锁、ATC `operating_mode=0`、主轴/工装状态）。跳过前项不会自动补做这些准备。
- 测试项 `cleanup_actions` 在每次尝试结束都执行；流程 `finish_actions` 在收尾执行，但**只使用本次运行已建立的通讯连接，不会为未连接协议临时建连**（`executor.py:1938-1947`）。普通排在最后的“参数恢复”测试项若被排除在补测范围外，也不会自动执行。

## 3. 交互方案对比与推荐

### 3.1 三种入口布局

| 方案 | 交互方式 | 优点 | 缺点 | 适用判断 |
| --- | --- | --- | --- | --- |
| **A. 当前项焦点 + 行内快捷按钮（推荐）** | 点击任意行设为“当前项”（独立于滚动光标）；行尾有 `往后测`、`只测此项`；失败横幅主按钮直接 `从当前项继续（第 X 项起）`；所有入口进同一个预检确认框 | 最少 1–2 步；目标名字和数量写在按钮上；默认不加勾选列，表格不乱；操作员和工程师都易懂 | 需要给行加“当前项”选中样式和操作列；多选需通过确认框内“自定义范围/前置补齐”或轻量多选完成 | **正式生产页主推** |
| B. 常驻勾选框 + 批量操作条 | 首列 checkbox、全选；工具条显示已选 N 项，按钮 `只测已选` / `从最早勾选项往后测` | 多选最自由直观 | “勾选”与“当前行”容易混淆；误勾全选会重跑整台；窄屏列更挤 | 工程排障、多选组合补测较多时；也可作为 A 的可展开“多选模式” |
| C. 集中补测抽屉（表格零侵入） | 表格不加按钮/勾选；横幅或工具条打开右侧抽屉，在抽屉里选 `only/from` 和目标项 | 现有表格完全不变；长流程目标列表可搜索过滤 | 多一步切换上下文；行不在眼前时容易选错序号；高频使用不够快 | 流程节点极多、嵌套分支复杂，或想最小化改表格时 |

**推荐落地组合**：以 A 为默认；在确认框内支持“自定义范围（selected）”，未来若多选需求频繁，再把 B 的勾选列做成工具条上的“多选模式”开关，平时隐藏。原型顶部可一键切换 A/B/C 现场对比。

### 3.2 关键交互规则

1. **两个“当前”分开命名和存储**
   - `focusItemId`：操作员点击行明确选出的目标，驱动按钮文案和范围计算；点击按钮必须传稳定 `item_id`（v2 用执行路径 `path`），不传表格下标或名称。
   - `cursorIndex`：原有自动滚动跟随逻辑保持不变，绝不因用户滚屏或自动跟随改变补测目标。
2. **默认目标**
   - 首次失败结束：默认 `focusItemId = firstFailure.item_id`，横幅按钮显示 `从当前项继续（第 08 项起 · 5 项）`。
   - 若补测一项通过后整机仍有从未执行的项：横幅显示琥珀色 `本次补测通过 · 整机尚未闭环`，主按钮变为 `从未测首项继续`，一键进入剩余范围确认。
3. **统一预检确认，不允许点行按钮立即驱动设备**
   - 弹窗顶部用单选卡明确三种范围：`only`（只测选中项）、`from`（从选中项往后测）、`selected`（自定义范围，如加入前置项后）。
   - 展示：将执行项清单与顺序、范围外保留原结果的数量、原实测/新实测来源、预计对“整台有效结论”的影响。
   - 若 `from` 起点之后夹着已经 PASS 的项，明确提示“本次会重跑其中 X 项已通过项”，提供 `只测范围内未通过/未测项` 一键收缩成 `selected`。
4. **权限策略（按用户确认：允许操作员执行）**
   - 具备 `production`（生产测试）功能的操作员默认即可执行 `from`、`only`、`selected` 全部三种范围，无需工程师角色。
   - 所有模式统一要求完成服务端范围/变量预检、实时硬件只读检查，并由操作员勾选工装安全确认后才可启动；继承历史变量必须勾选“知悉来自历史运行”确认。
   - 所有正式补测记录操作人、目标范围、上下文继承项、设备确认勾选与备注；备注可选填并提供常用原因快捷标签。

## 4. 后端实现路线对比与推荐

| 路线 | 做法 | 主要问题 | 结论 |
| --- | --- | --- | --- |
| 1. 直接复用调试 `debug=1` only/from | 生产页调现有 debug 参数 | 不出正式报告、不上 MES、不进复测闭环；v2 绕过外层控制节点或分支跳过错位 | 保留给工程调试，不作为正式补测 |
| 2. 临时把未选项改成 `disabled=true` 跑普通正式流程 | 生成裁剪快照，`debug=0` | `SKIP` 不计入 total，只测一项且通过就可能生成整机 PASS 报告；前序变量、条件和分支问题依旧存在 | 不推荐 |
| **3. 正式局部补测子运行 + 范围计划 + 链级有效结果（推荐）** | 新建 `test_runs` 关联根运行，复用原 `script_snapshot_json`，增加独立正式范围策略与链结果聚合 | 需新增少量字段、预检计划与链查询接口，并明确 MES/统计口径 | **推荐** |

## 5. 推荐详细设计

### 5.1 三层结果概念必须分开

1. **单次运行状态（`test_runs.status` / 单次报告 `reports.status`）**
   - `FULL`：沿用现有规则，整轮 PASS/FAIL。
   - `PARTIAL`：只看本次范围内实际执行项的结果。范围内全 PASS 则本次补运行 `status=PASS`；范围内有失败/中止则 `FAIL`。它只代表“这次补测干完了且范围内通过”，**不直接代表整机合格**。
2. **范围外项目展示**
   - 部分补测运行时，不预插范围外 `test_items`（或若预插则加 `in_scope=0` 且绝不计入报告汇总）。前端把当前链的有效结果叠到原快照完整预览行上，未执行项保持原状态，并标注 `本次范围外 · 保留原结果`。
   - 范围外项目不伪造 `SKIP`（`SKIP` 仅表示流程配置 `disabled` 屏蔽），也不把 `PENDING` 当失败覆盖旧 PASS。
3. **链级“整台有效结论”（派生值，不改写原报告）**
   - 对链内同一个 `item_id/path`，按 `chain_seq`（单调递增，避免同秒时间戳歧义）取最近一次已执行完成的结果；从未在任何链运行中执行过的应测项视为 `UNTESTED`。
   - 判定规则：
     - 任一应测项最新有效结果为 `FAIL`（或异常未完成）：链结论 `FAIL`。
     - 无 FAIL，但任一非屏蔽应测项从未执行（`UNTESTED`）：链结论 `INCOMPLETE`（界面文案“尚未闭环”），**绝不能判 PASS**。
     - 全部非屏蔽应测项最新有效结果均为 `PASS`（流程本身 `disabled` 的 `SKIP` 不计）：链结论 `PASS`。

> 示例：原运行第 8 项 FAIL、第 9–12 项未测。操作员“只测第 8 项”并通过：
> - 补运行自身：`PASS`（补测范围 1/1 通过）；
> - 整机有效结论：`INCOMPLETE`，横幅提示“本次补测通过，但仍有第 9–12 项从未执行，不能判定整机合格”。

### 5.2 链与数据模型变更（最小增量）

`test_runs` 新增：

- `run_kind TEXT NOT NULL DEFAULT 'FULL'`：`FULL` / `PARTIAL`。
- `chain_root_run_id TEXT NOT NULL`：根运行填自身 `id`（便于同一链查询和唯一约束）；部分补测填根运行 `id`。
- `chain_seq INTEGER NOT NULL DEFAULT 1`：根为 1，同一链每次新运行事务内递增。
- `scope_json TEXT`：`{mode, target_item_id, item_ids, resolved_item_ids, prerequisite_item_ids, inherited_vars, plan_id}`。`FULL` 为 NULL。
- 建议为进行中的链加部分唯一索引：`UNIQUE(chain_root_run_id) WHERE status='RUNNING'`，配合现有同工位 RUNNING 唯一索引双保险（防止同一台机器在另一个工位被并发局部补测）。

`reports` 新增：

- `report_kind TEXT NOT NULL DEFAULT 'FULL'`：`FULL` / `PARTIAL`。
- `chain_root_run_id TEXT`、`scope_json TEXT`（或从 run 关联读取）。
- 原报告字段、数值和 `report_json` 不改。PARTIAL 报告的 `summary` 只统计本次范围内执行项，并额外写入 `chain_summary`（链 PASS/FAIL/INCOMPLETE 与未测数）以便打开单份报告时看懂上下文。

数据库迁移注意：SQLite 给已有表新增非空列不能直接写无默认值的 `NOT NULL`。迁移脚本应先以可空或带临时默认值添加列，再回填存量行 `run_kind='FULL'`、`report_kind='FULL'`、`chain_root_run_id=id`、`chain_seq=1`，代码写入路径保证新行必带这些值；不要手工改写仓库内的 `src/data/testsystem.db`。

变量上下文快照：

- 现有 `test_items.prints_json` 只有 `print` 动作输出，不足以还原 `save_as/calc` 后的全部变量。
- 在每个测试项完成时保存一份经过滤的上下文快照（新增 `test_items.context_json` 或独立快照表；只存 JSON 可序列化的变量/分支结果，过滤协议句柄、内部对象和大块二进制数据），供预检展示和经授权的“继承上次变量”使用。

### 5.3 快照版本与目标身份

- 局部补测默认**严格使用根运行的 `script_snapshot_json`**，不使用最新发布的流程版本。若流程已修改：
  - 预检返回 `script_changed=true` 提示；
  - 默认仍按原快照补测（保证同一台机器判定口径一致）；若操作员想用新流程，走正常扫码“整机复测”。
- 选择目标用 `item_id`（代码里 `item_id` 存路径 `item_path`，并带 `node_id`、`path` 字段，见 `executor.py:1803`、`executor.py:3507-3509`）：
  - 简单步骤：`item_id = node.id`；
  - 循环/嵌套控制流：携带具体执行路径可精确定位某一次出现的行；若产品希望“循环节点所有轮次都重测”，确认框显式提供范围说明，并由后端展开为该节点的目标实例集合。
- 前端合并 `tableItems` 改为优先按 `item_id/path` 匹配，名称只作兼容回退。

### 5.4 正式范围执行语义（与 debug 分离）

给执行会话增加独立的 `partial_scope`（不要复用 `session.start_mode` 的 debug 分支）：

- `only`：只执行解析出的目标 `item_id` 集合（单选时 1 个）。
- `from`：在原快照正常控制流遍历中，从目标项开始执行，并持续执行其后遇到的所有应测项；到达目标前测试节点跳过。状态一旦 `started=true` 不复位（修复 debug `skip_ids` 在循环/分支下的错位问题）。
- `selected`：只执行计划给出的显式 `item_ids` 集合（按原快照执行顺序排列），用于自定义多选、前置依赖补齐、“只测未通过项”和“加收尾项”。

v2 控制流关键原则：

- 外层 `condition/loop/parallel/subflow` 包装节点仍按控制流逻辑遍历（或在计划中显式保留必要包装），**只过滤测试节点的执行**，从而保留 `iteration`、分支路径和子流程 `inputs` 上下文；不采用 debug `only` 那种绕过外层直接 `_execute_test` 的方式。
- 到达目标之前的循环/条件包装若内部测试被跳过，仅做控制流计算，不执行测试内设备动作；若循环体内部副作用全在测试节点内则安全。
- 条件表达式、循环次数表达式、子流程 `inputs` 也可能引用前序变量：预检不仅扫描目标测试项，还扫描**本次路径会经过的外层控制节点表达式**中的变量引用。

收尾执行：

- 每次补测项尝试照旧执行 `cleanup_actions`；整次补运行结束照旧执行 `finish_actions`。
- 因 `finish_actions` 不会为未建连协议临时建连（`executor.py:1938-1947`），局部补测启动预检需确认相关协议可用；必要时为 `finish_actions` 引用的通讯项预热连接，或在计划预检阶段明确提示无法保证收尾连接。
- 若流程把关键安全恢复写成了末尾普通测试项（原型第 12 项示例），确认框检测其未纳入范围时提示并提供 `把收尾项加入范围`；长期建议把纯安全恢复动作收敛到 `finish_actions`。

### 5.5 预检与上下文策略（核心安全护栏）

预检分三类输出：`blocking`（未解决不可开始）、`warning`（需勾选确认或选择处理方式）、`info`（记录追溯）。

#### 1) 变量与依赖闭包（默认阻断缺失）

- 后端静态扫描选定测试项的 `actions`（模板 `${...}`、`calc` 表达式、`assert`、子流程参数等）以及经过的外层控制表达式，提取引用变量。
- 建立生产者索引：流程 `variables` 初始值与前面测试项的 `set/calc/extract` 的 `variable`、通讯 `request/receive/execute` 的 `save_as` 等。
- 若某变量在生产者索引中只由“本次范围外的前序测试项”产出：
  - **默认推荐方案 `include`**：计算最小前置生产者闭包（前置项自己依赖的变量若也缺，递归加入），作为 `prerequisite` 项按原顺序插到范围前面，一并真实测量。补运行里这些项的实测结果正常进入链有效结果。
  - **备选方案 `inherit`**：在授权允许时，从原链最近一次的 `context_json` 读取该变量值。浏览器只提交变量名/来源项 ID，**不允许浏览器直接传任意变量值覆盖**；后端写入本次上下文并记录来源 `source_run_id/source_item_id/source_time` 与值。确认框显示具体值和时间，并要求勾选“知悉该值来自历史运行”。运动/写参高风险参数可通过设置默认禁止继承、只允许重测前置项。

#### 2) 硬件实时状态与人工安全确认

- 预检接口对目标设备做只读快速查询（超时控制）：在线、通讯正常、无 Alarm/HALT、回零状态、当前位置/行程边界、ATC 屏蔽参数（如可读取 `atc.operating_mode`）。
- **不自动下发 `$H` 回零、`$X` 解锁或移动轴去“帮忙准备”**，因为跳步场景下工装/刀具位置未知，自动移动反而有碰撞风险。状态不满足则阻断，提示先执行包含初始化的前段测试或人工处理。
- 若目标换刀/运动项依赖前序 ATC 屏蔽项：即使历史该项 PASS，也要结合当前实时参数查询确认屏蔽仍生效；查不到实时参数时升级为人工确认警告。
- 开始按钮必须勾选工装/周边安全确认；后端启动前在同一事务外再做实时硬件复检（预检到开跑之间状态可能变化），失败返回 409 不建运行。

#### 3) 并发、次数与权限

- 启动补测复用现有工位互斥、硬件资源冲突、SN 跨工位冲突检查；同一链同时只能有一个 `RUNNING` 子运行。
- 操作员可对 FAIL / 尚未闭环链发起局部补测；首轮已 PASS 或补测链已闭环 PASS 后不再开放局部补测，如需重测走正常扫码整机复测（链闭环 CHAIN 报告已计入合格防重判定，回收站软删后除外）。
- 手动终止过的运行（状态未知或中途停止）允许补测，但确认框提示设备可能停在非初始位置，并强化硬件检查。
- `max_retests`（整 SN 重测次数）建议仍按根 `FULL` 运行计数，避免一次局部补测扣一次整机复测额度；同时给链增加独立的局部补测次数上限（如设置项 `partial_retest_limit`，超限后要求整机重测或工程师授权），防止无限局部重试掩盖系统性不良。
- 一次通过率 FPY 继续按根 `FULL` 报告统计，不因为后续补测 PASS 而改判首轮通过。

### 5.6 报告、MES、Hub 与统计口径

这是上线前必须和业务/MES 对齐的一环：

- **本地报告**：根 FAIL 报告永久保留。每次未闭环补测生成 `report_kind='PARTIAL'` 报告（summary 只算本次范围）。报告中心默认列表与 CSV 展示首轮 `FULL` 与闭环合并 `CHAIN` 报告，不混入中间 `PARTIAL`；中间记录可在生产页“补测记录”弹窗查看，或显式传 `include_partial=true` / `report_kind=PARTIAL` 查询。注意单轮原始报告 summary 沿用旧口径（前序失败未执行项在该次运行内仍显示 FAIL），链聚合会把 `attempts=0` 且含“未执行”的占位识别为未测。
- **FPY / 失败排行**：FPY 只统计根 `FULL` 报告；失败项排行默认也以根报告为主口径，避免同一缺陷补测 3 次把排行放大 3 倍（补测失败次数可在单独质量指标中查看）。
- **复测扫码限制**：`scan_sn` 检查“该 SN+流程是否已 PASS”时，改为识别该 SN 对应链是否已有有效 `PASS` 闭环；原根 FAIL 后若链已补测闭环为 PASS，不应再允许误扫整机重测（仍遵循已有管理员复测规则）。同时保留正常“整机复测”入口给真正需要从头重做的场景。
- **MES 上传现状**：当前每份正式报告以不同 `report_no` 为幂等键上传（`mes.py`）。如果根 FAIL 已上传，后续补测直接逐条上传 `PARTIAL PASS` 会让 MES 收到多条机器级记录，甚至把“只测一项范围 PASS”误当整机 PASS。
- **推荐 MES 策略**：
  - 局部补测中间过程**不上传整机 PASS 结论**（或仅作内部运行同步，不进 MES 正式报工）。
  - 当链有效结论首次变为 `PASS`（或操作员确认以当前状态结案）时，生成/上传一份“链闭环合并结果”报文，包含全部非屏蔽应测项的最终有效结果、`original_report_no`、`supersedes_report_nos`（或 `parent_report_no`）、补测次数与补测时间线；本地界面继续通过 `/chain` 动态聚合展示，单次 `reports.report_json` 不改写，实际上传的合并报文快照由现有 `mes_upload_logs`（已记录请求/响应）留档，同时原报告仍不删。
  - 执行器收尾时，`PARTIAL` 运行只生成 `report_kind='PARTIAL'` 的本地报告并同步运行记录到 Hub，不触发旧的“每份报告立即 `_upload_report`”逻辑；只有链闭环（或人工确认结案）才触发上述合并报文上传。
  - 需要 MES 侧确认是否支持按 `(SN, script_id)` 覆盖最新结论或识别 `supersedes`。在 MES 规则未确认前，功能上线时提供配置开关：可设为“补测仅本地闭环，由人工确认后上传”或“沿用整机重测上传”。
- **Hub 同步**：运行同步包携带 `chain_root_run_id/run_kind/chain_seq/scope_json` 与链有效结论；Hub 统计整机通过率/产量时只聚合链结论一次，避免 PARTIAL 子运行虚增测试台次。

## 6. API 与模块改动建议

### 6.1 新增接口

统一返回清晰错误码：401/403 无权限，409 工位/链忙或计划过期，422 参数或目标不在原快照路径，200 正常。

1. **生成范围计划与预检**
   `POST /api/test-runs/{run_id}/partial-plan`
   ```json
   {
     "mode": "from",
     "target_item_id": "root/spindle_vibration",
     "item_ids": []
   }
   ```
   响应摘要：
   ```json
   {
     "plan_id": "pp_...",
     "expires_in_sec": 120,
     "chain_root_run_id": "run_...",
     "script_version": 18,
     "script_changed": false,
     "items": [
       {"item_id": "root/spindle_vibration", "name": "主轴负载振动检测", "origin": "target"}
     ],
     "kept_item_count": 7,
     "blocking_issues": [],
     "warnings": [{"code": "OUTSIDE_SCOPE_NOT_RERUN", "message": "前序 7 项保留原结果"}],
     "context_options": [
       {"variable": "load_vibration", "producer_item_id": "root/...", "available_inherit": true}
     ],
     "hardware_checks": [{"code": "NO_ALARM", "ok": true, "message": "无 Alarm"}],
     "chain_preview_if_pass": {"status": "PASS", "remaining_untested": 0}
   }
   ```
   计划存服务端（短期缓存或带签名校验），绑定根 run、用户、原快照哈希、解析后的 `item_ids` 和继承变量快照值。

2. **创建并执行正式补测**
   `POST /api/test-runs/{run_id}/partial`
   ```json
   {
     "plan_id": "pp_...",
     "dependency_resolution": "include",
     "inherit_variables": [],
     "confirm_checks": ["FIXTURE_SAFE"],
     "reason": "紧固后复测"
   }
   ```
   - 权限：admin 或具备 `production` 功能权限即可执行全部局部补测模式；手动单独上传 `PARTIAL` 报告仍需 MES 权限并返回 422（操作员手动上传仍 403）。
   - 服务端校验 plan 未过期、根 run 无活动子运行、同工位/同链互斥、重新做硬件实时检查。
   - 创建 `debug=0, run_kind='PARTIAL'` 的 `test_runs` 与范围内 `test_items`，提交 `executor.submit(run_id)`；返回结构与现有 `TestRun` 相同，前端复用 450ms 轮询 `GET /api/test-runs/{id}`。

3. **查询链时间线与有效结果**
   `GET /api/test-runs/{root_run_id}/chain`
   - 返回 `root_run`、`runs[]`（按 `chain_seq`）、`effective_status`（`PASS/FAIL/INCOMPLETE/RUNNING`）、`untested_count`、`effective_items[]`（每项最新状态、实测值、来源 run/report、更新次数）。
   - 运行详情 `GET /api/test-runs/{run_id}` 的序列化（`app.py:951-1053` 的 `_run`）也可附带精简 `chain` 字段，减少前端额外请求。

### 6.2 代码落点

- 前端：
  - `ProductionPage.vue`：增加 `focusItemId`、当前项工具条、横幅补测入口、行操作列（方案 A）或可选多选；`tableItems` 改为按 `item_id/path` 合并链有效视图；运行局部补测时范围外行保留旧结果显示并加范围外标识。
  - 新组件 `components/PartialRetestModal.vue`（范围选择 + 三类预检 + 预期结论）与 `components/ChainRecordsModal.vue`（链时间线 + 单次原始报告/有效结果切换）。样式沿用 `main.css` 令牌和 `AppModal`。
  - `lib/types.ts` 增加 `run_kind`、`chain_root_run_id`、`chain_seq`、`scope_json` 与 chain 类型；前端契约测试会检查新增 API 路径存在（`tests/test_frontend_backend_contract.py:417`）。
- 后端：
  - `database.py`：轻量列迁移与新索引（不要直接改本地正式库 `src/data/testsystem.db`，迁移随代码版本执行）。
  - `app.py`：`PartialPlanPayload`、`PartialStartPayload`、三个接口、权限与事务内复检、`scan_sn` 链 PASS 识别、`_run` 序列化字段。
  - `executor.py`：`partial_scope` 会话策略、上下文过滤快照持久化、只按 scope 建 `test_items` 与判单次报告、链收尾触发合并/MES 逻辑、中止只影响本次 scope。
  - `control_flow.py`：在 `_execute_test` / `_sequence` 测试节点入口统一询问 `should_run_test(node, path)`，保留外层控制节点执行以注入循环/分支/子流程上下文；不要复用 debug 的 `skip_ids`。
  - `mes.py`、`hubsync/ingest.py`、`hub/stats*`：增加补测链元数据与按链去重/汇总口径（Hub 已有未提交改动，实施时需先同步协作，避免覆盖现有工作）。

## 7. 异常与边界场景处理

| 场景 | 处理规则 |
| --- | --- |
| 只测一项通过，但其它项从未测过 | 补运行 PASS，链结论 `INCOMPLETE`；横幅琥珀色提示剩余未测项并给“从未测首项继续” |
| `from` 起点后已有 PASS 项 | 确认框警告将重跑 X 项 PASS；提供一键收缩为“只测未通过/未测项” |
| 目标依赖被跳过项产出的变量 | 默认阻断；推荐一键把生产者前置闭包加入 `selected`；工程师可选继承并显示值/时间 |
| 目标位于 v2 条件分支 | 保留外层条件控制上下文；若条件表达式缺变量则预检阻断或继承确认；目标分支本次未走到则报告本次实际未执行目标，链不虚增 PASS |
| 目标位于循环中 | 按 `item_id/path` 明确是单次迭代还是整节点各轮次；外层 loop 照常提供 `iteration/iteration0` |
| 补测过程中点“停止补测” | 复用 `terminate_run`：打断在途通讯、执行 `cleanup_actions`/`finish_actions`，当前项和本次补运行记 FAIL；范围外未执行项不改写链上旧结果 |
| 补测中网络/协议异常或断电重启 | 子运行与根报告各自独立；服务恢复后运行保持 FAIL/中断可追溯，链上后续重测仍以新 `chain_seq` 运行覆盖该项有效结果 |
| 补测时流程定义已被编辑 | 默认仍用根运行 `script_snapshot_json`，提示流程版本差异；跨版本测试走整机复测 |
| 同名测试项或多个循环实例 | 不使用名称匹配，统一 `item_id/path` |
| 普通收尾测试项未纳入范围 | 提示其不在范围内；`cleanup/finish_actions` 仍执行但受已建连协议限制；提供一键把收尾项加入范围 |
| 烧录台账/Excel 等外部产物 | 烧录记录仍写 `flash_records(run_id)`；丝杆类按 `${sn}.xlsx` 命名的本地 Excel 可能被后一次局部写入部分覆盖（已有覆盖风险），合并报告需记录各单元格/数据来源运行或把局部写入视为整表重生成；不能用局部补测默认承诺 Excel 整表可追溯，需列为专项规则 |

> 补充关于 Excel：探索确认 `write_excel` 对同名文件按区域增量写入（`excel_table.py:41-267`），丝杆脚本路径常为 `光栅尺数据/${sn}.xlsx`。若补测只写后半段单元格而跳过前半段，本地文件可能混有上一轮旧值；Hub 附件又是按运行快照归档。实施局部补测时应要求：涉及 Excel 报表产物的项要么整段成组执行，要么写入前清理/重建目标区域并记录来源 run。此点建议纳入预检规则。

## 8. 测试与验收计划

沿用 pytest（后端 TestClient + 模拟协议）与前端契约测试：

1. **API 与权限**
   - 操作员可发起允许的 `from`；无权限调用 `only/selected/inherit` 返回 403。
   - 跨工位/同链已有 RUNNING 返回 409；过期/篡改 `plan_id` 或伪造变量值被拒绝。
2. **范围执行与旧结果隔离**
   - `from`：前序已通过项不重跑（可用设备动作计数断言），目标及后续执行；范围外 `test_items` 不被置 FAIL。
   - `only`：只执行一项，子报告 PASS，但 `/chain` 返回 `INCOMPLETE` 与正确未测数。
   - 链结论按 `chain_seq` 取最新：第 8 项先 FAIL 后 PASS 再 FAIL 时，链结论分别为 FAIL →（其它项补齐后）PASS → FAIL。
   - 原 `reports` 行与 `report_json` 字节级不变；FPY 不随补测 PASS 改变。
3. **变量与控制流**
   - 缺 `save_as` 变量时预检 `blocking_issues` 非空且 `/partial` 拒绝直接开跑；`include` 自动按依赖顺序先跑生产者再跑目标。
   - 继承变量由服务端从历史 `context_json` 注入，浏览器传额外变量名不会生效。
   - v1 与 v2 分别覆盖 condition 未走分支不误跳、loop 多轮目标不误跳后续迭代、parallel/subflow 上下文可用。
4. **清理、停止与恢复**
   - 补测项重试/失败仍执行该项 `cleanup_actions`；整轮结束执行 `finish_actions`。
   - 补测中 stop：当前项 FAIL，未开始项不覆盖链上原 PASS，链仍 FAIL。
   - 前端刷新后通过 `/api/test-runs/active` 与 `/chain` 恢复局部补测轮询和链视图。
5. **前端与端到端**
   - `npm run typecheck` / `npm run build` 通过，`tests/test_frontend_backend_contract.py` 通过。
   - 扩展 `blackbox_test/run_ui.py` 或类似 Playwright/CDP 流程：构造第 2 项失败停止 → 点 `从当前项继续` → 预检确认 → 轮询完成 → 横幅 PASS 与报告链展示；再验证 `只测一项` 显示“尚未闭环”。

## 9. 分期落地建议

- **第一期（MVP，覆盖主诉求）**
  - 线性 v1 与基础 v2 包装控制流范围执行；`only/from/selected`；服务端范围计划与变量静态检查 + `include` 前置闭包；设备在线/Alarm/回零只读预检 + 人工安全勾选。
  - 方案 A 前端入口 + 预检确认弹窗 + 链有效结果视图；PARTIAL 报告与根报告并存；FPY 按根报告；补测链次数上限。
  - 按已确认需求，操作员默认可执行 `only/from/selected`，统一走预检与安全确认。
- **第二期（生产追溯闭环）**
  - MES `supersedes/合并结论` 规则与开关、Hub 按链去重统计、`context_json` 继承白名单策略完善、收尾协议连接预热校验。
- **第三期（按使用反馈增强）**
  - A 方案上的可展开“多选模式”（吸收方案 B）、v2 复杂分支目标预览增强、按流程声明 `partial_requires`（固定前置测试项组）和 Excel 分组重生成策略。

## 10. 已确认的业务决策（实施定稿）

1. **权限**：已按用户确认落地——操作员默认可执行 `only/from/selected`，不额外要求工程师角色。
2. **MES 口径**：根 FAIL 报告已上传 MES 后，MES 是否支持按 SN+流程覆盖结论，或按 `supersedes_report_no` 接收补测闭环报告？若暂不支持，第一期是否默认“补测闭环只更新本地，人工确认后再上传/导出”？
3. **次数限制**：已落地为不占整机 `max_retests` 次数，每条链局部补测上限默认 10 次（设置键 `partial_retest_limit`）。
