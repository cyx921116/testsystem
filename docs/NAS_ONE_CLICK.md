# NAS 一键部署 / 升级 / 回滚

> 关联文档：[NAS_PRODUCTION_ENV.md](NAS_PRODUCTION_ENV.md)（当前 NAS 的目录、端口、防火墙与手工升级步骤）、
> [HUB_MIGRATE_WIN_TO_NAS.md](HUB_MIGRATE_WIN_TO_NAS.md)（Windows 上的 Hub 搬到 NAS）、[HUB_DEPLOY.md](HUB_DEPLOY.md)（部署总览）、
> [HUB_CONSOLE.md](HUB_CONSOLE.md)（控制台怎么用）
>
> 适用版本：0.18.x 起的脚本（`packaging/docker/`）。脚本在本机用假 docker / 假 ssh 跑通了全部路径，
> **在真实 NAS 上还没有执行过这一版脚本**：第一次请在维护窗口执行，先 `--status`、`--dry-run` 看清楚再发。

主数据服务端（Hub）在 NAS 上以 Docker 容器运行。以前每次升级要手工走十几步（构建前端、传源码、装 buildx、构建、备份、改 compose、
切容器、验证、清理），任何一步漏了都可能让产线 Hub 停在半路。现在两个脚本把这些步骤固化成一条命令，并补上了以前没有的三道保险：
**升级前自动备份、新版本起不来自动回滚、构建产物自动清理**。

## 1. 一眼看懂

| 脚本 | 在哪跑 | 干什么 |
| --- | --- | --- |
| `packaging/docker/publish-nas.sh`（Windows 另有 `publish-nas.bat` 包装） | 开发机 | 构建前端 → 把当前工作区打成源码包 → 上传 → 登录 NAS 调用下一个脚本；`--status` 看现状、`--rollback` 回滚、`--dry-run` 只看计划 |
| `packaging/docker/deploy-nas.sh` | NAS（由上面的脚本自动上传并调用，也能手工跑） | 导入 / 构建镜像 → 升级前备份 → 改 compose 镜像 → 自检 → 重建容器 → 等健康检查；失败自动回滚；清理构建产物 |

一条命令（在仓库任意位置执行）：

```bash
# Git Bash / PyCharm 的 Git Bash 终端
bash packaging/docker/publish-nas.sh                  # 生产环境（http://<NAS>:8100）
bash packaging/docker/publish-nas.sh --target all     # 生产 + 调试两套一起发
bash packaging/docker/publish-nas.sh --target debug   # 只发调试环境（8101）
```

```bat
:: cmd / PowerShell（包装会自己找 Git Bash）
packaging\docker\publish-nas.bat --target all
```

第一次用，先看不动任何东西的两条：

```bash
bash packaging/docker/publish-nas.sh --status          # NAS 上两套环境现在跑的镜像、健康、版本
bash packaging/docker/publish-nas.sh --dry-run --target all   # 打印完整计划和 NAS 现状，不上传、不执行
```

## 2. 前提

| 项 | 要求 |
| --- | --- |
| 开发机 | Git for Windows（提供 bash、tar、ssh、scp；Linux / macOS 自带）；Node.js + npm（构建前端）；能用 SSH **密钥或密码**登录 NAS |
| NAS | 群晖 Container Manager / 威联通 Container Station / 任意 Docker；构建时要能访问 GitHub（临时下载 buildx）、Python 基础镜像源、ghcr.io（uv）、Debian 软件源（tzdata）。NAS 上**不需要事先放任何东西**——脚本和源码每次都由开发机上传，结束后清掉 |
| 默认连接 | `root@192.168.0.164`；生产 `/volume1/docker/testsystem`（8100），调试 `/volume1/docker/testsystem-debug`（8101）。要改用 `--nas`、`--prod-dir`、`--debug-dir`、`--prod-port`、`--debug-port`，或环境变量 `NAS_SSH` |

部署目录和端口不要带空格。SSH 第一次连接会问是否信任主机密钥，照常回答即可。

## 3. 发布时发生了什么（publish-nas.sh）

按顺序：

1. **预检**：两个脚本是 LF 换行；`Dockerfile` 不带 `# syntax=` 指令（NAS 连不上 Docker Hub，带了会在构建前卡死，直接拒绝发布）；
   读版本号（`pyproject.toml` 的 `version`，就是镜像标签 `testsystem:<版本>`）；前端产物是否比源码旧。
2. **读 NAS 现状**（只读）：每套环境 compose 里的镜像、容器健康状态、`/api/health` 上报的版本。
3. **打印计划并等你确认**（`-y` 跳过）：版本、目标、前端怎么处理、未提交改动的数量、每套环境将在 NAS 上执行的命令。
4. **构建前端**：`npm run build`（没有 `node_modules` 先 `npm ci`）。`--no-frontend` 跳过，但产物比源码旧时会拒绝，确认不要紧再加 `--allow-stale-frontend`。
5. **打源码包**：打的是**工作区现在的样子**（含未提交的改动），只放 `pyproject.toml`、`uv.lock`、`README.md`、`src/`、`packaging/`；
   不带前端源码（镜像只要 `static/` 里的构建产物）、`src/data`（不进 wheel）、依赖和缓存，约 6 MB。
6. **上传**到 NAS 的 `/tmp/testsystem-deploy-<时间>/`：`deploy-nas.sh` 和源码包。`scp -O` 失败（群晖禁了 SFTP 等）会自动改用 ssh 流式上传。
7. **逐套环境调用 `deploy-nas.sh`**（第 4 节）。同一份源码只在第一套环境构建一次。
8. **收尾**：成功 → 删掉 NAS 临时目录和本机源码包，再打印一次现状和回滚命令；失败 → 非零退出，**保留** NAS 临时目录并打印登录 NAS 重跑的命令，后面的环境不再执行。

## 4. NAS 侧做了什么（deploy-nas.sh）

- **镜像**：源码包解压到临时目录当构建上下文。镜像上记着源码包的哈希标签 `testsystem.source_sha256`：标签相同就跳过构建，源码变了就重建
  （`--rebuild` 强制）。同一个版本号重打时，旧镜像先另存为 `testsystem:<版本>-prev-<时间>`，回滚不受影响。NAS 没有 buildx 插件时
  临时下载 v0.12.1 到 `/usr/local/lib/docker/cli-plugins/`（Dockerfile 用了 `RUN --mount=type=cache`，群晖 Docker 24 自带的构建器不支持）。
- **升级判定**：正在跑的容器镜像 ID 和目标镜像不同 = 升级（同版本号重打也算）。
- **升级前备份**（默认做，`--no-backup` 关闭）：在运行中的容器里调程序自带的 `BackupManager`，生成控制台「数据维护」同款的
  `hub-data/backups/testsystem-pre-update-<时间>.zip`（hub.db 在线备份 + 固件仓、报告等数据目录 + 清单），服务不用停；
  控制台里能看到，也能用 `--restore` 恢复。容器没在跑时用一次性容器做。
- **compose**：已有 `docker-compose.yml` **只改 `image:` 那一行**（改前留一份 `.bak.<时间>`），端口、卷、环境变量这些现场定制原样保留；
  文件不存在才按模板生成；`--regenerate-compose` 强制按模板重写（旧文件同样留备份）。
- **自检闸门**：用新镜像跑一遍 `docker compose run --rm -T hub --hub --check`（只检查目录可写、页面文件、端口，不动数据库）；
  不通过就把 compose 恢复原样，不切换，正在跑的旧版本不受影响。
- **切换**：`docker compose up -d`（同标签重打时加 `--force-recreate`），等健康检查通过（最长 90 秒）。
- **失败自动回滚**（默认做，`--no-rollback` 关闭）：新版本没通过健康检查 → 停容器 → compose 镜像改回旧的 → 用升级前备份
  `--hub --restore` 还原数据 → 重新启动 → 等健康。升级记录标成 `rolled-back`，脚本以非零退出。
- **升级记录** `last-upgrade.env`（部署目录下，仅 root 可读）：`from_image`、`to_image`、`backup`、`result`、时间；中途失败也留着，可按它手工回滚。
- **清理**（默认做）：临时解压的源码、临时安装的 buildx 及其状态目录、构建缓存、构建期基础镜像（`python:3.12-slim`、`ghcr.io/astral-sh/uv`）。
  `--keep-source` / `--keep-build-cache` / `--keep-buildx` 保留。旧的 `testsystem:<旧版本>` 镜像**不会自动删**，留着回滚。
- **不会做的事**：不覆盖已有的 `testsystem-hub.conf`，不碰 `hub-data/` 里的数据，不重启镜像没变的容器——Hub 每次重启都会轮换登录密钥，
  所有人要重新登录，所以"什么都没变"时脚本只报告状态。

## 5. 常用操作

| 想做什么 | 命令 |
| --- | --- |
| 发生产 | `bash packaging/docker/publish-nas.sh` |
| 生产 + 调试一起发 | `bash packaging/docker/publish-nas.sh --target all` |
| 只发调试 | `bash packaging/docker/publish-nas.sh --target debug` |
| 看 NAS 现状 | `bash packaging/docker/publish-nas.sh --status` |
| 只看计划 | `bash packaging/docker/publish-nas.sh --dry-run [--target all]` |
| 回滚到上一次升级前 | `bash packaging/docker/publish-nas.sh --rollback [--target all]` |
| 用别的机器 `docker save` 出来的镜像，不在 NAS 构建 | `bash packaging/docker/publish-nas.sh --image-tar dist/testsystem-<版本>-amd64.tar` |
| NAS 上已有镜像，只做切换 / 启动 | `bash packaging/docker/publish-nas.sh --skip-build` |
| 源码没变也要重建 | `bash packaging/docker/publish-nas.sh --rebuild` |
| 前端没改、跳过 `npm run build` | `bash packaging/docker/publish-nas.sh --no-frontend` |
| 调试环境保留构建缓存，方便反复重打 | `bash packaging/docker/publish-nas.sh --target debug --keep-build-cache` |
| 不询问确认 | 加 `-y` |
| 其它 NAS 侧选项透传 | `--nas-args "--no-backup --regenerate-compose"` |
| 直接在 NAS 上看状态 | `sudo bash /tmp/testsystem-deploy-*/deploy-nas.sh --dir /volume1/docker/testsystem --status`（目录还在时） |

在 NAS 上手工跑（有源码包或镜像 tar 时）：

```bash
sudo bash deploy-nas.sh --source-tar /tmp/testsystem-src-<版本>.tar.gz --dir /volume1/docker/testsystem --port 8100
sudo bash deploy-nas.sh --source-tar /tmp/testsystem-src-<版本>.tar.gz --dir /volume1/docker/testsystem-debug --port 8101 --no-discovery
sudo bash deploy-nas.sh --image-tar /volume1/docker/testsystem/backups/testsystem-<版本>-amd64.tar --dir /volume1/docker/testsystem --port 8100
sudo bash deploy-nas.sh --dir /volume1/docker/testsystem --status
sudo bash deploy-nas.sh --dir /volume1/docker/testsystem --rollback
```

## 6. 回滚

数据库结构只向前迁移、不能降级，所以回滚必须"换回旧镜像 + 用升级前备份还原数据"两步一起做，脚本都包了：

```bash
bash packaging/docker/publish-nas.sh --rollback              # 生产
bash packaging/docker/publish-nas.sh --rollback --target all # 生产 + 调试
```

- 依据是部署目录里的 `last-upgrade.env`：`from_image` 的镜像必须还在 NAS 上（脚本从不自动删旧镜像和 `-prev-` 标签），备份 zip 还在就还原数据，不在就只换镜像并提示。
- 升级后新版本起不来的情形脚本已经自动回滚过一次，记录里 `result=rolled-back`；之后修好再发就是一次新的升级。
- 回滚后数据库回到升级那一刻，升级之后产生的数据不在里面。终端在 Hub 不可用期间的数据存在本地队列、Hub 恢复后自动补传，
  所以真正会丢的只有升级后到回滚之间**已经上传成功**的报告——回滚前先权衡，必要时先在控制台导出。
- 只能回到最近一次升级之前；更早的要用控制台「数据维护」里的历史备份手工恢复：
  ```bash
  cd /volume1/docker/testsystem && docker compose stop hub
  docker compose run --rm -T hub --hub --restore /data/backups/<备份文件>.zip
  docker compose up -d
  ```
- 没有开发机、要直接在 NAS 上回滚：
  ```bash
  export PATH=/var/packages/ContainerManager/target/usr/bin:$PATH
  cd /volume1/docker/testsystem
  docker compose stop hub
  sed -i 's#image: testsystem:<新版本>#image: testsystem:<旧版本>#' docker-compose.yml   # 旧版本看 last-upgrade.env 的 from_image
  docker compose run --rm -T hub --hub --restore /data/backups/<升级前备份>.zip              # 没做备份就跳过这一行
  chown -R 10001:10001 hub-data
  docker compose up -d && docker compose ps && curl -s http://127.0.0.1:8100/api/health
  ```

## 7. 选项速查

### publish-nas.sh（开发机）

| 选项 | 说明 |
| --- | --- |
| `--target prod\|debug\|all` | 发到哪套环境，默认 `prod`；`--status` 固定看两套 |
| `--nas user@host` | NAS 的 SSH 地址，默认 `root@192.168.0.164`（环境变量 `NAS_SSH`） |
| `--prod-dir` / `--debug-dir` / `--prod-port` / `--debug-port` | 两套环境的部署目录与端口，默认见第 2 节 |
| `--no-frontend` | 不重新构建前端 |
| `--allow-stale-frontend` | 前端产物比源码旧也继续 |
| `--image-tar FILE` | 上传别处 `docker save` 的镜像并导入，不在 NAS 构建 |
| `--skip-build` | 不构建，用 NAS 上已有镜像 |
| `--rebuild` | 源码没变也重新构建 |
| `--no-backup` / `--no-rollback` | 透传：切换前不备份 / 失败不自动回滚（不建议） |
| `--keep-source` / `--keep-build-cache` | 透传：NAS 上保留解压的源码 / 构建缓存 |
| `--nas-args "…"` | 追加给 deploy-nas.sh 的其它参数 |
| `-y, --yes` | 不询问确认 |
| `--dry-run` / `--status` / `--rollback` | 只看计划 / 只看现状 / 回滚 |
| `-h, --help` | 帮助 |

### deploy-nas.sh（NAS）

| 选项 | 说明 |
| --- | --- |
| `--dir DIR` / `--port PORT` | 部署目录、宿主机端口（容器内固定 8100） |
| `--source-tar FILE` / `--source DIR` | 源码包（解压到临时目录，结束删除）/ NAS 本机源码目录 |
| `--image-tar FILE` / `--skip-build` / `--rebuild` | 导入镜像 tar / 用已有镜像 / 强制重建 |
| `--version VER` / `--image NAME:TAG` | 镜像版本标签（默认取源码 pyproject.toml）/ 直接指定镜像名 |
| `--no-backup` / `--no-rollback` | 切换前不备份 / 失败不自动回滚 |
| `--rollback` / `--status` | 回滚上一次升级 / 只看状态 |
| `--regenerate-compose` | 已有 compose 也按模板重新生成 |
| `--restore ZIP` | 启动前先用备份 zip 恢复数据（迁移用） |
| `--https` / `--no-discovery` / `--nas-ip IP` / `--site-code CODE` | 只在生成新配置时生效：`secure_cookie = true` / 关闭终端自动发现（不映射 UDP）/ `advertise_url` 用的 IP / 站点标识 |
| `--keep-source` / `--keep-build-cache` / `--keep-buildx` | 结束后保留解压源码 / 构建缓存与基础镜像 / 临时 buildx |
| `-h, --help` | 帮助 |

环境变量（命令行优先）：`DEPLOY_DIR`、`HOST_PORT`、`NAS_IP`、`VERSION`、`IMAGE`、`IMAGE_TAR`、`SECURE_COOKIE`、`SITE_CODE`、
`BUILDX_VERSION`（默认 0.12.1）、`BUILDX_PLUGIN_DIR`（默认 `/usr/local/lib/docker/cli-plugins`）、`WORK_ROOT`（临时目录，默认 `/tmp`）。

## 8. 排障

| 现象 | 处理 |
| --- | --- |
| `取不到 NAS 现状：确认能 SSH 登录 …` | 开发机先手工 `ssh root@192.168.0.164` 试一次（接受主机密钥、确认密钥或密码能登录）；NAS 防火墙只放行局域网 |
| `警告：scp 上传失败，改用 ssh 流式上传` | 正常：群晖禁了 SFTP，或本机 scp 版本不认 `-O`，脚本自动换了通道 |
| `缺少命令 node` / `npm` | 装Node.js，或 `--no-frontend`（产物不旧时） |
| `前端产物比源码旧` | 去掉 `--no-frontend` 让脚本构建；确认不要紧加 `--allow-stale-frontend` |
| `Dockerfile 带 # syntax=docker/dockerfile:1` | 删掉 Dockerfile 首行那一句再发（见 [NAS_PRODUCTION_ENV.md](NAS_PRODUCTION_ENV.md) 第 7 节的说明） |
| `… 是 CRLF 换行` | `git add --renormalize packaging/docker/*.sh`，或编辑器把换行改成 LF |
| NAS 上 `没有找到 docker` | 群晖套件中心装 Container Manager；脚本会自动把 `/var/packages/ContainerManager/target/usr/bin` 加进 PATH |
| `下载 buildx 失败` | NAS 访问不了 GitHub：在别的机器下载 `buildx-v0.12.1.linux-amd64` 放到 `/usr/local/lib/docker/cli-plugins/docker-buildx` 并 `chmod +x`，再重跑；或改用 `--image-tar` |
| 构建卡在拉取镜像 | NAS 访问不了 Docker Hub：`python:3.12-slim` 要走 `dockerd.json` 里的国内镜像源（12-31 那次就是这样通过的）；仍不行就在别的机器构建后 `--image-tar` |
| `自检未通过：已把 docker-compose.yml 恢复…` | 旧版本还在跑、没有切换。按自检输出修正（多半是 `data_dir` 没写 `/data`、配置文件语法错）后重跑 |
| `健康检查未通过` 后紧跟 `自动回滚` | 新版本起不来，已回到旧版本并还原数据。看 `docker compose logs --tail=200 hub` 和 `hub-data/logs/testsystem.log`，修好再发 |
| `docker-compose.yml 里有 N 行 image:，不敢自动修改` | compose 里有多个服务；手工改 `hub` 的 `image`，或 `--nas-args "--regenerate-compose"` 按模板重写（会丢掉模板之外的定制） |
| `升级前的镜像 … 已不在本机` | 旧镜像被手工删了：只能换回任一还存在的旧镜像（改 compose 的 `image` 后 `docker compose up -d`），数据用控制台历史备份恢复 |
| 升级后页面还是旧的 | 浏览器缓存：强刷（Ctrl+F5）；再查 `/api/health` 的 `version` 是否已是新版本 |
| 调试环境（8101）登录后把生产（8100）挤掉线 | 浏览器 Cookie 不区分端口，调试请用无痕窗口或另一个浏览器（见 [NAS_PRODUCTION_ENV.md](NAS_PRODUCTION_ENV.md) 第 4 节） |
| 发布失败后想手工重跑 | 输出里打印了 `bash /tmp/testsystem-deploy-<时间>/deploy-nas.sh …`，登录 NAS 执行即可（临时目录在失败时保留） |

## 9. 安全与清理约定

- NAS 上只留运行中的镜像、容器、配置和数据：源码、脚本、buildx、构建缓存在成功后自动清掉；失败时临时目录保留，排查完 `rm -rf /tmp/testsystem-deploy-*`。
- 旧的 `testsystem:<版本>` 镜像和 `-prev-` 标签是回滚的依据，不自动删。新版本稳定运行几天后手工清理：
  `docker images | grep testsystem` → `docker image rm testsystem:<旧版本>`。
- 升级前备份是 `pre-update` 类型，程序只保留最近 3 份（自动轮换）；要长期留存就到控制台「数据维护」下载。
- 传输全部走 SSH；NAS 上不保存任何 git 凭据；`last-upgrade.env` 权限 600。
- 公网访问的要求不变：必须 HTTPS + 反向代理 + 改初始密码 + `login_hints = false`，见 [NAS_PRODUCTION_ENV.md](NAS_PRODUCTION_ENV.md) 第 8 节。

## 10. 和手工步骤的关系

[NAS_PRODUCTION_ENV.md](NAS_PRODUCTION_ENV.md) 第 7 节的手工步骤（开发机构建导出 tar、或在 NAS 上临时装 buildx 构建）仍然有效，
适用于脚本不可用、或要完全手工控制每一步的场合。脚本做的就是把那两节固化，并补上备份、回滚和清理。
已经用手工方式部署好的 NAS（例如 12-31 部署的 0.17.x）不需要任何准备：脚本看到部署目录里有 compose 和在跑的容器，就按升级处理。

## 11. 已经验证了什么、还没验证什么

- 本机（没有 Docker）用假的 docker / ssh / scp 把两个脚本跑了 22 个场景、158 项断言：首次部署、升级、新版本不健康自动回滚、
  同版本号重打、显式回滚、状态查看、导入镜像 tar、同源码跳过构建、保留 / 清理开关、自检失败不切换、buildx 下载失败、
  scp 失败回退流式上传、NAS 脚本失败时本机返回非零并保留临时目录等。
- `publish-nas.bat` 在 cmd 下能找到 Git Bash 并把参数透传给脚本。
- **还没做的**：在真实 NAS 上完整跑一次这一版脚本（含 buildx 下载、镜像构建、容器重建）。第一次上生产请按第 1 节的顺序：
  `--status` → `--dry-run --target all` → 先发 `--target debug` 验证 → 再发生产。
