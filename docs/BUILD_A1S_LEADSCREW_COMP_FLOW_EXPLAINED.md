# `data/build_a1s_leadscrew_comp_flow.py` 逐行详解（小白版）

> 文件：`data/build_a1s_leadscrew_comp_flow.py`（706 行）。
> 本文按「先懂全局 → 基础名词 → 逐行逐函数」的顺序，把每一行代码和每一个函数都解释一遍。
> 相关文档：`docs/A1S_LEADSCREW_COMPENSATION_PLAN.md`（方案与口径）、`docs/SAD350_GRATING.md`（光栅尺协议）、`docs/CONTROL_FLOW.md`（流程控制流与动作说明）。

---

## 1. 先搞懂：这个脚本本身不测机器

最容易误解的一点：

- **这个 `.py` 文件只在电脑上运行一次**，作用是「生成」一份测试流程（JSON + 数据库记录），**它自己不会动电机、不会读光栅尺**。
- 真正跑测试的是测试系统：它读取这里生成的流程 JSON，照着里面的动作一条条执行。
- 类比：这个脚本是「打印工序卡的机器」，生成的 JSON 是「工序卡」，测试系统是「照着工序卡干活的工人」。

运行后它会做三件事：

1. 拼出一份三轴（X / Y / Z）丝杆补偿流程；
2. 调用测试系统编译器校验，导出 `data/Makera A1S 机型丝杆误差补偿.json`；
3. 除非加 `--dry-run`，否则更新数据库 `scripts` 表里 `id = 30` 的流程：**先备份旧版本**，版本号 + 1，并给 Hub 同步队列登记一条待同步记录。

生成的 JSON 里大量出现 `${...}` 这样的字符串，它们在生成阶段**不会被计算**，原样保存；等真正跑测试时，测试系统才把 `${变量名}` 替换成运行时的实际值。

---

## 2. 一条线看懂整个测试流程

每个轴（X、Y、Z）都走同样套路：

```text
人工换光栅尺到当前轴 + 手动点动对位
        ↓
人工确认读数器设置（mm、直径模式关、接 X 通道）
        ↓
解锁 →（非 Z 轴先抬 Z 到安全位）→ 回零 → 走到起点
        ↓
读光栅状态字防呆（单位 / 直径 / 小数位）
        ↓
光栅清零 → 读零点 g0
        ↓
补偿前测两轮：按位置表逐个走位，读光栅，算误差
        ↓
最小二乘拟合：误差随位置变化的斜率 sl、截距 ib
        ↓
防呆断言（斜率、截距在合理范围）
        ↓
读旧脉冲当量 ppm_old → 算新值 ppm_new = ppm_old / sl → 写入
        ↓
reset 重启让参数生效 → 等状态回到 Idle → 回零 → 回起点 → 光栅清零
        ↓
补偿后测两轮
        ↓
对 4 轮误差数组算：回差、局部鼓包、周期纹波
        ↓
写 Excel（机台号 + 综合数据图表两张表，含 4 张原生折线图）
        ↓
打印 3 段中文诊断 → 最终断言：补偿后最大误差 ≤ 0.02 mm
```

---

## 3. 小白词汇表

| 名词 | 大白话 |
| --- | --- |
| **光栅尺** | 一根高精度「电子尺」，读数头读出相对位移。这里只有一把，测哪个轴就用手拆装到哪个轴，线缆永远插读数器的 **X 通道**，所以脚本读的永远叫「读取X轴坐标」。 |
| **读数器** | 光栅尺的盒子，通过串口（SAD350 协议，预置通讯项名 `sad350`，显示名「光栅尺通讯」）告诉电脑当前读数。 |
| **脉冲当量 ppm / steps_per_mm** | 机器走 1 mm 要发多少个脉冲。配置键：X=`alpha_steps_per_mm`、Y=`beta_steps_per_mm`、Z=`gamma_steps_per_mm`。这个值不准，走 100 mm 实际只走 99 mm。 |
| **补偿原理** | 误差 = 表格机械位置 − 光栅实测位移；拟合直线 y = sl·x + ib。理想 sl=1、ib=0。实际 sl=0.98 说明走少了，新脉冲当量 = 旧值 ÷ sl（变大约 2%），以后同样指令就能走准。 |
| **最小二乘** | 给一堆散点找一条「最贴合」的直线，使各点到直线的竖直距离平方和最小。公式：斜率 a = Σ(x-x̄)(y-ȳ) / Σ(x-x̄)²，截距 b = ȳ − a·x̄。 |
| **回差** | 正着走到某个位置测一次，再反向回到同一个位置测一次，两次位置不完全一样，差多少就是回差（丝杆/螺母间隙造成）。 |
| **局部鼓包（去趋势残差）** | 整条丝杆「越走越偏」属于线性导程误差，会被补偿掉；把每轮自己的拟合直线减掉后剩下的局部凸起/凹陷就是局部鼓包。 |
| **周期纹波指数** | 相邻测点残差之间「跳来跳去」的平均幅度，用来粗略反映周期性起伏（测点间隔厘米级，只能粗略表征）。 |
| **断言 assert** | 自动质检关卡：条件不满足就报错中止，防止错数据写入机器。 |
| **模板变量 `${...}`** | 生成 JSON 时原样保存，跑测试时才替换成变量实际值。`${x_stats.0.0}` 表示数组 `x_stats` 的第 0 行第 0 列。 |
| **动作 / 测试项 / 流程** | 动作=最小指令（走位、读值、计算、断言……）；测试项=一个测试步骤（本脚本每轴一个测试项）；流程=整个脚本（X、Y、Z 三个测试项）。 |

### 变量命名规律

- `b` = before 补偿前，`a` = after 补偿后；`x / y / z` = 轴名小写。
- `data`：光栅实测位移数组（如 `bx_data1` = 补偿前 X 轴第 1 轮位移）。
- `err`：误差数组（如 `bx_err1`）。
- `gp`：当前点光栅位移（单值）；`ev`：当前点误差（单值）；`dev`：当前点偏差绝对值（防呆单值）。
- `tm`：当前点目标机械坐标。
- `graw`：光栅原始读数；`g0`：光栅零点读数。
- `yf / xm / ym / sxy / sl / ib`：最小二乘拟合中间量。
- `ppm_old / ppm_new`：改前 / 改后的脉冲当量。
- `stats`：4 行 × 9 列的统计大表（每轮一行）。

### `stats` 表结构（后面很多引用都靠它）

4 行依次是：`0 = 补偿前第 1 次`、`1 = 补偿前第 2 次`、`2 = 补偿后第 1 次`、`3 = 补偿后第 2 次`。

| 列号 | 名称 | 含义 |
| --- | --- | --- |
| 0 | `me` | 最大误差：该轮 `max(abs(err))` |
| 1 | `mb` | 最大回差：该轮 `max(abs(bl))` |
| 2 | `lm` | 最大局部残差幅值：该轮 `max(abs(rl))` |
| 3 | `lp` | 残差峰谷：该轮 `max(rl) − min(rl)` |
| 4 | `ri` | 纹波指数：该轮相邻波动平均值 |
| 5 | `bl` | 每点回差数组（长度 = 测点数） |
| 6 | `rl` | 每点局部残差数组（长度 = 测点数） |
| 7 | `rd` | 每点相邻波动数组（长度 = 测点数，最后一项是重复值） |
| 8 | `tr` | 该轮拟合趋势线数组（长度 = 测点数） |

例如：`${x_stats.2.0}` = 补偿后第 1 次的最大误差；`${x_stats.2.5}` = 补偿后第 1 次的每点回差数组。

---

## 4. 逐行逐函数解释

---

### 4.1 文件头与导入（L1–L66）

```python
1   # -*- coding: utf-8 -*-
49  from __future__ import annotations
51  import argparse
52  import json
53  import sqlite3
54  import sys
55  from pathlib import Path
56  from typing import Any
58  ROOT = Path(__file__).resolve().parent.parent
59  sys.path.insert(0, str(ROOT / "src"))
61  from testsystem.utils import json_dumps, new_id, utc_now  # noqa: E402
63  SCRIPT_NAME = "Makera A1S 机型丝杆误差补偿"
64  DEFAULT_SCRIPT_ID = 30
65  DEFAULT_DB = ROOT / "src" / "data" / "testsystem.db"
66  DEFAULT_JSON_OUT = ROOT / "data" / f"{SCRIPT_NAME}.json"
```

- **L1**：声明文件编码为 UTF-8。Python 3 默认就是 UTF-8，这行是保险写法，防止中文乱码。
- **L2–L48**：模块说明文档（三引号字符串），不参与运行，相当于脚本自带的「说明书」。逐段内容：
  - **L2–L8**（第 1 条口径）：只说一把光栅尺且固定接读数器 X 通道；每个轴开始前员工按 `confirm` 提示把尺换装到当前轴（X→Y→Z），再用 `manual_jog` 手动点动微调；脚本里所有清零/读数固定调用「清零X轴」/「读取X轴坐标」，与机器当前测哪个轴无关。
  - **L10–L18**（第 2 条防呆）：测前人工确认读数器设置 + 范围；状态字自动校验 `单位 == 0`（毫米）、`直径 == 0`（非直径模式）、`X轴小数位` 在 2~7；清零带 `回读校验: True, 稳定次数: 5, 重试次数: 3`（不受通讯配置影响）；读零点用 `数值格式: decimal, 稳定次数: 5`；每个测量点都带 `稳定次数: 5`，并计算 `gdev = abs(光栅位移 gp - 表格位置 pos)` 断言 ≤ 5mm，单位/直径/读错轴/打滑都会在正式写参前拦住；每轴最后还有补偿后最大误差 ≤ 0.02mm 的断言。
  - **L20–L24**（第 3 条走位与误差）：`pos_list_<ax>` 是位置序列；循环目标机械坐标 = `start_pos + direction * pos`（默认起点 0、direction = -1，表格 50 就发 -50），用 `move_machine` 绝对定位；`gp = round(abs(graw - g0), 4)`；`err = round(pos - gp, 4)`；补偿前测两轮、补偿后测两轮，全部存数组。
  - **L26–L31**（第 4 条最小二乘）：只取「连续正向单调递增段」做拟合（自动跳过开头 `50→30` 的预压回退段；X 取 50~280 共 6 点，Y/Z 各 5 点）；两轮光栅行程取均值 `yf`；`mx`、`sxx` 由固定位置预计算成常量，运行时算 `my`、`sxy`、斜率 `sl = round(sxy/sxx, 8)`、截距 `ib = round(my - sl*mx, 5)`；写参前断言 `sl ∈ [0.95, 1.05]`、`ib ∈ [-0.05, 0.05]`；新脉冲当量 `ppm_new = round(ppm_old / sl, 3)`，`config_set` 后 `reset` + 回零让参数生效，再复检两轮。
  - **L33–L39**（第 5 条分析）：每点回差 `bl = abs(vsub(err, err_ref))`；局部鼓包对每一行误差自己拟合自己的直线 `rt`，残差 `loc = round(vsub(err, rt), 4)`，补偿前后互不污染；指标含「最大局部幅值」和「残差峰谷」；周期纹波用相邻局部残差绝对差数组 `diff` 和「纹波指数（前 N-1 个间隔平均相邻波动）」；3 条中文 `print` 进报告详情和导出报告；Excel 含「机台号」模板页 + 每轴「综合数据图表」页（4 张数据表 + 4 张 openpyxl 原生折线图）。
  - **L41–L43**（第 6 条图表与 Hub）：每轴 `charts` 配 4 组（误差对比自动弹出、局部鼓包残差、周期纹波、光栅实测行程值）；JSON 是裸定义，`charts` 随导入保留；打印出的 Excel 路径会被 `collect_run_attachments` 识别并上传 Hub。
  - **L45–L47**（用法）：`--dry-run` 只编译校验并写 JSON 不改库；不带参数则备份并更新 id=30，同时写 JSON。
- **L49**：让类型注解「延迟求值」变成字符串（如 `dict[str, Any]` 在旧 Python 版本也能写），只是类型提示，不影响运行。
- **L51**：`argparse`，解析命令行参数（`--dry-run` 等）。
- **L52**：`json`，读写 JSON。
- **L53**：`sqlite3`，操作 SQLite 数据库文件。
- **L54**：`sys`，改模块搜索路径用。
- **L55**：`Path`，方便地拼接/操作文件路径。
- **L56**：`Any`，类型注解用，「任意类型」。
- **L58**：`ROOT` = 本文件路径的「上上级目录」。`__file__` 是本脚本路径 → `.parent` 是 `data` 目录 → 再 `.parent` 是仓库根 `D:\PythonPro\PythonPro-test`；`.resolve()` 转成绝对路径。
- **L59**：把 `ROOT/src` 插到 `sys.path` 最前面，这样下一行才能 `import testsystem`（项目源码在 `src/testsystem` 下）。
- **L61**：从项目工具模块导入三个函数：`json_dumps`（统一 JSON 序列化）、`new_id`（生成唯一 ID，如 `flow_xxx`）、`utc_now`（当前 UTC 时间字符串）。`# noqa: E402` 只是告诉代码检查工具「我知道 import 不在文件顶部，别报警」。
- **L63**：流程名称常量。
- **L64**：默认要更新的数据库 `scripts` 表行 id = 30。
- **L65**：默认数据库路径 `src/data/testsystem.db`。
- **L66**：默认导出的 JSON 路径 `data/Makera A1S 机型丝杆误差补偿.json`。

---

### 4.2 三轴配置与光栅参数（L68–L101）

```python
68  AXIS_TABLE: dict[str, dict[str, Any]] = {
69      "X": {
70          "ppm_key": "alpha_steps_per_mm",
71          "start_pos": 0.0,
72          "feed": 800,
73          "positions": [0, 50, 30, 50, 100, 150, 200, 250, 280, 280, 250, 200, 150, 100, 50, 0],
74          "labels": [0, 50, 30, 50, 100, 150, 200, 250, 280, "280（反向）", 250, 200, 150, 100, 50, 0],
75          "header_row": 3,
76          "fixture_hint": "唯一一把光栅尺安装到 X 轴工装上并对准 X 轴方向，线缆接光栅读数器 X 通道；机械坐标 0 为起点，发 -50/-30/…/-280 走到机械 50/30/…/280",
77      },
78      "Y": { ... },   # 同结构，beta_steps_per_mm / feed 600 / 14 个点 / header_row 8
87      "Z": { ... },   # 同结构，gamma_steps_per_mm / feed 300 / 14 个点 / header_row 13
96  }
98  # 光栅读取统一参数：固定小数显示、连续 5 次稳定一致才返回、超时重试防偶发干扰
99  _AXIS_FEED_TABLE: dict[str, int] = {k: int(v["feed"]) for k, v in AXIS_TABLE.items()}
100 GR_READ_PARAMS: dict[str, Any] = {"数值格式": "decimal", "稳定次数": 5, "超时毫秒": 2000, "重试次数": 3}
101 GR_CLEAR_PARAMS: dict[str, Any] = {"回读校验": True, "稳定次数": 5, "重试次数": 3}
```

- **L68**：定义字典 `AXIS_TABLE`，键是轴名 `"X" / "Y" / "Z"`，值是该轴的全部配置。
- **L69**：X 轴配置开始。
- **L70**：`ppm_key`：X 轴脉冲当量在机器配置里的键名 `alpha_steps_per_mm`（`config_get` / `config_set` 用）。
- **L71**：`start_pos`：机器坐标起点 0.0。
- **L72**：`feed`：走位速度参数 800（数值越大越快，Y=600、Z=300 依次更慢）。
- **L73**：`positions`：X 轴测点序列（表格名义位置 mm）。读法：`0`（起点）→ `50` → 退回 `30`（预压/消除反向间隙用）→ 再正向 `50,100,150,200,250,280` → 转向 `280（反向开始）` → 一路退回 `250,200,150,100,50,0`。注意 `280` 出现两次（第 9、10 个元素），分别代表正向到达的 280 和反向回来的 280；`50` 也出现多次（预压段、正向、反向）。
- **L74**：`labels`：画图和 Excel 横轴显示的名字，与 `positions` 一一对应，只是把第二个 280 标成 `"280（反向）"`，便于人看。
- **L75**：`header_row`：该轴在 Excel「机台号」页里表头所在行号（X 在第 3 行）。
- **L76**：`fixture_hint`：给操作员看的工装提示：唯一光栅尺装到 X 轴并对准 X 方向、线缆接读数器 X 通道；机器 0 为起点，发 -50/-30/… 走到机械 50/30/…（因为坐标沿负方向走）。会在确认弹窗 detail 里显示。
- **L77**：X 配置字典结束。
- **L78–L86**：Y 轴配置，结构完全一样：`beta_steps_per_mm`、起点 0.0、`feed = 600`、`positions = [0, 40, 20, 40, 80, 120, 160, 180, 180, 160, 120, 80, 40, 0]`（14 个点，预压回退 40→20，正向拟合段 40~180 共 5 点）、`labels` 第二个 180 标「180（反向）」、`header_row = 8`（接在 X 段之后）、`fixture_hint` 提示把尺从上一轴拆下换到 Y 轴。
- **L87–L95**：Z 轴配置：`gamma_steps_per_mm`、`feed = 300`、`positions = [0, 20, 10, 20, 40, 60, 80, 100, 100, 80, 60, 40, 20, 0]`（14 个点，预压回退 20→10，正向拟合段 20~100 共 5 点）、第二个 100 标「100（反向）」、`header_row = 13`、提示换到 Z 轴。
- **L96**：字典结束。
- **L98**：注释，说明下面两行光栅读取参数的用意。
- **L99**：用一个字典推导式生成 `_AXIS_FEED_TABLE = {"X": 800, "Y": 600, "Z": 300}`，即把每轴的 `feed` 单独抽出来，测量循环里按轴名直接取用。`int(...)` 保证是整数。
- **L100**：`GR_READ_PARAMS`：所有「读取X轴坐标」共用的参数——`数值格式: decimal`（十进制数）、`稳定次数: 5`（连续 5 次读到相同值才返回）、`超时毫秒: 2000`（单次等待 2 秒）、`重试次数: 3`。
- **L101**：`GR_CLEAR_PARAMS`：所有「清零X轴」共用参数——`回读校验: True`（清零后回读坐标确认确实为 0）、`稳定次数: 5`、`重试次数: 3`。显式写死这些参数，不受通讯项配置里关闭回读的影响。

---

### 4.3 四个小工具函数（L104–L126）

```python
104 def _t(expr: str) -> str:
105     return "${" + expr + "}"

108 def _exec(op: str, params: dict[str, Any] | None = None, save_as: str | None = None, comm: str | None = None) -> dict[str, Any]:
109     action: dict[str, Any] = {"type": "execute", "operation": op, "params": dict(params or {})}
110     if save_as:
111         action["save_as"] = save_as
112     if comm:
113         action["comm"] = comm
114     return action

117 def _set(var: str, value: Any, append: bool = False) -> dict[str, Any]:
118     action: dict[str, Any] = {"type": "set", "variable": var, "value": value}
119     if append:
120         action["append"] = True
121     return action

124 def _calc(var: str, expr: str) -> dict[str, Any]:
125     assert len(expr) <= 500, f"calc 表达式超过 500 字符（{len(expr)}）：{expr[:60]}…"
126     return {"type": "calc", "variable": var, "expression": expr}
```

#### `_t`（L104–L105）

- **L104**：定义 `_t` 函数，参数 `expr` 是字符串，返回字符串（`-> str` 是类型提示）。
- **L105**：把 `expr` 变成 `${expr}` 字符串。例如 `_t("pos")` → `${pos}`，`_t("x_stats.0.0")` → `${x_stats.0.0}`。这是全脚本拼「运行时变量引用」的基础。

#### `_exec`（L108–L114）

- **L108**：定义 `_exec`，生成一个 `execute` 动作字典。参数：`op` 操作名（如 `move_machine`、`home`、`读取X轴坐标`）；`params` 附加参数（默认 None）；`save_as` 把操作返回值存进哪个变量（默认 None 不存）；`comm` 指定用哪个通讯项（默认 None 用协议默认通道）。
- **L109**：创建字典：`type` 是 `"execute"`，`operation` 是操作名，`params` 用 `dict(params or {})` 复制一份（`None` 就变 `{}`，并且不跟调用方共享同一个字典，防止后面改动互相影响）。
- **L110–L111**：如果传了 `save_as`，加键 `"save_as": save_as`。
- **L112–L113**：如果传了 `comm`，加键 `"comm": comm`。
- **L114**：返回这个动作字典。

#### `_set`（L117–L121）

- **L117**：定义 `_set`，生成 `set` 赋值动作：把 `value` 赋给变量 `var`；`append` 默认 `False`。
- **L118**：基础字典：`type = set`、`variable = var`、`value = value`。
- **L119–L120**：如果 `append = True`，加 `"append": True`，含义是「不要覆盖，把这个值追加到数组变量的末尾」。脚本里所有测量数据数组（`bx_data1`、`bx_err1`、`x_stats`）都是靠 `append` 一点点攒起来的。
- **L121**：返回。

#### `_calc`（L124–L126）

- **L124**：定义 `_calc`，生成 `calc` 计算动作：计算表达式 `expr`，结果存进变量 `var`。
- **L125**：`assert` 自检：表达式字符串不能超过 500 字符（测试系统 `calc` 的硬限制），超了生成阶段就直接报错，并打印长度和前 60 个字符方便定位。
- **L126**：返回 `{"type": "calc", "variable": var, "expression": expr}`。

---

### 4.4 两个位置算法（L129–L157）

#### `_fit_indices`：找「正向单调递增段」的下标（L129–L140）

```python
129 def _fit_indices(positions: list[float]) -> list[int]:
130     """连续正向单调段（最后一次位置回退之后到最大行程），用于导程斜率最小二乘拟合。"""
131     turn = max(range(len(positions)), key=lambda i: positions[i])
132     start_fit = 0
133     for i in range(1, turn + 1):
134         if float(positions[i]) < float(positions[i - 1]):
135             start_fit = i + 1
136     if turn - start_fit < 2:
137         start_fit = 0 if positions[0] == 0 else 1
138         if turn - start_fit < 1:
139             start_fit = max(0, turn - 1)
140     return list(range(start_fit, turn + 1))
```

- **L129**：函数接收位置列表 `positions`，返回一组整数下标（要拿来做直线拟合的点）。
- **L130**：文档字符串：连续正向单调段（最后一次位置回退之后到最大行程），用于导程斜率最小二乘拟合。
- **L131**：`turn` = 最大值所在的下标。`range(len(positions))` 是 0..n-1；`max(..., key=lambda i: positions[i])` 的意思是「在这些下标里挑一个使 positions[i] 最大的」。`lambda i: positions[i]` 是临时小函数「给我 i，我返回 positions[i]」。X 轴最大是 280，第一个 280 在下标 8，所以 `turn = 8`；Y 是 7；Z 是 7。
- **L132**：先假设拟合从下标 0 开始。
- **L133**：从下标 1 循环到 `turn`（含）。
- **L134**：如果当前点比前一个点小（发生了回退，比如 50→30、40→20、20→10）。
- **L135**：把拟合起点改到这次回退的下一个点（`i + 1`）。因为循环会一直往后看，所以记录的是「最后一次回退之后」的位置。X 轴：i=2 时 30 < 50 → `start_fit = 3`；Y/Z 同理 i=2 → 3。
- **L136**：兜底判断：如果从起点到最高点不到 3 个点（`turn - start_fit < 2`，比如以后改短了位置表），就放宽。
- **L137**：如果列表第一个位置是 0 就从 0 开始，否则从 1 开始（跳过 0 点）。
- **L138–L139**：如果点还是太少（不足 2 个点差），就退到 `turn - 1` 开始，保证至少有 2 个点能拟合，不至于崩。
- **L140**：返回 `[start_fit, start_fit+1, ..., turn]` 的下标列表。结果：X = `[3,4,5,6,7,8]`（对应 50,100,150,200,250,280，共 6 点）；Y = `[3,4,5,6,7]`（40,80,120,160,180，5 点）；Z = `[3,4,5,6,7]`（20,40,60,80,100，5 点）。

#### `_backlash_refs`：为每个点找「同位置的正向参考点」（L143–L157）

```python
143 def _backlash_refs(positions: list[float]) -> list[int]:
144     n = len(positions)
145     turn = max(range(n), key=lambda i: positions[i])
146     refs: list[int] = []
147     for i in range(n):
148         if i <= turn:
149             refs.append(i)
150         else:
151             match = None
152             for j in range(turn, -1, -1):
153                 if abs(float(positions[j]) - float(positions[i])) < 1e-9:
154                     match = j
155                     break
156             refs.append(i if match is None else match)
157     return refs
```

- **L143**：函数接收位置列表，返回同样长度的「参考下标列表」。
- **L144**：`n` = 位置个数。
- **L145**：`turn` = 最大位置的下标（同上）。
- **L146**：初始化空列表 `refs`。
- **L147**：遍历每个下标 `i`。
- **L148–L149**：正向段（含最高点，`i <= turn`）的每个点参考自己，`refs.append(i)`。以后算回差时 `e[i] - e[refs[i]] = 0`，所以这些点回差是 0（正向段还没有「返回」可比较，这是有意设计）。
- **L150**：反向段（`i > turn`）需要找参考点。
- **L151**：`match = None` 先假设找不到。
- **L152**：从 `turn` 倒着搜到 0，找最近的一个正向点。
- **L153**：位置差绝对值 < `1e-9` 就认为位置相同（浮点数比较的容差）。
- **L154–L155**：记下 `match = j` 并 `break` 停止搜索。
- **L156**：把匹配到的正向下标 append 进去；万一没找到就用自己。
- **L157**：返回 `refs`。X 轴结果：下标 0~8 参考自己；下标 9（280 反向）→ 8；10（250）→ 7；11（200）→ 6；12（150）→ 5；13（100）→ 4；14（50）→ 3；15（0）→ 0。这样算回差时，反向点 `err_return - err_forward(同位置)` 就等于同位置正反向光栅读数之差。

---

### 4.5 `_measure_body`：一个测量点的动作清单（L160–L183）

```python
160 def _measure_body(axis: str, tag: str, pass_idx: int, grating_comm: str) -> list[dict[str, Any]]:
161     ax = axis.lower()
162     data_var = f"{tag}{ax}_data{pass_idx}"
163     err_var = f"{tag}{ax}_err{pass_idx}"
164     tm_var = f"{tag}{ax}_tm{pass_idx}"
165     gp_var = f"{tag}{ax}_gp{pass_idx}"
166     ev_var = f"{tag}{ax}_ev{pass_idx}"
167     dev_var = f"{tag}{ax}_dev{pass_idx}"
168     return [
169         _calc(tm_var, _t(f"{ax}_start_pos") + " + " + _t(f"{ax}_direction") + " * " + _t("pos")),
170         _exec("move_machine", {
171             "axis": axis, "position": _t(tm_var), "feed": _AXIS_FEED_TABLE[axis],
172             "tolerance": 0.05, "poll_ms": 50, "timeout_ms": 60000,
173         }, save_as="mv_st"),
174         {"type": "sleep", "duration_ms": 100},
175         _exec("读取X轴坐标", dict(GR_READ_PARAMS), save_as="graw", comm=grating_comm),
176         _calc(gp_var, "round(abs(" + _t("graw") + " - " + _t("g0") + "), 4)"),
177         _calc(dev_var, "round(abs(" + _t(gp_var) + " - " + _t("pos") + "), 4)"),
178         {"type": "assert", "actual": _t(dev_var), "operator": "between", "expected": [0, 5.0],
179          "message": f"{axis} 轴光栅读数与表格机械位置偏差超过 5mm：请检查光栅单位(mm)、直径模式、X通道接线、尺带/读数头是否松动打滑"},
180         _set(data_var, _t(gp_var), append=True),
181         _calc(ev_var, "round(" + _t("pos") + " - " + _t(gp_var) + ", 4)"),
182         _set(err_var, _t(ev_var), append=True),
183     ]
```

- **L160**：函数签名。`axis` = 轴名（"X"）；`tag` = 阶段标记（`"b"` 补偿前 / `"a"` 补偿后）；`pass_idx` = 第几轮（1 或 2）；`grating_comm` = 光栅通讯项名字（默认 `"sad350"`）。返回「一个测量点要执行的动作列表」。
- **L161**：`ax = axis.lower()` 转成小写 `"x"`，用于拼变量名。
- **L162–L167**：拼 6 个运行时变量名：
  - `data_var` = 如 `bx_data1`：光栅实测位移数组（整轮）；
  - `err_var` = 如 `bx_err1`：误差数组（整轮）；
  - `tm_var` = 如 `bx_tm1`：当前点目标机械坐标；
  - `gp_var` = 如 `bx_gp1`：当前点光栅位移（单值）；
  - `ev_var` = 如 `bx_ev1`：当前点误差（单值）；
  - `dev_var` = 如 `bx_dev1`：当前点光栅位移与表格位置的偏差绝对值（防呆单值）。
- **L168**：开始返回动作列表。
- **L169**：`calc tm = ${x_start_pos} + ${x_direction} * ${pos}`。默认 0 + (-1) × pos = -pos。`${pos}` 由外层 `foreach` 循环自动赋值（依次取位置表里的每个数）。
- **L170–L173**：`execute move_machine` 绝对定位到 `${bx_tm1}`：`axis` 轴名，`feed` 用 `_AXIS_FEED_TABLE[axis]`（800/600/300），`tolerance: 0.05` 到位容差 0.05mm，`poll_ms: 50` 每 50ms 轮询一次到位状态，`timeout_ms: 60000` 最多等 60 秒；`save_as: "mv_st"` 把结果存变量 `mv_st`（后面没用到，但保留状态）。
- **L174**：`sleep 100` 毫秒，等机械停稳一点再读光栅，避免读到抖动。
- **L175**：`execute 读取X轴坐标`，参数为 `GR_READ_PARAMS` 的副本（decimal、稳定 5 次、2000ms、重试 3），结果存 `${graw}`，`comm` 指定走光栅通讯项 `sad350`。始终读读数器 X 通道，因为尺线固定插 X。
- **L176**：`calc gp = round(abs(graw - g0), 4)`。`g0` 是清零后读到的零点读数；`graw - g0` 是相对零点的原始位移，取绝对值处理正负方向，保留 4 位小数。
- **L177**：`calc dev = round(abs(gp - pos), 4)`。光栅测到的位移和表格名义位置差多少；正常误差 mm 级以内，超 5mm 说明设置/装夹有问题。
- **L178–L179**：`assert dev between 0 和 5.0`。不满足就报错中止，message 提示检查光栅单位（mm）、直径模式、X 通道接线、尺带/读数头是否松动打滑。
- **L180**：`set data_var = ${gp_var}` 且 `append: True`：把本点光栅位移追加到 `bx_data1` 数组末尾。
- **L181**：`calc ev = round(pos - gp, 4)`：本点误差 = 表格位置 − 光栅位移（正数=机器走少了，负数=走多了）。
- **L182**：`set err_var = ${ev_var}` 且 `append: True`：把本点误差追加到 `bx_err1` 数组末尾。
- **L183**：返回这一串动作。外层每个 `foreach` 条目都会把这 10 个动作依次执行一遍，遍历完一整张位置表，就得到一个完整的数据数组。

---

### 4.6 `_lsq_actions`：最小二乘拟合斜率的运行时动作（L186–L204）

```python
186 def _lsq_actions(axis: str, positions: list[float], fit_idx: list[int]) -> list[dict[str, Any]]:
187     """导程最小二乘：横坐标运行时取 `${pos_list_<ax>.i}`，运行期算两轮均值 yf、均值 xm/ym、sxy、sl、ib。"""
188     ax = axis.lower()
189     m = len(fit_idx)
190     d1, d2 = f"b{ax}_data1", f"b{ax}_data2"
191     px = [ _t(f"pos_list_{ax}.{i}") for i in fit_idx ]
192     y_avg_items = ", ".join(f"(({_t(f'{d1}.{i}')} + {_t(f'{d2}.{i}')}) / 2)" for i in fit_idx)
193     mx_expr = "(" + "+".join(px) + f")/{m}"
194     my_expr = "(" + "+".join(_t(f"{ax}_yf.{k}") for k in range(m)) + f")/{m}"
195     sxy_expr = "+".join(f"({px[k]}-{_t(f'{ax}_xm')})*({_t(f'{ax}_yf.{k}')}-{_t(f'{ax}_ym')})" for k in range(m))
196     sxx_expr = "+".join(f"({px[k]}-{_t(f'{ax}_xm')})**2" for k in range(m))
197     return [
198         _calc(f"{ax}_yf", f"round([{y_avg_items}], 4)"),
199         _calc(f"{ax}_xm", f"round({mx_expr},6)"),
200         _calc(f"{ax}_ym", f"round({my_expr},6)"),
201         _calc(f"{ax}_sxy", sxy_expr),
202         _calc(f"{ax}_sl", f"round({_t(f'{ax}_sxy')}/({sxx_expr}),8)"),
203         _calc(f"{ax}_ib", f"round({_t(f'{ax}_ym')}-{_t(f'{ax}_sl')}*{_t(f'{ax}_xm')},5)"),
204     ]
```

- **L186**：函数签名：轴名、完整位置表、拟合下标列表，返回一组 `calc` 动作。注意 `positions` 参数在函数体里其实没用到（横坐标运行时从变量 `${pos_list_<ax>.i}` 取），保留只是让调用处/语义清楚。
- **L187**：文档字符串：横坐标运行时取 `${pos_list_<ax>.i}`；运行期算两轮均值 `yf`、均值 `xm/ym`、`sxy`、`sl`、`ib`。
- **L188**：轴名转小写。
- **L189**：`m` = 拟合点个数（X=6，Y/Z=5）。
- **L190**：两个补偿前数据数组名：`bx_data1`、`bx_data2`。
- **L191**：`px` 列表：每个拟合点的横坐标模板引用，如 X 轴得到 `["${pos_list_x.3}", ..., "${pos_list_x.8}"]`。
- **L192**：拼 `y_avg_items`：每个拟合点的两轮均值表达式 `((bx_data1.i + bx_data2.i) / 2)`，用逗号连接，后面塞进数组字面量。
- **L193**：`mx_expr`：横坐标平均值表达式 `(${pos_list_x.3}+${...}+...)/6`。
- **L194**：`my_expr`：纵坐标平均值表达式 `(${x_yf.0}+...+${x_yf.5})/6`。
- **L195**：`sxy_expr`：最小二乘分子 Σ(x−x̄)(y−ȳ)，每项为 `(px[k]-${x_xm})*(${x_yf.k}-${x_ym})`，用 `+` 连起来。
- **L196**：`sxx_expr`：最小二乘分母 Σ(x−x̄)²，每项 `(px[k]-${x_xm})**2`（`**` 是乘方）。
- **L197**：返回 `calc` 动作列表。
- **L198**：`yf` = 两轮位移均值数组，每个值保留 4 位小数。例：`[round([((bx_data1.3+bx_data2.3)/2), ...], 4)]`。
- **L199**：`xm` = 拟合点横坐标平均值，保留 6 位小数。
- **L200**：`ym` = 拟合点纵坐标（`yf`）平均值，保留 6 位小数。
- **L201**：`sxy` = Σ(x−x̄)(y−ȳ)，不取整（中间量）。
- **L202**：`sl` = 斜率 = `round(sxy / sxx, 8)`。`sxx` 在这里用 `sxx_expr` 现场重新按模板算一遍（生成时不用存成变量）。
- **L203**：`ib` = 截距 = `round(ym − sl * xm, 5)`。
- **L204**：函数结束。

> 大白话数学：把「指令走了多远 x」和「光栅实际走了多远 y」画成散点，用最小二乘拟合直线 y = sl·x + ib。完美时 sl=1、ib=0；如果 sl=0.98，说明指令走 100mm 实际只走 98mm，于是新脉冲当量 = 旧值 ÷ 0.98 ≈ 旧值 × 1.02，以后机器多发 2% 脉冲，就能走准。

---

### 4.7 `_stats_loop_actions`：四轮统计量（L207–L243）

```python
207 def _stats_loop_actions(axis: str, positions: list[float], fit_idx: list[int], refs: list[int]) -> list[dict[str, Any]]:
208     """对 4 组误差数组逐行算：回差、最大误差、自身 LSQ 拟合误差线、去趋势局部残差、相邻波动与纹波指数。"""
209     ax = axis.lower()
210     n = len(positions)
211     m = len(fit_idx)
212     xs = [float(positions[i]) for i in fit_idx]
213     mx_val = round(sum(xs) / m, 8)
214     sxx_val = round(sum((x - mx_val) ** 2 for x in xs), 8)
216     ref_lit = "[" + ",".join(_t(f"e.{r}") for r in refs) + "]"
217     my_expr = "(" + "+".join(_t(f"e.{i}") for i in fit_idx) + f")/{m}"
218     sxy_expr = "+".join(f"{round(x - mx_val, 8)}*({_t(f'e.{idx}')}-{_t('my')})" for idx, x in zip(fit_idx, xs))
219     tr_items = ",".join(f"{round(p, 6)}*{_t('s')}+{_t('b')}" for p in positions)
220     diff_items = ",".join(f"abs({_t(f'rl.{k}')}-{_t(f'rl.{k + 1}')})" for k in range(n - 1))
221     diff_items += f",abs({_t(f'rl.{n - 1}')}-{_t(f'rl.{n - 2}')})"
222     rip_sum = "+".join(_t(f"rd.{k}") for k in range(n - 1))
224     pack_vals = [
225         _t("me"), _t("mb"), _t("lm"), _t("lp"), _t("ri"),
226         _t("bl"), _t("rl"), _t("rd"), _t("tr"),
227     ]
228     return [
229         _calc("my", f"round({my_expr},6)"),
230         _calc("sxy", sxy_expr),
231         _calc("s", f"round({_t('sxy')}/{sxx_val},8)"),
232         _calc("b", f"round({_t('my')}-{_t('s')}*{mx_val},5)"),
233         _calc("bl", f"round(abs(vsub({_t('e')},{ref_lit})),4)"),
234         _calc("me", f"round(max(abs({_t('e')})),4)"),
235         _calc("mb", f"round(max({_t('bl')}),4)"),
236         _calc("tr", f"round([{tr_items}],4)"),
237         _calc("rl", f"round(vsub({_t('e')},{_t('tr')}),4)"),
238         _calc("rd", f"[{diff_items}]"),
239         _calc("lm", f"round(max(abs({_t('rl')})),4)"),
240         _calc("lp", f"round(max({_t('rl')})-min({_t('rl')}),4)"),
241         _calc("ri", f"round(({rip_sum})/{n - 1},4)"),
242         _set(f"{ax}_stats", pack_vals, append=True),
243     ]
```

这是一个「动作生成器」：它返回的这串动作在运行时会被 `foreach` 执行 4 次，每次 `e` 依次是 `bx_err1`、`bx_err2`、`ax_err1`、`ax_err2`，每次算完往 `${ax}_stats` 追加一行（9 列）。

- **L207**：函数签名：轴名、位置表、拟合下标、回差参考下标。返回一组统计动作。
- **L208**：文档字符串：对 4 组误差数组逐行算：回差、最大误差、自身 LSQ 拟合误差线、去趋势局部残差、相邻波动与纹波指数。
- **L209**：轴名小写。
- **L210**：`n` = 测点总数（X=16，Y/Z=14）。
- **L211**：`m` = 拟合点个数（6 或 5）。
- **L212**：`xs` = 拟合段各点的名义位置，转成 float 列表。例如 X 轴 `[50.0, 100.0, 150.0, 200.0, 250.0, 280.0]`。
- **L213**：`mx_val` = 这些 x 的平均值（生成时就固定算好），保留 8 位小数。
- **L214**：`sxx_val` = Σ(x − mx_val)²（生成时固定算好的常数），保留 8 位小数。它和 `mx_val` 一样属于「横坐标只跟位置表有关，生成时算好即可」的常量。
- **L216**：`ref_lit` = 字符串形式的数组字面量，按 `refs` 把每个点的参考点误差取出来，例如 X 轴是 `[${e.0},${e.1},...,${e.8},${e.8},${e.7},...,${e.0}]`。正向点引用自己，反向点引用同位置正向点。`e.{r}` 表示数组 `e` 的第 r 项。
- **L217**：`my_expr` = 该轮误差在拟合段的平均值表达式 `(${e.3}+...+${e.8})/6`。
- **L218**：`sxy_expr` = 局部拟合的 Σ(x−x̄)(e−ē)。x 偏差在生成时已算成字面量（`round(x - mx_val, 8)`），只留 `(${e.idx}-${my})` 在运行时算。
- **L219**：`tr_items` = 拟合直线在每个测点的值：`位置*${s}+${b}`，位置用生成时的数字常量，逗号连接。这决定了「拟合趋势线」用的是生成时写死的点位置。
- **L220**：`diff_items` = 相邻局部残差绝对差：`abs(rl.k - rl.k+1)`，k 从 0 到 n−2，共 n−1 项。
- **L221**：再补一项 `abs(rl.n-1 - rl.n-2)`（最后一个和倒数第二个的差，是重复的最后一个间隔），让 `rd` 数组长度变成 n，正好和 n 个横轴标签对齐。注意后面纹波指数只取前 n−1 项，所以这个重复项不影响结果。
- **L222**：`rip_sum` = 前 n−1 项 `rd` 相加的表达式（`rd.0 + ... + rd.n-2`）。
- **L224–L227**：`pack_vals` = 要存进一行 stats 的 9 个字段（模板引用）：`me, mb, lm, lp, ri, bl, rl, rd, tr`，对应列号 0~8（见开头的 stats 表）。
- **L228**：返回动作列表。
- **L229**：`my` = 该轮误差在拟合段的平均值，保留 6 位小数。
- **L230**：`sxy` = 局部拟合分子 Σ(x−x̄)(e−ē)。
- **L231**：`s` = 该轮自身趋势线斜率 = `round(sxy / sxx_val, 8)`（注意这里分母直接用生成时的常量 `sxx_val`）。
- **L232**：`b` = 该轮自身趋势线截距 = `round(my − s * mx_val, 5)`。
- **L233**：`bl` = 每点回差数组 = `round(abs(vsub(e, ref_lit)), 4)`。`vsub` 是两个等长数组逐元素相减；`abs` 对数组逐元素取绝对值（测试系统 calc 支持数组函数）；再四舍五入 4 位。
- **L234**：`me` = 最大误差 = `round(max(abs(e)), 4)`。
- **L235**：`mb` = 最大回差 = `round(max(bl), 4)`。
- **L236**：`tr` = 趋势线数组：把 `tr_items`（每个位置 × s + b）四舍五入 4 位。
- **L237**：`rl` = 局部残差数组 = `round(vsub(e, tr), 4)`：该轮误差减掉自身趋势线，去掉整体线性误差后剩下的「局部鼓包」。
- **L238**：`rd` = 相邻波动数组 = 上面拼出的相邻绝对差（长度 n，末尾重复一项）。
- **L239**：`lm` = 最大局部残差幅值 = `round(max(abs(rl)), 4)`。
- **L240**：`lp` = 局部残差峰谷 = `round(max(rl) − min(rl), 4)`。
- **L241**：`ri` = 纹波指数 = `round(前 n−1 个 rd 之和 / (n−1), 4)`。
- **L242**：把 `pack_vals`（9 个值）追加到 `${ax}_stats` 数组末尾。4 轮跑完后，`x_stats` 是一个 4 行 × 9 列的结构：行 0/1/2/3 分别是前 1、前 2、后 1、后 2。
- **L243**：函数结束。

> 为什么局部鼓包要对每一行「各自拟合、各自去趋势」？因为补偿前和补偿后的整体导程误差大小不同，如果共用同一条趋势线会互相污染；各自去自身趋势，才能公平比较补偿前后剩下的局部起伏。

---

### 4.8 `_workbook_blocks`：Excel 两张表的数据块（L246–L386）

这个函数生成两个 `write_excel` 动作的参数块：
- `"main"`：Excel 页「机台号」上属于该轴的那一块（按 `header_row` 拼进整张模板页）；
- `"comp"`：该轴专属页「`X综合数据图表`」的整页内容（4 张数据表 + 4 张 openpyxl 原生折线图）。

```python
246 def _workbook_blocks(axis: str, labels: list[Any]) -> dict[str, dict[str, Any]]:
247     from openpyxl.utils import get_column_letter
249     ax = axis.lower()
250     hr = AXIS_TABLE[axis]["header_row"]
251     nrows_main = hr + 4
252     positions = AXIS_TABLE[axis]["positions"]
253     npos = len(positions)
254     pad_to_w = max(0, 16 - npos)
255     last_col = get_column_letter(6 + npos)
```

- **L246**：函数签名：轴名 + 横轴标签列表，返回 `{"main": 主表块, "comp": 综合数据块}`。
- **L247**：局部导入 `openpyxl` 的列号转字母工具：1→A、7→G、22→V。
- **L249**：轴名小写。
- **L250**：`hr` = 该轴在「机台号」页的表头行号（X=3，Y=8，Z=13）。
- **L251**：`nrows_main` = 主表该轴区块行数 = 表头 + 4 行数据（X=7 行，占第 3~7 行；Y 占 8~12 行；Z 占 13~17 行）。
- **L252**：`positions` = 该轴位置列表。
- **L253**：`npos` = 测点个数（16 或 14）。
- **L254**：`pad_to_w` = 补齐到 16 列需要的空字符串个数（X 有 16 个点 → 0；Y/Z 14 个点 → 2）。作用：让所有轴的数据区都固定占满 G~V 16 列，这样后面的指标列（最大回差、最大误差、备注 / 最大差值等）永远落在固定的 W/X/Y 列，三轴拼在同一张页也不会错位。
- **L255**：`last_col` = 最后一个数据列的列字母：数据从 G 列（第 7 列）开始，放 npos 个，最后一列是第 `6 + npos` 列。X → `V`（22），Y/Z → `T`（20）。

```python
257     note_val = (
258         f"{axis} 脉冲 " + _t(f"{ax}_ppm_old") + "→" + _t(f"{ax}_ppm_new") + "\n"
259         + "LSQ斜率a=" + _t(f"{ax}_sl") + " 截距b=" + _t(f"{ax}_ib") + "\n"
260         + "前误差 " + _t(f"{ax}_stats.0.0") + "/" + _t(f"{ax}_stats.1.0") + "\n"
261         + "后误差 " + _t(f"{ax}_stats.2.0") + "/" + _t(f"{ax}_stats.3.0") + "\n"
262         + "后回差 " + _t(f"{ax}_stats.2.1") + "/" + _t(f"{ax}_stats.3.1")
263     )
```

- **L257–L263**：拼 `note_val`，主表最右边 Y 列合并单元格里的多行备注：
  - **L258**：第一行「X 脉冲 旧值→新值」；
  - **L259**：第二行「LSQ 斜率 a=… 截距 b=…」；
  - **L260**：第三行「前误差 前1最大误差/前2最大误差」；
  - **L261**：第四行「后误差 后1最大误差/后2最大误差」；
  - **L262**：第五行「后回差 后1最大回差/后2最大回差」；
  - **L263**：括号收尾。里面的 `${...}` 都是运行时才替换。

```python
265     main: list[list[Any]] = [[None] * 3 for _ in range(nrows_main)]
266     main[0] = [f"${{sn}} · {SCRIPT_NAME}"]
267     main[1] = ["序号", "内容", "工具", "具体数据"] + [None] * 20 + ["备注"]
268     main[hr - 1] = [None, None, None, f"{axis}轴机械位置", None, None, list(labels)] + [""] * pad_to_w + [
269         "最大回差", "最大误差", note_val,
270     ]
271     if hr == 3:
272         main[2][0], main[2][1], main[2][2] = 1, "三轴精度、重复定位精度", "光栅尺"
```

- **L265**：`main` 先建 `nrows_main` 行，每行先用 `[None, None, None]` 占位（`None` 在 write_excel 里表示「这一格不写」）。后面某些行会被整行替换成更长的行。
- **L266**：第 1 行（`main[0]`）= 标题 `"${sn} · Makera A1S 机型丝杆误差补偿"`；`${{sn}}` 在 f-string 里转义成 `${sn}`，运行时替换为产品序列号。
- **L267**：第 2 行表头：A=序号、B=内容、C=工具、D=具体数据，然后 20 个 `None` 占位（E~X），最后 Y 列 = 备注。`4 + 20 = 24`，所以「备注」落在第 25 列 Y。
- **L268–L270**：`main[hr - 1]` 是该轴的表头行（X = 第 3 行，Y = 第 8 行，Z = 第 13 行）：
  - A/B/C 先留空（后面 X 轴会填、Y/Z 由合并单元格继承）；
  - D = `"X轴机械位置"`；E/F 空；
  - G 开始放 `labels` 列表（write_excel 会把嵌套数组展开成连续单元格，正好占 G~V 或 G~T）；
  - 用 `pad_to_w` 个空字符串补齐到 16 个数据列；
  - 之后依次是 W=「最大回差」、X=「最大误差」、Y=`note_val`（备注）。
- **L271**：只有 X 轴（`hr == 3`）才执行下一行。
- **L272**：给第 3 行（下标 2）的 A/B/C 三格填上：`1`、`三轴精度、重复定位精度`、`光栅尺`。因为后面有 `A3:A17`、`B3:B17`、`C3:C17` 的纵向合并，这三格正好成为横跨 X/Y/Z 三轴区块的总标题行。

```python
273     for i, (tag, idx) in enumerate([("b", 1), ("b", 2), ("a", 1), ("a", 2)]):
274         r_abs = hr + 1 + i
275         d_val = "光栅尺数据" if i == 0 else None
276         e_val = "补偿前" if i == 0 else ("补偿后" if i == 2 else None)
277         main[r_abs - 1] = [None, None, None, d_val, e_val, "第一次" if i % 2 == 0 else "第二次", _t(f"{tag}{ax}_data{idx}")] + [""] * pad_to_w + [
278             _t(f"{ax}_stats.{i}.1"), _t(f"{ax}_stats.{i}.0"),
279         ]
```

- **L273**：循环 4 行数据：`i` 0/1/2/3 分别对应 `("b",1)` 补偿前第 1 次、`("b",2)` 补偿前第 2 次、`("a",1)` 补偿后第 1 次、`("a",2)` 补偿后第 2 次。`tag` 是 b/a，`idx` 是 1/2。
- **L274**：`r_abs` = 该行在 Excel 里的绝对行号：表头行 + 1 + i。X 轴第 4~7 行；Y 轴第 9~12 行；Z 轴第 14~17 行。
- **L275**：`d_val`：D 列只在第一行（i=0）写「光栅尺数据」，后面靠 `D4:D7` 合并显示。
- **L276**：`e_val`：E 列在 i=0 写「补偿前」、i=2 写「补偿后」，i=1/3 留空（靠合并 `E4:E5`、`E6:E7` 显示）。
- **L277–L279**：整行赋值：A/B/C 空；D=`d_val`；E=`e_val`；F=`"第一次"`（i 是偶数）或 `"第二次"`；G=`${bx_data1}` 这样的整个位移数组模板（运行时展开成 G~V/T 的多个单元格）；再补 `pad_to_w` 个空串；最后 W=`${x_stats.i.1}`（最大回差）、X=`${x_stats.i.0}`（最大误差）。
  - 注意这一行列表里 G 位置只是一个数组模板元素，运行时展开会占 npos 个格子，所以后面的空串把 W/X 推到固定列。

```python
280     main_merges = [
281         "A1:X1", "D2:X2", "A3:A17", "B3:B17", "C3:C17",
282         f"D{hr}:F{hr}", f"D{hr + 1}:D{hr + 4}", f"E{hr + 1}:E{hr + 2}", f"E{hr + 3}:E{hr + 4}", f"Y{hr}:Y{hr + 4}",
283     ]
```

- **L280–L283**：主表的合并单元格列表：
  - `A1:X1`：标题横跨 A~X；
  - `D2:X2`：表头「具体数据」横跨 D~X；
  - `A3:A17`、`B3:B17`、`C3:C17`：序号/内容/工具三列从第 3 行竖着合并到第 17 行（覆盖三轴）；
  - `D{hr}:F{hr}`：该轴表头行 D~F 合并显示「X轴机械位置」；
  - `D{hr+1}:D{hr+4}`：D 列 4 行合并「光栅尺数据」；
  - `E{hr+1}:E{hr+2}`：前两行合并「补偿前」；
  - `E{hr+3}:E{hr+4}`：后两行合并「补偿后」；
  - `Y{hr}:Y{hr+4}`：Y 列 5 行合并显示备注（note_val）。

```python
285     st = lambda row_i, col_i: _t(f"{ax}_stats.{row_i}.{col_i}")  # noqa: E731
286     comp: list[list[Any]] = [[None] * 3 for _ in range(25)]
287     comp[0] = [f"${{sn}} · {SCRIPT_NAME} - {axis}轴补偿综合数据（误差=表格机械位置−光栅读数，单位 mm）"]
288     comp[1] = [None, None, None, "机械位置/项目", None, None, list(labels)] + [""] * pad_to_w + ["最大差值/指标", "最大回差"]
```

- **L285**：定义小助手 `st(row_i, col_i)`：生成 `${x_stats.行.列}` 模板引用，后面大量使用。`# noqa: E731` 是让代码检查工具不要抱怨「用 lambda 赋值」。
- **L286**：`comp` 建 25 行 × 3 个 None 占位（后面整行替换）。
- **L287**：第 1 行标题：`${sn} · 脚本名 - X轴补偿综合数据（误差=表格机械位置−光栅读数，单位 mm）`。
- **L288**：第 2 行表头：D=机械位置/项目；G 开始 `labels` 展开；补空到 16 列；W=「最大差值/指标」、X=「最大回差」。

```python
289     comp[2] = [None, None, None, "误差与拟合趋势", "补偿前", "第一次", _t(f"b{ax}_err1")] + [""] * pad_to_w + [st(0, 0), st(0, 1)]
290     comp[3] = [None, None, None, None, None, "第二次", _t(f"b{ax}_err2")] + [""] * pad_to_w + [st(1, 0), st(1, 1)]
291     comp[4] = [None, None, None, None, "拟合趋势", "前第1次LSQ", st(0, 8)] + [""] * pad_to_w + [f"LSQ斜率{_t(f'{ax}_sl')}", ""]
292     comp[5] = [None, None, None, None, "补偿后", "第一次", _t(f"a{ax}_err1")] + [""] * pad_to_w + [st(2, 0), st(2, 1)]
293     comp[6] = [None, None, None, None, None, "第二次", _t(f"a{ax}_err2")] + [""] * pad_to_w + [st(3, 0), st(3, 1)]
```

- **L289**：第 3 行：D=「误差与拟合趋势」、E=「补偿前」、F=「第一次」、G=`${bx_err1}`（前 1 轮误差数组）、W=`stats.0.0`（前 1 最大误差）、X=`stats.0.1`（前 1 最大回差）。
- **L290**：第 4 行：F=「第二次」、G=`${bx_err2}`、W/X=前 2 最大误差/最大回差。
- **L291**：第 5 行：E=「拟合趋势」、F=「前第1次LSQ」、G=`stats.0.8`（前 1 轮的拟合趋势线数组）、W=文字 `LSQ斜率${x_sl}`、X 空。
- **L292**：第 6 行：E=「补偿后」、F=「第一次」、G=`${ax_err1}`、W/X=后 1 最大误差/最大回差。
- **L293**：第 7 行：F=「第二次」、G=`${ax_err2}`、W/X=后 2 最大误差/最大回差。

```python
295     comp[7] = [""]
296     comp[8] = [None, None, None, "每点回差值", None, None, list(labels)] + [""] * pad_to_w + ["最大回差", "单位 mm"]
297     for i in range(4):
298         comp[9 + i] = [None, None, None, "同位置返回差" if i == 0 else None, ("补偿前" if i < 2 else "补偿后") if i in (0, 2) else None, "第一次" if i % 2 == 0 else "第二次", st(i, 5)] + [""] * pad_to_w + [st(i, 1), ""]
```

- **L295**：第 8 行空行占位。
- **L296**：第 9 行：第二张表表头，D=「每点回差值」，G 起 labels，补空，W=「最大回差」、X=「单位 mm」。
- **L297**：循环 4 行（i=0..3）。
- **L298**：第 10~13 行（`comp[9+i]`）：D 列第一行写「同位置返回差」；E 列在 i=0/2 写「补偿前」/「补偿后」；F 列「第一次」/「第二次」；G=`st(i, 5)`（该轮每点回差数组）；补空；W=`st(i, 1)`（该轮最大回差）；X 空。

```python
300     comp[13] = [""]
301     comp[14] = [None, None, None, "局部去趋势残差", None, None, list(labels)] + [""] * pad_to_w + ["残差峰谷", "最大局部幅值"]
302     for i in range(4):
303         comp[15 + i] = [None, None, None, "局部鼓包残差" if i == 0 else None, ("补偿前" if i < 2 else "补偿后") if i in (0, 2) else None, "第一次" if i % 2 == 0 else "第二次", st(i, 6)] + [""] * pad_to_w + [st(i, 3), st(i, 2)]
```

- **L300**：第 14 行空行。
- **L301**：第 15 行：第三张表表头，D=「局部去趋势残差」，W=「残差峰谷」，X=「最大局部幅值」。
- **L302**：循环 4 行。
- **L303**：第 16~19 行：D 首行「局部鼓包残差」；E 前/后；F 第一次/第二次；G=`st(i, 6)`（局部残差数组 `rl`）；W=`st(i, 3)`（残差峰谷 `lp`）；X=`st(i, 2)`（最大局部幅值 `lm`）。

```python
305     comp[19] = [""]
306     comp[20] = [None, None, None, "相邻波动(纹波表征)", None, None, list(labels)] + [""] * pad_to_w + ["纹波指数", "单位 mm"]
307     for i in range(4):
308         comp[21 + i] = [None, None, None, "相邻点波动绝对值" if i == 0 else None, ("补偿前" if i < 2 else "补偿后") if i in (0, 2) else None, "第一次" if i % 2 == 0 else "第二次", st(i, 7)] + [""] * pad_to_w + [st(i, 4), ""]
```

- **L305**：第 20 行空行。
- **L306**：第 21 行：第四张表表头，D=「相邻波动(纹波表征)」，W=「纹波指数」，X=「单位 mm」。
- **L307**：循环 4 行。
- **L308**：第 22~25 行：D 首行「相邻点波动绝对值」；E 前/后；F 第一次/第二次；G=`st(i, 7)`（相邻波动数组 `rd`）；W=`st(i, 4)`（纹波指数 `ri`）；X 空。

```python
310     comp_merges = [
311         f"A1:{last_col}1",
312         "D2:F2", "D3:D7", "E3:E4", "E6:E7",
313         "D9:F9", "D10:D13", "E10:E11", "E12:E13",
314         "D15:F15", "D16:D19", "E16:E17", "E18:E19",
315         "D21:F21", "D22:D25", "E22:E23", "E24:E25",
316     ]
```

- **L310–L316**：综合数据页的合并单元格：
  - `A1:{last_col}1`：标题横跨 A 到最后一个数据列（X 轴到 V，Y/Z 到 T）；
  - `D2:F2`：主表头「机械位置/项目」跨 D~F；
  - 第一张表（3~7 行）：`D3:D7` 合并「误差与拟合趋势」；`E3:E4` 合并「补偿前」；`E6:E7` 合并「补偿后」（第 5 行 E 单独是「拟合趋势」）；
  - 第二张表（9~13 行）：`D9:F9` 表头；`D10:D13` 合并「同位置返回差」；`E10:E11` 合并「补偿前」；`E12:E13` 合并「补偿后」；
  - 第三张表（15~19 行）：`D15:F15`；`D16:D19`；`E16:E17`；`E18:E19`；
  - 第四张表（21~25 行）：`D21:F21`；`D22:D25`；`E22:E23`；`E24:E25`。

```python
317     # 高对比四主色：红/品红=补偿前两轮，绿/蓝=补偿后两轮；拟合线用中性灰，与四主色分开
318     c_pre1, c_pre2, c_post1, c_post2 = "ef4444", "d946ef", "22c55e", "3b82f6"
319     c_trend = "94a3b8"
320     line_charts = [
```

- **L317**：注释说明配色含义。
- **L318**：四主色：红 `ef4444`（补偿前第 1 次）、品红 `d946ef`（补偿前第 2 次）、绿 `22c55e`（补偿后第 1 次）、蓝 `3b82f6`（补偿后第 2 次）。这里是 openpyxl 用的 6 位十六进制（不带 `#`）。
- **L319**：趋势线中性灰 `94a3b8`，和四主色区分开。
- **L320**：开始 4 张 Excel 原生折线图的配置列表。

```python
321     {
322         "title": f"${{sn}} · {axis}补偿前后误差对比",
323         "y_title": "误差 mm", "x_title": "机械位置 mm",
324         "anchor": "B27", "width": 30, "height": 14,
325         "categories": f"G2:{last_col}2",
326         "series": [
327             {"title": "补偿前·第1次", "range": f"G3:{last_col}3", "color": c_pre1},
328             {"title": "补偿前·第2次", "range": f"G4:{last_col}4", "color": c_pre2},
329             {"title": "补偿前拟合趋势", "range": f"G5:{last_col}5", "color": c_trend},
330             {"title": "补偿后·第1次", "range": f"G6:{last_col}6", "color": c_post1},
331             {"title": "补偿后·第2次", "range": f"G7:{last_col}7", "color": c_post2},
332         ],
333     },
```

- **L321–L333**：第 1 张图（误差对比）：
  - **L322**：标题 `${sn} · X补偿前后误差对比`；
  - **L323**：Y 轴标题「误差 mm」，X 轴标题「机械位置 mm」；
  - **L324**：图锚定在 `B27` 单元格（表格数据下方），宽 30、高 14（厘米）；
  - **L325**：横轴分类取第 2 行 G~V/T 的 labels；
  - **L326–L332**：5 条曲线：前 1（第 3 行）、前 2（第 4 行）、前拟合趋势（第 5 行，灰）、后 1（第 6 行）、后 2（第 7 行），各带颜色；
  - **L333**：图配置结束。

```python
334     {
335         "title": f"${{sn}} · {axis}每点回差值",
336         "y_title": "回差 mm", "x_title": "机械位置 mm",
337         "anchor": "B58", "width": 30, "height": 14,
338         "categories": f"G9:{last_col}9",
339         "series": [
340             {"title": "回差·补偿前1", "range": f"G10:{last_col}10", "color": c_pre1},
341             {"title": "回差·补偿前2", "range": f"G11:{last_col}11", "color": c_pre2},
342             {"title": "回差·补偿后1", "range": f"G12:{last_col}12", "color": c_post1},
343             {"title": "回差·补偿后2", "range": f"G13:{last_col}13", "color": c_post2},
344         ],
345     },
```

- **L334–L345**：第 2 张图（每点回差）：标题、坐标轴、锚点 `B58`、宽高、分类行第 9 行、4 条曲线分别取第 10~13 行（对应 4 轮回差数组）。

```python
346     {
347         "title": f"${{sn}} · {axis}局部鼓包残差对比",
348         "y_title": "局部残差 mm", "x_title": "机械位置 mm",
349         "anchor": "B89", "width": 30, "height": 14,
350         "categories": f"G15:{last_col}15",
351         "series": [
352             {"title": "局部残差·补偿前1", "range": f"G16:{last_col}16", "color": c_pre1},
353             {"title": "局部残差·补偿前2", "range": f"G17:{last_col}17", "color": c_pre2},
354             {"title": "局部残差·补偿后1", "range": f"G18:{last_col}18", "color": c_post1},
355             {"title": "局部残差·补偿后2", "range": f"G19:{last_col}19", "color": c_post2},
356         ],
357     },
```

- **L346–L357**：第 3 张图（局部残差）：锚点 `B89`、分类行 15、4 条曲线取第 16~19 行。

```python
358     {
359         "title": f"${{sn}} · {axis}周期纹波表征",
360         "y_title": "相邻波动 mm", "x_title": "机械位置 mm",
361         "anchor": "B120", "width": 30, "height": 14,
362         "categories": f"G21:{last_col}21",
363         "series": [
364             {"title": "相邻波动·补偿前1", "range": f"G22:{last_col}22", "color": c_pre1},
365             {"title": "相邻波动·补偿前2", "range": f"G23:{last_col}23", "color": c_pre2},
366             {"title": "相邻波动·补偿后1", "range": f"G24:{last_col}24", "color": c_post1},
367             {"title": "相邻波动·补偿后2", "range": f"G25:{last_col}25", "color": c_post2},
368         ],
369     },
370 ]
```

- **L358–L369**：第 4 张图（周期纹波）：锚点 `B120`、分类行 21、4 条曲线取第 22~25 行。
- **L370**：`line_charts` 列表结束。

```python
372     widths = {"A": 6, "B": 14, "C": 8, "D": 17, "E": 10, "F": 10, "Y": 38}
373     for col in range(7, 25):
374         widths[get_column_letter(col)] = 11.5
375     blue_cols = [get_column_letter(col) for col in range(7, 7 + min(16, npos))]
376     return {
377         "main": {
378             "sheet": "机台号", "title_row": 1, "rows": main, "merges": main_merges,
379             "bold_rows": [0, 1, hr - 1], "blue_cols": blue_cols, "widths": widths, "number_format": "0.0000",
380         },
381         "comp": {
382             "sheet": f"{axis}综合数据图表", "title_row": 1, "rows": comp, "merges": comp_merges,
383             "bold_rows": [0, 1, 8, 14, 20], "blue_cols": blue_cols, "widths": widths, "number_format": "0.0000",
384             "line_charts": line_charts,
385         },
386     }
```

- **L372**：列宽字典：A=6、B=14、C=8、D=17、E=10、F=10、Y=38（备注列要宽）。
- **L373–L374**：G~X（第 7~24 列）统一列宽 11.5。
- **L375**：`blue_cols` = 数据列集合（G 开始，最多 16 列：X 轴 G~V；Y/Z G~T）。write_excel 会给这些列的加粗表头文字加蓝色。
- **L376**：返回两个块。
- **L377–L380**：`main` 块参数：
  - `sheet`: 写入的工作表名 `"机台号"`；
  - `title_row`: 第 1 行当标题行（大字号、加高）；
  - `rows`: 二维数组（上面拼好的 `main`）；
  - `merges`: 合并区域；
  - `bold_rows`: 需要加粗并加底色的行（相对写入块的行下标 0 起）：0 标题、1 表头、`hr-1` 该轴表头行；
  - `blue_cols`: 蓝色表头列；
  - `widths`: 列宽；
  - `number_format`: `"0.0000"`，数值单元格显示 4 位小数。
- **L381–L385**：`comp` 块参数：工作表名 `"{axis}综合数据图表"`（如 `X综合数据图表`），同样 `title_row: 1`、`rows`、`merges`、`blue_cols`、`widths`、`number_format`；`bold_rows: [0, 1, 8, 14, 20]` 对应标题行、总表头行、第 9/15/21 行三个分表表头（0 起下标 8/14/20）；额外带 `line_charts` 四张原生图表。
- **L386**：函数结束。

> 补充：`write_excel` 在测试系统里执行。三个轴都往同一个 `${sn}.xlsx` 写：X 写「机台号」第 3~7 行 + 新建「X综合数据图表」；Y 写 8~12 行 + 「Y综合数据图表」；Z 写 13~17 行 + 「Z综合数据图表」。所以同一个序列号最终得到一个包含 4 个 sheet、12 张原生折线图的 Excel。同一轴重测时会覆盖该轴所在单元格并清掉该表旧图，不会叠加重复图。

---

### 4.9 `build_axis_step`：单个轴的完整测试项（L389–L551）

```python
389 def build_axis_step(axis: str, tolerance: float = 0.02, grating_comm: str = "sad350") -> dict[str, Any]:
390     info = AXIS_TABLE[axis]
391     ax = axis.lower()
392     positions = list(info["positions"])
393     labels = list(info["labels"])
394     fit_idx = _fit_indices(positions)
395     refs = _backlash_refs(positions)
```

- **L389**：函数签名。`axis` 轴名；`tolerance` 最终复检判据（默认 0.02 mm）；`grating_comm` 光栅通讯项名称（默认 `"sad350"`，即数据库预置的「光栅尺通讯」通讯项）。返回一个 `test` 测试项字典。
- **L390**：取出该轴配置。
- **L391**：小写轴名。
- **L392–L393**：复制位置和标签列表。
- **L394**：计算正向拟合段下标（如 X `[3..8]`）。
- **L395**：计算每个点的回差参考下标。

```python
397     actions: list[dict[str, Any]] = [
398         _set(f"pos_list_{ax}", positions),
399         _set(f"{ax}_start_pos", info["start_pos"]),
400         _set(f"{ax}_direction", -1),
```

- **L397**：开始拼动作列表 `actions`。
- **L398**：把位置列表存成运行时数组变量 `${pos_list_x}`（后面 `foreach` 和拟合都会引用它）。
- **L399**：起点 `${x_start_pos}` = 0.0。
- **L400**：方向 `${x_direction}` = -1（表格正位置对应机器负坐标）。

```python
401         {
402             "type": "confirm",
403             "message": f"第 {axis} 轴工装与光栅换装提示：请把唯一的光栅尺安装到 {axis} 轴工装上并调节装配工装",
404             "detail": f"核对：{info['fixture_hint']}。全程光栅只读取读数器 X 通道。确认后进入手动点动窗口微调位置。",
405         },
406         {
407             "type": "manual_jog",
408             "message": f"请手动调节 {axis} 轴工装与光栅对位（可点动各轴、看坐标；下方按钮可 恢复/回零/解锁/暂停），完成后点【完成调整，继续测试】",
409             "detail": "关闭本窗后先确认光栅尺设置并做状态字防呆校验，再回机械零点、清零光栅开始补偿测试。",
410             "axes": ["X", "Y", "Z"],
411             "step": 1,
412             "feed": 600,
413         },
```

- **L401–L405**：第 1 个 `confirm` 弹窗：提示第 X 轴工装与光栅换装，detail 显示 `fixture_hint` 并说明全程只读读数器 X 通道，确认后进入手动点动窗口。操作员必须点确认才能继续。
- **L406–L413**：`manual_jog` 通用手动点动窗口：可点动 X/Y/Z 三轴、看坐标，窗口内有恢复/回零/解锁/暂停按钮；`axes` 指定可点动的轴，`step: 1` 点动步距，`feed: 600` 点动速度。完成后点「完成调整，继续测试」。

```python
414         {
415             "type": "confirm",
416             "message": f"{axis} 轴光栅尺设置确认（防呆）：请确认光栅尺读数器设置无误后点确认",
417             "detail": "必须满足：① 单位为 毫米 mm（非英寸）；② 直径测量模式已关闭（直径 bit=0，否则读数翻倍）；③ 分辨率小数位 ≥2 位（≤0.01mm，建议 0.001mm）；④ 光栅尺已换装固定在 " + axis + " 轴方向、线缆接 X 通道、无卡滞或线束拉扯。确认后脚本将自动读取状态字复核并执行回读清零。",
418         },
419         _exec("unlock", {"timeout_ms": 10000}),
420     ]
```

- **L414–L418**：第 2 个 `confirm` 弹窗：让操作员核对读数器设置 4 条：① 单位毫米；② 直径模式关闭（否则读数翻倍）；③ 小数位 ≥2（分辨率 ≤0.01mm，建议 0.001mm）；④ 尺已装好在当前轴方向、线缆接 X 通道、无卡滞拉扯。确认后会自动读状态字复核并清零。
- **L419**：`unlock`：解除机器报警/急停锁定（`$X`），超时 10 秒。
- **L420**：初始动作列表结束。

```python
421     if axis != "Z":
422         actions.append(_exec("move_machine", {"axis": "Z", "position": -10, "feed": 300, "tolerance": 0.1, "timeout_ms": 60000}))
```

- **L421–L422**：如果当前不是 Z 轴，先把 Z 轴移到 -10 的安全位置（靠近顶部，避免移动 X/Y 时撞刀或撞工装）。测 Z 轴本身时不做这一步。

```python
424     # 机器回零并到机械起点 → 光栅状态字防呆 → 回读校验清零
425     actions += [
426         _exec("home", {"timeout_ms": 120000}),
427         _exec("wait_motion", {"timeout_ms": 120000, "settle_ms": 400, "poll_ms": 100}),
428         _exec("move_machine", {"axis": axis, "position": _t(f"{ax}_start_pos"), "feed": info["feed"], "tolerance": 0.08, "timeout_ms": 60000}),
429         _exec("读取状态解码", {"稳定次数": 3, "重试次数": 3}, save_as=f"{ax}_gr_st", comm=grating_comm),
```

- **L425**：追加动作到列表。
- **L426**：`home` 全轴回零，最多等 120 秒。
- **L427**：`wait_motion` 等运动完全停止，`settle_ms: 400` 停稳 400ms，`poll_ms: 100` 每 100ms 查一次，最多 120 秒。
- **L428**：`move_machine` 把被测轴走到 `${x_start_pos}`（0），速度 `info["feed"]`，到位容差 0.08mm，超时 60 秒。
- **L429**：`读取状态解码`：读光栅状态字并解析成中文键（单位、直径、X轴小数位……），稳定 3 次、重试 3 次，结果存 `${x_gr_st}`，走 `sad350` 通讯项。

```python
430         {"type": "assert", "actual": _t(f"{ax}_gr_st.单位"), "operator": "equals", "expected": 0,
431          "message": f"{axis} 轴光栅尺防呆拦截：当前单位不是毫米（状态字单位 bit != 0，疑似英寸模式），已拒绝测量"},
432         {"type": "assert", "actual": _t(f"{ax}_gr_st.直径"), "operator": "equals", "expected": 0,
433          "message": f"{axis} 轴光栅尺防呆拦截：X 通道直径模式未关闭（直径 bit != 0，读数会翻倍），已拒绝测量"},
434         {"type": "assert", "actual": _t(f"{ax}_gr_st.X轴小数位"), "operator": "between", "expected": [2, 7],
435          "message": f"{axis} 轴光栅尺防呆拦截：X 轴小数位不在 2~7 范围（分辨率需 ≤0.01mm），已拒绝测量"},
```

- **L430–L431**：断言状态字 `单位 == 0`（0 表示毫米）；否则拦截，疑似英寸模式。
- **L432–L433**：断言 `直径 == 0`（直径模式关闭）；否则读数翻倍，拦截。
- **L434–L435**：断言 `X轴小数位` 在 `[2, 7]` 之间（至少 2 位小数，即分辨率 ≤0.01mm）；否则拦截。

```python
436         _exec("清零X轴", dict(GR_CLEAR_PARAMS), save_as=f"{ax}_clr_b", comm=grating_comm),
437         _exec("读取X轴坐标", dict(GR_READ_PARAMS), save_as="g0", comm=grating_comm),
438         {"type": "foreach", "items": _t(f"pos_list_{ax}"), "variable": "pos", "actions": _measure_body(axis, "b", 1, grating_comm)},
439         {"type": "foreach", "items": _t(f"pos_list_{ax}"), "variable": "pos", "actions": _measure_body(axis, "b", 2, grating_comm)},
440     ]
```

- **L436**：`清零X轴`（带回读校验），结果存 `${x_clr_b}`（before）。
- **L437**：`读取X轴坐标`（decimal、稳定 5 次），把清零后的零点读数存 `${g0}`。
- **L438**：`foreach` 遍历 `${pos_list_x}` 每个元素赋给变量 `pos`，执行 `_measure_body(axis, "b", 1, ...)` 生成的动作——**补偿前第 1 轮**。
- **L439**：同样遍历位置表，执行补偿前第 2 轮（`b`，pass 2）。
- **L440**：列表结束。

```python
442     # 最小二乘拟合斜率算脉冲 + 防呆断言
443     actions += _lsq_actions(axis, positions, fit_idx)
444     actions += [
445         {"type": "assert", "actual": _t(f"{ax}_sl"), "operator": "between", "expected": [0.95, 1.05],
446          "message": f"{axis} 轴导程拟合斜率超出合理范围 [0.95, 1.05]（疑似光栅打滑、未清零或读错通道），已拒绝写入脉冲"},
447         {"type": "assert", "actual": _t(f"{ax}_ib"), "operator": "between", "expected": [-0.05, 0.05],
448          "message": f"{axis} 轴导程拟合截距绝对值 >0.05mm（起点清零或预压异常），已拒绝写入脉冲"},
```

- **L442**：注释。
- **L443**：追加 `_lsq_actions` 生成的 6 个 `calc` 动作（算 `yf/xm/ym/sxy/sl/ib`）。
- **L444**：开始追加后续动作。
- **L445–L446**：断言斜率 `sl` 在 `[0.95, 1.05]` 之间；超出就拒绝写脉冲（提示光栅打滑、未清零或读错通道）。
- **L447–L448**：断言截距 `ib` 在 `[-0.05, 0.05]` mm 之间；超出说明起点清零或预压异常，拒绝写脉冲。

```python
449         _exec("config_get", {"key": info["ppm_key"], "timeout_ms": 10000}, save_as=f"{ax}_ppm_old"),
450         _calc(f"{ax}_ppm_new", f"round({_t(f'{ax}_ppm_old')} / {_t(f'{ax}_sl')}, 3)"),
451         _exec("config_set", {"key": info["ppm_key"], "value": _t(f"{ax}_ppm_new"), "timeout_ms": 15000}),
452         _exec("reset", {"timeout_ms": 15000}),
453         {"type": "sleep", "duration_ms": 4500},
454         _exec("wait_for", {
455             "source": "status", "path": "state", "operator": "equals", "expected": "Idle",
456             "timeout_ms": 120000, "poll_ms": 200,
457         }, save_as=f"{ax}_rb_idle"),
```

- **L449**：`config_get` 读当前脉冲当量（键 `alpha_steps_per_mm` 等）存 `${x_ppm_old}`，超时 10 秒。
- **L450**：`calc ppm_new = round(ppm_old / sl, 3)`：新脉冲当量 = 旧值 ÷ 拟合斜率，保留 3 位小数。
- **L451**：`config_set` 把新值写回机器配置，超时 15 秒。
- **L452**：`reset` 复位控制板，让配置生效，超时 15 秒。
- **L453**：`sleep 4500` 毫秒（4.5 秒），等机器重启重连。
- **L454–L457**：`wait_for` 轮询状态：`source: status`、取 `state` 字段，期望等于 `"Idle"`，最多等 120 秒、每 200ms 查一次；结果（成功时的状态）存 `${x_rb_idle}`（rb = reboot）。

```python
458         _exec("home", {"timeout_ms": 120000}),
459         _exec("wait_motion", {"timeout_ms": 120000, "settle_ms": 500, "poll_ms": 100}),
460         _exec("move_machine", {"axis": axis, "position": _t(f"{ax}_start_pos"), "feed": info["feed"], "tolerance": 0.08, "timeout_ms": 60000}),
461         _exec("清零X轴", dict(GR_CLEAR_PARAMS), save_as=f"{ax}_clr_a", comm=grating_comm),
462         _exec("读取X轴坐标", dict(GR_READ_PARAMS), save_as="g0", comm=grating_comm),
463         {"type": "foreach", "items": _t(f"pos_list_{ax}"), "variable": "pos", "actions": _measure_body(axis, "a", 1, grating_comm)},
464         {"type": "foreach", "items": _t(f"pos_list_{ax}"), "variable": "pos", "actions": _measure_body(axis, "a", 2, grating_comm)},
465         _set(f"{ax}_stats", []),
466         {"type": "foreach", "items": [_t(f"b{ax}_err1"), _t(f"b{ax}_err2"), _t(f"a{ax}_err1"), _t(f"a{ax}_err2")],
467          "variable": "e", "actions": _stats_loop_actions(axis, positions, fit_idx, refs)},
468     ]
```

- **L458**：重启后重新 `home` 回零（reset 清了坐标）。
- **L459**：`wait_motion` 等运动停稳（停稳 500ms）。
- **L460**：再次走到起点 `${x_start_pos}`。
- **L461**：再次 `清零X轴`，结果存 `${x_clr_a}`（after）。
- **L462**：再次读零点 `${g0}`（覆盖旧值），作为补偿后测量的基准。
- **L463**：`foreach` 位置表，执行补偿后第 1 轮（`a`，pass 1）。
- **L464**：补偿后第 2 轮（`a`，pass 2）。
- **L465**：把 `${x_stats}` 初始化为空数组 `[]`（覆盖旧值，避免重测残留）。
- **L466–L467**：`foreach` 遍历 4 个误差数组（前 1、前 2、后 1、后 2），变量 `e` 依次取数组，执行 `_stats_loop_actions` 的动作——每次往 `stats` 追加一行 9 列统计。
- **L468**：列表结束。

```python
470     blocks = _workbook_blocks(axis, labels)
471     xlsx_path = "光栅尺数据/${sn}.xlsx"
472     common_xlsx: dict[str, Any] = {"path": xlsx_path, "start_row": 1, "start_col": 1}
474     actions += [
475         _calc(f"{ax}_fmax", f"max({_t(f'{ax}_stats.2.0')}, {_t(f'{ax}_stats.3.0')})"),
476         _exec("write_excel", {**common_xlsx, **blocks["main"]}, save_as=f"{ax}_xlsx_main"),
477         _exec("write_excel", {**common_xlsx, **blocks["comp"]}, save_as=f"{ax}_xlsx_comp"),
```

- **L470**：生成 Excel 两个块（主表 + 综合数据表）。
- **L471**：Excel 相对路径 `光栅尺数据/${sn}.xlsx`（运行时 `${sn}` 换成实际序列号，最终落在测试系统导出目录的 `excel_tables/光栅尺数据/` 下）。
- **L472**：`write_excel` 公共参数：`path` 文件路径、`start_row: 1` 从第 1 行开始写、`start_col: 1` 从第 1 列开始写。
- **L474**：开始追加收尾动作。
- **L475**：`fmax = max(stats.2.0, stats.3.0)`：取补偿后两轮中较大的那个最大误差，作为最终判据值。
- **L476**：`write_excel` 写「机台号」块（`{**common_xlsx, **blocks["main"]}` 把公共参数和 main 块合并）；结果（含生成文件路径 `path`、字节数、sheet、行数）存 `${x_xlsx_main}`。
- **L477**：`write_excel` 写「X综合数据图表」块（含 4 张表 + 4 张原生折线图）；结果存 `${x_xlsx_comp}`。

```python
478         {"type": "print", "label": "导程最小二乘拟合与脉冲", "value": f"{axis} 正向拟合段 {len(fit_idx)} 个位置两轮均值最小二乘：斜率a={_t(f'{ax}_sl')}，截距b={_t(f'{ax}_ib')} mm；{info['ppm_key']} 由 {_t(f'{ax}_ppm_old')} 改为 {_t(f'{ax}_ppm_new')} steps/mm（已重启生效）。光栅防呆：单位mm、直径关闭、小数位 {_t(f'{ax}_gr_st.X轴小数位')}、每点偏差≤5mm 均通过。补偿前两轮最大误差 {_t(f'{ax}_stats.0.0')} / {_t(f'{ax}_stats.1.0')} mm → 补偿后 {_t(f'{ax}_stats.2.0')} / {_t(f'{ax}_stats.3.0')} mm（判据 ≤{tolerance:g} mm）"},
479         {"type": "print", "label": "回差与局部鼓包分析", "value": f"最大回差：补偿前 {_t(f'{ax}_stats.0.1')} / {_t(f'{ax}_stats.1.1')} mm，补偿后 {_t(f'{ax}_stats.2.1')} / {_t(f'{ax}_stats.3.1')} mm（回差不混入导程脉冲，逐点值见 Excel 回差表）。局部鼓包（各行去自身拟合线残差的最大幅值）：补偿前 {_t(f'{ax}_stats.0.2')} / {_t(f'{ax}_stats.1.2')} mm，补偿后 {_t(f'{ax}_stats.2.2')} / {_t(f'{ax}_stats.3.2')} mm；补偿后残差峰谷 {_t(f'{ax}_stats.2.3')} / {_t(f'{ax}_stats.3.3')} mm。若补偿后误差/鼓包仍偏大，优先检查螺母预紧、联轴器松动、导轨平行度与装配应力（位置分布见残差曲线与表格）"},
480         {"type": "print", "label": "周期纹波表征与附件", "value": f"{axis} 周期纹波表征（相邻点去趋势残差平均波动指数，受厘米级测点间距限制反映分段起伏）：补偿前 {_t(f'{ax}_stats.0.4')} / {_t(f'{ax}_stats.1.4')} mm → 补偿后 {_t(f'{ax}_stats.2.4')} / {_t(f'{ax}_stats.3.4')} mm。Excel 已生成（含补偿前后误差原生折线图与局部残差图）并同步 Hub：{_t(f'{ax}_xlsx_main.path')}"},
481         {"type": "assert", "actual": _t(f"{ax}_fmax"), "operator": "lte", "expected": tolerance,
482          "message": f"{axis} 轴补偿后最大误差应 ≤ {tolerance:g} mm（拟合、回差、鼓包、纹波数据已写入 Excel 与报告）"},
483     ]
```

- **L478**：`print` 第 1 段（label = 导程最小二乘拟合与脉冲）：把拟合点数（`len(fit_idx)` 在生成时就填成 6 或 5）、斜率、截距、脉冲键名与旧→新值、已重启生效、状态字校验结果、补偿前后最大误差和判据写成一段文字，输出到报告详情/导出报告。
- **L479**：`print` 第 2 段（回差与局部鼓包分析）：补偿前后最大回差、各轮局部鼓包最大幅值、补偿后残差峰谷；并给出若仍偏大时优先检查螺母预紧、联轴器松动、导轨平行度、装配应力的维护建议。
- **L480**：`print` 第 3 段（周期纹波表征与附件）：补偿前后纹波指数，并打印 Excel 的实际路径 `${x_xlsx_main.path}`——这个路径文本会被测试系统的 `collect_run_attachments` 识别，把 Excel 上传到 Hub 作为附件。
- **L481–L482**：最终断言 `fmax <= tolerance`（lte 即 ≤）：补偿后两轮最大误差都不能超过 0.02mm，否则本测试项判失败（但数据已写入 Excel 和报告）。
- **L483**：收尾动作列表结束。

```python
484     assert len(actions) <= 50, f"{axis} 动作数 {len(actions)} 超 50（当前 {len(actions)}）"
```

- **L484**：生成阶段自检：测试系统规定单个测试项最多 50 个动作（编译器会拒绝超限），超了立刻报错。当前实际 X/Y 各 49 个、Z 48 个（≈上限，所以后面新增动作要谨慎）。

```python
486     st_ref = lambda row_i, col_i: _t(f"{ax}_stats.{row_i}.{col_i}")  # noqa: E731
487     C_PRE1, C_PRE2, C_POST1, C_POST2 = "#ef4444", "#d946ef", "#22c55e", "#3b82f6"
488     C_REF = "#eab308"
489     charts = [
```

- **L486**：小助手：拼 `${x_stats.行.列}` 引用，给下面图表用。
- **L487**：前端图表颜色（带 `#` 的 CSS 色值）：红/品红 = 补偿前两轮，绿/蓝 = 补偿后两轮，与 Excel 图表配色一致。
- **L488**：黄色 `#eab308`，用于 ±公差参考线。
- **L489**：开始 4 组测试报告图表（`charts`），供测试系统页面展示。

```python
490         {
491             "title": f"${{sn}} · {axis}补偿前后误差对比",
492             "y_unit": "mm", "auto_open": True, "x_labels": labels,
493             "ref_lines": [
494                 {"value": tolerance, "label": f"+公差 {tolerance:g}", "color": C_REF},
495                 {"value": -tolerance, "label": f"-公差 {tolerance:g}", "color": C_REF},
496             ],
497             "series": [
498                 {"name": "补偿前·第1次", "values": _t(f"b{ax}_err1"), "color": C_PRE1},
499                 {"name": "补偿前·第2次", "values": _t(f"b{ax}_err2"), "color": C_PRE2},
500                 {"name": "补偿后·第1次", "values": _t(f"a{ax}_err1"), "color": C_POST1},
501                 {"name": "补偿后·第2次", "values": _t(f"a{ax}_err2"), "color": C_POST2},
502             ],
503         },
```

- **L490–L503**：图 1（补偿前后误差对比）：
  - **L491**：标题 `${sn} · X补偿前后误差对比`；
  - **L492**：Y 轴单位 mm；`auto_open: True` 表示测试完成后自动弹出这张图；横轴标签用 `labels`；
  - **L493–L496**：两条参考线 `+tolerance` / `-tolerance`，黄色，标签「+公差 0.02 / -公差 0.02」；
  - **L497–L502**：4 条曲线：前 1、前 2、后 1、后 2 的误差数组，颜色对应；
  - **L503**：图 1 结束。

```python
504         {
505             "title": f"${{sn}} · {axis}局部鼓包（去趋势残差）",
506             "y_unit": "mm", "auto_open": False, "x_labels": labels,
507             "ref_lines": [
508                 {"value": tolerance, "label": f"+{tolerance:g}", "color": C_REF},
509                 {"value": -tolerance, "label": f"-{tolerance:g}", "color": C_REF},
510             ],
511             "series": [
512                 {"name": "补偿前·残差1", "values": st_ref(0, 6), "color": C_PRE1},
513                 {"name": "补偿前·残差2", "values": st_ref(1, 6), "color": C_PRE2},
514                 {"name": "补偿后·残差1", "values": st_ref(2, 6), "color": C_POST1},
515                 {"name": "补偿后·残差2", "values": st_ref(3, 6), "color": C_POST2},
516             ],
517         },
```

- **L504–L517**：图 2（局部鼓包 / 去趋势残差）：`auto_open: False`（不自动弹）；同样有 ±公差参考线；4 条曲线取 stats 第 6 列（`rl` 残差数组）行 0~3。
- **L518–L527**：图 3（周期纹波表征）：标题、单位 mm、不自动弹、4 条曲线取 stats 第 7 列（`rd` 相邻波动数组）。没有公差参考线。
- **L528–L537**：图 4（光栅实测行程值）：标题、单位 mm、不自动弹、4 条曲线取原始位移数组 `bx_data1/bx_data2/ax_data1/ax_data2`，便于检查行程本身是否正常。

```python
540     return {
541         "type": "test",
542         "id": f"lead_comp_{ax}",
543         "name": f"{axis} 轴丝杆导程精度补偿（复检 ≤{tolerance:g}mm）",
544         "protocol": "carvera",
545         "timeout_ms": 2400000,
546         "retries": 0,
547         "retry_ask": False,
548         "on_fail": "continue",
549         "charts": charts,
550         "actions": actions,
551     }
```

- **L540–L551**：返回测试项字典：
  - **L541**：`type: "test"` 测试节点；
  - **L542**：`id: lead_comp_x / y / z`（全局唯一）；
  - **L543**：名称含轴名和判据，如 `X 轴丝杆导程精度补偿（复检 ≤0.02mm）`（`:g` 让 0.02 不会显示多余尾零）；
  - **L544**：`protocol: "carvera"`（A1S 的上位机协议）；
  - **L545**：`timeout_ms: 2400000` = 40 分钟（整轴流程包含多次回零、重启、4 轮 14~16 点走位，留足时间）；
  - **L546**：`retries: 0`：失败不自动重试；
  - **L547**：`retry_ask: False`：失败后不弹窗问操作员是否重测；
  - **L548**：`on_fail: "continue"`：这个测试项失败也继续下一个轴，保证一次能拿到全机三轴报告；
  - **L549**：`charts`：上面 4 组图表；
  - **L550**：`actions`：全部动作列表；
  - **L551**：结束。

---

### 4.10 `build_flow`：整份流程（L554–L564）

```python
554 def build_flow(product_model: str = "05-MA_A1S", station_code: str = "", tolerance: float = 0.02) -> dict[str, Any]:
555     return {
556         "schema_version": 2,
557         "name": SCRIPT_NAME,
558         "product_model": product_model,
559         "station_code": station_code,
560         "variables": {},
561         "subflows": {},
562         "max_retests": 10,
563         "steps": [build_axis_step(axis, tolerance) for axis in ("X", "Y", "Z")],
564     }
```

- **L554**：函数签名：产品型号默认 `05-MA_A1S`；工站代码默认空字符串；判据默认 0.02mm。
- **L555**：返回流程字典。
- **L556**：`schema_version: 2`：流程定义格式版本 2（控制流格式，测试项是 `test` 节点）。
- **L557**：流程名 `Makera A1S 机型丝杆误差补偿`。
- **L558**：产品型号（更新已有脚本时沿用数据库里的值）。
- **L559**：工站代码（空字符串表示原样/不限）。
- **L560**：`variables: {}`：流程级变量为空（所有运行时变量由动作里的 `set/calc` 动态创建）。
- **L561**：`subflows: {}`：没有子流程。
- **L562**：`max_retests: 10`：流程允许的最大重测次数 10。
- **L563**：`steps`：按 X、Y、Z 顺序生成三个测试项节点。
- **L564**：结束。

---

### 4.11 `compile_for_db`：连着数据库信息做编译校验（L567–L581）

```python
567 def compile_for_db(db_path: str | Path, flow: dict[str, Any]) -> dict[str, Any]:
568     from testsystem.compiler import compile_script
570     conn = sqlite3.connect(str(db_path))
571     try:
572         comm_types = {row[0]: row[1] or row[0] for row in conn.execute("SELECT name, protocol FROM protocol_configs")}
573         comm_configs: dict[str, dict[str, Any]] = {}
574         for name, raw in conn.execute("SELECT name, config_json FROM protocol_configs"):
575             try:
576                 comm_configs[name] = json.loads(raw)
577             except (TypeError, ValueError):
578                 comm_configs[name] = {}
579     finally:
580         conn.close()
581     return compile_script(flow, comm_types, comm_configs)
```

- **L567**：函数签名：数据库路径 + 未编译的流程字典，返回编译/规整后的流程。
- **L568**：局部导入测试系统的 `compile_script`（放在函数内，避免模块级就加载一整套后端依赖）。
- **L570**：用 `sqlite3` 打开数据库。
- **L571**：`try...finally` 保证连接最后一定关。
- **L572**：读 `protocol_configs` 表所有通讯项，构造 `comm_types = {通讯项名称: 协议类型}`（协议为空时退回用名称）。编译器用它校验动作里 `comm: "sad350"` 这样的引用是否存在。
- **L573**：准备 `comm_configs`（通讯项名称 → 配置字典）。
- **L574**：遍历 `name, config_json` 两列。
- **L575–L576**：把配置 JSON 字符串解析成字典，存进 `comm_configs[name]`。
- **L577–L578**：如果配置为空或不是合法 JSON（`TypeError` / `ValueError`），存空字典 `{}`，不报错。
- **L579–L580**：无论成功失败都关闭数据库连接。
- **L581**：调用 `compile_script(flow, comm_types, comm_configs)`：校验整份 v2 流程（名称、产品、工站、节点 ID 唯一、嵌套、动作合法性、通讯项存在、图表格式、动作数 ≤50 等），出错抛 `ScriptValidationError`；通过后返回补齐默认值的规范化流程。模板 `${...}` 在这个阶段不动，留给运行时算。

---

### 4.12 `write_json_script`：导出 JSON（L584–L588）

```python
584 def write_json_script(compiled: dict[str, Any], path: str | Path = DEFAULT_JSON_OUT) -> str:
585     out = Path(path).resolve()
586     out.parent.mkdir(parents=True, exist_ok=True)
587     out.write_text(json.dumps(compiled, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
588     return str(out)
```

- **L584**：函数签名：编译后的流程字典 + 输出路径（默认 `data/Makera A1S 机型丝杆误差补偿.json`），返回最终绝对路径字符串。
- **L585**：转成绝对路径。
- **L586**：父目录不存在就创建（`parents=True` 多级创建，`exist_ok=True` 已存在不报错）。
- **L587**：把流程写成 UTF-8 文本：`ensure_ascii=False` 中文不转义成 `\uXXXX`；`indent=2` 两格缩进美化；末尾加换行。
- **L588**：返回路径字符串，写进后面的结果摘要。

---

### 4.13 `update_database`：读库、生成、备份、写库、登记 Hub 同步（L591–L684）

```python
591 def update_database(
592     db_path: str | Path = DEFAULT_DB,
593     script_id: int = DEFAULT_SCRIPT_ID,
594     *,
595     create_new: bool = False,
596     dry_run: bool = False,
597     tolerance: float = 0.02,
598     json_out: str | Path | None = DEFAULT_JSON_OUT,
599 ) -> dict[str, Any]:
600     from testsystem.compiler import lint_script
601     from testsystem.database import Database
602     from testsystem.hubsync import master as hub_master
```

- **L591–L599**：函数签名和默认值。`*` 后面是仅关键字参数：`create_new` 新建而不是更新、`dry_run` 只校验不写库、`tolerance` 复检判据、`json_out` JSON 输出路径（None 表示不写 JSON）。
- **L600**：导入静态检查 `lint_script`（检查流程里可疑写法，返回警告列表，不阻止写入）。
- **L601**：导入数据库封装 `Database`（提供事务等能力）。
- **L602**：导入 Hub 同步主控模块 `hub_master`（写脚本后登记待同步）。

```python
604     db_path = Path(db_path).resolve()
605     conn = sqlite3.connect(str(db_path))
606     conn.row_factory = sqlite3.Row
607     try:
608         row = conn.execute("SELECT * FROM scripts WHERE id = ?", (script_id,)).fetchone()
609     finally:
610         conn.close()
```

- **L604**：数据库路径转绝对路径。
- **L605**：打开数据库连接。
- **L606**：设置行工厂 `sqlite3.Row`，这样查询结果可以像字典一样用列名取（`row["version"]`）。
- **L607**：try 包住查询。
- **L608**：查 `scripts` 表里指定 id 的整行，取一行结果（没有则 `None`）。
- **L609–L610**：查完关闭连接。

```python
612     if create_new:
613         product_model, station_code = "05-MA_A1S", ""
614     elif row is not None:
615         product_model = row["product_model"] or "05-MA_A1S"
616         station_code = row["station_code"] or ""
617     else:
618         raise SystemExit(f"数据库 {db_path} 中不存在 scripts.id={script_id}")
```

- **L612–L613**：`--create` 新建模式：型号默认 `05-MA_A1S`、工站空。
- **L614–L616**：更新模式且行存在：沿用数据库里现有的 `product_model`（空则回落默认）和 `station_code`（空则空）。
- **L617–L618**：既不是新建、id 又不存在：打印错误信息并退出程序。

```python
620     raw_def = json.loads(row["definition_json"]) if row is not None else None
621     flow = build_flow(product_model, station_code, tolerance)
622     compiled = compile_for_db(db_path, flow)
623     warnings = lint_script(compiled)
625     out_path = write_json_script(compiled, json_out) if json_out is not None else None
```

- **L620**：如果库里已有旧记录，把旧 `definition_json` 解析出来存 `raw_def`，用于备份；新建时为 `None`。
- **L621**：生成新的原始流程定义（三轴测试项）。
- **L622**：连数据库信息编译校验，得到规范化流程。
- **L623**：跑静态检查，得到警告列表 `warnings`（例如某些可能不推荐的写法），仅提示不拦截。
- **L625**：如果要求导出 JSON（`json_out` 不为 None），就写文件并记录路径，否则为 None（`--no-json`）。

```python
626     info: dict[str, Any] = {
627         "name": compiled["name"],
628         "product_model": compiled["product_model"],
629         "station_code": compiled.get("station_code", ""),
630         "step_count": len(compiled.get("steps") or []),
631         "steps": [s["name"] for s in compiled.get("steps") or []],
632         "actions_per_step": [len(s.get("actions") or []) for s in compiled.get("steps") or []],
633         "lint_warnings": warnings,
634         "json_out": out_path,
635         "dry_run": dry_run,
636         "mode": "create" if create_new else "in-place",
637     }
638     if dry_run:
639         return info
```

- **L626–L637**：汇总结果字典：
  - `name` 流程名；`product_model` 型号；`station_code` 工站；
  - `step_count` 测试项个数；
  - `steps` 每个测试项的名字列表；
  - `actions_per_step` 每个测试项的动作数量（方便确认没超 50）；
  - `lint_warnings` 静态检查警告；
  - `json_out` 导出的 JSON 路径；
  - `dry_run` 是否干跑；
  - `mode` 是 `create` 还是 `in-place`。
- **L638–L639**：`dry_run` 为真就直接返回，**不碰数据库**。

```python
641     db = Database(str(db_path))
642     now = utc_now()
643     with db.transaction() as connection:
644         if create_new:
645             cursor = connection.execute(
646                 "INSERT INTO scripts(uid, name, product_model, station_code, version, enabled, definition_json, step_count, created_at, updated_at) "
647                 "VALUES (?, ?, ?, ?, 1, 1, ?, ?, ?, ?)",
648                 (
649                     new_id("flow"), compiled["name"], compiled["product_model"], compiled.get("station_code", ""),
650                     json_dumps(compiled), len(compiled.get("steps") or []), now, now,
651                 ),
652             )
653             target_id = int(cursor.lastrowid)
654             info["script_id"] = target_id
```

- **L641**：用测试系统的 `Database` 打开同一数据库。
- **L642**：取当前 UTC 时间字符串 `now`。
- **L643**：开启事务（`with` 块正常结束提交，抛异常自动回滚）。
- **L644**：如果是新建模式。
- **L645–L652**：执行 INSERT：写 `uid`（`new_id("flow")` 生成）、`name`、`product_model`、`station_code`、`version` 硬编码 1、`enabled` 硬编码 1、`definition_json`（`json_dumps(compiled)` 序列化）、`step_count`、`created_at`/`updated_at` 都填 `now`。参数化 `?` 占位防注入。
- **L653**：`cursor.lastrowid` 拿到刚插入行的自增 id。
- **L654**：把新 id 写进结果 `info["script_id"]`。

```python
655         else:
656             target_id = int(script_id)
657             info["script_id"] = target_id
658             info["old_version"] = int(row["version"])
659             backup_dir = db_path.parent / "backups"
660             backup_dir.mkdir(parents=True, exist_ok=True)
661             stamp = now.replace(":", "").replace("-", "").replace(".", "")
662             backup_path = backup_dir / f"script{target_id}-v{row['version']}-before-leadscrew-{stamp}.json"
663             backup_path.write_text(
664                 json.dumps({
665                     "id": target_id, "name": row["name"], "version": row["version"],
666                     "backed_up_at": now, "definition": raw_def,
667                 }, ensure_ascii=False, indent=2),
668                 encoding="utf-8",
669             )
670             info["backup"] = str(backup_path)
671             connection.execute(
672                 "UPDATE scripts SET name = ?, product_model = ?, station_code = ?, version = version + 1, enabled = 1, "
673                 "definition_json = ?, step_count = ?, updated_at = ? WHERE id = ?",
674                 (
675                     compiled["name"], compiled["product_model"], str(compiled.get("station_code") or ""),
676                     json_dumps(compiled), len(compiled.get("steps") or []), now, target_id,
677                 ),
678             )
```

- **L655**：否则是原地更新模式。
- **L656**：`target_id` = 传入的 script_id。
- **L657**：结果里记下 `script_id`。
- **L658**：结果里记下旧版本号 `old_version`。
- **L659**：备份目录 = 数据库同级的 `backups` 目录（如 `src/data/backups`）。
- **L660**：创建备份目录（存在不报错）。
- **L661**：把时间字符串里的 `:`、`-`、`.` 去掉，做成文件名安全的 `stamp`（Windows 文件名不能带冒号）。
- **L662**：备份文件名 `script30-v17-before-leadscrew-20261229T...json`（含脚本 id、旧版本、时间戳，不会覆盖以前的备份）。
- **L663–L669**：把旧脚本的 id、名称、版本、备份时间、旧定义 `raw_def` 以漂亮 JSON 写入备份文件。
- **L670**：结果里记下备份路径 `info["backup"]`。
- **L671–L678**：UPDATE 语句更新已有行：`name`、`product_model`、`station_code`、`version = version + 1`（数据库自己 +1）、`enabled = 1`（重新启用）、`definition_json`、`step_count`、`updated_at`；`WHERE id = target_id`。

```python
679         try:
680             hub_master.enqueue_flow(connection, target_id)
681         except Exception as exc:  # noqa: BLE001
682             info["hub_enqueue_note"] = str(exc)
683     info["new_version"] = 1 if create_new else int(row["version"]) + 1
684     return info
```

- **L679–L680**：在同一个事务里调用 `hub_master.enqueue_flow(connection, target_id)`，往 Hub 同步队列登记这条脚本待同步（upsert），和写库同生共死，保证不漏同步。
- **L681–L682**：如果登记失败（比如旧库没有同步表、Hub 同步未启用等），不中断整个更新，只把异常文字记到 `info["hub_enqueue_note"]` 里，结果里能看到。
- **L683**：`new_version`：新建算 1，更新算旧版本 + 1。
- **L684**：返回结果字典（`main` 里会打印成 JSON）。

---

### 4.14 `main`：命令行入口（L687–L705）

```python
687 def main() -> None:
688     parser = argparse.ArgumentParser(description="生成/更新独立脚本「Makera A1S 机型丝杆误差补偿」（最小二乘纯脚本版）")
689     parser.add_argument("--db", default=str(DEFAULT_DB), help="数据库路径（默认 src/data/testsystem.db）")
690     parser.add_argument("--id", type=int, default=DEFAULT_SCRIPT_ID, help="要原地更新的独立脚本 id（默认 30）")
691     parser.add_argument("--create", action="store_true", help="在库里新建一条脚本而不是更新 --id 对应脚本")
692     parser.add_argument("--tolerance", type=float, default=0.02, help="复检最大误差判据 mm（默认 0.02）")
693     parser.add_argument("--json-out", default=str(DEFAULT_JSON_OUT), help="导出的可导入 JSON 脚本路径")
694     parser.add_argument("--no-json", action="store_true", help="不导出 JSON 文件")
695     parser.add_argument("--dry-run", action="store_true", help="只编译校验并导出 JSON，不写数据库")
696     args = parser.parse_args()
697     info = update_database(
698         args.db, args.id, create_new=args.create, dry_run=args.dry_run,
699         tolerance=args.tolerance, json_out=None if args.no_json else args.json_out,
700     )
701     print(json.dumps(info, ensure_ascii=False, indent=2))
704 if __name__ == "__main__":
705     main()
```

- **L687**：主函数。
- **L688**：创建命令行解析器，带描述文字。
- **L689**：`--db`：数据库路径，默认 `src/data/testsystem.db`。
- **L690**：`--id`：要原地更新的脚本 id，默认 30（整数）。
- **L691**：`--create`：开关，存在则在库里新建一条脚本（而不是更新 `--id` 那条）。
- **L692**：`--tolerance`：复检最大误差判据 mm，默认 0.02（浮点数）。
- **L693**：`--json-out`：导出 JSON 的路径。
- **L694**：`--no-json`：开关，不导出 JSON。
- **L695**：`--dry-run`：开关，只编译校验并导出 JSON，不写数据库。
- **L696**：解析命令行参数到 `args`。
- **L697–L700**：调用 `update_database`：传入 `db`、`id`、`create_new`、`dry_run`、`tolerance`；`--no-json` 时把 `json_out` 传成 `None`，否则用 `--json-out`。
- **L701**：把结果 `info` 以中文可读的 JSON（两格缩进）打印到控制台。
- **L704–L705**：只有直接运行这个文件（`python data/build_a1s_leadscrew_comp_flow.py`）时才调用 `main()`；被别的 Python 文件 `import` 时不会自动跑。

---

## 5. 想改参数去哪改（速查）

| 想改什么 | 改哪里 |
| --- | --- |
| 测点位置 / 标签 | `AXIS_TABLE["X"/"Y"/"Z"]["positions"]` / `["labels"]`（改完必须重新运行生成器导出 JSON 再导入；`fit_idx`、`refs` 和 Excel 残差趋势线横坐标是生成时固化的，运行时只改 `pos_list` 只能影响走位与斜率） |
| 走位速度 | `AXIS_TABLE[*]["feed"]`（X 800 / Y 600 / Z 300） |
| 补偿后合格判据 | 命令行 `--tolerance 0.02`，或 `build_flow` / `build_axis_step` 的 `tolerance` 默认值 |
| 光栅读数稳定性 / 超时 / 重试 | `GR_READ_PARAMS`（L100） |
| 光栅清零回读校验 / 稳定性 | `GR_CLEAR_PARAMS`（L101） |
| 光栅通讯项名 | `build_axis_step(..., grating_comm="sad350")`（需库里存在该通讯项，预置项「光栅尺通讯」内部名即 `sad350`） |
| 每点防呆阈值 5mm | `_measure_body` L178 的 `expected: [0, 5.0]` |
| 斜率 / 截距防呆范围 | L445 / L447 的 `expected: [0.95, 1.05]`、`[-0.05, 0.05]` |
| Excel 路径 | `build_axis_step` L471 `光栅尺数据/${sn}.xlsx` |
| Excel 图表位置/颜色 | `_workbook_blocks` L317–L370（`line_charts`） |
| 测试报告图表颜色/自动弹出 | `build_axis_step` L487–L538（`charts`） |
| 要更新的数据库 / 脚本 id | 命令行 `--db` / `--id`（默认 `src/data/testsystem.db` / `30`） |
| 只验证不写库 | `--dry-run` |
| 不导出 JSON | `--no-json` |

---

## 6. 运行方式与产物

```bash
# 只编译校验并导出 JSON，不改数据库
python data/build_a1s_leadscrew_comp_flow.py --dry-run

# 备份旧脚本并原地更新 id=30，同时导出 JSON
python data/build_a1s_leadscrew_comp_flow.py

# 指定数据库 / id / 判据
python data/build_a1s_leadscrew_comp_flow.py --db path/to/testsystem.db --id 30 --tolerance 0.02
# 本机仓库有 .venv 时建议用 .venv 的解释器
.venv\Scripts\python.exe data\build_a1s_leadscrew_comp_flow.py --dry-run
```

产物与副作用：

1. **JSON 文件**：`data/Makera A1S 机型丝杆误差补偿.json`（裸 definition，`schema_version: 2`，含 3 个 `test` 节点和每轴的 `charts`），可直接在流程编排页导入。
2. **数据库备份**（非 `--dry-run` 且更新已有脚本时）：`src/data/backups/script30-v<旧版本>-before-leadscrew-<时间戳>.json`。
3. **数据库更新**：`scripts` 表 id=30 的 `name / product_model / station_code / definition_json / step_count` 更新，`version + 1`，`enabled = 1`，`updated_at` 更新；同一事务向 Hub 同步队列登记 `enqueue_flow`。
4. **控制台输出**：结果摘要 JSON（名称、产品、工站、测试项数、每项动作数、lint 警告、JSON 路径、备份路径、脚本 id、新旧版本等）。

> 注意：脚本本身只生成流程定义，不会连接机器、不会操作光栅尺；真正跑测试时由测试系统按 JSON 执行动作（模板变量在运行时才求值）。
