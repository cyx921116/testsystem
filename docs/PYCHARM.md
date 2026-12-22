# PyCharm 开发环境指南

> 适合谁：日常用 PyCharm 打开、修改、调试本项目的人。
> 读完你能：配好解释器 → 跑起来/调起来 → 在 PyCharm 里完成测试、提交、推送的完整循环。
>
> 环境总览见 [新手开发指南](BEGINNER_GUIDE.md)，提交与发版规则见 [CI/CD](CI_CD.md)。

## 1. 先弄清两个 `.venv`（外层的可以删）

仓库根迁移（2026-12-06）前后各有一个虚拟环境：

| 位置 | 来历 | 状态 |
| --- | --- | --- |
| `D:\PythonPro\.venv`（**外层**） | git 根还在外层时用 uv 建的（`prompt = testsystem`），依赖与项目完全同套 | **过时的重复品，可删** |
| `D:\PythonPro\PythonPro-test\.venv`（项目内） | `uv sync` 按项目 `pyproject.toml` 建的，开发/测试实际都在用它 | ✅ 保留，PyCharm 就配它 |

删除外层的直接删文件夹即可（无任何程序引用它）；如果旧 PyCharm 工程把解释器指到了它，按第 2 节改指到项目内的 `.venv`。

## 2. PyCharm 打开项目与配置解释器

1. **打开哪个目录**：`D:\PythonPro\PythonPro-test`——仓库根迁移后这里就是 git 仓库根 + 项目根，PyCharm 打开它会自动识别 git 仓库和 Python 项目。
2. **解释器选"现有"的**：`File → Settings → Project → Python Interpreter → Add Interpreter → Add Local Interpreter → Existing`（**不要选 New**，PyCharm 默认想新建一个空环境），类型选 Virtualenv，路径填：

   ```
   D:\PythonPro\PythonPro-test\.venv\Scripts\python.exe
   ```

3. **同步依赖**：改了 `pyproject.toml`（或别人推了新依赖）后，在 PyCharm 底部 Terminal 执行：

   ```bash
   uv sync --extra hardware
   ```

   然后让 PyCharm 刷新解释器（Settings 里点一下解释器即可）。

> 注意：项目依赖用 uv 管理，PyCharm 自己的"包管理界面"装包不会写进 `pyproject.toml`——装依赖一律走 Terminal 的 `uv sync` / `uv add`。

## 3. 运行与调试后端

**跑服务**（改了 Python 代码必须重启服务才生效）：

- 方式 A（推荐，跟命令行完全一致）：Terminal 里 `uv run testsystem`；
- 方式 B（想用断点调试）：Run → Edit Configurations → 添加 **Python** 配置：
  - Script path：`src/main.py`（等价于 `python -m testsystem` 的入口）
  - Working directory：`D:\PythonPro\PythonPro-test`（必须是项目根，数据库/配置都按这个目录找）
  - 解释器：第 2 节配的项目 `.venv`
- 调试：给 Python 代码打断点，用同一配置点 Debug（虫子图标）即可；老化通道是独立子进程，断点只对主服务进程生效。

**跑测试**：`tests/` 目录上右键 → Run "pytest in tests"。第一次 PyCharm 会问测试框架，选 pytest、解释器用项目 `.venv`。单个测试文件/单个函数同样右键运行或调试。想加参数 `-q`：Run Configurations 里该配置的 Additional Arguments 填 `-q`。

**验证接口**：服务跑起来后浏览器开 <http://127.0.0.1:8000/docs>（先登录），每个接口能直接填参数试。

## 4. 前端开发（Vue 3 + TypeScript）

- 前端源码在 `src/testsystem/frontend/`，PyCharm 自带的编辑器高亮足够写；不用给 PyCharm 装 Node 插件。
- **改了前端必须重新构建**（页面用的是 `src/testsystem/static/` 下的构建产物）：在 PyCharm 底部 Terminal（Git Bash 或 cmd 都行）执行：

  ```bash
  npm run build
  ```

  然后浏览器 Ctrl+F5 强刷。构建报类型错误时，PyCharm 编辑器里的红色波浪线通常就是同一个问题。
- 本机没有全局 node/npm 也没关系：项目 `node_modules` 已带依赖，构建命令用上面这条即可（Node 可执行文件缺失时，见 [CI/CD](CI_CD.md)——也可以完全交给 CI 构建）。

## 5. 在 PyCharm 里做 Git 操作

仓库根 = 项目根，PyCharm 打开项目后左下角 Git 工具窗（Alt+0）就是全仓库视图：

| 操作 | PyCharm 里怎么做 | 说明 |
| --- | --- | --- |
| 看改了什么 | Alt+9（Git 日志）/ Commit 窗口（Alt+0）的 Changelist | 每个文件能双击看 diff |
| 提交 | Ctrl+K，写提交信息（格式：`类型: 中文说明`，如 `fix: 修复…`/`feat: 新增…`），点 Commit | `.awb/`、`.zcode/` 已在 .gitignore，不会被带进来 |
| 推送 | Ctrl+Shift+K（或 Git → Push），确认后点 Push | 网络断连报错就等一会再推（这台机器到 GitHub 时通时断） |
| 拉取/更新 | Git → Pull | 多台电脑协作前先 Pull |
| 切分支 | 右下角分支小部件（或 Git → Branches） | `main` 可发布、`test` 试验场 |
| 查看历史 | Alt+9 日志视图 | 能看每个提交改了哪些文件 |

**提交流程和规则**（什么能进仓库、版本号怎么改、怎么发版）以 [CI/CD 与版本管理](CI_CD.md) 为准，PyCharm 只是换了个人机界面。push 后去 GitHub → Actions 看绿勾/红叉（PyCharm 里也能看：Git 日志里提交旁的勾/叉图标）。

## 6. 日常写代码的完整循环

```
改代码（后端重启服务生效 / 前端 npm run build 生效）
    → 本地验证（/docs 试接口、页面操作、断点）
    → uv run pytest -q（绿了才算完）
    → PyCharm Commit（Ctrl+K）→ Push（Ctrl+Shift+K）
    → GitHub Actions 绿勾 → 完事；要发版就打 v* 标签（见 CI_CD.md）
```

动哪些文件怎么下手，看[新手开发指南第 3 节"代码地图"](BEGINNER_GUIDE.md)；改接口记得同步 `docs/API.md`（有测试守着，漏了 CI 会红）。

## 7. 查看数据（数据库）

数据是单文件 SQLite：`data/testsystem.db`（源码运行在项目根 `data/` 下）。

- PyCharm **Professional**：右侧 Database 工具窗 → 加 SQLite 数据源指向这个文件，能直接看表和跑 SQL（只读查看没问题，别在服务运行时改数据）；
- PyCharm **Community**：没有 Database 工具，用免费工具 DB Browser for SQLite 打开同一个文件。

## 8. 常见坑

| 现象 | 原因与处理 |
| --- | --- |
| PyCharm 里跑测试报找不到 `testsystem` 包 | 解释器不是项目 `.venv`（选成了外层 `.venv` 或 PyCharm 新建的），按第 2 节改回来 |
| 改了代码没效果 | 后端没重启服务 / 前端没 `npm run build` |
| PyCharm 提示缺少依赖（红色 import） | 解释器选错，或 `uv sync --extra hardware` 没跑 |
| Terminal 里 `uv` / `npm` 不认识 | PyCharm Terminal 用的是系统 PATH：uv 装在 `%USERPROFILE%\.local\bin`（重开 Terminal 生效）；npm 见第 4 节 |
| 断点在老化通道里不停 | 老化通道是独立子进程，主进程断点管不到它；老化问题先看通道报错和服务日志 |
| Commit 时列出 `.zcode/` 下的文件 | 已在 .gitignore；若还看到说明该文件此前被跟踪过，`git rm --cached` 一次即可 |

## 9. 项目根目录里每一项是什么（能不能删）

按"会不会进 GitHub"分三类——这决定了删掉之后是"能重建"还是"真没了"。

**第一类：源码与配置（进 GitHub，核心资产，跟着 git 走，别动）**

| 项目 | 干什么 |
| --- | --- |
| `src/` | **全部源码**：`src/main.py` 启动入口；`src/testsystem/` 后端包（`app.py` 全部接口、`executor.py` 测试执行、`protocols.py` 通讯协议、`database.py` 数据库、`auth.py` 登录权限、`aging.py` 老化……）；`src/testsystem/frontend/` 前端源码；`src/testsystem/static/` 前端**构建产物**（页面实际从这里读） |
| `tests/` | 约 1200 个自动化测试（pytest，只收集这个目录），push 后 CI 跑的就是它们 |
| `docs/` | 全部文档（API 参考、部署手册、新手指南、CI/CD、故障排查、路线图……） |
| `packaging/` | 打包发版：`build.py` 构建脚本、`testsystem.spec`（PyInstaller 配置）、`linux/` systemd 安装、`windows/` 启动 .bat |
| `.github/workflows/ci.yml` | CI/CD 流水线：push 自动检查、打 tag 自动出双平台发布包 |
| `pyproject.toml` | Python 项目清单：依赖列表、版本号（与 `version.py` 同步）、入口命令 |
| `uv.lock` | 依赖的精确版本锁——保证每台电脑装到的版本完全一致 |
| `package.json` / `package-lock.json` | 前端依赖清单（npm） |
| `tsconfig.json` / `vite.config.ts` | TypeScript 配置 / 前端构建配置（产物进 `static/`） |
| `.gitignore` / `.gitattributes` | 哪些文件不进 git / 换行符规则 |
| `README.md` | 项目总览 + 文档索引 |

**第二类：工具自动生成（不进 GitHub，删了能用命令重建）**

| 项目 | 干什么 | 重建命令 |
| --- | --- | --- |
| `.venv/` | Python 虚拟环境（依赖装在这） | `uv sync --extra hardware` |
| `node_modules/` | 前端依赖 | `npm ci` |
| `build/` / `dist/` | PyInstaller 打包的中间产物 / 发布包 | 重新打包（[部署手册第二节](DEPLOY.md)） |
| `.pytest_cache/` | pytest 缓存 | 自动 |
| `.idea/` | **PyCharm 项目配置**（解释器路径、窗口布局） | PyCharm 重新配置（第 2 节） |
| `.zcode/` | ZCode 工具目录 | 与项目无关 |

**第三类：运行数据与手写脚本（不进 GitHub，删了找不回来）**

| 项目 | 干什么 |
| --- | --- |
| `data/` | **运行数据**：`testsystem.db`（数据库——测试报告、SN、账号全在这）、`firmware/` 固件仓、`backups/` 备份、`logs/` 服务日志；还有你自己写的台架调试脚本（`carvera_com5_*.py` 等，这些没进 git，只存在这台电脑） |
| `.python-version` | uv 记录的 Python 版本（3.12） |
| `.git/` | git 仓库本体（全部历史）——**绝对不能删** |

一句话：第一类跟着 git 走，任何电脑 clone 下来都有；第二类是各台电脑自己的"工作台面"，命令能重建；第三类是这台电脑独有的数据，`data/` 要备份好（系统设置里的自动备份只备份数据库和固件仓，`data/` 里你手写的脚本要自己留档）。

## 10. 在其他电脑上开发

**CI/CD 不需要在电脑上做任何配置**——检查和发版都在 GitHub 侧自动完成：push 到 `main`/`test` 自动触发检查，任何一台电脑打 `v*` 标签都会出双平台发布包。新电脑只负责写代码和 push：

1. 装基础工具：Python 3.12+ 和 [uv](https://docs.astral.sh/uv/)（改前端才需要 Node.js 22）；PyCharm 从官网装；
2. PyCharm → **Get from VCS** → 登录 GitHub（仓库是私有的，需要你自己的账号授权）→ 选 `testsystem` → Clone；
3. Terminal 里 `uv sync --extra hardware` 建本项目 `.venv`，PyCharm 解释器指向它（第 2 节）；
4. `uv run testsystem` 起服务验证（浏览器 <http://127.0.0.1:8000>，默认账号见 [部署手册](DEPLOY.md)）；
5. 首次 push 时 PyCharm / Git 凭据管理器会弹 GitHub 登录，登录一次即可；
6. **要在这台电脑跑真实数据**：产线基础数据（流程库、固件仓、加工文件）已随仓库 `src\data\` 入库，新克隆自带、发布包也会打进；只有运行期产生的本地数据（报告、SN 记录、日志）不在 GitHub 上，需要时从原电脑把 `data\` 拷过来；
7. 确认能跑、能推之后，原电脑上的旧目录就是普通文件夹了，可随意处置。

注意：一台电脑上的本地数据（测试报告、SN 记录）不会自动同步到另一台——多机共享数据已经用「主数据服务端（Hub）」实现（流程 / 固件下发、测试数据上行），部署见 [HUB_DEPLOY.md](HUB_DEPLOY.md)；「工位直连中心 PostgreSQL」的共库方案仍只是路线图里的备选，见 [路线图](ROADMAP.md)。
