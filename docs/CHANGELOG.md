# 变更记录

按时间倒序记录每个版本**改了什么、哪些接口和流程格式有变化、升级或对接时要注意什么**。逐个接口的字段见[接口参考](API.md)，页面用法见[用户使用手册](USER_MANUAL.md)。

写法约定：一个版本分四块——**新增**、**变化**（行为或接口变了，老用法可能要改）、**修复**、**升级注意**。接口有增删改时同步更新 `docs/API.md`（有测试守着，漏了会失败）。

## 未发布

### 新增

- **NAS 一键部署 / 升级 / 回滚脚本**（`packaging/docker/`）：开发机执行 `bash packaging/docker/publish-nas.sh [--target prod|debug|all]`（Windows 可用 `publish-nas.bat`）一条命令完成构建前端 → 打工作区源码包 → 上传 → NAS 上构建镜像 → 升级前备份 → 切换 → 等健康检查，`--status` 看现状、`--dry-run` 看计划、`--rollback` 回滚。NAS 侧 `deploy-nas.sh` 升级时用程序自带的 `BackupManager` 做升级前备份（`hub-data/backups/testsystem-pre-update-*.zip`）、已有 compose 只改 `image` 一行、新版本起不来自动回滚（旧镜像 + 升级前备份）、同版本号重打时旧镜像另存 `-prev-<时间>` 标签、临时 buildx / 源码 / 构建缓存成功后自动清理。详见 [NAS_ONE_CLICK.md](NAS_ONE_CLICK.md)；真实 NAS 上尚未执行过这一版脚本，首次请按文档先 `--status`、`--dry-run`。
- **Hub 脚本库改版（流程脚本资产管理）**：控制台「脚本库」页改为按产品分组的表格（名称 / 工站 / 版本状态 / 项数 / 下发进度 / 最近修改 / 行操作：下载 JSON、导出 Excel、复制、移动、启停、删除）；上传脚本统一走支持多文件的导入弹窗（逐文件校验、失败项单独标注可只重试失败项）；「新建流程」与编辑器同页（库视图 ↔ 编辑视图切换，脏内容切换前确认）。终端脚本编辑器的「库」入口在 Hub 模式下隐藏（脚本资产只在 Hub 管）。
- **工站部署页（控制台新页）**：按工站聚合的流程下发视图——工站卡片（编号 / 终端 / 同步状态 / 在线）+ 按流程表格（每工站已同步 / 落后 / 未下发明细抽屉）+ 批量发布（按流程顺序带 `expected_draft_at` 发布）+ 全站一键下发；8 秒轮询。
- **终端调试副本（终端改脚本 → Hub 发布闭环）**：终端工程师在编辑器里对生产脚本建「调试副本」（每流程唯一，存 `script_debug_copies` 表，不动生产版本），单步调试 / 运行走副本快照；调完「提交」经 HubClient 推成 Hub 草稿（`flow_drafts`，带 `base_revision` 防过时，不进 changes 流不影响生产下发），由 Hub 侧审核发布后才生效；「放弃」自动撤回已提交的草稿。Hub 离线时明确拒绝并保留副本。
- **终端身份上收 + 全局策略模板 + 下发范围双模式**：心跳回包带工站编号 / 名称 / `flow_scope` 与策略模板；Hub 控制台按终端指派身份（`PUT /api/hub/devices/{station}/identity`）并维护全局策略模板（SN 正则 / 复测上限 / 防重 / 离线策略 / 并行数）；终端按模板应用策略默认值，工程师本机覆盖过的字段带来源标注（工位策略页徽标：hub 模板 / 本机覆盖）且不被模板覆盖。`flow_scope=station` 的终端在主数据同步时只收本工站的流程脚本（`all`=全量不变）。
- **终端自助软件更新**：`/api/update/status|check|install` 放宽为 `update` 功能键（操作员 / 工程师默认都有），生产测试进行中自动冻结（`frozen`）；生产页有更新横幅（每分钟检查、一键安装带确认），上传包 / 清理残留 / 自动检查开关仍仅管理员；存量账号自动迁移补 `update` 功能。
- **Hub 数据导出中心（控制台新页）**：7 类导出——测试报告包（JSON+图像+附件 zip）、正式报告 PDF（逐份渲染汇报/交付用）、测试项明细大表（xlsx/csv）、校准数据表（校准/丝杆/标定流程按流程分 sheet）、图像资料（按日期/工站/SN 归档）、烧录记录汇总、老化记录汇总；筛选（时间区间/SN 前缀/产品/工站/判定/含调试）+ 后台任务（进度轮询、下载、7 天自动清理、手动删除）；权限挂 reports 功能，云端 403。
- **Hub 机器文件库（控制台新页 + 终端自动拉取）**：出厂 TF 卡源文件按机型分库（上传单文件保留相对路径 / zip 解包 / 单文件删除 / 整库删除，manifest 由磁盘派生、revision 递增）；终端长轮询每轮拉清单、按 sha256 差异下载到本机运行数据目录 `machine_files/<机型>/`（只增改不删，Hub 删除不影响本机副本），与 `tfcard_sync` 动作的运行时解析路径（数据目录优先、程序内置兜底）对齐；下载走临时目录 + 包含校验 + 哈希复核 + 原子替换。权限挂 scripts 功能。
- **TF 卡清单同步动作（P7，随 0.18.0 后补记）**：`tfcard_sync`（清单驱动增量同步：扫描 `machine_files/<机型>/` 生成清单，逐文件 `md5sum` 比对、差异才上传，幂等）与 `tfcard_verify`（全量 md5 读回校验不做写入）；固件实证 `ls` 对点前缀名跳过（`.md5`/`.VCal` 不可见）而 `md5sum` 按精确路径无过滤，逐文件校验统一走 `md5sum`；仿真器 `ls` 同步补点前缀过滤。

### 变化

- 「软件更新」终端路由从管理员专属改为 `update` 功能键；Hub 控制台「脚本库」原编辑器入口改为库/编辑双视图。
- 终端工位策略页六字段带来源徽标（hub 模板 / 本机覆盖）；数据同步页工站编号提示口径更新。
- `create_app`（Hub）新增 `exports_dir` / `machine_files_root` 参数（测试隔离用）；`make_hub` 测试助手同步传临时目录。
- 黑盒路由表重导：routes_main 172 / routes_hub 166 / routes_cloud 111。

## 0.18.0（2027-01-01）

### 新增

- **生产测试局部补测（从当前项往后测 / 只测选中项）**：生产执行台失败或未闭环时提供“当前项”点选焦点（独立于自动滚动光标）、失败横幅 `从当前项继续`、当前项工具条与行内 `往后测` / `只测此项`（方案 A，操作员具备“生产测试”权限即可执行全部三种范围，含自定义 `selected`）。所有入口统一进入补测预检确认弹窗：范围顺序与前置项标记、已 PASS 项重跑提醒与一键只测未通过/未测项、前序变量缺失检查（推荐自动补齐生产者前置闭包，或确认后继承服务端记录的历史上下文值）、设备只读状态检查与强制工装安全确认。
- **正式补测子运行与链级有效结论**：局部补测以 `debug=0`、`run_kind='PARTIAL'` 新建运行，复用根运行流程快照并关联 `chain_root_run_id`；只执行范围内测试项并照常执行 `cleanup_actions` / `finish_actions`，原报告永不改写。链有效结论按每项最新真实执行结果汇总：任一失败为 `FAIL`，无失败但仍有应测项从未执行为 `INCOMPLETE`（界面“尚未闭环”，不误报整机 PASS），全部通过才闭环为 `PASS`。新增预检计划 `POST /api/test-runs/{run_id}/partial-plan`、创建补测 `POST /api/test-runs/{run_id}/partial`、链查询 `GET /api/test-runs/{run_id}/chain` 三个接口，以及生产页补测确认弹窗与链记录弹窗。
- **报告、MES 与统计口径隔离**：中间局部范围报告（`PARTIAL`）只统计本次范围，不单独自动上传 MES、不提前同步 Hub 报告包，也不计入复测次数、一次通过率（FPY）与失败排行；当链首次闭环为 `PASS` 时，最后一次补运行生成包含完整链有效结果的合并报告（`report_kind='CHAIN'`），沿用现有整机复测 PASS 报告的 MES 上传（受 `auto_upload` 控制）、本地 PDF 归档与 Hub 同步链路，并保留 `supersedes_report_nos` 追溯来源。局部补测次数默认每条链上限 10 次（设置键 `partial_retest_limit`），不消耗整机 `max_retests` 次数。

### 升级注意

- 数据库启动迁移自动为 `test_runs`（`run_kind`、`chain_root_run_id`、`chain_seq`、`scope_json`、`chain_closed_at`）、`reports`（`report_kind`、`chain_root_run_id`、`scope_json`）与 `test_items`（`context_json`、`carried_forward`）补列并回填历史数据，无需手工改库；升级时需同步更新前端静态构建产物。

## 0.17.8（2026-12-31）

### 本轮安全、并发与前端深度修复

- **资源互斥与应急控制**：手动建连改为原子预留资源并在初始化完成后复核归属，杜绝与生产/烧录双重占用同一设备；`/api/protocols/carvera/files` 临时列目录同样走互斥与忙时保护；`manual_jog` 与手动页的 `hold`/`resume_hold` 走实时字符直通不排长指令锁，点动弹窗 Hold 与终止测试中在指令执行期间可用，终止跨线程中断运动。
- **流程编辑与变更登记竞态**：修复导入回调迟到把 A 流程内容写进 B 草稿、复制流程未清 JSON 脏标记导致永久禁存、JSON 防抖窗口内保存误报无法解析、保存往返新输入被误标已保存、Hub 冲突覆盖两次说明导致第二次取消后半提交与重试 409 死循环、放弃草稿过期时间戳不自愈；变更说明弹窗改为 FIFO 排队且挂载异常可自愈。批量导入支持只重试失败项并刷新目标版本。
- **请求、上传下载与多标签隔离**：`api` 支持 `signal`/`timeoutMs` 且主动取消/超时不误报离线，`apiUpload` 统一 401/422 与取消，`apiDownload` 统一处理下载错误而不再把 SPA 导航到 JSON 错误页；修复 `scoped()` 子串误判 `site`；设备文件上传本地预检 0B/64MiB 并支持取消与卸载中止；烧录台 `clientId` 与脏缓存按标签页 `sessionStorage` 隔离，清除历史不再解绑运行/排队任务，参数测试与记录查询加票据防串行。非管理员拥有 `mes` 功能即可在报告页重传 MES（与接口和手册一致）。
- **报告、追溯与统计**：Hub 报告制品缺失（410）弹窗显示列表摘要并可移入回收站/恢复/彻底删除；SN 追溯全量统计不受 200 条明细截断影响、最新失败正确且过滤软删项；Hub 报告分页去掉 2000 抓取封顶；云端审计统计支持 `site` 筛选并对未知站点返回 404；本地报告 CSV 导出全面防公式注入；恢复报告显式要求管理员。前端修复畸形曲线 JSON 崩溃与超大数组 `Math.min(...)` 栈溢出、混合数值/非数值实测区间丢失、`lte`/`gte` 老化阈值线不显示、看板带筛选跳转报告页失效、多项列表/轮询/弹窗焦点与 Esc 穿透竞态。补入被 `data/` 忽略规则遗漏的工艺脚本与 JSON，保证干净 CI 可收集全部测试。

### 流程和固件变更管理

- 终端与厂内 Hub 的流程库新增组合筛选、分块编辑、批量替换预览与撤销。Hub 可单独查看待发布流程。
- **接口兼容性变化**　操作台保存、移动或发布流程，登记、上传或激活固件时，必须提供 `X-Change-Note`。说明缺失返回 422，登记失败返回 503。升级时同时更新网页静态资源和直接调用这些接口的工具。
- 保存、替换导入与移动支持校验打开时的版本。Hub 发布与放弃草稿支持校验草稿时间。移动已发布流程时，正式版、草稿与下发记录在同一事务提交。详见[操作和验收记录](EDITOR_CHANGE_CONTROL.md)。

### 修复

- **烧录台进度钉住与工位跨页保持**：工位卡片绑定任务不再只查最近 30 条历史，列表未命中时通过新接口 `GET /api/flash-jobs/{job_id}` 按 ID 精确确认并缓存结果快照，修复两列表查询间隙与历史截断导致的完成即解绑；工位状态改为跨路由共享 store，所有自动保存串行合并并携带服务端版本号 `base_revision`（旧请求晚到返回 409 并按工位 `uid` 合并），本地缓存记录 dirty 基线版本，挂载中切走不再产生幽灵轮询或旧快照回写；轮询改为单飞合并（`SingleFlightPoller`），结果只按任务 ID 与当前工位绑定处理；移除工位改用稳定 `uid`，禁止移除运行/排队中的工位，提交返回后不会因下标前移绑错卡；预扫的下一台 SN 不会被上一单成功清空；串口后台轮询只更新下拉选项，USB 重枚举短暂丢 COM 口不再清空已选串口；`/api/flashers` 拉取失败不再洗白工位后端与参数；取消任务显示「已取消」直到收起。
- **烧录任务执行与追溯一致性**：跨多次提交的同串口/同探针任务按 `QUEUED` 排队依次执行（外部生产/手动/老化占用仍在提交时拒绝），排队取消不执行；检查后端返回 `result.ok` 不再把失败结果标成 PASS；烧录追溯与任务终态同事务幂等落库，硬件烧成功但留痕写库异常不再被改判 FAIL；卡死阈值纳入任务级 `options.timeout_ms`，进度单调不倒退；ForgeWriter USB 预检失败不再泄漏心跳线程；外部工具卡死 `close()` 终止子进程。
- **烧录台权限与导出安全**：收回 `flash` 角色改写生产共用 `/api/flasher/profiles` 的权限，手动自定义 `external_tool` 命令需固件管理/管理员权限（防止仅有烧录权限的账号借命令模板执行任意系统命令）；`reports` / `firmware` 角色对 `flash_records` 改为只读（不能 DELETE）；SN 筛选 `%`/`_` 按字面匹配，CSV 导出拦截公式注入并容错损坏的 `details_json`，日志下载/删除统一严格校验位于 `logs/` 目录内。

## 0.17.0（2026-12-28）

### 新增

- **摄像头算法判定建议进实时画面弹窗（原人工判定流程不变，6 张原图照常保存上传 Hub）**：① 新增 `camera_cv.py`（OpenCV headless + numpy 8 类测量原语：拉普拉斯/Tenengrad 清晰度、曝光黑屏/过曝、色偏饱和度、关灯条纹 FFT 邻域本底峰值比、归一化互相关模板匹配与位置偏移/边缘余量、Canny+HoughLinesP 倾角、黑白条纹 Michelson 对比度与自相关周期、连帧流畅度）与 `camera_inspect.py`（通用 profile 判据引擎：测量与 `conditions` 阈值解耦、像素或比例 ROI、`template_match` 锚点跟随 ROI、`enabled`/单图 `smoothness` 跳过、现场 `<data_dir>/camera_profiles/<name>.json` 覆盖包内默认、`overrides` 按检查项名深合并、返回 `pass`/`suggest`/`judge`/`summary`/`checks`/`profile_hash`）。② `camera_view` 新增可选 `inspect` / `overrides` / `inspect_annotate`：配了 `inspect` 的 `camera_view` 弹窗把 profile 名经 `interactions[].inspect` 带给前端 `CameraLiveModal`，弹窗在**实时视频画面下方**新增「算法判定建议（实时参考）」面板——直接把弹窗已收到的当前 JPEG Blob 每 2 秒 POST 到新接口 `POST /api/camera-inspect-frame`（生产测试或流程编排权限）算算法建议（不另开摄像头 WebSocket、不抢 `/ws_video` 唯一观众位），同屏展示建议正常/建议异常徽标、实时帧率参考与逐项指标实测/判据，确认抓图保存后再对这张图算一次并把建议写入 `prints`（`算法判定依据（仅供参考）`）。③ `camera_snapshot` 的 `params` 支持 `inspect`（第 6 项下载核对图顺带算建议写入 `prints` 和 `cam_snapshot.inspection`）；新增 `execute` 操作 `camera_inspect`（`profile` 支持名称/内联对象，`image_path` 直判已有图或现场抓帧，返回顶层 `pass`/`checks`/`metrics` 等供脚本取值断言，`overrides` 可临时改阈值），前端操作下拉与参数表单同步补齐。④ 内置 6 个默认 profile（`a1s_cam_1_clear`~`a1s_cam_6_chart`）随包分发到 `testsystem/camera_profiles/`；新增 `camera_calibrate.py`（基准图模板裁剪/自动测基准指标生成阈值/鼠标 `cv2.selectROI` 框选建 profile + 好坏样本 `evaluate` 混淆矩阵回放 CLI 与 API）。⑤ 两份 A1S 初测 JSON（ATC 自动装刀高亮版、QTC）的 6 个摄像头测试项在保持原动作顺序、`input` 与 `assert` 完全不变的前提下挂载对应 `inspect` profile；`data/update_a1s_atc_flow.py` 同步带上。⑥ 离线打包内置 numpy 与 `opencv-python-headless`（均为核心依赖）：`build.py` 预检 `REQUIRED_MODULES` 加入两者，spec `hiddenimports` 与 `camera_profiles` `datas` 收齐，打包后新增 `verify_bundled_algorithms` 实跑内置可执行程序 `--check` 验证 cv2/numpy 与默认 profile 全部可离线加载，`check_main` 同步检查这三项。完整说明与通用化指南见 [CAMERA_ALGORITHM.md](CAMERA_ALGORITHM.md)。测试：`tests/test_camera_algorithm_advice.py`（14 项）覆盖算法好坏样本区分、模板锚点跟随、现场覆盖、标定回放、弹窗接口、原流程 6 张图入包上传与打包自检逻辑，另用真实 Chrome 浏览器验证实时弹窗面板同屏显示与确认后回原「是/否」弹窗全流程。

- **脚本 23 / 自动装刀高亮版：LED 灯条疲劳红灯一直亮到人工判定结束**：`mk2_led_fatigue` 的 `monitor_motion` 改为 `stop_at_end=false, exit_check_led=false`（只计时观测 2 分钟，不提前停机、不提前退出 `check_led` 自检灯）；观测结束补发一次幂等 `check_led` 确保红灯标志为开 → 弹窗人工判定「2 分钟灯条老化全程亮红灯、显示是否正常？」（此时机器仍在 `Run`、红灯仍亮）→ 判定后才发 `abort` 停机、等回 Idle、发 `check_led off`，最后按人工判定计 PASS/FAIL（选「否」也已安全停机关灯）。同步更新 `data/build_a1s_script23_tool_auto_json.py` 与 `src/data/testsystem.db` 的脚本 23；新增 `tests/test_led_fatigue_red_until_end.py`（流程顺序 + 仿真验证弹窗时红灯仍亮 / 机器仍在运行、判定后灯灭回 Idle）。NC 文件约 16 分钟纯 XY 轨迹且不含灯控指令，无需改动。

### 修复

- **打包离线自检在英文代码页（cp1252）Windows 机器上打印中文崩溃**：PyInstaller 冻结模式忽略 `PYTHONUTF8` 环境变量，`check_main` 往重定向 stdout 打印中文自检标题时 `UnicodeEncodeError: 'charmap' codec can't encode...`（首版 tag CI 的 Ubuntu 包通过、Windows 包因此失败未发布）。现 `check_main` 在开头对 `sys.stdout/stderr` 进程内 `reconfigure(encoding="utf-8", errors="replace")`，`build.py` 子进程按 `encoding="utf-8", errors="replace"` 解码；新增模拟 cp1252 `TextIOWrapper` stdout 的自检单测。

- **摄像头看图自动保存偶发丢图（6 次看图丢第 2 / 第 3 张）**：根因是员工点「确认」时前端实时画面弹窗的浏览器 WebSocket 还没关闭（且弹窗未卸载前 `CameraLiveView` 有 2 秒自动重连可能把流抢回去），后端立刻连同一单观众 `/ws_video` 抓帧导致互抢超时；抓帧只有单次机会且失败被 `except Exception` 吞掉只记提示，测试项照常 PASS。现改为前端确认/终止前先同步 `stopStream()` 关闭并阻断重连、再等 500ms 后提交确认；后端抓帧加会话释放等待（`snapshot_settle_ms` 默认 400ms）与取流阶段退避重试（`snapshot_retries` 默认 2 次、间隔 800ms，TCP 未连上 `stage=connect` 不重试且单次连接超时上限收紧到 3s）；抓图耗时仍全部计入 `paused_ms`；`RunAborted`/`RunCancelled`/`DebugAborted` 不被兜底吞掉；同一测试项多个看图动作默认文件名加 `_v{动作序号}` 防覆盖。`camera_inspect` 算法建议异常内部降级为提示，不影响抓图与原流程。回归测试 `tests/test_camera_auto_snapshot.py`。

## 0.16.0（2026-12-27）

- **弹窗提示支持 `**强调**` 与 `[颜色]文字[/颜色]` 高亮，`detail` 折叠详细说明在弹窗呈现**：`lib/promptFormat.ts` 把 `confirm` / `input` 弹窗的 `message` 与 `detail` 切成纯文本片段 + 固定色板样式（`**文字**` 暖黄底纹加粗；`[red]` / `[orange]` / `[yellow]` / `[green]` / `[cyan]` / `[blue]` 彩色加粗，闭合可写 `[/颜色]` 或 `[/]`），`InteractionModal.vue` 用 `{{ }}` 插值渲染 `<span>`（不走 `v-html`，未知 / 未闭合标签原样显示）；`detail`（≤2000 字，支持 `${变量}`）默认折叠为「查看详细说明」。流程编辑器人工确认 / 人工输入表单提供「折叠详细说明」输入框；运行详情 `interactions` 带可选 `detail`，`input_mode="text"` 文本输入框提交字符串（去首尾空白、最长 128 字符）。Excel 详细格式已支持 `probe_alloc` 与 `detail` 往返；`tests/test_a1s_script23_tool_auto_json.py` 验证自动判刀流程规则与仿真运行。
- **生产执行台按已判定条件分支过滤预览行**：`flow/preview.ts` 新增 `previewRunTestNodes(definition, controls)`，在生产页补齐明细表时剔除 `controls` 中已判定条件（`type=condition` 且 `details.branch` 为 `then`/`else`）未走分支下的测试节点——原生 `condition` 跳过的项不再残留「待测 / PENDING」行；正在执行或尚未判定的条件两个分支都保留。`ProductionPage.vue` 的 `tableItems` 改用该函数并传入运行详情 `controls`。
- **脚本 23 可导入 JSON 构建脚本（v016 优化版 / 自动判刀彩色高亮版）**：新增 `data/build_a1s_script23_v016_json.py`（基于 v0.16 能力：固件 `version` 预检 + 按需 `firmware_upgrade`，55 个 SD 文件先 `tfcard_check`、补目录后按设备 MD5 `upload_file(skip_same, verify_md5)` 逐文件核对，合并相邻 confirm→input 弹窗，信号项参数调优，探针地址按 SN 全自动派生、机器命名按 SN 末 6 位等）与 `data/build_a1s_script23_tool_auto_json.py`（在 v016 版上把 `mk2_tool_clamp` 换成原生 `condition` 三路自动判刀：主轴已是 T1 免打刀免拉刀、空刀只 M490.1 拉刀、其它刀/模块先退激光再松刀换 T1 拉刀并轻拉核验；关键安全提示用 `**强调**` 与红 / 黄 / 绿高亮；后续 LED 疲劳红灯流程见未发布节）。`data/update_a1s_sd_integrity_flow.py` 的 `collect_manifest()` 默认源目录改为调用时读取模块全局（测试 / 脚本可替换到临时解压目录）。新增 `tests/test_a1s_script23_v016_json.py`、`tests/test_a1s_script23_tool_auto_json.py`，`tests/test_a1s_script23_json_v3.py` / `tests/test_a1s_sd_integrity_flow.py` 改用仓库自带 TFcard zip / 固件 blob，CI 可跑。
- **电脑自动连机器热点操作 `host_wifi_connect` + `ap get` 回读热点名（2026-12-27）**：① Carvera `execute` 新操作 `host_wifi_connect`（参数 `ssid` 必填、`password` 留空=机器默认开放热点、`timeout_ms` 默认 20000、`ip_prefix` 默认 `192.168.4.`、`interface` 可选）：生成 Windows WLAN 配置文件（开放网络或 WPA2-PSK/AES，SSID 写 `<hex>`+`<name>`）→ 临时目录里以相对文件名 `netsh wlan add profile … user=current`（同名覆盖）→ `netsh wlan connect`（未连上每 3 秒重发）→ 每 0.5 秒用 WlanQueryInterface（opcode 7，`WLAN_CONNECTION_ATTRIBUTES`）看当前连接 + `ipconfig` 解析本机 IPv4，连上目标热点且拿到 `192.168.4.x` 地址才返回 `{connected, already, ssid, ip, profile, interface, signal_quality, bssid, elapsed_ms, message}`；已连着目标热点直接返回 `already=true`；超时抛「电脑连接 WiFi 热点失败：…」（带最后连接状态、本机 IPv4 列表、当前可见热点与 netsh 报错）。纯电脑侧操作（协议 `connect` 之前分发，不依赖设备链路），只支持 Windows、控制台调用隐藏窗口；仿真传输下按仿真器 `ap_enabled` / `active_ap_ssid` 校验（名称不符或 AP 关闭报错）。前端 `constants.ts` 与手动页补标签/参数表单；`tests/test_hostwifi.py`（profile XML 生成与校验、连接属性解析、连接/等 DHCP/超时状态机、ipconfig 解析）与 `tests/test_carvera_protocol.py`（仿真匹配/不符/AP 关闭、真机参数透传与错误映射）覆盖。② 仿真器 `ap get` 应答对齐固件原文 `AP enable=%d ssid=%s password=%s channel=%u`（固件 `sub_4201a3c8`，未设密码打印 `NULL`；真机 0.0.14.0.0.9 / 0.0.14.0.0.10 实测确认，空卡实测 `AP enable=1 ssid=Makera_XX_A64C password=NULL channel=1`），仿真通讯配置可预置 `ap_password` / `ap_channel`；流程用 `execute {operation:"raw", params:{command:"ap get"}}` 可直接拿到当前生效热点名（含空卡 MAC 默认名）。③ 真机实测上传速度（同一 3.97 MB / 486 帧文件，0.0.14.0.0.9）：WiFi（机器热点与工厂局域网 TCP 一致）≈50 s（≈77 KB/s、103 ms/帧），USB ≈31 s（≈128 KB/s、64 ms/帧）——升级包/大文件走 USB 更快，WiFi 只用于切过去后的测试项；`host_wifi_connect` 切热点约 1.6~2.3 s。④ 顺带修复：真机 0.0.14 文件传输取消帧（0xB5）负载自带错误文本（实测 `Error: failed to open file [/sd/x.txt]!`，卡只读时出现），`_raise_transfer_error` 原先只读随后 0x90 行、把原因丢了——现在把 0xB5 帧自带的非 `ok` 文本并进「设备取消了文件传输：…」错误文案（`tests/test_upload_md5_handshake.py::test_upload_cancel_frame_text_is_included_as_reason`）。**升级注意：需重启服务进程加载 `host_wifi_connect` 新操作，前端需重新构建。** 详见 [WIFI.md](WIFI.md) §4.3 / §7 第 16、17 条。

- **修复手动页文件管理上传后误报「目录里未找到该文件」，同名覆盖确认做可靠**：① **根因**：固件上传收尾是先回 0xB4（数据帧收齐）、再 `fclose` 落盘（刷 FAT 与目录项，几 MB 的文件要几百毫秒）、最后才打印一行 `Info: upload success`（Player.cpp `upload_success`）。驱动原先收到 0xB4 只固定等 240 ms 就返回，页面紧接着 `ls` 目录里还没有新文件，上传后校验就把一次成功的上传标成「目录里未找到该文件（文件名可能不被机器支持）」，稍后列表再刷新文件才出现。现在 `upload_file` 收到 0xB4 后**等设备的 `upload success` 行再返回**（预算按文件大小 1~10 秒，等到即返回所以小文件比原来还快；没等到不判失败，按收齐处理），结果新增 `finalized`（是否等到）；收尾期间收到 0xB5 取消 / 错误 / 告警帧照常报失败（`.lz` 解压失败走这条）。流程里的 `upload_file` / `upload_tfcard_bundle` 与手动页上传一并受益。② **同名覆盖确认**：上传前先刷新一次设备目录再判断（原先只看页面上已有的列表，列表过期时会不问直接覆盖），弹窗列出同名文件在设备上的大小与修改时间（与本次上传大小相同时注明），按钮改为「覆盖上传」/「跳过同名文件」，部分同名时说明其余文件照常上传；文件名比对去首尾空白、不分大小写。③ 上传后回读目录核对改为最多读三次（落盘慢的设备不急着判错），进度条在设备保存文件阶段显示「设备正在保存到 SD 卡…」且进行中最多到 99%。④ 上传被会话拒收（「设备忙：指令（config_get）仍在执行中」——机器配置页连上后在后台逐键读配置时最容易撞上）不再直接失败：任务显示「设备忙，稍后自动重试」，每 0.5 秒重试、最长约 10 秒（被拒时还没向设备发任何数据，重试安全）。⑤ 内置仿真器按真机顺序收尾（`upload_finalize_delay_s`，默认 0.05 秒：先回 0xB4 → 延时落盘 → 再推 `upload success`），能复现这个时序。新增回归：`tests/test_upload_md5_handshake.py`（等 `upload success` / 不回该行仍成功 / 0xB4 后 0xB5 报失败）、`tests/test_carvera_firmware_compat.py`（仿真器收尾顺序、落盘慢时上传后立即可列目录、同名覆盖）、`tests/test_debug_and_manual.py`（上传接口等落盘）；隔离实例 + 无头浏览器验证新文件不弹窗、同名弹窗跳过 / 覆盖、混合上传共 24 项通过。接口无增删，运行中的服务需重启后生效。

- **发布与数据布局改版：程序与数据分开、发布包不再带数据、在线更新重做**（接口见 [API.md](API.md) 第 12 / 13.2 / 27 节，操作步骤见[部署手册](DEPLOY.md) 3.4 与第七节）。① **目录布局**：打包版的程序在 `<发布包目录>/testsystem/`，数据目录（终端 `data/`、主服务端 `hub-data/`、云端 `cloud-data/`）与配置文件 `testsystem*.conf` 改放在程序目录**旁边**（与启动脚本同级），配置样例 `*.conf.example` 在程序目录里、工站预置配置在根目录 `station-config/`；配置查找顺序是 `TESTSYSTEM_CONFIG` → 程序目录的上一级 → 程序目录内（旧布局），`[paths] data_dir` 的相对路径以程序目录的上一级为基准（源码运行位置不变）。② **发布包里只有程序**：不再把仓库的 `src/data` 注进包（`build.py --inject-data`、`packaging/inject_release.py` 与 CI 的注入步骤一并删除），`build.py` 出包前多一道闸检查产物里没有 `data/`、`*.db` 与现网 `*.conf`——产线流程、固件、账号、测试记录以主数据服务端为准，终端装好接入后自动同步；全新解压是空库（默认 `admin / admin123`、`operator / operator123`，首登改密），旧机器的数据靠备份恢复或「首次上传现有主数据」带上来。③ **备份格式 2**：每台终端备份自己的数据，主服务端备份全部终端汇总上来的数据（同一个 `BackupManager`）——数据库 + 数据目录下除 `backups/`、`logs/`、`updates/`、`restore-previous/` 外的**全部**子目录（固件仓、运行包、NC 文件、报告、摄像头图片……以后新增的数据目录自动覆盖）+ 数据目录下的其它文件 + 生效配置文件的留档副本（恢复时不覆盖现网配置）；三种类型 `manual` / `auto` / `pre-update`（安装更新前的数据快照，只留最近 3 份，单个超过 512 MB 的目录跳过并记在清单里）；恢复前校验备份与数据库完整性，清单里登记的数据目录整份换成备份里的、当前数据先挪到 `restore-previous/<时间>/`，格式 1 的旧备份照样能恢复。备份接口返回新增 `kind`、`dirs`、`skipped`。④ **在线更新重做**：更新包解包到程序目录外的 `.update/<版本>/`（不再套一层发布根目录名，Flash Magic 自带的深路径示例工程不再撞 Windows 260 字符上限）；安装流程为环境检查 → 处理上一轮留下的旧程序目录 → **安装前先留一份数据快照（备份不了就不装）** → 优雅停机 → 只换 `testsystem/` 程序目录（根目录的启动脚本与文档一并换新，被换下的旧文件存一份供回滚还原；`data/`、`hub-data/`、`testsystem*.conf` 在旁边不动）→ 用原参数拉起新版本 → 健康检查确认版本切换，新版本起不来自动回滚程序并用快照还原数据，失败原因（人话 + 原因码）写在更新页；上一轮留下的旧程序目录带「数据已迁出」标记且里面确实没有数据的才删，否则改名成 `testsystem.old-kept-<时间>` 保留、绝不删。Windows 默认布局下「安装」必败的问题（更新脚本与暂存目录都在程序目录里，程序目录一改名脚本就读不到下一行，服务停机后要手工恢复）已修，并用真实的 0.15.1 程序 + 当前更新器在隔离沙箱里跑了 10 个场景共 126 项全部通过（新布局正常安装、新版本起不来回滚并用快照还原、主服务端角色安装、老布局（数据还在程序目录里）的安装与回滚、同目录还有别的进程、程序目录改名失败、暂存文件丢失、旧进程不退出、健康检查版本不对——后几种都不动程序，旧版本照常运行）。⑤ **没接主服务端的终端也能在线更新**：终端「系统更新」页可本地上传更新包（带上传进度），新接口 `POST /api/update/upload`、`DELETE /api/update/local`（丢掉本地上传的包）；`GET /api/update/status` 的 `available` 新增 `source`（`hub` / `local`）。⑥ **更新留下的目录**：状态接口（终端 `GET /api/update/status`、主服务端 `GET /api/update`）新增 `program_dir`、`data_dir`、`leftovers[]`（上一版程序目录 `previous` / 含数据的旧目录 `kept` / 启动失败已回滚的那一版 `failed`），更新页列出并可删除；新接口 `DELETE /api/update/leftovers?path=` 只删不带数据的两类（`previous`、`failed`），`kept` 一律 409（里面可能是现网数据的唯一一份，要人核对过再手工删）。⑦ **更新页重做**（终端与主服务端控制台）：显示程序目录与数据目录的位置、最近一次安装结果与失败原因、更新包来源与哈希、本地上传、「更新留下的目录」；安装后页面轮询健康检查等服务回来（观察到服务停过、或触发 15 秒后才采信结果，不再被停机瞬间的连接错误打成「安装失败」）。⑧ 顺带修复：Windows 深路径（带 `\\?\` 前缀删旧目录与暂存目录）、更新脚本健康检查的匹配写法、外部命令一律用绝对路径；`[hub] discovery_port` 允许填 `0`（系统随机分配，本机多实例并行调试用）。**升级注意：（1）从 0.15.1 及更早的版本升到这一版，第一次必须手动**——旧版本的在线安装在 Windows 上有已知问题，而且旧版本的数据还在程序目录里：解压新包 → 停旧服务 → 把旧的 `data/`（主服务端是 `hub-data/`）与 `testsystem*.conf` 从旧的 `testsystem/` 里挪到新解压目录下、与新的 `testsystem` 文件夹并列 → 用新包的启动脚本启动（新版本首次启动若发现程序目录里还留着旧布局且没有歧义，也会自动挪到外面并打印说明）；升上来之后的版本之间都能在线更新。**（2）升级前照例做一次冷备**（旧版本的备份是格式 1，新版本照样能恢复）。**（3）发布包不再自带数据**：新装的机器是空库，产线数据以主数据服务端为准，别再往包里找流程库。（4）Linux 上由非 root 的 systemd 服务运行的实例仍不能在线安装（用新发布包的 `install.sh` 升级，数据与配置保留）。

- **TF 卡快速检测动作 `tfcard_check` + TF 整包上传前置卡检测（空卡/换卡场景配套）**：A1S 固件对未格式化 TF 卡不自动挂载（`format_if_mount_failed=0`，固件反汇编证实，见 [A1S_TFCARD_UPGRADE.md](A1S_TFCARD_UPGRADE.md)），空卡场景要求「固件升级 → 卡检测 → TF 整包上传」的明确顺序，且裸卡只能人工格式化 FAT32、系统无法远程修复。① Carvera `execute` 新操作 `tfcard_check`（参数 `path` 默认 `/sd`、`timeout_ms` 默认 8000，另有 `label`）：对目标目录发 `ls`，可读即 `ok=True`——**已格式化的空卡返回空目录也算通过**；未插卡/未格式化时归一成 `ok=False` + 中文原因（含「请格式化为 FAT32」指引），不抛异常由流程断言；非法路径（非 `/` 开头或含 `..`）编译参数校验前就拒绝。② `upload_tfcard_bundle` 在建目录阶段前自动做同样检测，卡没挂上直接中止并给明确原因，不再留到 mkdir/上传阶段报含糊的设备错误。③ 前端流程编辑器补标签与参数表单（属流程测试辅助操作，手动页不露出）。新增 `tests/test_tfcard_check.py`（挂载/空卡/不应答/设备报错/非法路径/整包上传中止 6 例）。**升级注意：需重启服务进程加载 `protocols.py` 的 `tfcard_check` 新操作。**

- **机器固件升级 / SD 卡文件上传显示进度条**：此前流程里的 `firmware_upgrade`（上传固件包 + 机器 OTA）、`upload_tfcard_bundle`、`upload_file` 一执行就是几分钟没有进度，生产页只显示「正在测试」，手动页上传文件也只有一句「执行中」。现在：① 协议层（`BaseProtocol`）新增进度回调 `set_progress_reporter(percent, message)`，Carvera 的文件上传按帧上报、TF 卡整包按字节折算总体进度、固件升级分「上传固件包 0~70% → 写入主控 ESP32 70~87% → 写入运动控制板 LPC 87~97% → 重启回读版本 97~100%」上报；② 执行器给这三个操作挂回调，把进度写进测试项消息（`机器升级 45%：上传固件包 50%（…）`，与烧录的 `烧录 n%：…` 同一约定），生产页运行横幅显示「机器升级 45%」、测试项行下方画出进度条（烧录进度此前是按红色失败信息的样式显示这条消息的，现在也走进度条）；③ 手动会话快照新增 `current_op_progress: {percent, message}`，手动页状态条「执行中」后面带当前阶段；④ 文件管理器上传改用带上传进度的请求（浏览器 → 测试终端按已发送字节、测试终端 → 机器 SD 卡按设备写入进度，两段合成一个进度条），不再只有一句「上传中 · N s」。接口无增删，运行中的服务需重启后手动页才有进度（流程页的进度条重启后生效）。- **脚本 23（Makera A1S ATC机型整机功能初测）同步 0.0.14.0.0.10 固件仓升级+TF卡整包上传，并在其后新增「SN 写入与读取校验」（62 → 63 项）**：`mk1_fw_upgrade` 原地对齐 `update_a1s_atc_flow.py` 最新升级动作（固件仓 `firmware-v0.0.14.0.0.10.bin@0.0.14.0.0.10` 在线升级 + `upload_tfcard_bundle` 覆盖上传 `A1SATC-TFcard-v0.0.14.0.0.10.zip` 55 个文件到 `/sd` + reset 重启回零并复核版本，原升级项只有 0.0.13.0.0.9 本地包升级且无 TF 传输）。① Carvera `execute` 新操作 `write_sn`（参数 `sn`、`timeout_ms`）走固件原生 `sn-set`/`sn-get`（ESP32 NVS `factory:machine_sn`，成功应答 `Success:sn = <SN>` / `sn = <SN>`，未写入为 `sn = null`）：机器 SN 为空先 `sn-set` 再独立 `sn-get` 回读比对；机器 SN 已等于目标值直接判过免重写（适配固件升级后 NVS 保留、复测重跑场景）；机器已存其它非空 SN 则拒绝覆盖并判失败（固件规则一次写入后不可更改，应答 `The value of sn cannot be changed`），打印明确提示核对是否连错机或贴错标签。本地预检目标 SN 为 1~32 位非空格可打印 ASCII（固件按空白分词且限长 32）。② 新步骤 `mk1_sn_write` 固定插在 `mk1_fw_upgrade` 之后，纯自动零弹窗，带前后 Idle 检查、SN 结果 `prints` 留痕、`on_fail=stop` + `retry_ask`；原地更新脚本 `data/update_a1s_atc_sn_flow.py`（支持 `--dry-run`、`--db`、`--id`，写库前自动备份、编译校验、bump 版本并入 Hub 同步队列）。③ 仿真器 `CarveraDeviceSim` 补齐 `sn-set` 与空 SN `sn = null` 应答建模；前端 `constants.ts` 补 `write_sn` 标签与参数表单。测试 `tests/test_a1s_atc_sn_flow_update.py`（含首次写入/复测/冲突三种端到端仿真）。**升级注意：首次应用需重启 8000 服务进程加载 `protocols.py` 的 `write_sn` 新操作。**

- **跨脚本复制（单个动作 / 单个步骤 / 整个节点）+ 流程移动到其他产品/工站**：① 新增统一跨脚本剪贴板（内存 + `sessionStorage`，切流程不清空，按内容类型启停对应粘贴按钮）：支持复制单个执行动作（动作行复制图标 + 动作底部/间隙粘贴）、整个步骤/测试节点与控制节点（含名称、协议、通讯项、超时重试、全部动作、分支子树及引用子任务定义；行复制图标、工具栏「粘贴步骤/节点」、列表/大纲插入线、流程图连接线/卡片头/分支头粘贴，大纲支持 `Ctrl+C`/`Ctrl+V`）。粘贴保留原名、重生成内部节点/分支 ID，v1 遇控制节点自动升 v2，同名不同内容子任务自动以 `<id>_copy` 复制并改引用而不覆盖目标已有子任务；剪贴板提示条显示来源可一键清空，只读模式下可复制。② 流程库「⋯」新增「移动到产品/工站…」弹窗并支持拖拽流程条目到目标产品分组组头（弹窗预填目标产品再选工站）。③ 新增 `POST /api/scripts/{script_id}/move`（终端与 Hub 同路径，权限均为流程编排）：只改归属不改步骤、保留启用/停用状态；终端版本 +1 并入 Hub 同步队列，Hub 已发布流程立即升版本下发并同步已有草稿的归属与基线（未发布流程直接改草稿归属），Hub 操作日志标签「移动流程到产品/工站」。`docs/API.md` 等已同步，新增 `tests/test_script_move.py`。


- **老化通道按通道选连接方式（USB 直连 / 串口 COM / IP），共用同一份默认流程**：① 通道卡片新增「连接方式」下拉（跟随流程自带 / USB（直连）/ 串口（COM）/ IP 地址（TCP））及 COM、IP:端口、USB 序列号输入，参数填完整自动保存或点「应用连接」，冲突目标前端提示 + 启动时资源互斥；流程本身不动，各通道仍共用任务默认流程快照。② 新增 `PUT /api/aging/jobs/{job_id}/channels/{channel_no}/endpoint`（`{mode, port?, host?, tcp_port?, baudrate?, usb_serial?}`，`mode=""` 清除），`aging_channels` 新增 `endpoint_json` 列（老库启动自动补列），任务详情通道新增 `endpoint`；启动时把通道端点转成子进程 `comm_items` 快照——Carvera 流程三种方式统一用 `carvera` 协议改 `config.transport`（`usb`/`serial`/`tcp`），普通 `serial`/`tcp`/`wifi` 流程支持串口 ↔ IP 切换（同步解析后步骤 `protocol`），非 Carvera 流程选 `usb` 报 422；通道绑定 SN 时 Carvera 自动带 `expected_sn` 核验设备。③ `GET /api/serial-ports` 权限补 `aging`（仅有老化权限的操作工也能拉 COM 下拉，只读不连接）。④ 修复 Carvera 串口在识别到 Makera 串口时忽略显式 `port` 导致多台同插串机的问题：现在显式 COM 优先、留空/`auto` 才自动识别（同步资源键与重连解析，更新 `test_serial_ports.py` 旧预期）。⑤ Carvera USB（WinUSB）支持可选 `usb_serial` 按描述符序列号选设备并纳入资源互斥键（通讯配置项同样新增该字段，多机 WinUSB 不填序列号仍按同一设备互斥保护）。`docs/API.md`、`docs/USER_MANUAL.md`、`README.md` 已同步，新增 `tests/test_aging_endpoint.py`。

- **手动页 3D 刀盒联动「看得见」+ 演示刀路改为全链路联动演示**：刀盒盖板随工作台 Y 开合此前已实现，但页面一打开模型停在回零位、台面收在机内（盖板合着），点动默认步距 1 mm 要连点十几次台面才出来，演示刀路又只在加工区里走（Y −155~−70）——所以看不到盖板动。现在：① 模型默认姿态改为「回零 + 台面在外（Y=0）」，刚打开页面就能看到打开的刀盒盖、12 支刀和无线探针（离线预览 / 未连接也一样；连上设备后仍跟随实际坐标）；② 「▶ 演示刀路」重写为约 30 秒的全链路演示：台面出来开盖 → 取刀 T5（ATC 取放 + 对刀器碰一下）→ 台面收进合盖 → 切样件并在台面画出刀路 → 台面出来放刀 → 取无线探针 T9999 点台面（探针触发灯）→ 放回 → 最后停在台面在外 / 刀盒打开；未连接也能点（DRO 与刀号跟着模型走），走完按钮自动弹起（`demoEnd` 事件，不再循环重播），发任何点动 / 指令即退出；③ 12 支刀更写实：改为 1/8″（Ø3.175 mm）短柄立铣刀（钢色柄 + 螺旋刃纹理 + 端面倒角，总长 50 mm / 夹环上方露约 13 mm / 夹在主轴下露 39 mm 等比例不变）。原型片段与落地页面同步，隔离实例与严格 CSP 下复核通过。纯前端改动，后端接口无变化。
- **收尾清理与手动控制/离线预览联调回归修复**：① 并行分支测试项跑 `cleanup_actions` 时只对**本分支协议缓存**加清理保护，不再把 `_run_protocols` 里兄弟分支的连接也拉进 `begin_cleanup`（旧写法会让兄弟分支在清理窗口内点停止不响应、已置的取消标记被清掉）；清理保护改深度计数，`send_realtime` 对 `_tx_lock` 最多等 0.8s（避免底层重连持锁约 25s 时卡死 HTTP 停止/急停请求），底层自动重连后的各读路径立即重置帧解析缓冲。② `GET /api/manual/carvera/files` 改走手动会话互斥入口（文件传输占会话锁时回 422「设备忙」，不再绕过会话并发发 `ls`），目录路径收紧为 `/sd` 或 `/sd/` 前缀（`/sdcard` 422）。③ 手动页未连接离线预览修正：终端发 `?` / `!` / `~` / `$X` 不再触发 `stopMotion()` 打断当前运动或换刀；`?` 不再因 `job.active` 恒真误报 `Run`（Idle 正常回 `<Idle|...>`，不再重复回显命令）；软限位等 Alarm 状态下 `?` 正常回 `<Alarm|...>`（原误报「报警锁定」）；`error:` 应答在终端按红色错误样式显示；`!` 保持期间换刀序列也暂停；调试弹窗「直接执行模式」提示文案同步为立即打断语义。④ 清理子步骤执行时不再覆写调试会话的当前项指针。新增 5 条后端回归用例覆盖并行分支隔离、清理重入计数、实时锁超时、读重连清缓冲与手动列目录互斥。

- **手动页机载摄像头小窗双击放大 + 前端巡检修补**：摄像头小窗里的画面**双击放大**到 3D 视图区正中的大画面观看（不跳页、不改页面布局；再双击 / 按 `Esc` / 点遮罩还原成小窗，标题条显示「机载摄像头 · 双击画面还原」）。顺手修了摄像头小窗标题条被 `.mk-pip > *` 通配 `flex: 1` 拉成一半高的样式问题（小窗里画面区只占一半）；未连接离线预览时状态条的刀号读数跟随模型里的刀号（原来是「—」）。**主服务端控制台流程编排页（`/flows`）不再请求终端专属的 `GET /api/flasher/profiles`**（之前每次进页面都 404，烧录通道配置本来就是各终端本机设置；控制台流程编辑器里烧录步骤的通道下拉保持留空）。另按「前端所有 `api()` 调用 ↔ 三套后端（终端 / 主服务端 / 云端）路由」逐条比对（221 处调用全部有对应路由且方法一致）、终端 16 条路由 + 主服务端 18 条 + 云端 11 条页面无头浏览器巡检（控制台报错 / 异常 / 4xx-5xx 全 0）复核。纯前端改动，后端接口无变化。
- **手动控制页 3D 机床模型按整机 CAD 重做（真实网格 + 刀盒翻盖机械开合 + 无线探针 + 离线预览）**：`CncModel3D.vue` 从代码建模换成按 `a1s-atc-000_asm.stp` 整机装配体提取的真实网格（469 个零件、约 40 万三角形，meshopt 压缩后随包分发在 `lib/cncModel/a1s-atc.bin` + `a1s-atc.meta.json`，运行时 `lib/cncModel/machine.js` + `machine.d.ts`），外观为科技感主题材质（默认「曜石 · 霓虹」：金属 PBR + 轮廓光 + 台面网格 + 发光灯带 + 自带辉光后期；帧时间持续偏高自动关掉辉光；WebGL / 网格加载失败仍退回 SVG 示意图）。**TOOLLOCKER 刀盒盖板按实机做成纯机械联动的烟色亚克力翻板（印 `TOOLLOCKER` / `12 + 1 ATC`）**：工作台出来（Y ≥ −20，回零 / 换刀位）立在刀库后上方（打开），工作台收进去（Y ≤ −70，加工位置）依次抬起、翻平、前移、竖立盖在刀排正前方（合上）；场景新增 `lid` 运动组（`build_scene.py` 的 `LID_HINGE / LID_CENTER / LID_CLOSED` 与 `A.lid` 锚点），原四连杆侧臂不进场景。**刀具与探针**：12 支刀改为实机比例的短柄立铣刀（总长 50 mm，夹环上方露约 13 mm，原 70 mm 过长），无线探针缩短为 62 mm 并沉入探针座（状态灯：座内充电黄 / 触发或配对成功绿 / 探针激光红）；修正换刀取放刀高度（`pickZ` 之前偏高约 95 mm，现持刀刀尖正好落在就位刀尖）、`surfaceHeightAt`、道具位置随新尺寸更新。手动页联动补齐：`CncModel3D` 新增主轴 / 吹气 / 集尘 / 外部输出 / 风扇 / 蜂鸣 / 对刀器供电 / 探针充电 / 激光模式 / 探针配对 / 探针激光 / 状态名等 props 与 `term` / `log` / `offline` / `ready` 事件，工具条新增唯一控件「罩门（模拟）」（只在模型里开合蛤式罩门，不下发设备；实机罩门是手动开的）。**未连接时终端变为离线预览**（`lib/cncModel/offline.ts`）：文本 G 代码只在模型里走（G0/G1/G2/G3 直线插值、G53/G54、G90/G91、G28、G92、G10 L20、G38.x 探测、M3/M4/M5、M7/M9、M801/M802、M851/M852、M811/M812、M871/M872、M321 T8888、M6 Tn 换刀、`$H`/`$X`/`!`/`~`/`?`，超软限位进报警），左栏 DRO 跟随模型位置、按钮变「预览」，粘贴多行 G 代码整段执行；HEX 帧仍需连接设备。纯前端改动，后端接口无变化，运行中的服务刷新页面即生效。
- **手动页「文件」页签新增设备文件管理（浏览目录 / 新建文件夹 / 上传）**：版式对齐 Makera Studio 的「文件存储」页，放在右栏「文件」页签顶部、原有文件类指令卡之上（指令卡保持不变）。列出机器 SD 卡目录（名称 / 修改日期 / 大小，文件夹在前，点表头排序），面包屑 + 「↑」在目录间导航，默认停在 `/sd/gcodes`；「新建文件夹」就地输入名称；「上传」从本机选文件（可多选）传到当前目录，逐个排队传输并显示状态，设备上已有同名文件先确认是否覆盖，传完自动刷新并核对文件确实出现在目录里。点文件行会把路径带到下方下载 / 删除 / 重命名指令卡。新增接口 `GET /api/manual/carvera/files`（只用当前手动连接，未连接 409）与 `POST /api/manual/carvera/files/upload`（请求体为文件原始字节，单文件上限 64 MB）。**后端有改动：运行中的服务需重启后新页面才有这两条接口**（没重启时文件管理区会提示重启服务，其余功能不受影响）。
- **修复 Carvera 列目录时带空格的文件名被截断**：设备 `ls -s` 把名称里的空格换成 0x01，驱动收集层还原成空格后才解析，而解析按第一个空格切名称——`Y-0-280 (Min-210) - 副本.NC` 这类文件在 `list_files`、流程编辑器文件下拉里显示成 `Y-0-280`，大小和修改日期跟着错位。现在按行尾的「大小 日期」切出名称，大小 / 日期归位；不带 `-s` 的目录项整行按名称处理。
- **内置仿真：`mkdir` 建出的空目录能列出来了**：之前仿真器的目录只由文件路径隐含，新建一个空文件夹后 `ls` 看不到它（真机列得出来），在手动页文件管理里会像是没建成功。现在显式创建的目录会出现在 `ls` 里，`rm` 也能删掉这种空目录。
- **固件仓「部件管理」按钮底色补齐**：`f999eca` 只统一了描边，底色仍是 `surface-2`（灰），夹在两个 `input-bg` 近黑的筛选下拉之间显得发亮。现按钮底色改为与下拉同款 `var(--input-bg)`（hover 仍保留提亮反馈），终端固件仓与主服务端固件仓库两处筛选排的控件完全一致。
- **主服务端补上固件部件管理（对齐终端）**：Hub 控制台固件仓库此前没有「部件管理」，部件下拉是代码里的常量加仓里收集的自由值，和终端的行为对不上。现在主服务端 `/api/firmware` 提供与终端同路径同形的部件接口（`GET / POST /api/firmware/components`、`PUT / DELETE /api/firmware/components/{name}`：名单存 settings、改名引用跟随、被引用删不掉、`通用` 保留字），控制台固件仓库页加同款「部件管理」弹窗，上传表单与筛选的部件下拉全部改为接口下发。两端固件搜索口径也对齐：都按名称 / 版本 / 说明 / SHA / 产品 / 部件匹配（Hub 另带引用它的流程）。注意：Hub 上改名只跟随主服务端清单——各终端已登记的部件是终端自己的口径，与「终端改名只改本地仓」一致。
- **Hub 控制台固件仓库上传区重排**：上传表单从一行散排（各字段高低不齐、说明被挤窄、发布方式勾选框悬在行尾）改为三段式——① 整行文件投放目标（点击或拖放入仓，选中后显示文件名与大小）；② 版本 / 适用产品 / 部件 / 说明等高四列（窄屏自动降为两列、一列）；③ 「发布方式」改两张单选卡片（**上传后设为当前版本** / **只进仓库暂不发布**，上传按钮文案随选择联动）。固件清单窄屏改为横向滚动（min-width），不再把列压成竖排。
- **数据同步的「连接异常」徽标不再误报**：徽标此前只看 `last_error` 是否非空——工站缺失这类业务拒绝（例如「工站 STATION-01 不在主数据中」每轮重试都写一次 `last_error`）也会让页面一直挂红色「连接异常」，其实连接是好的。现在同步状态新增 `last_error_kind` 区分失败性质：`unreachable` 连不上主服务端显示红色「连接异常」、`rejected` 被主服务端拒绝显示琥珀色「同步被拒」、其他为「同步错误」；徽标只反映性质，不再让人去查网络。终端数据同步页的冲突 / 失败表格窄屏同样改为横向滚动。
- **工站缺失的测试数据不再无限重试**：终端上报的运行包 / 批次因「工站不在主数据中」（409 `station_missing`）被 Hub 拒绝时，此前按暂时性依赖无限退避重试——工站不补建它永远不会成功，还每轮刷新 `last_error` 把徽标打成「连接异常」（仓库里就压着三条 2026-12-08 的 DEBUG 运行重试了十天）。现在自动重试超过 10 次后转入数据同步页的「同步失败」列表让人工处理：在主服务端补建工站后点「重试」按原路径重新入队（运行包文件保留），确认是垃圾数据可点新增的「放弃」（`POST /api/hub/errors/{error_id}/discard`），运行包连同 bundle 文件一并清掉。

- **修复同一浏览器同时登录终端与 Hub 互相挤下线**：会话 Cookie 之前固定同名 `pilot_session`，而浏览器 Cookie 只按域名区分、不区分端口——本机同时跑终端（`127.0.0.1:8000`）与 Hub（`127.0.0.1:8100`）时，一边登录或登出会覆盖/清除另一边的 Cookie（两边签名密钥各自独立，互带对方令牌验签失败即被踢回登录页）。现 `AuthService` 支持按实例配置 `cookie_name`：终端保持 `pilot_session` 不变，厂内 Hub 改为 `pilot_hub_session`、云端角色改为 `pilot_cloud_session`，登录、登出、改密重签与两端认证中间件统一使用实例 Cookie 名。注意：运行中的服务需重启进程后生效。

- **Hub 报告详情弹窗显示各项 `prints` 实测记录**：Hub 控制台报告详情接口本来就原样返回报告 JSON 的 `item.prints`，但 `HubReportModal.vue` 只渲染了 `message` 和断言明细；现补上直接展示 `prints`（标签：值，多行排列），使「无线探针编号」（`wp_sn`）等 `print` 实测值在 Hub 网页报告里直接可见，无需下载 JSON 查看。Hub 后端接口、数据库表结构与固件/台账逻辑均无需改动。

- **流程编辑器设备操作表单与 Excel 封装全量对齐（含防复发守卫测试）**：交叉比对后端 `CarveraProtocol` 全部 102 个 `execute` 操作、真机两个库全部脚本共 4,566 个 `execute` 动作与前端编辑器，补齐全部缺漏操作标签（此前后端有而前端下拉表完全没有的 5 个：`set_machine_name`、`move_machine`、`probe_charge_test`、`vcal_wait`、`write_local_file`，加上 `firmware_upgrade`、`signal_check`、`monitor_motion` 等参数表单），并为 `carveraParamSpecs` 补齐缺漏参数（`verify_receiver`、`transport`、`poll_ms`、`min_rssi`、`udp_port`、`timeout_ms` 等）。编辑器新增 `extraCarveraParamKeys` **未列规格参数兜底渲染**：凡 `action.params` 中存在但预设规格未列出的键一律按布尔/数字/文本类型照常显示可编辑，从结构上保证参数不会再被表单隐藏。大纲/列表摘要的 `设备操作` 改显中文操作名。另修复 `probe_alloc`（探针地址分配）动作未注册进 `flow_table.py` 详细格式 Excel 导出映射导致含该动作的 v1 流程导出报「暂不支持导出」的问题。新增守卫测试 `tests/test_editor_form_parity.py`（后端操作标签全等、规格无孤儿、兜底组件存在、全库动作类型可导出、Excel 往返逐字段相等）防再次漏项。

- **脚本 17（Makera A1S ATC机型功能初测）固件在线升级 / 信号一次动作判定 / 提示精简折叠 / LED 疲劳防限位改造**：①`execute` 新操作 `firmware_upgrade`：版本已与 `target_version` 一致直接过，不一致把官方聚合包上传到 `/sd/firmware.bin` 并发 `upgrade` 命令（固件 v2 包头长 32 不满足上传后自动开刷的 v3 判断，必须显式触发；`upgrade` 与 `reset` 在 ESP32 路由里同分支唤醒 `app_upgrade` 任务），跨 ESP32 重启自动重连并轮询 `?` 状态帧末尾新增的 `OTA:state,progress`（0 空闲/1 刷 ESP32/2 刷 LPC/3 失败/4 成功，成功约 3 秒后自动重启再进 phase 2 刷 LPC），最终独立复核 `version` 等于目标版本；`parse_status` 新增结构化 `ota: {state, progress}`。②`execute` 新操作 `signal_check`：员工只需点一次继续并完成一次物理动作，同一窗口内自动判「基线稳定 → 触发保持达标（无频繁掉回抖动）→ 松开/恢复回基线」，以基线占比、最短保持时长、触发掉回次数、总切换次数拦截不触发、触点抖动、粘连不复位；`check_halt=True`（急停）另核对 `state=Alarm` 且 `H=13`（区分主按钮 H=1），复位后自动 `$X` 解锁回 Idle。③`execute` 新操作 `monitor_motion`：疲劳运行中每 ~1.5s 查状态、定时记进度快照，一旦进 Alarm 立即返回精确 `halt_reason` 与中文原因（如 H=10 软限位/超加工 Y 上限、H=11 舱盖打开），到点自动 `abort` 停加工程序、等回 Idle 并下发 `check_led off` 退出自检。④`confirm`/`input`/`camera_view` 动作新增可选 `detail`（≤2000 字，支持 `${变量}`）：弹窗主提示只显示一句话操作指令，详细解释默认折叠在「查看详细说明」下（人工确认 / 人工输入弹窗展示；流程编辑器这两个动作表单提供输入框，Excel `advanced` 列往返支持）。⑤LED 疲劳 Alarm 根因（LPC `0.0.13.0.0.9` 二进制实证）：A1SATC（MachineModel=5）新增文件加工 Y 区保护（要求机器坐标 Y ≤ `coordinate.anchor1_y + coordinate.atc_y_limit_offset`，官方 `-202.47 + 136 = -66.47mm`），未进入加工 Y 区（回零后间隙位 Y≈-27）执行带 Z 变化的 G 代码会报 `error: Enter machining Y area before Z-changing or XZ/YZ arcs.` 并置 `H=10` 进 Alarm；旧 NC 首行 `G53 G0 X-50 Y-120 Z-15` 正中此规则。`gen_led_fatigue` 已改为全程无 Z 参数（首段纯 XY `G53 G0 X-50 Y-120` 进入加工区，后续 X[-55,-50]/Y[-125,-120] 纯 XY 循环），`data/nc/led-fatigue-test-a1s.nc` 已重新生成；流程在疲劳项内显式回零、查 `cover=1`、按本机 `config_get` 动态预检加工 Y 上限/软限位、`play` 带 `local_path` 强制上传本地 NC 覆盖 SD 旧文件。脚本 17 已原地更新至 v12（保留 `mk1_can`/`mk2_wp_repair`/`mk4_factory_defaults` 禁用状态与页面其它改动，原定义已备份）。专用补丁脚本 `data/update_a1s_atc_flow.py`（可 dry-run / 重跑）。

- **「机器编号」统一为 SN 末 7 位**：`mk4_model_info` 原来用 `(\d{6})\s*$` 提取 6 位到 `machine_code6` 并打印「机器编号（SN 末 6 位）」，与 `set_machine_name` 实际取末 7 位不一致；现统一改为 `(\d{7})\s*$` 提取 `machine_code7`（如 `0100017`）并断言校验，标签改为「机器编号（SN 末 7 位，与机器名一致）」，脚本 10 老的人工 6 位录入也同步改为自动从 SN 提取 7 位。已写库 scripts 17（v9）/13（v48）/16（v11）/14（v44）/10（v134），保留页面端其它改动（如脚本 17 复配项的禁用状态）。

- **按固件二进制核实改名后蓝牙/WiFi 生效机制并优化配网流程**：反汇编 A1S v0.0.13.0.0.9 ESP32-S3 应用镜像确认——蓝牙广播名（`MK_`+`wifi.machine_name`）只在开机 `BLUFI init finish`（`0x4201e7a7`）设置一次，`config-set`（`0x4202177c`）不触发重设，**改名后不是立马能搜到新蓝牙名，必须重启 ESP32（产线整机断电 5s 重上电）**；AP 热点名同样不会改配置即自动变，但可用 ESP32 自带 `ap disable` / `ap enable`（`0x4201a4a8`）**免断电**立即按当前 `wifi.machine_name` 重配热点。新增 `execute` 操作 `ble_scan`（电脑蓝牙轮询扫目标名，不依赖串口已重连，找不到返回 `found=False` 及附近 `nearby_names`）与 `softap_refresh`（USB/串口下重开热点免断电刷新 SSID，TCP 链路下拒绝防自断）；`ble_provision` 按 `device_address` 直连时回填传入的 `device_name` 且不做二次扫描。流程「机器命名」改为先 `softap_refresh` 再弹窗断电重启、重启后用 `ble_scan` 实证新广播名（防员工没断电假通过）；「蓝牙配网」配网前先 `ble_scan` 确认目标再按 MAC 直连；「WiFi 连接」加 `host_wifi_ap_info` 验证电脑扫到新热点并显式 `192.168.4.1:2222` 切 TCP。已同步 `src/data/testsystem.db` scripts 17（v7，`Makera A1S ATC机型功能初测`）/13（v47）/16（v10）全量与 14（v43）/10（v133）网络项局部（旧定义已备份）；仿真器同步建模 `active_ap_ssid`/`ap_enabled`/`ble_broadcast_name`，前端操作标签与 `docs/WIFI.md`/`docs/BLUFI.md` 已更新。

- **无线探针编号弹窗记录与同步**：`input` 动作新增 `input_mode: "text"` 文本输入框（支持带字母的探针激光刻字编号，如 `WP10112601P03157`；后端接口/校验、前端弹窗与流程编辑器同步支持），并支持可选 `label` 作为报告 `prints` 标签。已在配对（`mk2_wp_pair`）末尾加入 `wp_sn` 文本录入，自动以标签 `无线探针编号` 写入本项实测值与 `prints`（同步到报告、Hub 与 PDF/Excel 导出），并同步 `wp_id` 变量；已更新 `Makera A1S ATC机型功能初测`（id=17）以及 13/16/14/10/6/2 对应配对步骤。

- **按 A1S v0.0.13 固件二进制修正无线探针配对/充电/激光与探针地址规则**：①地址改为取 SN 的 R 后 7 位（批次 2 位取非零位 + 5 位序列号去一个 0）拼成 5 位（`0100017`→`10017`，`1000017`→`10017`），`probe_alloc` 台账撞号不共用（`mode` 为 `batch_serial_drop_zero`）；②`probe_pair` 先清滞留旧 `WP PAIR` 行再等本次窗口结果，配对提示对齐 Makera Studio「长按至绿灯快闪 → 点继续发 M471 → 等结果并做针尖按压/松开验证」；③充电改用协议操作 `probe_charge_test`，除立即回读 `C:` 外，接受 M841 后 `end charging` / M842 后 `start charging` 作为开关已动作的固件回执，消除满电 ≥4.1V 自动停充/低电 ≤3.6V 自动补开抢状态误判；④有线探针激光目视恢复 `M831/M832`（保持点亮直到人工确认），无线探针激光改用 `M494.0`（启动 1Hz 每秒补发约 120s）/`M494.2`（停补发）替代只发一次 `L` 的 `M472`；⑤激光模块 `laser_enter` 改用 `M321.2`（跳过裸 `M321` 附带的换刀与 `G92.5Z0` 偏移），模式项后刀号保持 T8888 直到目视项物理松刀。已同步更新数据库 scripts 13/16/17（旧定义自动备份）。

### 新增

- **测试收尾三道保险：收尾屏障（设备落定）、流程级运行收尾动作、编译提醒**（接口见 [API.md](API.md) 第 28 节）。固件串行处理指令，超时放弃等待不等于设备执行完了——测试项超时 / 失败 / 终止后上一条指令可能还在设备上跑，这时下发的收尾动作要么被忙态拦截不发、要么躺在固件接收缓冲里没有应答，后面的项跟着连环失败。① **收尾屏障**：测试项没通过（超时 / 断言失败 / 操作员终止 / 调试中止）时，收尾清理之前先等设备落定——只在固件确实不受理新指令时等（归零 HOME / 换刀脚本 TOOL 进行中，或上一条指令还没回 ok 且状态仍忙；主轴旋转、规划器排空期间的 Run 不等），默认最多 30 秒；等满仍忙先发 `abort` 再留 3 秒，操作员终止 / 调试中止时可升级为实时急停 `0x18` 让设备进 Alarm（测试失败不升级）。等待与升级的结论写进该测试项的打印（「设备落定」标签，报告可见），设备本来就空闲时只探测一次、不留痕。② **流程级运行收尾动作 `finish_actions`**：整场运行结束（通过 / 失败 / 终止 / 异常）后、关闭连接之前再执行一遍收尾动作，兜住测试项自己的收尾清理漏写、被设备忙拦住或没生效的情况。不写 = 流程里有 Carvera 测试项时默认**关主轴 M5 → 退出激光模式 M322 → 关外部输出 M852**（用第一个 Carvera 测试项的通讯项）；`"finish_actions": []` = 运行结束什么都不做；自定义列表逐条编辑（动作可带 `comm` 单独指定通讯项，禁交互弹窗，最多 20 条），执行前同样先过收尾屏障，每条单独限时 10 秒、单条失败不连坐，结果记在最后一个执行过的测试项的打印里（「运行收尾」标签）。只用本次运行已经建立的连接：运行没连上设备的通讯项不为收尾临时建连（动作记「未下发」）。流程编辑器元信息行新增「运行收尾」三档下拉（默认 / 自定义动作 / 不执行），自定义时在元信息行下方逐条编辑（样式同测试项的收尾清理动作）；v1 步骤式流程同样生效，Excel「流程信息」表新增「运行收尾动作」一行随表往返。③ **编译提醒**：`POST /api/scripts/validate`（终端与主服务端同路径）新增 `warnings`——Carvera 测试项里动作类指令（G0~G3 / 回零 / 设坐标 / Goto / 点动 / 开关量 M7xx、M8xx / 激光模式等）后面**紧跟读状态**（`status` / `diagnose` / `config_get` / `read_signals`）而中间没有等待动作（`wait_for` / `wait_motion` / `move` 等自带等待的操作、足够长的延时、人工弹窗）的位置逐条列出，文案以节点路径开头、可点击定位，**不阻断保存与发布**；上一个测试项结尾没等完的动作也会带到下一个兄弟测试项的开头。拿真实流程库的 11 份流程校准：共 12 条提醒，集中在老化流程「照明 / 风扇 / 集尘开关后立刻 diagnose」（真机回读滞后 0.1~0.5 秒，确实会读到旧值）；换刀 / 对刀 / `play` 这类驱动内部已等到完成的操作不误报。新增 `tests/test_lint_warnings.py`，`tests/test_cleanup_and_abort.py` 新增 12 例、`tests/test_carvera_protocol.py` 新增 13 例。**升级注意：需重启服务进程。含 Carvera 测试项的既有流程不用改，运行结束会多发三条收尾指令（M5 / M322 / M852）；不想让某条流程这么做，就在编辑器里把「运行收尾」选成「不执行」。M322 在设备本就不在激光模式时的真机应答尚未实测（仿真器回 ok）。**
- **摄像头抓图随报告上传 Hub、Hub 端画质指标与「摄像头统计」专项页（不改测试脚本与人工判定）**：`camera_snapshot` 保存的 `.jpg` 此前只留在终端本机、Hub 只能看到本地路径文本。① 运行收尾组包时把抓图读成 base64 放进运行包顶层 `images`（最多 24 张、单张 ≤10 MB、总量 ≤32 MB，写进发件箱 gzip 文件，断网补传不依赖本机原图还在）；除测试项 `actual` / 打印字典外，还能从流程已有的「摄像头图像已自动保存：…」print 文本里提取路径，抓图后再做人工输入覆盖 `actual` 也不会漏传第 6/6 项的图。另外 **`camera_view` 员工点确认时自动抓一帧保存**到 `<data_dir>/camera_images/<SN尾7位>_<item>.jpg` 并追加一条带 `snapshot` 路径的 print 供组包上传（抓帧函数直接走模块级 `capture_camera_snapshot`，不实例化/连接串口协议、不弹看图窗口、不改 `last_value` 与人工 0/1 判定结果；失败只记提示不影响测试项；抓帧耗时计入暂停预算不算测试超时；动作里设 `save_snapshot: false` 可单独关闭）。② Hub 在报告判重通过后把图片存到报告 JSON 旁的 `artifacts/reports/<stem>_images/` 并写 `index.json`（不改 `report_json` 与报告哈希，重复上行仍幂等；彻底删除连带删图片目录，补传历史到云端也带图）；新接口 `GET /api/reports/{report_no}/images/{filename}` 供图片（权限/回收站规则同报告详情），报告弹窗内嵌缩略图、点击看原图，`GET /api/reports/{report_no}` 新增 `images` 清单字段。③ **Hub 端画质指标**：新增 `image_quality.py`（新增基础依赖 `pillow`），图片在 Hub 入库时自动算清晰度（拉普拉斯方差）、亮度、均匀度、对比度、R/G、B/G 六项指标存进 `index.json` 与报告 `images[].quality`，**只统计不设限判卡、不改终端 `camera_snapshot` 返回值与执行器行为**。预留 numpy 扩展接口 `ImageAnalysisContext`（懒加载 `np_gray()`/`np_rgb()`）与 `register_metric_hook(name, hook, label=…)`：后期 FFT 条纹/模板匹配/倾角等 numpy 算法在 Hub 注册一次即可自动进入入库分析、索引与专项统计，无需改链路。④ Hub 统计路由新增 `GET /api/hub/stats/camera`，前端「数据」导航新增「摄像头统计」页（`/stats/camera`）：整组最终通过率/失败率/一次通过率 FPY（`attempts<=1` 且全过）与平均/P95 耗时、各步失败率/通过率/一次通过率/重试率/耗时对比（点选过滤）、各步画质指标均值与 P10/P90 分布（扩展指标自动成列）、通过率与 FPY 趋势、按工站/操作员/产品对比、失败抓图墙（附清晰度/亮度，可一键看原图或打开报告详情弹窗）。版本升至 `0.15.0`。
- **`execute` 新操作 `write_local_file`（Carvera）**：将标定文本结果写入本机 `data/x_calidata/` 目录下的指定 `.txt` 相对路径（支持按 `${sn}` 子目录归档，路径沙箱拒绝绝对路径/`..` 越界与非 `.txt` 文件，可用 `local_export_root` 指定根目录），返回 `{path, bytes}`。用于校准标定流程自动保存 M376 的 `Total Points` 数据到 `x_calidata.txt`，无需员工手动新建复制。标准 `execute` 动作，流程表格导入导出兼容。
- **主数据服务端的数据备份与维护（对齐终端）**：Hub 控制台「系统概览」新增**数据维护**区与接口——`GET / POST /api/hub/backup`、`GET /api/hub/backup/{name}/download`、`DELETE /api/hub/backup/{name}`（hub.db 在线备份 + 固件仓打成 zip，服务运行中即可，与终端同一个 BackupManager）、`POST /api/hub/maintenance/purge`（立即清理）；服务启动时与之后每 6 小时自动跑一轮维护：按看板设置 `aging_pass_keep_days` 清超期的老化通过轮次明细（该设置此前只有入口没有清理逻辑，现已真正生效）、清超期操作日志、按 `auto_backup` 等设置自动备份（默认每天一份、保留 7 份；备份 zip 里的库条目按角色记为 hub.db）。启动器新增 `--hub --restore <备份文件>`（恢复 hub 数据目录；终端备份与 hub 备份互不通用，恢复时按清单校验并明确提示）。云端不提供备份接口（多库目录按站点手工恢复）。
- **报告 PDF 本地归档**：系统设置新增 `report_save_dir`（默认 `reports`，留空关闭）——正式测试结束后把报告自动存成 PDF（reportlab 生成，中文用系统字体，可直接打印），按「产品型号_SN_完成时间.pdf」命名存进保存目录下的 PASS / FAIL 子目录，同秒重测追加 `-2`、`-3`；供产线留档与追溯，库里 report_json 仍是最完整的原始数据。PDF 归档只在终端生成，服务端 / 云端保存报告 JSON、不重复出 PDF。
- **烧录台任务级烧录选项**：烧录台每行的「参数」弹窗可按任务配置**擦除 / 校验 / 复位 / 超时**（不填全走默认），随任务存 `flash_jobs.options_json` 新列（老库启动自动迁移），提交时与默认值合并后原样下发，优先级高于通道配置的 `timeout_ms`。接口：`POST /api/flash-jobs` 的 items 与 `PUT /api/flash-bench` 的 rows 均新增 `options` 字段，任务对象与烧录台状态回读都带 `options`。
- **Hub 控制台通讯项目录**：主数据服务端新增通讯项目录管理页与接口（`GET / POST /api/comm-items`、`PUT / DELETE /api/comm-items/{name}`，写操作要「流程编排」权限）——登记自定义通讯项的名字 / 协议类型 / 显示名（不含端口等本机配置，端口仍在各终端的通讯配置页填），流程编辑器的通讯项下拉按它生成；目录页同时汇总内置协议项与各站点流程里引用过但未登记的通讯项。仍被流程引用的通讯项不能删除（409）。
- **固件部件可增删管理**：部件名单从代码里写死的 5 项改为存 settings（固件页「部件管理」弹窗维护）——添加、重命名（固件仓里引用该部件的版本条目一并更新）、删除（仍被固件引用时拒绝并提示先改这些固件的部件）。登记固件 / 上传固件的 `component` 按本机名单校验；固件仓筛选、登记弹窗、烧录台部件分组的下拉全部改为接口下发（`GET /api/firmware/components`，含各部件引用数）。Hub 下发固件的部件仍按本机名单过滤：名单里有的保留、没有的照旧按通用处理。新接口：`GET / POST /api/firmware/components`、`PUT / DELETE /api/firmware/components/{name}`（写操作记审计）；老库启动时自动补种默认 5 部件，不需要手工迁移。
- **单步调试按动作执行**：调试窗口新增「单步（动作）」按钮——只执行下一个动作就暂停；「单步」仍是执行整个测试项。停在测试项边界时点「单步（动作）」直接走第 1 个动作（不会多停一次），自动重试从第 1 个动作前重新暂停。暂停时列出当前测试项的动作，光标停在即将执行的动作上，已执行的动作直接显示结果摘要（变量值 / 设备应答 / 已等待等）；调试暂停的时间不计入测试项时限与耗时。断点列表可展开测试项给**单个动作**设断点，「继续」运行到动作断点前暂停；「只执行选中这一步 / 从选中步骤开始」可勾「逐动作暂停」。v1 / v2（含循环、并行分支）都支持。
- **流程编辑器四模式（列表 / 大纲 / 流程图 / JSON）**：恢复步骤列表与大纲编辑器并新增**流程图时间线**模式（v2 的默认方式：垂直时间线 + 分支泳道，点卡片就地编辑，复用大纲的全部字段编辑器；编译校验报错可点击定位到对应卡片；只读账号可浏览）。默认跟随流程格式（步骤式进列表、控制流进大纲），手动切换后本次会话内记住。简易 / 专家开关在流程图模式同样生效（头栏元信息行与大纲工具行各有一个，记同一个偏好）。
- **生产台「停止测试」按钮**：运行中明细表右上角可手动终止当前测试（新接口 `POST /api/test-runs/{run_id}/stop`）——与人工弹窗「终止测试」同一套终止机制：置粘性终止标记、唤醒待处理弹窗，正在执行的设备动作返回（或超时）后运行按“人为终止”判 FAIL 并照常生成报告。调试运行有自己的中止入口，不走这个接口。
- **新动作「探针地址分配」`probe_alloc`**：给 Carvera 无线探针自动分配配对地址——按 SN 后六位去前导零生成候选，查 `probe_addresses` 台账防重复（撞号自动换下一个候选）；地址写入变量供 M471 配对使用，分配明细可另存变量。Excel 表格暂不支持该动作。
- **测试流程 WiFi 断言与中段切链**：`execute` 新操作 `wifi_ap_info`（在设备 `wlan -e` 扫描结果里按名称找热点，返回 `rssi` 等信息）、`host_wifi_ap_info`（**电脑的无线网卡**扫描并按名称找热点，返回真实 dBm 的 `rssi`、`signal_pct`、`channel` 等——2026-12-22 真机实测**机器自己扫不到自己的热点**，断言机器热点信号强度改由电脑侧扫）与 `switch_transport`（测试中段把上位机链路从串口切到 WiFi TCP：host 留空先听 UDP 广播发现，切换后发一次状态探测验证；仿真链路只记录参数不切）。A1S 功能测试流程（id=13，v29）47 项为「机器自己扫描产线测试热点 `MakerA_Test` 并断言其信号强度（`wifi_ap_info`）→ 电脑连机器热点 → 中段切 WiFi」全自动（v28 的 47 项曾用电脑侧扫机器自身热点，2026-12-22 按用户要求改为机器侧扫测试热点）；仿真器 `wlan -e` 同步改为不含自身热点（首行是固件扫描状态行）。设备操作的必填参数取到 null（`${变量}` 未定义，如单步调试只跑本项）时明确报「缺少参数：…（引用的变量未定义）」，不再当成字符串 "None" 发给设备。
- **V1 Excel 导入导出**：步骤式流程可导出**详细格式**工作簿（一行一个动作，含「流程信息」「说明」两张表，`json:` 前缀与首尾空白等原样往返），编辑器头栏「导出 Excel」导当前草稿、流程「⋯」菜单导已保存版本；导入按表头有无「动作序号」列自动区分简易 / 详细格式。新接口 `POST /api/scripts/export-table`、`GET /api/scripts/{id}/export-table`，`POST /api/scripts/import-table` 支持详细格式。
- **烧录按需擦除与设备级启动门禁**：ESP 默认**按需擦**（写入命令自带扇区擦，省掉整片擦的 1~2 分钟高电流窗口；整片擦须在通道显式勾选 `full_erase`）；新增设备级门禁 `verify_boot`（ESP，默认开——读回 0x0 镜像头、magic ≠ 0xE9 判失败）与 `verify_device`（LPC，默认开——读回 0x0 向量表，且 `--read` 内联进主命令、失败自动回退单独读）。三层质量模型（写入必擦 / 回读必验 / 设备级门禁）见 [固件烧录说明 §4.1](FIRMWARE_FLASH.md)。
- **烧录超时统一解析**：请求级 `options.timeout_ms` > 通道/行配置 > 后端默认或按固件大小自动估算；**显式保存的值原样生效、不做静默钳制**，结果 `details` 带 `timeout_ms` 与 `timeout_source`。LPC 自动估算 `max(5min, 4min + 2s/KB)`，ESP stub 模式 `max(3min, 2min + 1s/32KB)`。
- **人工弹窗设备诊断参数可勾选**：测试项新增 `diagnostic_params`（诊断参数 key 数组，编辑器里可勾整个诊断状态 / 分组 / 单个参数，最多 64 项）——弹窗只显示并高亮勾选的参数；**不勾 = 弹窗不显示诊断区且后端不查询设备诊断**。
- **是 / 否按钮弹窗**：`input` 动作新增 `input_mode`（`yes_no` / `number` 显式指定；缺省 `auto` 按「范围恰好 0~1 + 无单位 + 提示以问号结尾」自动判断）——是非题弹窗直接显示「否 / 是」两个按钮（是记 1、否记 0），不用员工手输数字。
- **烧录台切页进度保持与进度优先布局**：工作台状态（工位绑定任务 `row_job_ids`、行参数、任务级选项）随程序持久化，烧录中切到其他页面再回来进度仍显示在原工位卡片上（不会掉进页面底部的「其他进行中任务」）；烧录信息卡默认收起、进度和结果直显在卡片上；全站页面适配窄屏 / 宽屏。
- **前端全页面自适应**：侧边栏窄屏自动收成图标栏、KPI 文案换行、栅格自适应等；流程编辑器高度撑满窗口。

### 变化

- **手动会话的只读查询不再被「设备忙」直接拒绝**：手动控制 / 设备诊断 / 机器配置页的只读查询（`status` / `diagnose` / `config_get` / `version` / `model` / `sn` / `list_files` / `wifi_ap_info` 等，见 `ManualCarveraSession.READ_OPS`）被另一条指令挡住时，现在**等它收尾再执行**（最多 30 秒，等满才报「设备忙：指令（…）仍在执行中，已等待 30 秒放弃本次 config_get；请等它完成后再读取」）；会改设备的指令（点动、加工、开关量、改 Config）照旧立即拒绝、不排队。文件传输期间（可能持续几分钟、读了也不应答）只读查询同样立即回 422「设备正在传输文件，暂不受理 …」。机器配置页逐键读取配上这一条，其它页面撞上归零 / 换刀时也不会再满屏「设备忙」。
- **Makera A1S 校准标定流程对齐 Excel 与真机/Studio 机制优化（scripts.id=15）**：新增更新脚本 `data/update_a1s_calibration_flow.py`（原地更新 id=15，写库前自动备份到 `data/backups/`、保留 `uid` 并 bump 版本，非破坏性不动 id=13/14/16；`--dry-run` 只编译校验）。严格按《MakeraA1S功能测试方案.xlsx》R11~R14、R17~R20、R27~R28 的指令与判据优化：① 精度测量方法修正——垂直度按原命令 `G91G1Z-50F200` 起止两点录表读数自动算差值判 ≤0.2mm；平行度改在负坐标安全起点做负向 250/180mm F1000 行程（旧脚本 `move(+250)`/`move(+180)` 从原点附近直冲正软限位），判 ≤0.2mm；归零重复与回差判 ≤0.015mm 不变，回差从安全起点温和往返回起点后录带符号读数自动取绝对值；主轴 200 转跳动判据移到停主轴、Z 升回 +40 之后执行；探针 5 次精度严格 HOME→首次 Calibrate→设 Z=0→5×Calibrate 取 TLO 极差 ≤0.02mm；② 标定闭环——`set_work_origin` 改传回读的 `anchor1_x/y`（G10 L2 是写 G54 机械偏移，旧传 0,0 设到了机械零点），Anchor1 标定 Apply 重启后自动回读并回 Anchor1 验证到位，不再手抄坐标；AutoLevel 5×5 按 Anchor1 动态算起点偏移使落点全部落在安全行程与 140mm 工作 Y 区（旧 `A380B280` 会越过 X/Y 上限 0），前后加间隙位抬 Z；M376 严格用 Excel 裸命令（已查证 12-20 一秒返回记录当时跑的是仿真器 `Z1SIM0001` 而非真机），自动提取 `M376 Total Points` 经新操作 `write_local_file` 写入 `data/x_calidata/<SN>/x_calidata.txt` 与 `x_calidata.txt`（补齐 Excel 第 6 条留档），复检按原 ±0.03mm 判并自动往返供看表；③ 换刀与工装安全——去掉无后续用途的 LED 残留装刀步 `mk2_led_tool`、补入 Excel R17 后侧 USB 充电 `mk4_usb_charge`（仍 41 项），每次换刀前先回间隙位、M490 后等 Idle 并标刀号；旋转轴后提示确认/移开 4 轴工装，AutoLevel 前撤大理石量块与表架，收尾先松刀取 T0 探针再拆 5 轴驱动装钣金；④ 阻挡恢复与出厂默认——X+/Y+/Z- 阻挡改低速 G1 触发、按 H 码精确匹配（排除软限位 10），撤阻挡后按 `Kernel.h` 对 21~24 需 reset 的要求执行 `reset`（sleep 4.5s 避开 3s 延迟重启窗口）并重新 `$H` 回零；R27 按 Excel 用 `config_default` 保存当前标定配置到 DEFAULT 且校验 Anchor1 不变（不照搬功能初测副本的 `config_restore`，避免用旧默认文件冲掉刚标定的 Anchor1）；⑤ 交互风格对齐初测副本——信号基线翻转自动判，纯感官/外观/目视项改 `yes_no` 按钮，不再手填 1/0。协议层新增 `write_local_file` 与 `move_machine`（绝对机械坐标到位、到位免发零位移指令、内置 X/Y/Z 软限位目标预检）两个操作，并给 `_wait_atc_done` 加 Done ATC 后短尾帧错误吸收（防 `Aborted by halt`/`ERROR: No tool or probe tool!` 滞留污染下一指令）。测试 `tests/test_a1s_calibration_flow_update.py`（含 41 项全流程仿真真跑与写库幂等/备份测试）。**升级注意：首次需重启 8000 服务加载 `protocols.py` 新操作；后续纯流程调整写库即生效。**
- **全流程等待轮询提速与风扇/主轴可感知保持**：固件 `?`/`diagnose` 应答本身为毫秒级，`wait_for` 命中即提前返回，30s 只是等不到时的失败上限。原驱动每次轮询前都调用 `_drain_stale_frames` 阻塞读 20ms，叠加 200ms 级 sleep 使采样周期拖到 ~250ms；现 `_request` 增加 `drain` 开关与 `_drain_quick`（只收已到达字节、单次 1ms 最多 3 轮且照常记录异步事件），`wait_for` 连续采样只在首轮及异常后做完整清理，默认轮询间隔 `poll_ms` 100→40、最小间隔 20→10ms；流程 `transform_flow` 末尾新增 `_optimize_waits` 全局收敛全部测试项（含底稿未重写步骤）：`poll_ms` 统一 ≤50ms（诊断信号 ≤30ms），已就位的信号/状态等待超时 30s/20s 收到 10s，主轴惯性停转与探针 RF 电压保留 25s 余量（达标立即提前返回），全流程不再有任何 30000ms 的 `wait_for`/`wait_motion`。物理旋转/风道项新增可感知保持：主轴风扇、电源/集尘风扇、机舱风扇一次准备提示后按「50% 保持 5s → 停 2s 间歇 → 100% 保持 6s → 关闭」自动节拍运行并回读断言；M7 吹气开保持 3s 再关（原开几毫秒即关）；蜂鸣器开保持 1.5s；主轴 5000/10000/20000 档转速稳定后各保持 5s 再停、24000 档保持 10s（档位间原有 ≤50rpm 停转等待），全部纯自动计时、保持段不加弹窗；修复 v6 24000 项 `set meas_24k_time` 误写未定义 `${sp.stable_s}`（实际 save_as 为 `mk2_spindle_24k_sp`）且排在保持 sleep 后的 bug——现在 `set` 引用与 `spindle_speed` 实际 `save_as` 一致并放在保持前，计时前显式核验起步转速 `≤50 rpm`（`start_rpm` 也断言在 0~50），`meas_24k_time = stable_s` 按 `0~180s`（方案 3 分钟以内）判定并打印起始转速/首达区间 `first_ms`/稳定完成 `stable_ms`/抖动，且将 `mk2_spindle_5k`、`mk2_spindle_24k` 纳入仿真端到端测试防回归。驱动快清优化需重启 8000 服务加载；流程节拍与超时收敛写库即生效。
- **主按钮弹窗诊断信号纠正**：固件 `diagnose` 的 `I:`（`diagnose.estop`）来自 `MainButton` 模块里独立的 `e_stop` 急停引脚，不是主按钮按压电平（主按钮 `main_button` 引脚未通过 PublicData 导出）；短按主按钮的真实上报是 `status.state=Alarm` 且 `status.halt_reason=1`（`H:1`，枚举 `MANUAL=1`，Makera Studio 标签 `Halt Manually`，急停为 `H:13 / E_STOP`）。流程 `mk1_main_button` 此前 `diagnostic_params` 错勾 `monitor:estop` 导致弹窗高亮急停，现改为前端诊断目录新增的 `monitor:main_button_halt`（主按钮停机信号 H:1）、`monitor:alarm_state`（Alarm 告警状态）、`info:halt_reason`（停机原因码 H），判定改为主按钮短按提示（防长按休眠）→ 等 `Alarm` + 断言 `H=1` + 主轴降至 ≤50 rpm + 急停 `I` 保持 0 作交叉区分；`H=1` 中文标签由易混的「手动急停」改为「主按钮手动停机(MANUAL)」。
- **Makera A1S 功能初测（副本）与无线探针配对/充电可靠性修复**：更新脚本 `data/update_a1s_initial_flow.py` 默认以 id=13 为底稿生成/更新独立流程「Makera A1S 功能初测（副本）」（不覆盖原流程，`--in-place` 才原地更新）。修复探针配对三类根因：①地址 `10019=0x2723` 等低/高字节含 `0x23('#')` 的地址会让 CC2530 接收端 `S` 改址状态机提前收尾并丢弃整条改址命令（主板本地 `probe_addr` 仍被 M470 改掉、`get wp` 假成功）——`probe_alloc` 现排除 `0x0A/0x0D/0x23` 字节与 `0/0xFFFF`，SN 后六位无去零候选时按 SN 哈希派生安全候选、台账里的旧不安全地址自动换新，正常测试不再弹人工地址输入；②旧提示「先长按 10s 再点继续发 M471」顺序与 Studio/官方相反，现改为按住探针不松手→点继续立即开 M471 窗口→继续按住到慢闪/本项通过；③ `probe_address(verify_receiver=True)` 除 `get wp` 外还等接收端 `S` 落盘后异步回报的 `WP power` 地址一致才通过（协议层在 `_note_rx_frame` 缓存被轮询/滞留帧清理跳过的 `WP power` 与 `VCAL` 行）。流程侧：M841/M842 后立即双采样用 `calc` 求和判定充电开关以避开 3.6/4.1V 自动滞环抢状态，电压范围改 2.5~4.2V 且末尾恢复 M841 开充电；删除全部常规 `judge_*` 填 1/0 输入与手抄读数，改为信号先验基线再两段自动判定、异响项主轴旋转中提示检查、有线探针激光改 M494.1/2、标定用新操作 `vcal_wait` 自动等 `VCAL succeeded`、固件版本断言改查升级后变量 `fw_ver_new`、机器命名自动 `config_set`；每次换刀均有松刀前扶稳提示与装刀名称/装法提示，激光模块按 T8888 管理。仿真器补齐 `M470` 后 `WP power` 异步回报建模。追加优化：主轴转速测试直接沿用松夹刀测试留下的钨钢棒 T1（`mk2_spindle_tool` 不再松/换刀，仅提示确认夹持与避让）；激光刀号闭环（固件 M322 退出激光模式不改 `active_tool`）：`mk4_laser_mode` 退出激光模式后先把刀号标 T-1 避免残留 T8888，`mk4_laser_visual` 先验 `laser.test=0`/`laser.mode=0` 再 M490.2 松刀、标 T-1、提示取下激光模块并 fresh status 复核 `laser.mode=0`、`laser.test=0`（刀号已验 T-1）；LED 疲劳前 `mk2_led_tool` 恢复装夹测试刀 T1 并核验刀号=1 且 `laser.mode=0`（不得空刀/激光刀号跑疲劳），`mk2_led_fatigue` 默认直读 SD 预置 `/sd/gcodes/led-fatigue-test-a1s.nc`（不中途 `local_path` 上传——真机 17:26 记录中上传阶段 60s 超时两次），收尾 `mk4_finish_install` 恢复提示松刀取下 T1 后再拆装钣金；集尘器扩展输出由脚本自动 `M331.0`/`M332.0` 测 Auto 标志并退出（防 Auto 残留联动后续主轴），机舱风扇改用 `machine_fan_on/off` + `machinefan.power` 回读，开机预检先提示确认上盖/急停再断言，`mk4_laser_mode` 纯自动零弹窗，`config_restore` 前不再调 `config_default` 覆盖 SD 卡出厂默认文件。**升级注意：首次应用需重启 8000 服务进程加载 `protocols.py`/`executor.py` 改动；后续纯流程迭代写库即生效。**
- **Makera A1S 功能初测流程与上传协议修复（scripts.id=13）**：补齐松/夹刀后等 Idle、刀号轮询、装回滤芯恢复、config_restore 后等 Idle 与 VCalStart（先 G21+fresh status+Idle，后等运动结束回 Idle 再查 VCalStatus）等完成等待；探针配对增加配对后 3s 退出窗口等待、地址回读与「按住→确认→松开」两段触发确认，并新增 `mk2_wp_repair`「已配对探针重新配对」步骤；激光测试功率调到 5%（按基准弱光自动算 M325 倍率并回读验证、结束恢复 M325 S100），激光最后一项末尾先 M490.2 松刀并等 Idle 再弹窗提示取下激光模块；`upload_file` 修复为官方 ESP32 上传序列（先发 **`0xB0` 启动帧 + ASCII 负载 `"upload <路径>"`**，再 `0xB1` MD5 ↔ `0xB2` 摘要 ↔ 默认 8192 数据帧，支持设备回 `0xB1` 重索要 MD5 与 `0xB0` 超时回退 `0xA2`，超时错误附带当前阶段与设备原文），仿真器同步支持 `0xB0` 启动帧；LED 灯条疲劳改用新生成的 `led-fatigue-test-a1s.nc`（G53 机械坐标微幅方环、主轴不转、真机实测持续 Run，已预传至 SD 卡直接 `play` 无需重启服务），2 分钟分 6 次采样断言 `Run`，观测后先 `send abort` 等回 Idle（60s 排空上限，覆盖固件 `Wait` 排空期）再 `check_led off`、弹窗判定。更新脚本 `data/update_a1s_initial_flow.py`。
- **蓝牙配网扫描识别 A1S 广播名**：设备名前缀在 `MK_`、`MAKERA_Z1_` 之外新增 `Makera`（大小写不敏感）。v0.0.13 固件广播名 = `MK_` + config `wifi.machine_name`（产线机器名 `Makera-A1SATC-0100017` 在 Windows 蓝牙列表显示为 `MK_Makera-A1SATC-0100017`），未配置时回退默认名；指定 `device_name` 按「广播名 = 目标名或以目标名结尾」匹配（目标填配置机器名、不带 `MK_` 即可），扫描不到时失败消息带上目标名与广播名构成。真机踩坑全记录与标准化说明见 [蓝牙配网标准化文档](BLUFI.md)。
- 调试命令 `POST /api/test-runs/{run_id}/debug` 新增 `step_action`；开始调试 `debug` 载荷新增 `step_unit`（`item` 按测试项 / `action` 按动作）与 `action_breakpoints`（`节点ID#动作序号`，仅断点模式）。运行详情 `debug` 新增 `paused_action` / `step_unit` / `pausable` / `action_breakpoints` / `actions_at` / `actions` / `action_results`；`actions`（当前测试项的动作列表，流程内容）只带给有「流程编排」权限的账号。
- `input` 动作新增 `optional_if_set`（变量已有值时跳过弹窗——复测沿用上一次的值，只有自动取不到才让员工补录）。
- 生产页测试项列表**始终显示流程的全部项目**：开始时即按脚本登记全部 PENDING，运行结束或终止后未执行的项按「待测」补齐（v2 循环 / 并行动态产生的项在执行到时追加）；工站下拉按当前产品过滤（只列归属当前产品与通用工站）。生产页去掉顶部概览条，运行明细表定高、「测试辅助信息」折叠条固定页底。
- 内置 Carvera 信号目录 80 → **83 个**（`GET /api/comm-items/{name}/signals`）。
- 内置仿真器对齐固件 SpindleControl：`M331.0`（vacuum_mode）下 `M3` / `M5` 联动自动外部输出的开 / 关，状态帧 S 段第 4 位归位（第 9 位真机写死 0），与 A1S v0.0.13 行为一致。
- 单步调试弹窗重排：940px 双栏（左列测试项进度、右列动作列表 +「动作输出」区——默认跟随最新执行完的动作，点已执行行固定回看），变量快照与打印输出合并为底部页签。
- **手动控制页重排 + 3D 机床模型按机床行业标准坐标系重做**：手动控制页改为「顶部机器状态条 → 左栏坐标 DRO 与点动 / 中栏 3D 机床模型 / 右栏指令分组与状态格 → 底部指令终端与执行日志」的一屏布局（窄屏自动上下堆叠，不再是一叠卡片），连接卡改为未连接时盖在 3D 视图上的浮层（已连接后点状态条的连接标签打开）。3D 模型按 Makera A1S ATC 实机重做（悬臂机架、蓝色半透明罩与前门、暗蓝主轴滑块、黑色 T 槽台面、随工作台进出的 TOOLLOCKER 12+1 刀库），**坐标系改为机床行业标准（右手笛卡尔，ISO 841）**：红 X / 绿 Y / 蓝 Z 三轴与机床原点 G53 固定在机床空间的右上后角 + Z 顶，行程域为负（X −302~0 · Y −212~0 · Z −121~0，与固件软限位一致），工件原点 G54 三角架随工作台移动；X / Z 联动刀架与主轴、Y 联动工作台（含刀库），工作台伸出前门时前门自动打开。点动方向按标准标注：**+Y = 工作台前进（向操作者）**——编程坐标是“刀具相对工件”，A1S 的 Y 轴动的是工作台；步距改为 0.01 / 0.1 / 1 / 10 / 100 mm 并新增「连续」（按住持续移动，按进给速度分段走、松开即停），坐标刷新 2 秒 → 0.8 秒。右栏成对的开关指令（主轴 / 照明 / 吹气 / 集尘 / 外部输出 / 机舱风扇 / 蜂鸣器等）合并为一个切换按钮，状态点优先取设备回读。内置仿真的三轴软限位同步改为 A1S 固件值 302 / 212 / 121（原 240 / 180 / 80），点动到限位时 3D 模型与仿真器一致停在限位上。3D 画布改为按 CSS 像素设置视口，高分屏（125% / 150% 缩放）下模型不再被放大裁切。
- **3D 机床模型精细建模 + 刀路联动增强**：模型继续全部用代码生成、不依赖外部模型文件，几何与材质整体升级——旋转成型的主轴鼻与滚花夹头螺母、带螺旋刃纹与描边的立铣刀（刀尖朝下竖直装在主轴下，暗背景里也看得出）、整条挤出的 5 道 T 槽型材台面、带倒角的机架 / 端板 / 支撑座与拖链节、六角螺栓 / 通风格栅 / 顶盖铭牌与电源键 / 门把手等细节，程序化木纹 / 波纹管 / 刃纹贴图，PBR 材质与程序化柔光箱环境光照；渲染链改为「MSAA 渲染目标 → GTAO 环境光遮蔽 → 输出」，电脑吃力时按帧时间自动降级（先关遮蔽，再退回直接渲染）。刀路轨迹加粗并画在工件零平面上方（吃刀多深都看得见），机器运行 / 点动 / 回零期间坐标刷新 0.8 秒 → 约 0.25 秒；新增「▶ 演示刀路」按钮，没有机器也能在模型里走一段示例刀路（外轮廓 → 内轮廓 → 圆，不下发设备，发任何点动或指令即退出）。

### 修复

- **机器配置标签整页「读取失败：设备忙」+ 设备诊断标签精简**：机器配置页此前一次并发下发全部 57 个 `config_get`，而后端手动会话是单锁、设备忙时直接拒绝不排队，只有抢到锁的极少数请求成功，其余全部报「设备忙：指令（config_get）仍在执行中，已拦截本次 config_get」（隔离实例 + 内置仿真复现：并发 57 条 → 0 成功 / 55 被拒）。现在整页取值改为**逐键顺序下发**（断开或点「重新读取」时旧轮次读完当前键即停），读到的值即时上屏、工具栏按钮显示「读取中 n/57」，读取期间已手工改过的键不被覆盖（57 键仿真实测约 3 秒）。同时「设备诊断」标签去掉与手动控制重复的机器状态卡和页头简介（运行状态 / 刀具 / 主轴 / 探针电压仍在「手动控制」标签顶部的状态条）。纯前端改动，刷新页面即生效。
- **修复终端换 token 后不重新握手就推数据，Hub 补传时审计重复计数**：Hub 重置某台终端的 token 后设备处于「已解绑」状态，要靠握手重新绑定 device_id；管理员把新 token 手工填回「数据同步」页时，终端上一轮握手往往还没过 60 秒有效期，后台线程直接拿新 token 推数据，Hub 只能按设备行号（`row-N`）记这些审计 / 扫码记录，之后重新握手绑定 device_id，再补传（断网重试、`backfill-data` 重置游标）同一条就成了另一条。现握手缓存只对「握过的那组地址 + token」有效，换 token 或地址后下一轮先重新握手再推数据（改同步间隔等无关配置不受影响）。
- **修复 Hub「云端上报」页主数据游标永远显示落后**：v0.14 起固件与终端账号的变更不再上报云端，游标只推进会上报的实体；但 `GET /api/hub/uplink` 的 `master_latest` 仍按全部变更取最大版本，最后几条变更恰好是固件 / 账号时页面会一直标着「游标落后」（实际早已追平）。现 `master_latest` 与游标同口径（只数产品 / 工站 / 流程 / 维修），两者相等即已追平；上报逻辑与 `pending_relay` 的返回值不变。
- **蓝牙连接报错不再甩英文原文，配网连接失败也不再中断整场测试**：现场测蓝牙时提示 `Could not get GATT services: Unreachable`——这是 bleak（Windows 蓝牙栈）的原生报错。`connect()` 先扫广播，没扫到报 `Device with address … was not found`（地址错 / 设备没在广播）；扫到了才建链并读 GATT 服务，这一步失败 Windows 回 `Unreachable`，含义是「地址对、设备在广播，但电脑此刻连不上它」（信号弱到收得到广播、建不了链；设备正被手机 App 或另一台终端连着；设备刚重启或上一条连接刚断开；电脑蓝牙适配器异常），不是配置错。现在：① 蓝牙配网的连接失败一律翻译成带排查方向的中文（没扫到广播 / 扫得到但连不上 / 连接超时 / 其它），`Unreachable` 隔 2 秒自动重试 2 次（进度写进测试项 message，重试时间计入配网总预算）；② **修复配网连接失败会中断整场运行**——此前 bleak 原生异常一路外泄到运行外壳，整场运行被标「测试执行异常：…」、后续未测项全部记 FAIL 且不弹重测；现在配网过程中蓝牙链路的任何异常都只判本测试项失败，照常走重试 / 失败询问，后续项继续测；③ 通讯配置页「蓝牙 BLE」通讯项的「测试连接」与收发报错同样中文化（原来只在英文原文前加「BLE 通讯失败：」，超时则只剩一个空文案）。接口路径与字段不变。`tests/test_blufi_provision.py` 新增 12 项（假 bleak 覆盖四类报错、重试成功 / 重试用尽、链路异常后整场运行继续执行）；排查表见 [蓝牙配网标准化文档](BLUFI.md) §4。版本号升至 `0.15.1`。**升级注意：需重启服务进程加载 `blufi.py` / `executor.py` / `protocols.py`。**
- **数据目录不可写时启动直接说明原因，不再甩一屏调用栈**：发布包被放进 `C:\Program Files` 又以普通权限双击启动时，`hub-data\`（数据库、固件仓、日志都在里面）对进程只读——以前日志文件打不开只给一条警告，随后在 uvicorn 的 lifespan 里建表失败退出，控制台打出一百多行调用栈，真正的原因（`sqlite3.OperationalError: unable to open database file`）在最后一行，默认窗口高度下看不到。现在终端 / Hub / 云端三种角色启动前都先探测数据目录可写（建目录 + 写探针文件），不可写就列出处理办法后退出（退出码 1）：把发布包拷到当前用户可写的普通目录（推荐）、右键启动脚本以管理员身份运行、或用 `--data-dir` / 配置文件 `[paths] data_dir` 把数据目录指到可写位置（新目录是空库，原数据要自己拷过去）。`--check` 自检的「数据目录可读写」一项复用同一个探测。
- **服务窗口还开着却突然谁也连不上（网卡地址变化后不再接受连接）**：现场 Hub 的控制台先出现 `Task exception was never retrieved`，紧接着 `Accept failed on a socket` + `OSError: [WinError 64] 指定的网络名不再可用`，此后所有终端都「连接异常」、连接超时，只能重启服务。原因是这台电脑的网卡地址变了（DHCP 换址、Wi-Fi 重连、睡眠唤醒、虚拟网卡增减）：Windows 上 Python 默认的 Proactor 事件循环在 `0.0.0.0` 上一直挂着一个 AcceptEx，网卡一变它就报这个错，3.12 的 asyncio 随即把监听套接字关掉且不再重开——进程和窗口都还在，但从此不再接受任何连接（CPython gh-93821，3.14.11 / 3.15.3 起才修，3.12 / 3.13 没有）。现在 Windows 上终端 / Hub / 云端三种角色的服务都改用 Selector 事件循环（`uvicorn.Config(loop="testsystem:selector_loop")`，Linux / macOS 不变）：没有挂着的 accept，监听套接字不随网卡变化失效。注意 Hub 地址本身在 DHCP 下漂移的问题不归这里管，仍要在路由器上给 Hub 机做地址保留（见 [无云部署手册](DEPLOY_NO_CLOUD.md) 5.1），预置的 4 份终端配置里「自动发现」那条注释也改成了与实际行为一致：配置文件里写了 `url` 就以它为准，Hub 换 IP 后终端不会自己找回去。排障表同步补了这一条（[HUB_DEPLOY.md](HUB_DEPLOY.md) 第 9 节）。随 0.15.1 发布。**升级注意：需重启服务进程后生效。**
- **pyOCD 烧录 STM32G4 报「Target type stm32g431vbtx not recognized」**：pyOCD 内置器件表只有 STM32F1/F4/F7/H7/L0/L4 等 18 个 STM32 型号、没有 STM32G4，`target` 填 `STM32G431VBTx`（或系列名 `STM32`）必然认不出。现在 `vendor/cmsis_pack/` 随包分发官方 `Keil.STM32G4xx_DFP.2.2.0.pack`（Apache-2.0 + BSD-3，Windows 发布包携带），pyOCD 后端烧录前/「测试连接」时自动从随包器件包（或通道 `pack` 指定的 .pack 文件/目录）寄存器件，不联网、不依赖 pyOCD 在线索引，`target` 大小写不敏感；认不出时直接列出名称相近的可用器件（不再只丢一句 `pyocd list --targets`），且在建会话前拦住。顺带：pyOCD 回读校验扩展到 `.hex/.elf`（按文件内各数据段地址逐块比对，`details.verified=false` 的场景不再限于 bin）；运行期错误（`Target not detected` 等）补中文现场处置提示；任务 `details` 新增 `target_part` / `target_source` / `verified_bytes`。
- **3D 模型「回不到正中」与刀具看不清**：取景改为按画布尺寸与工具条 / 图例的遮挡自动计算（模型落在两者正中），新增「⟲ 回正」按钮与双击回正；「跟随刀尖」从持续把镜头拉向刀尖改为软跟随（只在刀尖快出画面时挪镜头，关掉即回正）。3D 画布里的坐标读数从刀尖旁的浮标改为固定在工具条下方右侧，工件原点标签移到工件外侧，不再盖住刀具与刀路。
- 设备诊断页「机器状态」从一项一行的大卡片改成一行紧凑状态条（运行状态与进度 / 刀具 / 主轴 / 进给倍率 / 激光 / 探针电压并排，窄屏自动折行），原始 JSON 收进按钮；探针电压为 0 时显示「无数据」并提示原因（机器上报 `W:0.00` = 控制器开机以来没收到无线探针的电压上报，不是测到 0 V；按 Makera 官方排障首要原因是探针没和这台机器配对，悬停「无数据」可看 10 秒自查步骤——充电黄灯、按探针尖端看「状态监测 → 探针」、不行就重新配对）。
- 3D 模型的 TOOLLOCKER 刀库改成台面后沿一排 13 个**直立**的刀柄座（刀柄从座顶竖直伸出，无线探针立在最右一座），不再是一块横躺的背板造型，前视 / 俯视 / 等轴测下都看得出是一排立着的刀。
- **蓝牙配网真机联调三项修复（A1S v0.0.13.0.0.9 真机抓帧定位）**：① 发送帧序号从 0x00 起逐帧递增（设备严格校验期望序列号，首帧 0x01 会报「序列号错误 ESP_BLUFI_SEQUENCE_ERROR」）；② 分片语义改为 esp-idf 原版实现——设备对**每个**分片帧都跳过数据区前 2 字节（首帧 = 总长小端 2 字节、中间帧 = 剩余长度占位），尾帧不带分片位、原样拼接，累计 == 总长才派发（《通讯规约》4.2.2「中间分片仅含数据内容」与固件实现不符），中间帧缺占位会让 DH 参数长度差 2 字节报「数据格式错误」；③ DH 安全协商默认改用 **1024 位**——设备 DHM 模数上限 128 字节，2048 位被设备以「DH 参数错误」拒绝（规约写 2048 位与固件不符）。修复后真机全链路验证通过（扫描 → 协商 → 加密下发 → 触发连接 → 状态轮询）。
- **蓝牙配网在真机上报「帧数据长度 513 超过 1 字节上限」**：真机 BLE MTU 可协商到 517，分片按 MTU 算出每片 511，首片再加 2 字节总长前缀就超过 BluFi 帧的 1 字节 Data Length 上限（255）被拒发；分片上限现在统一钳到 253，DH 安全协商等大数据包在大 MTU 下正常分片收发。
- 单步调试开始后立刻中止（例如开始调试后马上关掉调试窗口）可能让运行永远停在第一个暂停点上、一直占着工位：中止检查与“标记暂停”现在在同一把锁里完成。
- 报告收尾的后台投递（PDF 归档 / MES 上传）不再误标「报告生成失败」：定稿与报告生成仍然同步完成，归档与上传改投独立线程池异步执行，写盘失败只记日志不污染运行状态。
- 一轮全量业务测试修复：play 静默成功的超时误报、`calc` 表达式安全求值、流程执行时限在人工等待时的扣除、执行台工站过滤等。
- **终端「调试模式」+ 新终端同步默认关闭（测试环境与生产数据分离，见 [DEV_DEBUG.md](DEV_DEBUG.md)）**：① 系统设置新增**调试模式**开关（仅管理员可切，工程师可读）：开着时同步后台线程与自动查找强制停用、运行收尾**不进同步发件箱**（切回正式模式也不会把调试期间攒的数据补传上去），页面顶部常显调试横幅、数据同步页显示提示、「测试连接」返回明确原因；接口：`GET/PUT /api/settings` 新增 `debug_mode`（仅管理员可写）、`GET /api/health` 与 `GET /api/hub/status` 返回 `debug_mode`。测试工程师拿终端调真机/调脚本时打开它，数据只落本机数据目录，不会上行到生产主服务端。② **新装的终端默认不同步、也不自动查找**（`DEFAULT_HUB_CONFIG` 的 `enabled`/`discovery` 默认 False）：此前新终端默认启用同步并自动查找，落在产线局域网里会自己连上生产主服务端；现在要接主服务端的终端由管理员在「数据同步」页显式开启，接入包用 `testsystem.conf` 的 `[hub]` 段预置地址的流程不变（写了地址启动时仍自动启用）。**升级注意：还没保存过同步配置的终端升级后停在「未启用」，接入生产主服务端要管理员显式开启；已保存过同步配置的终端不受影响。**新增 `tests/test_debug_mode.py`（默认值 / 权限 / 同步停用 / 运行不入队对照用例）。

---

## 0.14.0（2026-12-26）

### 新增

- **同工站多终端并发接入**：同一业务工站（如 001）下多台电脑各自独立 `device_id`/`token` 同时接入 Hub，互不挤下线；`devices` 站点工站唯一索引改普通索引，`device_status` / `device_activity` / `audit_logs` / `scan_events` 主键按设备隔离（v7 迁移保留历史数据），心跳在线与稼动按设备分行、工站汇总口径不变。Hub「终端管理」页可按台停用 / 重置 token。
- **账号权限双向同步**：Hub 新增终端账号 `terminal_accounts` 与 CRUD / 快照接口及 `changes` 的 `user` 实体下发（含 PBKDF2 哈希，终端断网可用 Hub 口令登录；改密 / 停用递增会话版本让旧会话失效）；Hub 账号页新增「终端登录账号 / 控制台账号」双页签。
- **SN 集中判定**：SN 格式本机校验；已测 SN（合格 / 复测次数）与在测占用由 Hub 集中判定，开测原子租约预占（claim / 心跳续约 / 上传报告自动释放 / TTL 到期解锁）；未接 Hub 时按 `sn_offline_policy`（local / allow / forbid）终端可配。
- **固件双向同步**：固件支持终端上传 Hub 再分发各机与版本指针同步；流程 `firmware_upgrade` 引用的固件纳入自动拉取。

### 变化

- 流程脚本与产品 / 工站主数据的同步冲突处理改为 **merge_latest（按 `updated_at` 最新修改优先自动收敛）**：流程版本自动递增留档（`flow_versions`），收敛后分发到落后终端；此前「服务端为准 + 手工处理冲突」。通讯配置保持终端本地管理，不锁定不下发覆盖。

### 升级注意

- 需重启服务进程；Hub 库含 v7 结构迁移（首启自动执行）。
- 产线包预置 Hub 固件 blob 与干净 hub 库、对齐终端种子库 `hub_revision` 并清空旧 `sync_outbox` / 游标，避免首连反推旧快照。

## 0.13.2（2026-12-26）

### 新增

- Carvera 新流程动作 `upload_tfcard_bundle`：zip 安全解压、递归建目录、同名直接覆盖上传到 `/sd`，并核对文件数与总字节数；ATC 初测的固件升级步骤改为上传 A1SATC 整份 TF 卡 55 个文件后 reset 重启、回零并复核版本（步骤超时 30 分钟）。

### 变化

- 固件条目归属改为 `05-MA_A1S`、部件为「整机」；`DEFAULT_FIRMWARE_COMPONENTS` 与种子库 `firmware_components` 加入「整机」；移除旧单文件 VCalInput 登记，干净种子库写入脚本 23 同步更新。

## 0.13.1（2026-12-26）

### 变化

- `security.login_hints` 缺省改为 **false**（终端与 Hub 一致）：不再向未登录的浏览器下发初始账号明文与快捷填充；产线预置配置与示例配置、部署文档显式写 `login_hints = false`。

### 升级注意

- 首次调试/培训需要明文提示的场合，在配置里显式打开 `login_hints`。

## 0.13.0（2026-12-25）

### 新增

- 产线正式包与 CI Release 注入：`build.py` 支持 `--line-deploy` 注入干净 Hub 主库与 001~004 工站预置配置，并接入 tag CI 打包流程；跟踪 `src/data` 下 NC 文件与在线升级固件包，保证 CI 干净检出注入的终端数据完整。

---

## 0.12.0（2026-12-16）

### 新增

- **设备操控三合一页**：手动控制 / 设备诊断 / 机器配置合并为「设备操控」页三标签（`/device?tab=…`，`/manual` 与 `/diagnostics` 旧路径重定向，老书签不断链）；三标签共享同一设备连接，页内切换不断开、离开才释放。新增「机器配置」标签：读写设备 SD 卡 `config.txt`，键目录与官方控制器 `config_ca1.json` 同源（基础 11 键 + 高级 56 键 + 恢复），改过的键标「未应用」逐键 `config-set` 写回、失败键单独提示。
- **固件仓版本化**：固件以文件名为身份做版本管理——内容寻址存 `blobs/<sha256><扩展名>`（同内容去重），同名重新登记 = 新增版本条目，`active` 为当前版本并可回滚（新接口 `POST /api/firmware/{entry_id}/activate`）；「名称@版本」钉住引用（校验 / 删除 / 烧录），烧录任务提交即钉住 `firmware_id`（排队期间换版本 / 切当前版本不偷换这一单）。固件页改版（一行一固件 + 版本历史抽屉）与烧录台改版（工位卡片绑定、扫码回车直烧）。
- **固件版本号唯一**：同名固件同一版本号只能对应一份内容，被另一份内容占用时拒绝登记（本机 422、Hub 409 并回滚不留变更日志），防止「名称@版本」引用随时间悄悄指向不同内容；删除版本后可重用。
- **测试项「失败后询问是否重测」**（`retry_ask`）：本项断言 / 执行失败时弹窗由操作员决定——「重新测试此测试项」整项从第一个动作重跑（次数不限、由人判断）或「不重测，继续」按失败收场；勾选后自动重试预算不再生效；老化流程禁止勾选。
- **人工弹窗「重新测试此测试项」**：确认 / 输入 / 重测询问弹窗新增重测按钮（二次确认）——当前尝试按失败记录，测试项从第一个动作重新开始，attempts 递增、打印留「人工确认·重测」痕迹；重测后的弹窗超时仍按失败。
- **人工弹窗实时显示设备诊断状态**：弹窗等待员工期间，通讯项为 Carvera 时用同一连接每秒查询 `?` 与 `diagnose`，快照 `{status, diag, updated_at, error?}` 随 `interactions[].diagnostics` 下发；弹窗用与「设备操控 → 设备诊断」同一套变量定义（`lib/deviceDiagnostics.ts`）实时显示基本控制 8 项、状态监测 8 项、设备信息 3 项；其它协议不显示；读取失败只在面板提示、不拦截流程。
- **动作级屏蔽**：流程动作可加 `"disabled": true`——执行时跳过该动作（不执行、不占时限与通讯），运行 / 调试打印留「已屏蔽」；编辑器 v1 / v2 动作行加 ⊘ 切换。
- **蓝牙配网（BluFi）流程动作 `ble_provision`**：按规约 V0.16 第 4 章实现完整 BluFi 协议栈（帧编解码、DH 安全协商、AES-128-CFB8、分片重组、设备错误码中文化）；SSID / 密码 / 设备名 / MAC 支持 `${变量}`，执行进度实时写测试项 message；不占通讯项。
- **Carvera 全指令异步结果行处理**：M471 `probe_pair` 等 ok 之后的 `WP PAIR SUCCESS!/TIMEOUT!`；M6T / M491 / M495 等 ATC 脚本指令等 `Done ATC`（300s 上限，无脚本入队标记时不干等；`Kernel is halted!` / `Abort from ATC` 抛错）；`$H` / G28 收掉异步尾行 `G28 means goto clearance position on CARVERA`；abort / suspend / resume 的多帧应答等到终行返回；固件异步推送行（WP voltage / WP power / RF Received Data / Aborted by halt 等）在等文本应答时跳过并记日志；`?` / `diagnose` 只认 0x81 / 0x82 帧、跳过 0x90 文本帧。
- **Carvera 忙态识别与下发拦截**：超时后探测一次 `?` 分级提示（设备仍在执行可加大 timeout_ms / Alarm 带停机原因 / 空闲未应答 / 真无响应）；超时放弃的上一条记为「未应答」，下次下发前查状态仍忙就拒绝下发（一个字节都不发）；逃生命令（`?`、`diagnose`、abort / suspend / resume / estop、M999、$X、reset、Player 族）不参与拦截。
- **Carvera 新一代固件（A1S v0.0.13 / MakeraZ1 1.1.4）对齐**：play / config_and_run / download_file / upload_file 下发前先做 HALT 预检并报停机原因（中文译码 + `$X` / `$H` 指引）；新代固件 play 成功静默时轮询状态确认（不再误报超时）；内置仿真器按 A1S 真实语义重建（身份、HALT 状态机、ATC 夹爪三态、静默 play、传输槽独占、新代应答文案）；硬件交互日志并入标准日志。
- **启动后自动打开控制台首页**（终端角色默认；`--no-browser` 或 `TESTSYSTEM_NO_BROWSER=1` 关闭，hub / cloud 不弹）。
- **烧录可靠性改进**：ESP（esptool）配置口不在位自动跟随乐鑫原生 USB 串口、重连前真睡满间隔、长阶段静默心跳；Flash Magic 通讯抖动自动重试重进 ISP、默认超时按固件大小估算、检测 Flash Magic 图形界面占口并提醒。

### 变化

- 固件接口按版本化调整：`GET /api/firmware` 同名全版本各一条（`active: true` 为当前版本）；`POST /api/firmware`、`/api/firmware/upload` 新增 `component`、`set_active` 参数；`verify` 参数可为固件名（当前版本）、条目 ID 或 `名称@版本`；`DELETE /api/firmware/{name}` 按 ID 或 `名称@版本` 删单个版本、按裸名删全部版本，返回多 `removed[]`；新增 `POST /api/firmware/{entry_id}/activate`。
- `POST /api/v1/ingest/flash` 新增 `job`（单个任务对象，终端上行口径；兼容 `jobs` 数组），非法元素 / 字段类型 422 带字段名（修复 Hub 原先把 `jobs` 数组静默丢弃）。
- 运行详情 `interactions[]` 新增可选 `diagnostics` 字段。
- 流程定义：动作字段 `disabled`、测试项 `retry_ask`、新动作 `ble_provision`；老流程无需迁移。
- 设备操控页路由：`/manual`、`/diagnostics` 重定向到 `/device?tab=…`。
- 固件仓启动自动迁移：老 `firmware.json` 条目补 `stored_name` / `active`，根目录散装 hex/bin 迁入内容寻址 `blobs/`；Hub 库结构 v6（`firmware` 表改 `id` 主键 + `active`，同名多版本并存）。
- 终端库 `flash_jobs` 补 `firmware_id` 列（启动自动补）。

### 修复

- 单步调试「中止」立即生效（动作边界与 sleep 分段之间可中断）；停止中重复点「中止」幂等受理，弹窗明示等待当前动作返回；中止类用例等待预算 1.2s→5s（修 CI 慢机误报）。
- 动作类型下拉、变量 / 信号弹层可用滚轮下翻（菜单内滚动不再触发关闭）。
- 设备诊断页与手动控制页共享连接仓库（`stores/carveraConnection.ts`），互切不断开；手动控制页布局减拥挤。
- Hub 固件同步 `_upsert_firmware` 事务内查重（冲突 409 回滚不留变更日志）；`ingest/flash` 的 `jobs` 数组不再被丢弃。
- 若干调试 / 老 Windows 机器上的偶发失败修正（`wait_item_settled` 容忍暂停可见时明细尚未登记等）。

### 升级注意

- 升级前先备份 `data` 目录。打包版在线更新只换程序目录，**保留现网 `data/` 与 `testsystem.conf`**（更新包里的 `data/` 一律丢弃）。
- 固件仓首次启动自动迁移到内容寻址结构：老 `firmware.json` 条目自动补 `stored_name` / `active`，散装固件文件移入 `blobs/`。流程里按名引用仍指向当前版本；要钉版本用 `名称@版本`。
- 同名同版本号现在只能对应一份内容：已有同名同版本多份内容的老数据按登记时间取最新保留兼容；新登记撞已占用版本号会被拒绝（改版本号或先删旧版本）。
- 新动作 / 字段（`ble_provision`、动作 `disabled`、测试项 `retry_ask`）老流程不受影响，按需在流程编辑器里添加并保存。
- 接口逐条对照见[接口参考第 25 节](API.md#25-0120-的改动相对提交-87def15)。

## 0.11.0（2026-12-13）

### 新增

- **密码输入框「显示密码」切换**：登录页（终端与主服务端控制台）、修改密码、创建账号、重置密码，以及数据同步的接入码 / 设备 token、云端上报的站点 token、系统更新的 GitHub token——所有密码与密钥输入框右侧都有眼睛按钮，点击可切明文核对输入内容（新组件 `PasswordInput`，行为与原输入框一致：id、校验属性、禁用态、自动填充标记都不变）。
- **烧录台「烧录记录」删除**：追溯记录卡新增单条删除（记录行内「删除」按钮）与「清空筛选结果」（按当前筛选条件批量删，含页面未显示的旧记录；不带筛选会删光全部，前端二次确认）。被删记录引用的工具日志文件一并清理；只删终端本地，已同步到主服务端（Hub）的副本保留（与烧录台历史删除同一口径），Hub 的统计与 SN 追溯仍会看到已同步过的记录。新增终端接口 `DELETE /api/flash-records/{record_id}` 与 `DELETE /api/flash-records`，操作日志记「删除烧录记录 / 清空烧录记录」。

### 修复

- **数据同步页的「启用同步 / 自动查找主服务端 / 校验 HTTPS 证书」补上看得见的滑动开关**：这三个开关的勾选框一直被样式隐藏、行里又漏写了滑块元素，界面上只剩「未启用 / 已关闭」两行普通文字，产线上根本看不出那是要点的地方。现在和其他页面一样是琥珀色滑块开关，点行切换，状态一目了然。

## 0.10.0（2026-12-13）

### 新增

- **在线更新（系统自更新）**：CI 发版后不再逐台手动换包。主服务端控制台新增「系统更新」页：上传更新包（`testsystem-<版本>-<平台>.zip|.tar.gz`，就是 CI 发布的整包）或配置 GitHub 仓库 + token 后直接从 Releases 拉取（私仓资产按 302 签名地址断点续传下载，支持代理）；每个平台只留一份当前发布的包，重新上传即替换。终端后台每 30 分钟向主服务端检查一次新版本（「系统更新」页可关），发现后**自动下载并校验 SHA-256**、解包暂存（包里带的 `data/` 与 `testsystem.conf` 一律丢弃，绝不盖掉现网数据），管理员在终端「系统更新」页一键安装。安装只发生在打包版上：服务优雅停机后由生成的更新脚本等进程退出、换目录（**保留 `data/` 与 `testsystem.conf`**，根目录的启动脚本与文档也换新）、用原命令行参数重新拉起，轮询健康检查确认版本切换；新版本起不来自动回滚到旧版本并记录失败原因。主服务端与云端自己也能从「系统更新」页用已发布的包自更新（同一条安装链路）。有测试在执行、烧录台有任务或老化通道在跑时安装被拒并说明在等谁；每次检查/安装进操作日志。新增终端接口 `GET /api/update/status`、`POST /api/update/check`、`POST /api/update/install`、`PUT /api/update/config`，服务端接口 `GET /api/update`、`POST /api/update/upload`、`DELETE /api/update/{platform}`、`GET/PUT /api/update/github/config`、`POST /api/update/github/pull`、`POST /api/update/install-self` 与设备接口 `GET /api/v1/update/latest`、`GET /api/v1/update/download/{package_id}`（不走主数据变更流，更新包不中继到云端）。hub 库结构 v5（新增 `update_packages` 表，启动自动建）。源码运行的实例不支持安装（提示用 git pull）。
- **主数据服务端（Hub）与终端同步**：`testsystem --hub` 在厂内一台电脑、服务器或 NAS 上启动主数据服务端，测试终端把流程 / 产品 / 工站的创建与修改先同步到它，再由它分发到所有终端；测试产生的全部数据上传汇总。终端断网仍可测试，恢复后自动补传补拉；冲突按“服务端为准 + 本地另存副本”处理。终端新增「数据同步」页（连接配置、队列、冲突与失败处理、首次上传 / 历史补传）；服务端的旧版轻量管理页保留在 `/legacy` 作备用入口。接口见 [API.md](API.md) 第 13.1、13.2 节，部署见 [HUB_DEPLOY.md](HUB_DEPLOY.md)，架构见 [HUB_ARCHITECTURE.md](HUB_ARCHITECTURE.md)。
- **主数据服务端控制台（看板、统计与远程管理台）**：浏览器打开服务端地址就是控制台，厂内和异地同事用同一个页面（[HUB_CONSOLE.md](HUB_CONSOLE.md)）。
  - **生产看板**：测试次数、良率、一次通过率、产出、在测产品、平均节拍、日目标达成、返修台数、维修登记、MES 上传成功率，带上一周期对比；测试趋势、工站实时状态、在测产品、分时产量、产品分布、失效项排行、工站利用率、各环节概况；可切大屏模式挂在车间大屏上。
  - **统计页**：老化统计、烧录统计、测试项分析（含 SPC 的 Cp / Cpk）、工站效率、操作日志、SN 追溯；与看板同一套口径（一次测试 = 一份未删除的正式报告，单步调试不计）。
  - **远程协作**：流程编排（保存是草稿，**发布后几秒内下发到全部终端**，发布条显示“已下发 x / N 台”，起草期间别人发布过新版本会先对比差异）、产品与工站（保存即下发）、固件仓库（上传即释放到全部终端，终端自动下载并校验 SHA-256）、维修登记（不良代码字典，可从失败报告一键登记）、测试报告（含回收站）。
  - **管理**：终端登记与 token、账号与功能授权（流程编排 / 固件管理 / 报告与维修；看数据不需要授权）、系统概览与看板设置；控制台上的写操作、登录失败、越权尝试都进操作日志；登录失败限流在两种角色上默认开启。新增配置 `[hub] utc_offset_minutes`（统计日按哪个时区算，默认东八区）与 `[hub] login_throttle`。
- **终端自助接入（不用逐台填 token）**：服务端在「终端管理」里设置一次**接入方式**——`off` 关闭（默认，同以前：管理员手动登记并复制 token）/ `open` 开放接入（能访问到服务端的终端直接登记，只适合可信的厂内网络）/ `code` 接入码。**接入码**分两种：通用接入码（全厂共用，任何工站编号可用）与专属接入码（为一个工站编号生成，一码只给一台终端，可设有效期、可作废、第一次被使用时允许顶替原来那台——用过的只认它自己那台终端，换下来的旧电脑不会把编号抢回去）。终端在「数据同步」页填接入码后自己登记（`POST /api/v1/enroll`），拿到的就是原来的设备 token；握手遇到 401（管理员重置、被顶替、服务端重装）时自动重新接入。已停用的终端任何方式都不能接入；工站编号被另一台终端占用时，开放接入与通用接入码不顶替（409 `station_taken`）；接入码连续错 8 次锁定来源地址 10 分钟；每次接入（成功或被拒）记操作日志「终端自助接入」（等管理员处理的被拒，同一终端同一原因 10 分钟内只记第一条，免得没人管的终端把日志刷满）；明文接入码只在生成时返回一次。新增 `GET/PUT/POST/DELETE /api/hub/enrollment` 与 `POST/DELETE /api/hub/enrollment/codes/{code_id}`。
  - **终端自动发现服务端**：服务端打开「允许终端自动发现本服务端」后在 UDP 端口（与网页端口同号，默认 8100）应答终端的探测；终端没有地址、或填的地址连不上 5 分钟后，每 30 秒在局域网里找一次，找到后自动填上地址并只认这一台（记住服务端标识 `hub_id`）。不做认证，开关默认关闭，只在同一网段内有效。应答里的网址跟着网页服务实际监听的地址走（只监听某个地址就报那个地址；只监听本机时不答复别的电脑）；终端收应答时所有网卡一起等（挨个读的话，排在前面又到不了服务端的虚拟网卡会把应答窗口耗完）；找到的地址连不上时不存下来，报出原因并照常再找。服务端配置新增 `[hub] advertise_url`：应答里对外公布的网址，用 Docker（桥接网络）跑服务端时填宿主机的局域网地址。
  - **配置文件预置**：终端 `testsystem.conf` 新增 `[hub]` 段（`url`、`enabled`、`enroll_code`、`discovery`、`discovery_port`）与对应的 `TESTSYSTEM_HUB_*` 环境变量；写了的项每次启动以它为准、「数据同步」页上锁定（`config.managed` 列出），没写的仍由页面管理。
- **发布后秒级下发**：主数据有新版本时服务端立刻唤醒正在长轮询的终端（`GET /api/v1/master/changes?wait=25`），发布到终端生效通常在一秒左右；终端新增独立的拉取线程（主数据线程只管推送，互不阻塞）、固件下载与校验；终端 `/api/health` 带上本机主数据版本 `master_revision`，页面发现版本变化就自动刷新流程 / 主数据 / 固件列表。
- **终端实时状态（心跳）**：终端在测 / 调试 / 老化 / 烧录时每 3 秒、空闲时每 30 秒上报一次（`POST /api/v1/status`），控制台读 `GET /api/hub/live` 得到每台终端的在线 / 空闲 / 在测 / 老化状态、在测产品的 SN 与进度；超过 90 秒没有任何请求判为离线。心跳同时按小时累计活动时长，工站效率页的在线 / 有活 / 利用率 / 节拍从这里算。测试结束后运行包**立刻上传**（报告事务一提交就叫醒上传线程），不再等它下一轮巡检；控制台发现新数据到达就立即刷新看板，一次测试结束后通常几秒内就出现在看板上（`GET /api/hub/live` 与 `GET /api/hub/dashboard` 都带统计数据代数 `data_revision`）。
- **全量测试数据上行**：老化任务与通道的状态变化（新建、启动、结束、停止、清空、换绑、删除）、烧录台任务（排队 / 执行 / 成功 / 失败 / 取消）、MES 上传结果、单步调试的运行、扫码预检结果、操作日志，现在都会上传到服务端并在统计页里看到；以前只有逐轮的老化记录、烧录记录和运行包能上来。状态类快照带序号，旧快照晚到会被丢弃。
- **统计接口**：`GET /api/hub/dashboard`（`range=today|24h|7d|30d`，可按产品 / 工站筛选）、`GET /api/hub/stats/{aging,flash,items,stations,audit}`、`GET /api/hub/sn/{sn}`；云端角色都支持 `?site=`，不指定时各站点分别计算后合并、比率由合计重算（不对各站点的百分比取平均）。
- **容器镜像与部署文档**：`packaging/docker/` 下有 Dockerfile（Python 3.12 + uv，非 root 运行，数据卷 `/data`，自带健康检查）、单机与“厂内 Hub + 云端”两份 compose、排除规则与健康检查脚本。新增 [HUB_CONSOLE.md](HUB_CONSOLE.md)（控制台手册）；发布包随带 `DEPLOY.md`、`HUB_DEPLOY.md`、`CLOUD_HUB.md`、`HUB_CONSOLE.md` 四份说明。
- **云端汇总服务与 Hub 云端上报（异地远程查看）**：服务端在厂内（没有公网 IP、不能开放入站端口）时，用 `testsystem --cloud` 在云服务器启动云端汇总服务；厂内 Hub 在控制台「云端上报」页填云端地址和站点 token 后，由 Hub 主动出站上报——主数据按变更日志游标转发，测试运行/报告/烧录/老化/审计原样转发，断网期间先记在 Hub 的上行日志里，恢复后补传。异地同事用浏览器登录云端控制台，按站点（或“全部站点”合并）看生产看板、各统计页、查询与下载报告、SN 追溯，以及只读的流程与主数据。云端按站点分库、站点之间互相隔离，可多站点合并查询；带登录失败限流，支持 HTTPS。方案与部署见 [CLOUD_HUB.md](CLOUD_HUB.md)。
- **设备信号目录与「读取设备信号」动作**：设备对外可读的测点可以定义成信号，测试项里勾选后一次读出，值写入 `${signals.键名}`。Carvera 协议内置 80 个信号（机械/工件坐标按轴拆开、主轴、进给、刀具、探针电压、激光、加工进度、诊断的急停/限位/辅助开关/RSSI 等）；其它协议在「通讯配置 → 设备信号（点表）」自定义：发送请求（文本 / HEX）或执行设备操作，再按路径或正则取值，支持单位、分组、`auto/number/text` 转换。执行时同一来源（同一个 `status`/`diagnose`/自定义指令）只查询一次；读取失败按测试项失败处理并带信号中文名与设备响应预览。老化任务的监控变量候选自动包含 `signals.<键名>`。
- **流程编辑器的「＋变量」下拉**：断言实际值/期望值、设置变量、打印变量、文本提数、人工确认/输入提示、下发数据等支持 `${}` 的字段旁新增下拉，分组列出流程变量、已读取的设备信号和 `last_response`，点选插入，不用手写变量名。
- **通讯配置页「设备信号（点表）」**：内置信号只读展示并可逐项「试读」；自定义信号增删改，试读用当前表单内容（未保存也生效）临时连设备读取。新增 `GET /api/comm-items/{name}/signals`、`POST /api/protocols/{name}/signals/test`。
- **手动控制页「下发指令」**：文本指令按固件收包格式自动组帧（0xA1/0xA2 + XMODEM CRC16），HEX 帧按 0x8668 结构校验后原样下发；输入后实时预览实际字节/解析结果，下发后回显应答帧。新增 `POST /api/manual/carvera/frame` 与 `execute("raw_frame")`。
- **执行台测试项目列表跟着当前测试项滚动**：生产测试页的明细表自动滚到正在执行的测试项——当前项行首有 ▶ 光标、名字加粗（只滚表格自己，扫码框和结果横幅不动，表头吸顶）；测完不合格时光标停在第一条失败项上。员工手动滚动了列表就暂停跟随（表头出现「回到当前项」），滚回来或点它恢复。明细表高度按屏幕算，768 高的产线屏上表格底边不再伸出屏幕。单步调试窗口的步骤列表同样跟着停下的 / 正在执行的步骤滚动。
- **账号权限页支持删除账号**：已停用的账号可以删除（启用中的要先停用，删除前再确认一次）；内置的 admin / operator 只能停用。历史报告和操作日志按用户名保留；同名账号可以再建，被删账号的旧登录不会因此重新生效。新增 `DELETE /api/auth/users/{username}`，用户对象补 `deletable` 字段。
- **流程列表接口只发摘要**：`GET /api/scripts` 默认不再带 `definition`（几百个流程的全量定义是几十 MB，下拉和列表页用不到），改为带 `step_count`（顶层测试项数）；打开/复制/下载按需走新增的 `GET /api/scripts/{script_id}`，导出全部用 `?include=definition`。生产页的测试项预览、流程编辑器打开随之改为取单条详情。
- **看板与运行轮询瘦身**：`reports` 新增 `fail_names_json`（失败测试项名，落库时写好、老报告按需回填），失败项排行不再逐份解析十几 KB 的 report_json；新增覆盖索引 `idx_reports_deleted_finished (deleted_at, finished_at, status)`，看板累计/今日统计与报告计数不再全表扫描（10 万条报告实测 340→150 ms）；运行详情接口（执行中每 450ms 轮询）不再拖脚本快照；报告列表/导出 CSV 不再读取 report_json；老化任务列表不再拖流程快照（2000 个任务 747→毫秒级）。

### 变化

- `scripts` 补 `uid`（跨终端稳定标识）、`hub_revision`、`sync_state`、`content_hash`；`mes_products` / `mes_stations` 补 `hub_revision`、`sync_state`；新增 `sync_outbox`、`sync_state`、`sync_conflicts`、`sync_errors`、`device_profile` 表。服务启动时自动迁移，老流程会自动补 `uid`。
- `scripts` 补 `step_count`（顶层测试项/节点数），`reports` 补 `fail_names_json`（失败测试项名）；启动时自动迁移并回填。依赖 `GET /api/scripts` 返回完整定义的外部调用方需要改为 `?include=definition` 或按 id 取详情。
- 权限模型新增功能键 `sync`（数据同步），工程师默认包含，操作工不包含；接口 `/api/hub/*` 的状态与冲突处理需要该功能，改配置仍仅管理员。
- `PUT /api/protocols/{name}` 保存时额外校验 `config.signals`（键名唯一且不与内置重名、正则合法无灾难性回溯、路径与正则只能选一个），规范化后落库。
- 保存流程时把通讯项配置一并传给编译器（`compile_script(source, comm_items, comm_configs)`）：`read_signals` 勾选的信号必须在该通讯项目录里存在；旧调用（不传配置）只校验字段形态。
- 新增动作类型 `read_signals`；流程定义里的动作仍然向后兼容，老流程不需要迁移。
- 云端汇总服务只创建 `admin` 默认账号，登录页的初始账号提示默认关闭；登录失败限流在主数据服务端和云端**两种角色上默认都开启**（同一来源 IP + 账号 10 分钟内失败满 8 次锁定 10 分钟，返回 429），纯内网可用 `[hub] login_throttle = false` 关掉。
- 主数据服务端 / 云端的权限模型：**看数据不需要授权**（所有登录账号都能查询），改数据按功能裁决——流程、产品 / 工站与通讯项目录要有“流程编排”，固件要有“固件管理”，维修登记要有“报告与维修”；报告的回收站操作与终端 / 站点 / 云端上报 / 账号 / 看板设置仅管理员。工程师默认有三项功能，操作工只读。云端汇总服务是只读的，业务写接口一律 403。
- 主数据实体新增 `firmware`（固件）与 `repair`（维修登记），终端应用变更日志的顺序固定为 固件 → 产品 → 工站 → 流程 → 维修；固件只存在厂内服务端，不上报云端。
- Hub 数据库结构升到 v3：在 v2（云端上报）之上增加流程数字 id 与草稿、固件仓库、维修登记与不良代码、终端心跳与活动时长，以及报告的 MES 结果 / 回收站信息、烧录台任务、老化任务 / 通道状态、扫码事件等明细。启动时自动迁移，只向前不回退。
- **新装的终端默认启用同步并自动查找主服务端**（只对还没保存过同步配置的终端）：服务端打开「开放接入 + 自动发现」时装好就能连上，不用逐台配置。这台电脑不需要同步、或不希望它往局域网里找时，在「数据同步」页关掉“启用同步”或“自动查找主服务端”。已经保存过同步配置的终端不受影响。
- 「重置 token」（`POST /api/hub/devices/{station_code}/token`）现在同时**解除设备绑定**：能凭通用接入码（或开放接入）登记的终端一分钟内自动重新接入，不用再到终端上重填；专属接入码仍只认它原来那台终端。
- `PUT /api/hub/config` 新增 `enroll_code`、`discovery`、`discovery_port`；改到由配置文件预置的项返回 409。`POST /api/v1/handshake` 与 `POST /api/v1/enroll` 的返回里新增 `hub_id`（服务端的固定标识，重启不变）。`GET /api/hub/test` 的返回里新增 `enrolled`。
- Hub 数据库结构升到 v4：新增 `enroll_codes` 表（终端自助接入的接入码，只存哈希）。启动时自动迁移，只向前不回退。
- 打包：前端必须同时构建出终端界面（`index.html`）和控制台（`hub.html`），缺任何一个 `packaging/build.py` 与 `testsystem.spec` 都直接报错；发布包随带 `DEPLOY.md`、`HUB_DEPLOY.md`、`CLOUD_HUB.md`、`HUB_CONSOLE.md`。源码 / 容器入口新增 `testsystem-hub`、`testsystem-cloud`。
- 配置文件 `[server]` 新增 `ssl_certfile` / `ssl_keyfile`（必须成对配置），程序自带 HTTPS；配了证书时会话 Cookie 默认带 Secure 标记。
- 终端与 Hub 上报遇到 401/403（token 失效、无权限）时不再把这条数据当作失败丢弃，而是退避重试并留在队列里，修好 token 后自动续传；云端明确拒收（400/409/422）才记入同步失败并跳过。

### 修复

- 终端「数据同步」页的“最近一次同步失败”以前只有在真的拉到 / 发出数据时才清：主服务端重启、或管理员重置 token 之后，终端明明已经自己连回来了，空闲的时候页面上还一直挂着“连不上 / 401”，看着像没恢复。现在握手成功、长轮询正常返回（哪怕没有变更）时就清掉。
- Hub 已在运行时再次执行 `testsystem --hub`，启动器以前认不出它（健康检查只认终端的 `service=testsystem`），会把正在运行的 Hub 当成残留进程结束掉；现在每种角色按自己的服务名识别，提示“服务已经在运行”后退出。
- Hub / 云端管理页的脚本和样式以前不带缓存头，浏览器会缓存一阵子，升级后可能拿旧脚本去连新接口；现在每次都向服务端确认是否更新（没改就是 304）。
- 操作日志里账号管理的几条操作（分配功能、启用/停用、重置密码）以前记成原始路径 `PUT /api/auth/users/…`，现在按操作名记录：这一版 FastAPI 把 `include_router` 进来的认证路由收在里层，日志模块登记路由模板时漏掉了它们，改为直接取请求匹配到的路由。
- 账号权限页几千个账号时整表一次渲染要好几秒、每次操作后全量刷新再卡一次：现在先渲染前 200 行（「显示更多」渐进展开），启停/分配/删除/新建只更新对应那一行。
- 带烧录步骤的流程过不了服务端校验（提示固件未登记）：服务端没有固件仓。现在有固件仓库，流程校验到服务端自己的仓库里确认固件已释放。
- 终端拉到“引用了还没到位的固件”的流程变更时，这条变更和它的固件记录会一起丢失，流程永远停在旧版本：现在这类变更挂起等待（`sync_waiting`），固件下载登记完成后自动放行。
- 服务端发布 / 终端推送主数据后，其他终端最慢要 30 秒（下一轮轮询）才生效：改成长轮询 + 变更通知，通常一秒左右；终端页面也不会自动刷新流程列表，现在随主数据版本变化自动刷新。
- 报告文件在磁盘上缺失时，服务端下载接口返回 500：现在返回 410 并在页面给出明确提示。
- 看板统计有 8 秒缓存，新报告到达后最多要等 8 秒才反映到看板：缓存改为随每批新数据落库立即作废。
- 测试结束后运行包要等上传线程下一轮巡检（最长 10 秒）才上传，看板上一次测试的结果因此会晚好几秒才出现：报告事务提交后立刻叫醒上传线程。
- 看板正在计算的那约 0.1 秒里恰好有报告到达时，这次结果没算进新报告，却会被当成最新再缓存 8 秒：缓存改按开始计算之前的代数登记，下一次请求重算。
- 看板趋势图因为一个局部变量遮蔽了同名变量而画不出来。
- 启用云端上报以前的历史报告不会上报，页面上也没有任何提示：上报页列出未同步的报告数并给出「补传全部」「补传近 30 天」入口。
- 控制台走查修掉的一批界面问题：工站效率“在线与有活时长”图在今日 / 近 24 小时下整块不显示；老化统计“按产品 / 按工站”面板用了没导入的组件、内容为空；指标卡用文字值时整张变灰、长文字折行；图标组件没有默认尺寸，只读提示条上的图标铺满整屏；窄屏（1024 宽）横向溢出、面板筛选压到标题；站点 / 主数据表单还没输入就标红；没有功能权限的账号在只读的流程编辑器里仍能改内容，而早期用 `inert` 的做法又连滚轮一起禁掉——现在按控件类别拦截，查看、展开、搜索、滚轮都保留。
- 容器健康检查脚本在“程序自带 HTTPS”的部署下会把健康的服务判成不健康（`context` 参数传给了不支持它的调用）。
- `HubContext` 里“是不是云端”有两处判断来源不一致：给厂内 Hub 传了 `sites_dir`（测试里会这么做）时，按站点取库的接口会被带到云端分支而返回 404。现在站点库的根目录只对云端角色生效。
- 正式测试报告（2026-12-12）确认的 7 个缺陷，逐个修复并各补了回归用例（`tests/test_bug_report_2026_12_12.py` 等，修复前这些用例全部失败）：
  - **设备 token 不能再改别的终端的报告**：`POST /api/v1/ingest/report-state` 以前只按报告号找到报告就改，同一站点里任何一个终端 token 都能把别的工站的报告移入回收站、恢复，甚至一步彻底删除（`purge` 不要求报告已在回收站）。现在终端只能改本工站的报告和自己传上来的报告（一台终端服务多个工位时，它替别的工站传的也算），其余按“已忽略”返回并记操作日志「终端越权上报（已拒绝）」；`purge` 只对回收站里的报告生效；站点接入账号（云端收厂内 Hub 的转发）不受影响。事件里新带 `username`（做这个操作的人），服务端记在报告的 `deleted_by` 上——以前终端上报的回收站事件这个字段是空的，回收站里看不出是谁删的。
  - **运行包 `run.id` 不能再带路径**：`run.id` 以前只校验非空，开了云端上报的 Hub 会把它拼成上报文件名（`sync-outbox/<run_id>.json.gz`），带 `..` 的一次上行就能覆盖或删除数据目录里的别的文件（包括报告制品）。现在 `run.id` 只允许字母、数字、下划线、连字符（最长 100 位），否则 422；发件箱文件的写入 / 读取 / 删除都限定在 `sync-outbox/` 这一层里。
  - **报告制品的文件名不再碰撞**：报告号清洗成文件名后并不唯一（`RPT 1` 与 `RPT_1`、只差大小写的两个报告号是同一个文件），两份报告会互相覆盖，删一份会把另一份的文件带走。现在文件名带上报告号的哈希，读取与删除一律按库里存的 `artifact_path`；升级前已经共用一个文件的两份报告，删其中一份时文件留给另一份。
  - **SN 的产品型号绑定不再被后到的数据改写**：同一个 SN 之后又报了别的型号（另一份报告、扫码放行事件），服务端以前无条件改成最新的；现在和终端一致，只认第一次，后到的不同型号忽略并记日志。
  - **正则不再能把整个服务卡死**：`assert` 的 `regex` 以前只检查语法，`(a+)+$` 这种写法一执行就占着 GIL 指数级回溯，整台终端（连健康检查）都不响应，只能强杀。现在保存流程时和「文本提数」用同一道回溯检查，执行时按这个正则的安全长度匹配，实际值超过 5000 个字符不做正则断言。回溯检查本身重做成按最坏回溯量估算，补上了以前看不出的几类写法：并列的可变长度重复（`a*a*b`、`.*\d+x`，5000 个字符实测 19 秒以上）、重复里几个分支能匹配同样的字符（`(?:aa|a.)*`，50 个字符 4 秒）、固定次数的重复里带空分支（`(?:a|){20}`）、反向引用 `(a*)\1`、环视里的嵌套重复、忽略大小写时 `[a-z]` 与 `[A-Z]` 重叠。SN 规则、设备信号点表、文本提数一并受益；升级前存下来的这类正则在匹配前也会被拦下（见「升级注意」）。
  - **排队中被取消的烧录任务不再被执行**：烧录台并行上限没有空位时，取消排队中的任务之后，它等到空位仍然会被烧，而且不留烧录记录（操作员以为取消了，板子其实被烧了）。现在开烧前按“仍在排队”原子抢占，被取消的任务不会烧；排队中被取消的任务也不再占着线程等空位；取消恰好撞上任务开跑时如实报“已在执行”，不再报成取消成功。
  - **回收站里的报告只有管理员能下载**：`GET /api/hub/reports/{report_no}/download` 以前不看报告是否已删除，任何登录用户都能下载；现在和 `/api/reports/{report_no}/download` 一致。库里有记录但报告文件缺失时返回 410（以前是 500）。
- 测试套件：4 条用例（固件登记相关）没有隔离数据目录，全量回归会往仓库自己的 `data/firmware/firmware.json` 里写记录；已补上隔离。
- 黑盒测试报告（BB-TEST-20261212-01）的 18 个缺陷全部修复：
  - **Hub 数据接收接口的载荷类型校验**：`/api/v1/ingest/*` 以前对载荷字段直接 `int()` 强转或对字段直接迭代，边缘终端发来类型不对的载荷（`run.flow_version="abc"`、`events=5` 这类）一律 500，终端同步队列会反复重试同一条数据。现在批量数组必须是对象数组、整数字段必须是数字，类型不对一律 422 并在错误信息里带字段名（报告 BUG-01~07）。
  - **老化轮次导出**：导出不存在任务的轮次以前返回 200 加空内容——存在性校验写在流式生成器里，响应头已经发出去了改不了状态码；现在先查任务再流式输出，404 正常返回（BUG-08）。
  - **系统设置不接受纯空白**：工位 / 默认操作员 / SN 规则填纯空白以前会 strip 成空串落库，SN 规则一空所有扫码预检都被拦、生产直接阻断；现在 strip 后复查非空，空则 422（BUG-09）。
  - **固件上传的文件名边界**：255 字符的文件名（在长度上限内）加上暂存目录超过 Windows 路径上限，以前写盘时 500；含冒号的文件名在 NTFS 上是交换数据流，以前 500 还会在固件仓留下 0 字节的垃圾宿主文件。现在非法字符（`< > : " | ? *` 与控制字符）、结尾的点或空格、Windows 保留设备名直接 422，超长给出可读提示；复制进固件仓改为先写临时文件再原子替换，失败时清理干净并把 OSError 转成可读的错误（BUG-10/11）。
  - **between 断言上下限颠倒保存时就拦**：`expected=[10, 1]` 以前保存成功、执行时恒判失败；流程编译与 Excel 导入都补上区间顺序校验（BUG-12）。
  - **老化载荷的整数字段拒绝布尔**：`channels: true` 以前被 lax 模式强转成 1 放行（业务层的 bool 守卫在 HTTP 路径上是死代码）；`script_id`、`channels`、老化参数与停止条件里的数值全部改为严格数字（BUG-13）。
  - **对不存在的运行提交人工交互返回 404**：以前一律 409「该交互不存在或已被处理」，分不出「运行不存在」与「交互已处理」，与 API.md 约定不符（BUG-14）。
  - **维修登记的不良代码必须在字典里**：以前任意字符串都能登记，维修统计按故障码聚合会出字典外脏数据；登记与修改都按不良代码字典校验，留空放行（BUG-17）。
  - **忽略不存在的上报失败记录返回 404**：以前 UPDATE 影响 0 行也回「已忽略」（BUG-18）。
  - 文档修正：API.md 里 MES 主数据的 `source` 枚举按接口实际返回改成 `local` / `mes`（以前把前端显示值「本地」/「MES」写成了接口返回值）；老化轮次详情说明改为「失败 / 停止的轮次带测试项明细，通过轮次只存监控值（`steps` 为 `null`）」（BUG-15/16）。
- 黑盒测试第二轮报告（BB-TEST-20261212-02，多终端冲突专项）的 3 个缺陷全部修复（`tests/test_hub_ingest_conflicts.py`，修复前全部失败）：
  - **`/api/v1/ingest/run` 的判重与 `run.id` 冲突检查移进写事务**：以前判重在写事务外查（报告号判重、调试运行判重），两台终端并发首传同一份新报告时都查到「不存在」，后到的撞 `reports` 唯一约束，`IntegrityError` 冒成 500，终端发件箱把它当临时错误无限重试（报告 BUG-21）。现在写事务用 `BEGIN IMMEDIATE` 提前拿写锁，判重与写入对并发串行，后到的事务一定能看到先到的提交，按幂等 `duplicate` 返回；万一仍有极端竞态撞上唯一约束，也兜底转成幂等 / 409，不再冒 500。报告制品与上报包文件同样移到判重之后才写：并发下不会覆盖已入库报告的文件。
  - **不同工站复用同一个 `run.id` 按冲突拒收**（报告 BUG-19）：`test_runs.id` 主键与 `reports.run_id` 唯一都是全局维度，同一 `run.id` 出现在两个工站时第二台上行以前撞约束 500，事务回滚还会连带把运行明细（测试项、控制事件按 `run_id` 键）搅乱。终端的 `run.id` 是 `run_<uuid>` 天然不撞，出现跨工站复用说明有一侧数据是复制或拼出来的，运行明细没法按工站分身留档——现在按冲突回 409（`detail.code = run_station_conflict`），先到工站的数据原样保留，终端把 409 记进同步错误后确认，不再无限重试。
  - **同一个运行重复配报告号按冲突拒收**（报告 BUG-20）：同一工站拿已落库的 `run.id` 再传一份不同报告号以前撞 `reports.run_id` 唯一约束冒 500；现在回 409（`detail.code = run_report_conflict`），一个运行只有一份报告，原有报告与制品文件不动。
- 测试套件：`main()` 改用 `uvicorn.Server(config).run()` 启动服务（在线更新安装要拿到 server 句柄做优雅停机）之后，8 处启动相关用例还在替换早已不再调用的 `uvicorn.run`——替身拦不住真实服务器，测试里把服务真的起了，整场回归在 24% 处挂死。已统一改为替换 `uvicorn.Server.run`。另一处同类过期断言：老库迁移用例把结构版本硬编码成 `4`，在线更新包把版本升到 `5` 后失败，改为按当前 `SCHEMA_VERSION` 断言。

### 升级注意

- 主数据同步默认关闭：在终端「数据同步」页填写 Hub 地址与设备 token 后才开始上行；首次启用建议先点「首次上传现有主数据」。
- 测试数据默认只在本地与 Hub 各存一份：Hub 上的报告文件在 `hub-data/artifacts/`，备份时连同 `hub.db` 一起备份。
- 老流程、老通讯配置无需改动；新动作要在流程编排里添加并保存后才生效。
- 自定义信号键名不能与内置信号重名（例如 Carvera 的 `mpos_x`），需要时加前缀（如 `custom_mpos_x`）。
- 云端汇总服务对公网开放前：首次登录立即改 `admin` 密码、配置 HTTPS（反向代理或 `ssl_certfile`/`ssl_keyfile`），不要用纯 HTTP 暴露到公网。
- 报告制品的新文件名只用于升级之后新收到的报告；已有报告按库里原来存的路径读取，不需要迁移。
- 回溯检查更严了：以前能保存的正则里，回溯量确实会失控的写法再保存时会报「有相邻的可变长度重复能匹配同样的字符」或「重复的内容里有多个分支能匹配同样的字符」——不锚定的 `(\w+)\d+$`、`.*\d+x`、三个 `\S*` 都能匹配 `?`/`#` 的 URL 正则等。让相邻片段能匹配的字符不重叠，或在开头加 `^` 即可（判法见 [控制流说明](CONTROL_FLOW.md) 的「正则回溯检查」）。
- 升级前保存的流程、通讯配置、SN 规则里如果有这类正则：不用改也能跑。断言、文本提数、设备信号在匹配前看这个正则的安全长度——指数级的不匹配，回溯量偏大的只在安全长度以内匹配，文本更长时该测试项按失败处理并说明原因。SN 规则在 128 个字符以内也收不住回溯量时（指数级的写法、大量可选片段等），扫码与老化校验返回 500「SN 校验规则有回溯风险」，要去系统设置里改规则。
- 终端上报的回收站事件现在按归属校验：没握过手的 token 只能改本工站的报告。正式的终端上传数据前都会握手，不受影响；自己写脚本直接拿 token 调接口时要先调 `POST /api/v1/handshake`，才能改它以别的工站名义传上来的报告。
- 已有 Hub 升级后数据库结构自动迁移到 v3（v2 的云端上报表之上，增加流程数字 id 与草稿、固件仓库、维修登记、终端心跳活动时长，以及报告的 MES 结果 / 回收站信息、老化 / 烧录台 / 调试 / 扫码明细）；云端上报默认关闭，不配置时服务端就是一台单机的主数据服务端。
- 主数据服务端默认**开启**登录页的初始账号提示（产线内网的便利设计）：要对异地同事开放，务必在 `testsystem-hub.conf` 里写 `login_hints = false`（样例里已是 false），并改掉 `admin123`。
- 终端要升级到这一版才会发心跳：旧版终端接入后看板和统计照常（用上传的运行包算），但“在测产品”“工站实时状态”和工站效率里的时长是空的。
- 控制台依赖前端构建产物 `hub.html`：源码运行时先构建前端再启动 `--hub`，否则首页回退到旧版轻量管理页（`/legacy` 始终可用）。
- 容器镜像（`packaging/docker/`）还没有在真实的 Docker 环境里构建和运行过，第一次使用请先在测试机器上验证。

---

## 0.9.0（2026-12-10）

包含 0.8.0（合并提交 `d728379`）之后的全部改动：流程编排页重做（步骤列表 / 大纲树 / JSON 三种编辑方式 + 一体式工作台）、**一个工站可以绑定多个流程**、合格与复测改为按「SN + 流程」判定并加 MES 总开关、MES 集成页分区改版与工站按产品筛选。接口层面的逐条对照见[接口参考第 22 节](API.md#22-090-的改动相对提交-d728379)。

### 新增

- **屏蔽某一项测试**：测试项新增 `disabled: true`（流程编排的详情面板/步骤列表勾「屏蔽此项测试」）——执行时完全不跑这一项：动作不执行、不暂停、不占用它引用的通讯项与烧录通道，前序失败也不会把它算成失败；执行台和报告里显示 **SKIP**，报告统计单独给 `skipped`，全部屏蔽时运行判 FAIL 并提示「没有执行任何测试项（全部测试项都已屏蔽）」。循环每轮、并行分支、子流程里的屏蔽项都按实际路径各记一条 SKIP；调试 only/from 选中屏蔽项时不执行并明确报错。老化流程忽略屏蔽项（被屏蔽项里的烧录/人工动作不再拦住老化任务）。
- **单步调试支持直接执行选中的一步**：调试面板新增「执行方式」——保留原来的「从头单步（断点）」，新增「只执行选中这一步」（前后步骤都跳过，只跑选中测试项，不看外层条件真假）和「从选中步骤开始往后跑」（跳过前面的测试项，从它开始正常执行到结束）。两种直接模式不暂停、执行完自动结束（执行中点「中止」会在当前测试项跑完后停止），适合流程很长时跳过前面几十步直接验证某一步；前面步骤不执行时它们设置的变量不存在，依赖这些变量的动作/条件会失败或被跳过（调试面板里有提示）。`POST /api/test-runs` 的 `debug` 新增 `mode` / `target`，调试状态新增 `start_mode` / `target` / `target_done`；`only`/`from` 被跳过的 v1 测试项保持 `PENDING` 并在 `message` 里注明未执行。
- **流程编排页三种编辑方式**：`列表`（步骤式 v1 默认——每步一行摘要，点开就地编辑字段、通讯项与动作，动作点开才展开编辑表单）、`大纲`（控制流 v2 默认——可折叠缩进树，支持拖拽排序/移入条件、并行、循环内部）、`JSON`（CodeMirror 6，实时解析、错误带行号）。三种方式共用同一份草稿，默认跟随流程格式。
- **一体式工作台**：页头（标题 + 流程概况）+ 一块面板内左右分栏（流程库 + 编辑器）；流程库条目无边框、选中左侧高亮条，可整栏折叠并记忆。
- **一个工站可以绑定多个流程**：去掉「同产品同工站只能有一个启用流程」的限制；执行台在该工站下列出全部候选、标「N 选 1」，默认选中本机上次在这个「产品 + 工站」下用的流程（localStorage 记忆）。导入流程按「产品 + 工站 + 名称」判断同一条，同名才默认替换。
- **MES 集成页四个分区**：报告上报 / 主数据来源 / 合格与复测 / 产品与工站（地址 `#/mes?tab=` 可直达）；前三个共用「保存配置」，改动所在页签打小圆点。
- **工站按产品筛选**：「产品与工站」的工站表上方新增产品下拉，选中后只列出该产品名下的工站，可与搜索叠加；通用工站只在「全部产品」下显示。
- **合格与复测总开关**（MES 配置 `repeat_test_guard.enabled`，默认开启）：关闭后任何 SN 可用任意流程反复测试，不再拦「已合格」与复测次数上限；重新打开立即恢复。
- 摄像头实时画面流程动作 `camera_view`（执行台/调试窗口弹窗、浏览器直连设备拉流）；CC2530 无线探针协议文档 `docs/PROBE_CC2530_PROTOCOL.md`。

### 变化

- **报告统计口径**：`summary` 新增 `skipped`，`total` 改为只统计真正参与判定的项（等于 `passed + failed`），屏蔽项不再混进 `total`——老页面按“通过数/总数”展示的口径保持不变。运行/报告明细里的屏蔽项 `status` 为 `SKIP`（`skipped: true`）；`test_items` 新增 `skipped` 列（服务启动时自动补列，老数据默认 0，历史报告不受影响）。
- **合格与复测按「SN + 流程」判定**：某个流程里已合格只拦这个流程，同一台产品可以接着测别的流程；复测次数也各流程独立计算。`reports` 新增 `script_id`（服务启动时自动补列，并从 `report_json.script.id` 回填；`idx_reports_sn_script` 索引）。
- 扫码预检返回的 `report` 只带**本流程**最近一份报告（“查看已有报告”不再指向别的流程）。
- `POST/PUT /api/scripts` 不再因为同产品同工站已有启用流程返回 409。
- 执行台默认选择：首次进入按「本机工位记忆 → 工位策略终端工站 → 该工站上次用的流程 → 第一条」收敛；修复流程列表先于主数据/工位策略返回时默认落到「不限工站」的竞态。
- 流程编排页展开/收起状态、JSON 内容跨模式保留；换流程自动复位。

### 修复

- **流程编排页卡顿**：旧图形画布（Vue Flow + dagre）在每次编辑时全量重渲染并隐藏挂载，切模式/大流程输入明显卡；新编辑器改为 O(n) 行扁平化，步骤列表的动作默认只渲染摘要、点开才建编辑表单，「展开全部」按帧分批，步骤卡片用 `v-memo` + `content-visibility: auto`。实测 63 步 / 664 动作：字段输入同步处理 0–0.7ms，滚动 16.5ms/帧无长任务，展开全部约 190ms 逐步铺开。
- 大纲/JSON 切换后折叠与展开状态丢失；换流程后残留上一条流程的展开项。
- JSON 模式打开流程后被误标「● 未保存」（外部载入被当成输入回写）。
- `moveNode` 跨层拖放错位：深层节点拖入后面的容器时目标路径被错误前移，导致插入到错误位置或报 `e is not iterable`。
- MES 页点「保存配置」成功后「● 有未保存的修改」不消失（保存快照不是响应式）。
- 老旧化扫码测试在 Windows CI 上的时序性失败（新 SN 上通道后 worker 可能已跑完第 1 轮，断言改为不继承上一台统计）。

### 升级注意

- 老库启动自动给 `reports` 补 `script_id` 并从报告快照回填；回填不到的老报告 `script_id` 为空，**不计入任何流程的合格/复测次数**（历史数据仍可查询、导出）。
- MES 配置新增 `repeat_test_guard`，缺省开启，行为与 0.8.0 一致；关闭它属于生产管理决定。
- 流程数据的格式没有变化（v1/v2 原样兼容），旧流程可直接用三种方式继续编辑。

## 0.8.0（2026-12-09）

包含 0.7.1（提交 `f59c925`，2026-12-08）之后的全部改动：烧录通道与串口解耦、CC2530 专用烧录后端、ESP32 烧录可靠性、产品成为全系统主索引、发版包可携带现网数据。接口层面的逐条对照见[接口参考第 21 节](API.md#21-080-的改动相对提交-6c944a7)。

### 修复

- **ESP32（esptool）串口烧录可靠性**：压缩写入的单块超时 3 秒→60 秒（stub 边写边按扇区擦除，个别反复写过的区域单次擦除能停 30 秒以上，3 秒必然误判断链）；整片镜像跳过冗余的整片擦除（esptool 写入命令本身按扇区擦除，16MB 整片擦是几十秒高电流窗口，实测会把 USB-Serial/JTAG 拉掉线）；连接阶段串口打不开（设备重枚举/驱动未就绪）按 2/4/6 秒等待重试并等设备重新枚举；USB 偶发断链（丢包/超时/端口消失）按通道 `retries` 配置整包重烧（默认 1 次，可 0~5）；「退出压缩模式」响应丢失时重连回读 MD5，内容一致判成功不白烧。
- 烧录进度在长静默阶段（单块写入/结束确认/MD5 校验/整片擦除）前置播报预期时长（「最长 N 秒」），烧录台的红色"没响应"警告改为阶段感知：声明窗口内不再误报，超出预期才提示。
- 烧录串口下拉实时刷新：每 1.5 秒同步本机串口，已拔掉的串口自动清空行内选择，不会停留在上一台设备的状态。

### 新增

- **发版包携带现网数据（`--inject-data`）**：CI 出的基础包在本地用 `python packaging/build.py --inject-data <zip/tar.gz>` 把现网数据目录（默认 `src/data`：数据库一致性快照 + 固件仓 + 备份 + 日志，WAL/pid 运行期文件不进包）注进包内 `testsystem/data/`——正是打包版主程序启动时默认的数据目录，解压即带现网数据开箱启动；zip / tar.gz 都支持，原包覆盖。**注入默认脱敏**：users 表（含密码哈希）与会话签名密钥不进包，解压首启自动重建默认账号（admin/admin123、operator/operator123，`TESTSYSTEM_ADMIN_PASSWORD` / `TESTSYSTEM_OPERATOR_PASSWORD` 可覆盖），部署机器上再建正式账号；确实要连账号分发时加 `--keep-credentials`。本机直接打包时仍可用 `--with-data` / `--data-dir` 一次成型。
- **每次烧录一份阶段时间线日志**：`logs/flash/<时间>-<烧录方式>-<固件>-*.log`，记录每个进度阶段、结果与失败原因，成败都落盘；厂商工具完整输出另存一份（`tool_log_file`）。任务详情弹窗显示回读校验结论（通过/未校验+原因）与日志路径；失败的追溯记录同样带日志可下载。
- **烧录台每行独立「烧录」按钮**：单行提交校验、行级提交状态，各行互不影响（同串口互斥、并行上限仍由后台把关）。
- **固件按产品登记与索引**：登记时从下拉选产品型号（MES 主数据 + 固件仓已有型号，可输入新产品），固件仓清单按产品分组展示并可按产品筛选；烧录台每行新增产品下拉，选中后固件下拉只显示该产品（含未指定产品的通用固件），切换产品自动清掉不属于它的固件选择，行选择进记忆刷新不丢。纯前端实现（后端 product_model 字段本就支持）。
- **产品成为全系统主索引**：产品实体 = 产品主数据（型号为主键，本地页面/MES 云端均可配置，新增说明字段）；固件、测试流程、老化任务、测试运行与报告全部按产品型号索引。新增能力：老化新建任务先选产品再带出该产品的流程；手动控制连接前选产品、连接后徽标与摘要显示产品型号（设备自报型号优先）；烧录任务与追溯记录新增 product_model 列（行选产品随任务留痕，固件登记的产品与所选不一致时拒绝提交，通用固件放行）；烧录记录列表/导出/CSV 支持按产品筛选（含「通用/未指定」）；scripts/flash_jobs/flash_records/test_runs 补产品索引；产品下拉全站统一口径（MES 主数据 ∪ 固件仓 ∪ 流程）。
- **工站绑产品、固件按部件区分、烧录台产品挪行首**：建工站从已建立的产品下拉选择所属产品（mes_stations 新增 product_model，工站列表显示所属产品，空 = 通用工站）；固件登记改从已建立的产品下拉选择，并按整机部件区分（运控 / 主控 / 主轴电机 / 打刀电机 / 3D探针无线通讯模块，固件索引新增 component 字段，清单型号列显示部件）；烧录台每行第一个索引改为产品，选产品后固件下拉按部件分组；版本管理与说明保持不变。
- **CC2530 专用烧录后端 `cc2530`**：封装 TI SmartRF Flash Programmer 的 `SmartRFProgConsole.exe`（CC Debugger 自动识别芯片），支持 EPV/EP/PV/P/V/CE 动作与多 EB 板号；固件要求 Intel HEX（.hex/.hem）；资源标识 `cc2530:local`，同一台电脑同时只跑一个。
- **SmartRF 工具目录随包分发**：安装目录原样放入 `vendor/cc_tool/smartrf_flash_programmer/`（`SmartRFProgConsole.exe` + DLL + 文档），PyInstaller Windows 发布包整目录带上；通道 `tool_path` 留空即用；`Setup_SmartRF_Flash_Programmer*.exe` 保留用于首次装 CC Debugger USB 驱动。

### 变化

- **烧录通道不再配置串口**：串口只有烧录时才知道，通道只保存烧录方式与器件参数（波特率/器件名/工具路径/校验开关等）。烧录台每行按当次连接的板子选择串口；测试流程的 `flash` 动作新增可选 `serialport` 字段指定运行时串口（本机实际串口，如 COM5）。老通道里已保存的 `serialport`/`port` 仍兼容（没有动作覆盖时沿用）。
- **烧录台提交不再自动生成通道**：每行提交 `{backend, config, firmware, sn, target}`，完整参数（含串口）随任务保存到 `flash_jobs.config_json`（新增 `manual` 标记），不再新增/改写 `flasher_profiles`；历史里的“方式”显示为 `烧录台-<后端>-<串口>`，串口互斥按本行实际串口计算。
- `POST /api/flash-jobs` 的 items 支持 `backend` + `config`（与 `profile` 二选一）；手动任务缺少串口（串口类后端）提交时直接 409。
- 流程开始前的资源预检会检查 `flash` 动作的通道 + 运行时串口；串口类通道既没串口、动作也没指定时提前报错，不再白跑。

### 升级注意

- 老库启动时自动给 `flash_jobs` 补 `manual` / `config_json` 两列，无需手工迁移；已有任务的这两列为默认值，仍按原通道名执行。
- 旧烧录台自动生成的 `烧录台-*` 通道不再使用，可在固件烧录页删除；引用它们的历史流程/接口任务仍能按旧配置运行。

---

## 0.7.1（2026-12-08）

修复 0.7.0 发布包的打包缺陷：**打包版里烧录后端子包（flashers）没有被收进程序**，导致烧录台/固件烧录页的「后端类型」下拉为空（`GET /api/flashers` 500）、烧录动作在打包版里无法执行。源码运行不受影响。

### 修复

- PyInstaller spec 显式收进 `testsystem.flashers` 五个烧录后端模块（`flasher.py` 的懒加载注册表按字符串名字导入，静态分析看不到）。
- `flasher_catalog()` 降级容错：单个后端模块加载失败时标记为不可用并给出说明，不再让整个目录接口 500。

### 升级注意

- **v0.7.0 的发布包有此缺陷，请直接使用 v0.7.1**；源码运行与 CI 测试环境不受影响。

---

## 0.7.0（2026-12-08）

包含 0.6.0 发版（提交 `2db834f`，2026-12-07）之后的全部改动：多芯片固件烧录扩展（STM32 / LPC1768 / ESP32 / SWD / 峰岹 FU68xx / CC2530）、烧录台多工位并行手动烧录、测试流程与固件的删除功能、画布偶发空白修复。接口层面的逐条对照见[接口参考第 19 节](API.md#19-070-的改动相对提交-1fc8af6)。

### 新增

**业务功能**

- **烧录台**（新页面，独立功能键 `flash`，权限管理可单独分配）：按烧录通道批量提交手动烧录任务——每行一台目标（通道 + 固件 + 可选 SN），多工位并行执行（上限 `flash_job_parallel`，默认 4），逐任务实时进度（写库节流 + 页面轮询），排队中的任务可取消；服务重启把中断任务标失败；完成的任务写 `flash_records`（`run_id` 空、`item_path` 为 `flash-job:<id>`），与流程烧录共用 SN 追溯。烧录通道（`flasher_profiles`）在固件烧录页维护：名字 + 后端 + 连接参数，多工位一条通道、同一通道同时只烧一台。
- **多芯片烧录后端**（flashers 子包，全带虚拟芯片端到端测试）：STM32 串口 ISP（AN3155：同步/扩展擦除回退标准/256B 分块写/回读校验/Go，DTR-RTS 自动复位与读保护解除）；LPC17xx 串口 ISP（UM10360：自动波特率/解锁/扇区擦除/4KB uuencode 写入（20 行校验和 + RESEND 重发）/回读校验——CRP 芯片按“无法校验”处理不算失败）；ESP32（esptool 库：stub 压缩写、片上 MD5 校验、硬复位，Flash 加密防砖保护，单文件整包）；SWD（pyOCD：CMSIS-DAP/ST-Link/J-Link 探针，内置 STM32F1/LPC1768，后端自行回读校验）；峰岹 ForgeWriter（FU68xx/FU6861L：封装官方工具静默命令行，翻译 `0xFF0000` 系退出码，失败附 Result.log 尾部，工具整目录入库自动加载）；CC2530 走 external_tool 配方 + vendor 携带 TI Flash Programmer 1.12.8 安装器。
- **vendor 入库外部工具**：峰岹 ForgeWriter 整目录（通道 `tool_path` 留空自动加载）、SEGGER J-Link 安装器、TI Flash Programmer 安装器、ST-Link 驱动安装器（ST-LINK Utility）——构建脚本把 `vendor/` 打进 Windows 发布包，工位解包后按需双击装驱动即可，无需再从官网下载。
- **固件仓删除**（`DELETE /api/firmware/{name}`）：清单条目与文件一并删除；被启用中的流程按名引用时拒绝（409 列出流程名）；历史烧录记录存快照不受影响。
- **测试流程删除**（`DELETE /api/scripts/{id}`）：从流程库移除（`scripts` 补 `deleted_at` 列，服务启动自动迁移）；被进行中的老化任务引用时拒绝（409）；历史运行与报告保留脚本快照。原“停用”拆分为 `POST /api/scripts/{id}/disable`，两者在页面上是独立按钮。
- **烧录台独立功能键**：权限管理里可单独分配“烧录台”（`flash`），不再与“固件烧录”捆绑；工程师默认功能包含。流程编排读通道配置的接口对流程编排功能开放（编辑器的通道下拉）。

**修复**

- 画布偶发空白：切流程 / 增删节点后 dagre 位置整体挪动但视口不动，节点全在可视区外——现在结构变化时自动重新 fitView（纯内容编辑不跳视野）。
- LPC uuencode 编码用按位或代替加法导致数据错位（`32|48` 丢 32 位）；ESP32 固件非 4 字节对齐时 MD5 回读必失败；`Database.execute` 返回值误当 lastrowid 用导致烧录台任务 ID 错乱（新增 `Database.insert`）。

### 升级注意

- `scripts` 表补 `deleted_at` 列，服务启动自动补，不需要手工迁移。
- `DELETE /api/scripts/{id}` 的语义从“停用”变成“删除”：原来对接这个接口做停用的脚本要改调 `POST /api/scripts/{id}/disable`。
- hardware 可选依赖新增 `esptool`（锁 4.x）与 `pyocd`：源码运行记得 `uv sync --extra hardware`；发布包已自带。
- 峰岹烧录的工位要启用 .NET Framework 3.5+（Win10/11 可选功能）；ST-Link 探针的驱动安装器在发布包 `vendor/st_link/`。
- 生产环境的 `flasher` 全局配置键升级后自动迁移成名为 `default` 的烧录通道；旧 `PUT /api/flasher/config` 接口保留并同步默认通道。

---

## 0.6.0（2026-12-07）

包含 0.5.0 发版（提交 `2db834f`，2026-12-07）之后的全部改动：MES 主数据的「模拟数据」开关。接口层面的逐条对照见[接口参考第 18 节](API.md#18-060-的改动相对提交-2db834f)。

### 新增

**业务功能**

- **MES 主数据「模拟数据」开关**（`master_data.simulator_enabled`，默认开）：模拟器模式同步的 25 个演示产品 + 20 个演示工站可以一键关掉——关闭并保存后，模拟器来源不能再同步（提示 422），已同步进来的模拟行自动清掉；**本地新建的产品/工站与 HTTP 接口同步的真实数据不受任何影响**；重新打开后点「同步」即可把演示数据灌回来。关闭的精确清理靠来源记录：同步时给每行记下当时的主数据模式（`mes_products` / `mes_stations` 补 `sync_mode` 列，服务启动时自动补，不需要手工迁移）。用法见 [用户使用手册 MES 集成](USER_MANUAL.md)。

### 接口变化

新增 0 个接口，3 组已有接口的行为有变化，完整对照见[接口参考第 18 节](API.md#18-060-的改动相对提交-2db834f)：`PUT /api/mes/config` 响应新增 `purged_simulator`（本次清理条数）；`GET /api/mes/products` / `stations` 响应新增 `simulator_enabled`；`POST /api/mes/sync` 在模拟数据关闭且来源为模拟器时返回 422「模拟数据已关闭…」（以前无此状态）。

### 升级注意

- `mes_products` / `mes_stations` 表补 `sync_mode` 列，服务启动时自动补，不需要手工迁移；升级前同步的老行 `sync_mode` 为空——关闭模拟数据时按当前主数据模式兜底（模拟器模式下视为模拟数据清掉，HTTP 模式下不动；点一次「同步」即可把老行的来源回填）。
- 对接 `PUT /api/mes/config` 的脚本要注意响应多了 `purged_simulator` 键，且不要把它当配置原样存回（后端会把它当未知键持久化）。

---

## 0.5.0（2026-12-07）

包含 0.4.0 发版（提交 `9043cf7`，2026-12-07）之后的全部改动：老化通道独立选流程、按变量值停止，以及一轮全量审阅修复（浮点断言精度、参数校验错误回显、通道管理并发守卫）。接口层面的逐条对照见[接口参考第 17 节](API.md#17-050-的改动相对提交-9043cf7)。

### 新增

**业务功能**

- **老化通道独立选流程**：任务的通道默认跑建任务时固化的默认流程；现在每个通道可以在通道卡片上**单独另选**别的流程（只列启用中、能用于老化的流程），同一个任务里通道 1 跑流程 A、通道 2 跑流程 B。另选时立即校验并固化那份流程的快照（含变量）——之后原流程被编辑、停用或删除都不影响已设置的通道；换流程会清空该通道的通讯项映射；「跟随任务」一键恢复。新增接口 `PUT /api/aging/jobs/{job_id}/channels/{channel_no}/script`，任务详情的通道里新增 `flow` 与 `flow_comms` 字段。用法见 [用户使用手册 §10.3](USER_MANUAL.md)。
- **老化按变量值停止**（任务参数 `stop_conditions`）：添加「变量 + 方向(≥/≤) + 阈值」的规则（最多 8 条），可选**任一满足就停 / 全部满足才停**（一个值达到，或电压、电流、电量两三个值都达到），可选**连续 N 轮满足才停**（默认 1，防瞬时抖动误停）。每轮结束按本轮采集的变量值评估，满足的通道提前正常结束，说明里写明触发条件与实测值（`停止条件满足：voltage ≤ 10.5（实测 9.9）`）；设备真失败仍按失败处理收尾。条件变量自动并入监控变量（趋势曲线留痕）。`config_json` 加字段，无数据表迁移；老客户端不传 = 不启用。

### 变化

- **判定的数值精度**：「等于 / 不等于」断言在**两侧都是数值**时改为按近似相等比较（相对容差 1e-9、绝对容差 1e-12）——设备应答与文本提数转出来的浮点数带二进制尾数误差（`0.1 + 0.2` 与 `0.3`、文本 `12.300000001`），以前严格 `==` 会把正常读数误判成不等。文本与数值仍严格区分（文本数值先做文本提数），字符串判定行为不变；大于/小于/区间不变。
- 通道通讯项映射的校验改按通道**生效流程**：通道另选了流程时，映射的 key 与类型按它自己的快照校验（以前一律按任务默认流程）。
- 删除通讯项时对老化任务的引用检查，现在也覆盖通道另选流程的快照。

### 修复

- **校验错误回显 NaN / Infinity 时 422 变 500**：客户端用 JSON 原文发送 `NaN` / `Infinity`（python json 允许这两个字面量）时，FastAPI 默认的校验错误处理会把非法输入原样回显，而它们无法 JSON 序列化（`allow_nan=False`）——422 响应本身序列化失败，客户端收到 500 而不是校验原因。现在统一在校验错误处理里把非有限浮点替换成文本标记（`"NaN"` / `"Infinity"` / `"-Infinity"`）再回显。
- **通道管理的“校验后写入”竞态**（老问题顺带加固）：改通讯项映射、通道选流程、清空通道、移除通道这四个操作在校验通过后、写入前有个小窗口，通道可能恰好被扫码上通道并发启动——以前写入照常生效（给运行中的通道改了映射/流程/统计，或删掉了刚被占用的通道行）。现在写入语句都带状态条件，写不动就收 409「通道正在运行，请先停止」。
- **老化停止条件的阈值校验**：NaN / 无穷 / 布尔值阈值保存时 422（NaN 与任何比较都是 False，存进库的规则永远不会触发也没有提示）。

### 升级注意

- `aging_channels` 表补了 `script_id` / `script_name` / `script_version` / `flow_json` 四列，服务启动时自动补，不需要手工迁移；老任务的通道全部「跟随任务流程」，行为与以前一致。
- 自己写了对接脚本要注意三点：任务详情的通道对象新增 `flow` / `flow_comms` 字段（新增字段，老字段不变）；换通道流程用新接口 `PUT …/channels/{n}/script`；如果以前**依赖 equals 严格区分浮点尾数**（极少见），现在需要自行放大差值再比较。
- 依赖 422 错误详情结构的对接脚本：非法输入为 NaN / Infinity 时，错误详情里的 `input` 字段从数字变成了文本标记。

---

## 0.4.0（2026-12-07）

包含 0.3.0 变更记录定稿（提交 `7d34045`，2026-12-05）之后的全部改动：多工位并行测试、人工确认 / 人工输入数值，以及把检查与发版搬上 CI/CD。接口层面的逐条对照见[接口参考第 16 节](API.md#16-040-的改动相对提交-7d34045)。

### 新增

**业务功能**

- **人工确认 / 人工输入数值动作**：流程里新增两种需要人参与的测试项动作——`confirm`（打开红灯 / 蜂鸣器后，员工在执行台弹窗上点「确认继续」才进行下一项）和 `input`（校准时员工把外部仪表的读数填进弹窗，存进变量，可选按命令模板直接下发下位机，可选最小 / 最大值校验）。弹窗必须操作才继续，可配超时（超时该项判失败，有重试会重弹），弹窗上可「终止测试」；等员工的时间不计入测试项时限与耗时。新增接口 `POST /api/test-runs/{run_id}/interaction`，运行详情新增 `interactions` 字段；生产执行台与单步调试窗口都支持。用法见 [用户使用手册 §4.2](USER_MANUAL.md)，字段见 [控制流说明](CONTROL_FLOW.md)。
- **多工位并行测试**：一台服务器同时给多台电脑用——执行台每次提交携带所选工站，**不同工位的测试并行执行、互不阻塞**（执行器为每次运行起独立线程），同一工位仍同时只测一台（数据库唯一索引 + 提交事务内复检）。工位策略新增「最大并行测试数」（`max_parallel_tests`，默认 8，1–32）：全部工位同时 RUNNING 的运行总数达到上限时，新测试的扫码预检直接提示、开始接口返回 409。
- **执行台工位记忆**：选中的工站存在浏览器里（下次打开这台电脑自动选中），工位跟电脑走、不跟账号走，多台电脑共用同一个操作工账号互不影响；顶栏工位标签跟随。

**部署与运维**

- **CI/CD**：新增 GitHub Actions 工作流（`.github/workflows/ci.yml`）——push 自动跑前端类型检查与 Ubuntu/Windows 双平台全量测试，打 `v*` 标签自动构建双平台发布包并挂到 GitHub Release；规则与发版步骤见 [CI/CD 与版本管理](CI_CD.md)。
- 运行配置新增 `security.login_hints`（默认开）与环境变量 `TESTSYSTEM_LOGIN_HINTS`：关闭后登录页不再提供“初始账号”快捷提示（该提示是免登录接口、含初始密码明文，跨网段 / 非可信网络部署建议关闭）。

**文档**：新增[故障排查手册](TROUBLESHOOTING.md)（按现象查的排错手册）、[路线图](ROADMAP.md)（数据库中心化预留方案与规划）、[PyCharm 开发环境指南](PYCHARM.md)（解释器配置、运行调试、Git 操作）；新手指南加文档地图与提交发版指引；部署手册、README 交叉引用同步。

### 接口变化

新增 1 个接口，另有 10 组已有接口的行为有变化。完整对照见[接口参考第 16 节](API.md#16-040-的改动相对提交-7d34045)，这里只列对接时最该知道的：

| 变化 | 对接时要改哪里 |
| --- | --- |
| 新增 `POST /api/test-runs/{run_id}/interaction`（受理人工确认 / 人工输入弹窗上的操作），运行详情新增 `interactions` 字段 | 老调用不受影响。自己写了前端或轮询脚本的要注意：流程里用了人工确认 / 人工输入动作时，必须处理 `interactions` 并调用这个接口，否则运行会一直停在弹窗上 |
| `GET /api/test-runs/active` 从**单个对象或 `null`** 改为**活动运行列表**（全部工位、按开始时间倒序） | 按列表取自己工位的那一条 |
| `POST /api/test-runs` 新增三种 409：该 SN 正在其他工位测试中 / 已达最大并行测试数 / 已有调试运行在进行；`POST /api/test-runs/scan` 的判定顺序相应多了两条 | 按提示处理即可；并行上限由工位策略的「最大并行测试数」（`max_parallel_tests`，默认 8）控制 |
| `GET /api/settings`、`PUT /api/settings` 新增 `max_parallel_tests`（1~32，默认 8） | 老库启动时自动补这个键；不传就是默认值 |
| `POST /api/test-runs/{run_id}/debug` 的 `stop` 对停在人工确认 / 人工输入弹窗上的调试运行同样受理 | 无需改动 |
| `GET /api/auth/login-hints` 在配置 `security.login_hints = false` 时固定返回空列表 | 跨网段 / 非可信网络部署建议关闭 |
| `GET /api/local-files` 收紧为**仅管理员** | 普通功能角色调用会得到 403 |
| 流程定义新增 `confirm` / `input` 动作；含它们的流程不能用于老化（`GET /api/aging/flow-preview` 返回 `supported: false`，`POST /api/aging/jobs` 返回 422 并说明是哪个测试项） | 旧流程不受影响；要循环跑的流程里不要放这两种动作 |

### 变化

- 含 `confirm` / `input` 动作的流程**不能用于老化测试**（老化无人值守，通道会一直停在等待里）；以前可以选任何只含测试项的流程。
- 同一 SN 不允许同时在两个工位测试（以前全局串行隐式挡住，多工位并行后改为扫码预检提示 + 开始接口 409 显式拦截）；调试运行全局只允许一个（第二个调试开始返回 409，不再隐式排队）。
- 人工确认 / 人工输入动作等员工的时间不计入测试项的 `timeout_ms` 时限，报告里的该项耗时也不包含它；在弹窗上点「终止测试」后本次运行判不合格并停止。

### 修复

- **人工输入接受 NaN 绕过范围校验**（审阅 B1）：接口对 `value: NaN` 的 min/max 两头比较都是 False，范围校验被绕过——NaN 存进变量后数值断言恒假，测试项假 FAIL 白耗复测，还会经下发命令把 `nan` 发给下位机。现在非有限数一律 422「请输入有效数字」。
- **子流程调用层级校验被定义顺序绕过**（审阅 B2）：深度检查靠“首次访问”短路，子流程按浅的在前排列时 12 层调用链保存成功、运行到第 7 层才失败并生成 FAIL 报告。现在按“每个入口的最长调用链”计算层级，与定义排列顺序无关，保存时就报出完整调用链。
- **并发停用管理员可停掉最后一个管理员**（审阅 B3）：数量检查与更新不在同一事务，两个管理员并发互停都会读到“还有 2 个”，可用管理员归零后无人可登录。现在检查与更新放进同一个 `BEGIN IMMEDIATE` 事务并在事务内复核。
- **同一秒并发建备份在 Windows 上 500**（审阅 B4）：并发的最终 zip 名会撞、`.partial` 临时名也会撞（`os.replace` 同一目标报拒绝访问）。创建过程改为类级锁串行（备份是低频操作），`.partial` 名再带随机后缀兜底。
- **并发启动映射到同一独占串口的两个老化通道**（审阅 B5）：资源检查与排队登记之间没有原子性，毫秒级并发窗口里两个通道都通过检查、各自拉起子进程抢同一个串口。现在资源检查、状态复核与登记在同一把锁里完成。
- **Linux 发布包**：包里的 systemd 单元文件（`.service`）以前带可执行位（权限过宽），现在只有 shell 脚本可执行、`.service` 固定 644；压缩包里的权限不再取决于构建机器。
- CI 慢机上几处时序敏感的测试断言改为等状态落定（`a0839ff`、`4f50ed8`、`ae7ff7c`），不影响程序行为。

### 升级注意

1. 老库升级自动补 `max_parallel_tests` 设置键，默认 8，无需手工迁移。
2. 有外部脚本直接调 `/api/test-runs/active` 的，注意返回结构从对象变列表。
3. 人工确认 / 人工输入需要**后端与前端一起更新**：前端静态文件是从磁盘读的，覆盖程序文件后正在运行的旧后端会立刻提供新前端页面——此时编辑器里能选到这两种动作，但保存会被旧后端拒绝（动作类型不支持）。更新后请重启服务。在弹窗上点「终止测试」会生成一份**不合格报告**（占一次复测次数，按工位策略自动上传 MES）。
4. **发布包改由 CI 构建**：从本版起，Windows zip 与 Linux tar.gz 挂在 GitHub 仓库的 Releases 页面（由 `v*` 标签触发），不再依赖某台机器上的本地构建。

---

## 0.3.0（2026-12-05）

包含提交 `f9a15cb`（2026-12-04）之后的全部改动；版本号沿用 `pyproject.toml` 里的 0.3.0。接口层面的逐条对照见[接口参考第 15 节](API.md#15-030-的改动相对提交-f9a15cb)。

### 新增

**业务功能**

- **老化测试**：同一份流程多通道并行循环执行，每个通道一个独立子进程（互不影响，卡死或崩溃不拖垮服务）。支持扫码 / 不扫码两种模式、循环间隔、运行时长或循环次数上限、失败即停或继续、监控变量曲线；逐轮记录按 SN 留档，可导出 CSV。服务重启时运行中的通道标为“已中断”，点「启动」从上次的轮次继续。
- **报告回收站**：删除报告先进回收站，可恢复；“彻底删除”“清空回收站”才真正删除。回收站里的报告不计入看板、失败排行和复测次数。每一步都记操作日志。
- **操作日志**：谁在何时做了什么（写请求、登录 / 登出、越权访问被拒），系统设置页可按账号和操作名筛选。
- **数据备份与恢复**：系统设置页一键备份（数据库 + 固件仓打成 zip）、下载、删除；可按间隔自动备份并保留最近几份。恢复用命令行 `testsystem --restore <备份.zip>`（必须停服务）。
- **后台维护**：每 6 小时清理过期的老化“通过”轮次记录和操作日志；也可在系统设置页点「立即清理」。
- **系统设置页**：工位策略（工位编号、默认操作员、SN 正则、复测上限、扫码即测、自动上传 MES、记录保留天数）、备份策略、操作日志三个分区。
- **自定义通讯项**：同一种协议可以建多个通讯项（两个串口、两个 CAN 通道……），各存一套连接参数；流程的测试项按名字选用。
- **动作里的数据转换**：发送 / 接收动作可以单独设置下发格式和响应解析——十进制转二进制（数值类型、字节序、缩放）、结构化帧（按字段表组帧，含累加和 / 异或 / CRC16 校验和自动长度）、按字段拆分（帧头、校验、字段表），CAN 可填发送 / 响应 ID。编辑器里实时预览转换出的十六进制。
- **「文本提数」动作 `extract`**：设备回的是 `V3.85` 这种带前缀的文本时，按正则把数取出来存成变量，后面直接做数值断言或当老化监控变量。
- **流程文件下载 / 导入**：流程库里每个流程可下载成 JSON，「导出全部」打包所有启用的流程；导入时逐条选“另存为新流程”或“替换并存为新版本”。
- **Excel 表格导入流程**：按模板一行一个测试项，生成步骤式流程；所有行的错误一次性列出（带 Excel 行号和列名）。
- **登录页快捷入口**：仍在用初始密码的账号显示在登录页上，点一下自动填好。
- **单步调试会话找回**：调试窗口关掉、页面刷新或切走后，流程编排页顶部提示“有一个调试运行尚未结束”，可以接回去继续调或直接中止。

**部署与运维**

- **运行配置文件** `testsystem.conf`（TOML）：监听地址、数据目录、安全 Cookie、日志级别。优先级：命令行 > 环境变量 > 配置文件 > 默认值。
- **日志文件**：`<数据目录>/logs/testsystem.log`（5 MB × 5 份轮转），后台任务出错和服务启动过程都记在这里。
- **自检命令** `testsystem --check`：不启动服务，检查配置、页面文件、数据目录、数据库、各硬件驱动库和端口占用，全部通过退出码为 0。
- **发布包**：`uv run --extra hardware --with pyinstaller python packaging/build.py` 一条命令出 Windows（zip）/ Linux（tar.gz）目录式安装包；Linux 带 `install.sh` 和 systemd 服务单元，Windows 带「启动.bat」和可选的开机自启脚本。
- **演练环境** `tools/sandbox.py`：虚拟设备 + 虚拟 MES + 演示数据，不接真实设备就能把全流程走一遍。
- 交互式接口文档 `/docs` 改为要求登录。

**文档**：新增[部署手册](DEPLOY.md)、[接口参考](API.md)（全部 101 个接口）和本文件；其余文档按代码逐条核对修正（角色权限、行号、字段名等 30 余处）。

### 接口变化

新增 39 个接口，另有 8 组已有接口的行为有变化。完整对照见[接口参考第 15 节](API.md#15-030-的改动相对提交-f9a15cb)，这里只列对接时最该知道的：

| 变化 | 对接时要改哪里 |
| --- | --- |
| 新增 `/api/aging/*`（19 个）、`/api/backup*`、`/api/maintenance/purge`、`/api/audit-logs`、`/api/reports` 的回收站一组、`/api/scripts/import-table*`、自定义通讯项一组 | 老调用不受影响；要用新功能时按接口参考调用 |
| `PUT /api/settings` 从“5 个字段全部必填”改为“11 个可选字段、只改带上的键” | 以前每次都要传全 5 个字段的脚本可以简化；只传 `station_id` 不会再把别的字段清掉 |
| `POST /api/test-runs/scan` 在工位被暂停的单步调试占着时 `active_run_id` 返回 `null`（以前返回那个调试运行） | 依赖 `active_run_id` 恢复执行台的页面不会再把别人的调试运行当成自己的运行；这时看 `message` 即可知道原因 |
| `POST /api/test-runs/{run_id}/debug` 只在“暂停中且没有待执行的命令”时受理 | 返回 200 的命令一定会被执行；返回 409 表示没暂停或上一条还没被取走，等下一次暂停再发 |
| 新增 `GET /api/test-runs/debug-active` | 页面刷新后用它找回未结束的调试运行（需要“流程编排”功能） |
| 流程定义新增 `extract` 动作、动作级数据转换字段、测试项的 `comm` 字段 | 旧流程不受影响（不带这些字段就是原来的行为） |
| `/docs`、`/redoc`、`/openapi.json` 需要登录 | 脚本里取 OpenAPI 清单时要先登录带上 Cookie |

### 变化

- **权限**：单步调试的控制接口以前有“生产测试”权限就能调用，现在必须有“流程编排”权限（操作工不能控制别人正在进行的调试）。
- **扫码预检**的判定多了一条：流程要用的串口 / 设备正被老化通道、手动控制或别的运行占用时 `can_start: false`，提示里说明是谁在用。开始测试、启动老化通道、测试连接、手动控制连接同样会先检查占用。
- **看板**多了不合格数、一次通过率、近 7 天失败项排行。
- **保存系统设置**时拦下会灾难性回溯的 SN 正则（如 `(a+)+`）。

### 修复

- **单步调试会丢命令**：在“执行线程取走上一条命令”的瞬间下发新命令，接口返回“已受理”，命令却被弄丢——运行停在下一个测试项，而执行器只有一个工作线程，后面的测试全部排队。现在命令的交接在同一把锁里完成，并且上一条没被取走时不受理新命令。
- **暂停中的调试运行页面刷新后找不回来**：它一直占着工位，扫码一律报“当前工位有测试正在执行”，而执行台的恢复接口又特意排除了调试运行，除了重启服务没有办法解除。现在扫码和开始测试的提示里说明是哪个调试在占着，流程编排页有提示条可以接回去或中止。
- **执行台会“接管”别人的调试运行**：扫码预检以前把暂停中的调试运行当作活动运行返回，执行台随即把它当成自己的运行显示和轮询，扫进来的 SN 被顶掉。现在不再返回调试运行。
- **串口接收**：以前每次接收都读到超时才返回，一次接收就可能耗光测试项的时限。现在收到应答后、线上安静超过「帧间隔」（通讯配置页，默认 30 ms）就返回；应答被截断时把帧间隔调大。
- **调试弹窗遗留暂停运行**（审阅 S1）：“开始调试”请求还没返回就关闭/离开页面、或暂停中直接切到别的页面，后端会留下一个暂停中的调试运行占着工位。现在弹窗加提交锁：请求返回前关闭/重新打开时，返回后立即中止那个运行；离开页面时后台自动中止还在 RUNNING 的调试；中止命令在运行执行测试项时会等它暂停后重试，而不是一发 409 就放弃。
- **保存流程期间切换流程会串稿**（审阅 H2）：校验/保存请求往返期间打开流程 B，A 的内容可能写进 B，或把 draftId 改回 A。现在保存目标与内容在进入时固定，往返期间切换流程时目标照常保存、当前草稿不受影响；保存期间干脆禁止切换/新建流程。
- **扫码/开始测试不再改写 SN 的产品绑定**（审阅 H4）：绑定只在首次扫码建立；用另一个产品的流程扫已绑定的 SN 直接拒绝并说明已绑型号，调试运行也不再更新产品的“最近测试时间”——被拒绝的操作不留副作用，追溯链不被悄悄改写。
- **正式测试需要生产测试权限**（审阅 M1）：只分配了“流程编排”的账号不能再借扫码/开始接口跑正式测试、消耗 SN 复测次数（调试仍按流程编排权限放行）。
- **MES 自动上传不再阻塞下一台**（审阅 M2）：自动上传从执行器工作线程挪到独立上传线程，MES 慢或超时（最长 120 秒）期间下一台照常执行。
- **本地产品/工站的启用/停用**（审阅 M3）：前端只发 `{enabled}` 时后端不再把未传的名称当空串覆盖，本地行可以正常启停了。
- **测试项超时收口**（审阅 M4）：receive 的超时取“测试项剩余预算”，receive/execute 作为最后一步返回后也核对预算——慢动作不能再以 PASS 超出配置时限。
- **响应截取长度必须收满**（审阅 M5）：配置了“响应截取长度”而实际字节不足时报“响应数据不足”，不再静默按短数据解析出错误数值。
- **无效字符编码保存即拦**（审阅 M10）：`encoding` 在保存协议配置时校验；漏网的在收发时包装成可读的配置错误，不再以 LookupError 中断整条运行。
- **超大数值断言**（审阅 L9）：`10**400` 这类数值比较按“断言数据无法比较”判测试项失败，不再以 OverflowError 中断整个运行。
- **手动控制的设备拒绝**（审阅 L10）：play 不存在的文件、空闲时 suspend 这类设备拒绝应答现在按设备错误抛出（页面红色提示、流程按测试项失败），不再绿色显示成功。
- **固件清单被改坏给出可读错误**（审阅 L7）：firmware.json 的元素不是对象/缺名字时提示修复清单，而不是 AttributeError 变成 500。
- **条件表达式的 type 不能覆盖**（审阅 L8）：condition 里写 `"type": "sleep"` 不再绕过断言校验（以前运行期在 operator 上 KeyError）。
- **v2 loop 缺省 mode**（审阅 M6）：编译期补 `mode: "count"` 并拒绝未知写法，运行不再 KeyError。
- **零测试项的运行说明原因**（审阅 M7）：条件未满足导致一项都没执行的运行仍是 FAIL，但失败原因写明“没有执行任何测试项（流程条件未满足或流程为空）”。
- **TCP 接收半包**（审阅 R1）：动作配置了期望字节数时循环读满为止；没收满就超时报“期望 X 字节，实际收到 Y 字节”。
- **界面竞态收尾**（审阅 M8/M9/L3）：生产台扫码后手工改 SN 会作废预检结果、跑完后开始按钮不可再点；流程画布在子流程被删/切换流程后回退主流程不再抛“路径不存在”；报告弹窗上传/删除/恢复的迟到响应不再把旧报告写回新弹窗。
- **界面小项**（审阅 L1/L6）：设置页“默认操作员”注明只用于 MES 预览等未登录场景；本地文件选择器在盘符一级目录点“上级”回到盘符根，而不是跳到盘符列表。

以上修复已在 `docs/BUG_REPORT_2026-12-05.md` 对应项的回归测试（`tests/test_bug_report_fixes.py` 等）里覆盖。

### 升级注意

1. **新增依赖 `openpyxl`**（Excel 导入用）：源码运行的环境执行 `uv sync`（或 `pip install openpyxl`）；否则导入 Excel 时会提示安装，其余功能不受影响。
2. **数据库自动升级**：首次启动会新建老化、操作日志四张表，并给报告表、通讯项表补字段；不需要手工操作。升级前建议先备份。
3. **数据目录的默认位置变了**：免安装包是**程序所在目录**的 `data/`（以前跟着启动时的工作目录走）；源码运行不变。要放到别的位置用 `testsystem.conf` 的 `paths.data_dir` 或环境变量 `TESTSYSTEM_DATA_DIR`。
4. **`PUT /api/settings` 的语义变了**（见上表）。页面已适配；自己写过调用脚本的话检查一下是否依赖“每次全量提交”。
5. **服务重启后需要重新登录**：会话密钥每次启动轮换（这是一直以来的安全策略）。

---

## 更早的提交

0.3.0 之前的改动没有单独的变更记录，按提交标题整理如下（`git log` 可看完整信息）：

| 日期 | 提交 | 内容 |
| --- | --- | --- |
| 2026-12-04 | `f9a15cb` | 流程新增「打印变量」动作；单步调试保留执行后的变量快照 |
| 2026-12-04 | `fde0b7f` | 手动控制改为显式连接串口 / WiFi；Carvera 驱动对齐固件 1.0.9 |
| 2026-12-04 | `44479cd` | 代码审阅问题批量修复 |
| 2026-12-04 | `951f855` | 串口句柄被系统重置（USB 重新枚举 / 选择性暂停）后自动重连 |
| 2026-12-02 | `285ffa0` | 新增新手开发指南 |
| 2026-12-02 | `d7c844e`、`1be826e`、`03833b2` | PyInstaller 单文件打包适配；补齐后端 / 前端注释；打包文档 |
| 2026-12-01 | `4022b92`、`8c4b0ff` | 前端迁移到 Vue 3 单页应用；UI v3 视觉 |
| 2026-12-01 | `4ced197`、`9bb187a` | Carvera 通讯调试日志；工作站文件浏览、加工先传后执行 |
