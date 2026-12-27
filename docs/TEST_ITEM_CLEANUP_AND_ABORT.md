# 测试项收尾清理与立即中止机制说明及影响评估

本文说明本次「测试项级收尾清理（`cleanup_actions`）」与「停止/中止立即打断在途设备指令」的改动点、作用范围、对历史脚本与测试的影响、对弹窗按钮的影响，以及后续脚本编辑规范。

## 1. 先直接回答四个问题

### 1.1 这次改动会影响以前的测试脚本吗？

分两个层面看（前提是重启 8000 服务加载新后端代码之后）：

- **业务测试逻辑不变**：老脚本的主动作 `actions`、执行顺序、断言、超时预算、自动重试次数、`on_fail` 策略、报告字段和生成规则都没有改。
  - 编译校验主 `actions` 上限仍是原来的 **50 条**（未改）。
  - 老脚本没有 `cleanup_actions` 字段时，收尾清理函数直接返回，**不会多发任何一条设备指令**，也不会在弹窗前额外插入等待。
- **有一项所有脚本共享的行为变化（本次需求明确要求）**：无论新老脚本（v1 / v2），只要点击**生产「停止测试」按钮、人工弹窗「终止测试」、调试「中止」**，现在都会**立即打断正在等待的设备通讯，并向机器实时下发 `abort` 停机指令**。
  - 以前：只置终止标志，正在执行的长指令（等 `Done ATC`、`wait_for`/`signal_check` 轮询等）会一直等它返回或超时后才终止。
  - 现在：取消事件立即唤醒协议等待（最长一个读切片约 0.2 秒），执行线程退出当前动作；配置了 `cleanup_actions` 的测试项跑完收尾动作后按原规则落库，未配置的直接按原规则落库。

**不受测试停止按钮打断的连接/任务**：手动控制页与设备诊断页的连接、老化测试通道（独立子进程与独立连接管理），均保持原行为。

### 1.2 影响弹窗的中止吗？

- **弹窗上的「终止测试」按钮（`action="abort"`）：有影响，变化是更快、更彻底。**
  - 以前：接口线程只给当前弹窗塞一个 `abort` 命令并唤醒当前弹窗；全局粘性终止标记（`aborted_runs`）要等执行线程被弹窗唤醒后才设置，兄弟并行分支的弹窗和设备在途指令仍要多等一拍。
  - 现在：接口线程在处理请求时就直接置 `aborted_runs`、唤醒本次运行其余全部弹窗、打断本次运行全部协议连接的在途等待并下发机器 `abort`。弹窗本身立即关闭，执行线程退出前跑完 `cleanup_actions` 后落库。
  - 落库结果不变：生产测试记「人为终止」、整体判 `FAIL` 并照常生成报告；调试运行不生成报告、状态结束并标记「调试已手动中止」。
- **弹窗上的「确认 / 输入提交」（`confirm` / `input`）：不受机制改动影响。** 仅当测试项本身配置了 `cleanup_actions` 时，按清理规则在尝试结束或判失败前执行收尾（这是脚本显式配置的，不是全局强加）。
- **弹窗上的「重测」（`retry`）：重测机制本身不变**（`OperatorRetry`、不占自动重试预算、从本项第一个动作重跑）。唯一区别是配置了 `cleanup_actions` 的测试项会在重跑前先执行一次收尾清理。
- **失败询问弹窗（`retry_ask` / `continue_ask`）的 `skip` / `continue`：受理逻辑未变。** 对配了 `cleanup_actions` 的测试项，收尾清理会在弹出失败询问框之前先执行完，不会等弹窗关闭后才清理。

### 1.3 每项测试只能有 20 项动作吗？

**不是。** 两个字段互不相干：

| 字段 | 作用 | 条数上限 | 是否必填 |
|---|---|---|---|
| `actions`（主执行动作） | 测试项正常执行的步骤 | **50 条**（原有上限，本次未改） | 必填（至少 1 条） |
| `cleanup_actions`（收尾清理动作） | 每次尝试退出前强制执行的清理（如关灯 M832、停补发 M494.2） | **20 条**（新增字段的独立上限） | 可选，可完全不填（空数组保存时自动移除） |

限制 `cleanup_actions` 为 20 条并逐条限 10 秒，是为了防止收尾列表过长拖慢「停止/重测」响应；它**不占用主 `actions` 的 50 条额度**。

### 1.4 生效条件

- **数据库脚本配置已写入**：线上库 `src/data/testsystem.db` 已更新并备份。
- **后端机制需重启 8000 终端服务才生效**：本次改了 `protocols.py`、`executor.py`、`control_flow.py`、`compiler.py`、`control_compiler.py`、`app.py`，正在运行的 8000 进程内存里仍是旧代码。
  - 老代码读取含 `cleanup_actions` 的新脚本**不会报错**：它只读 `step["actions"]`，忽略未知字段，且脚本主 `actions` 里仍保留了正常路径的关灯/停补发动作，因此在重启前也能正常跑业务测试（只是没有立即打断与收尾兜底）。
- **前端界面需 Ctrl+F5 刷新**：`src/testsystem/static` 已重新构建，哈希文件名已变；刷新后加载新的属性检查器与提示文案。

---

## 2. 改动点清单（按模块）

### 2.1 协议层 `src/testsystem/protocols.py`

- 新增 `CommandInterrupted(BaseException)`（第 84 行）：在途通讯被中止时抛出。
  - **为什么继承 `BaseException`**：避免被协议内部重试循环里的 `except Exception` 吞掉而继续跑几分钟。配套在 `executor.py` 做了两层兜底包装，保证它绝不会以未处理异常形式逃出运行收尾。
- `BaseProtocol` 增加默认空钩子：`interrupt()` / `begin_cleanup()` / `end_cleanup()`（第 318~325 行），非 Carvera 协议默认忽略打断，保持原动作边界停止行为。
- `CarveraProtocol` 新增状态与方法：
  - `_cancel_event`（取消事件）、`_in_cleanup`（收尾保护标记）、`_io_holders` + `_io_state_lock`（在途 I/O 段计数）。
  - `_raise_if_cancelled()`、`_sleep(seconds)`（可中断 sleep，`_cancel_event.wait(seconds)`）：协议内原 **31 处 `time.sleep`** 全部替换为 `self._sleep`，覆盖 `wait_for`、`signal_check`、`probe_pair`、回读稳定等待、异步尾行等待等轮询循环。
  - `begin_cleanup()`：清理深度计数 +1、置 `_in_cleanup` 并清 `_cancel_event`；`end_cleanup()`：计数 -1，归零才清 `_in_cleanup`。收尾保护期间即使反复收到 `interrupt()` 也不会中断清理指令（重叠清理也不会提前解除保护）。
  - `interrupt(send_abort=True)`（第 1417 行）：置 `_cancel_event`；若当前 `_io_holders > 0`（有在途 I/O 段）且不在收尾保护中，调用 `send_realtime("abort")` 实时下发停机。
    - 注意实现细节：Python 的 `threading.RLock` 没有 `.locked()` 方法（测试中已抓出并修正），所以用 `_io_holders` 计数判断忙闲。
  - `_io_guard()`：进入与获取锁后先查取消事件，拿到锁后 `_io_holders += 1`，`finally` 里先减计数再释放 `_io_lock`。
  - `_wait_frame()`（第 4731 行）：每轮循环最前面先 `_raise_if_cancelled()`，在途 `request` / `execute` 最长在一个读切片（约 0.2 秒）内退出并释放 `_io_lock`。
- 为什么停机帧用 `abort` 而不是 `0x18` 急停：
  - `abort` 在固件 `ALWAYS_ALLOWED` 白名单内（忙时串口分发器照样处理），能打断 Player 播放与 ATC 脚本（触发 `Aborted playing...` / `Abort from ATC` 等），机器状态随后可回 Idle。
  - `0x18` 会立即置 `halt_flag` 进 HALT/Alarm，不仅可能让后续 `M832` / `M494.2` 被忽略，还会要求解锁 `$X` 甚至重新回零 `$H`，影响收尾关灯。

### 2.2 编译器（v1 与 v2）

- `src/testsystem/compiler.py`：
  - `CLEANUP_FORBIDDEN_TYPES = {"confirm", "input", "camera_view"}`（第 373 行）。
  - `_validate_cleanup_actions()`（第 376 行）：校验数组类型、上限 20 条、逐条复用 `_validate_action` 校验字段与参数合法性；空数组从 `step` 中移除；报出清晰的字段路径错误（如 `steps[0].cleanup_actions[0] 收尾清理不支持 confirm 交互弹窗动作…`）。
  - v1 步骤校验循环末尾接入（主 `actions` 50 条上限保持不变）。
- `src/testsystem/control_compiler.py`：导入并调用 `_validate_cleanup_actions`（第 132 行），所有 `test` 类型节点（含条件分支、循环体、并行分支、子流程内的测试节点）都走同一校验；编译基于 `deepcopy` 原样保留 `cleanup_actions` 字段。
- `iter_test_nodes()` 原本就遍历全部测试节点，因此 `cleanup_actions` 不影响通讯项引用检查和现有节点编号校验。

### 2.3 执行器与 v2 控制流

**`src/testsystem/executor.py`**

- 运行协议登记（`_protocol`，第 1600 行）：凡通过执行器创建的协议连接（含并行分支用各自 `branch_protocols` 缓存创建的连接），只要上下文带 `run_id` 都登记进 `self._run_protocols[run_id]`，在 `_run_safely` `finally` 中摘除。手动页/老化连接不走这里，不会被误打断。
- `_interrupt_run_protocols()`（第 1620 行）：跨线程遍历快照调用 `protocol.interrupt(send_abort=True)`，单连接异常只记日志不影响其它连接。
- 三个立即中止入口都已接入 `_interrupt_run_protocols`：
  1. `terminate_run(run_id)`（生产「停止测试」按钮，对应 `POST /api/test-runs/{id}/stop`）；
  2. `interaction_response(..., action="abort", ...)`（人工弹窗「终止测试」），并且在 `_interaction_lock` 外额外调用 `_abort_interactions` 提前置粘性标记并唤醒其余弹窗（注意 `_interaction_lock` 非可重入锁，不能在里面调 `_abort_interactions`，本次已在锁外调用避免死锁）；
  3. `debug_command(run_id, "stop")` 的「运行中未暂停」分支（调试「中止」按钮，对应 `POST /api/test-runs/{id}/debug` `{"command":"stop"}`）。调试「暂停在断点/动作检查点」分支本来就是事件立即唤醒，不额外发机器 `abort`，由工作线程唤醒后走 `DebugAborted` 并执行收尾清理。
- `_run_cleanup_actions()`（第 1630 行）：
  - 只汇总当前步骤协议缓存 `protocols` 里的连接（并行分支各自只清理自己缓存中的连接，绝不把兄弟分支的连接拉进清理保护——否则兄弟分支在窗口内收到的停止/`interrupt()` 会被吞掉、已置的取消标记还会被 `begin_cleanup` 清掉），先统一 `begin_cleanup()`，再逐条执行清理动作，最后统一 `end_cleanup()`；
  - 每条清理动作包成单动作子步骤（`timeout_ms=10000`），`_execute_actions` 原有逻辑会把 `params.timeout_ms` 和 `sleep` 限制在该剩余预算内；
  - 每条独立 `try/except BaseException`：前一条失败只把原因写入该项 `prints`（标签 `收尾清理第 N 个动作未成功`），继续执行后续清理动作，且**绝不外抛异常盖过原始 PASS/FAIL/中止结果**；
  - `action.disabled == True` 的清理动作会被跳过。
  - **收尾屏障（2026-12-27 补）**：调用方在本次尝试**没通过**（超时 / 断言失败 / 操作员终止 / 调试中止）时传 `settle=True`——先经 `_settle_devices()` 让本次收尾要用的连接过一遍 `CarveraProtocol.settle_device(30000, hard=…)`：设备还在归零 / 换刀脚本里、或上一条指令没回 ok 且状态仍忙时等它做完（最多 30 秒；等满仍忙先发 `abort`，操作员终止 / 调试中止的运行可再升级急停 `0x18`），把情况记进该项 `prints`（`设备落定：…`）之后才执行清理动作。设备本来就空闲时只有一次状态探测、不留痕。原因：超时放弃等待 ≠ 设备执行完了——上一条指令还在设备上跑时，清理动作会被拦住不发或躺在固件接收缓冲里没有应答。屏障对非 Carvera 协议是空操作（`BaseProtocol` 没有 `settle_device`）。整场运行结束另有一道流程级的「运行收尾动作」（`finish_actions`），见[控制流说明 3.6](CONTROL_FLOW.md) 与[用户使用手册 4.2 第 14 条](USER_MANUAL.md)。
- `_execute_actions`（第 2003 行）拆分为薄包装 + `_execute_actions_inner`：
  - 新增 `ignore_controls` 参数：为 `True` 时跳过动作前 `abort`/`cancel` 检查、跳过动作断点/单步检查点、跳过末尾超预算报错（清理不被调试单步暂停卡住）；
  - 内部所有协议 I/O 调用（`send`、`request`、`receive`、`execute`、`read_signals`、弹窗 `send_data`）都经 `_io_call` 包装：捕获 `CommandInterrupted` 后调用 `abort` 守卫抛出本次运行对应的 `RunAborted` 或 `DebugAborted`；
  - 外层薄包装再兜一层 `CommandInterrupted`（覆盖弹窗诊断刷新等非 `_io_call` 调用点），统一转成标准中止异常。
- `_execute_run`（第 2513 行）同样拆为薄包装 + `_execute_run_inner`：捕获在 `_execute_actions` 之外抛出的 `CommandInterrupted`（如失败询问/询问继续弹窗里的诊断刷新），转交 `_run_abort_guard` 抛 `DebugAborted` / `RunAborted`（标记极端竞态未同步时按会话类型兜底）。这保证了 `_run_safely` 的标准 `except RunAborted` / `except DebugAborted` 分支必定接手，运行正常落库并进入 `_finalize`（生产生成报告），绝不会因 `BaseException` 绕过收尾而卡在 `RUNNING`。
- v1 重试循环（第 2645 行附近）与 `src/testsystem/control_flow.py` 的 `ControlFlowRunner._execute_test`（第 379 行）：都在每次尝试的**内层 `try/finally`** 中调用清理。

**内层 `try/finally` 时序（为什么清理一定在失败弹窗和重测之前）**

```text
while True:  # 每次尝试
    try:
        try:
            执行主 actions（含观察弹窗、正常关灯/停补发、yes_no 判定、断言）
        finally:
            执行 cleanup_actions   # ← 异常或 break 离开内层 try 时先执行清理
                                   #   本次尝试没通过时先过收尾屏障（等设备落定，最多 30 秒）
        break
    except OperatorRetry:
        ... continue               # ← 清理已执行完，再重跑下一遍 actions
    except (StepFailure, ProtocolError, ...):
        ... _ask_retry / _ask_continue / 自动重试 continue
                                       # ← 清理已执行完，失败询问弹窗弹出前灯已经关
    # RunAborted / DebugAborted 未被这里捕获 → 内层 finally 清理跑完后向外抛给 _run_safely 落库
```

### 2.4 前端与文档/文案

- `src/testsystem/frontend/src/flow/types.ts`：`FlowNode` 增加 `cleanup_actions?: Action[]`。
- `src/testsystem/frontend/src/flow/Inspector.vue`：测试节点属性区在「执行动作」下方新增「收尾清理动作」卡片：
  - 支持添加、删除、上下移动、复制、屏蔽/恢复（`⊘`），点开行内联展开 `ActionFields`；
  - 类型添加器选项剔除 `confirm`、`input`、`camera_view`（编译器硬禁止）以及 `flash`、`ble_provision`（长设备后端动作，不建议放进快速收尾）；
  - 删除最后一条时保留空数组（后端编译保存时自动规范移除），类型检查 `vue-tsc` 通过。
- 文案同步更新（去掉了「等待当前动作返回 / 可能几分钟」的旧描述）：
  - `components/DebugModal.vue`：中止中状态改为「正在立即打断当前设备通讯并执行收尾清理…」；
  - `pages/ProductionPage.vue`：停止按钮确认框说明立即停机与收尾，`stopping` 横幅改为「正在立即停止设备指令并执行收尾清理…」；
  - `components/InteractionModal.vue`：终止二次确认说明立即停机与收尾；
  - `app.py` 的 `stop_test_run` docstring 同步更新。
- `src/testsystem/static/`：已通过 `npm run build`（`vue-tsc --noEmit && vite build`）完整重建。

---

## 3. 本次探针激光脚本改动及影响

### 3.1 已写库的脚本（`src/data/testsystem.db`）

| scripts.id | 流程名 | 当前版本 | 被修改的步骤及变化 | 历史备份文件（`src/data/backups/`） |
|---|---|---|---|---|
| 13 | Makera A1S 功能初测 | v50 | `mk1_probe_laser_visual`、`mk2_wp_laser` 更新提示并加 `cleanup_actions` | `script13-v49-before-probe-laser-cleanup-actions-*.json` |
| 14 | Makera A1S 功能测试（功能测试区·自动判定增强版） | v46 | 同上 | `script14-v45-before-probe-laser-cleanup-actions-*.json` |
| 16 | Makera A1S 功能初测（副本） | v13 | 同上 | `script16-v12-before-probe-laser-cleanup-actions-*.json` |
| 17 | Makera A1S ATC机型功能初测 | v15 | 同上 | `script17-v13-before-probe-laser-cleanup-actions-*.json` |
| 10 | Makera A1S 功能测试（功能测试区） | v136 | `mk1_probe_laser` 更新提示并加 `cleanup_actions`；`mk2_wireless_probe` 激光段之前已改为 `M494.0`/`M494.2`，本次仅新增 `cleanup_actions` | `script10-v135-before-probe-laser-cleanup-actions-*.json` |

- 每次写库前都自动保存了该次修改前定义的 JSON 备份（更早一轮无收尾动作的版本备份标签为 `probe-laser-close-before-judge`，最新一轮标签为 `probe-laser-cleanup-actions`），版本号各加 1，并通过 `hub_master.enqueue_flow` 入队 Hub 同步。
- 已禁用（`enabled=0`）的脚本 6 未改动；其它未列出的脚本未改动。

### 3.2 有线与无线激光项当前结构

- **有线 `mk1_probe_laser_visual`（及脚本 10 `mk1_probe_laser`）**
  - 主 `actions`：准备检查（unlock + Idle）→ `M831` 开供电 → 500ms 后直接读 `diagnose` 存 `dg_pl_on`（不在开灯后立刻断言，避免回显异常跳过主关灯）→ 观察弹窗（可点继续/重测/终止）→ `M832` 关灯并等 `T=0` → 校验 `dg_pl_on`/`dg_pl_off` 的 `T` 回显 → `yes_no` 是/否弹窗选刚才是否点亮 → `equals 1` 断言 → 结束检查。
  - `cleanup_actions`：`tool_sensor_power_off`（`M832`，5s 超时）+ `wait_for` 查 `diagnose tool_sensor_pwr == 0`（3s 超时）。
- **无线 `mk2_wp_laser`（及脚本 10 复合项内激光段）**
  - 主段：`M494.0` 开 1Hz 补发 → 观察弹窗（明确提示「不会立即熄灭」及 `M494.2` 只停补发）→ `M494.2` 停补发 → 校验两条 `raw` 回 `ok` → `yes_no` 判定刚才是否点亮过 → `equals 1` 断言。
  - `cleanup_actions`：`raw M494.2`（5s 超时）。
- **提示文案要点**：明确 `T` 是供电开关状态回显而非光路证明；`M494.2` 只停止主板补发、协议无远程关灯命令、探针残余激光靠自身超时熄灭（实测停发后数十秒内仍可能亮着）；并明确告知点重测/终止也会由收尾清理自动关灯/停补发。

### 3.3 代码生成脚本同步

- `data/update_a1s_initial_flow.py`：`_probe_laser_visual_actions` / `_wp_laser_actions`、`_probe_laser_segment` / `_wp_laser_segment`、`_wired_laser_cleanup_actions` / `_wp_laser_cleanup_actions`、`patch_probe_laser_steps()`（幂等，支持 `include_legacy_script10`），且 `transform_flow()` 末尾统一调用 `patch_probe_laser_steps(flow)`，以后整份重建也会带 `cleanup_actions`。
- `data/update_a1s_atc_flow.py`：`patch_atc_flow()` 对 `mk1_probe_laser_visual`、`mk2_wp_laser` 显式写入新 `actions` 与对应 `cleanup_actions`；`SHORT_PROMPTS` 里旧的 4 条误导提示已删除（新提示自带 `detail` 且主提示 ≤65 字，精简提示二次扫描不会覆盖它们）。

---

## 4. 影响边界（哪些不会被硬中断、哪些保持不变）

为准确理解「立即中止」的范围，以下边界是刻意保留的：

1. **固件烧录 `flash` 与蓝牙配网 `ble_provision` 不做中途硬断**：
   - 它们走独立后端/子任务，不接 `CarveraProtocol._cancel_event`；点停止时仍按原有超时或返回后在下一动作边界响应中止（并照常执行本项 `cleanup_actions`）。
   - 原因：烧录写扇区中途强杀极易导致固件变砖。前端清理动作添加器也已排除这两类动作。
2. **非 Carvera 协议（普通串口/Modbus/CAN/TCP/MQTT 等）**：
   - 继承 `BaseProtocol` 默认空 `interrupt()`，不支持打断在途 `receive`/`request`，仍按原「当前动作返回或超时后在动作边界响应」的方式停止；若给这类测试项配置了 `cleanup_actions`，退出前仍会执行配置的清理动作。
3. **手动控制页与设备诊断页**：
   - 它们持有独立的 `protocol` 实例，不登记在执行器 `_run_protocols` 中，测试点停止不会打断手动页的指令（反而若同机测试正在跑，手动页原有的设备互斥规则照常）。
4. **老化测试通道（`aging_worker.py`）**：
   - 使用独立的子进程 `ChannelRunner`（重写了自己的 `_protocol` 与 `_comm_config`），调用 `_execute_actions` 时只传自己的 `cancel=stop_requested`，不经过 `_run_cleanup_actions` 所在的 v1/v2 测试循环，也不向主执行器 `_run_protocols` 登记。
   - 已专门回归 `tests/test_aging.py` 全部通过，确认老化行为未变。若后续希望老化通道也支持收尾清理，需要单独在 `aging_worker._run_step` 中接入并测试。
5. **物理与协议本身限制**：
   - 物理断线、串口被拔、设备断电时，任何软件关闭指令都发不到机器；
   - 无线探针停补发后，探针本体的残余激光只能等它自身固件超时熄灭（接收端协议只认 `Q/S/P/L`，`L` 只点亮）。

---

## 5. 对后续脚本编辑的影响与操作规范

### 5.1 在流程编排页怎么编辑收尾清理

1. 打开流程编排页，在左侧/大纲选中一个测试节点，右侧属性检查器找到「收尾清理动作」区块。
2. 点「＋ 添加收尾清理动作」选择类型（常用：`execute` 设备操作选 `tool_sensor_power_off`，或 `raw` 指令填 `M494.2`）。不支持选择交互弹窗类型。
3. 保存流程时后端编译器会统一校验；若手工改 JSON 放入 `confirm`/`input`/`camera_view` 或超过 20 条，保存接口会报 422 编译错误并指出具体 `cleanup_actions[i]` 路径。
4. 清理动作支持 `⊘` 单独屏蔽（调试排查时想临时关掉某条清理可用，正式流程注意恢复）。
5. 循环/条件/并行分支/子流程里的测试节点同样支持该字段；循环里每一次迭代作为一个测试项尝试退出时都会执行自己的清理。

### 5.2 编写 `cleanup_actions` 的五条实践规则

1. **主 `actions` 里保留正常关灯，清理做兜底**：清理是在**整次主 `actions` 尝试结束后**（`finally`）才执行的。如果把关灯只放进 `cleanup_actions` 而从主 `actions` 删掉，那么主 `actions` 里的「是否点亮」判定弹窗会在灯还亮着时弹出。正确写法就是当前的「主流程正常位置关一次 + 清理兜底再关一次」（幂等指令重复发无副作用）。
2. **参数写固定值，少依赖 `${变量}`**：终止/失败可能发生在变量产生之前。例如清理引用 `${dg_lsr1.tool_sensor_pwr}` 而它前面的动作尚未执行完，模板解析可能取空或报错导致本条清理失败（虽有异常隔离不影响下一条清理，但本条就失效了）。像 `M832`、`M494.2` 这种无参数固定指令最稳。
3. **不要放长 `sleep` 或大超时轮询**：每条清理最长 10 秒；清理期间 `sleep` 不可被操作员打断，超预算部分不睡并跳过本条进入下一条。需要等回显时用短超时 `wait_for`（如 3000ms）或靠后续设备开关指令本身。
4. **用幂等、无副作用的指令**：优先用只关不关别的开关的指令（`M832`、`M494.2`），不要在清理里顺手松刀/回零/断电复位等可能夹住操作员手部或改变工件状态的指令。
5. **理解 `on_fail` 与清理的先后**：清理执行完才进入失败判定与 `on_fail` 处理，因此清理成功与否本身**不会改变测试项的 PASS/FAIL 判定**（清理失败只在 `prints` 里留痕提示人工检查设备），避免清理异常把「操作员终止」错误地盖成别的报错。

### 5.3 代码生成器与 Excel 表格导入的注意事项

- **不要用旧模板全量覆盖页面定制过的脚本**：脚本 13/14/16/17 在数据库里都有页面手工或其它补丁脚本的后续定制（例如脚本 17 的激光模块人工装夹不发 `M490`、集尘保持时间、信号 `signal_check` 参数等）。
  - 若只想更新探针激光项，使用局部补丁函数 `patch_probe_laser_steps(raw_def, include_legacy_script10=...)`（对脚本 17 也可跑 `patch_atc_flow`，它会保留这些定制项的构建器并写入新激光步骤）。
  - 不建议直接用 `python data/update_a1s_initial_flow.py --in-place --id 13` 全量覆盖，除非确认要把所有项退回生成器模板。`update_a1s_initial_flow.py` 已内置 `cleanup_actions`，走 `transform_flow` 或局部 `patch_probe_laser_steps` 都不会丢清理配置。
- **Excel 表格（`flow_table.py`）未映射 `cleanup_actions`**：
  - 已核对 `flow_table.py` 导入逻辑（约第 1442 行）是从表格列**重新构造全新的 `step` 字典**（只带 `id/name/protocol/timeout_ms/retries/on_fail/actions/comm/retry_ask/diagnostic_params/disabled`）。
  - 因此：**如果把含 `cleanup_actions` 的流程导出成 Excel 表格再导入覆盖，所有 `cleanup_actions` 会被丢弃**（原 `actions` 里已有的正常关灯仍保留）。
  - 带 `cleanup_actions` 的步骤请用流程编排页（属性检查器）或 API / 补丁脚本维护，不要用 Excel 表格回导覆盖这类流程。

### 5.4 并行分支注意事项

并行节点（`parallel`）每个分支用独立的协议连接，任一处终止会打断本运行所有登记连接，各分支在各自线程的 `finally` 里独立执行各自的 `cleanup_actions`（每条清理互不连坐）。

需要注意物理设备是共享的：若分支 A 的清理指令与分支 B 正在依赖某个灯/供电状态的步骤在时间上重叠，物理结果由设备侧执行顺序决定。编辑并行流程时，建议避免「一个分支负责关灯、另一分支假设灯在整个并行期间常亮」的设计，让并行分支各自只清理自己使用的开关。

---

## 6. 测试与验证记录

| 测试范围 | 结果 | 覆盖重点 |
|---|---|---|
| `tests/test_cleanup_and_abort.py`（新增，10 项） | 全部通过 | 编译规则（v1/v2/禁弹窗/空数组移除）；协议打断 30s 阻塞在 3s 内返回且释放 `_io_lock`、实时收到 `abort` 停机帧；收尾保护期重复 `interrupt()` 不中断清理；生产停止按钮打断 60s 阻塞并关灯/停补发；调试中止同样立即生效；弹窗终止由清理关灯（证明不是主流程 `M832`）；弹窗重测在两次尝试间清理；判「否」失败时灯已关；清理首条失败不连坐后续；v1 脚本清理；`_execute_actions` 外抛 `CommandInterrupted` 仍按标准终止落库收尾 |
| `tests/test_aging.py`（老化回归，22 项） | 全部通过 | 验证老化通道行为未受 `_execute_actions` 包装与协议 `_sleep` 替换影响 |
| `test_control_compiler.py` + `test_carvera_protocol.py`（与新测试同批） | 共 125 项通过 | v2 编译器与 Carvera 协议回归 |
| `test_interaction_actions.py` + `test_debug_and_manual.py` + `test_manual_interaction.py` | 共 107 项通过 | 交互弹窗、单步调试、手动交互原有行为回归 |
| `test_a1s_initial_flow_update.py` + `test_a1s_atc_flow_update.py` | 25 项通过 | 生成器 `cleanup_actions` 断言、脚本 17 激光步骤在仿真机上的 API 端到端运行 |
| 前端 `npm run build` | 通过 | `vue-tsc --noEmit` 零错误，`vite build` 产物已写入 `src/testsystem/static` |

另外，测试过程中还验证并封死了一个潜在竞态：弹窗诊断刷新或失败询问弹窗期间触发中止时，`CommandInterrupted`（`BaseException`）若发生在 `_execute_actions` 之外会绕过 `_run_safely` 的常规 `except` 落库；已通过 `_execute_actions` 与 `_execute_run` 两层包装统一转换为标准 `RunAborted`/`DebugAborted` 解决，并有专项测试覆盖。

---

## 7. 上线与回滚建议

### 上线步骤

1. 确认机器当前没有正在执行的关键测试（重启服务会中断运行中的后台线程；正在跑的测试行需要按原有人工处理流程收场）。
2. 重启 8000 终端服务（加载新的 `executor.py` / `protocols.py` / `control_flow.py` / 编译器）。
3. 浏览器按 Ctrl+F5 强制刷新静态资源。
4. 真机验证一次：跑脚本 17（或任一有激光项的流程），在「有线探针激光目视」或「无线探针激光」观察弹窗打开时点「终止测试」；预期弹窗立即关闭、机器收到停机/关灯指令、运行几秒内落库为「操作员终止测试」。也可在长 `wait_for` 或换刀项执行中点生产页「停止测试」验证立即打断。
   - 有线激光若出现「`T=0` 但物理灯仍亮」，仍需按现场硬件排查 SD `switch.toolsensor.output_pin` 配置或供电保持回路；脚本收尾只能保证软件指令按序送达。

### 回滚方式

- **只回滚某次脚本定义**：`src/data/backups/` 下按版本号找到对应 JSON（例如 `script17-v14-before-probe-laser-cleanup-actions-*.json` 是 v15 之前 v14 的定义），通过流程保存接口或管理员数据库恢复流程写回 `scripts.definition_json` 并将 `version + 1`（走 `Database` 事务与 `enqueue_flow` 保持同步元数据一致），不要用外部 sqlite 直接覆盖正在 WAL 写入的数据库文件。
- **回滚后端代码到改动前（`git checkout` 对应文件后重启服务）**：即使数据库脚本里仍保留 `cleanup_actions` 字段，旧执行器也只会忽略它，并按主 `actions` 里的正常关灯/停补发逻辑运行；但「立即打断在途通讯」会随之退回旧行为。若同时回退前端静态文件，旧前端对 `cleanup_actions` 字段同样原样保留不报错。
