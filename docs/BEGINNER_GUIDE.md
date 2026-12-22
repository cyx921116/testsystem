# 新手开发指南（小白版）

> 适合谁：会基础 Python（看得懂函数、字典、if/for），**完全没有前端经验**， 想在产线现有系统上自己动手改功能的工程师。 读完你能：看懂代码结构 → 找到要改的位置 → 改完验证不弄坏系统。
> 
> 本文只讲"怎么动手改"。系统架构的完整细节见 [项目开发说明](PROJECT_GUIDE.md)， 页面操作见 [用户使用手册](USER_MANUAL.md)。

**文档地图（按这个顺序学/查）**：

阶段

看哪份

刚接手，想跑起来、学会改代码

本文（新手开发指南）

用 PyCharm 开发（解释器/运行调试/Git 操作）

[PyCharm 开发环境指南](PYCHARM.md)

想懂某个文件/函数为什么这么写

[项目开发说明](PROJECT_GUIDE.md)（当字典查）

要查某个接口的参数/错误码

[接口参考](API.md)

产线机器怎么装、配置、升级

[部署手册](DEPLOY.md)

出了故障不知道哪坏了

[故障排查手册](TROUBLESHOOTING.md)

改完怎么提交、怎么发新版本

[CI/CD 与版本管理](CI_CD.md)

以后想上中心数据库/云端

[路线图](ROADMAP.md)（规划与预留）

## 1. 三分钟看懂这个系统是干什么的

一句话：**扫码 → 跑测试 → 出报告 → 传 MES**。

```
扫码枪输入 SN
    │
    ▼
前端页面（浏览器）  ──HTTP 请求──▶  后端 FastAPI（Python）
                                        │
                                        ├─▶ 按"测试流程"逐项执行：
                                        │     通过"协议"给设备发指令、收应答、做断言
                                        │     （串口 / CAN / TCP / Modbus / 蓝牙 / MQTT / J-Link / Carvera…）
                                        │
                                        ├─▶ 结果写入 SQLite 数据库（data/testsystem.db）
                                        │
                                        ▼
                                   生成报告，可上传 MES
```

三个关键词，全文都会用到：

名词

大白话解释

代码位置

测试流程（脚本）

一份 JSON，描述"测哪几项、每项发什么指令、怎么算合格"

存在数据库 `scripts` 表

协议

一种和设备说话的方式（串口、网口…），统一成"连接/发/收"三个动作

`src/testsystem/protocols.py`

报告

一次测试的完整留档，默认一直保存（管理员删除时先进回收站，可恢复），是 MES 上传的数据源

数据库 `reports` 表

## 2. 先把系统跑起来

改代码前必须会"启动 → 改 → 再看效果"这个循环。

```bash
# 首次：安装 Python 依赖（需要 Python 3.12+ 和 uv）
uv sync

# 启动（开发时都用这条，改完 Python 代码后 Ctrl+C 再执行一次即可）
uv run testsystem
```

浏览器打开 [http://127.0.0.1:8000](http://127.0.0.1:8000)，用 `admin / admin123` 登录。

想在不接设备、不碰自己数据的情况下把整条流程试一遍，可以用演练环境：`uv run python tools/sandbox.py serve`（独立端口 8800 + 临时数据目录 + 虚拟设备 + 虚拟 MES + 演示数据），说明见 README 的「演练环境」。

两个调试利器，先记住：

-   **[http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs)**：FastAPI 自动生成的 API 文档，能直接点开试每个接口，改后端时用它验证最快（要先在系统里登录，未登录会返回 401）；每个接口的字段说明见[接口参考](API.md)；
-   **浏览器按 F12**：打开开发者工具，Console 看前端报错，Network 看每个请求发了什么、回了什么。

**前端改动特别注意**：浏览器里看到的页面是 `src/testsystem/static/` 下的**构建产物**， 不是源码。改了 `src/testsystem/frontend/` 里的任何文件，都必须重新构建才能看到效果：

```bash
npm run build      # 先类型检查再打包，输出到 src/testsystem/static/
```

## 3. 代码地图（改哪里先看这里）

> 项目根目录下每个文件/文件夹（含 `data/`、`build/` 这些不进 git 的）逐个说明， 见 [PyCharm 指南第 9 节](PYCHARM.md)。

### 后端（Python，全在 `src/testsystem/`）

按"改动频率"排序，★越多越常改：

文件

干什么

什么时候改它

`app.py` ★★★

所有 HTTP 接口（API）都定义在这里，约 4100 行

加接口、改接口行为

`protocols.py` ★★★

通讯协议实现（10 个注册名，含内置仿真器；真实协议 9 类 + wifi）

加协议、改仿真应答

`executor.py` ★★

测试执行器：逐项跑测试、做断言、生成报告

加动作类型、加断言操作符

`compiler.py` ★★

流程 JSON 的"体检员"：保存流程时校验合法性

加动作/断言时要同步加白名单

`database.py` ★★

建表语句（SCHEMA）+ 数据库读写方法

加表、加字段

`carvera.py` ★

Carvera 雕刻机的帧协议 + 设备仿真器

改 Carvera 相关

`auth.py` ★

登录、密码、账号权限

改权限规则

`mes.py` / `mes_master.py` ★

MES 报告上传 / 产品工站主数据同步

改 MES 对接

`flasher.py` / `flash_jobs.py` / `flashers/` ★

固件烧录：8 个后端（仿真 / esptool / pyOCD / 峰岹 / Flash Magic / CC2530 / J-Link / 外部工具）+ 固件仓版本化 + 烧录台任务与并行

接真实烧录器、改烧录行为

`hub/` + `hubsync/` ★

主数据服务端与终端同步：outbox 上行、主数据推拉、固件/更新包下载、终端自助接入

改同步行为、Hub 接口

`updater.py`

在线更新：检查 / 下载 / 解包 / 安装（换目录 + 回滚）

改更新链路

`flow_table.py`

Excel 表格导入 / 导出（v1 流程 ↔ xlsx）

改表格列

`signals.py` / `blufi.py` / `report_export.py` / `serial_ports.py`

设备信号点表、蓝牙配网协议、报告 PDF 归档、串口枚举

对应功能改动

`control_flow.py` / `control_compiler.py`

v2 控制流（条件/并行/循环/子流程）的执行与校验

改控制流语义

`data_codec.py`

十进制数值 ↔ 二进制字节的编解码

改数值编码规则

`aging.py` / `aging_worker.py` ★

老化测试：多通道并行循环跑流程，每个通道一个子进程

改老化行为

`audit.py` / `backup.py` / `maintenance.py`

操作日志、数据备份与恢复、后台清理

改日志范围、备份策略

`comm_resources.py`

串口 / 设备的占用登记（同一时间只归一个连接）

加新的独占设备类型

`utils.py`

时间、ID、`${变量}` 模板替换等小工具

很少改

### 前端（Vue 3 + TypeScript，全在 `src/testsystem/frontend/src/`）

目录/文件

干什么

`pages/`

17 个页面，一个页面对应一个 `.vue` 文件（生产测试、老化测试、报告中心、流程编排、通讯配置、设备操控（手动控制/诊断/机器配置三合一）、固件烧录、烧录台、设备控制台、MES 集成、数据同步、系统更新、系统设置、账号权限、登录、未分配功能等）

`lib/api.ts`

所有页面调后端都走这里的 `api()` 函数

`lib/types.ts`

后端数据的 TypeScript 类型定义

`lib/constants.ts`

界面上的中文文案表（动作名、断言名、协议图标…）

`styles/main.css`

全局样式与设计令牌（所有颜色都在这里）

`flow/`

流程编排页的大纲树编辑器与 JSON 编辑器（最复杂的部分，新手先别碰）

`components/`

弹窗、状态徽标等小组件

`stores/`

跨页面共享的状态（登录用户、Toast 提示…）

## 4. 后端第一课：看懂一个 API 是怎么工作的

本项目后端没有类继承那套复杂东西，API 就是**一个函数 + 一行装饰器**。打开 `app.py` 找这个：

```python
@app.get("/api/test-runs/{run_id}")                     # ① 装饰器：GET 请求 + 路径
def get_run(run_id: str) -> dict[str, Any]:             # ② 路径里的 {run_id} 自动变成参数
    """运行详情（状态 + 逐项结果 + 控制流 + 烧录记录）。"""
    return _run(run_id)                                  # ③ 返回值自动转成 JSON 发给浏览器
```

记住这四条规则，就看懂了 80% 的 `app.py`：

1.  `@app.get(...)` / `@app.post(...)` / `@app.put(...)` / `@app.delete(...)` 对应浏览器的四种请求方式；
2.  路径里 `{xxx}` 会作为同名参数传进函数；
3.  函数 `return` 的字典/列表自动变成 JSON 响应；
4.  想报错误给前端，就 `raise HTTPException(404, "中文错误信息")`，前端会弹出这句话。

**带请求体的例子**（POST 提交 JSON）：

```python
class DebugCommandPayload(BaseModel):                   # Pydantic 模型：声明请求体长什么样
    command: str = Field(pattern="^(continue|step|step_action|stop)$")  # 不符合就自动返回 422 错误

@app.post("/api/test-runs/{run_id}/debug")
def control_debug_run(run_id: str, payload: DebugCommandPayload):  # payload 就是请求体
    ...
```

**数据库怎么查**：所有接口都通过全局的 `database` 对象访问 SQLite，常用四个方法：

```python
database.one("SELECT * FROM reports WHERE id = ?", (report_id,))   # 查一行，没有返回 None
database.all("SELECT * FROM users ORDER BY username")               # 查多行，返回列表
database.execute("UPDATE users SET enabled = 0 WHERE username = ?", (name,))  # 增删改
database.setting("mes", {})                                         # 读 settings 表里的配置项
```

> 注意：SQL 里的值一律用 `?` 占位符传参（如上），**不要**用 f-string 拼进 SQL，防止注入。

## 5. 后端第二课：测试流程是怎么跑起来的

这是系统的心脏，看懂这条链，改执行逻辑就不慌了：

```
流程 JSON（存在 scripts 表）
   │  保存时：compiler.py 的 compile_script() 校验合法性（不合法不让存）
   ▼
点击"开始测试"：app.py 创建 test_runs 记录
   ▼
executor.py 的 TestExecutor 在后台线程逐项执行：
   每个测试项 → 按 actions 列表逐个动作执行（`executor.py` 的 `TestExecutor._execute_actions()`）：
     request  → 通过协议发指令并收应答，存进变量
     assert   → 拿变量和期望值比较（_assert 函数），不合格抛 StepFailure
     sleep / set / extract / execute / read_signals / flash / print → 延时 / 赋值 / 文本提数 / 设备操作 / 读取设备信号 / 烧录 / 打印变量
     confirm / input → 执行线程停在这里等员工在弹窗上确认 / 输入数值（接口见 docs/API.md 的 interaction）
   ▼
每项结果写 test_items 表 → 全部结束生成 reports 记录 → 按配置自动传 MES
```

流程 JSON 里一个测试项长这样（和数据库里存的完全一致）：

```json
{
  "id": "voltage",
  "name": "电源电压检查",
  "protocol": "serial",
  "actions": [
    {"type": "request", "data": "AT+VOLTAGE?rn", "save_as": "voltage"},
    {"type": "assert", "actual": "${voltage}", "operator": "between", "expected": [11.5, 12.5]}
  ]
}
```

`${voltage}` 是变量引用：上一步 `save_as: "voltage"` 存的值，这一步取出来用。 实现就是 `utils.py` 里的 `resolve_path()` + `render_template()`，值得花 10 分钟读一遍。

## 6. 前端零基础生存指南

前端只有一个要克服的心理障碍：**文件里混着三种语言**。打开任何一个 `.vue` 文件，都是这个结构：

```vue
<script setup lang="ts">
/** 页面说明注释 */
import { ref } from "vue";           // ① JS 部分：变量和逻辑
const count = ref(0);                 //    ref(0) 创建一个"会触发页面刷新"的变量
const reports = ref([]);              //    列表也这么声明
async function load() {               //    调后端：
  reports.value = await api("/api/reports");   //    返回值直接就是解析好的 JSON
}
</script>

<template>
  <!-- ② HTML 部分：长什么样。{{ }} 里能直接用上面的变量 -->
  <button @click="load">刷新</button>           <!-- @click 是"点击时执行" -->
  <div v-for="r in reports" :key="r.id">{{ r.report_no }}</div>  <!-- v-for 循环渲染 -->
  <p v-if="count > 0">有数据</p>                <!-- v-if 条件显示 -->
</template>

<style scoped>
/* ③ CSS 部分：只管这个组件的样式 */
</style>
```

新手只需要记住 5 个语法： `ref()`、`{{ }}`、`@click`、`v-for`、`v-if`。

**前端怎么调后端**（`lib/api.ts`，全项目统一入口）：

```ts
const data = await api("/api/reports");                          // GET
await api("/api/settings", { method: "PUT", body: form });       // PUT + JSON 请求体
// 出错时 api() 会自动弹出后端返回的中文错误，一般不用自己处理
```

**改数据为什么要用 `.value`**：`ref` 包的变量，在 `<script>` 里读写要 `.value` （`count.value = 1`），在 `<template>` 里直接用（`{{ count }}`）。这是 Vue 的规矩，照做就行。

**两个前端铁律**：

1.  改完前端必须 `npm run build`，浏览器再 Ctrl+F5 强刷，否则看到的还是旧页面；
2.  颜色不要写死在组件里，去 `styles/main.css` 改设计令牌（见任务 2）。

## 7. 动手任务（由浅入深，照着做就能改）

每个任务都按「改哪里 → 怎么改 → 怎么验证」三步走。建议按顺序做一遍， 做完前 4 个就具备日常维护能力了。

### 任务 1：改页面上的文字（纯前端，5 分钟）

目标：把登录页的副标题改掉。

1.  打开 `src/testsystem/frontend/src/pages/LoginPage.vue`，在 `<template>` 里找到要改的中文；
2.  直接改文字，保存；
3.  `npm run build`，浏览器 Ctrl+F5，看到新文字即成功。

> 通用套路：想改哪个页面的文字，就去 `pages/` 里找同名文件。不确定哪个文件时， 在 `src/testsystem/frontend/src` 目录里全局搜索那句文字（编辑器都有全局搜索）。

### 任务 2：改主题颜色（纯 CSS，10 分钟）

目标：把全局的琥珀金主色换成绿色。

1.  打开 `src/testsystem/frontend/src/styles/main.css`，顶部是一群 CSS 变量（设计令牌）： `--primary` 是主色（琥珀金），`--accent` 是辅色（暖橙），还有背景、文字、状态色等一组；
2.  改色值，比如把 `--primary` 改成 `#22c55e;`（绿色）；
3.  `npm run build` + Ctrl+F5。全站的按钮、高亮、发光效果会一起变色—— 这就是"令牌驱动"的好处：**颜色只在这一处定义**。

> 不要直接在组件里写 `color: red`，那样换个主题就漏了。组件里用的都是 `var(--accent)` 这类变量引用。

### 任务 3：给仿真器加一条指令应答（纯后端，10 分钟）

背景：没有真实设备时，系统用 `protocols.py` 里的 `SimulatorProtocol` 假装设备应答。 它内置了几条 AT 指令，我们加一条 `AT+TEMP?` 返回温度。

1.  打开 `src/testsystem/protocols.py`，找到 `SimulatorProtocol.request()` 里的 `builtins` 字典（在编辑器里搜 `builtins = {`）：
    
    ```python
    builtins = {
        "AT+SN?": self.context.get("sn", "UNKNOWN"),
        "AT+VERSION?": "1.0.0",
        "AT+VOLTAGE?": "12.0",
        "AT+SELFTEST?": "PASS",
        "AT+TEMP?": "36.5",        # ← 加这一行
    }
    ```
    
2.  重启服务（Ctrl+C 后 `uv run testsystem`）；
    
3.  验证：打开 [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs)，找到 `POST /api/protocols/{name}/test` 不方便的话，更简单的是在「通讯配置」页把协议切到仿真器，然后到「流程编排」 建一个测试项发 `AT+TEMP?`，跑一次测试看实测值是不是 36.5。
    

> 顺手理解：`SimulatorProtocol` 的应答顺序是"配置的 responses 映射 → builtins → loopback 回显 → default_response"，所以你在通讯配置页也能不改代码定制应答。

### 任务 4：加一个新的断言操作符（前后端联动，30 分钟）

目标：加一个 `startswith`（实际值以某前缀开头）断言。这个任务会带你走通 "编译器 → 执行器 → 前端文案"三处联动，是本项目最典型的改法。

**第 1 处：编译器白名单**（不加的话，保存流程时会报"未知断言操作符"）。

`compiler.py` 开头的 `ASSERT_OPERATORS` 集合：

```python
ASSERT_OPERATORS = {
    "equals", "not_equals", "contains", "not_contains", "regex",
    "gt", "gte", "lt", "lte", "between", "truthy", "exists",
    "startswith",          # ← 加
}
```

**第 2 处：执行器判定逻辑**。

`executor.py` 的 `_assert()` 函数，在 `return` 链里加一个分支：

```python
if operator == "startswith":
    return actual is not None and str(actual).startswith(str(expected))
```

**第 3 处：前端文案**（不加的话，大纲行和详情面板里的操作符下拉显示英文 key）。

`frontend/src/lib/constants.ts` 的 `operatorLabels`：

```ts
export const operatorLabels: Record<string, string> = {
  // ...已有的...
  startswith: "开头是",
};
```

**验证**：

```bash
uv run pytest -q        # 后端测试全过
npm run build           # 前端构建通过
```

然后重启服务，在流程编排里建一个测试项：发 `AT+VERSION?`，断言"实际值 `${version}` 开头是 `1.`"，执行一次看判定是否正确。

> 如果希望新操作符在断言编辑器里有专属的期望值输入形态（比如区间是双输入框）， 再看 `frontend/src/flow/AssertionFields.vue`——它按操作符切换输入控件， 默认走文本输入，一般够用。

### 任务 5：加一个新的 API 接口（后端为主，20 分钟）

目标：加一个"统计各产品测试次数"的接口，并在报告页显示。

**第 1 步：后端**。打开 `app.py`，仿照旁边的接口写（放在报告相关接口附近）：

```python
@app.get("/api/reports/stats/by-product")
def report_stats_by_product() -> list[dict[str, Any]]:
    """按产品型号统计报告数与合格数（报告中心顶部统计用）。"""
    return database.all(
        "SELECT product_model, COUNT(*) AS total, "
        "SUM(CASE WHEN status = 'PASS' THEN 1 ELSE 0 END) AS passed "
        "FROM reports GROUP BY product_model ORDER BY total DESC"
    )
```

重启后先登录系统，再到 [http://127.0.0.1:8000/docs](http://127.0.0.1:8000/docs) 找到这个接口点 "Try it out"，能返回数据即成功。

> 权限说明：`app.py` 里有一个认证中间件统一拦截未登录请求，新接口自动被保护， 不用额外写登录校验；如需"仅管理员"，参考 `auth.py` 里 users 系列接口的做法 （在中间件里按路径放行/拦截）。

**第 2 步：前端调用**（以报告页为例）。打开 `pages/ReportsPage.vue`：

```ts
// <script setup> 顶部
const stats = ref<any[]>([]);
async function loadStats() {
  stats.value = await api("/api/reports/stats/by-product");
}
onMounted(loadStats);        // 页面加载时执行
```

```html
<!-- <template> 里找个位置展示 -->
<div v-for="s in stats" :key="s.product_model">
  {{ s.product_model }}：共 {{ s.total }} 份，合格 {{ s.passed }}
</div>
```

`npm run build` 后刷新页面查看。

### 任务 6：给流程加一种新的动作类型（进阶，1 小时）

目标：加一个 `beep` 动作（让上位机蜂鸣提示，占位实现为打印日志）。

和任务 4 一样是"三处联动"，只是链路更长一点：

1.  **编译器**（`compiler.py`）：文件开头的 `ACTION_TYPES` 集合加入 `"beep"`； 若动作有必填参数，在 `_validate_action()` 里加对应校验分支（参考 `sleep` 的写法）；
    
2.  **执行器**（`executor.py` 的 `TestExecutor._execute_actions()` 里的动作分发处）：加一个分支——
    
    ```python
    if action_type == "beep":
        print("a")                      # Windows 终端响铃；真实场景可换成串口指令
        message = "蜂鸣提示"
        continue
    ```
    
3.  **前端**（`lib/constants.ts` 的 `actionLabels` 加 `beep: "蜂鸣提示"`； 动作参数表单在 `flow/ActionFields.vue`，无参数的动作不加表单也能用）。
    

验证同任务 4：pytest + build + 页面实跑一个含该动作的流程。

### 任务 7：给数据库表加字段（30 分钟）

目标：给 `reports` 表加一个"班次"字段 `shift`。

本项目不用迁移工具，模式是"**建表语句 + 启动时补列**"，照抄现有写法：

1.  `database.py` 的 `SCHEMA` 里找到 `CREATE TABLE IF NOT EXISTS reports`， 在列定义中加上 `shift TEXT NOT NULL DEFAULT '',`；
    
2.  同文件 `initialize()` 方法里（搜 `report_columns = {`，参考 `test_runs` 补 `debug` 列的写法）加：
    
    ```python
    report_columns = {
        row["name"] for row in connection.execute("PRAGMA table_info(reports)").fetchall()
    }
    if "shift" not in report_columns:
        connection.execute("ALTER TABLE reports ADD COLUMN shift TEXT NOT NULL DEFAULT ''")
    ```
    
    这样**老数据库文件**启动时会自动补列，新库则直接按 SCHEMA 建表，两边都不用人工干预；
    
3.  写入端：在生成报告的地方（`executor.py` 搜索 `INSERT INTO reports`）把新字段带上；
    
4.  验证：删掉（或移走）`data/testsystem.db` 重启会建新库；不删重启则走补列逻辑—— 两种都试一次，然后跑 `uv run pytest -q`。
    

### 任务 8：加一种新的通讯协议（进阶，半天）

目标：比如接一个"串口扫码枪专用协议"。理清四个挂点就不难了：

1.  `protocols.py`：写一个类继承 `BaseProtocol`，按需覆盖 `connect()` / `send()` / `receive()` / `request()` / `test_connection()`， 出错统一 `raise ProtocolError("中文原因")`（照抄 `SerialProtocol` 最省事）；
2.  同文件底部的注册表：`PROTOCOL_CLASSES` 加 `"myscanner": MyScannerProtocol`， `DRIVER_MODULES` 加 `"myscanner": "serial"`（依赖的第三方库名，无依赖写 `None`）；
3.  `protocol_definitions.py`：照抄一个现有协议的定义，声明配置页有哪些输入框 （字段名、中文标签、默认值、类型）——**前端配置页是根据这份定义自动生成的， 不用写前端代码**；
4.  验证：重启后「通讯配置」页会出现新协议，填参数点"测试连接"。

> 仿真优先：新协议建议同时支持 `transport: simulator` 或先在 `SimulatorProtocol` 里演练流程，硬件到场再联调，这是本项目的惯例（Carvera 就是这么做的）。

## 8. 改完代码的验收清单

每次改完，按这张清单走一遍再交付（全绿才算完成）：

```bash
uv run pytest -q          # ① 后端全部测试通过（约 1200 个，最后一行看到 passed 就行；跑完约 10 分钟）
npm run typecheck         # ② 前端类型检查（改了 .vue/.ts 才需要）
npm run build             # ③ 前端构建（改了前端必须执行，否则页面不更新）
uv run testsystem         # ④ 重启服务，把改的功能手动点一遍
```

想把系统装到别的电脑上（Windows 免安装包、Linux 服务器）时，打包和部署的命令见 [部署手册](DEPLOY.md)；配置文件、`--check` 自检和日志在它的第五节。

## 9. 出错了怎么办（排错速查）

> 本节是开发时的快速自检。**产线部署层面的故障**（装不上、连不上、硬件占用、多工位冲突等） 有专门的[故障排查手册](TROUBLESHOOTING.md)，按现象查。

**后端报错**：看运行 `uv run testsystem` 那个终端的 traceback，最后一行是错误原因， 往上的第一个"你自己项目文件"的行号就是出错位置。

**前端报错**：浏览器 F12 → Console 红色报错；请求失败看 Network 里那条请求的 Response（后端返回的中文错误信息都在里面）。

现象

大概率原因

改了 Python 没效果

没重启服务

改了前端没效果

没 `npm run build`，或浏览器缓存（Ctrl+F5）

保存流程报"未知断言/动作"

只改了 executor 忘了 compiler 白名单（见任务 4/6）

接口返回 401

没登录或会话过期（服务重启后所有人要重新登录，属正常设计）

接口返回 422

请求体不符合 Pydantic 模型，`detail` 里有哪个字段错了

端口被占用

上一次服务没关干净；启动器一般会自动处理，不行就按提示 taskkill

`uv run pytest` 某条红

读断言输出：expected 和 actual 差在哪，多半是改动影响了旧行为

**改坏了想还原**（项目用 Git 管理）：

```bash
git status                 # 看改了哪些文件
git diff 文件名             # 看具体改了什么
git checkout -- 文件名      # 放弃这个文件的全部改动（还原到上次提交）
```

## 10. 继续深入的学习路线

按这个顺序补基础，遇到不懂的语法现查现用即可，不必先系统学完：

1.  **Python**：官方教程的中文版（装饰器、类型标注、with 语句这三节优先）；
2.  **FastAPI**：官方文档 Tutorial（User Guide）前 5 章，和本项目写法一一对应；
3.  **SQL**：会 `SELECT / WHERE / GROUP BY / JOIN` 就够，搜"SQL 教程 菜鸟"；
4.  **Vue 3**：官方文档的"响应式基础"和"模板语法"两章（组合式 API 部分）；
5.  回到本项目：把 `docs/PROJECT_GUIDE.md` 当字典查——它逐个函数解释了每个文件。

## 11. 改完之后：提交与发版（CI/CD）

改动验证通过后，push 到 GitHub 会**自动**触发类型检查和 Ubuntu/Windows 双平台测试（GitHub Actions， 配置在 `.github/workflows/ci.yml`）；打一个 `v*` 标签还会自动打出双平台发布包挂到 Releases 页面—— 不需要在本机装 Node 或 Linux 环境也能发版。

完整规则（分支怎么用、版本号改哪三处、发版步骤照抄清单）见 [CI/CD 与版本管理](CI_CD.md)； 日常 Git 操作（提交、推送到哪个仓库）见 [Git 与 GitHub 配置指南](GIT_GITHUB.md)。

最小流程（开发时）：

```bash
uv run pytest -q        # 本地先跑一遍测试，绿了再 push
git add -A -- . ':(exclude).awb' ':(exclude).zcode'
git commit -m "fix: 修复了什么问题"     # 格式：类型: 中文说明（feat/fix/docs/chore）
git push origin main
# 打开 GitHub → Actions 看绿勾/红叉，红了按第 9 节的办法本地复现
```