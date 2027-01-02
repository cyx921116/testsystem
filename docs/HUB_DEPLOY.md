# 主数据服务端（Hub）部署手册

> 关联文档：[HUB_CONSOLE.md](HUB_CONSOLE.md)（控制台怎么用）、[HUB_ARCHITECTURE.md](HUB_ARCHITECTURE.md)（协议与数据模型）、
> [CLOUD_HUB.md](CLOUD_HUB.md)（可选的两级部署：厂内 Hub + 云端汇总）、[API.md](API.md)（接口）、
> [DEPLOY.md](DEPLOY.md)（测试终端的部署）、[HUB_MIGRATE_WIN_TO_NAS.md](HUB_MIGRATE_WIN_TO_NAS.md)（Windows 上的 Hub 迁到 NAS 的完整步骤）、
> [NAS_ONE_CLICK.md](NAS_ONE_CLICK.md)（NAS 一键部署 / 升级 / 回滚脚本：`packaging/docker/publish-nas.sh` + `deploy-nas.sh`）、
> [DATA_ARCHITECTURE.md](DATA_ARCHITECTURE.md)（长期规划）
> 适用版本：0.9.0+

Hub 与测试终端是同一个程序，只是启动参数不同：

```text
testsystem            启动测试终端    （默认 8000 端口，data/ 目录，      testsystem.conf）
testsystem --hub      启动主数据服务端（默认 8100 端口，hub-data/ 目录，  testsystem-hub.conf）
testsystem --cloud    启动云端汇总服务（默认 8200 端口，cloud-data/ 目录，testsystem-cloud.conf）
testsystem-hub        等价于 testsystem --hub（源码 / 容器里用的入口名）
testsystem-cloud      等价于 testsystem --cloud
```

同一台电脑可以同时运行终端和 Hub，端口与数据目录互不冲突。**Hub 现已部署在 NAS 的 Docker 容器里**（迁移步骤见
[HUB_MIGRATE_WIN_TO_NAS.md](HUB_MIGRATE_WIN_TO_NAS.md)）；发布包只带终端的启动脚本，不再附带 Hub / 云端的启动脚本与
配置样例。下文提到在 Windows 上双击脚本启动 Hub / 云端的地方仅作历史参考，手动起 Hub 请用命令行 `testsystem --hub`。

## 1. 选哪种部署方式

主数据服务端不依赖任何硬件驱动，可以放在任何一台常开的机器上——厂内电脑、Linux 服务器、NAS、云主机都行。
需求决定放哪里：

| 你的情况 | 做法 |
| --- | --- |
| 只有厂内的人用 | 任意一台厂内常开的电脑 / 服务器 / NAS，**第 2 ~ 4 节**任选一种装法 |
| 北京 / 深圳同事要**看数据、改流程、建产品工站、放固件** | 他们的浏览器必须能打开**主数据服务端**的地址。服务端放在能被访问到的地方，或者打通网络，见**第 5 节** |
| 厂内不能开放任何入站端口，异地只要**看** | 厂内 Hub 照常运行，另起一个云端汇总服务做只读镜像，见 [CLOUD_HUB.md](CLOUD_HUB.md) |
| 以后要上云 | 同一个程序、同一个镜像，换地址 + HTTPS 即可，代码不用改（见 [HUB_ARCHITECTURE.md](HUB_ARCHITECTURE.md) 第 13 节） |

装法有三种，选一种即可：

| 装法 | 适合 | 小节 |
| --- | --- | --- |
| Windows 发布包 | 厂内的 Windows 电脑 / 工控机 / Windows Server，双击启动 | 第 2 节 |
| Linux 发布包 + systemd | Linux 服务器、云主机 | 第 3 节 |
| Docker 容器 | NAS（群晖 / 威联通等）、Linux 服务器、云主机、以后的云容器 | 第 4 节 |

## 2. Windows 电脑 / 服务器

### 2.1 准备

| 项 | 建议 |
| --- | --- |
| 电脑 | 常开的工控机 / 服务器 / 办公电脑，硬盘留足空间（报告按年增长） |
| 网络 | 与所有测试终端在同一局域网；固定 IP 或 DHCP 保留地址 |
| 系统 | Windows 10 / 11 或 Windows Server |
| 程序 | 与终端相同的发布包（`testsystem-<版本>-windows-x64.zip`），解压到一个目录 |

### 2.2 配置

把程序目录 `testsystem\` 里的 `testsystem-hub.conf.example` 复制一份到**解压目录下**（与 `testsystem` 文件夹并列）、
改名为 `testsystem-hub.conf`，按需修改（不建这个文件也能启动，全部取默认值；但要对异地开放时至少把 `login_hints` 关掉）：

```toml
[server]
# 0.0.0.0 = 局域网里的测试终端和异地同事都能访问；只想本机访问时用 127.0.0.1
host = "0.0.0.0"
port = 8100

[paths]
# 数据库、报告文件、固件、日志都在这里。相对路径按本配置文件所在目录算
data_dir = "hub-data"

[security]
# 经 HTTPS 访问时为 true（下面配了 ssl_certfile 时不用写，默认就是 true）
secure_cookie = false
# 异地同事要访问：必须关闭登录页的初始账号提示（主数据服务端缺省是开的）
login_hints = false

[log]
level = "info"

[hub]
# 站点标识：在这台服务器上登记的测试终端都归属这个站点；单机运行保持 default 即可
site_code = "default"
# 看板统计用的时区偏移（分钟）：480 = 东八区
utc_offset_minutes = 480
# 登录失败限流（缺省开启）：同一来源 + 账号 10 分钟内失败 8 次锁定 10 分钟
login_throttle = true
# 终端自动发现用的 UDP 端口（缺省与网页端口同号）；0 = 本部署不提供自动发现
# discovery_port = 8100
# 自动发现的应答里对外公布的网址：用 Docker 跑时填宿主机的局域网地址（容器里的 172.17.x.x 终端访问不到）；直接跑不用填
# advertise_url = "http://192.168.1.10:8100"
```

要**程序自带 HTTPS**（服务器放在别的机房 / 云主机，又不想在前面装反向代理）时，在 `[server]` 里再加两行，
两项必须同时有：

```toml
ssl_certfile = "C:\\certs\\fullchain.pem"
ssl_keyfile = "C:\\certs\\privkey.pem"
```

### 2.3 启动

双击发布包根目录的 `启动主服务端.bat`，或在程序目录执行：

```bat
testsystem.exe --hub
```

- 控制台窗口和 `hub-data\logs\testsystem.log` 会打印监听地址、数据库路径和运行模式；关闭窗口即停止服务；
- 数据目录 `hub-data\` 与配置文件 `testsystem-hub.conf` 都在解压目录下、与程序目录 `testsystem\` 并列：在线更新只换
  程序目录，它们不动（控制台「系统更新」页的「数据目录」一行能看到当前用的是哪个）；
- Windows 防火墙放行 TCP 8100（仅限局域网网段更安全）；要用「终端自动发现」的话再放行 UDP 8100；
- 浏览器打开 `http://<服务器IP>:8100`，用 `admin / admin123` 登录，**第一件事是修改密码**；
- 开机自启：双击发布包根目录的 `安装Hub开机自启.bat`（或把 `testsystem.exe --hub` 做成计划任务 / 启动项，与终端的开机自启脚本同理）；
- 想先确认环境没问题，可以跑 `testsystem.exe --hub --check`：做一遍自检（数据目录可读写、页面文件齐全、端口是否空闲）后退出，不启动服务。

### 2.4 让测试终端接进来

服务端上只设置一次，之后每台终端最多填一个接入码（或者什么都不用填），不用再逐台发 token：

1. 控制台 → **终端管理** → **终端自助接入**里选**接入方式**：
   - **接入码**（推荐）：生成一个**通用接入码**（全厂共用，明文只显示一次），或者为某台终端生成**专属接入码**
     （只给一个工站编号的一台终端用，可设有效期、可作废，换电脑时给新电脑生成一个，它第一次使用时顶替旧电脑）；
   - **开放接入**：终端什么都不用填就能登记。只适合可信的厂内网络；
   - **关闭**（默认）：只能由管理员在「手动登记」里建终端、把 token 手动填过去（老办法）。
2. 要让终端连地址都不用填：打开**允许终端自动发现本服务端**。服务端在 UDP 8100（与网页端口同号）应答终端的探测，
   没填地址的终端在同一个网段里自己找到它；防火墙要放行这个 UDP 端口（Docker 部署要映射 `8100/udp`，并在配置里用 `[hub] advertise_url` 写明宿主机的局域网地址）。
   这一步不做认证，所以默认关闭，只在可信的厂内网络里打开。
   网页服务要监听局域网地址（`[server] host = "0.0.0.0"` 或本机的局域网 IP）：只监听 `127.0.0.1` 时，应答里只会报本机地址，别的电脑问了也不答——只有同一台电脑上的终端找得到它。
3. 到每台终端的「数据同步」页：填**接入码**（开放接入时跳过）→ 保存 → 几秒内自动接入（或点**测试连接**）。
   没开自动发现时再填服务端地址 `http://<服务器IP>:8100`。每台终端要有自己的**工站编号**。
4. 点一次**首次上传现有主数据**（把终端上已有的流程、产品、工站推到服务端）。

批量部署时不用逐台去填：把地址和接入码写进终端的 `testsystem.conf`（`[hub]` 段，见配置样例），随安装包一起发；
写了的项每次启动以配置文件为准，「数据同步」页上是锁定的。

之后在服务端上发布流程、建产品工站、释放固件，几秒内就会下发到全部终端。

### 2.5 数据目录

```text
hub-data/                   数据目录（Windows 免安装包：在解压目录下，与程序目录 testsystem\ 并列）
  hub.db                    SQLite 主库（主数据、运行、报告索引、终端、维修）
  hub.db-wal / hub.db-shm   WAL 文件（备份时不能只拷 hub.db）
  artifacts/reports/        报告 JSON（gzip）
  firmware/                 固件文件（按内容哈希命名）
  updates/                  已发布的在线更新包（不进备份：可以重新上传或从 GitHub 再拉）
  sync-outbox/              云端上报的运行包（gzip；不上报时不会产生）
  backups/                  控制台做的备份（手动 / 自动 / 自更新前的快照）
  logs/testsystem.log       运行日志
  testsystem-hub.pid        服务进程号（正常退出会删除）
```

**不要**把 `hub-data` 放到 SMB / NFS 网络共享上，也不要用多台电脑同时打开同一个 `hub.db`。
Hub 只允许单进程运行；需要多实例 / 高可用时按《数据架构》演进到 PostgreSQL。

## 3. Linux 服务器 / 云主机

把发布包（`testsystem-<版本>-linux-x64.tar.gz`）解压，里面的 `testsystem/` 目录就是程序（发布包自带的 `install.sh`
装的是**测试终端**服务；这台机器只跑主数据服务端时不用跑它，按下面手工放好即可）：

```bash
sudo useradd --system --home-dir /opt/testsystem --shell /usr/sbin/nologin testsystem 2>/dev/null
sudo mkdir -p /opt/testsystem /etc/testsystem /var/lib/testsystem-hub
sudo cp -r testsystem-<版本>-linux-x64/testsystem /opt/testsystem/
sudo chown -R testsystem:testsystem /opt/testsystem /var/lib/testsystem-hub
sudo cp /opt/testsystem/testsystem/testsystem-hub.conf.example /etc/testsystem/testsystem-hub.conf
sudoedit /etc/testsystem/testsystem-hub.conf      # 改法见下面的配置说明

# 自检后退出，不启动服务（要用和服务一样的配置：带上 TESTSYSTEM_CONFIG）
sudo -u testsystem TESTSYSTEM_CONFIG=/etc/testsystem/testsystem-hub.conf \
  /opt/testsystem/testsystem/testsystem --hub --check
```

也可以用源码运行（Python 3.12+）：

```bash
uv sync --frozen --no-dev
uv run testsystem-hub --check
uv run testsystem-hub --config /etc/testsystem/testsystem-hub.conf --host 0.0.0.0 --port 8100
```

systemd 单元（`/etc/systemd/system/testsystem-hub.service`）：

```ini
[Unit]
Description=Pilot Master Data Hub
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=testsystem
Group=testsystem
WorkingDirectory=/opt/testsystem
Environment=TESTSYSTEM_CONFIG=/etc/testsystem/testsystem-hub.conf
ExecStart=/opt/testsystem/testsystem/testsystem --hub
Restart=on-failure
RestartSec=5
TimeoutStopSec=30

[Install]
WantedBy=multi-user.target
```

配置文件放 `/etc/testsystem/testsystem-hub.conf`。注意配置里的相对路径按**配置文件所在目录**算，
所以这里要把数据目录写成绝对路径，并保持 `login_hints = false`：

```toml
[paths]
data_dir = "/var/lib/testsystem-hub"
```

```bash
sudo systemctl daemon-reload
sudo systemctl enable --now testsystem-hub
sudo systemctl status testsystem-hub
curl -s http://127.0.0.1:8100/api/health      # {"status":"ok","service":"hub","role":"hub","version":"…"}
```

### 3.1 HTTPS

对异地 / 公网开放必须 HTTPS。两种做法二选一：

**做法一：反向代理（推荐，有域名时）**——Caddy 两行配置自动申请证书，Hub 只听本机：

```caddyfile
hub.example.com {
    reverse_proxy 127.0.0.1:8100
}
```

此时 `testsystem-hub.conf` 里：`host = "127.0.0.1"`、`secure_cookie = true`；安全组只放行 22（运维）与 443。

**做法二：程序自带 TLS**——配置文件 `[server]` 里填 `ssl_certfile` / `ssl_keyfile`，程序直接以 HTTPS 监听，
安全组放行对应端口。自签证书也能用，但每台终端的「数据同步」页要取消勾选“校验 HTTPS 证书”，浏览器也要手动信任一次。

## 4. NAS / 容器（Docker）

> 已经在 Windows 上跑着 Hub、要整体搬到 NAS：一步步的迁移步骤（停旧 Hub、拷数据或备份恢复、NAS 上配置与启动、终端改地址、回滚）见
> [HUB_MIGRATE_WIN_TO_NAS.md](HUB_MIGRATE_WIN_TO_NAS.md)。下面的第 4 节是通用的 NAS / Docker 部署说明。

群晖、威联通等 NAS 的 Container Manager，以及任何装了 Docker 的 Linux 机器，都能跑同一个镜像。
镜像相关文件在发布源码的 `packaging/docker/` 下：

| 文件 | 用途 |
| --- | --- |
| `Dockerfile` | 镜像定义：Python 3.12 + uv 安装程序，非 root 运行，数据目录 `/data`，自带健康检查 |
| `Dockerfile.dockerignore` | 构建上下文的排除规则（与 Dockerfile 同目录、同名的那个才生效） |
| `docker-compose.yml` | 单机：只有主数据服务端 |
| `docker-compose.two-tier.yml` | 两级：主数据服务端 + 云端汇总服务 |
| `healthcheck.py` | 容器健康检查脚本（请求本机 `/api/health`） |

> **注意**：这套镜像文件是按 Docker 的规则写的，安装步骤在开发机上用临时虚拟环境演练过（wheel 安装、两个角色的自检），
> **但还没有在真实的 Docker 环境里构建和启动过**。第一次使用请先在一台测试用的机器 / NAS 上走一遍下面的步骤，
> 确认没问题再上生产。

### 4.1 构建镜像

在**仓库根目录**执行（先把前端构建好：`src/testsystem/static` 下要有 `index.html` 和 `hub.html`；缺了构建会直接报错）：

```bash
docker build -f packaging/docker/Dockerfile -t testsystem:latest .
# ARM 架构的 NAS 也可以用同一个 Dockerfile：
# docker buildx build --platform linux/arm64 -f packaging/docker/Dockerfile -t testsystem:latest --load .
```

镜像是多架构通用的（amd64 / arm64），同一个镜像既能跑 `--hub` 也能跑 `--cloud`。

### 4.2 启动（单机）

把 `docker-compose.yml` 拷到 NAS 上的任意目录（比如 `/volume1/docker/testsystem/`），在该目录执行：

```bash
docker compose up -d --build
```

然后浏览器打开 `http://<NAS 的地址>:8100`。要点：

- **数据都在命名卷 `testsystem-hub` 里**（对应容器内 `/data`），升级镜像不会丢；删除卷 = 删除全部数据；
- 要改站点编号、时区偏移、登录限流、自带 HTTPS 证书这些**只在配置文件里有的项**：把 `testsystem-hub.conf.example`
  复制成同目录的 `testsystem-hub.conf` 改好，再按 compose 文件里的注释取消两行注释（挂载配置文件 + `TESTSYSTEM_CONFIG`）；
- 8100 被占用时改 `ports` 冒号左边的数字；要用终端自动发现时，`ports` 里还要有 `"8100:8100/udp"`（compose 样例里带了），并且在挂载的 `testsystem-hub.conf` 里写 `[hub] advertise_url = "http://<宿主机局域网 IP>:8100"`（桥接网络里容器看到的是 `172.17.x.x`，终端访问不到）；
- 想把数据放在宿主机的某个目录：把卷挂载换成 `- /volume1/docker/testsystem-hub:/data`，并给服务加
  `user: "<目录属主的数字 UID>:<数字 GID>"`（容器默认以 UID 10001 运行，对别人名下的目录没有写权限）；
- 容器带健康检查（每 30 秒请求一次 `/api/health`），`docker ps` 的 STATUS 列会显示 `healthy`；
- 升级：换新代码后重新 `docker compose up -d --build`，数据保留；**已在 NAS 上跑着的生产 Hub 建议用一键脚本升级**
  （`bash packaging/docker/publish-nas.sh`，自动做升级前备份、只改 compose 的镜像标签、起不来自动回滚并清理构建产物，
  见 [NAS_ONE_CLICK.md](NAS_ONE_CLICK.md)）；
- 备份：停掉容器后把整个数据卷拷出来（`docker cp <容器名>:/data ./hub-data`），恢复时拷回挂载的目录再启动。

### 4.3 两级（厂内 Hub + 云端汇总）

`docker-compose.two-tier.yml` 把两个服务放在一个文件里，方便先在一台机器上把整套流程演练一遍；
正式部署时把 `hub`、`cloud` 两段分别放到各自的机器上。步骤与安全要求见 [CLOUD_HUB.md](CLOUD_HUB.md)。

## 5. 让北京 / 深圳的同事访问到（网络做法）

他们的浏览器要能打开主数据服务端的地址，才能看数据、改流程。按厂区的网络条件选一种：

| 做法 | 适用条件 | 怎么做 | 注意 |
| --- | --- | --- | --- |
| **服务端放云主机 / 有公网 IP 的机房** | 有一台云主机，或公司机房的机器有公网 IP | 按**第 3 节**部署，绑域名 + HTTPS（3.1 节）。终端和浏览器都用 `https://hub.example.com` | 最省事；安全组只开 443；改初始密码、关 `login_hints` |
| **公网 IP + 端口映射** | 厂区宽带有固定公网 IP，Hub 放在厂内 | 路由器 / 防火墙把 443 转发到 Hub 所在机器（反向代理或自带 HTTPS）；有域名就把 A 记录指到这个 IP | **必须 HTTPS**：这条口子对着公网；路由器上的映射只开 443，不要映射 8100 |
| **公网 IPv6 直连** | 厂区宽带有公网 IPv6（现在很普遍），异地网络也能访问 IPv6 | Hub 所在机器获取 IPv6 地址，路由器防火墙放行入站 443（或 8100）到这个地址；终端和浏览器用 `https://[IPv6 地址]:端口` | 地址会变：用 DDNS 或域名的 AAAA 记录；证书要覆盖访问用的名字 |
| **WireGuard 组网** | 没有公网 IP，或者不想把 Hub 暴露在公网 | 一台最便宜的云主机当 WireGuard 中转，Hub 所在机器和异地同事的电脑都接入这个虚拟内网；服务端地址用虚拟内网 IP（如 `http://10.8.0.1:8100`）。Tailscale / ZeroTier 是不用自己搭的同类方案 | 厂内不需要开任何入站端口；每位异地同事要装客户端并加入网络。适合人数不多、以技术同事为主的情况 |
| **公司专线 / 站点间 VPN** | 北京、深圳与厂区之间已有专线或公司 VPN | 服务端地址用内网域名 / IP，按公司网络规范开放端口 | 走公司网络，仍建议套 HTTPS |

几条通用要求：

- 只要是**局域网以外**能访问到，就必须 HTTPS + 改掉初始密码 + `login_hints = false`（登录失败限流默认已开）；
- 给每位同事单独建账号：要改流程的建**工程师**，只看的建**操作工**；
- 如果厂内既没有公网 IP、也不方便组网，而异地同事只需要**看**：用两级部署（[CLOUD_HUB.md](CLOUD_HUB.md)）——
  Hub 主动把数据报到云端，厂内不开任何入站端口，异地在云端看板上看。但云端是只读的，改流程仍要在能访问厂内 Hub 的地方做。

## 6. 备份与恢复

### 6.1 备份

Hub 备份的是**全部终端汇总上来的数据**，每台终端自己另备份自己那一份数据（见 [DEPLOY.md 第七节](DEPLOY.md)）。

**控制台备份**：「系统概览 → 数据维护」点**立即备份**，一个 zip 存进数据目录的 `backups/`，页面上可下载 / 删除。
里面有 `hub.db`（SQLite 在线备份接口，服务运行中也能备）+ 数据目录下其余全部现网数据——报告 `artifacts/`、固件仓
`firmware/`、云端上报的 `sync-outbox/` 以及以后新增的任何数据目录——+ 生效的配置文件（只留存）。不进备份的只有
备份自己、日志、已发布的更新包 `updates/`（恢复后到「系统更新」页重新上传或拉取一次）和恢复留档。
服务每天按设置自动备份一份（默认保留最近 7 份）；点「安装本机更新并重启」之前程序还会自动留一份「安装更新前」的
快照（只保留最近 3 份；单个目录超过 512 MB 的不打进快照，记在清单里）。

整目录归档（与控制台备份互补）：最稳妥的做法是定期停服几分钟，直接打包整个数据目录
（含 `hub.db`、`hub.db-wal`、`artifacts/`、`firmware/`）。服务运行时不要只拷 `hub.db`：WAL 文件里可能有
还没合并的数据。确需在线备份时，用控制台备份（或 SQLite 的在线备份接口，例如在有 Python 的开发机上执行
`sqlite3.connect(...).backup(...)`）。

保留建议：数据库每日一份、保留 30 天；报告制品按年度归档到另一块盘或对象存储。

### 6.2 恢复

**用控制台备份的 zip 恢复**：停止 Hub 后执行 `testsystem --hub --restore <备份zip>`。恢复前校验备份与数据库完整性；
清单里登记的每个数据目录（`artifacts/`、`firmware/`…）都换成备份里的那一份，当前数据先挪到 `restore-previous/<时间>/`，
不会直接丢掉；恢复后所有账号要重新登录。终端的备份与 hub 的备份互不通用，恢复时按清单校验并提示。
搬到新机器：新机器装好新版本后**先别启动**，执行上面的恢复命令（配置文件 `testsystem-hub.conf` 记得一起拷到解压目录下）。

整目录恢复：

1. 停止 Hub；
2. 把备份的整个数据目录放回原位置；
3. 启动 Hub，到控制台「系统概览」检查终端与报告数量。

## 7. 升级

**在线更新（仅打包版）**：控制台「系统更新」页（仅管理员）——把 CI 发布的更新包（`testsystem-<版本>-<平台>.zip` / `.tar.gz`）
上传发布，或配置 GitHub 仓库 + 访问 token 后直接从 Releases 拉取（私仓资产下载需要 token，可配代理）。
**更新包里只有程序，不带任何数据、数据库和配置**：流程、固件这些主数据以 Hub 为准，终端升级后从 Hub 同步。
各终端会自动检查、下载并在管理员确认后安装，页面上能看到每台终端当前的程序版本（握手时上报），谁还在旧版一目了然。

服务端自己用已发布的包自更新（「安装本机更新并重启」按钮，流程与终端一致）：先自动留一份数据快照（备份不了就不装）→
优雅停机 → 只换程序目录 `testsystem\`（根目录的启动脚本与文档一并换新；`hub-data\` 与 `testsystem-hub.conf` 在它旁边，
不碰）→ 重新拉起并做健康检查；新版本起不来自动回滚，并用安装前的快照还原数据。安装记录与失败原因、数据目录的位置、
换下来的旧程序目录（确认后可在这里删）都在这一页。源码运行的实例不支持在线安装；容器里跑的 Hub 也不支持自更新（拉新镜像重建容器即可）。
Linux 上由 systemd 以普通用户身份运行的服务（`install.sh` 装的就是，程序在 `/opt` 下改不了）同样不能在线安装，页面上会提示
改用新发布包里的 `install.sh` 重复执行（`sudo ./install.sh`，数据目录和配置文件都保留）。

**从 0.15.1 及更早的版本升到这一版**：终端和 Hub 的第一次都只能手动——那些版本的在线安装在 Windows 上有已知问题，
而且数据还在程序目录里面。步骤见 [DEPLOY.md 3.4](DEPLOY.md)（Hub 把 `data` 换成 `hub-data`、`testsystem.conf` 换成
`testsystem-hub.conf`），升上来以后的版本之间都能在线更新。

手动升级（无外网、跨大版本或在线更新不可用时）：

1. 备份数据目录（控制台「立即备份」即可）；
2. 停止 Hub；
3. 换程序目录，数据目录与配置文件留在原地不动——Windows 免安装包：把解压目录下的 `testsystem` 文件夹改名为
   `testsystem.old`，把新包里的 `testsystem` 文件夹放到同一位置，根目录的启动脚本与文档一并换成新的；
   Linux（systemd）：用新包里的 `install.sh` 重复执行就是升级；
4. 启动 Hub；数据库结构在启动时自动迁移（只向前迁移，不支持降级）；
5. 终端仍连接原地址即可，不需要重新配置 token。升级到带终端自助接入的版本后，还没保存过同步配置的终端会默认启用同步、并在局域网里查找主服务端（要主服务端打开了“允许终端自动发现”才会连上）；不需要同步的终端在「数据同步」页关掉“启用同步”即可。（0.16.0 起默认改回**关闭**：没保存过同步配置的终端装好后停在「未启用」，不会自己往局域网里找——要接主服务端的终端由管理员在「数据同步」页显式开启，或用接入包 `testsystem.conf` 的 `[hub]` 段预置地址；已保存过同步配置的终端不受影响。）

## 8. 安全建议

| 项 | 做法 |
| --- | --- |
| 管理员密码 | 首次登录立即修改，不要继续用 `admin123` |
| 设备 token | 一台终端一个 token，由终端凭接入码自助登记时取得（或管理员手动登记时生成）；换机或怀疑泄露时在「终端管理」重置：旧 token 立即失效，填过接入码的终端（通用接入码哪台都行，专属接入码只认它原来那台）一分钟内自己接回去 |
| 终端自助接入 | 默认关闭。推荐用「接入码」；「开放接入」只适合可信的厂内网络，不要在接入公网的机器上打开。专属接入码用完或泄露了随手作废；重新生成通用接入码会让旧码立即作废 |
| 终端自动发现 | 不做认证，默认关闭。打开后局域网里任何程序都能探到本服务端的地址；防火墙只对需要的网段放行 UDP 8100，不要把这个 UDP 端口映射到公网 |
| 传输 | 跨网段 / 公网必须 HTTPS；厂内也建议用反向代理加 TLS |
| 网络 | 防火墙只放行需要的网段；不要把 8100 直接映射到公网 |
| 账号 | 按人建账号：工程师（可改流程 / 固件 / 维修）、操作工（只读），不共用管理员 |
| 登录提示 | 对异地开放的服务端保持 `login_hints = false` |
| 审计 | 控制台的操作、登录失败、越权尝试都在「操作日志」页，定期抽查 |

## 9. 排障

| 现象 | 排查 |
| --- | --- |
| 打开地址是旧版表格页面，没有看板 | 程序目录里没有控制台页面文件（`testsystem/static/hub.html`）：发布包构建时前端没构建全。应急可先用 `/legacy` |
| 终端「测试连接」失败 | Hub 是否启动；地址端口是否正确；防火墙；token 是否被重置 |
| 401 设备 token 无效 | token 复制不完整；终端被停用；在「终端管理」重置 token 后，填过接入码的终端一分钟内自己接回去，没填的要重新填写 |
| 终端一直是“正在查找主服务端” | 终端没填地址、在局域网里找：服务端要在「终端管理」里打开“允许终端自动发现”，并且和终端在同一个网段；防火墙放行 UDP 8100（Docker 要映射 `8100/udp`）；服务端的网页服务要监听局域网地址（`[server] host` 不是 `127.0.0.1`）。跨网段的终端直接填地址 |
| 终端提示“找到了主服务端（…），但是连不上它” | 终端能探到服务端，但连不上它的网页端口：服务端的网页服务没监听那个地址（比如 `host` 配的是别的网卡），或防火墙只放行了 UDP、没放行网页的 TCP 端口 |
| 终端提示“自动接入主服务端被拒：…” | 冒号后面就是原因：服务端没开放自助接入、要求接入码、接入码不对或已失效、工站编号被另一台终端占用（对那个工站“重置 token”）、终端被停用。被拒记在服务端「操作日志」里（操作名“终端自助接入”；等管理员处理的那些，同一终端同一原因 10 分钟内只记第一条） |
| 开关开着，但提示 UDP 端口没有监听上 | 端口被别的程序占用，或被防火墙 / 杀毒软件拦了；用 `[hub] discovery_port` 换个端口 |
| 409 主数据版本冲突 | 两个地方改了同一流程 / 产品 / 工站；在终端「数据同步」页选择放弃本地或另存副本 |
| 422 流程校验失败 | 看终端「同步失败」列表的原因：常见是产品 / 工站尚未同步到服务端（先点「首次上传现有主数据」），或流程引用的固件还没上传到固件仓库 |
| 发布了流程，某台终端一直显示未下发 | 那台终端离线或还没拉完固件；上线后自动补齐。到「终端管理」看它的状态 |
| 报告在服务端查不到 | 终端待上传数量是否下降；「同步失败」是否有记录；「补传历史数据」 |
| 下载报告提示文件缺失（410） | 报告索引在库里，但 `artifacts/reports/` 下的文件没了（磁盘被清理或备份没带全） |
| 终端显示离线 | 终端是否启用同步；网络；超过 90 秒没有任何请求才判离线 |
| 登录提示“失败次数过多” | 同一来源 + 账号 10 分钟内失败 8 次被限流，等 10 分钟；纯内网可在配置里关掉 `login_throttle` |
| 页面打不开 / 端口被占 | 是否用 `--hub` 启动；`--check` 自检；`logs/testsystem.log`。启动器有**防误杀保护**：端口被占时会先健康检查分辨「上次的服务还活着」还是「残留进程」，按角色（`--hub` / `--cloud` / 脚本名）识别占用者——活着的服务不会重复启动，**不同角色或无法确认归属的进程拒绝自动结束**（含打包版同名 exe 的保护分支），按打印的 `netstat` / `taskkill` 命令手动处理；PID 文件在数据目录（`testsystem-hub.pid`） |
| 窗口还开着，但所有终端突然都连不上；`logs/testsystem.log` 里有 `Accept failed on a socket`、`WinError 64 指定的网络名不再可用`，前面一条 `Task exception was never retrieved` | 这台电脑的网卡地址变了（DHCP 换址、Wi-Fi 重连、睡眠唤醒）。0.15.0 及更早的 Windows 包遇到这个会把监听套接字关掉且不再重开，进程还在但不再接受连接，只能关窗口重启；0.15.1 起服务改用 Selector 事件循环，网卡变化不再影响监听。Hub 地址在 DHCP 下漂移本身仍要做地址保留，否则终端会连到别的设备 |
| 报告在云端查不到 | 控制台「云端上报」：是否已启用、最近成功时间与最近错误；云端站点是否被停用；必要时点「补传全部」 |

## 10. 容量与演进

- 单实例 SQLite 适合几十台测试终端、每天数千次运行的规模；
- 报告完整 JSON 存在 `artifacts/`，数据库只存索引，报告量增长主要占磁盘；
- 需要多实例、高可用、跨厂汇总或 BI 直连时，按 [DATA_ARCHITECTURE.md](DATA_ARCHITECTURE.md) 的规划把 Hub 存储切到
  PostgreSQL + 对象存储；终端协议与 `/api/v1` 不变。
