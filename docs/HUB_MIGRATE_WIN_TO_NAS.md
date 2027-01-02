# Hub 从 Windows 迁移到 NAS 部署手册

> 适用场景：主数据服务端（Hub）目前以 Windows 发布包运行（`testsystem.exe --hub`，8100 端口，`hub-data\` 数据目录），
> 要整体搬到 NAS 上以 Docker 容器运行。测试终端（工位机）仍留在 Windows，不需要迁移。
>
> 关联文档：[HUB_DEPLOY.md](HUB_DEPLOY.md)（Hub 部署总览：第 4 节 NAS / Docker、第 5 节异地访问、第 6 节备份恢复、第 7 节升级）、
> [HUB_CONSOLE.md](HUB_CONSOLE.md)（控制台使用）、[HUB_ARCHITECTURE.md](HUB_ARCHITECTURE.md)（协议与数据模型）、
> [DEPLOY.md](DEPLOY.md)（终端部署）、[CLOUD_HUB.md](CLOUD_HUB.md)（两级部署）、
> [NAS_ONE_CLICK.md](NAS_ONE_CLICK.md)（搬完以后的日常升级：一键脚本 `publish-nas.sh` / `deploy-nas.sh`，含升级前备份与回滚）

迁移本质上只搬三样东西：**数据目录 `hub-data`**（或它的控制台备份 zip）、**配置文件 `testsystem-hub.conf`**、
**终端连接的地址**。账号、流程、产品与工站、固件、报告、终端列表和每台终端的 token 都在数据目录的 `hub.db` 里，
**已接入的终端不需要重新填接入码、不需要重新发 token**，只要把地址指到新 Hub 即可。

## 0. 迁移前后对照

| 项目 | 迁移前（Windows） | 迁移后（NAS） |
| --- | --- | --- |
| 运行方式 | 发布包：`testsystem.exe --hub`（或 `启动主服务端.bat`） | Docker 容器：同一个程序，镜像入口 `testsystem --hub` |
| 程序目录 | `Pilot\testsystem\` | Docker 镜像（不打紧：容器只读镜像，不往程序目录写） |
| 数据目录 | `Pilot\hub-data\`（0.15.1 及更早版本在 `Pilot\testsystem\hub-data\`） | NAS 上的 `/volume1/docker/testsystem/hub-data`（挂到容器 `/data`） |
| 配置文件 | `Pilot\testsystem-hub.conf` | `/volume1/docker/testsystem/testsystem-hub.conf`（只读挂到容器 `/etc/testsystem/testsystem-hub.conf`） |
| 端口 | TCP 8100（自动发现再要 UDP 8100） | 宿主机映射 `8100:8100`（自动发现再要 `8100:8100/udp`） |
| 访问地址 | `http://<旧电脑 IP>:8100` | `http://<NAS 局域网 IP>:8100`（或复用旧电脑的 IP，见 5.2） |

> NAS 上的程序**必须**用 Docker 容器运行（群晖 Container Manager、威联通 Container Station 或任何 Docker 环境）。
> 没有 Docker 的普通 Linux 机器部署方式见 [HUB_DEPLOY.md 第 3 节](HUB_DEPLOY.md)，不在本文范围。

## 1. 迁移前确认（Windows 侧）

### 1.1 记录现状

动手前先把下面几项记下来，迁移完成后逐项核对：

| 项 | 怎么查 |
| --- | --- |
| Hub 当前版本 | 浏览器打开旧地址看控制台；或 `curl http://<旧IP>:8100/api/health`，返回里 `version` 字段；或 `testsystem.exe --hub --check` 打印的版本 |
| 数据目录实际位置 | 控制台「系统概览」里有「数据目录」一行；或启动窗口/`hub-data\logs\testsystem.log` 里打印的路径。0.16.0 起在发布包根目录的 `hub-data\`；0.15.1 及更早版本的旧布局在 `testsystem\hub-data\` |
| 配置文件位置 | 0.16.0 起是发布包根目录的 `testsystem-hub.conf`（与 `testsystem\` 文件夹并列）；旧布局在 `testsystem\testsystem-hub.conf` |
| 现有数量 | 控制台里记下：终端数量、流程数量、产品 / 工站数量、固件数量、报告（或测试运行）总数、账号数量 |
| 终端接入方式 | 每台终端「数据同步」页：是手填地址、还是靠「自动发现」；终端是接入码 / 开放接入 / 手动登记；`testsystem.conf` 里有没有预置 `[hub] url` |
| Hub 上的接入设置 | 控制台「终端管理」：终端自助接入方式、是否打开「允许终端自动发现本服务端」；`testsystem-hub.conf` 里的 `site_code`、`discovery_port`、`advertise_url`、`login_throttle`、`utc_offset_minutes`、SSL 证书项 |
| 云端上报 | 控制台「云端上报」是否启用（两级部署时才有，启用状态和配置都在 `hub.db` 里，随数据一起搬） |

> **版本要求**：NAS 上镜像的版本必须**大于等于**旧 Windows Hub 的版本。数据库结构只向前迁移、不支持降级。
> 建议 NAS 直接用与 Windows Hub 相同版本或最新发布版的源码构建镜像（见 3.3）。

### 1.2 选一种数据迁移方式

| 方式 | 做法 | 特点 |
| --- | --- | --- |
| **方式 A：停旧 Hub + 整目录拷贝（推荐）** | 停旧 Hub → 把整个 `hub-data` 目录拷到 NAS → 启动容器 | 数据是冻结后的一致快照，**零丢失**；日志、历史备份、已发布的更新包 `updates/` 也一起带过去 |
| **方式 B：控制台备份 zip + `--restore`** | 控制台「立即备份」→ 停旧 Hub → zip 拷到 NAS → 用一次性容器 `--hub --restore` 恢复 | 有完整性校验；备份不含日志 / 历史备份 / 更新包（`updates/` 要重新上传或拉取）；备份时刻之后、停旧 Hub 之前终端上传的数据不会在备份里 |

两种任选一种，不要混用。**不要**拿终端的备份（里面是 `testsystem.db`）来恢复 Hub。

## 2. Windows 侧操作：停服、拷数据、拷配置

### 2.1 方式 A：停旧 Hub 后整目录拷贝（推荐）

1. **选维护窗口并通知产线**。Hub 停掉期间终端仍可继续本地测试：终端保留了本地 SQLite，数据先入本地同步队列，Hub 恢复后自动补传。
2. **停止旧 Hub**：关掉 `启动主服务端.bat`（或常驻启动窗口 / 计划任务里正在跑的 Hub 进程）。
   确认窗口里不再有服务输出、`hub-data\testsystem-hub.pid` 文件消失，且旧地址已打不开、8100 端口没有监听：
   ```bat
   netstat -ano | findstr :8100
   ```
   输出里不应再有 `LISTENING`。
3. **停掉旧 Hub 的开机自启（很重要）**：双击发布包根目录的 `取消Hub开机自启.bat`；或删除当前用户「启动」文件夹（`Win+R` 输入 `shell:startup`）里的 Hub 快捷方式；或停用计划任务里启动 Hub 的项。
   **切换完成后旧 Hub 不能再自己启动**：两边各写各的数据会产生两份分叉的记录，而且终端连到哪台不确定。
4. 在 NAS 上建好目标目录（SSH 登录 NAS 后执行；群晖路径默认是 `/volume1`，威联通换成你的共享目录如 `/share/Container`）：
   ```bash
   sudo mkdir -p /volume1/docker/testsystem/hub-data /volume1/docker/testsystem/backups
   ```
5. **把整个 `hub-data` 目录拷到 NAS 本地目录** `/volume1/docker/testsystem/hub-data`，子目录原样保留：
   - 可以用群晖 File Station / 威联通 File Station 上传整个文件夹，或从 Windows 资源管理器通过 SMB 共享拷过去；
   - 或在 Windows 上执行（共享映射路径按你 NAS 的实际共享名改）：
     ```bat
     robocopy "D:\Pilot\hub-data" "\\NAS\docker\testsystem\hub-data" /E /COPY:DAT /R:2 /W:2
     ```
   - 务必包含：`hub.db`、`hub.db-wal`、`hub.db-shm`（如果有）、`artifacts\`（报告）、`firmware\`（固件仓）、`sync-outbox\`（云端上报箱）；其它子目录一并拷。
   - 拷完核对：`hub.db` 大小与 Windows 上一致（可对 `hub.db` 做一次 `Get-FileHash` / `sha256sum` 比对），主要子目录的文件数量一致。
6. 在 NAS 上把属主改成容器用户（镜像里程序以 UID/GID `10001` 运行，配置里也写死了 `user: "10001:10001"`）：
   ```bash
   sudo chown -R 10001:10001 /volume1/docker/testsystem/hub-data
   sudo chmod -R u+rwX /volume1/docker/testsystem/hub-data
   sudo rm -f /volume1/docker/testsystem/hub-data/testsystem-hub.pid   # 正常停服不会残留；有残留就删掉
   ```
   > 不要把正在使用的 `hub-data` 放在 SMB / NFS 网络共享上给容器挂载——上面的 SMB 拷贝只是文件传输，目标是 NAS 本地磁盘目录。
   > 如果 NAS 共享文件夹带 ACL 导致 `chown` 后容器仍提示数据目录不可写，改用「命名卷」方案（见 3.4 末尾）。

### 2.2 方式 B：控制台备份 zip + NAS 上恢复（可选）

1. 旧 Hub 还在运行时，打开控制台 →「系统概览」→「数据维护」→ 点**立即备份**。备份 zip 存在 `hub-data\backups\` 下
   （手动备份文件名形如 `testsystem-20261229-120000.zip`），页面可下载，也可以直接拷贝该文件。
   备份包含 `hub.db`（SQLite 在线备份接口导出，服务运行中可备）+ `artifacts/`、`firmware/`、`sync-outbox/` 等现网数据，
   以及生效的配置文件副本（只留存，恢复时不覆盖现网配置）。
   不含：`backups/`、`logs/`、`updates/`（已发布的更新包）、`restore-previous/`。
2. 备份完成后**立即停止旧 Hub 并取消开机自启**（同 2.1 第 2、3 步）。
   > 备份快照之后、停旧 Hub 之前若还有终端上传了报告，这部分数据不在备份里，但终端已经认为上传成功，不会重传。
   > 因此最好在低峰期 / 无终端上传时操作；想零丢失就用方式 A，或先暂停终端同步再备份。切换完成后新 Hub 会继续接收终端后续补传的数据。
3. 把 zip 拷到 NAS `/volume1/docker/testsystem/backups/`，并保证容器用户可读：
   ```bash
   sudo chmod 644 /volume1/docker/testsystem/backups/testsystem-20261229-120000.zip
   ```
   恢复操作见 4.2。

### 2.3 复制配置文件 `testsystem-hub.conf`

把旧机的 `testsystem-hub.conf`（位置见 1.1）拷到 NAS 的 `/volume1/docker/testsystem/testsystem-hub.conf`；
如果旧机没有这个文件（全部用默认值），按 3.2 用仓库里的 `packaging/testsystem-hub.conf.example` 新建一份。
Windows 路径、旧 IP 之类要顺手改掉（下一节给完整样例）。

## 3. NAS 侧准备

### 3.1 目录规划

```text
/volume1/docker/testsystem/          ← NAS 上的部署目录（QNAP 可换成 /share/Container/testsystem）
  docker-compose.yml
  testsystem-hub.conf                 ← 配置文件（只读挂进容器）
  hub-data/                           ← 数据目录（挂到容器 /data）：从 Windows 拷来或 restore 进来
    hub.db
    artifacts/
    firmware/
    sync-outbox/
    backups/
    updates/
    logs/testsystem.log
  backups/                            ← 放迁移用的备份 zip（方式 B）
```

准备条件：

| 项 | 要求 |
| --- | --- |
| NAS 系统 | 已装 Docker / Container Manager（群晖 DSM 7）/ Container Station（威联通） |
| SSH | 建议开启（群晖：控制面板 → 终端机和 SNMP → 启用 SSH；威联通：控制台 → Telnet / SSH），方便执行 `docker` 和 `chown`；只用界面操作也行，但恢复容器建议用命令 |
| 架构 | `uname -m` 确认：`x86_64` 用 amd64 镜像，`aarch64`（ARM 机型）用 arm64 镜像 |
| 网络 | 与测试终端在同一局域网；给 NAS 固定 IP 或 DHCP 保留地址 |
| 磁盘 | `hub-data` 所在卷有余量（报告 `artifacts/` 按年增长）；不要放在 SMB/NFS 网络挂载上 |
| 防火墙 | 放行 TCP 8100（仅限局域网网段）；要用自动发现再放行 UDP 8100 |

### 3.2 配置文件 `testsystem-hub.conf`（NAS 版）

```toml
[server]
host = "0.0.0.0"
port = 8100
# 程序自带 HTTPS 时才用（证书路径按容器内路径写，并把证书目录挂进容器）；
# 用 NAS 反向代理做 HTTPS 时这里不用配，见 6.4
# ssl_certfile = "/certs/fullchain.pem"
# ssl_keyfile = "/certs/privkey.pem"

[paths]
# 必须写容器内的绝对路径。配置文件在容器里位于 /etc/testsystem/，相对路径会按那个目录算
data_dir = "/data"

[security]
# 经 HTTPS 访问（NAS 反向代理终结 HTTPS）时改成 true，会话 Cookie 才会带 Secure 标记
secure_cookie = false
# 登录页不显示初始账号提示（缺省关闭；对异地开放必须保持 false）
login_hints = false

[log]
level = "info"

[hub]
# 与旧 Windows Hub 保持一致（单机默认 default）
site_code = "default"
# 看板“今日 / 近 7 天”的时区偏移，480 = 东八区
utc_offset_minutes = 480
login_throttle = true
# 终端自动发现用的 UDP 端口；不用自动发现可写 0
discovery_port = 8100
# 用自动发现时必须填：Docker 桥接网络里容器看到的是 172.17.x.x，终端访问不到，
# 这里要写宿主机（NAS）的局域网地址；网页端口不是 8100 时写实际映射的端口
# advertise_url = "http://192.168.1.50:8100"
```

需要从旧配置原样带过来的：`site_code`、`utc_offset_minutes`、`login_throttle`、`discovery_port`、
`advertise_url`（如果用了自动发现，改成 NAS 的地址）、账号/密码都在数据库里不用搬。
旧的 `ssl_certfile` / `ssl_keyfile` 如果是 `C:\...` 之类的 Windows 路径，要么删掉，要么把证书放进 NAS 目录后改成容器内路径并挂载。

### 3.3 准备镜像

仓库没有发布现成的 Hub 镜像（CI 的 Release 只有 Windows zip 和 Linux tar.gz），从源码构建一个即可。
镜像多架构通用（amd64 / arm64），同一个镜像既跑 `--hub` 也跑 `--cloud`；前端构建产物
`src/testsystem/static/index.html`、`hub.html` 已随仓库提交，不需要在 NAS 上装 Node.js。

**方式一：在 NAS 上直接构建**（NAS 能访问 Docker Hub / ghcr.io / PyPI 时最省事）：

```bash
uname -m                                  # 确认架构：x86_64 或 aarch64
cd /volume1/docker/testsystem
git clone --depth 1 --branch v<版本> https://github.com/cyx921116/testsystem.git src
# 没有 git 的话：从 GitHub Releases / 仓库页下载 v<版本> 源码 zip，解压到本目录的 src/
cd src
sudo docker build -f packaging/docker/Dockerfile -t testsystem:<版本> .
```

`<版本>` 用与旧 Windows Hub 相同或更新的发布版本号，例如 `0.17.0`（构建命令里镜像标签写 `testsystem:0.17.0`）。
Docker 构建时会拉取 `python:3.12-slim`、`ghcr.io/astral-sh/uv:<版本>` 和 Python 依赖。NAS 访问不了外网的话用方式二。

**方式二：在一台装了 Docker 的电脑 / 服务器上构建后导出镜像**（NAS 不能外网、或 ARM 机型跨架构构建较慢时）：

```bash
# 在仓库根目录执行（Windows 的 Docker Desktop 或任意 Linux 机器都行）
docker buildx build --platform linux/amd64 -f packaging/docker/Dockerfile -t testsystem:0.17.0 --load .
docker save testsystem:0.17.0 | gzip > testsystem-0.17.0-amd64.tar.gz
# ARM NAS 把 --platform 换成 linux/arm64（x86 机器跨架构构建需要 buildx + QEMU，慢；ARM 机型优先用方式一在 NAS 上构建）
```

把 `testsystem-0.17.0-amd64.tar.gz` 拷到 NAS 后导入：

```bash
sudo docker load -i /volume1/docker/testsystem/testsystem-0.17.0-amd64.tar.gz
sudo docker images | grep testsystem        # 应看到 testsystem  0.17.0
```

> 构建的源码目录 `src/` 不要放在 `hub-data/` 里面；放部署目录旁边就行，构建完可删。

### 3.4 `docker-compose.yml`

在 `/volume1/docker/testsystem/` 下新建 `docker-compose.yml`（镜像标签改成你实际构建的版本）：

```yaml
services:
  hub:
    image: testsystem:0.17.0
    # 同一个镜像，启动参数决定角色：--hub = 主数据服务端
    command: ["--hub"]
    init: true
    # 镜像里程序以 UID/GID 10001 运行；hub-data 目录已 chown 给 10001
    user: "10001:10001"
    ports:
      # 宿主机端口:容器端口。8100 被 NAS 占用了就改左边（UDP 行跟着改）
      - "8100:8100"
      # 终端自动发现（控制台「终端管理」打开“允许终端自动发现本服务端”时用）。
      # 不用自动发现可以删掉这一行；用的话还要在 testsystem-hub.conf 里写 advertise_url
      - "8100:8100/udp"
    environment:
      TZ: Asia/Shanghai
      TESTSYSTEM_HOST: 0.0.0.0
      TESTSYSTEM_PORT: "8100"
      TESTSYSTEM_DATA_DIR: /data
      TESTSYSTEM_LOGIN_HINTS: "false"
      # 下面两项二选一：挂载了配置文件就保留 TESTSYSTEM_CONFIG 和对应的 volumes 行；
      # 不挂配置文件（全部走环境变量 / 默认值）就把 TESTSYSTEM_CONFIG 和配置文件挂载都删掉
      TESTSYSTEM_CONFIG: /etc/testsystem/testsystem-hub.conf
    volumes:
      # 数据目录：NAS 本地目录 ↔ 容器 /data（必须持久化，删了 = 删了全部数据）
      - /volume1/docker/testsystem/hub-data:/data
      # 配置文件只读挂进容器
      - /volume1/docker/testsystem/testsystem-hub.conf:/etc/testsystem/testsystem-hub.conf:ro
    restart: unless-stopped
    stop_grace_period: 30s
```

要点：

- **端口**：NAS 上 8100 已被别的服务占用时，把 `ports` 左边改成比如 `18100:8100`（UDP 同理 `18100:8100/udp`），
  配置文件里的 `[server] port` 保持 8100（容器内端口不变），`advertise_url` 和终端地址写宿主机映射后的端口。
- **配置文件挂载**：容器里配置路径固定 `/etc/testsystem/testsystem-hub.conf`；`testsystem-hub.conf` 里 `data_dir` 必须写 `/data`
  （虽然 compose 里的 `TESTSYSTEM_DATA_DIR=/data` 优先级更高，写上更不容易踩坑）。
- **命名卷替代绑定目录**：不想 `chown`、或 NAS 的 ACL 怎么改都提示数据目录不可写时，把数据卷换成命名卷：
  ```yaml
  volumes:
    - testsystem-hub:/data
  # 文件末尾加：
  volumes:
    testsystem-hub:
  ```
  命名卷首次创建会自动沿用镜像里 `/data` 的属主（10001），无需 `chown`。此时从 Windows 拷贝数据要先把数据放进卷里
  （`docker compose run --rm --entrypoint sh hub -c "tar -xzf - -C /data" < hub-data.tar.gz` 之类），
  或干脆直接走方式 B 的 `--restore`（推荐，恢复命令里把备份 zip 目录额外挂成 `/backup:ro` 即可）。`user: "10001:10001"` 在命名卷下可保留。
- **重启策略**：`restart: unless-stopped`，NAS 重启或容器异常退出后自动拉起。
- **健康检查**：镜像自带 `HEALTHCHECK`（每 30 秒请求 `/api/health`），`docker ps` 的 STATUS 列应看到 `healthy`。

## 4. 在 NAS 上恢复数据并启动

以下命令都在 NAS 的 `/volume1/docker/testsystem` 目录执行（`cd /volume1/docker/testsystem`）。
如果 NAS 里只有 `docker-compose` 命令，把 `docker compose` 换成 `docker-compose`。

### 4.1 方式 A：整目录已拷好

```bash
cd /volume1/docker/testsystem
sudo docker compose run --rm hub --hub --check    # 自检：配置、数据目录可读写、页面文件、端口
sudo docker compose up -d
```

`--check` 应打印「数据目录可读写：/data」等全部 `[通过]`，最后「自检通过，没有发现问题」。
（`docker compose run` 是一次性容器，不占宿主机端口，可以在 `up` 前或服务运行时执行。）

### 4.2 方式 B：用备份 zip 恢复

先确认没有容器在用这个数据目录（还没 `up` 过就不用管；已经 `up` 了先停）：

```bash
cd /volume1/docker/testsystem
sudo docker compose stop hub      # 如果还没启动过，这步可跳过；也可以 docker compose down
```

执行恢复（把备份文件名换成实际文件；`-v` 把 NAS 的 `backups/` 只读挂到一次性容器的 `/backup`）：

```bash
sudo docker compose run --rm \
  -v /volume1/docker/testsystem/backups:/backup:ro \
  hub --hub --restore /backup/testsystem-20261229-120000.zip
```

看到「已从 …… 恢复数据到 /data」「现在可以启动服务」即成功；恢复前的数据会挪到 `/data/restore-previous/<时间>/` 下，不会直接覆盖。
然后自检并启动：

```bash
sudo docker compose run --rm hub --hub --check
sudo docker compose up -d
```

恢复报错时对照第 7 节。

### 4.3 启动后检查

```bash
sudo docker compose ps                                  # STATUS 应为 Up (... healthy)
sudo docker compose logs --tail=100 hub                 # 启动日志，无报错
curl -s http://127.0.0.1:8100/api/health                # 返回 {"status":"ok","service":"hub","role":"hub","version":"..."}
# 从局域网其它电脑 / Windows 浏览器访问：
# http://<NAS 的局域网 IP>:8100
```

在控制台里逐项验收：

1. 用原来的管理员账号和密码登录（恢复后浏览器会话都会失效，需要重新登录；密码不变）；
2. 「终端管理」里原来的终端列表和 token 都在；
3. 流程库、产品与工站、固件仓库、报告 / 看板里的数量与迁移前（1.1 记录的数字）一致；
4. 「系统概览」显示的数据目录是 `/data`；
5. 若用了两级部署，看「云端上报」的启用状态与最近成功时间；必要时点一次「补传」。

服务运行日志同时在 `hub-data/logs/testsystem.log`，也可以直接看。

## 5. 切到新 Hub（停旧 Hub、终端改地址）

### 5.1 停旧 Hub 并禁止它再启动

如果做 4.3 时旧 Windows Hub 还开着（新 Hub 先起来验证），现在把它**彻底停掉**：

- 关闭 `启动主服务端.bat` 的窗口；确认 `netstat -ano | findstr :8100` 没有 LISTENING；旧地址打不开；
- 执行过 `取消Hub开机自启.bat`、删除启动文件夹快捷方式、停用计划任务（见 2.1 第 3 步）；
- **旧 Windows 的 `hub-data` 原样保留，不要删**（回滚用，见 5.4）；
- 之后任何时候都不要再把旧 Hub 启动起来——两台 Hub 同时运行会各自产生分叉数据，终端连到哪台也不确定。

### 5.2 让终端连到 NAS

按终端原来连旧 Hub 的方式选对应做法：

| 终端原来的连接方式 | 切到 NAS 的做法 |
| --- | --- |
| **数据同步页里手填过地址**（页面上的「主服务端地址」可编辑） | 每台终端：「数据同步」→「主服务端地址」填 `http://<NAS 局域网 IP>:8100` → 保存 → 点「测试连接」。已接入的终端不需要重新填接入码 / token，几秒内恢复同步 |
| **`testsystem.conf` 的 `[hub] url` 预置**（页面锁定、改不了） | 修改每台终端 `testsystem.conf` 里 `[hub]` 段的 `url = "http://<NAS IP>:8100"`，保存后重启终端；或用发布包的「选择本机工站.bat」/ 批量配置重新下发 `testsystem.conf`。管理员在控制台改地址对这类终端无效 |
| **自动发现**（终端没填地址、开了同步，且旧 Hub 开了「允许终端自动发现」） | 新 Hub 控制台「终端管理」里打开「允许终端自动发现本服务端」；`testsystem-hub.conf` 配好 `discovery_port = 8100`、`advertise_url = "http://<NAS IP>:8100"`；compose 映射 `8100:8100/udp`；NAS 防火墙放行 UDP 8100。终端和 NAS 在同一网段，旧 Hub 关掉后终端会在约 30 秒内自己找到新地址并重连（`advertise_url` 必须写，桥接网络里容器自己的地址终端访问不到） |
| **不想逐台改地址** | 让 NAS 直接用旧 Windows Hub 的同一个 IP：旧电脑关机 / 释放该 IP 后，把 NAS 配成那个静态 IP（或路由器里做 DHCP 保留）。终端地址完全不用动；旧电脑以后不要再开机占用这个 IP。如果终端用的是主机名而不是 IP，在 DNS / 路由器里把主机名指到 NAS 即可 |

补充：

- 0.16.0 起，从没保存过同步配置的终端默认停在「未启用」且不自动查找；这类终端与本次迁移无关，需要按正常流程在「数据同步」页开启同步并填地址 / 接入码。
- 「调试模式」的终端不会同步，先切回正式模式。
- 终端在旧 Hub 停机期间产生的测试数据存在本地队列里，连上新 Hub 后自动补传，不需要手工处理。
- 如果终端填的地址是 HTTPS 域名（旧 Hub 前有代理），把域名解析 / 代理指向 NAS 即可，做法见 6.4。

### 5.3 切换后验证

1. 终端「数据同步」页：「测试连接」成功，页面显示已连接；待上传队列开始下降直至清空；
2. 在任意一台终端做一次测试，报告几秒后出现在新 Hub 控制台的报告 / 看板里，下载报告正常（证明 `artifacts/` 完整）；
3. 新 Hub「终端管理」里各终端变为在线（超过 90 秒无请求才算离线）；
4. 流程改动发布后终端能同步到；固件仓里的固件终端能下载到（证明 `firmware/` 完整）；
5. 两级部署的：看「云端上报」最近成功时间更新、`sync-outbox/` 逐渐清空；
6. 浏览器同事改用新地址 `http://<NAS IP>:8100` 并重新收藏。

### 5.4 回滚（NAS 方案失败时）

1. 停止并删除 NAS 容器（**不要删 `hub-data`**）：`sudo docker compose down`；
2. 确认 NAS Hub 没有在跑，旧 Windows 上重新启动原 Hub（未动过的 `Pilot\hub-data` 和 `testsystem-hub.conf`），恢复开机自启；
3. 终端地址改回旧地址（地址没改过的就不用动）；
4. 注意：回滚后 Windows Hub 只有切走那一刻的数据；切走之后已经上传到 NAS 的新报告不会自动回到旧 Hub。
   若要保住新数据，先在 NAS 控制台做一份备份（或停容器拷整个 `hub-data`），再恢复到 Windows Hub（Windows 程序版本必须 ≥ NAS 镜像版本，数据库只向前迁移），或直接按新数据重新走一次迁移。

## 6. NAS 上的日常运维

### 6.1 常用命令

```bash
cd /volume1/docker/testsystem
sudo docker compose ps                     # 运行状态（healthy）
sudo docker compose logs -f --tail=100 hub # 实时日志（Ctrl+C 退出查看，不影响容器）
sudo docker compose restart hub            # 重启
sudo docker compose stop hub               # 停止
sudo docker compose up -d                  # 启动 / 重建改动过的 compose
sudo docker compose down                   # 删除容器；hub-data 在宿主机目录，不受影响
```

改了 `testsystem-hub.conf` 后要 `docker compose restart hub` 才生效（配置文件是只读挂载进去的）。

### 6.2 备份与恢复

- **控制台备份**：管理员登录 →「系统概览」→「数据维护」→「立即备份」，zip 落在 `hub-data/backups/`（会自动轮换）；可下载到别处长期保存。
  在线备份安全，服务运行中可备；每天还会按设置自动备份。
- **NAS 整目录备份 / 快照**：对 `/volume1/docker/testsystem/hub-data` 做 Hyper Backup / 快照 / 拷到另一块盘。
  最稳妥是停容器（`docker compose stop hub`）后拷贝或让快照的一致性有保证；运行中不要只拷 `hub.db`（还有 `-wal` / `-shm`），
  要在线备就用控制台备份。
- **恢复**：在 NAS 上恢复控制台备份 zip：先 `docker compose stop hub`，再执行
  ```bash
  sudo docker compose run --rm \
    -v /volume1/docker/testsystem/backups:/backup:ro \
    hub --hub --restore /backup/<备份文件>.zip
  sudo docker compose up -d
  ```
  （zip 放在 `hub-data/backups/` 里时路径写 `/data/backups/<备份文件>.zip` 即可，不用额外 `-v`。）
  整目录恢复：停容器 → 把备份目录放回 `/volume1/docker/testsystem/hub-data` → `chown -R 10001:10001` → `up -d`。
- **恢复前确认**：目标 `hub-data` 当前没有容器在用（先 `stop` / `down`）；如果报「服务正在运行（PID …）」但 `docker ps` 里没有，
  是 `hub-data/testsystem-hub.pid` 残留，删掉该文件再恢复。

### 6.3 升级

容器里跑的 Hub **不支持**控制台「系统更新」页的「安装本机更新并重启」（页面会提示；源码运行同样不支持在线安装）。
NAS 上升级按下面做：

1. 先在控制台「数据维护」做一次备份（数据库只向前迁移，不能降级；留数据快照以便失败回退）；
2. 准备新版本镜像（方法同 3.3）：在 NAS 上 `git fetch` 新源码重新 `docker build -t testsystem:<新版本> .`，或外部 `docker save / load`；
3. 改 `docker-compose.yml` 里的 `image: testsystem:<新版本>`；
4. `sudo docker compose up -d`（只换镜像重建容器，`hub-data/` 和配置不动）；数据库结构在启动时自动迁移；
5. 检查 `docker compose ps` 为 `healthy`、`/api/health` 的 `version` 变了、控制台数据正常；
6. 旧镜像可以留几天再 `docker image rm testsystem:<旧版本>`。

终端（Windows）的程序更新仍由 Hub 控制台「系统更新」页下发：上传/拉取 Windows 更新包，终端自动检查下载后由管理员确认安装。
如果迁移走的是方式 B（备份 zip），`updates/` 没有随备份搬过来，第一次需要到控制台「系统更新」页重新上传一次更新包（或重新配置 GitHub 仓库拉取）。
`updates/` 不进控制台备份，属于可重新获取的内容。

### 6.4 异地访问与 HTTPS

- 只给厂内局域网用：保持 HTTP 即可，NAS 防火墙只放行局域网网段访问 TCP 8100（用自动发现再放行 UDP 8100）。
- 北京 / 深圳同事要访问：**必须 HTTPS**。做法与 [HUB_DEPLOY.md 第 5 节](HUB_DEPLOY.md)一致，NAS 上推荐用 NAS 自带反向代理：
  - 群晖：控制面板 → 登录门户 → 高级 → 反向代理，新增规则：来源 `https://hub.example.com:443` → 目标 `http://127.0.0.1:8100`；
    证书在「安全性 → 证书」里用 Let's Encrypt 签发或导入公司证书；
  - 然后 `testsystem-hub.conf` 里 `[security] secure_cookie = true`（`login_hints` 保持 `false`），`docker compose restart hub`；
  - NAS 防火墙 / 路由器只对外开 443，**不要把 8100 直接映射到公网**；自动发现的 UDP 8100 只在局域网内用，不要映射到公网；
  - 没有公网 IP / 端口映射条件时的 WireGuard / Tailscale / ZeroTier、公网 IPv6 等其它方案，见 [HUB_DEPLOY.md 第 5 节](HUB_DEPLOY.md)。
- 不想用反向代理、要以容器自带 TLS 监听：把证书放到 `/volume1/docker/testsystem/certs/`（`fullchain.pem`、`privkey.pem`），
  compose 加一行 `- /volume1/docker/testsystem/certs:/certs:ro`，配置写 `ssl_certfile = "/certs/fullchain.pem"`、`ssl_keyfile = "/certs/privkey.pem"`；
  自签证书时终端「数据同步」页要取消勾选“校验 HTTPS 证书”，浏览器要手动信任一次。

### 6.5 其它注意

- 一台 NAS 只跑一个 Hub 实例，不要用两个容器同时打开同一个 `hub-data`（SQLite 单进程约束）；
- `hub-data` 放 NAS 本地卷，不要放 SMB / NFS 共享挂载；
- 账号按人分配（工程师 / 操作工 / 管理员），定期看「操作日志」；异地开放时确认 `login_hints = false`；
- 硬盘容量：数据库只存索引，报告正文在 `artifacts/`，空间主要按报告数量增长；按年归档到另一块盘 / 对象存储。

## 7. 常见问题

| 现象 | 原因与处理 |
| --- | --- |
| 容器起不来，日志提示「数据目录不可读写」/ Permission denied | `hub-data` 属主不是 10001：执行 `sudo chown -R 10001:10001 /volume1/docker/testsystem/hub-data` 和 `chmod -R u+rwX`；NAS 共享文件夹带 ACL 改不动时，改用命名卷（3.4 末尾） |
| 容器反复重启，`docker compose logs hub` 有「配置错误」 | 检查 `testsystem-hub.conf` 的 TOML 语法、挂载路径是否是 `/etc/testsystem/testsystem-hub.conf`、`TESTSYSTEM_CONFIG` 是否与挂载路径一致；先 `docker compose run --rm hub --hub --check` 看具体项 |
| `config` 里 `data_dir` 写错，容器里数据跑到 `/etc/testsystem/hub-data` 或报权限错 | 容器里配置目录是只读的 `/etc/testsystem`；`data_dir` 必须写 `/data`（compose 里 `TESTSYSTEM_DATA_DIR: /data` 也保留） |
| 浏览器打不开 `http://<NAS IP>:8100` | `docker compose ps` 是否 Up / healthy；NAS 防火墙是否放行 TCP 8100；端口映射是否改过（`ports` 左边）；从 NAS 本机 `curl http://127.0.0.1:8100/api/health` 区分是网络还是服务问题 |
| `--restore` 报「服务正在运行（PID …）」 | 先 `sudo docker compose stop hub` / `down`，确认没有容器在用该 `hub-data`；仍报错是残留了 `hub-data/testsystem-hub.pid`，删掉再执行 |
| `--restore` 报「这是 testsystem.db 的备份，不能恢复到 hub.db（角色不同）」/「不是本系统的备份」 | 拿成了终端（testsystem）的备份；要恢复的是 Hub 控制台「系统概览 → 数据维护」导出的 Hub 备份（含 `hub.db`） |
| 终端一直“正在查找主服务端” | 终端在靠自动发现找 Hub：新 Hub 控制台「终端管理」里打开了「允许终端自动发现本服务端」吗；compose 映射了 `8100:8100/udp` 吗；NAS 防火墙放行 UDP 8100 吗；`advertise_url` 是否写成 NAS 局域网地址（容器里看到的 `172.17.x.x` 终端访问不到）；终端和 NAS 是否同网段。跨网段直接填地址 |
| 终端提示“找到了主服务端（…），但是连不上它” | 自动发现应答里的网址不对（`advertise_url` 写了旧 IP / 容器 IP / 错端口）或防火墙只放行了 UDP、没放行 TCP 8100 |
| 终端还是连旧 Hub / 一直离线 | 旧 Windows Hub 是否还在跑（旧电脑重启后自启没取消最常踩）；终端「数据同步」页地址是否还是旧地址；地址是否被 `testsystem.conf` 的 `[hub] url` 锁定（该改配置文件了）；终端是否处于调试模式或未启用同步 |
| 终端报 401 token 无效 | 旧 Hub 重置过 token 或恢复的备份早于重置；在新 Hub「终端管理」里重置该终端 token，填过接入码的终端一分钟内自己接回去 |
| 控制台看板“今日 / 近 7 天”不对 | `testsystem-hub.conf` 的 `[hub] utc_offset_minutes` 保持 480（东八区） |
| 报告下载 410 文件缺失 | 报告索引在 `hub.db` 但 `artifacts/reports/` 没拷全：检查 `/volume1/docker/testsystem/hub-data/artifacts/reports/` 文件数量；用方式 B 的备份 zip 重新恢复最稳 |
| 控制台「系统更新」里终端更新包不见了 | `updates/` 不在备份里（方式 B）；到「系统更新」页重新上传更新包或从 GitHub 拉取一次；方式 A 整目录拷贝会带上 |
| 升级后想退回旧版本 | 数据库结构只向前迁移，不能直接降级：停容器 → 用升级前备份恢复数据 → 把 compose 的镜像标签改回旧版本并 `up -d` |
| 容器重启后数据没了 | 检查 compose 的 `volumes` 是否把 `/data` 挂到了持久化位置（没挂卷的话容器重建数据就丢）；确认没有误删 `hub-data` 或命名卷 |

## 8. 迁移检查清单

- [ ] 已记录旧 Hub 版本、数据目录位置、各数据数量、终端接入方式与自动发现设置
- [ ] NAS 镜像版本 ≥ 旧 Windows Hub 版本；NAS 磁盘余量足够；NAS 固定 IP
- [ ] 已确定数据迁移方式（A 整目录拷贝 / B 控制台备份 zip）
- [ ] （方式 A）旧 Hub 已停止、无 8100 监听、无 `testsystem-hub.pid`，整个 `hub-data` 已拷到 NAS，`hub.db` 校验一致
- [ ] （方式 B）已做控制台备份、zip 已拷到 NAS 且容器可读（644）
- [ ] `hub-data` 已 `chown -R 10001:10001`（或改用命名卷）
- [ ] `testsystem-hub.conf` 已放到 NAS 并改好 `data_dir = "/data"`、`site_code`、`advertise_url` 等
- [ ] `docker-compose.yml` 已配好镜像标签、端口、卷、`TESTSYSTEM_CONFIG`，`docker compose config` 无报错
- [ ] `docker compose run --rm hub --hub --check` 通过
- [ ] 容器 `Up (healthy)`，`/api/health` 返回 `role: hub` 和正确版本
- [ ] 控制台用原账号登录正常，终端 / 流程 / 产品工站 / 固件 / 报告数量与迁移前一致
- [ ] 旧 Windows Hub 已停止且**取消开机自启**，旧 `hub-data` 原样留档
- [ ] 每台终端已指向 NAS 地址（或 NAS 复用旧 IP / 自动发现已生效），「测试连接」成功、队列清空
- [ ] 做一次测试验证报告上传与下载、固件下载、流程下发正常；云端上报（如有）恢复成功时间更新
- [ ] NAS 防火墙只对局域网放行 8100（需要异地访问的已配 HTTPS + `secure_cookie = true` + `login_hints = false`）
- [ ] 控制台自动备份 / NAS 快照备份已安排；旧 Windows 机器与备份保留至少一到两周再清理
