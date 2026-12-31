# 控制流与图形编辑器开发说明

## 1. 为什么使用 v2 控制流

v1 是线性测试项数组，只适合按顺序执行。v2 在不改变 SN、报告、协议和 MES 体系的前提下，增加：

- `condition`：条件判断和 TRUE/FALSE 分支；
- `parallel`：多分支并行执行；
- `loop`：固定次数和 while 循环；
- `subflow`：可复用子流程；
- `test`：原有测试动作，作为控制流叶子节点。

v2 使用递归结构，而不是允许用户任意画边。这样执行语义明确，能够检查非法引用、循环调用、嵌套深度和迭代上限。

已有 `schema_version: 1` 脚本继续走原线性执行器，不需要迁移。图形编辑器修改老脚本时会规范化为 v2。

## 2. 顶层结构

```json
{
  "schema_version": 2,
  "name": "复杂产品测试",
  "product_model": "PRODUCT-200",
  "variables": {"expected_version": "1.0.0"},
  "subflows": {},
  "steps": []
}
```

- `variables`：主流程初始变量。
- `steps`：主流程节点数组。
- `subflows`：子流程 ID 到定义的映射。
- `finish_actions`（可选）：流程级运行收尾动作数组，整场运行结束后执行（见 3.6）。
- 所有节点具有唯一 `id`、`name` 和 `on_fail`。
- 编译器最多接受 500 个节点、6 层结构嵌套、6 层子流程调用。

## 3. 节点类型

## 3.1 测试节点 `test`

```json
{
  "type": "test",
  "id": "voltage",
  "name": "电压检查",
  "protocol": "simulator",
  "timeout_ms": 5000,
  "retries": 1,
  "on_fail": "stop",
  "actions": [
    {"type": "request", "data": "AT+VOLTAGE?", "save_as": "voltage"},
    {"type": "assert", "actual": "${voltage}", "operator": "between", "expected": [11.5, 12.5]}
  ]
}
```

动作类型和断言操作符与 v1 完全一致（含 `read_signals` 读取设备信号、`flash` 固件烧录动作，见 [固件烧录框架开发说明](FIRMWARE_FLASH.md)；`print` 打印变量、`confirm` / `input` 人工确认 / 人工输入数值见下文）。`retries` 是失败后的额外重试次数，报告中的 `attempts` 包含第一次执行。

**屏蔽测试项**：`test` 节点可加 `"disabled": true`（页面上的「屏蔽此项测试」）表示临时跳过这一项：执行器不跑动作、不暂停、不打开它的通讯/烧录连接，也不参与成败判定；运行详情和报告里该项 `status` 为 `SKIP`、`skipped: true`，报告 `summary` 单列 `skipped`（`total` 只统计 `passed + failed`）。循环里每轮、并行分支/子流程里每次执行都按实际路径各记一条 SKIP。编译器只接受布尔值，`false` 会被去掉；全部 `test` 节点都屏蔽时运行判 FAIL（提示「没有执行任何测试项（全部测试项都已屏蔽）」），避免空跑合格。老化流程直接忽略屏蔽项。

**失败后询问是否重测**：`test` 节点可加 `"retry_ask": true`（页面上的「失败后询问是否重测」）：本项断言/执行失败时执行台弹窗「测试项失败，是否重测？」，操作员点「重新测试此测试项」整项从第一个动作重跑（次数不限，由人判断），点「继续后续测试」本项记失败但后续测试项照常执行（覆盖本项 `on_fail=stop`），点「不重测，停止后续 / 不重测，继续」按失败收场走 on_fail。勾选后自动重试（retries）不再生效——每次失败都问人；重测次数随 `attempts` 落库可追溯，打印输出留「人工确认·重测」痕迹。弹窗不设超时（操作员就在现场）；终止测试随时可退出。v1 步骤与 v2 控制流 `test` 节点执行同一套逻辑（v2 的 `ControlFlowRunner._execute_test` 同样支持 `retry_ask`、弹窗「重新测试此测试项」和弹窗里的设备诊断快照；选「继续后续测试」时还会覆盖外层条件/循环/并行/子流程节点的 `on_fail=stop`，后续节点继续执行）。编译器只接受布尔值；老化流程勾选直接拒绝（无人值守没人点）。

**失败后询问是否继续后续测试**：生产执行台发起运行时会带 `ask_on_fail: true`；未勾 `retry_ask`、`on_fail=stop` 的测试项失败且后面还有测试项时，执行台弹窗「测试项失败，是否继续后续测试？」，操作员选「继续后续测试」本项记 FAIL、后续测试项照常执行，选「停止后续测试」按原 `on_fail=stop` 记后续项未执行。整体运行只要出现过 FAIL 项仍判不合格；该弹窗不设超时，**通过接口直接发起且未带 `ask_on_fail` 的运行（含单步调试、老化）不会弹窗**，保持原失败即停行为。

**屏蔽单个动作**：`actions` 里的动作也可加 `"disabled": true`（v1/v2 编辑器动作行上的 ⊘ 按钮，行内加「已屏蔽」胶囊并划线淡化）：执行器跳过这个动作——不执行、不占通讯与测试项超时预算，其余动作照常；运行/调试面板的打印输出里留一行「`<动作类型> 动作已屏蔽`」。中止/取消检查在跳过判断之前，屏蔽动作的项照样能被「中止」立即打断。被屏蔽的动作仍参与编译期字段校验（屏蔽是“暂时不执行”，取消屏蔽后要立即可用）；`disabled` 同样只接受布尔值。

断言的 `actual`/`expected` 与条件节点的判断值都支持两种变量写法：`${voltage}` 模板，或裸路径 `voltage`、`flash_result.ok`——裸路径在能解析为上下文变量时按变量取值，解析不到时按字面量处理（例如期望值 `PASS`、`1.0.0` 不受影响）。

**文本提数 `extract`**：设备应答是带前缀的文本（如无线探针模块回的 `V3.85`）时，数值断言和老化曲线都用不上——用 `extract` 按正则把数取出来存进变量：

```json
{"type": "request", "data": "Q", "save_as": "reply"},
{"type": "extract", "source": "${reply}", "pattern": "V([\\d.]+)", "variable": "voltage"},
{"type": "assert", "actual": "${voltage}", "operator": "between", "expected": [3.6, 4.2]}
```

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `source` | 是 | 要查找的文本：`${变量名}`、裸变量路径或混排文本（取值规则同「打印变量」）；对象整体转成 JSON 文本再查找。`${}` 里是不存在的变量时直接判失败 |
| `pattern` | 是 | 正则表达式（Python `re` 语法），取文本中第一处匹配 |
| `variable` | 是 | 结果存进这个变量，后面的动作用 `${变量名}` 引用 |
| `group` | 否 | 捕获组序号（0 = 整个匹配）或命名捕获组的名字；不填 = 第 1 个捕获组，正则里没有圆括号时取整个匹配 |
| `value_type` | 否 | `auto`（默认）：像数字的文本转成数值（`3.85` → 3.85、`12` → 12），其余保持文本；`number`：必须是数值，否则测试项失败；`text`：一律保持文本（纯数字的编号如 `007` 要保留原样时用） |
| `default` | 否 | 没匹配到时存的值（可含 `${变量}`）；不填则没匹配到按测试项失败处理——实测值是原文（超过 200 字符只留开头），期望值是正则 |

保存时校验正则合法、捕获组在范围内，并拦下回溯量会失控的写法（`utils.regex_backtracking_risk`，与 SN 规则、断言、设备信号同一套检查，怎么判见下面「正则回溯检查」）。`extract` 存的变量会出现在老化任务「监控变量」的候选里。

`assert` 的 `regex` 期望值走同一道回溯检查。执行时，实际值超过 5000 个字符的不做正则匹配（按“断言数据无法比较”失败）：要检查长文本，先用 `extract` 取出要看的片段再断言。

**正则回溯检查**（`utils.regex_backtracking_risk`、`regex_safe_length`、`regex_within_limit`）：正则引擎走不通会退回去换一种匹配长度重来，写法不巧时组合数会爆炸；而 Python 的 `re` 没有超时，匹配期间还占着 GIL，卡的是整个服务（连健康检查都不响应）。检查分两层：

- 指数级的直接拦：嵌套的可变长度重复（`(a+)+$`、`(\d+\.?)+`），以及重复的内容里几个分支能匹配同样的字符（`(?:aa|a.)*`——50 个字符实测就要 4 秒）。
- 其余的按最坏回溯量估算，在 5000 个字符上超过预算（3×10⁷）才拦。相邻且能匹配同样字符的可变长度片段会相乘：`a*a*b`、`.*\d+x`、`\d+\s*\d+`、`a?a?a?…`、反向引用 `(a*)\1`；不锚定时再乘一个起始位置数。首字符不重叠的相邻片段（`\d+\s+\d+`）不相乘。所以 `^\d+\s*\d+$`、`SN\d+.*x`、`\d?\d?` 都不拦；`(\w+)\d+$`、`^a*a*a*b` 会被拦，看着很正常的 URL 正则 `^(?:https?://)?[\w.-]+(?::\d+)?(?:/\S*)?(?:\?\S*)?(?:#\S*)?$` 也会（三个 `\S*` 都能匹配 `?` 和 `#`，实测 800 个字符 0.4 秒、按三次方涨）。被拦时让相邻片段能匹配的字符不重叠（如 `(?:/[^?#]*)?(?:\?[^#]*)?(?:#.*)?`），或在开头加 `^`。
- 升级前存下来的正则：断言、`extract`、设备信号、SN 校验在匹配前都会看一眼这个正则的安全长度。指数级的不匹配；回溯量偏大的只在安全长度以内匹配，文本再长就按各自的失败处理并说明原因。SN 规则在 128 个字符以内也收不住回溯量时（指数级的写法、大量可选片段等），扫码与老化校验返回 500「SN 校验规则有回溯风险」，要去系统设置里改规则。没有回溯风险的写法不受影响，`extract` 和信号也不限制文本长度。
- 估算偏保守：只看首字符，不看引擎的实际优化。放行的写法实测最坏卡 0.6 秒，被拦的写法在安全长度以内最坏 1.3 秒，之后自己恢复。

**读取设备信号 `read_signals`**：把设备对外可读的测点（机械坐标、工件坐标、主轴、探针电压、诊断限位等）一次读出来存进 `${signals.键名}`，不用手写 `save_as` 和点路径。信号目录来自协议内置（目前 Carvera 83 个）+ 通讯配置页为该通讯项定义的自定义点表：

```json
{"type": "read_signals", "signals": ["mpos_x", "mpos_y", "wpos_x", "spindle_rpm", "probe_voltage"]},
{"type": "assert", "actual": "${signals.mpos_x}", "operator": "between", "expected": [-2, 2]}
```

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `signals` | 是 | 信号键名数组（1~64 个，重复项自动去掉）；键名必须在该测试项的通讯项目录里存在（内置 + 自定义点表），保存流程时校验 |

- 执行时按来源分组：同一个 `status` / `diagnose` 操作或同一条自定义指令在一次读取里只查一次；结果写进运行上下文的 `signals` 字典，后续测试项可以继续用（值为最近一次读取，重新读取覆盖）。
- 自定义点表在「通讯配置 → 设备信号（点表）」维护：`request` 发一条指令（文本 / HEX）或 `execute` 一个设备操作，再按 `path`（点路径，列表下标用数字）或 `regex`（捕获组）取值；`type` 为 `auto` / `number` / `text`。点表随通讯项保存，流程里勾选即用。
- 读取失败（信号不存在、路径/正则取不到、数值转换失败）按该测试项失败处理，错误里带信号中文名和设备响应预览。
- 老化任务的「监控变量」候选会自动带上 `signals.<键名>`，可直接画曲线或做停止条件；流程编排页的「＋变量」下拉可以点选流程变量、已读取的设备信号和 `last_response`，不用手写变量名。

**计算表达式 `calc`**：把几个变量/读数自动算成新数值存进变量，配合 `assert between` 自动判定（例如多次校准极差、两次读数回差），不用人工心算或另填差值：

```json
{"type": "calc", "variable": "tlo_range", "expression": "abs(${cal1.tool.tlo} - ${cal2.tool.tlo})"},
{"type": "assert", "actual": "${tlo_range}", "operator": "between", "expected": [0, 0.015]}
```

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `variable` | 是 | 计算结果存入的变量名（数值） |
| `expression` | 是 | 纯数学算式：变量写成 `${变量名}`，支持 `+ - * / // % **`、括号与函数 `abs / min / max / round / sqrt`；不允许任意函数调用或属性访问（编译期用 AST 白名单校验） |

**可选人工输入 `optional_if_set`**：`input` 动作可加 `"optional_if_set": true`——执行时如果目标变量已被前序动作（如 `extract` 从 SN 自动提取）赋了非空值，就跳过弹窗直接使用；变量为空/不存在时才弹窗让员工补录。适合“优先自动推导、推导不出再人工兜底”的字段（如无线探针地址、机器编号后 6 位）。

**探针地址分配 `probe_alloc`**：给 Carvera 无线探针自动分配配对地址——取 SN 中 **R 后 7 位**（前 2 位批次号 + 后 5 位产品序列号），批次取非零数字（`01`/`10` 都取 `1`），5 位序列号去掉一个 `0` 得 4 位，按顺序拼成 5 位主候选地址（如 `A1SA012601R0100017` 的 `0100017` → `1`+`0017` = `10017`；批次 `10` 的 `1000017` 同理得 `10017`）。排除 0/0xFFFF 及字节 `0x0A/0x0D/0x23`，查 `probe_addresses` 台账防重复：同 SN 复用已登记未被他占的地址；主候选被其它 SN 占用或含禁用字节时，依次用同 7 位其它按序 5 位组合、SN 哈希候选和 `10000~65534` 空闲扫描兜底，**绝不与其它 SN 共用地址**；地址写入 `variable`、分配明细存 `save_as`，供后面的设备操作（`M470` 写地址、`M471` 配对）使用；Excel 表格（`flow_table` 详细格式）同样支持该动作的导出与导入：

```json
{"type": "probe_alloc", "variable": "probe_address", "source": "${sn}", "save_as": "probe_alloc_detail"}
```

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `variable` | 是 | 分配到的地址存入的变量名 |
| `mode` | 否 | 目前仅 `batch_serial_drop_zero`（R 后 7 位批次非零位+序列去一零），缺省即它（兼容旧值 `last6_drop_zero`，运行时同样按新规则执行） |
| `source` | 否 | 自定义 SN 来源（`${变量}` 模板），缺省用本次运行的 SN |
| `save_as` | 否 | 分配明细（候选、台账命中与否等）存入的变量名 |

**打印变量 `print`**：把变量当前的值记到该测试项，不改变任何判定；单步调试的“打印输出”、执行台的测试项和报告里都能查看：

```json
{"type": "request", "data": "AT+VOLTAGE?", "save_as": "voltage"},
{"type": "print", "value": "${voltage}", "label": "电源电压"},
{"type": "assert", "actual": "${voltage}", "operator": "between", "expected": [11.5, 12.5]}
```

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `value` | 是 | `${变量名}` 模板、裸变量路径（如 `flash_result.ok`）或固定文本，取值规则同断言的 `actual`；对象和数组整体转成 JSON 文本。`${}` 里是不存在的变量时记为“未定义的变量”，不算失败 |
| `label` | 否 | 显示名，不填用表达式原文 |

每条输出是 `{label, value, attempt}`（`attempt` 是这一步第几次尝试），追加在测试项的 `prints` 里——运行详情、报告和老化的轮次明细都带。单条超过 4000 字符只保留开头并注明原长度。要看断言那一刻的值，把 `print` 放在断言**之前**：断言失败会中断后面的动作，而失败之前打印的内容都会保留。

**人工确认 `confirm` / 人工输入数值 `input` / 摄像头实时画面 `camera_view`**：有些项目机器判不了，要员工看一眼、听一下，或者把外部仪表的读数填进来。运行到这三种动作时**执行线程停下、执行台弹窗**，员工处理后经 `POST /api/test-runs/{run_id}/interaction` 受理才继续（见 [接口参考 §9](API.md)）：

```json
{"type": "send", "data": "AT+LED=RED,BUZZ=ON"},
{"type": "confirm", "message": "**红灯已亮、蜂鸣器已响**，请确认后继续", "detail": "目视红灯是否常亮、蜂鸣器是否持续发声；点【确认继续】才执行后面的动作。", "timeout_ms": 60000},
{"type": "input", "message": "请输入外部仪表读到的电压", "variable": "cal_voltage", "unit": "V",
 "min": 0, "max": 100, "send_data": "AT+CAL=${cal_voltage}\r\n"},
{"type": "input", "message": "探针前端激光点可见？", "variable": "judge_laser", "min": 0, "max": 1},
{"type": "assert", "actual": "${judge_laser}", "operator": "equals", "expected": 1},
{"type": "camera_view", "message": "请观察摄像头实时画面：四角无虚焦、无污点后点确认",
 "host": "", "timeout_ms": 120000},
{"type": "assert", "actual": "${cal_voltage}", "operator": "between", "expected": [0, 100]}
```

| 字段 | 适用动作 | 必填 | 说明 |
| --- | --- | --- | --- |
| `message` | 三个 | 是 | 弹窗上的提示文字；支持 `${变量名}`，弹窗显示动作执行那一刻的值（变量不存在时保留原文）。支持轻量高亮标记：`**强调**`（暖黄底纹加粗）和 `[颜色]文字[/颜色]`（颜色 `red` / `orange` / `yellow` / `green` / `cyan` / `blue`，闭合可简写为 `[/]`），人工确认 / 人工输入弹窗按纯文本分段渲染（不是 HTML / Markdown），未知或未闭合的标签原样显示 |
| `detail` | 三个 | 否 | 弹窗默认折叠的详细说明（≤2000 字，超出或非文本保存时报错），支持 `${变量名}` 与同款高亮标记；弹窗里点「查看详细说明」才展开。流程编辑器在人工确认 / 人工输入表单提供「折叠详细说明」输入框；Excel 详细格式放在「动作参数(JSON)」列往返。前端人工确认 / 人工输入弹窗渲染高亮，摄像头实时画面弹窗目前只原样显示 `message` |
| `timeout_ms` | 三个 | 否 | 1 ~ 3600000。填了：员工超时没操作，本测试项按失败处理（`人工确认超时（N ms 内无操作）`），有重试次数时每次重试重新弹一次；不填：一直等 |
| `variable` | input | 是 | 员工输入的数值存进这个变量，后面的动作用 `${变量名}` 引用；同时作为本测试项的“实测值”（报告里能对照仪表读数） |
| `unit` | input | 否 | 弹窗输入框旁显示的单位（如 `V`、`A`），仅用于显示 |
| `min` / `max` | input | 否 | 允许范围（十进制数值，`min ≤ max`）。超出范围的提交被拒绝（接口 422，弹窗提示后继续等）；保存时校验 `min` 不大于 `max` |
| `input_mode` | input | 否 | 弹窗形式：`yes_no` 是 / 否 两个按钮（「是」记 1、「否」记 0，等价于员工手输 1 / 0，后面的断言照常判断）；`number` 数值输入框；`text` 文本输入框（可输入字母+数字编号如 `WP10112601P03157`，不支持 `min`/`max` 数值范围，提交非空字符串最长 128 字符）。不写（或写 `auto`）由前端自动判断，规则见下文「是 / 否 按钮」；`yes_no` 时 `min` / `max` 必须包含 0 和 1 |
| `label` | input | 否 | 可选：输入值写入本项 `prints`（报告详情与 PDF/Excel 报告展示）时的显示标签，缺省用 `variable` 变量名（≤64 字符） |
| `send_data` | input | 否 | 下发命令模板（文本，支持 `${变量}`）。员工提交后按本测试项的通讯项立刻下发，下发格式 / 编码规则与 `send` 动作一致（动作上的 `send_mode` / `encoding` 等字段同样生效）。不填则只存变量，由后面的 `send` / `request` / `execute` 动作引用 `${变量}` 下发 |
| `host` | camera_view | 否 | 设备 IP / 主机名（支持 `${变量}`）。留空自动发现：通讯项 WiFi 配置里的地址 → 局域网 UDP 广播（3333 端口）。摄像头画面走设备的 WiFi 通道（`ws://IP:82/ws_video`，每帧一张 JPEG），与测试项的串口/仿真通讯互不影响；仿真通讯项弹窗显示占位动画，取不到 IP 显示提示让员工人工目视，都不会卡住流程 |
| `save_snapshot` / `filename` / `save_dir` / `snapshot_timeout_ms` / `snapshot_retries` / `snapshot_settle_ms` | camera_view | 否 | 员工点确认后后台自动抓一帧 JPEG 存到 `<data_dir>/camera_images/<SN后7位>_<item>.jpg` 并追加一条带 `snapshot` 路径的打印（供运行包随报告上传 Hub），不改变人工判定；`save_snapshot: false` 关闭，`filename`（支持 `${变量}`）/ `save_dir` / `snapshot_timeout_ms`（单次默认 8000）可覆盖。防丢图时序：前端确认前先关闭弹窗实时流（禁止自动重连）并等 500ms 再提交确认，后端非仿真再按 `snapshot_settle_ms`（默认 400ms，上限 3000）等设备释放上一观众会话后抓帧；连上后的握手/取流失败（会话抢占、设备断流、读帧超时）按 `snapshot_retries`（默认 2 次重试，上限 5，退避 800ms）重抓，TCP 未连上（`stage=connect`，单次连接超时上限 3s）不重试；同一测试项多个看图动作默认文件名自动加 `_v{动作序号}` 防覆盖。抓图失败只记打印、抓图全部耗时计入暂停预算不算测试超时也不计入项耗时 |
| `inspect` / `overrides` / `inspect_annotate` | camera_view | 否 | `inspect` 填算法 profile 名（如 `a1s_cam_1_clear`~`a1s_cam_6_chart`）或内联 profile 对象时：**实时画面弹窗下方显示「算法判定建议（实时参考）」面板**（用弹窗已拉到的帧每 2 秒调 `POST /api/camera-inspect-frame` 算一次，不另连摄像头抢流，显示建议正常/建议异常、实时帧率与逐项指标依据），供员工确认前参考；原确认、`input` 人工判定、`assert` 全不变。确认后抓帧保存时也对这张图跑一次建议并往 `prints` 写一条 `算法判定依据（仅供参考）`，照片照常上传 Hub。`overrides` 按检查项 name 覆盖阈值，`inspect_annotate` 控制是否在本机另存 `_annotated.jpg` 标注图（不上传 Hub）。详见 [CAMERA_ALGORITHM.md](CAMERA_ALGORITHM.md) |

执行语义：

- **是 / 否 按钮（`input_mode`）**：人工输入里常见的“……可见？正常吗？”这类是非题，弹窗不显示输入框，改成「否」「是」两个按钮，点「是」提交 `1`、点「否」提交 `0`——与员工手输 1 / 0 完全等价，变量、打印输出、断言、`send_data` 都不变。不写 `input_mode` 时前端自动判断（`frontend/src/lib/inputMode.ts`）：**允许范围恰好 `0 ~ 1`、没填 `unit`、提示文字以问号结尾**（结尾可以带“（1=是，0=否）”这类括注）才显示成按钮，其余一律是数值输入框——所以同样是 0~1 的测量值（如“径向跳动第 1 方位表读数（mm）”要填 0.37）只要提示不以问号结尾就不受影响。要强制某一种，在动作的「弹窗形式」里选「是 / 否 按钮」「数值输入框」或「文本输入框」（`input_mode: "text"`，提交字符串、去首尾空白、最长 128 字符，如探针激光刻字编号）。两个按钮都不自动获焦，回车、扫码枪的换行不会替员工选。
- **弹窗文案高亮**：`message` / `detail` 里的 `**强调**` 与 `[red]` / `[orange]` / `[yellow]` / `[green]` / `[cyan]` / `[blue]` 彩色加粗标签，由 `frontend/src/lib/promptFormat.ts` 解析成带固定色板样式的纯文本片段渲染（`{{ }}` 插值，不走 `v-html`，不会执行注入脚本），解析不了的标记按原文显示；人工确认 / 人工输入弹窗（`InteractionModal.vue`）支持，摄像头实时画面弹窗（`CameraLiveModal.vue`）只原样显示 `message`、不显示 `detail`。
- **等待时间不算设备耗时**：不计入测试项的 `timeout_ms` 时限，报告与运行详情里该项的 `duration_ms` 也不包含它（否则员工等几分钟，配置了几秒时限的测试项就被判超时了）。
- **弹窗里的设备诊断状态**：仅当测试项勾选了 `diagnostic_params` 且通讯项是 Carvera 协议时，`confirm` / `input` / `retry_ask` / `continue_ask` 弹窗等待员工期间，执行线程才用同一连接定时查询 `?`（status）与 `diagnose`，把解析结果作为 `diagnostics` 随交互描述带给前端（等待期间每秒刷新）；弹窗只显示并醒目高亮所勾选的诊断参数（基本控制 / 状态监测 / 设备信息三组里的选定项，默认展示第一个的当前值与提示，点击其他参数可切换）。未勾选任何诊断参数时**不查询设备、不下发 `diagnostics`、弹窗不显示设备诊断区**；非 Carvera 通讯项不显示该区域。读取失败只在面板里提示，不影响弹窗和流程。
- **终止**：弹窗上的「终止测试」或生产执行台的「停止测试」按钮（`POST /api/test-runs/{run_id}/stop`，设备动作异常时手动停止，弹窗没开着时也能停）让整次运行判 FAIL——`test_runs.error` 为 `操作员终止了测试`，正在执行的测试项 `message` 为 `操作员终止测试`，后面没轮到的项为 `操作员终止测试，本项未执行`，v2 里还开着的控制节点记为 `INTERRUPTED`。终止后**会生成不合格报告**（占一次复测次数，按工位策略自动上传 MES）。并行分支里一处终止，这次运行其余的弹窗一并终止（终止标记到运行收尾才清，还没走到弹窗的分支登记时直接按终止退出）。
- **留痕**：每次确认 / 输入 / 画面确认都记一条 `prints`——确认是 `{label: "人工确认", value: 提示文字}`，输入是 `{label: 动作 label（缺省为变量名）, value: 输入值}`，画面确认是 `{label: "摄像头画面", value: 提示文字}`；摄像头画面确认后自动抓的一帧另记一条 `{label: "自动抓图", value: …, snapshot: {path, filename, bytes}}`。`confirm` / `camera_view` 不改变任何变量，也不产生实测值。
- **输入值类型**：数值模式接口只认 JSON 数字，整数保持整数（填 `5` 下发就是 `5`，不是 `5.0`）；`input_mode: "text"` 时提交字符串（去首尾空白、非空、最长 128 字符），原样写入变量与 `prints`。
- **单步调试**：调试运行里同样弹窗（叠在调试窗口上面）；此时关闭调试窗口下发的 `stop` 也能中止它。
- **老化测试不支持**这三种动作（无人值守，通道会一直等）：`aging.extract_steps` 直接拒绝，提示另存一个不含它们的流程。

**蓝牙配网 `ble_provision`**：给带蓝牙的设备配 WiFi（走 BluFi 配网：BLE 扫描过滤 → GATT 连接 → DH 安全协商（共享密钥异或固定盐值后 MD5 派生 AES-128 密钥）→ 加密下发 SSID/密码 → 设置 STA 模式并触发连接 → 轮询连接状态）。与烧录动作同类（自带链路、不占测试项的通讯项），全自动无弹窗。**帧序号从 0x00 起逐帧递增、分片按 esp-idf 原版语义（每个分片帧数据区前 2 字节被设备跳过：首帧 = 总长小端 2 字节、中间帧 = 剩余长度占位；尾帧不带分片位原样拼接）、DH 用 1024 位**（A1S v0.0.13.0.0.9 真机实测：设备 DHM 模数上限 128 字节，2048 位会被设备拒绝，规约写 2048 位与固件不符）。**协议语义差异、真机踩坑全记录、故障排查表与推荐断言链见 [蓝牙配网标准化文档](BLUFI.md)**：

```json
{"type": "ble_provision", "ssid": "${wifi_ssid}", "password": "${wifi_pwd}",
 "device_name": "", "device_address": "", "save_as": "ble_result",
 "options": {"wifi_list": false, "scan_timeout_ms": 10000, "connect_timeout_ms": 10000,
             "negotiate_timeout_ms": 10000, "status_timeout_ms": 45000}},
{"type": "assert", "actual": "${ble_result.ok}", "operator": "equals", "expected": true}
```

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `ssid` | 是 | 要配的热点名，支持 `${变量}`；UTF-8 超 32 字节保存后运行时报错。与密码一样经协商密钥加密后才进 BLE 空口 |
| `password` | 否 | 热点密码（开放网络留空）。密码错误报「四次握手超时 / 握手超时」，SSID 不存在报「未找到 AP」，均为失败 |
| `device_name` / `device_address` | 否 | 按蓝牙名（精确）或 MAC 定位设备；都留空时自动扫描、取信号最强的 Makera 设备（蓝牙名前缀 `MK_`、`MAKERA_Z1_`、`Makera`，大小写不敏感）。填 MAC 跳过扫描直连。**广播名构成**（v0.0.13 固件，blob 扫串 + 真机核实）：`MK_` + config `wifi.machine_name`（产线机器名如 `Makera_A1SATC_0100017`，Windows 蓝牙列表显示 `MK_Makera_A1SATC_0100017`），未配置时回退默认名。精确名匹配按「广播名 = 目标名或以目标名结尾」判定——目标填配置机器名（不带 `MK_`）即可命中真机广播名；扫描不到时失败消息带上目标名 |
| `save_as` | 否 | 配网结果对象存进变量：`ok`、`message`、`sta_conn`（0 成功获取 IP / 1 失败 / 2 连接中 / 3 无 IP）、`sta_conn_text`、`op_mode`、`negotiated`、`device`（name/address/rssi）、`wifi_list`（开启 `options.wifi_list` 时）、`elapsed_ms` |
| `options.wifi_list` | 否 | 顺带让设备扫一遍热点列表放进结果（获取失败不拦配网） |
| `options.*_timeout_ms` | 否 | 扫描 / 蓝牙连接 / 安全协商 / 等待连上 WiFi 四个阶段的超时（毫秒）；总耗时封顶在测试项 `timeout_ms` 内，BLE 卡死按总预算强制判失败 |

工作站的蓝牙适配器要求与 bleak（Windows 走 WinRT）一致；执行进度写入测试项 `message`（`蓝牙配网：…`），前端轮询可见。固件错误码（规约 4.2.3）翻译成中文进失败消息，如 `WIFI_REASON_NO_AP_FOUND` → `未找到 AP（SSID 错误/信号弱/AP 关闭等）`。

**通讯项 `comm`（可选）**：`protocol` 是协议类型，`comm` 是这个测试项实际使用的通讯项名字（通讯配置页里的某一项）。不填或为空表示用该协议的内置通讯项（名字即协议类型，如 `serial`）；填了自定义通讯项（如 `serial_2`）则连接参数取它的配置，驱动仍按 `protocol` 类型创建。保存时校验：通讯项必须存在，且类型与 `protocol` 一致。

**动作里的数据转换（可选）**：`request` / `send` / `receive` 动作可以单独设置怎么转，不设置就沿用通讯项的配置（串口、CAN、TCP、WiFi、蓝牙、MQTT 使用通用编解码；仿真器只按文本应答，Modbus / J-Link / Carvera 走各自的设备操作）。

| 字段 | 适用动作 | 取值 | 说明 |
| --- | --- | --- | --- |
| `send_mode` | request / send | `config`（默认）/ `decimal` / `frame` / `text` / `json` | 下发格式。`decimal` 按 `codec.send_*` 打包；`frame` 由 `frame.fields` 组帧（此时不需要 `data`）；`text` / `json` 按该格式编码 |
| `codec` | 三个动作 | `{"send_type": "uint16", "send_byte_order": "big", "send_scale": 10, "receive_type": "int16", "receive_byte_order": "big", "receive_offset": 0, "receive_length": 0, "receive_scale": 0.1}` | 与通讯配置页同名的覆盖项，只写用到的键；运行时覆盖通讯项配置 |
| `frame` | send_mode=frame | `{"fields": [{"type": "hex", "value": "AA 55"}, {"type": "uint16", "value": "${cmd}"}, {"type": "int16", "value": 12.3, "scale": 10}, {"type": "checksum", "algorithm": "sum8", "from": 0}]}` | 字段表，从上到下拼成一条帧。字段类型：`uint8…float64`、`hex`、`checksum`（`algorithm`：`sum8` / `xor8` / `crc16_modbus` / `crc16_xmodem` / `crc16_ccitt_false` / `crc16_arc`）、`length`；`from` 指定校验/长度从第几字节算起；`value` 支持 `${变量}` |
| `receive_mode` | request / receive | `config`（默认）/ `decimal` / `fields` / `text` / `json` / `hex` | 响应解析。`decimal` 按 `codec.receive_*`；`fields` 由 `parse` 按字段拆分 |
| `parse` | receive_mode=fields | `{"header": "AA 55", "checksum": {"algorithm": "crc16_modbus", "from": 2, "offset": -1}, "fields": [{"name": "status", "type": "uint16"}, {"name": "voltage", "type": "int16", "scale": 0.1}]}` | 帧头或校验不符 → 测试项失败。字段的 `offset` 为绝对字节位置，留空表示紧接上一个字段；结果为 `{字段名: 数值, …, "raw_hex": "…"}` |
| `can_id` / `response_id` | CAN 协议 | 十进制或 `0x` 十六进制 | 仅 CAN：本动作的发送 / 响应仲裁 ID，留空用通讯配置 |

示例（结构化帧下发 + 按字段拆分）：

```json
{"type": "set", "variable": "cmd", "value": 1},
{"type": "request", "send_mode": "frame", "receive_mode": "fields", "save_as": "resp",
 "frame": {"fields": [{"type": "hex", "value": "AA 55"}, {"type": "uint16", "value": "${cmd}"}, {"type": "checksum", "algorithm": "sum8"}]},
 "parse": {"header": "AA 55", "fields": [{"name": "status", "type": "uint16"}, {"name": "voltage", "type": "int16", "scale": 0.1}]}},
{"type": "assert", "actual": "${resp.voltage}", "operator": "equals", "expected": 12.3}
```

`cmd = 1` 时发出 `AA 55 00 01 00`（累加和 `AA+55+00+01 = 0x100`，取低字节 `00`）；设备回 `AA 55 00 01 00 7B` 时解析为 `{"status": 1, "voltage": 12.3, "raw_hex": "AA 55 00 01 00 7B"}`。编辑器里的十六进制预览由 `POST /api/comm/frame-preview` 按同一套规则试算。

## 3.2 条件节点 `condition`

```json
{
  "type": "condition",
  "id": "version_gate",
  "name": "版本判断",
  "condition": {"actual": "${version}", "operator": "equals", "expected": "1.0.0"},
  "then": [],
  "else": [],
  "on_fail": "stop"
}
```

- 条件使用与测试断言相同的 `_assert()`。
- TRUE 执行 `then`，FALSE 执行 `else`。
- 条件为 FALSE 是正常控制结果，不是测试失败。
- 条件数据无法比较时，该控制事件为 FAIL。
- 控制事件记录实际值、期望值、选中分支和分支执行结果。

## 3.3 并行节点 `parallel`

```json
{
  "type": "parallel",
  "id": "parallel_checks",
  "name": "并行检查",
  "max_workers": 2,
  "branches": [
    {"id": "voltage_branch", "name": "电压分支", "steps": []},
    {"id": "firmware_branch", "name": "固件分支", "steps": []}
  ],
  "on_fail": "stop"
}
```

执行规则：

- 支持 2~8 个分支。
- `max_workers` 限制本节点的线程数（分支在各自线程中并发执行）。
- 正常失败时所有分支都会被等待，不强制终止慢分支；操作员终止测试或调试中止时，未开始的分支取消，运行中的分支在下一个动作边界 / sleep 分段立即退出。
- 每个分支使用深拷贝的变量上下文。
- 每个分支使用独立的协议实例，结束后独立关闭。
- 任一分支失败，则并行节点失败；父级的 `on_fail` 决定是否继续后续节点。
- 调试会话的变量快照与打印输出由锁保护，并行分支同时结束不会互相覆盖或让调试面板读到半截列表。

分支输出不会直接覆盖主流程变量，而是按分支 ID 隔离：

```text
${branches.voltage_branch.voltage}
${branches.firmware_branch.firmware}
```

**硬件安全**：并行不代表同一硬件可以并发访问。两个分支如果同时打开同一个 COM 口、CAN 通道或 J-Link，仍可能冲突。并行应优先用于相互独立的设备、网络服务或可以安全并发的仪器。SQLite 每个线程使用独立连接并设置 busy timeout。

## 3.4 循环节点 `loop`

固定次数：

```json
{
  "type": "loop",
  "id": "repeat_test",
  "name": "重复自检",
  "mode": "count",
  "count": 3,
  "max_iterations": 20,
  "break_on_fail": true,
  "steps": [],
  "on_fail": "stop"
}
```

While：

```json
{
  "type": "loop",
  "id": "while_test",
  "name": "条件循环",
  "mode": "while",
  "condition": {"actual": "${iteration}", "operator": "lte", "expected": 3},
  "max_iterations": 10,
  "break_on_fail": true,
  "steps": [],
  "on_fail": "stop"
}
```

- `count` 执行指定次数。
- `while` 在每次迭代前检查条件。
- `${iteration}` 从 1 开始，`${iteration0}` 从 0 开始。
- 最大迭代次数为 100，防止死循环。
- `break_on_fail=true` 时，某次迭代失败会停止循环。
- 设为 false 时会继续剩余迭代，但最终循环节点仍为 FAIL。
- 离开循环后恢复外层迭代变量，后续普通测试不会被误标为某次迭代。

## 3.5 子流程节点 `subflow`

定义：

```json
{
  "subflows": {
    "identity": {
      "name": "身份检查子流程",
      "steps": []
    }
  }
}
```

调用：

```json
{
  "type": "subflow",
  "id": "call_identity",
  "name": "调用身份检查",
  "subflow": "identity",
  "inputs": {"expected_sn": "${sn}"},
  "on_fail": "stop"
}
```

- 子流程可以在主流程或其他子流程中复用。
- 输入在父上下文中渲染，然后写入子上下文。
- 子上下文是深拷贝，变量修改不会直接污染父流程。
- 子流程协议连接与父顺序流程复用；并行分支则各自独立。
- 编译器拒绝不存在的引用、循环调用和超过 6 层的调用。

输出通过调用节点 ID 访问：

```text
${subflows.call_identity.device_sn}
```

## 3.6 流程级运行收尾 `finish_actions`

流程级的可选字段（v1 步骤式与 v2 控制流都有，不是节点）：整场运行结束——通过、失败、操作员终止、调试中止、执行异常都算——之后、关闭设备连接之前执行的一组动作。测试项自己的 `cleanup_actions` 是逐项兜底，这一组是整场最后再兜一次：某项的清理漏写、被设备忙拦住或没生效时，至少把主轴、激光模式、外部输出这类“不停会出事”的输出关掉。

```json
{
  "schema_version": 2,
  "name": "复杂产品测试",
  "finish_actions": [
    {"type": "execute", "operation": "spindle_off"},
    {"type": "execute", "operation": "laser_exit", "comm": "carvera_main"},
    {"type": "execute", "operation": "raw", "params": {"command": "M852"}, "disabled": true}
  ],
  "steps": []
}
```

取值：

- **不写该字段**：流程里有 Carvera 测试项时执行默认三条 `spindle_off`（M5）/ `laser_exit`（M322）/ `ext_out_off`（M852），通讯项取第一个 Carvera 测试项的 `comm`（没写就是内置项 `carvera`）；没有 Carvera 测试项则什么都不做。
- **`[]`**：运行结束什么都不做（显式关闭）。
- **动作数组**：每条是普通动作对象（与 `cleanup_actions` 同构，可用全部动作类型），可带 `"comm"` 单独指定通讯项；`disabled: true` 的跳过。

编译校验（`compiler._validate_finish_actions()`，v1 的 `compile_script()` 与 v2 的 `compile_control_script()` 都调用）：必须是数组、最多 20 条、每条经 `_validate_action()` 校验字段与参数，显式写的 `comm` 必须存在；`confirm` / `input` / `camera_view` 这类交互弹窗动作不允许（整场结束时自动执行，没人守着弹窗）。固件烧录 / 蓝牙配网编译器不拦，但编辑器的添加菜单不提供（耗时长，不适合放在收尾里）。

执行（`TestExecutor._run_finish_actions()`，在 `_run_safely()` 的 `finally` 里、关闭连接之前；此时运行状态仍是 RUNNING，工位仍被占用）：

1. 只用本次运行已经建立的连接：按通讯项查本次运行的协议缓存，运行没用到（Carvera 测试项都被屏蔽 / 没轮到就终止）或设备没连上的通讯项不临时建连，对应动作记「未下发」。
2. 连接先进入收尾保护（`begin_cleanup()`），过一遍**收尾屏障**（`CarveraProtocol.settle_device()`，最多 30 秒；操作员终止 / 调试中止的运行 `hard=True`，等满仍不停可升级急停）。
3. 逐条执行，每条单独限时 10 秒（`FINISH_ACTION_TIMEOUT_MS`）、单独 `try/except`，一条失败不影响其余。模板变量只有流程变量与内置变量（`sn` / `station` / `operator` / `run_id` / `product_model`），没有测试过程中产生的变量——收尾动作里不要引用 `${测试变量}`。
4. 结果追加到**最后一个执行过的测试项**的 `prints`：`运行收尾：已执行：关主轴 M5 / 退出激光模式 M322 / …`、`运行收尾第 N 个动作未成功` 或 `未下发：…`；屏障等过设备时另有一条 `设备落定：…`。一条测试项都没执行过时只写日志。

## 4. 失败作用域

每个序列都在当前层级处理 `on_fail`：

- `stop`：停止当前序列后续节点。
- `continue`：记录失败并继续当前序列。
- 并行分支的失败在分支内部处理后，再汇总到并行节点。
- 子流程失败后，由调用节点的 `on_fail` 决定主流程是否继续。
- 循环是否继续剩余迭代由 `break_on_fail` 决定。
- 测试项全部通过但控制事件 FAIL、RUNNING、INTERRUPTED 或运行存在系统错误时，最终报告仍为 FAIL。

未选中的条件分支、未发生的循环迭代和停止后未执行的节点不会伪造测试记录。

## 5. 报告结构变化

### 5.1 `test_items` 新字段

- `item_id`：一次实际执行的唯一 occurrence ID。
- `node_id`：脚本中的逻辑节点 ID。
- `path`：完整执行路径，包含分支、子流程和迭代。
- `iteration`：当前迭代次数，非循环项为 NULL。

示例：

```text
root/version_gate.then/count_loop[2]/count_test
root/parallel_checks.voltage_branch/voltage_test
root/call_identity<identity>/identity_test
```

因此同一个测试节点循环执行多次时，每项都独立保存，不会覆盖。

### 5.2 `control_events` 表

记录控制节点，而不是把条件 FALSE 当成测试 FAIL：

- `node_id`、`node_name`、`node_type`；
- `path`；
- `status`：RUNNING、TRUE、FALSE、PASS、FAIL、INTERRUPTED；
- `details_json`：条件结果、并行分支、迭代明细、子流程输入等；
- `started_at`、`finished_at`。

运行 API 的 `controls` 和报告 JSON 的 `controls` 都来自该表。MES 完整报告也会包含这些字段。

### 5.3 数据库迁移

启动时自动：

- 给旧 `test_items` 添加 `node_id`、`path`、`iteration`；
- 回填旧记录的 node_id/path；
- 创建 `control_events`；
- 保留旧 v1 脚本、运行和报告。

## 6. 流程编辑器前端

### 6.1 技术栈

整个前端为单页 Vue 应用。流程编排页提供**四种编辑模式**，共享同一份草稿（互斥挂载，任一时刻只渲染一个；默认跟随流程格式：步骤式 v1 进列表、控制流 v2 进大纲，手动切换后本次会话内记住）：**步骤列表**（`StepListEditor.vue`）、**大纲树**（`OutlineEditor.vue`）、**流程图时间线**（`FlowTimelineEditor.vue`，v2 的默认模式——垂直时间线替代早年的 Vue Flow 画布与纯大纲树：连线自动生成、位置自动布局、卡片就地编辑，兼得图形直观与大流程性能）和 **JSON**（CodeMirror）：

- Vue 3（组合式 API + `<script setup>`）；
- TypeScript；
- Vite；
- `codemirror` + `@codemirror/lang-json` + `@codemirror/theme-one-dark`（JSON 编辑模式）；
- `vue-router`（hash 路由）。

Node.js 只用于开发构建，正常运行不需要 Node.js。

### 6.2 专用编辑面板

- 条件节点分别显示 TRUE/FALSE 分支，可添加测试、条件、并行、循环或子任务。
- 循环节点提供固定次数/while、最大迭代次数、失败中断开关和循环体节点添加器。
- 并行节点可编辑分支名称和 ID、调整展示顺序、增删分支，并在每个分支内嵌套任意节点。
- 子任务调用节点可直接跳转到被引用子任务；工具行可新建或删除子任务，删除前检查所有嵌套引用。

### 6.3 源文件

```text
src/testsystem/frontend/src/flow/
├── StepListEditor.vue   步骤列表模式（v1 默认）：步骤折叠卡片、就地编辑、v2 只列顶层节点
├── OutlineEditor.vue    大纲树编辑器：行扁平化、折叠/展开、行间插入线、拖拽排序与移入容器、快捷键、搜索、子任务管理、流程摘要、测试项模板入口、V2 简易/专家模式
├── FlowTimelineEditor.vue 流程图时间线编辑器（v2 默认）：垂直时间线 + 分支泳道，卡片内嵌 Inspector 就地编辑，编译报错可点击定位
├── TimelineNode.vue     时间线节点卡片组件
├── TimelineInsert.vue   时间线插入线组件（添加测试项 / 选节点类型）
├── TimelinePalette.vue  时间线节点调色板
├── timelineCtl.ts       各时间线组件共享的控制器（滚动/定位等）
├── OutlineActionList.vue 大纲内动作列表：单实例 ActionFields、任意位置插入/复制/删除动作
├── StepTemplateWizard.vue 测试项模板向导（选模板填关键输入生成测试项，仅 V2 使用）
├── templates.ts         常用测试项模板定义与生成
├── sentence.ts          测试项/控制节点“一句话摘要”（.outline-sentence 摘要行）
├── actionText.ts        动作一行摘要（列表/时间线的动作摘要与长流程性能优化）
├── outlineState.ts      折叠/动作展开状态（模块作用域，编辑器互斥挂载切换后不丢）
├── JsonFlowEditor.vue   JSON 编辑模式（CodeMirror 6，防抖实时解析写回草稿）
├── Inspector.vue        右侧详情面板（五类节点属性表单；动作折叠/插入/复制；simple 模式隐藏高级字段）
├── FinishActionsEditor.vue 流程级运行收尾动作（finish_actions）编辑器：行内展开、单动作通讯项、屏蔽/上下移/复制
├── ActionFields.vue     全部 17 类动作参数表单（含 Modbus/J-Link/Carvera 具名参数、动作级数据转换、CAN ID、烧录变量；simple 模式隐藏高级项）
├── SignalSelector.vue   「读取设备信号」动作的信号勾选（内置 + 自定义点表）
├── VariablePicker.vue   变量选择下拉（流程变量 / 设备信号 / last_response）
├── DiagnosticParamsPicker.vue 人工弹窗设备诊断参数勾选（整个/分组/单个）
├── CodecFields.vue      十进制转换设置（数值类型 / 字节序 / 缩放，响应方向含偏移与字节数）
├── FrameFieldsEditor.vue 结构化帧字段表编辑 + 十六进制实时预览
├── ParseFieldsEditor.vue “按字段拆分”规则（帧头 / 校验 / 字段表）
├── CommItemPicker.vue   测试项的通讯项选择（下拉 + 摘要 + 跳转通讯配置 / 就地新建）
├── AssertionFields.vue  条件/断言字段组
├── JsonField.vue        JSON 编辑框（保留非法输入态）
├── DecimalListInput.vue 十进制列表输入
├── TypeAdder.vue        类型浮层菜单（Teleport + fixed；节点/动作类型一次点击添加）
├── typeMenu.ts          TypeAdder 共享的“同一时刻只开一个菜单”状态
├── model.ts             AST 创建、规范化、路径读写、插入、删除、重排、移动、递归复制、搜索条目
├── preview.ts           previewTestNodes 展开全部测试节点（预览/计数）；previewRunTestNodes 按运行 controls 隐藏已判定条件未走分支下的测试节点（生产页补齐行用）
└── types.ts             v2 类型、节点/动作/操作符标签
```

构建产物（Vite 双入口输出，随 wheel 发布）：

```text
src/testsystem/static/
├── index.html           终端界面入口
├── hub.html             主数据服务端控制台入口
└── assets/index-[hash].js / index-[hash].css 等
```

产物随源码提交并打入 wheel，产线无需执行 npm。

### 6.4 编辑器组件职责

- `OutlineEditor.vue`：维护当前子任务、选中路径和折叠状态；按折叠状态把递归树摊平成可见行数组（纯遍历零拷贝），行的增删移动都是 `model.ts` 的不可变路径更新，经 `change` 事件把完整草稿回写父页面。每个序列边界都有细插入线（`＋` 直接插测试项、`▾` 选节点类型，也是精确拖放目标）；行内 ↑↓ 同层移动、`⧉` 递归复制、删除；双击名称 / `F2` 就地重命名；键盘 `Enter` 下方插入、`Ctrl+Enter` 插入容器首个子组、`Ctrl+D` 复制、`Delete` 删除、`Alt+↑/↓` 移动、`↑/↓` 切换选中、`Esc` 取消；工具行搜索按名称 / 动作 / 条件定位。HTML5 拖拽排序，拖到组头（TRUE/FALSE/分支/循环体）追加进组、拖到容器行进第一个子组、拖到叶子行插到其后、拖到插入线落到该位置。V2 模式额外显示每行下方自然语言摘要、工具行「流程摘要」面板（点击条目跳转）、「＋ 测试项模板」向导入口，以及「简易 / 专家」模式切换（localStorage 记忆，仅 V2 生效；`simple` 通过 props 传给 Inspector/OutlineActionList/ActionFields 隐藏未改动的高级字段；诊断参数选择器与已填写的超时/重试、烧录配置等始终显示）。专家模式下自动关闭并隐藏流程摘要/节点摘要行；工具行收成单排（添加节点、测试项模板、搜索 / 右侧：子任务切换、流程摘要、简易/专家、⋯ 菜单里的展开收起与快捷键说明）；未选中节点时不渲染右侧详情面板，选中后才展开并显示好读的节点位置路径（如“主流程 / 第 1 项”），行内操作按钮在 hover/选中时浮出。
- `StepListEditor.vue`：步骤列表模式；工具行「＋ 添加节点」菜单与每条步骤插入线的 `＋ / ▾` 都可插入测试项、条件、并行、循环、子任务（与大纲相同的 `prepareNodeForInsert`）；控制节点在列表里显示摘要，点击行切到大纲或流程图编辑结构。长流程性能：动作默认只渲染一行摘要（`actionText.ts`），点开才创建 `ActionFields` 表单（同一时刻只渲染一个），步骤卡片用 `v-memo` + `content-visibility: auto`。
- `FlowTimelineEditor.vue`（+ `TimelineNode.vue` / `TimelineInsert.vue` / `TimelinePalette.vue` / `timelineCtl.ts`）：流程图时间线模式，v2 的默认编辑方式。垂直时间线自上而下铺开节点卡片，条件的 TRUE/FALSE、并行各分支、循环体渲染为常显泳道；点卡片就地内嵌 `Inspector` 字段编辑（复用大纲的全部字段编辑器，编译产物与后端 v2 JSON 一致）；插入线 / 调色板添加节点；只读账号可浏览；流程编排页「编译校验」报错时点错误条目自动切到时间线并定位到对应卡片。简易/专家开关同样生效（`simple` 经 props 下传）。
- `OutlineActionList.vue`：测试项展开后的动作列表；默认一行摘要，点开就地渲染一个 `ActionFields`（单实例），动作之间/末尾有插入线，支持复制、删除、上下移。
- `Inspector.vue`：编辑五类节点及失败策略；条件分支、循环体、并行分支内经 `TypeAdder` 添加任意控制节点；子任务调用节点可跳转到被引用子任务。执行动作默认全部收起、点标题展开一个，可在任意位置插入和复制动作。
- `FinishActionsEditor.vue`：编辑流程级 `finish_actions`（见 3.6）。行样式复用 `Inspector.vue` 里的全局 `pilot-*` 类，点标题行展开一个 `ActionFields`，每条动作多一个「通讯项」下拉（留空 = 跟随流程：`defaultComm`，由 `model.ts` 的 `firstCarveraComm()` 取流程里第一个 Carvera 测试项的通讯项）；添加菜单剔除 `confirm` / `input` / `camera_view` / `flash` / `ble_provision`。它挂在 `ScriptsPage.vue` 元信息行「运行收尾」选「自定义动作」时出现的面板里；下拉的三档（默认 / 自定义动作 / 不执行）分别对应删除字段 / 保留动作数组 / `[]`。
- `TypeAdder.vue` / `typeMenu.ts`：一次点击的类型浮层菜单（Teleport 到 body、fixed 定位、底部自动上翻、点外部/Esc/滚动关闭，同一时刻只开一个）。
- `ActionFields.vue`：编辑全部 17 类测试动作（含 `calc` 计算表达式、`probe_alloc` 探针地址分配、`ble_provision` 蓝牙配网）；发送动作使用十进制数据或文本指令，编码由协议配置接管，Modbus/J-Link/Carvera 常用参数使用具名表单；烧录动作带「烧录变量」表单（一行一个「名称 = 值」，支持 `${变量}`）与通道/串口/目标槽位；`simple` 为真时隐藏未改动的下发/响应解析格式与烧录高级项（已有非默认设置时照常显示；烧录通道/串口/目标槽位始终可见）。
- `AssertionFields.vue`：编辑条件和断言，区间上下限与比较值使用十进制输入。
- `JsonField.vue`：编辑操作参数和子流程输入，保留临时非法 JSON 的输入状态。
- `JsonFlowEditor.vue`：CodeMirror 文档变更防抖 300 ms 实时解析，合法即整引用替换草稿、非法显示错误与行号；外部替换草稿在无未同步输入时同步进编辑器。
- v1 兼容：v1 草稿的常规编辑直接写回原始草稿、保持 v1（显示时给步骤合成 `test` 视图节点），只有添加控制节点时才 `normalizeDefinition()` 升级 v2。

### 6.5 `model.ts` 主要函数

- `createNode`：创建五类节点的合法默认结构。
- `createAction`：创建全部 17 类动作（含 `calc`、`probe_alloc`、`ble_provision`）。
- `duplicateFlowNode`：递归深拷贝节点并重生成节点/分支 ID（复制容器时内部不共享 ID）。
- `emptyDefinition` / `normalizeDefinition`：创建和规范化 v2。
- `getAt` / `setAt`：按路径读取和不可变更新嵌套对象。
- `updateNode`：更新指定节点。
- `insertNode` / `removeNode`：插入和删除节点。
- `insertActionAt`：在任意节点（含控制节点内部）的动作序列指定位置插入动作；`insertAction` 是顶层步骤的便捷包装。
- `reorderSequence`：按节点原下标重排序列。
- `moveNode`：把节点移动到目标序列的指定位置（大纲拖拽排序/移入容器/插入线落点），带“不能移进自己子树”校验与同序列下标修正。
- `collectNodeEntries`：递归收集当前流程的节点路径与所在位置（大纲搜索跳转用）。
- `currentStepsPath`：计算主流程或当前子任务的 steps 路径。
- `findSubflowReferences`：递归查找主流程、条件、并行、循环和其他子任务中的引用，防止误删。
- `pathKey` / `pathId`：生成选择键与行 key/ DOM id。
- `prepareNodeForInsert`：v1 里插入控制节点时统一升级 v2 / 首个 subflow 补示例子任务（列表、大纲、时间线共用）。
- `moveStep` / `removeStep` / `removeAction`：列表模式的不可变增删移（保持 v1）。
- `debugActionKey` / `collectDebugTestNodes`：单步调试的动作断点键（`节点ID#动作序号`）与断点候选递归展开。
- `retryAskStats` / `setAllRetryAsk`：统计与一键勾选/取消全部测试项的 `retry_ask`（头栏「全部项询问复测」）。
- `firstCarveraComm`：取流程里第一个 Carvera 测试节点的通讯项名（没写就是内置项 `carvera`；没有 Carvera 测试节点返回空串），运行收尾动作的默认通讯项。

### 6.6 与页面同步

编辑器不直接调用保存 API。它是受控组件：流程编排页持有草稿（`draft`），步骤列表 / 大纲 / 流程图时间线 / JSON 四个编辑器经 `change` 事件把更新后的完整 definition 回写，页面继续负责：

- 编译校验；
- 创建和更新脚本；
- 版本递增；
- 生产测试选择；
- 报告和 MES。

打开脚本或保存回写会直接替换同一份草稿，大纲树按引用变化重新摊平行数组、时间线重建卡片、JSON 编辑器同步文档内容，不存在双向同步循环。

## 7. 后端源文件

### `control_compiler.py`

- `compile_control_script`：v2 入口。
- `_sequence`：递归校验五类节点。
- `_condition`：复用动作断言校验。
- `_register_id`：检查 ID、名称和失败策略。
- `_subflow_graph` / `_check_subflow_calls`：检查缺失引用、循环调用和调用深度。
- `_contains_test`：确保脚本至少包含一个测试节点。
- 流程级 `finish_actions` 经 `compiler._validate_finish_actions()` 校验（与 v1 同一套规则，见 3.6）。编译提醒不产生于编译期：`app.py` / `hub/console.py` 的校验接口在编译之后另调 `compiler.lint_script()`（v1 / v2 共用）。

`compiler.compile_script()` 检测 `schema_version == 2` 后转到该编译器；其他版本继续走 v1。

### `control_flow.py`

`ControlFlowRunner` 是 v2 递归执行器：

- `execute`：建立主上下文并执行主序列。
- `_sequence`：执行当前层级并处理失败作用域。
- `_execute_node`：按节点类型分派。
- `_execute_test`：执行测试、重试并保存唯一 occurrence；每次尝试的 `finally` 里调用 `TestExecutor._run_cleanup_actions(settle=本次尝试是否没通过, run_id=…)`，没通过时先过收尾屏障再执行该测试项的 `cleanup_actions`。
- `_execute_condition`：计算条件并执行选中分支。
- `_execute_parallel`：用独立线程池执行分支并汇总上下文。
- `_execute_loop`：处理 count/while、迭代变量和循环上限。
- `_execute_subflow`：隔离输入输出并检查调用深度。
- `_evaluate`：渲染并执行条件断言。
- `_start_control` / `_finish_control`：保存控制事件。

原 `TestExecutor` 仍负责运行生命周期、v1 执行、协议关闭、报告定稿和自动 MES 上传。

v1 步骤式流程的 Excel 表格导入 / 导出（`flow_table.py`）不在本说明范围，见[用户使用手册 §4.5](USER_MANUAL.md) 与[项目开发说明 §7.16](PROJECT_GUIDE.md)。

## 8. 构建和运行

正常运行：

```bash
uv sync
uv run testsystem
```

修改前端源码后：

```bash
npm ci
npm run build
```

`npm run build` 先执行 vue-tsc 类型检查，再由 Vite 输出到 `src/testsystem/static/`。单独执行类型检查：

```bash
npm run typecheck
```

Python 打包：

```bash
uv build
```

`package-lock.json` 和 `uv.lock` 都应提交，保证前后端依赖可复现。`node_modules` 已被 `.gitignore` 排除。

## 9. 当前边界

- 画布结构由 AST 决定，不允许用户任意连接端口；这是为了防止产生无法确定语义的执行图。
- 并行分支会全部等待，驱动自身永久阻塞时不能安全强杀。
- 当前没有子流程版本独立发布机制，子流程跟随所属脚本版本一起保存。
- 并行硬件是否安全取决于设备和驱动，配置人员必须确认端口和通道不冲突。
- 前端构建文件较大，但只在内网加载一次；正常部署不依赖 npm 或外部 CDN。
