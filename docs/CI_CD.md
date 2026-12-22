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

### 3.2 版本号改哪里（两处由 CI 校验 + 一段文档 + tag）

版本号遵循"主.次.修订"（如 `0.12.1`）：**修 bug 或小改进加修订号，新功能加次版本号，不兼容的接口/流程格式变化加主版本号**。

| 位置 | 内容 |
| --- | --- |
| `src/testsystem/version.py` | `APP_VERSION = "0.12.0"`（健康检查、自检、日志显示的版本） |
| `pyproject.toml` | `version = "0.12.0"`（包元数据） |
| `docs/CHANGELOG.md` | 顶部「未发布」一节改成正式版本号和日期：新增 / 变化 / 修复 / 升级注意（改了接口或流程格式必须写） |
| tag | `v0.12.1`（打 tag 触发发版，见下一节） |

`version.py` 与 `pyproject.toml` 这两处改齐才算改完——CI 里有一个专门的小步骤在管这两个文件，不一致直接红；CHANGELOG 与 tag 名是人工约定，CI 不校验。`build.py` 构建前也会核对两处版本号，不一致直接报错。

### 3.3 发版步骤（照抄即可）

```bash
# 1. 确认 main 是绿的（最近一次 push 的 CI 全部绿勾）
# 2. 改版本号两处（version.py + pyproject.toml）+ 把 CHANGELOG「未发布」一节改成正式版本号和日期
# 3. 提交
git add -A -- . ':(exclude).awb' ':(exclude).zcode'
git commit -m "chore(release): v0.12.1"
# 4. 打 tag 并推送（tag 推上去才会触发发版！）
git tag v0.12.1
git push origin main
git push origin v0.12.1
# 5. 打开 GitHub → Actions，等 package + release 两个 job 变绿（约 10~20 分钟）
# 6. GitHub → Releases 页面：新 Release 下挂着 Windows zip 和 Linux tar.gz 两个包——
#    CI 的 package job 会在打包后自动执行 `build.py --inject-data`，
#    把仓库里已入库的 src/data（产线流程库 + 固件仓 + 加工文件）注进包内 testsystem/data/，
#    默认脱敏（账号哈希与会话密钥不进包，解压首启重建 admin/admin123、operator/operator123）。
#    所以发版到第 6 步就结束了，不需要再手工补数据。
# 7.（仅补救用）CI 注入失败或要在本地重打带数据的包时，才手动执行：
python packaging/inject_release.py --tag v0.12.1
#    - 下载两个平台的基础包、注进 src/data、替换 Release 上的同名资产并核对 digest；
#      只处理单个平台：--only windows / --only linux；注入过的包在临时目录留 .injected 标记，重跑不会重复注入
#    - 确实要连现网账号一起分发时加 --keep-credentials（这样的包不要外发）；
#    - 注意：包里仍有 MES 上报配置、操作日志等现网业务数据，Release 必须保持仓库私有
```

升级产线机器：下载对应平台的包，按[部署手册的升级步骤](DEPLOY.md)操作（先备份数据目录，再换程序目录）。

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
