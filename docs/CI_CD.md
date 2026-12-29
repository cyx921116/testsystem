# CI/CD 与版本管理

> 适合谁：改完代码想提交、想发新版本，但不知道"打包发版要按什么顺序做"的维护者。
> 读完你能：看懂 push 之后 GitHub 自动做了什么 → 按规矩升版本号 → 打一个 tag 就得到双平台发布包。
>
> 发布包怎么装到机器上见[部署手册](DEPLOY.md)，Git 基础操作见 [Git 与 GitHub 配置指南](GIT_GITHUB.md)。

## 1. CI/CD 是什么（大白话）

过去发版要人肉做：装环境 → 跑测试 → 构建前端 → 打包 → 传给产线。哪一步漏了就出"我这里明明是好的"事故。

**CI（持续集成）**= 把这些步骤写成一个清单（`.github/workflows/ci.yml`），交给 GitHub：你每次 push，GitHub 的服务器自动跑一遍检查，红叉了就是你的改动弄坏了什么，绿勾了才能合并。

**CD（持续交付）**= 再进一步：当你打了一个版本标签（`v0.3.1` 这样的 tag），GitHub 自动在 **Windows 和 Linux 两台虚拟机上各打一份发布包**，挂到仓库的 Releases 页面，产线直接下载安装。

本项目的一条流水线做三件事：

| Job | 干什么 | 什么时候跑 |
| --- | --- | --- |
| `frontend` | 前端类型检查（vue-tsc）+ 构建演练（vite）——前端写错了类型这里就红 | 每次 push / PR |
| `test` | 后端全量 pytest（只收集 `tests/` 目录——`pyproject.toml` 的 `testpaths = ["tests"]`，2026-12 起排除 `scripts/`、`blackbox_test/` 下的同名脚本），**Ubuntu 和 Windows 各跑一遍**；顺带校验版本号两处一致（`version.py` + `pyproject.toml`） | 每次 push / PR |
| `package` + `release` | 两个系统各出一份发布包（`testsystem-<版本>-windows-x64.zip` / `testsystem-<版本>-linux-x64.tar.gz`），挂到 GitHub Release | **只在打 `v*` tag 时** |

为什么要两个系统都跑测试：PyInstaller 不能交叉打包（在哪个系统上构建就出哪个系统的包），发布包天然要两个系统各打一份；顺带把"只在 Windows 上才暴露"的问题（路径、换行符、编码）挡在合并之前。

## 2. push 之后怎么看结果

1. 打开 GitHub 仓库页面 → **Actions** 标签页；
2. 最上面一条就是你刚才的 push，点进去能看到三个 job 分别是绿勾还是红叉；
3. **红叉了怎么办**：点进红的 job，展开失败的步骤，日志最后几十行就是原因。
   - `frontend` 红 → 前端类型错误，本地跑 `npm run build`（或 `npx vue-tsc --noEmit`）能看到一样的报错；
   - `test` 红 → 某条 pytest 挂了，日志里有 `FAILED tests/test_xxx.py::test_yyy`，本地 `uv run pytest tests/test_xxx.py -q` 复现；
   - 版本校验红 → `version.py` 和 `pyproject.toml` 的版本号不一致，改齐再推。
4. 本地**先跑一遍再 push**是基本礼仪：`uv run pytest -q`（约 3 分钟）；改了前端再加 `npm run build`。

连续 push 同一分支时，旧检查会被自动取消，只测最新一次——不用手动取消。

## 3. 版本管理规则

### 3.1 分支怎么用

| 分支 | 定位 |
| --- | --- |
| `main` | 可发布状态：每个提交都应该能通过 CI、能出包上产线 |
| `test` | 试验场：大改动先推这里跑 CI，验证过了再合回 main |
| 功能分支（可选） | `multi-station-parallel-c1` 这类一次性分支，合完可删 |

单人维护时直接在 main 上改也没问题；多人协作或大改动建议走 `test` / 功能分支 + 合并。

### 3.2 版本号规则与本地打包自动升号方案

版本号统一用 **三段式 `X.Y.Z`（大版本.次版本.修订号）**，与口语对应关系如下：

| 段位 | 口语称呼 | 什么时候加 | 加号后形态（以当前 `0.17.2` 为例） | 命令参数 |
| --- | --- | --- | --- | --- |
| 第一位 `X` | **大版本号** | **大版本迭代**：架构/协议大改、不兼容的流程格式或接口变化、产线大批量切换；`1.0.0` 表示正式稳定大版本 | `0.17.2 → 1.0.0`（`Y`、`Z` 归零） | `--bump major` |
| 第二位 `Y` | **次版本号（小版本迭代号）** | **小版本迭代**：新功能、新测试能力、较大的流程改进（向后兼容） | `0.17.2 → 0.18.0`（`Z` 归零） | `--bump minor` |
| 第三位 `Z` | **修订号（补丁/构建号）** | **修 bug、小调整、以及每次本地打包出包**（默认每次本地打包自动加 `1`） | `0.17.2 → 0.17.3` | 默认自动，或显式 `--bump patch` |

`0.x.y` 阶段约定沿用现有版本线（`0.17.x` 继续往上迭代），首次正式定版可升 `1.0.0`；后续正式产线版本同样按上表 X/Y/Z 递进。

#### 本地打包每次自动升号（已落地在 `packaging/build.py`）

| 场景 | 命令（在仓库根目录执行） | 版本号行为 |
| --- | --- | --- |
| **本地日常打包（默认）** | `uv run --extra hardware --with pyinstaller python packaging/build.py` | **自动升第三位 Z**（如 `0.17.2 → 0.17.3`） |
| **小版本迭代打包** | `... python packaging/build.py --bump minor` | 升第二位 Y，Z 归零（如 `0.17.3 → 0.18.0`） |
| **大版本迭代打包** | `... python packaging/build.py --bump major` | 升第一位 X，Y、Z 归零（如 `0.17.3 → 1.0.0`） |
| **重打同版本（不升号）** | `... python packaging/build.py --no-bump` | 保持当前版本号不变 |
| **CI / GitHub tag 自动打包** | CI 工作流里的 `packaging/build.py` | 自动识别 `GITHUB_ACTIONS=true`，**默认不升号**，保证包版本严格等于 tag |

防呆与一致性细节（脚本已内置）：

1. **升号发生在 PyInstaller 打包之前**：改完版本号再编译，保证 **exe 程序内显示的版本、自检 `--check` 版本与 zip 压缩包文件名完全一致**（不会出现包名新版本、程序里还是旧版本）。
2. **多处同步写入**：自动写入 `src/testsystem/version.py`（`APP_VERSION`）和 `pyproject.toml`（`version`）这两处 CI 必查项，并同步 `uv.lock` 里本项目 `name = "testsystem"` 的 `version` 字段，避免后续 `uv run` 再改 `uv.lock` 造成额外脏改动。写完后立即重读校验两处一致，不一致直接报错中止。
3. **绝不静默覆盖旧本地包**：本地升号时会检查 `dist/` 下是否已存在 `testsystem-<目标版本>-<平台>.zip` / `.tar.gz`，若已存在就继续往上加 `Z`，直到不重名。因此即使本地版本文件被 `git checkout` 还原了，下一次本地打包也不会覆盖已有的旧 zip。
4. **本地打包后的 git 处理**：自动升号会改动 3 个版本文件（`version.py`、`pyproject.toml`、`uv.lock`）：
   - 若这次本地包对应一个要保留的节点 → 建议一起提交（如 `git commit -m "chore(build): 本地包版本 0.17.3"`）；
   - 若只是临时验证出包、不想保留版本号改动 → 可以 `git checkout -- src/testsystem/version.py pyproject.toml uv.lock` 还原，下一次打包脚本仍会靠 `dist/` 同名包检测自动往上加号，不会撞包名。

`version.py` 与 `pyproject.toml` 这两处改齐是 CI 硬性检查项（不一致直接红）；CHANGELOG 与 tag 名是人工约定，CI 不校验。`build.py` 构建前也会核对版本一致。

| 位置 | 内容 |
| --- | --- |
| `src/testsystem/version.py` | `APP_VERSION`（健康检查、自检、日志显示的版本，程序内唯一真源） |
| `pyproject.toml` | `version`（包元数据，CI 与 `build.py` 强制与 `version.py` 一致） |
| `uv.lock` | 本项目 `testsystem` 条目的 `version`（`build.py` 自动同步） |
| `docs/CHANGELOG.md` | **正式 tag 发版时必须**：把顶部「未发布」一节改成正式版本号和日期（日常本地 Z 自动升号不要求逐次写 CHANGELOG） |
| tag | `vX.Y.Z`（正式发版打 tag 触发双平台 Release 包，见下一节） |

### 3.3 本地验证包与正式发版步骤（照抄即可）

**本地临时验证包**：直接用上面 3.2 的本地打包命令即可（每次自动升 `Z` 出独立 zip，包内同样不含任何数据库/现网数据/仿真文件）。

**正式发版（打 tag 出 GitHub Release 双平台包）**：正式发版的版本号应是有计划的大/小版本，不靠本地默认的自动加 `Z` 连续刷号：

```bash
# 1. 确认 main 是绿的（最近一次 push 的 CI 全部绿勾）
# 2. 手动把版本号调到计划正式版本（如 0.18.0 或 1.0.0），或用本地 build.py --bump minor/major --skip-build 辅助升号后核对
#    同时把 docs/CHANGELOG.md「未发布」一节改成正式版本号和日期（整理本次迭代的新增/变化/修复/升级注意）
# 3. 提交版本改动（本地打包加过号就确认 version.py 与 pyproject.toml 与目标 tag 版本完全一致）
git add -A -- . ':(exclude).awb' ':(exclude).zcode'
git commit -m "chore(release): v0.18.0"
git push origin main
#    （可选先 push 一次等 CI 绿再发 tag；也可在同一提交上直接打 tag，tag 的 CI 会先跑前端和双平台全量测试，过了才打包发布）
# 4. 打 tag 并推送（tag 名 vX.Y.Z 必须与 version.py 的版本一致；CI 打包默认不自动升号，包名严格等于 tag）
git tag v0.18.0
git push origin v0.18.0
# 5. 打开 GitHub → Actions，等 package + release 两个 job 变绿（tag 包同样先过全量 pytest 再打包）
# 6. GitHub → Releases 页面：新 Release 下挂着 Windows zip 和 Linux tar.gz 两个包。
#    包里只有程序（外加工站预置配置 station-config/ 和启动脚本），不带任何数据、数据库与现网配置：
#    产线数据以主数据服务端为准，终端装好接入后自动同步。
#    打包脚本的最后一道闸会检查产物里没有 data/、*.db、现网 *.conf，CI 出的包同样经过这道闸。
```
# 3. 提交
git add -A -- . ':(exclude).awb' ':(exclude).zcode'
git commit -m "chore(release): v0.12.1"
# 4. 打 tag 并推送（tag 推上去才会触发发版！）
git tag v0.12.1
git push origin main
git push origin v0.12.1
# 5. 打开 GitHub → Actions，等 package + release 两个 job 变绿（约 10~20 分钟）
# 6. GitHub → Releases 页面：新 Release 下挂着 Windows zip 和 Linux tar.gz 两个包。
#    包里只有程序（外加工站预置配置 station-config/ 和启动脚本），不带任何数据、数据库与现网配置：
#    产线数据以主数据服务端为准，终端装好接入后自动同步，所以发版到第 6 步就结束了，没有「往包里补数据」这一步。
#    打包脚本的最后一道闸会检查产物里没有 data/、*.db、现网 *.conf，CI 出的包同样经过这道闸。
```

升级产线机器：在主服务端控制台「系统更新」页上传（或从 GitHub Releases 拉取）这个包，各终端在线更新；或者下载对应平台的包，按[部署手册的升级步骤](DEPLOY.md)操作。**从 0.15.1 及更早的版本升上来时第一次要手动**（旧版本的在线安装在 Windows 上有已知问题），见部署手册 3.4。

### 3.4 本机装不全环境也能发版

打包需要的 Node、PyInstaller、Linux 环境都不用装在本机——**发版只要求本机能 push**，构建全部发生在 GitHub 的服务器上。比如本机没有 Node 时，前端构建由 CI 的 `npm ci && npm run build` 完成；Linux 包由 GitHub 的 Ubuntu 虚拟机构建（本机没有 WSL/Docker，这正是当初选 CI 出包的原因）。

## 4. 工作流文件在哪、改了会怎样

`.github/workflows/ci.yml` 一份文件管全部。要加检查（比如代码风格）就在里面加一个 step；要改发版触发条件（比如推 main 就自动发版）改 `on:` 段。YAML 对缩进敏感，改完推一个不重要的分支试跑，别直接在 main 上试。

常见调整：

| 想做什么 | 改哪 |
| --- | --- |
| 加跑测试的分支（比如 `dev`） | `on.push.branches` 列表 |
| 测试多跑几个 Python 版本 | `test` job 的 `matrix` |
| 发版前强制人工确认 | 把 `release` job 的 `if` 条件改成 `workflow_run` 或改用 `workflow_dispatch`（需要再了解 GitHub Actions 一点，先照抄现结构改最小步） |
| Node / Python 换版本 | `setup-node` 的 `node-version` / `setup-python` 的 `python-version` |

## 5. 和本仓库其他文档的关系

- 装包上产线 → [部署手册](DEPLOY.md)（Windows 免安装 / Linux systemd、升级、备份迁移）
- 接口有改动 → [接口参考](API.md)（有测试守着：接口不写进文档 CI 会红）+ [变更记录](CHANGELOG.md)
- 后续规划（共库中心化、中心+边缘架构）→ [路线图](ROADMAP.md)
- 日常操作与故障排查 → [用户使用手册](USER_MANUAL.md) / [故障排查手册](TROUBLESHOOTING.md)
