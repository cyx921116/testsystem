# 下位机与真机联调踩坑记录（A1S / A1SATC / Carvera）

> 整理日期：2026-12-29（对应工作区提交 `b8f1727` 及当时未提交改动）
> 定位：专门收集“软件/仿真都跑通了，接上真机或换台机器却出问题”的下位机、协议、固件、TF 卡、光栅与校准流程坑。
> 配套阅读：[故障排查手册](TROUBLESHOOTING.md)（按页面/业务现象查）、[PROJECT_GUIDE §协议](PROJECT_GUIDE.md)（逐函数说明）、[A1S TF 卡升级](A1S_TFCARD_UPGRADE.md)、[WiFi](WIFI.md)、[BluFi](BLUFI.md)、[SAD350 光栅尺](SAD350_GRATING.md)、[固件烧录](FIRMWARE_FLASH.md)。

## 0. 证据边界与速查

### 0.1 标签含义（先看标签再判断可信度）

| 标签 | 含义 |
| --- | --- |
| **[真机实测]** | 有真机联调、固件行为实测或本机运行库记录支撑（部分数字来自特定日期/固件版本） |
| **[反汇编/源码]** | 从固件反汇编、固件源码或本项目驱动/前端源码确认的机制 |
| **[仿真局限]** | 仿真器与真机行为不一致、因而仿真/CI 测不出来的坑 |
| **[工作区快照]** | 2026-12-29 当前工作区文件/本地数据库的瞬时状态，后续导入或 Hub 同步可能改变，现场须复查 |

特别提醒：

- 四轮黑盒报告基本都是软件仿真环境（第一、四报告明确无真实硬件）；**仿真通过不等于下位机行为已验证**。
- `CarveraDeviceSim` 的 `config_store` 是字典，任意新键 `config-set` 都能直接写入、状态立即刷新，模拟不出“SD 配置文件里没这一行”“文件不存在不建文件”“写后重启才生效”“开关量回读滞后 110~450ms”“初测覆盖 `config.txt`”。
- 三轴丝杆补偿独立流程（尤其 Y/Z 与过原点 LSQ）目前大量验证仍是**仿真器 + 模拟光栅模型**；只有部分单轴/单点现象和报告数据来自真机记录。首件必须有人看护，核对回零路径、负向行程和拆工装步骤。

### 0.2 高频现象速查

| 现象 | 先看章节 | 一句话结论 |
| --- | --- | --- |
| 三轴丝杆**第一次校准**报 `Config 参数不存在：alpha_steps_per_mm` | §1.1 | 官方 TF 模板 `config.txt` 本来就没这三个键；旧流程写前用 `config_get` 读旧值直接抛错 |
| “机器配置”页面里找不到 `alpha/beta/gamma_steps_per_mm` | §1.2 | 前端硬编码参数目录没收录这三键，不是没写进 SD 文件 |
| 上次校准写好了，重跑初测后又像“第一次”一样丢参数 | §1.4 | 初测 `mk1_sd_sync_01` 用官方模板覆盖 `/sd/config.txt` 和 `config.default`，随后重启回退 640 |
| 新版脚本已修好，现场跑还是旧报错 | §1.3 | 生成器、导出 JSON、本地数据库、Hub 下发版本是不同载体；当前 DB 脚本 30/31 与合并 JSON 仍旧 |
| `raw` 读脉冲回退 640 仍然超时失败 | §1.1.3 | `raw` 只解决“有文件缺键”；无 SD 卡或缺 `/sd/config.txt` 时命令本身超时/写不进 |
| 写了 `steps_per_mm` 复检完全没变化 | §1.5 | `config-set sd` 只写 SD 文件，MCU 运行参数未重载；必须 `reset` 并重新 HOME |
| 换电脑跑初测 SD 同步报本地文件读取失败 | §2.6 | JSON 写死 `D:/烧录器/...`，上传回退只按文件名找 `nc` / `firmware/packages` 等目录，不读 TF zip |
| `config-get` 无卡机器死机、10 秒重启 | §2.1 | 发了不带 `sd` 的 `config-get`；永远带 `sd` 和具体键名 |
| TF 卡能 `ls`、检测通过，却建不了目录/传不了文件 | §2.2 | `tfcard_check` 只测读；卡可能只读/写保护，或父目录不存在且固件不自动建 |
| `firmware.bin` 传到 SD 却不升级 / `/update` 后 LPC 没变 | §2.5 | v2 聚合包不会上传后自动 OTA，要显式 `upgrade`；HTTP `/update` 只刷 ESP32 |
| `play` 已开动却报超时；或 `play/upload/abort` 全部静默 | §3.1 | 新固件 `play` 成功静默，要轮 `?` 状态；HALT/Alarm 下 Player 指令被直接丢弃 |
| `M6Tn` 秒回 `ok` 但刀号没变 / 下一条收到上一条报错 | §3.2 | ATC 的 `ok` 只是入队；要等 `Done ATC` 并做尾窗吸收与状态/刀号/TLO 一致性回读 |
| 发完开关指令立刻读状态，约一半概率是旧值 | §3.4 | 固件侧回读滞后：刀号/坐标 20~140ms，开关量 110~450ms；用 `wait_for` 不要立即断言 |
| 电机错误 H=21~24 发 `$X` 后继续动不了 | §4.2 | H=21~24 要撤阻挡后 `reset`（等 ≥4.5s）再重新 HOME；`reset` 后约 3s 才重启 |
| 首行 NC 报 `Enter machining Y area...`，看起来像软限位 H=10 | §4.2 | LPC 0.0.13.0.0.9+ 加工 Y 区保护；首段先纯 XY `G53 G0` 进加工区再动 Z |
| SAD350 偶发超时后像光栅“断联” | §5.1 | 旧版每次超时/CRC 错都关开串口，USB-RS485 DTR 抖动；`b8f1727` 已改为仅真 I/O 故障关句柄 |
| 光栅测 Y/Z 轴读数不对，或直径模式下脉冲被算错 | §5.1 | 光栅线永远插读数器 **X 通道**、读 X 坐标；直径模式读数翻倍且串口改不了设置 |
| 无线探针配对秒回 `ok` 却失败 / 提前 3 秒收到 SUCCESS | §5.2 | `ok` 只是开始监听；真成功常延迟 12~15s，且上一窗口迟到的 SUCCESS 会串到本轮 |

---

## 1. 三轴丝杆校准（重点）

### 1.1 核心坑：“第一次校准没有参数可写”到底是什么意思

现场这句话在仓库里对应 **三种不同现象**，按报错文案区分，不要混为一谈。

三个轴写的**不是逐点补偿表**，而是 `/sd/config.txt` 里的单值脉冲当量：

| 机器轴 | 配置键 | 固件默认（无键时按此运动） | TFcard 软限位范围 |
| --- | --- | --- | --- |
| X | `alpha_steps_per_mm` | 640 steps/mm | `[-302, 0]` mm |
| Y | `beta_steps_per_mm` | 640 steps/mm | `[-212, 0]` mm |
| Z | `gamma_steps_per_mm` | 640 steps/mm | `[-121, 0]` mm |

#### 1.1.1 现象 A：补偿前测量跑完，写参前报 `Config 参数不存在：alpha_steps_per_mm`（最常见）

- **[源码 + 实物包核查]** 直接解开仓库内置的两个官方 TF 卡包：
  - `src/data/tfcard/A1S-TFcard-v0.0.14.0.0.10.zip`
  - `src/data/tfcard/A1SATC-TFcard-v0.0.14.0.0.10.zip`
  里面的 `config.txt` 和 `config.default` **都没有任何一行 `*_steps_per_mm`**（`alpha_max_rate` 等有，脉冲当量没有）。键不存在时机器按固件编译默认 **640** 正常运动。
- **[源码]** 旧流程在 `config_set` 之前要先拿旧值算新脉冲 `ppm_new = ppm_old / s0`，于是先用结构化 `config_get` 读：
  - `src/testsystem/protocols.py:3794-3803` 发 `config-get sd <key>`；
  - 固件回 `sd: <key> is not in config`，`parse_config_get` 返回 `None`；
  - `config_get` 随即抛 `ProtocolError("Config 参数不存在：{key}")`，整个测试项 FAIL，**根本走不到后面的 `config_set`**。
- 位置：`data/build_a1s_leadscrew_comp_flow.py:449`（合并版）仍是这个旧写法；本工作区 `src/data/testsystem.db` 里的脚本 30（v18）、脚本 31（v7）也仍是 `config_get`（见 §1.3）。
- **为什么第二次跑又有了**：只要某一次成功执行 `config_set`，该键就被写进已存在的 `/sd/config.txt`，之后 `config_get` 自然能读到。这就是典型的“第一次失败、第二次像正常”的原因。

**正确流程写法（已在 X/Y/Z 操作员起点版采用）**：不用 `config_get` 读脉冲键，改用 `raw` 拿原文 + `extract` 正则提数，匹配不到时用 `default`：

- `raw`：`command = "config-get sd alpha_steps_per_mm"`，`timeout_ms = 10000`；
- `extract`：`pattern = r"is set to\s+([0-9]+(?:\.[0-9]+)?)"`，`value_type = "number"`；
  - 补偿前 `default = 640`（键不存在说明运行值就是固件默认 640）；
  - 补偿后复检 `default = ${x_ppm_new}`（或对应轴刚写入的新脉冲变量）；
- 执行器只在**正则没匹配上**时用 `default`（`src/testsystem/executor.py:434-469`），不是设备超时也兜住。
- 参考实现：`data/build_a1s_x_leadscrew_manual_origin_flow.py:77-90`；测试：`tests/test_leadscrew_x_manual_origin.py`、`tests/test_leadscrew_yz_flows.py`。

#### 1.1.2 现象 B：“设备操控 → 机器配置”标签页里看不到这三个可写参数

- **[源码]** `src/testsystem/frontend/src/lib/machineConfig.ts:73-110` 是硬编码参数目录，坐标组只有 `delta_steps_per_mm`（A 轴每度微步数），**没有收录** `alpha/beta/gamma_steps_per_mm`。
- 页面 `MachineConfigTab.vue` 只按目录渲染和逐个读取，也没有自定义输入键名入口。所以**即使三键已经成功写进 SD 的 `config.txt`，这个页面依然看不到它们**。
- 处理：查看/初始化这三键请用「指令终端 / 指令操作 → 原始指令」或流程里的 `raw`/`config_set`，不要在“机器配置”页找。

#### 1.1.3 现象 C：`raw + extract` 回退也失败，或写参报 `not enough space` / `source does not exist`

`raw + extract` 只解决“**`/sd/config.txt` 文件存在，但里面缺这个键**”。下面两种情况它救不了：

1. **没插 TF 卡，或卡上没有 `/sd/config.txt`**：
   - `config-get sd <key>` 可能不应答直到超时（`src/testsystem/carvera.py:1420` 一带注释与实现）；
   - 此时 `raw` 动作直接抛超时错误，后面的 `extract` 根本不会执行；
   - 写参时 A1S 落盘层先打开 `/sd/config.txt` 失败就返回，报出的文案还可能是误导性的 `not enough space to overwrite existing key/value`（实测/反汇编见 [WIFI.md](WIFI.md) 机器命名一节、[A1S_TFCARD_UPGRADE.md](A1S_TFCARD_UPGRADE.md)）。**空卡不会凭空生成 `config.txt`，`config-restore` 也要求 `/sd/config.default` 已存在。**
2. **已有键覆盖时的行空间限制**：Smoothie 系文件配置对“覆盖原行”有原行空间约束（上游源码 `Configurator.cpp`），而“新增键”走追加；不同 A1S 固件版本落盘实现有差异，若覆盖已有行报空间不足，可先下载备份 `config.txt` 核对行内容/行尾，不要盲目反复写。

**现场正确排查顺序（指令终端，全部用带键名的 `raw` 或普通命令）：**

1. 先确认卡和基础配置文件在不在：
   - 跑 `tfcard_check` 或 `list_files` 查 `/sd`；
   - 发 `config-get sd stop_on_cover_open`（官方模板里已有的键）：
     - 回 `is set to ...`：说明 `/sd/config.txt` 可读；
     - 回 `is not in config`：文件在但内容不是官方完整模板；
     - **超时**：优先怀疑无卡/未挂载/缺 `config.txt`，先用 `upload_tfcard_bundle` 或单文件上传把官方 TF 包的 `config.txt`、`config.default` 放好，再重查。
2. 再查目标脉冲键：
   - `config-get sd alpha_steps_per_mm`（Y/Z 换成 `beta_...` / `gamma_...`）；
   - 返回 `is not in config` 就是典型“第一次”：文件正常、只是缺键，固件当前按 640 跑。用新版 `raw + extract` 流程可直接补偿并自动追加该键。
3. **绝对不要**在终端或 `raw` 里发：
   - `config-get <key>`（不带 `sd`）：固件加载整份配置缓存，**无 SD 卡板子会挂死并在 10 秒后被看门狗复位**（联机实测）；
   - 裸 `config-get sd`（不带键名）去搜配置：缺文件/无卡时不应答，白等超时；请始终写成 `config-get sd <具体键名>`。
4. 应急临时绕过旧脚本（只用于已经确认 `config.txt` 存在、只想让旧脚本 `config_get` 能读到初始值的情况）：在指令终端手动执行三条初始化：
   ```
   config-set sd alpha_steps_per_mm 640
   config-set sd beta_steps_per_mm 640
   config-set sd gamma_steps_per_mm 640
   ```
   看到 `has been set to` 后用 `config-get sd ...` 回读确认。注意这只是**把默认键补进文件**，不等于完成了丝杆校准；并且补的是 SD 文件，运行态要 `reset` 后才重新加载。长期方案仍是换用/修正新版流程，不要靠人工预写键兜底。

### 1.2 机器坐标方向、点位与起点窗口（X/Y/Z 不一样）

- 三轴机械 0 点都在正向软限位一侧，**有效机械坐标是负域**。脚本默认 `direction = -1`：`target_mpos = start_pos + direction × pos`，表格行程 `pos = 50` 发的是机械坐标 `-50`（起点非 0 时为 `start_pos - 50`）。
- 操作员起点版点位与拟合段（`fit_idx` 跳过预压回退和反向段）：

| 轴 | `pos_list`（位置行程） | 预压回退点 | 参与 LSQ 的正向段（下标 / 行程） | 测量进给 | `direction=-1` 起点硬窗口 | 建议起点 MPos |
| --- | --- | --- | --- | --- | --- | --- |
| X | `0,50,30,50,100,150,200,250,280,280,250,200,150,100,50,0` | `50→30`（下标 1→2） | `[3..8]`：50,100,150,200,250,280（6 点） | 800 mm/min | `[-22, 0]` | **-15 ~ -20 mm** |
| Y | `0,40,20,40,80,120,160,180,180,160,120,80,40,0` | `40→20` | `[3..7]`：40,80,120,160,180（5 点） | 600 mm/min | `[-32, 0]` | **-25 mm** 左右 |
| Z | `0,20,10,20,40,60,80,100,100,80,60,40,20,0` | `20→10` | `[3..7]`：20,40,60,80,100（5 点） | 300 mm/min | `[-21, 0]` | **-15 mm** 左右 |

起点硬窗口来自 `start_pos - max(pos)` 不能越软限位（X `-302`、Y `-212`、Z `-121`）且 `start_pos ≤ 0`。建议值留出 1~2mm 以上余量，别贴着窗口边缘。

其他坐标/原点坑：

- **`$H` 的 `ok` 不代表所有运动停稳**：固件先回 `ok`，随后 `ATCHandler::on_main_loop` 打印 `G28 means goto clearance position on CARVERA` 并异步去间隙位。流程要用 `home` 封装 + `wait_motion`（带 `settle_ms`），不要收到 `ok` 就采数。
- **`move_machine` 已到位会免发零位移指令**：循环第一个 `pos=0` 若员工已经在起点，不会再动一次；第一个点的误差受员工最后点动进入起点的方向影响。
- **`set_work_origin(0, 0)` 设到的是机械零点，不是 Anchor1**；`G10 L2 P0` 写的是 G54 偏置。要以 Anchor1 为原点应回读 `anchor1_x/y` 后再设。
- **X 方向动刀架、Y 方向动工作台**，正负方向直觉容易按错；首件先用负坐标安全域内小步点动确认光栅单调变化。

### 1.3 流程版本落差：生成器修好了 ≠ 数据库和现场跑的是新版

**[工作区快照，2026-12-29 只读核查]** 同一套“丝杆补偿”在四个载体里版本不一致：

| 载体 | 当时状态 | 脉冲旧值读法 | 首次无键安全性 |
| --- | --- | --- | --- |
| `src/data/testsystem.db` 脚本 30（id=30，v18，三轴合一） | 未随操作员起点版更新 | `config_get` 读 `alpha/beta/gamma_steps_per_mm` | **不安全**，首次抛“Config 参数不存在” |
| `data/build_a1s_leadscrew_comp_flow.py` 与 `data/Makera A1S 机型丝杆误差补偿.json` | 合并版未改容错读参 | `config_get` | **不安全**；重新跑该生成器也仍是旧写法 |
| `src/data/testsystem.db` 脚本 31（id=31，v7，X 操作员起点） | 数据库未更新 | `config_get` 读 `alpha_steps_per_mm` | **不安全** |
| X 操作员起点当前生成器 `data/build_a1s_x_leadscrew_manual_origin_flow.py` 与已入库同名 JSON | 已修读参，且已改过原点 LSQ | `raw` + `extract`，前段缺省 640 | 有 `config.txt` 时安全 |
| X 报警自恢复、Y/Z 普通与报警自恢复共 5 份按轴 JSON | 导出 JSON 已修读参 | `raw` + `extract` | 有 `config.txt` 时安全；见下方入库提醒 |

关于后 5 份 JSON 的重要入库提醒：

- `data/build_a1s_yz_leadscrew_flows.py`、Y/Z 及 X 报警版 JSON、`tests/test_leadscrew_yz_flows.py` 在当前工作区**尚未纳入 git 跟踪**，且被 `.gitignore` 的 `data/` 规则忽略（需 `git add -f` 才能提交，或通过流程管理界面导入 JSON 分发）。
- X 生成器 CLI 只写导出 JSON、不改数据库；YZ 生成器也只导出 JSON。**“运行了生成器/代码里有测试”不会自动更新本机数据库或 Hub 上的流程**。
- 现场跑之前核对「实际选中的那条流程」的导出 JSON：脉冲读取动作应是 `operation: "raw"` + `extract`（带 `default`），不能再有针对 `*_steps_per_mm` 的 `config_get`。
- 若工站接入 Hub：导入/发布后要核对 Hub 与终端两侧流程版本/内容，避免 Hub 上的旧版再次同步下发覆盖新版。数据库里的脚本 22/23/30/31 版本会随本地操作变化，引用版本号时以现场导出为准（本工作区当时脚本 22 为 v6、脚本 23 为 v17）。

### 1.4 已写好的补偿参数会被这些操作“冲回第一次”

这是比“首次缺键”更隐蔽的坑：**参数本来已经写进 `config.txt`，后来又没了，于是下一次校准又回到“第一次没有参数”的状态。**

1. **重跑初测脚本 23 的 `mk1_sd_sync_01`（SD 卡文件核对与按需同步）+ `mk1_sd_reload`**
   - **[流程 JSON 核查]** `data/Makera A1S ATC机型整机功能初测.json` 的 `mk1_sd_sync_01` 对 `/sd/config.txt` 和 `/sd/config.default` 都执行 `upload_file`（`skip_same: true, verify_md5: true`），随后硬断言设备端 MD5 等于模板 MD5（例如 `config.txt` 的 `c9515510164c6b04fe6ed8961fe840d7`、6003 字节）。
   - `skip_same: true` 比较的是**设备端文件 MD5 与本地模板 MD5**，不是“设备已有就永不覆盖”。丝杆补偿往 `config.txt` 追加了三个脉冲键后，MD5 和大小必然与模板不同 → **初测会重新上传官方模板把补偿键抹掉**。
   - 紧接着 `mk1_sd_reload` 下发 `reset` 重启 MCU 并回零，机器立刻按缺省 640 运行。操作员还以为上次补偿一直有效。
2. **TF 卡整包覆盖上传 `upload_tfcard_bundle`**：内部对每个文件硬编码 `skip_same: False`（`src/testsystem/protocols.py:4822-4827`），整包里的官方 `config.txt` 会无条件覆盖已补偿文件。
3. **`config-restore`（恢复默认配置）**：方向是 `config.default → config.txt`。官方 `config.default` 本身也没有这三个脉冲键，一恢复就丢。
4. **`config-default` 与 `config-restore` 方向别记反**：
   - `config-default`：`config.txt → config.default`（把当前改动存成默认）；
   - `config-restore`：`config.default → config.txt`（用默认冲掉当前配置）。
   - 标定流程里保存 Anchor1 等标定结果要用 `config-default` 并回读确认；但别指望靠一次 `config-default` 永久防初测——重跑初测 `mk1_sd_sync_01` 同样会把 `config.default` 也同步回无脉冲键的官方模板。
   - 工作区正在改的脚本 22（校准标定副本）已把旧的 `mk4_factory_defaults` 和重复的人工丝杆项从流程里去掉，减少对初测与独立丝杆流程的交叉污染；同样需确认现场数据库/Hub 已更新到该版本。

**推荐工艺顺序与保护 SOP：**

1. 正确顺序：**固件升级 → TF 卡文件同步/空卡整包写入 → 初测（脚本 23）→ 独立三轴丝杆补偿 → 其余校准标定（脚本 22）**。丝杆补偿放在 SD 配置同步之后，不要补偿完再回头重跑初测。
2. 若已经补偿过的机器必须重跑初测或整包上传：
   - 开始前用 `download_file` 备份 `/sd/config.txt`（或记录三个 `*_steps_per_mm` 当前值）；
   - 跑完后立刻 `config-get sd` 复查三个键；
   - 若键已消失且机器已 `reset` 重载，**当前运行脉冲已退回默认 640，必须重跑对应轴丝杆补偿**，不能拿旧补偿报告直接放行投产。

### 1.5 写参不重启不生效；重启回零前的“拆工装确认”必须真做

- **[反汇编 + 源码]** `config-set sd` 把值写进 SD 文件，但驱动/固件回调本身**不重载 MCU 运行参数、不自动重启**（`config-get sd` 读的也是 SD 文件，所以刚写完立刻 `config-get` 读到新值，不代表电机动起来已经用新值）。必须 `reset` 让控制器重启加载。
- **`reset` 时序坑**：固件是延迟约 **3 秒**重启（打印 `Rebooting machine in 3 seconds...`），重启后数秒内不应答。发完 `reset` 马上轮 `Idle` 会读到**重启前的旧 Idle** 而误判已通过。流程统一写法是：`reset` → `sleep 4500ms` → `wait_for status.state == Idle`（给 120s 以上预算）→ `home` → `wait_motion`。
- **写参后回零撞工装（真机已发生）**：写参后重启会丢回零状态、随后自动 HOME。本机运行库已有多条失败记录（如 `run_edd4f938...`、`run_4162190...`）报 `ALARM: Z motor alarm triggered - reset required`：员工在“请拆下工装与光栅尺”确认框上没真拆就点了确认，回零/后续运动干涉触发 Z 电机报警。
  - 必须在确认弹窗前**真实拆下光栅尺本体与校准工装、确认三轴回零路径无人手无垫块无绕线**，再点确认；
  - 回零完成后重新装夹要尽量保持相同位置与压紧力（装夹应力本身会改变局部鼓包）。
- `config_set` 本身超时给足（流程常用 15s）；不要在 `HOME` 或换刀 `TOOL` 忙态里插队写配置，普通指令在固件侧是串行执行完才回终帧的。

### 1.6 算法与判据的坑：自由截距会把脉冲调反，过原点也压不了回差

#### （1）自由截距 LSQ 会把“整体偏短”塞进截距，斜率方向算反（真机记录实证）

物理关系：设机械每 mm 实际需要 `K` 步，当前参数为 `S` 时，指令走 `T` mm 实际走 `L = S·T / K`。实测行程对指令行程的比例为 `s = L/T = S/K`，所以新脉冲应为 **`ppm_new = ppm_old / s`**（`S` 越小，同样脉冲走得越短）。

- **[本机运行库记录]** 运行 `run_c2d97d1276d1453d9d8200b869e89845`（SN `DEBUG-MY8H84H9`，2026-12-29，脚本 31 v6）：
  - 旧自由截距拟合得 `a = 1.00006738`，截距 `b = -0.0364 mm`；
  - 截距 `-0.0364` 和斜率 `1.00006738` 都压在旧防呆区间（`ib∈[-0.05,0.05]`、`sl∈[0.95,1.05]`）内，流程照常写参；
  - 实际整体行程**偏短**约 0.03mm（负截距），自由截距把整体偏差吸收掉后斜率略大于 1，`ppm_new` 反而从 **639.841 调成 639.798（调小脉冲）**——机器走得更短，补偿方向反了；
  - 结果补偿前最大误差 `0.040 / 0.040 mm` 恶化成补偿后 **`0.059 / 0.060 mm`**（判据 `≤0.02` FAIL）。
- `b8f1727` 起的操作员起点新脚本改为**强制过原点最小二乘**：无自由截距，`s0 = Σ(x_k·y_k) / Σ(x_k²)`，`ppm_new = round(ppm_old / s0, 3)`；同组历史数据过原点算法得 `s0 = 0.99989372`、`ppm_new = 639.909`，方向正确（有单测固化）。
- **过原点法的新代价**：模型强制零点误差为 0，因此起点光栅 `g0` 零漂、尺带滑移、预压不足造成的整体零偏会被折算进斜率 `s0`。新脚本只硬断言 `s0 ∈ [0.95, 1.05]` 与单点粗差 `|gp-pos| ≤ 5mm`，**没有旧版那种独立截距 `ib` 硬断言**（只打印平均行程偏差 `x_mean_off` / `<ax>_mean_off`）。看报告时要同时看平均偏差和光栅是否打滑/被碰过。

#### （2）只改 `steps/mm` 只能修线性斜率，修不了回差、局部鼓包和短周期纹波

- **[本机运行库记录]** 运行 `run_8976a3109a264c11aff1930e1258e379`（SN `A1SA012602R020075`，X 轴）：
  - 过原点 `s0 = 0.99984185`，`alpha_steps_per_mm` 从 `639.798` 改成 `639.899`；
  - 拟合段理论最大残差预估 `pred_max = 0.0192 mm`（**已经小于 0.02**）；
  - 但最终全点最大误差 `me` 为 **`0.031 / 0.029 mm` → FAIL**。逐点打印显示超差点集中在反向返程（反向 250 误差 `-0.025/-0.029`、反向 200 为 `-0.031` 等）；补偿前最大回差就有 `0.027/0.022 mm`。
- 当前固件/流程没有已真机验证的回差补偿参数可写，**不要猜键名去写 `alpha_backlash` 之类配置**。
- 排查判读顺序：
  1. 先看报告里的 `pred_max`（理论最大残差预估）与 `mean_off`：若 `pred_max > 0.02`，说明误差主要是局部非线性/装夹/机械鼓包，继续重跑改脉冲也压不下来，应查螺母预紧、联轴器、导轨平行度、装配应力和光栅装夹；
  2. 若 `pred_max ≤ 0.02` 但最终 `me > 0.02`，对照 Excel 逐点误差和 `mb`（最大回差）看超差是否集中在预压回退点或反向返程段；这类超差属于回差/迟滞，**不要盲目重复跑补偿**，否则只在 640 附近反复微调斜率。

#### （3）统计口径的三个细节

- **拟合选点不含反向和预压回退点**（`_fit_indices` 取最后一次位置数值下降之后到最大行程转折点之间的连续单调段），所以回差不会直接污染斜率。
- **但最终判据 `me` 是全点最大误差**（`max(abs(e))`），包含 `pos=0`、预压回退低点（X 的 30、Y 的 20、Z 的 10）以及所有反向点；`bl` 回差数组本身只用于展示，不参与 `ppm_new` 计算。
- **局部鼓包残差 `rl` 是把拟合段（`fit_idx`）拟合出的直线外推到全部 `positions` 后求差**，所以预压回退点、返程点的外推偏差也会进入 `lm/lp/ri` 与鼓包幅值，解释图表时不要把非拟合点的外推残差当成纯螺距鼓包。厘米级间距采样也受奈奎斯特限制，不能还原真实毫米级高频螺距频谱。

### 1.7 手动点动窗口与两阶段复检的操作坑

- 操作员起点版在弹 `manual_jog` 前**不自动回零、不自动清零光栅**：
  - 关窗后采 4 次当前光栅值去最大最小取均值作为 `g0`，之后 `gp = abs(gm - g0)`；员工也可以在弹窗内点【光栅尺清零】（0x42，带 `回读校验=True`，且强制机器 `Idle` 才允许清）。
  - **弹窗里不要点【回零 / Home】**：`manual_jog` 的 `home` 命令直接整机回零，不检查工装是否夹住 Z 轴或光栅线是否干涉。
  - 弹窗里按了【暂停 / Hold】后必须先点【恢复】才能点动（点动要求机器 `state == Idle`）。
  - **起点软限位预检是在关窗、采完 `g0` 之后才做的**；超窗口会直接 FAIL 且不进入补偿后阶段（`on_fail="stop"`）。
- 补偿前、补偿后是两个独立阶段，各自记录起点 `b_start_pos/b_g0` 与 `a_start_pos/a_g0`：
  - 对纯斜率计算，两阶段起点略有不同可以各自归一（测试专门验证过 -20 与 -15 也能通过）；
  - 但两阶段若选了**不同的丝杆物理区间**，回差曲线和鼓包峰位置就不再对应同一物理位置。想对比回差/鼓包，补偿后起点应尽量调到与补偿前相同（建议差 ≤0.5mm）并以相同方向逼近。
- 采样时序：新操作员版每点是 `move_machine` → `wait_motion(settle_ms=500)` → `sleep 2000ms` 静置 → 4 次采样（每次内部 3 次稳定）去极值取中间两均值，并要求 4 次极差 `span ≤ 0.05mm`。旧合并版只 `sleep(100ms)` 读一次（内部稳定 5 次），更容易混入残余振动和野点。

### 1.8 “报警自恢复”版（`操作员起点-报警自恢复`）额外风险

仅报警自恢复变体使用 `_alarm_recovery_prefix`（工作区 `data/build_a1s_yz_leadscrew_flows.py:243-307`）：

1. 预走位用 `send` 发 `G91G1<AX><d_rel>F<feed>`（不等终帧），只 `wait_for state != Run`：
   - 若中途进入 **`Hold`**（非 Run 也非 Alarm），`wait_for` 会提前通过；随后 `$X` 只解锁 Alarm，**不清 Hold**，后续 `move_machine` 可能卡超时。
2. `$X` 后回 `Idle` 时，由后续 `move_machine` 从当前停住位置精确补到本点绝对目标，数组只追加一次（逻辑本身有测试覆盖）。
3. **硬报警弹窗文案与数据基准冲突（重要）**：
   - 脚本在 `$X` 后仍是 `Alarm` 时弹窗让员工“**拆下光栅与工装**，检查排除卡滞后重新装夹妥当，输入 1 后自动 `reset` 并 `$H` 回零继续”；
   - 但恢复后脚本**继续沿用恢复前的 `b_start_pos` 和 `b_g0`**，既不重采起点也不重采光栅零点；
   - 如果员工真的按提示移动了光栅尺本体、读数头或工装基准，恢复后的点就与前面点不在同一测量基准上，却仍会被拼进同一个 LSQ 数组并写进 `steps_per_mm`。
   - **现场规定**：硬报警后如果只是排除外部阻挡、确认光栅与工装**完全没动**，才可输入 `1` 继续；只要动过光栅/尺带/读数头/夹具位置，或触发了整机重新 HOME 且怀疑重复定位偏差，直接**终止本次测试、排查机械原因后整轴重跑**，不要用输入 `1` 硬续数据。
4. 恢复只包在测量循环内：补偿写参后那次 `reset` → `home` 不在恢复保护内；若员工在写参后的拆工装弹窗没真拆就确认，依然会触发 Z 电机报警并直接 FAIL。

---

## 2. Config 参数、TF 卡、文件传输与固件升级

### 2.1 `config-get` 来源与参数名规则

- **[真机实测]** 不带 `sd` 的 `config-get <key>` 要加载整份配置缓存，**无 SD 卡机器会挂死、10 秒看门狗复位**。手写 `raw` 也必须写 `config-get sd <key>`。
- `config-get sd <key>` 回 `sd: <key> is set to <v>` 或 `sd: <key> is not in config`；结构化 `config_get` 遇到后者直接抛 `Config 参数不存在`。
- 无 SD 卡时 `ls` 约 1.5s 才回目录错误；`config-get sd` 无卡时可能不应答。
- 参数路径/命令参数里的空格、`?`、`*`、`!`、`~` 要按固件 `shift_parameter` 规则转义成 `0x01~0x05`（驱动 `escape_arg`/`shift_param` 已处理，手写底层组包别漏）。WiFi 密码里的反斜杠不要当路径分隔符改写。

### 2.2 TF 卡挂载、目录与“假通过”的检测

- **未格式化的 TF 卡固件绝不自动格式化**：挂载参数 `format_if_mount_failed=0`，未挂载时每约 200ms 重试。空白卡先人工格成 **FAT32** 再插卡，等自动挂载后跑 `tfcard_check`。
- **`/sd` 就是卡根目录**，没有机型 chroot（`/sd/A1S` 只是官方 zip 的摆放习惯，不是固件映射）。路径一律写 `/sd/...` 绝对路径。
- **固件不自动创建上传目标的父目录**：`fopen(w)` 前只自动建 `.md5`/`.lz` 记录目录，且 `mkdir` 不递归。空 FAT 卡上直接单文件传到 `/sd/gcodes/xxx.nc` 会因 `/sd/gcodes` 不存在而失败。
  - 整包上传 `upload_tfcard_bundle` 内部会按路径深度排序逐级 `mkdir` 再传文件；
  - **手动页单文件上传接口 `/api/manual/carvera/files/upload` 不会替目标目录补 `mkdir`**，调用前确认目录已存在。
- **`tfcard_check` 只测“能读”（对 `/sd` 发 `ls`）**，测不出只读/写保护或坏卡。
  - **[真机实测 2026-12-27，固件 0.0.14.0.0.10]** 一张空卡 `tfcard_check` 和 `wifi_scan` 都通过，随后 `mkdir /sd/x` 报 `could not create directory`、上传回 `0xB5`。
  - 排查“检测通过但上传失败”时先怀疑**卡写保护开关、只读卡、劣质/坏卡或 FAT32 文件系统损坏**，换卡或重格 FAT32，不要在原卡上反复重试。
- 只读/打开文件失败时，固件 `0xB5` 取消帧负载里可能直接带原因（如 `Error: failed to open file [...]!`），随后不再应答；驱动 `_raise_transfer_error` 已把非 `ok` 的 `0xB5` 负载并入报错并等短尾帧，自定义 `raw_frame` 调试也要看 `0xB5` 负载本身。

### 2.3 文件系统命令的特殊帧格式（裸 `raw` 极易误判）

- `rm` / `mv` / `mkdir` 失败时，错误帧 **`0x85` 的负载竟然就是 `ok`**，真正原因在相邻 `0x90` 文本（`rm` 在 `0x85` 前，`mv`/`mkdir` 在后）。驱动已做前后短窗收集；不要只看 `0x85` 负载 `ok` 就判成功。
- `ls` 把多条 `\r\n` 行攒在**同一个 `0x83` 帧**里；文件名中的空格编码为字节 **`0x01`**（例如 `Y-0-280 (Min-210) - 副本.NC` 会变成带 `0x01` 的长串）；空目录只回结束帧 `0x84`（不是目录不存在）。
- 解析 `ls -s` 要按**行尾“数字大小 + 14 位日期 `YYYYMMDDhhmmss`”**从右往左切分，不能按第一个空格切，否则带空格文件名会把大小/日期解析错位。
- 上传/同步 `.md5` 旁路文件时：普通文件在前、官方 `.md5` 最后传，避免固件自动生成的 `.md5` 旁路记录被后续覆盖顺序弄乱。

### 2.4 上传握手、分帧与落盘完成时机

- **A1S ESP32 上传入口是二进制帧 `0xB0`**，负载为 ASCII `upload <远端路径>`；发 `0xA2` 文本 `upload` 会被路由静默忽略。驱动先发 `0xB0` 并留约 50ms 切入延迟，超时再回退 `0xA2` 兼容旧固件。
- **首份 MD5 可能被设备 `stream->reset()` 清掉**：主机发出 `0xB0` 后马上推首份 `0xB1` MD5，设备进入上传态时清流后回 `0xB1` 重新索要。收到设备回 `0xB1` 要立刻重发 MD5；`0xB2`/`0xB4` 重索要时重发摘要/上一数据帧；重发有序列号 `0xB3` 是请求重传该帧。驱动已处理并设重传上限。
- **上传与下载帧长口径不一样**：
  - `_upload_file` 默认分帧固定 **8192 字节**（除非显式配 `file_frame_size`，上限受帧最大长度约束）；
  - `_download_file` 的 `file_frame_size` 在串口/USB 取 **128**、WiFi 取 **8192**；
  - 部分旧文档把“串口 128 / WiFi 8192”写成通用文件传输规则。**不要随意给上传强配 `file_frame_size`，也别按 128 字节固定帧数估算上传进度。**
- **收到 `0xB4` 时文件还没落盘完成**：固件 `upload_success` 顺序是先回 `0xB4`（数据帧收齐）→ 再 `fclose` 刷 FAT 与目录项（几 MB 文件需几百毫秒）→ 最后推 `0x90` 文本 `Info: upload success: <路径>.`。旧逻辑收 `0xB4` 后只等固定 240ms，紧接着 `ls` 会假报“未找到文件”。现在驱动会等 `Info: upload success`（按文件大小 1~10s 预算，超时未回标 `finalized=false`）；手动页上传后目录核对也会重读，写自定义脚本时上传后立刻 `ls` 要允许重试 2~3 次。
- **传输报错/取消后固件盲等 1 秒**：任何上传/下载异常或本地中断都要发 `0xB5` 取消（设备已主动用 `0xB5` 关闭则不要重发）并等约 **1.1s**（`TRANSFER_ABORT_SETTLE_S`）再发下一条指令，否则那 1 秒内发的 `ls`/`?` 会丢。上次传输卡死还可能一直占着固件传输槽位（报 `Other client is currently uploading/downloading files...`），需重启机器恢复。

### 2.5 OTA 与 TF 卡升级：传上去 ≠ 自动升级，刷了 ESP32 ≠ 刷了 LPC

- **v2 聚合包上传后不会自动 OTA**：只有 v3 头（`hdr[4]==3 && hdr[5]==40`）上传成功才自动开始；线上 `0.0.13` / `0.0.14` 聚合包是 **v2 头**（32 字节，magic `0x4D5173EE`），传完 `/sd/firmware.bin` 后必须显式发控制台命令 **`upgrade`**。
- **`HTTP POST /update` 只刷 ESP32**：只走 `esp_ota_*` 更新 ESP32 应用并重启，**不刷 LPC、不解聚合包**。要升整机 LPC+ESP32 用流程 `firmware_upgrade` 操作。
- **陈旧包会被升级器直接删掉**：升级器核对聚合包字节 24~31 的 CRC 与 NVS `lpc_pkg_crc`，不符视为陈旧包直接删除 `/sd/firmware.bin`——重启后发现包不见了不一定是误删，先看是不是版本/CRC 被判陈旧。
- **OTA 过程会断 USB、先重启 ESP32 再刷 LPC**：状态 `0` 空闲 / `1` 刷 ESP32 / `2` 刷 LPC / `3` 复位中或失败提示 / `4` 成功。写 `4/100` 后约 3 秒 ESP32 重启，随后靠 NVS `phase=2` 和 `/sd/lpc1768.bin` 走 UART DFU 刷 LPC，期间 USB 掉线和查询超时是预期过程。
  - 刚触发时还没起来，看到 `state=0` **不能判成功**：驱动要求先见过激活（`saw_active`）才能把回 0 当完成；
  - `saw_active` 之后 `state=3` 持续超过 10s 才判 OTA 失败；
  - 看到 `state=4` 或激活后回 0 还不算完，要跨重启连续 **2 次独立回读 `version == target_version`** 才算成功；
  - 升级进入 phase=3 失败态时控制台持续打印 `Error: Previous firmware upgrade failed. Please re-upload the firmware package.`，需重新上传聚合包。
- 升级后先跑 `tfcard_check` 再做 TF 卡文件核对/上传，把“SD 卡没挂载”与“固件升级失败”分开。

### 2.6 换电脑/换系统跑流程：JSON 里写死 `D:/烧录器/...` 的路径坑

- **[工作区核查]** 当前 `data/Makera A1S ATC机型整机功能初测.json`、QTC 初测 JSON、自动装刀高亮版 JSON 的 SD 同步步骤 `mk1_sd_sync_*` 里，`upload_file` 的 `local_path` 大量写死为：
  `D:/烧录器/A1SFirmware-v0.0.14.0.0.10/TFcard/...`；生成器 `data/build_a1s_script23_v016_json.py` 等也把 `TF_SOURCE_ROOT` / `FW_LOCAL_PKG` 写成 `D:\烧录器\...`。
- 提交 `729469e` 只改了**测试用例**改为从仓库 `src/data/tfcard/*.zip` 解压校验，**没有改掉流程 JSON 和数据库脚本里的 `local_path`**。
- `upload_file` 在本机路径不存在时的回退顺序（`src/testsystem/protocols.py:4865-4878`）：
  1. 若传了 `fallback_subdir`，找 `<data_dir>/<fallback_subdir>/<文件名>`；
  2. 依次找 `<data_dir>/nc/<文件名>`、`<data_dir>/firmware/packages/<文件名>`（均**只取 basename，丢掉子目录结构**）；
  3. 找内置 NC 目录 `_bundled_nc_dir()/<文件名>`。
  它**不会自动去 `src/data/tfcard/*.zip` 里解包找文件，也不查 `data/download/`**。找不到最终报本地文件读取失败；若 `data/nc/` 恰好有同名但不同内容的文件还会拿错文件（后面 MD5 断言才会拦下）。
- 另一处不同行为：`download_file` 对不存在的 Windows 盘符路径会回退保存到 `<data_dir>/download/<文件名>`（跨平台取 basename 由 `_local_basename` 处理），这与上传回退规则不同。
- 现场做法：
  - 跨工位/发布包部署优先用 **`upload_tfcard_bundle`**（从数据目录 `tfcard/` 下的 zip 整包读取并自动建目录），不要手工逐文件指 `D:\烧录器`；
  - 若必须用逐文件 `upload_file` 同步 `config.txt` 等，提前把官方 TF 卡目录按相对路径放到工位可读的位置并改流程 `local_path`（或显式设 `fallback_subdir` 指向解压后的 TF 目录；注意 `fallback_subdir` 也是拼 basename，子目录文件需分别放置），不要把开发机 `D:/烧录器` 原样下发到产线机；
  - 流程里 `.nc` 文件若已预置在数据目录 `nc/` 下可按 basename 命中回退，但同名不同内容风险自担，跑前仍要核对远端 MD5。

### 2.7 WiFi、机器名、热点名与蓝牙名的下位机规则

- **WiFi TCP 空闲 10 秒被设备主动断开**（`wifi.tcp_timeout_s` 默认 10s）：长 `sleep` 后第一条指令慢一下、日志打“TCP 重新连接”是驱动空闲 8s 预重连的正常现象。设备 TCP 客户端有数量上限，手动页/Makera Studio 残留连接占坑时报 `The maximum number of client connections has been reached`。
- **`switch_transport` 多机/双网卡易切错机器**：UDP 3333 每秒广播（存在同名不同 IP、AP 固定 `192.168.4.255` 广播、payload IP 与源 IP 不一致）。连机器热点时显式写 `host: "192.168.4.1", tcp_port: 2222`（或精确 `match_name`），别只靠模糊广播匹配。`host_wifi_connect` 会等电脑拿到 `192.168.4.x` DHCP 地址（仅 Windows）。
- **切到机器热点后大文件更慢，且电脑断外网**：同一 3.97MB 文件真机实测 WiFi TCP ≈50s（瓶颈是每帧停等往返，TCP `?` 往返约 80ms），USB ≈31s。**固件包和大文件上传排在切 WiFi 之前走 USB/串口**；电脑连机器热点期间无互联网，Hub 同步/在线更新暂停属正常。
- **`wifi.machine_name` 不存 NVS，且空卡写不了**：写配置先打开 `/sd/config.txt`，空 FAT 卡缺文件就报误导性的 `not enough space to overwrite existing key/value`；`config-get` 报 `is not in config`。先用整包/单文件把官方 `config.txt` 上传到 `/sd` 再命名。
- **改热点 SSID 与改蓝牙广播名生效条件不同**：
  - AP 热点名：执行 `softap_refresh`（内部 `ap disable` → `ap enable`）可免断电刷新，但必须在 USB/串口下执行——关开热点瞬间 TCP 客户端会掉线，走 WiFi 时驱动拒绝执行；
  - 蓝牙广播名 `MK_<机器名>`：只在**整机开机 BluFi init finish** 时构造一次并锁定。`reset`（ESP32 侧被路由到 OTA 任务唤醒分支）或 LPC `NVIC_SystemReset()` 都不算干净的 ESP32 重启，**必须整机断电 5 秒重上电**，然后用电脑侧 `ble_scan` 真扫到 `MK_<新名>` 验证，不能只看 `config_get` 或 `state=Idle` 假通过。机器名保持简短（注意 `MK_` 前缀、广播字段长度及固件构造函数截断，建议字节长度控制在约 23 字节以内更稳妥，以 `ble_scan` 实测全名为准）。
- **射频与 `wlan` 细节**：
  - 只支持 **2.4GHz**，WPA2 或 WPA2/WPA3 过渡模式可用，5GHz-only 和 WPA3-only 连不上；
  - 裸 `wlan -d disconnect`（不带 `-e`）不回 `0x84` 结束帧会超时，统一用驱动 `wifi_disconnect`（带 `-e`）；
  - **机器自己的 `wlan -e` 扫不到它自己的 SoftAP**（ESP32 STA 收不到本机 SoftAP beacon，2026-12-22 真机实测扫 17 个热点无自身），首行还有一行固件扫描状态文本（可能截断 UTF-8），不是热点。测机器热点信号强度用电脑侧 `host_wifi_ap_info`；测机器 WiFi 收外部热点能力才用设备侧 `wifi_ap_info`（驱动已过滤首行状态文本）。

---

## 3. 通讯链路、协议应答与状态回读

### 3.1 `play` 静默成功、HALT 静默丢弃、指令“回原文不回 ok”

- **新一代固件 `play` 成功完全静默**（A1S v0.0.13+、MakeraZ1 1.1.4+，ESP32 接管 SD 后经 `0xF1~0xF3` 喂 G 代码给 LPC）：
  - 固件镜像里没有 `Playing %s`；失败才回 `Error:open file failed[P0]`、`ERROR:Machine has not been homed...`、`Currently printing...`。
  - 若把通讯项十几分钟的长超时直接传给 `play`，静默成功会傻等整个长超时。
  - 驱动 `_play_request` 只等 **1s** 短窗口收错误/`Playing`，超时后轮询 `?`：进入 `Run/Hold/SUSPEND` 算开始，进 `Alarm` 报停机原因，一直 `Idle` 报未开始（核对路径与回零）。手写 `raw play ...` 不会自动走这套状态确认，慎用裸 `raw` 替代 `play` 操作。
- **HALT/Alarm 状态下 Player 指令被静默丢弃**：固件 `Player::on_console_line_received` 开头 `if is_halted(): return`。`play`、`download`、`upload`、`abort`、`suspend`、`resume` 发出后连 `0xB5` 都不回。未回零执行 `play` 也会打印未回零错误并把机器置 HALT。
  - 驱动对 `play`/`config_and_run`/`download_file`/`upload_file` 已做 `?` HALT 预检，Alarm 时直接报停机码与中文原因；恢复先 `$X` 解锁，未回零再 `$H`。
- **成功应答不是 `ok` 的指令**：`play`（`Playing ...`）、`abort`（`Aborted playing or paused file.`）、`reset`（`Rebooting machine in 3 seconds...`）等回固件原文；流程 `assert` 要按原文或状态判断，不要断言等于 `ok`。
- **固件 1.0.9 根本没实现的规约指令**（回 `ok` 不执行或直接不支持）：`sn-get`、`sys-time`、`0xB7` 加工文件查询、`M861/M862` 蜂鸣、`M951/M952` 延时录像、`M331.1/.2/.4` 自动吹气/清台面/静电。用老固件做产测不要对这些写“必通过”断言。
- **`M331.0/.1/.2` 功能随机型变**：A1S v0.0.13 起 `M331`/`M332`（.0）按机型生效，model 1 是自动集尘、A1S/A1SATC 是自动外部输出；旧 `.3` 外部输出已取消，发 `M331.3` 回 `error:Unsupported command`。流程用 `set_aux_mode` 的 `vacuum`/`extout`（驱动统一发 `M331`/`M332`）。

### 3.2 终帧、错误洗白与异步插队

- **G/M 代码先出信息行再补终帧**：模块先打印 `0x90` 信息（如 `Start atc...`、`Speed factor...`），分发器最后统一补 `ok`/`error`。拿到第一行 `Start atc` 就返回会导致下一项抢跑。
- **`error` / `ALARM` 后仍可能跟 `ok`**：例如 `M6T7` 在 HALT 下回 `error:Alarm lock` 后仍跟 `ok`。驱动见到 `error`/`ALARM`/`Error:`/`ERROR:` 或 `0x85`/`0x91` 即判失败，不会被后面的 `ok` 洗掉。
- **普通说明文字其实是拒绝执行**（不带 `error:` 前缀）：如 `File not found`、`Can not suspend`、`Not currently playing`、`Currently printing, abort print first`。驱动 `REFUSAL_MARKERS` 已识别；自定义脚本写文本匹配时要覆盖这些原文。
- **ATC / 调平 / 校准的 `ok` 只是入队**：`M6Tn`、`M491`、`M495` 由 `ATCHandler::on_main_loop` 后台逐步执行，结束才推 `Done ATC`；而且 Studio 真机日志有 **`Done ATC` 同一毫秒紧跟中断/错误行** 的记录。
  - 正确做法：等 `Done ATC`（长预算）→ 再用约 0.15s 尾窗吸收残余 `0x90` 并检查 `Aborted by halt`/error → 再做状态 + 刀号/TLO 两次一致回读。驱动 `change_tool`/`calibrate_tool`/`do_leveling` 等已内置，裸发 `raw M6...` 没有这层保护。
  - 用 `raw M321` 触发的换刀以 NullStream 派发，没有标准起始标记行，不能套普通 M 代码的起始行匹配。
- **异步推送会插队**：固件每 5 秒主动推 `0x71` 版本帧（`version` 查询可能先收到推送版本而不是 `version = ...`）；无线探针随时推 `WP voltage` / `WP power` / `RF Received Data`，Player 推 `Done printing file` / `Aborted by halt`。驱动对 `?`/`diagnose` 只认 `0x81`/`0x82` 帧、对文本应答跳过异步正则，手写裸 socket/串口脚本必须自己过滤。

### 3.3 设计上就不回帧的指令

| 指令 | 固件行为 | 正确写法 |
| --- | --- | --- |
| `!`（进给保持）、`~`（恢复） | 不回 `ok` | 只发不等，用 `?` 确认状态变 `Hold` / 恢复（驱动 `hold`/`resume_hold` 已处理） |
| `time <ts>` | 只设时钟不回帧 | 发完用 `time` 查询回读校验（用 `sync_time` 操作） |
| `$X` | 仅 HALT/Alarm 状态回 `[Caution: Unlocked]\nok`，其他状态静默 | 先查状态；非 Alarm 只发不等，或容忍解锁回读滞后 |
| `wlan ...`（不带 `-e`） | 没有 `0x84` 结束帧 | 用驱动 `wifi_connect`/`wifi_disconnect`/`wifi_scan`（带 `-e`） |
| `reset` | 回 `Rebooting machine in 3 seconds...` 后约 3s 重启、数秒不应答 | 不要发完立即等 `Idle`；固定等 ≥4.5s 再 `wait_for` |

### 3.4 `ok` 回来后状态值还滞后 20~450ms；主轴 M3/M5 要 2.5~3.2s

- **[真机实测 2026-12-19，A1SATC 固件 0.0.13.0.0.10]** `?`/`diagnose` 往返本身稳定约 20ms，滞后来自固件状态缓存刷新：
  - 刀号（`M493.2`）、激光位（`M32x`）、`G10 L20` 工作坐标：滞后 **20~140ms**；
  - 照明、蜂鸣、主轴/电源风扇、扩展输出、吹气、探针供电/充电等开关量：滞后 **110~450ms**（多数 290~320ms）。
- “发指令 → 立即读状态 → 断言”约一半概率读到旧值。流程里开关动作后一律用 `wait_for`（秒级超时）轮询，不要 `sleep 50ms` 或立即断言。编译器 `lint_script` 的“动作后紧跟读状态”提醒要认真处理。
- 驱动已内置一致性等待的项：刀号设置、`laser_enter`/`laser_exit`/激光测试开关（最多 3s）、ATC/校准 `Done ATC` 后的两次一致回读、`unlock` 滞后容忍；其余开关量由流程自己等。
- **`diagnose` 的 `machinefan` 字段不反映 `M871`**（实测 4s 内不变）：机舱风扇状态改用 `switch machinefan` 的文本回读。
- **主轴 `M3` / `M5` 真机要 2.5~3.2s 才回 `ok`**（固件等主轴升到目标转速/停转确认）：普通指令默认 2s 超时会误报。驱动 `spindle_on`/`spindle_off` 默认预算分别给到 15s / 10s；调用方若显式传更短 `timeout_ms` 会覆盖保护。

### 3.5 串口/USB/TCP 链路的下位机与驱动坑

- **Windows 串口写后改 `serial.timeout` 会丢待发字节（FTDI 实测）**：
  - pyserial 给 `serial.timeout` 赋值会调 `SetCommState`；FTDI 驱动 `2.12.36.20` 会丢弃刚写入尚未发完的字节（联机实测约 2/3 请求根本没发出去，表面像下位机不应答）。
  - 驱动已改为 `timeout=0` 非阻塞打开 + Python 侧 `_read_serial` 轮询读超时，写后绝不改串口参数。不要在自研扩展里绕开 `_read_serial` 去改 `serial.timeout`。
- **帧截断与 CRC 变体**：
  - 只应答 CRC 正确的完整帧，CRC16 变体必须配 **`xmodem`**；CRC 错设备完全静默不回错误。
  - 帧被截断时设备解析器会“吞掉”后续数据再恢复（1.0.9 FT4232H 实测：截在帧头后 2 字节吞接下来 1 个请求；截在 3 字节处约再吞 130 字节），表现为连续多次超时。排查线材/干扰，必要时向设备发 `0x00` 填充让残帧凑满立即恢复，不要只反复重发完整帧撞窗口。
- **串口写到一半断线，盲目重发会让运动/换刀执行两次**：
  - `write` 中途抛 `OSError` 时，旧连接可能已经送达部分甚至全部字节；
  - Carvera 串口/TCP 默认 `resend_after_reconnect=False`：只有句柄已关闭/为 `None`（确定未写出）才直接重连重发；写到一半失败则重连后报错并注明“是否送达未知、未自动重发”，同时重置解析器与帧代际。只有纯只读调试才开 `resend_after_reconnect=True`。
  - **通用 `SerialProtocol`（非 Carvera 协议）仍有写失败重连重发语义**，非幂等动作别直接套用。`release()` 后 `_released=True` 阻止一切自动重连，避免手动页断开后在途轮询又把串口占住。
- **多机 COM 识别与 Z1 WinUSB**：
  - 显式 `port` 现在最优先，只有留空/`auto`/`自动` 才按 Makera 名称识别或单口兜底；多工位现场仍建议**每个工位固定显式 COM**，避免自动识别抢到扫码枪或另一台机器。
  - 整机 **`MakeraZ1 (USB)` 是 ESP32 TinyUSB 厂商自定义接口（VID `303A` / PID `4002`、Class_FF）**，Windows 不建 COM 口，COM 列表和串口识别都找不到。要用 `transport="usb"`（bulk OUT `0x01` / IN `0x81`），多机同插必配 `usb_serial` 按 USB 描述符序列号选机器。被 Makera Studio 占用时报 `Resource busy`，先退出 Studio/手动页占用。

### 3.6 急停、暂停、停止与并发轮询

- **实时字符与普通文本不是一个模型**：
  - `0x18`（急停）、`!`（Hold）、`~`（恢复）是单字节实时字符，固件接收层立即处理，不进 G 代码队列；`0x18` 直接置 `halt_flag` 进 Alarm（`H=13`），不等应答。
  - 文本 `abort` 在固件 `ALWAYS_ALLOWED` 白名单，忙时串口分发器照样处理，可打断 Player/ATC 回 Idle；但它内部先派发 `M5` 出一帧 `ok`，后面还有终行，驱动已处理。
  - 文件传输中中断应发本地取消 + `0xB5`，**不要发文本 `abort`**；HALT 下连 `0xB5` 都可能被 Player 开头拦掉，所以进传输态前必须做 HALT 预检。
- **日常收尾优先 `abort` / `settle_device`，别一上来 `0x18`**：发了 `0x18` 进 Alarm 后，后续关灯 `M832`、松刀/收尾指令可能被忽略，还要 `$X` 甚至 `$H` 才能恢复。测试项 `cleanup_actions` 与整场停止前由 `settle_device` 屏障处理忙态（先 `abort` 等 3s，`hard=True` 且无效才升级 `0x18` 并等 Alarm）。急停发送走 `send_realtime` 不经 `_io_lock`（防长 `$H` 持锁几十秒急停发不出），只加 `_tx_lock`（上限 0.8s）。
- **超时放弃等待 ≠ 下位机已停下**：固件 `M490.1` 等 M 代码在 `GcodeDispatch` 内联执行并等运动排空；`$H` 在串口线程内联执行（状态 `HOME`），换刀为 `TOOL`；完成前普通指令无应答只排队。超时未清 `_unacked_command` 就继续发会掉进“无应答黑洞”。收尾前先用短超时 `?` 区分 `HOME`/忙态/Alarm/空闲，仍忙则非逃生指令一个字节都不要发。
- **多路轮询抢同一设备通道造成“满屏设备忙”/误判断联**：
  - 曾出现前端每 2s 并发打 `status` + `diagnose`、局部定时器叠加抢串口锁、机器配置页一次并发打 57 个 `config_get` 被手动会话忙门禁互拒（422）；
  - `manual_jog` 弹窗曾同时跑后台 `?+diagnose` 和自己的状态轮询、光栅预览每次做 3 次稳定采样占光栅串口数百毫秒，导致点动状态超时、光栅值闪空白。
  - 现已改为单轮询所有者 + 内存快照（前端约 500ms 拉缓存不占串口）、状态轮询非阻塞拿不到锁就跳过、改设备的指令忙时立即 422 不排队、急停直通；`manual_jog` 关闭后台诊断轮询、光栅预览 1 次轻量采样并保留上次有效值。不要在自定义页面/脚本里再叠加多个高频独立轮询。

---

## 4. 回零、限位、报警码与运动/校准动作

### 4.1 机械坐标为负域，软限位越界直接进 Alarm

- A1S/A1SATC 回零参考点在正向软限位一侧，机械坐标有效域为负（TFcard 常配 `-302 / -212 / -121`，部分固件默认 `-371 / -250 / -135`）。软限位只对已回零轴生效，Z 探测期间豁免。
- 一旦越限且 `soft_endstop_halt` 为真会触发停机码 **`H=10`**（`Soft Endstop X was exceeded - reset or $X or M999 required`），整条运动链被打停进 Alarm，不只是拒绝这一次点动。
- 旧脚本里“从原点附近正向 `move(+250)` 走平行度/AutoLevel”之类写法会跨到正域触发软限位。走位前先读 `/sd/config.txt` 的 `soft_endstop.*` 做动态预检，在负坐标安全域内设计点位；驱动 `move_machine` 已内置 TFcard 软限位预检。

### 4.2 停机码恢复条件与加工 Y 区保护

| 停机码 `H:` | 含义 | 恢复方式（常见坑） |
| --- | --- | --- |
| `H=10` | 软限位越界 | `$X` 解锁（或按固件提示恢复），退回安全负坐标区；先核对是否其实触发了加工区保护文本 |
| `H=11` | 舱盖打开 | 关舱盖并确认 `limits.cover` / `cover=1` 后再运行；NC 首行保护常与舱盖报警混淆 |
| `H=13` | 急停触发 | 松开物理急停，`$X` 解锁，必要时重新 `$H` |
| `H=15` | 未回零 | `$H` 回零并 `wait_motion` 后再动轴 |
| `H=21` | 硬限位触发 | **只发 `$X` 不够**：先撤除物理阻挡 → `reset` → 等 ≥4.5s → `wait_for` 回 Idle → `$H` 回零 |
| `H=22/23/24` | X/Y/Z 电机错误（阻挡、过流、失步保护等） | 同上，属于需重启 MCU 组；先用低速 `G1`（如 F300/F200）从安全中段测试，断言排除软限位 10 和急停 13，并检查 `estop=0` |
| `H=25` | 主轴堵转 | 停主轴、查负载与刀具，解锁/回零按状态确认 |
| `H=41` | 主轴报警 | **需断电重启**，软件 `$X` 解不掉 |

- **A1SATC LPC 0.0.13.0.0.9 新增“加工 Y 区保护”**：机器坐标 `Y` 必须 `≤ anchor1_y + atc_y_limit_offset`（官方 `-202.47 + 136 = -66.47mm`）才允许 Z 变化或 XZ/YZ 圆弧。回零后间隙位 Y≈-27 不在加工区内。
  - 首行 NC 若同时带 XY 和 Z（如旧 LED NC `G53 G0 X-50 Y-120 Z-15`）会直接报 `error: Enter machining Y area before Z-changing or XZ/YZ arcs.` 并给 `H=10`。
  - 正确做法：首段先纯 XY `G53 G0` 进加工 Y 区，再做 Z 变化；LED 疲劳 NC 全程不带 Z；流程前确认舱盖关闭并用 `monitor_motion` 抓精确 `halt_reason` 区分软限位/保护。

### 4.3 `M495`、裸 `M321` 与探针/激光/主轴联动坑

- **`M495`（调平/平整度探测）在刀号已是 T0 时起始不抬 Z**：固件脚本只在刀号不是 T0 时走相应起始换刀/抬 Z 分支；结束时状态停在 `AUTOMATION`，也不自动回间隙位。
  - 连续调平/探测前后显式抬 Z 或去间隙位；AutoLevel 5×5 起点要按 `anchor1_x/y` 动态算在机械 X≈-280~-30、Y≈-195~-70 的安全范围内（不要旧写法 `A380 B280` 从负域跨到 0 以上）。
- **裸 `M321` 进激光会附带换刀与坐标偏移**：A1S v0.0.13 `Laser.cpp` 的裸 `M321` 分支附带 `M6T8888` / `M6T-1` 换刀和 `G92.5Z0` 偏移，`ok` 只是受理。流程进激光用 `laser_enter`（`M321.2`，跳过换刀与 G92 偏移），物理装卸激光模块用 `M490.1`/`M490.2` 并显式维护刀号（T8888 / T-1）；`M321.2`/`M322` 本身不物理松刀，退出后刀号仍可能是 T8888。
- **主轴转速测试前必须确认退出激光**：激光模式下 `M3` 会变成激光输出。跑主轴转速项前硬断言 `laser.mode == 0` 且 `laser.test == 0`。
- **手动 `manual_jog` 弹窗动作限制**：点动步进上限 50mm、步进速度上限 6000（默认步距 1、进给 600）；光栅清零与点动要求机器 `Idle`。

### 4.4 出厂 SN 与配置恢复顺序

- **SN 写进 ESP32 NVS 后不可覆盖**：存于 `factory:machine_sn`，一旦非空，`sn-set` 一律拒绝（`The value of sn cannot be changed`）。复测/换标签重跑报此错时先用 `sn-get` 核对是不是连错机器或贴错标签。
- **SN 格式**：1~32 位非空格可打印 ASCII（`0x21~0x7E`），含空格会被固件分词截断或写入失败；空机回读 `sn = null`。
- **幂等写入**：用驱动 `write_sn`（先 `sn-get` → 已等于目标直接过 → 空值才 `sn-set` 并独立 `sn-get` 回读比对）。顺序放在固件升级之后（OTA 保留 NVS，但配置/流程顺序清晰便于追溯）。

---

## 5. SAD350 光栅尺、无线探针与蓝牙配网

### 5.1 SAD350 读数器（真机联调最易踩）

- **字节序与 CRC 别混**：
  - `0x41`：数据 16B（4B 状态字 + XYZ 各 4B），数据**大端**有符号；
  - `0x43`：数据同索引，但坐标**小端**；
  - `0x45`：数据长 `4 + 轴数×4`（大端，按返回轴数 3 或 5 解析 X/Y/Z/U/W）；
  - 帧尾 CRC 是 **CRC16-Modbus 小端**——坐标大端不代表 CRC 也大端。
- **坐标缩放看各轴小数位状态位**：状态字 bits `11..8`（X）、`15..12`（Y）等给出小数位数（0~7），默认按 `10^n` 除（小数位 0 返回整数）。别统一按 float32 或固定除 100 解。
- **单位/直径/小数位没有串口写命令**：协议只有 `0x41/0x43/0x45` 读和 `0x42` 主界面清零，只能在读数器按键上改。
  - bit1 直径模式开启会让 X 读数**翻倍**，直接污染脉冲计算；
  - 测前必须自动断言 `单位 == 0`（mm，状态字 bit0 在文档中对数据标 `No Effect`，仍须核对）、`直径 == 0`、`X轴小数位 ∈ [2,7]`（建议按键设 3 位小数）。
- **唯一光栅尺换装 X/Y/Z，但线缆永远插读数器 X 输入通道**：脚本统一调 `读取X轴坐标`、校验 `X轴小数位`。测 Y/Z 时不要因为机器轴是 Y/Z 就去调 `读取Y轴坐标` 或插到 Y 口。
- **悬空未接的 Y/Z 通道会乱跳**：只接了 X 通道时，0x41 里 Y/Z 原始值仍会变化。若稳定读取比较“完整状态字 + 全轴坐标”就永远凑不齐 N 次一致。驱动已改为单轴读取/单轴清零回读只比较**目标轴原始值 + 该轴小数位**（X 附带单位/直径位）。
- **清零必须回读校验**：`0x42` 下发后偶发第一次回读非 0、第二次才为 0。正式流程保持 `回读校验=True`（手动点动清零强制 `稳定次数=5, 超时=2000ms, 重试=3`）；`manual_jog` 实时预览才用 `稳定次数=1` 轻量读并保留上次有效读数，正式补偿拟合采样不能关稳定判断。
- **超时/CRC 错就关开 USB 串口会造成 DTR 抖动“假断联”**：
  - 初版 `d9e3d41` 对所有 `OSError` 和 `Sad350Error`（含纯超时、CRC 错、残帧）一律 `close()` 再 `open()`，USB-RS485 重开触发 DTR 抖动导致转换器/总线重新初始化，越重试越像断联；
  - `b8f1727` 已修：**只有真实串口 I/O 故障**（`OSError` 或 cause 链含 `OSError`、句柄失效）才关闭重开；纯超时/CRC/残帧只 `_flush_input()` 在原句柄重试；
  - 整条事务（含稳定采样、清零+回读）包在同一把可重入锁 `RLock` 里，`close()` 也要等事务锁；帧间留 `frame_gap_ms`（默认 10ms）总线空闲间隔，接收端按 `设备ID+功能码+索引` 滑窗重同步噪声字节。不要在业务侧写“出错就重连串口”的外层循环抵消这层修复。

详见 [SAD350_GRATING.md](SAD350_GRATING.md)。

### 5.2 无线探针供电、充电滞环与激光回显

- **探针改址 `M470` 的地址字节会截断帧**：
  - 地址按 16 位截断，合法范围 `1~65534`，且 `0`（非法）、`0xFFFF`（广播）不能用；高或低任一字节为 `0x23`（`#`，被改址状态机提前当结束符）、`0x0A` 或 `0x0D`（截断回报行）都会导致改址失败或回报截断（例如十进制地址含特定低字节时主板显示改了、接收端没改）。
  - 驱动 `probe_alloc` 已自动派生避开坏字节的地址；`get wp` 只打印主板本地 RAM 的 `Probe Addr:[%u]`，不发 `Q` 也不读无线接收机。改址必须传 `verify_receiver=true`，等接收端落盘后异步回报的 `WP power: [...], addr: <期望值>` 一致。
- **`M471` 的 `ok` 只是进入配对监听**：
  - 先长按探针到绿灯快闪再发 `M471`，成功行 `WP PAIR SUCCESS!` 实测在 `M471` 后约 **12~15s** 到（30s 窗口内），配对前后地址不变；
  - 上一轮被取消/超时窗口**迟到的 SUCCESS** 可能落进本轮。驱动已做全局配对互斥、排空滞留帧、记录起始时间戳只收本轮时间戳后的结果行；`SUCCESS` 后还等 3s 做“按住触发=1、松开=0”两段实测确认是本探针学到了地址。手写 `M471` 脚本不要见 `ok` 就判配对成功，也不要一见 `SUCCESS` 就不做触发实测。
- **`M841`/`M842` 充电开关与固件 3.6V/4.1V 滞环互抢**：
  - SerialConsole2 对每次电压上报 `V<=4.2` 跑滞环：`V<=3.6` 且充电关 → 自动开并推 `start charging`；`V>=4.1` 且充电开 → 自动关并推 `end charging`。
  - 满电时刚 `M841` 手动打开就被保护关掉，低电时刚 `M842` 关掉又被自动补开；发完立刻读 `diagnose C:` 看到的状态可能正相反。
  - 用驱动 `probe_charge_test`：清滞留帧后下发并立即连读 `diagnose C:`，同时接受 `M841` 后的 `end charging`（证明开过、被满电保护关）和 `M842` 后的 `start charging`（证明关过、被低电补开）作为动作证据；结束恢复 `M841` 交回滞环。
  - `diagnose` 的 `W:` 只是最后一次电压上报缓存：固件只在开机第一次主循环发一次 `Q`，`get wp` 不泵帧，所以 `W:0.00` 常表示“开机以来没收到上报/未配对”，不是实时电压；>4.2V 的 V 行还会被丢弃。
- **探针“灯亮/灭”状态回显不等于物理光路**：
  - 有线探针 `M831/M832` 控制的是供电开关，`diagnose T` 只是供电开关回显；若 SD `switch.toolsensor.output_pin` 配错或有保持回路，`T=0` 物理灯仍可能亮；
  - 无线探针 `M494.0` 是启动 **120s 每秒补发 `'L'`**；`M494.2` 只停止主板补发——2.4G 协议里 `L` 只点亮，**没有远程关灯命令**，已点亮的残余激光靠探针自身超时在数十秒内熄灭；
  - 激光目视判定项必须“**先执行关闭（`M832`/`M494.2`），后弹 `yes_no` 判定窗**”，中间不夹 `assert`（断言提前失败会导致还没关灯就退出），同时配 `cleanup_actions` 兜底失败/重测/中止路径。

### 5.3 BluFi 蓝牙配网与 BLE（与官方规约有硬差异）

真机联调已确认设备实现与《Carvera-Controller 通讯规约 v0.16》第 4 章多处不一致，细节与完整排障见 [BLUFI.md](BLUFI.md)，这里列最容易重踩的 6 条：

1. **帧序号 `seq` 从 `0x00` 开始**严格递增（首帧发 1 直接报 `ESP_BLUFI_SEQUENCE_ERROR` 码 0；`0xFF` 后循环）。
2. **MTU 517 时不能按 `MTU` 直算片长**：单帧 Data Length 上限 255；且设备对**每个带分片位的帧**都剥掉数据区前 2 字节（不只是首帧）：
   - 分片首帧前 2B 放总长小端，中间帧也要放 2B 占位再加数据片，**尾帧不带分片位、数据区纯尾片**（使累计负载 + 尾帧长 == 总长）；片负载上限 `min(253, MTU-9-2)`；装得下的单帧直接整包不带分片位。若所有帧都带分片位，设备永远凑不齐条件、静默不派发。
   - CRC 是取反 CCITT（`"123456789"` → `0xD64E`），覆盖 Seq+DataLen+**明文**负载，小端。
3. **DH 只支持 1024 位**（2048 报码 6，512 报码 8）；加密是 **AES-128-CFB8**（不是 CBC），IV 16 字节且首字节必须等于当前帧 seq；密钥由 DH 结果逐字节异或固定盐 `Z1_BLUFI_SALT_2025`（模 32 循环）后取 MD5。下发顺序 SSID(`0x02`) → 密码(`0x03`) → CONNECT（CONNECT 本身不加密不校验），完成发 `SET_SEC_MODE [0x03]`。
4. **`STA_CONN_FAIL` 不等于最终没连上**：固件带 1 秒自动重连，首次失败常随后重连成功；收到 FAIL 只记录、继续轮询到超时，且先检查错误队列再清理（别先 `clear()` 把 `201 未找到 AP` 原因清掉）。
5. **已连 STA 时重发配网会被固件拒（回 FAIL）**：每次配网前先 `wifi_disconnect`（`wlan -d disconnect -e`）断当前 STA；配网完成后用机器侧 `diagnose` RSSI `< 0` 独立复核（未连上热点时固件 RSSI 报 0）。
6. **Windows bleak 报 `Could not get GATT services: Unreachable`**：含义是“扫得到广播、此刻建不起 GATT 连接”（信号弱到只够广播、手机 App/另一终端占用、刚重启、蓝牙适配器异常），区别于“没扫到广播”（地址错/未广播）。驱动只对 `Unreachable` 隔 2s 重试 2 次并把原生 BLE 异常统一翻成中文只判当前项失败，避免一次蓝牙掉线把整场运行连带打崩。通用 `BluetoothProtocol` 是**每个动作单独连接→写→读→断开**，不适合需要持续会话/订阅的通知型设备；现场 BLE RSSI 建议优于 `-80 dBm`。

---

## 6. 独立烧录器/后端踩坑速记（区别于机器自带 OTA）

详细参数与验收规则见 [FIRMWARE_FLASH.md](FIRMWARE_FLASH.md)。下表只列最容易被误判为“程序坏了”的硬件/工具事实：

| 后端/对象 | 真机现象与根因 | 已落地的正确做法与现场注意 |
| --- | --- | --- |
| ESP32 esptool 整片擦除 / stub | 额外整片擦除制造几十秒高电流窗口，实测把 USB-Serial/JTAG 拉掉线；stub 压缩写入个别扇区块可停 17~30s | 默认关 `full_erase` 按需擦（镜像覆盖整片时勾了也跳过单独整擦）；单块超时保持 60s，用心跳展示“已 N 秒”；Secure Download Mode 不支持 stub 自动走 ROM 并跳过读回健康检查 |
| ESP32-S3 运行/下载模式切换 | 原生 USB 重枚举换 COM 号（实测 COM18↔27↔28）；或 COM 号还在列表但报 `ERROR_GEN_FAILURE (31)`（驱动未就绪） | 重连前固定睡满间隔（2/4/6s）再打开，不能只看“端口是否从列表消失”；仅当系统恰好只有一个乐鑫 VID `303A` 串口才自动跟随换号；多板同插用 CH340/CP210x 固定串口 |
| esptool 结束响应丢失 / 启动门禁 | 数据块全 ACK、最后 `finish` 响应帧丢时 Flash 可能已写好；只烧应用缺 bootloader 时文件 MD5 对但起不来 | `finish` 丢响应后重连做片上 MD5 校验，一致则 `hard_reset` 判成功并留 `finish_error` 痕；默认 `verify_boot` 读 `0x0` 查魔数 `0xE9`；查错误时同时看原始 `details.error` 防被进度行覆盖 |
| LPC1768 ISP | 只有 **57600** autobaud 可靠；预检主动 `Serial.open` 会拉 DTR/RTS 把板子复位；自研 uuencode 真机校验不过；应用基址 `0x4000` 前 16KB 是 bootloader | 用 `FlashMagicFlasher` 调 `fm.exe`（57600 + `--hardwareispentry`）；预检只枚举不打开串口；按 HEX 地址区分 bootloader/应用/整片，默认 `--eraseneeded`（流程 `options.erase` 对 LPC 忽略）；读区间按 1KB；成功须退出码 0 + `RESULT: File verified` + `verify_device` 读向量表；按完成 512B 块数算进度（`fm` 高地址往低写，按地址算会开头冲 90%） |
| pyOCD / J-Link | pyOCD 原生 FileProgrammer 校验是 TODO；`target` 填系列名识别不到；打包版漏收 `cmsis_pack_manager` 原生 DLL 报 `0x7e`；不填 `probe_serial` 多探针串台；J-Link `verify=true` 目前也是 TODO | pyOCD 用后端自带 1KB 分块 `read_memory_block8` 回读；`target` 写全名如 `STM32G431VBTx` 并带随包 DFP `.pack`；多探针每通道必配唯一 `probe_serial`；J-Link 后端不要用于依赖 `verified` 门禁的量产，优先 pyOCD |
| CC2530 SmartRF | 返回码 `0` 也可能 stdout 有 `ERROR: Verify failed`；只输出 `Programming flash...` 无 OK；只收 `.hex` 拒 `.bin`；CC Debugger USB 独占 | 专用后端三重判定：rc=0 + 输出含 `OK` + 无 `ERROR`；固件先转 `.hex`；多工位 CC2530 并行需分电脑（后端统一按 `cc2530:local` 互斥）；先跑 SmartRF 驱动安装器 |
| 峰岹 ForgeWriter | 静默成功返回码是 **`0xFF0000`** 不是 0（`0x0000~0xFFFF` 还是 ReadCrc 返回值）；每次启动联网查更新卡 15~150s 像擦除假死；返回成功但 `ErrInfo.log`/`Result.log` 有错；适配器 VDD 4.5~5.5V | 烧前幂等把注册表 `HKCU\Software\FortiorTech\FTMcuForgeWriter\Updater\AutoCheck` 置 0；按 `0xFF0000` 判 `-act0/1/2` 并 tail 日志 + 监听错误弹窗（有错立即 kill 判 FAIL）；每秒查 VID `1B3F` 防拔仿真器，`tool_stall_s` 与总 `timeout_ms` 共用预算；**仿真器 VDD 接目标板 `VDD5`，绝不能接 MCU 核心 `VCC`** |

---

## 7. 新流程/新版本上真机前的最小检查清单

1. **流程版本核对**：从现场「流程编排」导出实际要跑的 JSON，搜索 `config_get` + `steps_per_mm`——存在即为首次不安全旧版；确认 `raw` 读参的正则和 `default` 与当前轴/阶段匹配。接 Hub 时同步核对 Hub 端版本。
2. **TF 卡与配置基线**：
   - 卡为 FAT32 且已自动挂载，`tfcard_check` 通过后额外做一次小文件写入/建目录实测（排除只读卡）；
   - `config-get sd stop_on_cover_open` 能回值（确认 `/sd/config.txt` 在）；三个 `*_steps_per_mm` 回 `is not in config` 是正常首次状态；
   - 确认后续不会再跑会覆盖 `config.txt` 的初测 SD 同步或 TF 整包覆盖（或跑完重新补偿）。
3. **链路设置**：多机工位固定显式 COM（或 WinUSB `usb_serial`），`crc16_variant=xmodem`；不要手写不带 `sd` 的 `config-get`；`play` 用标准操作不用裸 `raw`。
4. **光栅读数器**：线插读数器 **X 通道**；按键设 mm、关直径模式、小数位 3；正式测前跑一次 `读取状态解码` 看 `单位=0`、`直径=0`、`X轴小数位∈[2,7]`。
5. **机械与人工确认**：
   - 起点落在推荐负坐标窗口内（X `-15~-20`、Y `-25` 左右、Z `-15` 左右），方向 -1 下行程不碰软限位；
   - `manual_jog` 里不点【回零】；Hold 后先恢复再点动；
   - 写参后重启前**真拆光栅与工装**再确认；补偿后若重新装夹，注意压紧力一致。
6. **结果判读**：区分 `pred_max > 0.02`（局部非线性/装夹主导，查机械）与 `pred_max ≤ 0.02` 但全点 `me` 超差（看返程回差 `mb`，不盲目重复补偿）；报警自恢复中只要动过光栅/夹具基准就终止整轴重跑。

---

## 8. 主要证据索引（便于后续核对与更新）

| 主题 | 代码 / 测试 / 文档 / 提交 |
| --- | --- |
| `config_get` 抛缺键、`config_set` 判定、`raw` | `src/testsystem/protocols.py:3787-3803,3844-3848`；`src/testsystem/carvera.py` `parse_config_get`；`src/testsystem/executor.py:434-469`（`extract` default 仅在未匹配时用） |
| 新读参容错与过原点 LSQ | `data/build_a1s_x_leadscrew_manual_origin_flow.py:67-90,301-320`；`data/build_a1s_yz_leadscrew_flows.py:69-81,398-416`（后者当时未跟踪）；`tests/test_leadscrew_x_manual_origin.py`、`tests/test_leadscrew_yz_flows.py` |
| 合并版旧 `config_get` 与全点判据 | `data/build_a1s_leadscrew_comp_flow.py:449`、`docs/A1S_LEADSCREW_COMPENSATION_PLAN.md` §10/§11 |
| 初测覆盖 `config.txt` / `config.default` | `data/Makera A1S ATC机型整机功能初测.json` 中 `mk1_sd_sync_01`、`mk1_sd_reload`；`src/testsystem/protocols.py:4822-4827,4865-4888`（整包 `skip_same=False` 与上传路径回退/8192 分帧） |
| 真机运行记录（本机库只读核查） | `src/data/testsystem.db`：`test_runs` / `test_items` 中 `run_c2d97d1276d1453d9d8200b869e89845`（自由截距调反脉冲）、`run_8976a3109a264c11aff1930e1258e379`（残差预估合格但返程回差超 0.02）、`run_edd4f938...` / `run_4162190...`（Z motor alarm） |
| FTDI `timeout` 丢字节、截帧吞包、CRC XMODEM、重连不重发 | 提交 `36bd9ae`、`d986957`、`8b018cf`；`tests/test_serial_read_timing.py`、`tests/test_carvera_comm_hardening.py`、`tests/test_serial_reconnect.py`；`docs/PROJECT_GUIDE.md:1040-1087` |
| `play` 静默成功、HALT 丢弃、ATC `Done ATC` 与尾错、回读滞后 | 提交 `c704716`、`ea0911b`、`f96b418`；`tests/test_carvera_firmware_compat.py`、`tests/test_carvera_comm_hardening.py`、`tests/test_a1s_calibration_flow_update.py`；`docs/PROJECT_GUIDE.md:1068-1105` |
| 软限位 H=10、加工 Y 区保护、H=21~24 重启回零、M495/Anchor1/config-default | `src/testsystem/protocols.py:1547-1555,4285-4316`；`data/update_a1s_calibration_flow.py:19-42`；`data/update_a1s_atc_flow.py`（Y 区保护）；`docs/MANUAL_INTERACTION.md`；`docs/CHANGELOG.md:61` |
| TF 卡 FAT32/写保护/0xB5/上传 0xB0/MD5 重索/`0xB4` 未落盘/OTA | `docs/A1S_TFCARD_UPGRADE.md`；`tests/test_tfcard_check.py`、`tests/test_upload_md5_handshake.py`、`tests/test_carvera_firmware_compat.py`；提交 `ec45914`、`f60c60b` |
| WiFi 10s 空闲/机器名/SoftAP 自身不可见/切链路 | `docs/WIFI.md`（含故障排查表）；`tests/test_carvera_comm_hardening.py`；提交 `ec45914` |
| BluFi seq/分片/DH/CFB8/STA_FAIL/Unreachable | `docs/BLUFI.md`；提交 `0440a20`、`f0186a1`；`tests/test_blufi_provision.py` |
| SAD350 帧格式/状态字/单轴稳定/超时重开 DTR | `src/testsystem/sad350.py:296-340,535-602`；`docs/SAD350_GRATING.md`；提交 `d9e3d41` → `b8f1727`；`tests/test_sad350_grating.py`、`tests/test_manual_jog_stability_and_chart_images.py` |
| 探针地址/配对/充电滞环/无线激光与探针弹窗清理 | `src/testsystem/protocols.py:2700-2760,3000-3065`；`data/update_a1s_initial_flow.py:6-33`；提交 `f96b418`、`d986957`；`docs/TEST_ITEM_CLEANUP_AND_ABORT.md` |
| 烧录后端可靠性 | `docs/FIRMWARE_FLASH.md`；提交 `fd920c8`、`349da7f`、`0822870`、`dbddf9e`、`324a4d1`、`52a22cf`、`613f816`、`a9995e9` |
