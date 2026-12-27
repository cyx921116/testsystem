# 固件烧录框架开发说明

## 1. 定位与当前阶段

生产测试经常要求在测试前或测试过程中把指定固件烧录到产品，并记录“哪个 SN 在什么时间烧了什么版本的固件”。本框架为该系统提供统一的固件烧录能力：

- 固件文件统一入仓管理，带版本和 SHA-256 校验和，防止烧错文件；
- 烧录后端与具体烧录器解耦，同一套流程可换串口 ISP、SWD 调试器、外部 CLI 工具或仿真器；
- 烧录结果生成可追溯记录，写入数据库并随报告追溯；
- **烧录通道（profiles）**：一条通道 = 名字 + 后端 + 器件/工具参数（不含串口——串口在烧录台每行或流程烧录动作里按当次连接的板子选择），多工位并行烧录时每个工位一条通道；
- **烧录台**：独立页面，按通道批量提交、并行执行、逐任务进度，供“摆好板子就点烧录”的手动场景。

当前已接入主系统：流程脚本通过 `flash` 动作烧录已登记固件（可按通道名选择烧录器），烧录器连接由执行器按通道配置管理，结果写入 `flash_records` 表并随运行和报告追溯；前端提供固件管理页（固件仓 + 烧录通道）、烧录台页和烧录动作字段。J-Link 后端的安全解锁和量产校验仍是 TODO，量产前必须按芯片封装。

> 注意：A1S 机器**自身**的在线升级（聚合包上传到 `/sd/firmware.bin` + `upgrade` 命令，走机器控制台协议）不属于本烧录框架，由 Carvera 驱动的 `firmware_upgrade` 动作实现；聚合包格式、OTA 状态机与 TF 卡依赖见 [A1S_TFCARD_UPGRADE.md](A1S_TFCARD_UPGRADE.md)。

## 2. 总体结构

```text
烧录请求（固件名称/ID + SN + 选项 + 通道名）
        │
        ▼
flasher.py
├── 固件仓 firmware_dir()/register_firmware()/find_firmware()
│   └── data/firmware/ + firmware.json 清单（版本、SHA-256）
├── validate_flash_request()  规范化请求与默认选项
├── BaseFlasher               统一后端接口（含 resource_keys() 串口互斥声明）
│   ├── SimulatorFlasher            仿真烧录，无硬件验证流程
│   ├── EsptoolFlasher    (flashers/esp.py)        乐鑫 esptool 库
│   ├── PyOCDFlasher      (flashers/pyocd.py)      SWD 调试器（pyOCD）
│   ├── ForgeWriterFlasher (flashers/forge_writer.py) 峰岹 FTMCU ForgeWriter（FU68xx）
│   ├── FlashMagicFlasher (flashers/flashmagic.py) Flash Magic 命令行（NXP LPC 系列）
│   ├── CC2530Flasher     (flashers/cc2530.py)    TI SmartRF Flash Programmer（CC Debugger）
│   ├── JLinkFlasher               J-Link 烧录骨架（待按芯片封装）
│   └── ExternalToolFlasher        调用外部 CLI 烧录工具
├── 通道 resolve_flasher_profile()/normalize_flasher_profiles()
│   └── settings 表 flasher_profiles 键：{"default": 名, "profiles": [...]}
├── build_flash_record()/insert_flash_record()  可追溯烧录记录
└── create_flasher()/flasher_catalog()  工厂与目录

flash_jobs.py  FlashJobManager：烧录台批量任务（并行上限、排队、取消、启动恢复）
        └── flash_jobs 表（任务本体） + flash_records 表（完成留痕，与流程烧录共用）
```

## 3. 固件仓

固件仓位于数据目录下的 `firmware/`（`flasher.firmware_dir()`；源码运行默认是当前目录的 `data/firmware`，发布包在程序目录上一级、与 `testsystem` 文件夹并列的 `data\firmware`；数据目录可以用配置文件 `paths.data_dir`、环境变量 `TESTSYSTEM_DATA_DIR` 或命令行 `--data-dir` 改到别处，见 `config.py`），与 SQLite 数据库共用同一个数据目录。两个部分：

- 固件文件本体：新登记的固件按内容寻址存进 `firmware/blobs/<sha256><原扩展名>`（保留扩展名供烧录后端判断格式，同内容同扩展名只存一份）；版本化之前登记的老文件仍在固件仓根目录按原文件名放；
- `firmware.json` 清单：JSON 数组，**同名固件的每个版本一条记录**（`active: true` 是当前版本，同名恰有一条）。

清单条目字段：

| 字段 | 含义 |
| --- | --- |
| `id` | `fw_` 前缀随机 ID，供 API 按 ID 精确引用某一个版本（烧录任务提交即钉住它） |
| `name` | 文件名，同一固件名的多条记录构成版本历史 |
| `version` | 固件版本，如 `1.2.0` |
| `active` | 是否当前版本（流程和烧录台里没钉版本的引用烧它）；老条目读取时自动补齐 |
| `stored_name` | 仓里的实际文件名（内容寻址 blob）；老条目沿用原文件名 |
| `product_model` | 适用产品型号，可选（只是标签，不参与固件身份——同名文件在多个产品下仍按「名称+版本」唯一） |
| `component` | 所属**部件**（如主板 / 激光 / 探针），可选；受「部件管理」名单约束（见下），Hub 下发的固件部件不在名单里时按通用（无部件）收 |
| `start_address` / `end_address` | 芯片内的起止地址，可选（部分后端 / 追溯用） |
| `description` | 说明，可选 |
| `size` / `sha256` | 文件大小与 SHA-256 校验和 |
| `registered_at` | 登记时间（UTC） |

管理函数：

- `register_firmware(source, version, product_model="", description="", component="", set_active=True)`：复制文件入仓、计算校验和、写入清单。固件以文件名为身份做版本管理：**同名但内容不同 = 新增一个版本条目**（旧版本条目与文件原样保留），同名同内容 = 只更新那条登记的元信息不另增历史。**版本号唯一**：同名固件的同一版本号只能对应一份内容——版本号已被另一份内容占用时拒绝登记（改标签也不能占用别人的版本号），防止 `名称@版本` 引用随时间悄悄指向不同内容；确要替换内容先删除该版本再登记。`set_active=True`（默认）把这条登记设为该固件名的当前版本，`False` 只入库不动当前指针。文件名为 `firmware.json`（不区分大小写）的固件会被拒绝，防止覆盖清单；清单写入采用临时文件 + 原子替换，并发登记由进程内互斥锁保护。
- `find_firmware(name_or_id)`：按名称（当前版本）、ID（精确版本）或 `名称@版本`（钉住版本）查找（解析优先级：精确文件名 > ID > 名称@版本，文件名含 @ 不受影响），并校验文件存在且 SHA-256 与登记一致，防止文件被替换后烧入错误固件。
- `activate_firmware(entry_id)`：把一个历史版本设回当前版本（回滚）。
- `delete_firmware(name_or_id)`：按 ID 或 `名称@版本` 删单个版本，按裸文件名删该固件名的全部版本；删掉当前版本且还剩其他版本时，当前版本自动移到剩余最新的一版。`DELETE /api/firmware/{name}` 会先检查启用中的流程：钉住被删版本的引用、按名引用当前版本/整固件的 flash 动作都会拒绝删除并列出流程名；排队/执行中的烧录任务占用的版本也删不得；历史烧录记录存的是名称/版本/校验和快照，删除不影响追溯。
- `load_firmware_index()` / `save_firmware_index()` / `validate_firmware()`：清单读写与单条校验（老清单缺 `stored_name`/`active` 字段时读取自动补齐内存视图，下次写盘落定）。

### 3.1 固件部件管理（`firmware_components`）

部件是给固件打的**用途标签**（主板 / 激光 / 探针 / 屏幕……），方便在固件很多时筛选与核对烧错没。2026-12-22 起部件名单可以在终端上自行增删管理：

- **名单存设置键 `firmware_components`**（种子值 `flasher.DEFAULT_FIRMWARE_COMPONENTS`），固件烧录页固件仓卡片里的「**部件管理**」维护：增、改名、删。「通用」是保留展示口径（未指定部件的固件都归它），不能作为部件名占用。
- 接口 `GET/POST/PUT/DELETE /api/firmware/components`：GET 返回名单与各部件的引用数；PUT 改名时**引用该部件的固件版本条目一并跟随**（`rename_component_entries()`）；DELETE 时仍有固件版本登记在该部件下会 409（先改这些固件的部件或删固件）。
- **登记/筛选**：登记固件时选部件，固件清单可按部件筛选；烧录台槽位旁显示所选固件的部件。
- **与 Hub 的关系**：Hub 控制台上传固件时部件**自由填写**（服务端不设白名单）；终端同步到该固件时按本机 `firmware_components` 名单过滤，**名单外的部件按通用（无部件）收**——各终端可以用自己的部件口径。

## 4. 烧录请求与选项

## 4. 烧录请求与选项

一次烧录调用传入 dict：

```python
{
    "firmware": "app_v1.2.0.bin",   # 固件名称或 ID，必须已登记
    "sn": "SN-DEMO-0001",           # 可选，写入烧录记录
    "target": "",                   # 可选，目标槽位/地址描述
    "options": {                     # 可选，与默认值合并
        "erase": True,               # 烧录前擦除
        "verify": True,              # 烧录后校验
        "reset": True,               # 烧录后复位运行
        "timeout_ms": 60000          # 可选，烧录总超时；填写时优先于烧录后端配置的 timeout_ms
    },
    "variables": {}                  # 传给命令模板的额外变量
}
```

`validate_flash_request()` 负责规范化：固件必须已登记，选项与 `default_flash_options()` 合并，超时必须是正数；未填写 `timeout_ms` 时由烧录后端配置决定（外部工具后端默认 120 s，LPC / ESP32 按固件大小自动估算）。**超时统一解析规则**（`resolve_flash_timeout_ms()`）：请求级 `options.timeout_ms` > 通道/烧录台行配置的 `timeout_ms` > 后端默认/自动估算；**显式填写并保存的值原样生效，不做静默钳制或改写**（保存什么就用什么），详情里带 `timeout_ms` 与 `timeout_source`（`request`/`config`/`auto`）。

测试项 `timeout_ms` 仍是上限（编译器允许 1 ~ 3600000 ms，即最多 1 小时）：流程烧录动作没填 `options.timeout_ms` 时，后端按通道配置/固件大小自动决定总超时，执行器只把测试项剩余时限作为最外层硬上限；动作填了 `timeout_ms` 时取“动作超时”与“测试项剩余时限”的较小者。烧录模板新建的测试项默认时限 30 分钟（LPC 应用固件实测 6~8 分钟）。

在测试流程脚本中，一次烧录就是一个 `flash` 动作（v1 步骤与 v2 测试节点均可使用）：

```json
{"type": "flash", "firmware": "app_v1.2.0.bin", "flasher": "工位1-STM32串口", "save_as": "flash_result",
 "options": {"erase": true, "verify": true, "reset": true, "timeout_ms": 60000}}
```

`firmware` 支持 `${变量}` 在运行时解析，前端编辑器会列出固件仓中已登记的固件供选择；`flasher` 可选，填烧录通道名（在固件烧录页维护），不填走默认通道；`save_as` 保存烧录结果，后续动作可用 `${flash_result.ok}` 判定烧录是否成功、用 `${flash_result.firmware.version}` 等路径断言版本；`target`、`variables` 会透传烧录后端（如外部工具命令模板）。

### 4.1 烧录质量保证（按需擦除下的正确性模型）

「不整片擦会不会烧错、烧错了怎么办」的正确性模型——**擦除完整性不是靠整片擦保证的，是靠三层门禁保证的**：

1. **写入区域必擦（机制保证）**：ESP 的写入命令（`flash_defl_begin`/`flash_begin`）本身按扇区擦掉镜像覆盖的区域（esptool CLI 同款行为）；fm.exe 的 Program 任务也是对写入区域先擦后写、每行数据带 ISP 协议校验和与芯片 ACK。整片擦唯一多做的事是清掉**镜像没覆盖的区域**，而那些区域不参与本次启动判定。
2. **写入内容必验（端到端回读，默认开）**：ESP 是 stub 片上 MD5 回读（读的是芯片 Flash 实际内容，不是主机缓存），LPC 是 fm.exe `--verify` 整文件回读比对（`RESULT: File verified`）——写错一个字节都会判 FAIL。烧录台提交的任务永远带校验（选项固定默认全开）；只有流程作者显式写 `options.verify=false` 才会关（结果如实标「未校验」，`details.verified=false`，写入协议本身的行校验和仍在）。
3. **启动区健康门禁（设备级校验，默认开）**：文件校验通过只证明"写的内容对"，抓不住「0x0 启动区是空的/坏的，板子起不来」。LPC 后端 `verify_device`（默认开）读回 0x0 向量表（全 FF/00、复位向量非 Thumb、SP 不在 SRAM 都判 FAIL）；ESP 后端 `verify_boot`（默认开）读回 0x0 的 32 字节镜像头，magic ≠ 0xE9（bootloader 缺失/损坏/空片）判 FAIL。两道门禁与烧录选项 `verify` 开关**独立**——快速模式下也在，各自可在通道里关闭。

**万一烧录出错了怎么办**：判 FAIL → 重烧。重烧是幂等的（目标区域重新擦+写+校验），**不需要整片擦**——断电/断链留下的半写状态，重烧时被覆盖的区域会重新擦净，MD5/回读校验通过即恢复；`flash_records` 里失败记录可按 SN 追溯，烧录台「详情」可看失败阶段与工具日志。full_erase 真正需要的场景只有：换分区布局、要清掉镜像外残留数据（如重置 NVS）、出货前彻底清片——这些走通道里的「整片擦除」开关，而不是默认流程。

## 5. 烧录后端

### 5.1 统一接口 `BaseFlasher`

| 方法 | 作用 |
| --- | --- |
| `probe()` | 检查驱动/配置是否可用，返回 `{"ok": bool, "message": str}` |
| `flash(request, on_progress=None)` | 执行烧录，返回结果 dict |
| `resource_keys()` | 烧录时要独占的资源标识（`serial:COM7` 等）；执行器与烧录台经 `comm_resources.RESOURCES` 据此与生产测试/手动控制/老化通道互斥 |
| `close()` | 释放资源 |

`flash()` 统一返回：

| 字段 | 含义 |
| --- | --- |
| `ok` | 是否成功（失败时抛 `FlashError`） |
| `backend` | 后端名 |
| `firmware` | 固件清单条目（含路径） |
| `duration_ms` / `finished_at` | 耗时与完成时间 |
| `message` / `details` | 人类可读结果与结构化明细 |

`on_progress(percent, message)` 回调：流程烧录写入测试项消息、烧录台写入任务进度列，前端轮询可见。

**失败消息约定（所有后端一致）**：`FlashError` 的 message 只放**一行摘要**——`summarize_tool_error()`
(flasher.py) 负责跳过厂商工具的横幅/驱动版本清单/traceback/栈帧/URL，优先取 error/fatal/失败 这样的行，
截断到 200 字符；完整原始输出放 `FlashError.details`（`log_tail` / `returncode`）里，烧录台存进任务
details，页面「详情」弹窗展开。烧录台的失败收尾还有一层兜底：任何消息带换行的，都会再压成一行并把
原始尾部存进 details——历史表格只显示两行摘要，不会被厂商工具的整段输出撑爆。

### 5.2 `SimulatorFlasher`

仿真烧录器，不访问硬件。按“连接烧录器 → 擦除 → 写入 → 校验 → 复位”分阶段推进，阶段间隔由 `step_delay_ms` 控制；`fail_at_stage` 可指定在某个阶段注入失败，用于验证失败流程和重试逻辑。默认选项中的 `erase/verify/reset=false` 会跳过对应阶段。

### 5.3 `EsptoolFlasher`（ESP32-S3 等乐鑫芯片）

esptool 4.x 库封装（锁 4.x，5.x 改了库 API）：`detect_chip` 自动识别芯片 → ROM 同步 → 高速 stub 下载（deflate 压缩写入，4MB 镜像约几十秒）→ 片上 MD5 回读校验 → `hard_reset` 复位。固件用**单文件整包**：ESP-IDF 构建后 `idf.py merge-bin`（或 esptool `merge_bin`）把 bootloader/分区表/应用合成一个镜像，烧到通道配置的基地址。配置：

| 配置 | 含义 |
| --- | --- |
| `port` / `baudrate` | 串口与波特率（默认 921600） |
| `base_address` | 烧录基地址：整包烧 `0x0`；只烧应用镜像（不带 bootloader）填 `0x10000` |
| `connect_mode` | `default_reset`（DTR/RTS 自动复位进下载模式）或 `no_reset`（手动进 boot） |
| `no_stub` | 不走 stub 的慢速兼容模式 |
| `erase_guard` | 检测到 Flash 加密/安全启动时拒绝擦除（默认开），防止把量产加密芯片刷成砖 |
| `full_erase` | 整片擦除，默认关。**默认按需擦**：写入命令（`flash_defl_begin`/`flash_begin`）本身按扇区擦掉镜像覆盖的区域（esptool CLI 同款行为），省掉大容量芯片整片擦的 1~2 分钟（16MB 整片擦是几十秒的高电流窗口，实测还会把 USB-Serial/JTAG 拉掉线）；镜像已覆盖整片时即使勾选也不再单独整片擦（写入本来就擦到全部扇区）。只有要清空整片（比如换分区布局）时才勾选 |
| `verify_boot` | 启动镜像健康门禁（默认开）：烧完读回 0x0 的 32 字节镜像头，magic ≠ `0xE9`（bootloader 缺失/损坏/空片——只烧应用镜像时最典型）判失败，拦截「文件校验通过但板子起不来」的假成功。Secure Download Mode 或读回失败时降级跳过并标注；特殊固件布局可在通道里关闭。与烧录选项 `verify` 独立 |
| `retries` | 连接重试次数，默认 1（上限 5）：首次同步失败（芯片忙/没进 boot）时自动复位再试 |
| `timeout_ms` | 连接+擦除+写入+校验+复位总超时；**留空自动按固件大小估算**：stub 模式 `max(3 分钟, 2 分钟 + 1 秒/32KB)`（16MB 整包实测约 2.5 分钟，自动约 10.5 分钟）；`no_stub` 慢速模式 `max(5 分钟, 3 分钟 + 1 秒/8KB)`；显式填写的值原样生效 |

烧录过程在阶段边界和每个写入块前检查总超时，到点抛出「esptool 烧录超时」；单块读/写超时仍保持 60 秒余量。

镜像头里的 flash 模式/频率/容量参数在 merge 时已定好，烧录侧不再改动——merge-bin 时请按产线硬件设置正确的 `--flash_mode/--flash_freq/--flash_size`。

### 5.4 `PyOCDFlasher`（SWD 调试器，覆盖 STM32 / LPC1768 等）

pyOCD 通用后端：CMSIS-DAP（DAPLink）、ST-Link、J-Link 等探针均可。器件支持分两层：pyOCD 内置少量常见型号（STM32F1/F4/F7/H7、LPC1768 等，无需 CMSIS Pack），其余型号靠厂商 CMSIS DFP——**`vendor/cmsis_pack/` 随包分发了 STM32G4 器件包**（`Keil.STM32G4xx_DFP.2.2.0.pack`，覆盖 STM32G431VBTx 等全系，Windows 发布包携带），通道 `pack` 还可填别的 .pack 文件或放 .pack 的目录；器件解析不联网、不依赖 pyOCD 的在线器件索引。`target` 填厂商器件名即可（大小写不敏感，如 `STM32G431VBTx`；**别填 `STM32` 这种系列名**）。认不出时先给出名称相近的可用器件再报错，不碰硬件。流程：选探针 → `FileProgrammer` 擦除+编程（按需擦除，`chip_erase=auto` 自动选最快）→ 回读校验 → 复位。配置：

| 配置 | 含义 |
| --- | --- |
| `target` | 器件名（必填），如 `STM32G431VBTx`、`stm32f103rc`、`lpc1768`（大小写不敏感） |
| `probe_serial` | 探针序列号（多个探针时选一个） |
| `frequency` | SWD 频率 Hz（默认 4000000） |
| `base_address` | `.bin` 固件的烧录基地址（默认 Flash 起始）；`.hex/.elf` 按文件内地址烧录，不支持该参数 |
| `pack` | CMSIS Pack 路径（可选）：.pack 文件或放 .pack 的目录；留空自动用 `vendor/cmsis_pack/` 随包器件包 |
| `chip_erase` | `auto` / `sector` / `chip` |
| `connect_mode` | 探针连接方式：`halt`（默认，直接 halt）或 `under_reset`（连接期间持续复位，适合跑飞/低功耗的板子） |
| `smart_flash` | pyOCD smart Flash 自动决策（默认开）：让 pyOCD 自行决定是否擦/编程某扇区；关闭则严格按请求整段写入 |
| `timeout_ms` | 连接+擦除+编程+回读校验+复位总超时，默认 180000；显式填写时原样生效 |

注意：pyOCD 的编程器写完**不做回读校验**（其 FlashLoader 校验仍是 TODO），本后端在 `verify=True` 时自己按 1KB 块 `read_memory_block8` 回读比对——`.bin` 从基地址起整段，**`.hex/.elf` 按文件里各数据段的地址逐一比对**（跳过落在目标映射之外的数据段，口径与 pyOCD FileProgrammer 一致；`details.verified_bytes` 记实际校验字节数），`.hex/.elf` 不再标「未校验」。运行期报错（如 `Target not detected`）在一行摘要后补现场处置提示（查供电/SWD 接线/调低频率/探针驱动）。多个 SWD 后端/流程同时用一台探针时经 `pyocd:<serial>` 资源标识互斥。

### 5.5 `FlashMagicFlasher`（NXP LPC 系列，LPC1768 等——真机验证）

封装 Flash Magic（Embedded Systems Academy）命令行 fm.exe 烧录 NXP LPC 系列：
`fm.exe --device LPC1768 --serialport COM3 --baudrate 57600 --hardwareispentry --eraseneeded="<hex>" --program="<hex>" --verify="<hex>" --read="0x0,0x3FF,<tmp>"`——擦固件覆盖的扇区 → 烧录 → 校验 → 读回向量表（设备级校验）一条命令完成（通道勾「整片擦除」时把 `--eraseneeded` 换成 `--erasedevice`；多个任务共用同一次进 ISP/autobaud 的会话，读回不再单独跑一轮工具）。

配置：

| 配置 | 含义 |
| --- | --- |
| `tool_path` | fm.exe 路径；**留空 = 程序自带的 vendor/flash_magic/fm.exe**（Windows 发布包携带） |
| `serialport` | 烧录串口——固件烧录页是**本机串口下拉**（自动枚举，插拔后可点「刷新串口列表」） |
| `baudrate` | **57600**——LPC1768 实测只在 57600 下 autobaud 可靠（115200/9600/38400 均失败） |
| `device` | 器件名（--device 参数），默认 LPC1768 |
| `full_erase` | 整片擦除（`--erasedevice`），默认关。**默认只擦固件覆盖的扇区**：烧应用保留引导程序、烧引导程序保留应用，两者可以分别选、分别烧 |
| `verify_device` | 设备级校验（读回 0x0 向量表），默认开；读回任务内联在主命令里，主命令没产出读回内容时自动回退单独读一轮 |
| `app_base_address` | 应用固件的链接基址，默认 `0x4000`（LPC1768：前 16KB 给 bootloader）；只用于判断固件角色与消息文案 |
| `flash_size_kb` | 芯片 Flash 容量 KB，默认 512（整片擦除与进度换算用） |
| `retries` | autobaud/进 ISP 失败时的重试次数，默认 2 |
| `timeout_ms` | 整片擦除+烧录+校验总超时；**留空自动按固件大小估算**：`max(5 分钟, 4 分钟 + 2 秒/KB)`（~500KB 应用固件实测 6~8 分钟，自动约 18 分钟；引导程序小固件走 5 分钟下限）；显式填写的值原样生效，不做钳制 |
| `extra_args` | 追加的命令行参数（可选） |

**为什么用 Flash Magic 而不是自研串口 ISP**：LPC 的 autobaud/握手/uuencode 校验和细节非常挑剔（自研实现在真机写入阶段无法通过校验），Flash Magic 打磨二十多年，是 NXP LPC 系列烧录的事实标准。本系统曾在真机联调中修出自研实现的同步三状态兼容与 Intel HEX 解析，最终仍决定切换到官方工具直调。

真机验证：Carvera 主板（LPC1768）COM3@57600 经 `--hardwareispentry --erasedevice --program --verify` 烧录 bench_serfix_0x0.hex（64KB）成功。

**引导程序与应用程序的区分（自动，不靠人工判断）**：后端解析 Intel HEX 的地址范围，按 `app_base_address` 归类——
从 `0x0` 开始且不超过应用基址（LPC1768 是 `0x4000`）的是**引导程序**；从应用基址或更高开始的是**应用程序**；
从 `0x0` 开始且跨过应用基址的是**整片镜像**（自带引导程序区）；`.bin` 没有地址信息按未知处理（等同于应用）。
固件登记时地址范围写进清单（`start_address`/`end_address`，老条目在列表时自动补算），
固件烧录页的「类型 / 地址」列与烧录台的任务行都会直接显示，不需要用户自己猜哪个文件是 bootloader。

**通道只配一次，烧录时选固件即可**：通道里只填波特率/器件名等参数（串口在烧录台每行或流程动作的「串口」字段按当次连接选择），不再配置“哪个是引导程序”。
烧录台/流程任务选**引导程序固件**就只烧引导程序、选**应用固件**就只烧应用——后端按 Intel HEX 地址自动识别角色，
消息里写明「引导程序 · 按扇区擦除」或「应用程序 · 按扇区擦除」。
**默认按固件覆盖的扇区擦（`--eraseneeded`）**：烧应用不会擦掉前 16KB 的引导程序，烧引导程序也不会擦掉应用，
两半可以分开烧、任意顺序补烧。只有通道里勾了「整片擦除」才会 `--erasedevice` 清空整片（之后要按顺序把两半都烧回去）。
`details.erase_note` 会记录“请求里的 erase 被忽略”的说明；流程 `flash` 动作的 `options.erase` 对 LPC 后端不再生效。

**A1S 主板（v0.0.12.0.0.8）实机配方**：`A1S_bootloader.hex`（实测地址 `0x0–0x2070`，识别为引导程序）和
`lpc1768.hex`（`0x4000–0x6D3DC`，识别为应用）各登记一次；通道（LPC1768、COM3、57600）配一次；
烧录台选 `A1S_bootloader.hex` 提交就是烧引导程序，选 `lpc1768.hex` 提交就是烧应用——互不清除，新板先烧引导再烧应用即可。
（`Mainboard-flash.bin`/`firmware-v0.0.12.0.0.8.bin` 是主控外置 Flash/整机升级包，不走 LPC 的 ISP，别选错。）

**实时进度（按完成块数，不按地址比例）**：fm.exe 的输出是逐行实时的，后端按 `Erasing device/sector`、`Programming 0x…`、`Verifying 0x…` 统计**已完成的 512 字节块数 / 固件总块数**换算百分比（擦除 12–28% → 烧录 30–85% → 校验 85–95%）。不能按地址比例算——真机实测 fm.exe 会从高地址往低地址烧应用，地址比例会一开始就冲到 90% 然后不动；块数统计与输出顺序无关。擦除阶段没有细分输出时按心跳每 2 秒更新“已 N 秒”。烧录台卡片实时显示「烧录中 · 已 X分Y秒」，历史与详情显示总耗时。

**成功是怎么校验的（两级）**：① **文件级**：fm.exe 退出码为 0 且输出包含 `RESULT: File verified`（工具回读芯片内容与文件逐字节比对，只覆盖文件地址范围）；流程/烧录台把烧录选项 `verify` 关掉时命令行里没有回读任务（57600 波特率下整文件回读约占流程一半时间），成功判定改看返回码与 ERROR 行，结果如实标记未校验；② **设备级**（通道参数 `verify_device`，默认开）：读回 `0x0–0x3FF`，检查 Cortex-M 向量表——`0x0` 全 `FF`/全 `00`（引导程序缺失或空片）、复位向量不是 Thumb 地址、复位向量超出 Flash、初始 SP 不在 LPC SRAM 范围，都会判**失败**并提示“文件已写入并校验，但设备校验未通过”。这正是「显示成功但板子不启动」的拦截点：只烧应用而 0x0 没有引导程序时，文件校验会通过，但设备校验会失败。读回任务拼在主命令末尾（同一次 ISP 会话内完成，不额外重新进 ISP/autobaud）；主命令没产出读回内容时（读回任务失败或 fm.exe 版本不支持组合）自动回退单独读一轮，`details.device_verify` 记录 `inline`/`separate`。注意 LPC 的 ISP 读命令区间太小（如 8 字节）会报传输错误，所以按 1KB 读。

**串口预检**：烧录前先在系统里查该串口是否枚举得到，不在位直接报“串口 COM3 不存在（当前可用：…）——检查 USB 线缆、板子电源与串口驱动”，不会白跑一次 fm.exe；若端口在位但 fm.exe 仍报 `Failed to open`（被 Flash Magic 图形界面/串口助手/本系统另一实例占着），错误信息会补一句“多半被其他程序占用，先关掉再试”。手动进 ISP 的板子注意：预检只枚举、不打开串口（打开会拉 DTR/RTS 把板子复位）。

### 5.6 `JLinkFlasher`

J-Link 烧录骨架，流程为：连接（参数读烧录后端配置——固件烧录页保存的烧录器参数，不是通讯配置：`dll_path`、`interface`、`chip_name`、`speed_khz`、`timeout_ms`（默认 120000，阶段间检查总超时））→ 擦除 → `flash_file()` 下载（使用 SEGGER J-Link 自带设备算法，`base_address` 可配，默认 `0x0`）→ 复位。已明确的 TODO：

- 安全解锁（RDP/TrustZone 回退）按芯片封装；
- 量产校验（CRC 或回读比对）按芯片封装，当前 `verify=True` 时只记录 `verify_note` 说明未校验，**不会**静默声称已校验；烧录结果的 `message` 会带“未校验”标注，`details.verified` 为 `false`，流程可据此断言。

需要 `uv sync --extra hardware` 安装 `pylink-square`，并安装 SEGGER J-Link Software。尚未在真实硬件上验证。

### 5.7 `ExternalToolFlasher`（外部 CLI 工具，含 CC2530 / CC Debugger 配方）

通过命令模板调用外部烧录工具（如 STM32CubeProgrammer CLI、openocd、TI SmartRF Flash Programmer），适合框架阶段就有真实工具可用的产线。配置：

| 配置 | 含义 |
| --- | --- |
| `command` | 命令模板，支持 `${firmware}`、`${sn}`、`${target}` 和 `variables` 变量 |
| `timeout_ms` | 超时，默认 120000 |
| `success_text` | 返回码为 0 且输出包含该文本才判定成功；留空则只看返回码 |

工具返回码非 0 或超时抛出 `FlashError`，错误信息带输出尾部，便于排查。Windows 下按非 POSIX 规则拆分命令以兼容反斜杠路径。

**CC2530（CC Debugger）配方**：CC2530 已内置专用后端 `cc2530`（推荐，见 5.10，工具随发布包分发、无需安装）。
下面是 `external_tool` 的通用配方，适合使用其它版本 TI 工具或需要特殊参数的场景：

- **SmartRF Flash Programmer v1**（CC2530 社区最常用，`srfprog.exe`）：
  `"<SFP1 安装目录>\srfprog.exe" -c CC2530 -o flash -f ${firmware} -v`
  （参数以所装版本的 `srfprog --help` / SWRU069 第 5 章为准；`-v` 打开校验）
- **SmartRF Flash Programmer 2**（`flashprogrammer.exe`，主要面向 CC13xx/CC26xx，部分版本也能烧 CC2530）：
  `"<FP2 安装目录>\flashprogrammer.exe" --d "CC2530" -f ${firmware} -er -p -v`
  （以 `flashprogrammer --help` 输出为准）
- **cc-tool**（开源，Linux 产线常用）：`cc-tool -c ${firmware} -e -v -p`

`${firmware}` 会被替换成固件仓里的 .hex/.bin 绝对路径；烧录器（CC Debugger）本身是 USB 独占设备，多个通道同时用一台时建议各工位配各自的调试器。

**STM32 经 SWD 用 ST-Link 的配方**（不想装 pyOCD 时）：
`STM32_Programmer_CLI -c port=SWD mode=UR -w ${firmware} 0x08000000 -v -rst`

**Carvera 主板（LPC1768）的配方**（真机验证过）：烧录台建 **flashmagic** 通道（COM3、57600、device=LPC1768），后端自动调用程序自带的 fm.exe——`--hardwareispentry --erasedevice --program --verify` 擦整片 → 烧录 → 校验一条命令完成；也可用 external_tool 通道手工指定同样的命令行（`${firmware}` 替换固件路径）。
要点：LPC1768 只在 57600 下 autobaud 可靠（115200/9600/38400 实测失败）；`--hardwareispentry` 用 DTR/RTS 把芯片复位进 ISP（接线需支持）；`--erasedevice` 整片擦除。


### 5.8 `ForgeWriterFlasher`（峰岹 FTMCU，FU68xx 系列，FU6861L 等）

**自动更新检查会拖慢启动**：工具每次启动都会访问 `developer.fortiortech.com` 检查版本，网络不通时卡几十秒到两分半（日志 `updater_log.txt` 可见），表现为“擦除中”长时间不动。本系统每次烧录前会把 `HKCU\Software\FortiorTech\FTMcuForgeWriter\Updater\AutoCheck` 幂等写成 0，生产烧录不再联网升级。

**通讯中断实时处理**：烧录期间有三层监看——① 工具的 Windows 弹窗（`Identify Chip`、`Read Chip ID Error` 等）自动抓文字并点“确定”；② 工具的 `log/ErrInfo.log` 与 `Result.log`，一出现 exception/失败/通讯断开等新内容就立即 `taskkill` 工具；③ 用 `CM_Get_Device_ID_List` 每秒枚举峰岹烧录器 USB 设备（`usb_vid`，默认 `VID_1B3F`），适配器被拔掉/掉线立刻 taskkill；另外 `tool_stall_s`（默认 60 秒，0=关）内没有任何日志/弹窗活动也判通讯中断。任务马上判失败并带上日志原文——不用等总超时。工具返回成功但日志有报错时也按失败处理。开始烧录前如果枚举不到适配器会直接失败（不会白跑一次工具）。

封装峰岹官方烧录工具 `FTMcuForgeWriter.exe` 的静默命令行模式（操作说明 V1.7 §4.1）：`-q` 不出界面、`-auto` 自动执行、`-exit` 结束自动退出，`-act0/1/2` 对应界面上的 Erase/Program/Verify。硬件是「MCU USB Debug Adapter」USB 仿真器（FICEK/FICED/VDD/GND 四线接目标板，VDD 接目标板 VDD5——注意仿真器 VDD 输出 4.5~5.5V，**不能接 MCU 的 VCC**，否则烧毁仿真器）。

配置：

| 配置 | 含义 |
| --- | --- |
| `tool_path` | **一般不用配置**：留空即自动加载程序自带的工具（Windows 发布包在程序目录 `vendor/forge_writer/`，源码运行在仓库 `vendor/forge_writer/`），通道表单里没有这个输入框；确要指定别的路径时，在通道的「完整 JSON 参数」里写 `{"tool_path": "..."}`，自带工具升级时整目录替换 |
| `chip_index` | `-F` 型号索引：对照工具界面 Chip Type 下拉顺序（文档：F0=FU68XX、F1=FU6812、F2=FU6813，依次类推）；本台架 FU6861L 实测用 `7` |
| `usb_check` | 烧录前预检烧录器 USB 设备在位（VID/PID 匹配，默认开）：不在位直接报错，不白跑一次工具调用 |
| `timeout_ms` | **擦除+烧录+校验三次工具调用共用总预算**，默认 120000（不是单次调用）；显式填写的值原样生效 |
| `extra_args` | 追加的命令行参数（可选） |

按流程动作选项组合调用：`erase=true` 先跑 `-act0`（擦除），然后 `-act1` 烧录固件（`-open"<bin>"`），`verify=true` 再跑 `-act2` 校验（同一 bin）。`FTMcuForgeWriter_AU.exe` 只是管理员权限的授权启动器，命令行烧录不用它。

**返回值表**（这是必须做专用后端的原因——成功码是 `0xFF0000` 而不是 0）：成功 `0xFF0000`；`0xFF0001` 参数不正确、`0xFF0002` 文件不存在、`0xFF0003` BIN 大小与芯片不匹配、`0xFF0004` act 参数不正确、`0xFF0005` 检测不到烧录器、`0xFF0006~A` 执行第 1~5 步失败、`0xFF0064` 手动退出；`0x0000~0xFFFF` 是 ReadCrc 操作的 CRC 返回值。失败时工具目录下新鲜的 `Result.log` 尾部会附进错误消息。

注意：

- BIN 文件大小必须与芯片匹配（FU68xx/FU6812 为 16KB、FU6813 为 32KB，按实际容量），不符时报 0xFF0003——固件入仓前按芯片规格补齐；
- 工具没有多设备选择参数，一台电脑同时只跑一个烧录器（资源标识 `forge_writer:local` 互斥）；多工位并行请每台电脑各接各的；
- `ReadCrc`（读芯片 CRC）暂未接入，需要时可用 `extra_args` 传 `-ReadCrc` 或扩展本后端。

### 5.9 工厂与目录

- `create_flasher(name, config)`：按名称创建后端，未知名称抛 `FlashError`；
- `flasher_catalog()`：列出后端名称、说明和驱动可用状态（`pylink` 未安装时 `jlink` 标记为不可用，`esptool`/`pyocd` 未安装时同理），风格与 `protocol_catalog()` 一致；固件烧录页的后端下拉和「测试连接」用的就是它（`GET /api/flashers`、`POST /api/flasher/test`）。

### 5.10 `CC2530Flasher`（TI SmartRF Flash Programmer，CC Debugger）

CC2530 等 TI CC 系列走专用后端 `cc2530`：调用 SmartRF Flash Programmer 自带的
`SmartRFProgConsole.exe`，通过 CC Debugger **自动识别芯片**，不需要选型号、也不需要串口：

```text
SmartRFProgConsole.exe S EPV F="<固件.hex>"
（S=USB 调试器烧 SoC；EPV=擦除+烧录+校验）
```

工具**安装目录原样随 Windows 发布包分发**在 `vendor/cc_tool/smartrf_flash_programmer/`
（含 `bin/SmartRFProgConsole.exe` 与 DLL、原始安装器）。通道 `tool_path` 留空即用自带工具，
也可以填本机安装目录（如 `D:\Program Files (x86)\Texas Instruments\SmartRF Tools\Flash Programmer\bin`）
或 exe 完整路径。

| 配置 | 含义 |
| --- | --- |
| `action` | 烧录动作：auto（默认，按请求的擦除/校验自动选 EPV/EP/PV/P）、EPV、EP、PV、P、V、CE |
| `board_id` | 多块 EB 时填板号（`S(n)`）；留空任选一块 |
| `tool_path` | 可选：安装目录或 `SmartRFProgConsole.exe`；留空用自带 |
| `timeout_ms` | 单次 SmartRF 调用总超时，默认 60000（实际烧录约 1 秒）；显式填写的值原样生效 |
| `extra_args` | 追加命令行参数（可选） |

- 固件必须是 **Intel HEX（`.hex` / `.hem`）**；`.bin` 会报“只支持 Intel HEX”，请先转换再登记；
- 返回码 0 判成功；`Could not locate any EBs` 翻译成“未检测到 CC Debugger”，其余失败带工具输出尾部并写完整日志（`details.log_file`）；
- CC Debugger 是 USB 独占设备：`resource_keys()` 返回 `cc2530:local`，一台电脑同时只跑一个 CC2530 烧录；
- 烧录台/流程的后端下拉选 **CC2530（SmartRF）**；通道不保存串口；烧录台行内可直接选它。
- 原来的 `external_tool + srfprog` 配方仍保留给非 CC2530 的 TI 工具/特殊参数场景。

## 6. 烧录通道（profiles）

一条通道 = 名字 + 后端 + 该后端的连接参数。settings 表 `flasher_profiles` 键存：

```json
{
  "default": "工位1-STM32",
  "profiles": [
    {"name": "工位1-STM32", "backend": "pyocd", "config": {"target": "stm32f103rc", "base_address": "0x08000000"}},
    {"name": "工位2-ESP32", "backend": "esptool", "config": {"base_address": "0x0"}},
    {"name": "A1S主板-LPC1768", "backend": "flashmagic",
     "config": {"baudrate": 57600, "device": "LPC1768"}}
  ]
}
```

- **通道不保存串口**：串口是运行时绑定。烧录台在每行选择串口；流程 `flash` 动作用可选字段 `serialport` 指定本机串口（如 COM5；不能用 `${变量}`，开始测试前就要确定占用哪个串口）。执行器把串口合并进通道配置后创建烧录器，串口类后端的 `resource_keys()` 按**合并后的串口**做互斥与占用预检；
- **参数保存即生效**：通道编辑器里改表单字段或直接改「完整 JSON 参数」都会如实保存（表单没动过的字段保留 JSON 当前值，不会再用表单旧值覆盖）；清空数字字段（如超时）会删除该键、回到后端自动默认。烧录台行内「参数」弹窗保存的值随 `flash_bench_state` 持久化并原样随任务下发，后端不会在运行时改写已保存的超时值；
- 兼容旧配置：通道 config 里若已有 `serialport`/`port` 而动作没写 `serialport`，仍按通道里的串口执行；新通道不再需要（也不再显示）串口字段；
- 流程 `flash` 动作的 `flasher` 字段按名字选通道，不填走 `default` 通道；通道在运行时才解析，编译期只校验字段形态；
- 执行器在同一运行内按“通道名 + 运行时串口”缓存烧录器实例，并行分支各自持有独立实例（互不共用串口句柄）；
- 老库迁移：没有 `flasher_profiles` 键时由旧的全局 `flasher` 键生成名为 `default` 的通道（服务启动时自动补，不需要手工迁移）；旧 `PUT /api/flasher/config` 接口保留并同步默认通道；
- 通道管理在**固件烧录**页（工程配置组）的「烧录通道（烧录方式预设）」卡片里：新增/编辑/删除、设默认、测试连接；表单只维护烧录方式与器件参数（工具路径/波特率/校验开关等），**不配置串口**。测试流程的“固件烧录”动作按通道名引用，并在动作的「串口」字段指定本机串口。
- 烧录台直接烧录不经过命名通道：每行选“烧录方式 + 串口 + 固件”，需要调波特率/器件/工具路径时点该行「参数」；提交时把这一行的完整配置（含串口）随任务下发，任务历史里的“方式”显示为 `烧录台-<后端>-<串口>`，不会新增/改写通道配置。串口互斥按本行实际串口计算。

## 7. 烧录台（手动批量烧录）

烧录台（`/flash` 页面）面向“摆好板子就点烧录”的工位场景：

- 一次提交多行：每行直接选**烧录方式（后端）+ 串口**（峰岹填芯片索引、SWD 填目标器件、J-Link 填器件名）+ 固件 + 可选 SN/槽位；每行右侧「参数」可调本行的波特率/器件名/工具路径/校验开关（参数随行记住，提交时随任务下发），固定布局不用先去配通道；每行还可配**任务级烧录选项**「擦除 / 校验 / 复位 / 超时」（不填全走默认；随任务存 `flash_jobs.options_json`，提交时与默认合并后原样下发，优先级高于通道配置的 `timeout_ms`）；`POST /api/flash-jobs` 的每一行提交 `{backend, config, firmware, sn, target, options?}`，串口在 config 里随任务保存（`flash_jobs.config_json`），批量提交前校验固件已登记、串口没被占、同一批里没有两行挤同一串口；
- 每条任务独立线程执行，并行上限 = 系统设置 `flash_job_parallel`（默认 4，1–16）；同一通道同时只跑一个任务，不同通道（不同串口/探针）并行；
- **一机多工位烧同一种固件**：每行选同一固件（同一固件 ID，内容寻址只读共享）+ 各自的连接参数，即可在同一台电脑上并行烧多块板；把系统设置 `flash_job_parallel` 调到不小于工位数（最多 16）。各后端的并行能力：
  - **LPC（flashmagic）/ ESP32（esptool）**：不同串口即可真正并行（各自 `serial:COMx` 资源键，互不阻塞）；同一串口仍只允许一台。LPC 用多口 USB 转串口/FT4232H 拆出多个 COM，fm.exe 是多进程、各自用独立临时文件；ESP32 原生 USB-Serial/JTAG 在运行/下载模式间会换 COM 号，多块板时后端不会自动猜口（只有一个乐鑫 VID 口才自动跟随），建议每工位用 CH340/CP210x 固定串口或固定 USB 口拓扑。
  - **SWD（pyocd）**：每个探针填唯一 `probe_serial`，资源键 `pyocd:<serial>` 各自互斥，可并行；不填序列号时所有 pyOCD 任务共用 `pyocd:default`，只能串行且可能选错探针。
  - **CC2530（cc2530）/ 峰岹（forge_writer）/ J-Link（jlink）**：资源键分别是 `cc2530:local`、`forge_writer:local`、`jlink:local`，一台电脑同一时刻只跑一个该类任务（重复提交会因资源占用被拒，需等前一个结束）；CC2530 多块 EB 虽可填 `board_id` 但当前仍全局串行。需要并行时给这些后端各配一台电脑（外部工具 external_tool 无资源锁，命令里用不同串口即可并行）；
- 任务状态机 `QUEUED → RUNNING → OK/FAIL/CANCELLED`，进度（百分比 + 阶段消息）节流写库，前端 700ms 轮询；
- **切页 / 刷新不丢工位进度**：每个工位绑定的任务 ID 随工作台状态（服务端 `flash_bench_state.row_job_ids` + 浏览器 localStorage）保存；烧录中切到其他页面再回到烧录台，进度仍显示在原工位卡片上（不会掉到页面底部的「其他进行中任务」）；清除历史或任务太久远时刷新会自动解除失效绑定；
- **取消只对排队中的任务有效**：串口烧录写到一半被打断会把芯片刷成半砖，RUNNING 的任务不支持中断；
- **进度来源按后端能力**：FlashMagic 按已完成 512B 块数、esptool 按块、pyOCD 用官方 progress 回调——都是真实烧录进度；峰岹 ForgeWriter / J-Link / 外部工具本身不报细进度，只有阶段（擦除/烧录/校验）+ 每 2 秒心跳的“已 N 秒”，不会假装字节进度；
- **卡死处理**：烧录在子线程执行，主线程每秒检查进度；超过 `flash_stall_timeout_s`（系统设置，默认 180s；通道 timeout 更长时自动按 timeout+30s）没有进度就判定卡死——先关烧录器/串口尝试中断，任务判 FAIL 并写一条失败追溯记录，串口要等卡住的线程真正退出后才释放，避免被下一个任务抢去。卡死判定后迟到的进度/成功结果不会再覆盖 FAIL；进度条 5 秒没有更新会变成脉冲动画并提示「N 秒没有新进度：设备可能没响应」，时间仍在走，不会看着像死机；
- **流程里的烧录动作也有强制超时**：执行器把 `flasher.flash()` 放到子线程，硬超时取测试项剩余时限（动作填了 `timeout_ms` 时再取两者较小值）就尝试断开烧录器并判测试项失败——esptool / pyOCD 这类库调用卡住不会把整个测试运行拖死；没有填动作超时时由后端按通道配置/固件大小估算（LPC / ESP32），峰岹 ForgeWriter 的 `timeout_ms` 是**整个流程总预算**（擦除+烧录+校验共用），每步还有 2 秒心跳；
- 服务重启时把上次中断的任务标记失败（进程没了，串口状态未知，烧录结果必须人工确认）；
- 完成的任务（含失败）同步写一条 `flash_records`（`run_id` 为空、`item_path` 为 `flash-job:<id>`），与流程烧录共用同一份 SN 追溯。
- 行内提示固件角色：选引导程序显示「只烧引导程序（按扇区擦除，保留应用程序）」，选应用反之；
- **按产品过滤**：每行先选产品，固件下拉只列出该产品（及通用、无产品限制）的固件；提交时固件登记的产品与所选产品不一致会被拒绝（通用固件放行），防止跨产品烧错版本；
- 历史表格的「结果」列只显示两行摘要（后端把厂商工具失败输出解析成一行：跳过横幅/驱动清单，只留 ERROR 行 + 处理提示，网页链接也去掉），完整内容点「详情」弹窗看：任务信息 + 完整消息 + 工具输出尾部（flashmagic `log_tail` / external_tool `output_tail`）。
- **烧录记录（追溯）**：页面下方按 SN / 结果 / 完成日期查询 `flash_records`；**没填 SN 的任务按实际提交顺序自动编号**（`AUTO-000001`、`AUTO-000002`…，任务与记录用同一个编号），按 SN 可直接定位；支持导出 CSV（Excel 直接打开）、打印当前筛选结果、逐条下载厂商工具的**完整日志**（`data/logs/flash/` 下的 .log，数据库里只存摘要与日志相对路径）。

## 8. 主系统接入

固件烧录已按以下方式接入主系统：

1. **编译器**：`compiler.py` 的 `ACTION_TYPES` 包含 `flash`，`_validate_action()` 校验固件名称非空且已登记（含 `${变量}` 的固件名留到运行时解析）、`flasher` 通道名（可选）为非空文本、`options` 中擦除/校验/复位为布尔值、超时为正数；v2 控制流经 `control_compiler.py` 复用同一校验。
2. **执行器**：`executor.py` 的 `_execute_actions()` 增加 `flash` 分支，按动作指定的通道（settings 表 `flasher_profiles` 键）经 `resolve_flasher_profile()` + `create_flasher()` 创建烧录器并在运行内缓存复用；通道不绑定串口，动作的 `serialport`（本机实际串口）在运行时合并进配置，缓存键为“通道 + 串口”；烧录进度通过 `on_progress` 回调实时写入测试项消息，前端轮询即可看到“烧录 40%：写入固件”；`FlashError` 转换为 `StepFailure`，按步骤失败处理（重试/`on_fail`）；并行分支使用独立烧录器实例，运行结束统一关闭。
3. **开始测试预检**：`app.py` 的 `_flow_resource_conflict()` 除通讯项外也解析流程 flash 动作引用的通道（含默认通道）+ 动作指定的串口；串口被老化通道/别的测试/手动控制占着时 409 直接说明是谁；串口类通道既没配串口、动作也没指定时同样在开始前报错，不白跑一次失败的测试。
4. **数据库**：`flash_records` 表保存每次烧录的 `build_flash_record()` 结果（运行、测试项路径、SN、固件名称/版本/校验和、后端、结果、耗时、时间），`/api/test-runs/{id}` 与正式报告 JSON 均携带记录；`flash_jobs` 表保存烧录台任务本体。
5. **前端**：脚本编辑器（大纲树详情面板）提供“固件烧录”动作字段（固件仓下拉候选 + 烧录通道下拉 + 可选运行时串口 + 烧录变量表单）；“固件烧录”管理页负责固件登记（工作站路径或打开文件夹选择文件上传）、清单与 SHA-256 校验、**部件管理**（名单增删改名、被引用禁删、改名引用跟随），以及「烧录通道（烧录方式预设）」的增删改、设默认与测试连接（通道不含串口）；烧录台页行内直接选烧录方式/串口批量提交（每行「参数」调本行连接参数与**任务烧录选项**），并提供实时进度卡片、历史与烧录记录；生产测试页经测试项消息展示烧录进度；报告详情展示烧录记录。
6. **API**：`/api/firmware`（清单/按路径登记/校验/激活版本）、`/api/firmware/upload`（浏览器文件上传登记，可带 `component` 部件）、`/api/firmware/components`（部件名单 CRUD）、`/api/flashers`（后端目录）、`/api/flasher/profiles`（通道配置）、`/api/flasher/config`（默认通道视图，兼容旧接口）、`/api/flasher/test`（连接测试）、`/api/serial-ports`（串口枚举）、`/api/flash-bench`（烧录台工作台状态：行参数 + 任务级选项 + `row_job_ids`）、`/api/flash-jobs`（烧录台任务：每行可传 `profile` 或 `backend` + `config`，后者用于行内手动烧录并把串口随任务保存；`options` 为任务级烧录选项）、`/api/flash-records*`（追溯记录查询/导出 CSV/日志下载），都需要“固件烧录”功能权限（管理员和默认配置下的工程师；串口枚举另对通讯配置/手动控制开放）。字段与错误码见[接口参考](API.md)。
7. **MES**：如需上报烧录事件，复用现有 MES 报文映射，`${report.flash_records}` 等字段可进入映射上下文。
8. **Hub 上行（接入主数据服务端时的三条路径）**：烧录结果原样上行，`details_json` 原样透传（厂商工具**日志文件不上传**，留在终端 `data/logs/flash/`）——① 运行内的 `flash_records` 随运行包上行；② 烧录台手动任务（不关联运行）的记录单独走 `flash.batch` 消息；③ 烧录台任务本身每次状态变化（提交/开始/结束/取消）都同步一份**任务快照**（排队耗时 = `details.started_at` − 提交时间）。任务级 `options` 只在终端本地生效，不上行。
9. **打包**：`esptool`、`pyocd` 进入 hardware 可选依赖；PyInstaller spec 按 `esptool.targets`、`pyocd.probe`、`pyocd.target.builtin`、`pyocd.target.pack`、`pyocd.target.family` 子模块收齐运行时动态加载的芯片/探针实现；峰岹 ForgeWriter、Flash Magic、TI SmartRF 和 pyOCD 的 CMSIS 器件包（`vendor/cmsis_pack/*.pack`，如 STM32G4）整目录放在仓库 `vendor/`，构建脚本把它们拷进 Windows 发布包的 `testsystem/vendor/`（烧录通道 tool_path 留空即用自带的，Linux 包不带这些工具）。

## 9. 外部依赖一览（部署工位要装什么）

| 芯片 | 烧录软件 | 随发布包自带？ | 工位上还要装的东西 |
| --- | --- | --- | --- |
| LPC1768 等 NXP LPC（串口 ISP） | Flash Magic 命令行（fm.exe） | ✔ 工具整目录随 Windows 发布包（`vendor/flash_magic/`，免安装绿色版） | 无；一条 USB 转串口线（DTR/RTS 自动进 ISP，或手动按 ISP 键复位） |
| ESP32-S3 等 | esptool 库 | ✔ 已打进程序（hardware 依赖 + PyInstaller 收齐 targets） | 无；USB 转串口线（DTR/RTS 自动下载电路，或手动进 boot） |
| STM32 / LPC1768（SWD） | pyOCD 库 + CMSIS 器件包 | ✔ 已打进程序；**ST-Link 驱动安装器随包**（`vendor/st_link/`，ST-LINK Utility 4.6.0 安装器含 USB 驱动）；**STM32G4 器件包随包**（`vendor/cmsis_pack/Keil.STM32G4xx_DFP.2.2.0.pack`，不用联网） | CMSIS-DAP/DAPLink 一般免驱（HID）；ST-Link 工位双击 `vendor/st_link/` 里的 setup 装一次；烧 STM32G431VBTx 等 STM32G4 型号直接填器件名即可；其它未内置型号把厂商 .pack 放到 `vendor/cmsis_pack/` 或配到通道 `pack` 参数 |
| J-Link（后端 jlink） | pylink-square（已打包）+ SEGGER 软件 | ✔ **安装器随包**（`vendor/jlink/JLink_Windows_*.exe`） | 工位双击安装器装一次（默认选项即可，含 J-Link USB 驱动）；pylink 自动找到安装目录里的 DLL。量产校验/解锁尚未封装（见 §5.6 TODO），SWD 烧录优先用 pyocd |
| CC2530（cc2530 专用后端） | TI SmartRF Flash Programmer（v1.13.10，项目自带） | ✔ **工具目录随包**（`vendor/cc_tool/smartrf_flash_programmer/`，含 `bin/SmartRFProgConsole.exe` 与 DLL） | 烧录不用安装、通道 `tool_path` 留空即用自带工具；CC Debugger 的 USB 驱动首次部署时跑一次同目录的 `Setup_SmartRF_Flash_Programmer*.exe`（也可保留已装的 TI 目录，`tool_path` 指向它）。TI 许可限公司内部部署使用、不得对外再分发 |
| 峰岹 FU68xx（ForgeWriter） | `FTMcuForgeWriter.exe` | ✔ 工具整目录随 Windows 发布包（`vendor/forge_writer/`） | 工位要启用 **.NET Framework 3.5+**（Win10/11：控制面板 → 程序 → 启用或关闭 Windows 功能）；MCU USB Debug Adapter 免驱（USB 大容量存储类） |

共同前提：hardware 可选依赖（pyserial 等）已在发布包里，源码运行时 `uv sync --extra hardware` 装齐。
J-Link / ST-Link 安装器的源文件在仓库 `vendor/jlink/`、`vendor/st_link/`（各目录 README 是部署说明），
打包缺失时构建只告警不拦截；峰岹 ForgeWriter、Flash Magic、TI SmartRF、CMSIS 器件包是烧录后端自带工具的来源，
缺失会拦构建（发布包必须带）。

## 10. 芯片最小验证清单（实机联调）

每颗芯片接好线后，按此顺序验证（通道先配好，烧录台手动烧）：

1. **STM32（SWD/pyOCD）**：ST-Link 接好 → 通道填 target → 烧录台烧一版固件 → 后端自行回读校验通过 → 复位后应用正常运行 → 再烧一次验证重复烧录（要串口 bootloader 时走 external_tool 配 STM32_Programmer_CLI，配方见 §5.7）；
2. **LPC1768（flashmagic）**：按住 ISP 键复位（或接线支持时 `--hardwareispentry` 自动进）→ 烧录台用 flashmagic 通道烧 bench_serfix_0x0.hex → `File verified` → 复位后应用运行；
3. **ESP32-S3**：`idf.py merge-bin` 出整包 → 烧 0x0 → MD5 校验通过 → `hard_reset` 后应用起来；换 921600/460800 波特率各试一次确认下载电路稳定；
4. **CC2530（cc2530 后端）**：首次部署跑一次 `vendor/cc_tool/Setup_SmartRF_Flash_Programmer*.exe` 装 CC Debugger 驱动 → CC Debugger 接好（良态灯亮）→ 通道选 CC2530（SmartRF），工具路径留空用项目自带的 `vendor/cc_tool/smartrf_flash_programmer/` → 烧录台提交 HEX 固件 → 工具输出进 `details.log_tail`（返回码与输出尾部都有留痕）；
5. **峰岹 FU6861L（ForgeWriter）**：MCU USB Debug Adapter 插好（PWR 灯亮）→ 通道 tool_path 留空（用自带工具）+ chip_index → 测试连接 → 烧录台烧 16KB 整片 bin → 校验通过 → 失败时先看错误里的 Result.log 尾部与返回值含义（§5.8）；
6. **SWD（pyOCD）**：`pyocd list` 确认探针 → 通道填 target → 烧 + 回读校验 + 复位。

## 11. 安全与生产注意

1. 固件仓纳入数据目录权限控制和备份范围，防止固件被替换；`find_firmware()` 的 SHA-256 校验是入烧前的最后防线。
2. 烧录是写操作：确认型号匹配（`product_model`）、供电稳定和断电恢复策略，避免把产品刷成砖。
3. 解锁和整片擦除会清除设备数据（Flash Magic 的 `--erasedevice`、pyOCD `erase=True` 与外部 CLI 工具的整片擦同理），必须确认业务允许，并在烧录记录中保留原始状态。
4. 外部工具后端建议配置合适的 `timeout_ms`，防止厂商工具挂死阻塞工位；烧录的进度回调在执行器预算内跑，测试项超时会按超时判失败。所有后端都已带默认/自动超时，显式保存的超时值会原样生效——不要填得过大以免掩盖卡死。
5. 烧录失败的产品不要直接重测同一 SN，先按第 8 节的记录定位是文件、连接还是目标芯片问题。
6. 与测试流程一样，烧录脚本和固件版本应由管理员维护，操作工只执行。
