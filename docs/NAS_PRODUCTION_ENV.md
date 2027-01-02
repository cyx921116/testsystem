# NAS 生产 / 调试环境部署说明

> NAS 固定在 **192.168.0.164**（群晖 DSM 7 + Container Manager）
> 最后更新：2026-12-31（Hub 0.17.8）；2027-01-02 补充一键脚本入口
> 关联文档：[NAS_ONE_CLICK.md](NAS_ONE_CLICK.md)（**一键部署 / 升级 / 回滚脚本，日常升级首选**）、[HUB_DEPLOY.md](HUB_DEPLOY.md)、[HUB_MIGRATE_WIN_TO_NAS.md](HUB_MIGRATE_WIN_TO_NAS.md)、[DEV_DEBUG.md](DEV_DEBUG.md)

## 1. 一眼看懂

| 环境 | 控制台地址 | 容器 | 镜像 | 部署目录 | 说明 |
| --- | --- | --- | --- | --- | --- |
| **生产** | `http://192.168.0.164:8100` | `testsystem-hub-1` | `testsystem:0.17.8` | `/volume1/docker/testsystem` | 正式产线 Hub，端口映射 **8100/tcp + 8100/udp**（终端自动发现），日志级别 `info` |
| **调试** | `http://192.168.0.164:8101` | `testsystem-debug-hub-1` | `testsystem:0.17.8` | `/volume1/docker/testsystem-debug` | 生产数据快照的独立调试实例，只映射 **8101/tcp**，`discovery_port = 0`（无自动发现），日志级别 `debug` |

在群晖 File Station 里就是：**docker 共享文件夹 → `testsystem`（生产）/ `testsystem-debug`（调试）**。

NAS 上**已不放源码、`.git`、构建工具和任何 git 凭据**，只保留运行中的镜像、容器、配置和数据。

## 2. 目录结构

```text
/volume1/docker/testsystem/                   ← 生产环境
├── docker-compose.yml
├── testsystem-hub.conf                       ← 生产配置（IP、站点、安全项）
├── hub-data/                                 ← 生产数据（挂到容器 /data）
│   ├── hub.db / hub.db-wal / hub.db-shm
│   ├── artifacts/                            报告文件
│   ├── firmware/                             固件仓（按内容哈希命名）
│   ├── updates/                              已发布的在线更新包
│   ├── backups/                              控制台自动/手动备份 zip
│   └── logs/testsystem.log
└── backups/
    └── hub-data-pre-deploy-20261231-143600.tar.gz   ← 首次部署前的数据快照

/volume1/docker/testsystem-debug/             ← 调试环境
├── docker-compose.yml
├── testsystem-hub.conf                       ← 调试配置（discovery_port = 0，level = debug）
├── hub-data/                                 ← 调试数据（生产快照拷贝，互不影响）
│   ├── hub.db
│   ├── artifacts/
│   ├── firmware/
│   ├── backups/ logs/
└── backups/
```

两个环境各自独立：**独立目录、独立端口、独立 Docker 网络、独立数据库**。调试环境不共享生产数据目录。

## 3. 生产环境（192.168.0.164:8100）

- 配置 `/volume1/docker/testsystem/testsystem-hub.conf` 关键项：
  - `[server] host = "0.0.0.0"`、`port = 8100`
  - `[paths] data_dir = "/data"`（容器内路径）
  - `[security] secure_cookie = false`、`login_hints = false`（配好 HTTPS 反向代理后改成 `true`）
  - `[hub] site_code = "default"`、`utc_offset_minutes = 480`、`login_throttle = true`
  - `[hub] discovery_port = 8100`、`advertise_url = "http://192.168.0.164:8100"`
- 容器 `testsystem-hub-1` 以 UID/GID `10001:10001` 运行；`hub-data` 属主必须是 `10001:10001`。
- 终端「数据同步」页的主服务端地址填 **`http://192.168.0.164:8100`**；已接入的终端不用重新填接入码 / token。
- 用了自动发现的：控制台「终端管理」里保持「允许终端自动发现本服务端」打开；NAS 防火墙放行 UDP 8100（仅局域网）。
- 群晖防火墙放行局域网 TCP 8100（+ UDP 8100），**不要把 8100 映射到公网**。

## 4. 调试环境（192.168.0.164:8101）

创建方式：用 `testsystem:0.17.8` 同一个镜像，单独的数据目录和端口；数据库用生产库的 SQLite 在线备份 API 导出的**一致快照**，同时拷贝了 `artifacts/` 和 `firmware/`，所以打开就有生产的流程 / 产品 / 工站 / 历史报告 / 固件。

- 快照时间：2026-12-31 15:56（当时 2 用户、18 流程、5 产品、4 工站、86 条测试运行、7 条固件记录）
- 账号密码与生产相同（都来自生产库快照）；**登录同一台电脑访问 8100 / 8101 时，浏览器 Cookie 不区分端口会互相覆盖，调试环境请用无痕窗口或另一个浏览器**。
- 隔离约定：
  - 调试配置 `discovery_port = 0` 且 compose **没有映射 UDP 端口** → 产线终端自动发现不会找到调试 Hub；
  - 但调试库里的终端 token 哈希与生产快照相同、且接入模式沿用生产设置，**不要把手动填地址的生产终端指到 8101**；调试请用专门的测试终端；
  - 调试环境里改的流程 / 数据只落在 `testsystem-debug/hub-data`，不会影响生产。
  - 两个环境每次启动都会各自轮换 `auth_secret`，已签发的登录 Cookie 重启即失效。

### 4.1 把调试环境刷新为生产最新快照

```bash
ssh root@192.168.0.164
export PATH=/var/packages/ContainerManager/target/usr/bin:$PATH

cd /volume1/docker/testsystem-debug
docker compose stop hub

# 清掉旧调试数据（确认当前目录是 testsystem-debug 再执行）
rm -rf hub-data/artifacts hub-data/firmware hub-data/hub.db*

# 拷生产报告与固件（只读拷贝，不影响生产）
cp -a /volume1/docker/testsystem/hub-data/artifacts hub-data/
cp -a /volume1/docker/testsystem/hub-data/firmware hub-data/

# 用生产容器的 SQLite 在线备份接口导出一致快照，再挪进调试目录
docker exec testsystem-hub-1 python -c "import sqlite3; s=sqlite3.connect('/data/hub.db'); d=sqlite3.connect('/data/backups/debug-seed.db'); s.backup(d); d.close(); s.close()"
mv /volume1/docker/testsystem/hub-data/backups/debug-seed.db hub-data/hub.db

chown -R 10001:10001 hub-data
docker compose up -d
docker compose ps          # 应为 Up (healthy)
```

### 4.2 把调试环境重置为空库

```bash
cd /volume1/docker/testsystem-debug
docker compose stop hub
rm -rf hub-data/hub.db* hub-data/artifacts hub-data/firmware hub-data/logs
chown -R 10001:10001 hub-data
docker compose up -d
```

空库启动后按首次初始化流程创建默认管理员（`admin / admin123`），登录后立即改密码。

## 5. 常用运维命令

NAS 上 `docker` 不在非交互 SSH 的默认 PATH，先导出一次：

```bash
ssh root@192.168.0.164
export PATH=/var/packages/ContainerManager/target/usr/bin:$PATH
```

### 生产

```bash
cd /volume1/docker/testsystem
docker compose ps                                # 状态 Up (healthy)
docker compose logs -f --tail=100 hub            # 实时日志
docker compose restart hub                       # 重启
docker compose up -d --force-recreate hub        # 改了 testsystem-hub.conf 后用这个（单文件挂载重启不一定刷新）
curl -s http://127.0.0.1:8100/api/health         # {"status":"ok","service":"hub","role":"hub","version":"0.17.8"}
```

### 调试

```bash
cd /volume1/docker/testsystem-debug
docker compose ps
docker compose logs -f --tail=100 hub
docker compose up -d --force-recreate hub
curl -s http://127.0.0.1:8101/api/health
```

## 6. IP 变更

2026-12-31 已把 NAS 从 `192.168.0.167` 固定为 **`192.168.0.164`**：

- 生产 `testsystem-hub.conf` 的 `[hub] advertise_url` 已改为 `http://192.168.0.164:8100`，并已重建容器生效；
- 每台终端「数据同步」页地址改成 `http://192.168.0.164:8100`（或 `testsystem.conf` 的 `[hub] url` 锁定项）；
- 调试环境没有 `advertise_url`、没有自动发现，IP 变化不需要改它。

以后再换 IP 时：

1. 改 `/volume1/docker/testsystem/testsystem-hub.conf` 的 `advertise_url`；
2. `cd /volume1/docker/testsystem && docker compose up -d --force-recreate hub`；
3. 终端地址跟着改，群晖 / 路由器上相关规则跟着改。

## 7. 升级 / 重新构建镜像（NAS 上没有源码）

> **日常升级首选一键脚本**（`packaging/docker/publish-nas.sh`，自动完成构建前端、传源码、NAS 上构建、升级前备份、切换、健康检查、
> 失败回滚与清理；`--status` / `--dry-run` / `--rollback`）：用法见 [NAS_ONE_CLICK.md](NAS_ONE_CLICK.md)。
> 下面的手工步骤作为备用，适用于脚本不可用或要逐步控制的场合。

数据库结构只向前迁移、不支持降级，**升级前先做备份**（控制台「系统概览 → 数据维护 → 立即备份」，或停容器打包 `hub-data`）。

### 7.1 推荐：在开发机 / 有 Docker 的机器上构建，导入 tar

在仓库根目录（有 `packaging/docker/Dockerfile` 的机器）执行：

```bash
# 注意：Dockerfile 第一行 "# syntax=docker/dockerfile:1" 已去掉，NAS 上构建不再拉 dockerfile 前端镜像
docker buildx build --platform linux/amd64 -f packaging/docker/Dockerfile -t testsystem:<新版本> --load .
docker save -o testsystem-<新版本>-amd64.tar testsystem:<新版本>
```

（Windows 上用 `docker save -o`，不要用 PowerShell 管道 `| gzip`，会把二进制转坏。）

上传到 NAS（群晖禁用 SFTP 子系统，scp 要加 `-O` 走传统协议）：

```bash
scp -O testsystem-<新版本>-amd64.tar root@192.168.0.164:/volume1/docker/testsystem/backups/
```

在 NAS 上导入并切换（生产、调试一起换）：

```bash
ssh root@192.168.0.164
export PATH=/var/packages/ContainerManager/target/usr/bin:$PATH
docker load -i /volume1/docker/testsystem/backups/testsystem-<新版本>-amd64.tar

cd /volume1/docker/testsystem
sed -i 's#image: testsystem:0.17.8#image: testsystem:<新版本>#' docker-compose.yml
docker compose up -d
docker compose ps
curl -s http://127.0.0.1:8100/api/health     # version 应为新版本

cd /volume1/docker/testsystem-debug
sed -i 's#image: testsystem:0.17.8#image: testsystem:<新版本>#' docker-compose.yml
docker compose up -d

# 确认没问题后清理
rm -f /volume1/docker/testsystem/backups/testsystem-<新版本>-amd64.tar
docker image rm testsystem:<旧版本>
```

### 7.2 如果必须在 NAS 上直接构建

NAS 当前已移除 buildx 插件，Docker 24 自带构建器不支持 Dockerfile 里的 `RUN --mount=type=cache`；临时重建步骤：

```bash
export PATH=/var/packages/ContainerManager/target/usr/bin:$PATH
# 1) 重新装 buildx 插件
curl -fL -o /usr/local/lib/docker/cli-plugins/docker-buildx \
  https://github.com/docker/buildx/releases/download/v0.12.1/buildx-v0.12.1.linux-amd64
chmod +x /usr/local/lib/docker/cli-plugins/docker-buildx

# 2) 源码临时拉到 /tmp（不要放进部署目录）
git clone --depth 1 https://github.com/cyx921116/testsystem.git /tmp/testsystem-src
# 若源码里 Dockerfile 带 "# syntax=docker/dockerfile:1"，删掉这一行（否则会去拉 Docker Hub 的 dockerfile 前端镜像）

# 3) 构建并切换（同 7.1 的 compose 改标签步骤）
cd /tmp/testsystem-src
docker build -f packaging/docker/Dockerfile -t testsystem:<新版本> .

# 4) 构建完清理源码、缓存、buildx
rm -rf /tmp/testsystem-src
docker builder prune -a -f
rm -f /usr/local/lib/docker/cli-plugins/docker-buildx
```

## 8. 网络现状与安全加固（2026-12-31 检查）

### 8.1 出口与拓扑

- 出口公网 IPv4：`58.242.81.5`（安徽联通），**无公网 IPv6**
- 拓扑是**两层 NAT**：
  ```text
  Internet ── 光猫 SG631Z（192.168.1.1，持公网 IP 58.242.81.5）
                 └─ Tenda AX12L Pro（WAN 192.168.1.147，LAN 192.168.0.1）
                      └─ NAS 192.168.0.164（eth3）
  ```
- 公网目前**进不来**：外部端口探测 443 / 5000 / 5001 / 8100 均超时；Tenda 的 UPnP 映射表里有 6 条给其它局域网设备的映射，没有一条指向 NAS（`.164`）；光猫侧未配置映射
- 没有配置 DDNS / QuickConnect，NAS 上只有群晖自签证书
- **决定：暂不开放公网，只做局域网访问**；以下防火墙已按此配置

### 8.2 群晖防火墙（已启用）

- 配置：`/usr/syno/etc/firewall.d/2.json`，active profile = `custom`，`firewall_settings.json` 中 `status: true`
- `custom` 规则（全局默认策略 DROP）：
  1. 允许 `192.168.0.0/24`（局域网，含测试终端 / 办公电脑）所有端口
  2. 允许 `127.0.0.1/32`（本机回环）
  3. 允许 `172.16.0.0/12`（Docker 容器网络访问宿主机）
  4. 其余来源一律 DROP（`DenyAll`）
- 实际生效的 iptables 链：`INPUT_FIREWALL` / `FORWARD_FIREWALL` 均以 `-j DROP` 结尾；公网来源即使将来路由器做了端口映射，也会被 NAS 防火墙丢弃
- 检查 / 修改（SSH root）：

  ```bash
  export PATH=/usr/syno/bin:$PATH
  /usr/syno/bin/synowebapi --exec api=SYNO.Core.Security.Firewall method=get version=1
  /usr/syno/bin/synofirewall --info
  iptables -S INPUT_FIREWALL
  iptables -S FORWARD_FIREWALL
  ```

  也可以直接在 DSM 网页「控制面板 → 安全性 → 防火墙」里看/改（profile 显示为 `custom`）。

### 8.3 以后如果要开放公网（按安全优先排序）

**方案 A：Tailscale（推荐，不需要在路由器开任何端口）**

1. NAS 安装 Tailscale（群晖 SPK 或 Docker；NAS 内核有 `/lib/modules/tun.ko`，可 `modprobe tun` 提供 `/dev/net/tun`），登录同一个 tailnet；
2. 远端同事装 Tailscale 登录同账号后访问 `https://<NAS>.<tailnet>.ts.net`（Tailscale Serve）——或需要公开 HTTPS 又不装客户端时用 Tailscale Funnel；
3. 防火墙放行 tailscale 来源：`100.64.0.0/10`（或 `tailscale0` 接口），其余公网来源仍保持 DROP；
4. 仍建议给 Hub 配 HTTPS（Tailscale Serve 自动证书），`secure_cookie = true`。

**方案 B：公网 443 端口映射 + DDNS + Let's Encrypt**

1. 光猫 SG631Z（需管理员登录）把外网端口转发到 Tenda WAN `192.168.1.147`（或把 Tenda 改为 AP/桥接模式），Tenda 再转发到 `192.168.0.164:443`；
2. 配 DDNS（群晖账号 `xxx.synology.me` 或自己的域名），签发 Let's Encrypt 证书；
3. 群晖 控制面板 → 登录门户 → 高级 → 反向代理：来源 `HTTPS 443` → 目标 `HTTP 127.0.0.1:8100`；
4. 生产 `testsystem-hub.conf` 的 `secure_cookie` 改 `true` 并重建容器；
5. 在防火墙 `custom` profile 最前面加一条**仅放行 TCP 443**（来源 `all`）的规则，其余保持 DROP；调试 8101 不放行；
6. 路由器/光猫只开这一个端口；联通家宽可能封 80/443，必要时改用外部非标端口（如 8443 → NAS 443）；
7. 公网 IP 是动态 PPPoE：必须配 DDNS，否则一段时间后地址变动会失联。

**方案 C：Cloudflare Tunnel**：需要一个托管在 Cloudflare 的域名；NAS 上跑 `cloudflared` 出站隧道指向 `http://127.0.0.1:8100`，Cloudflare 提供 HTTPS，无需改路由器；可加 Cloudflare Access（邮箱验证码）做访问控制。

### 8.4 其它安全建议

- 群晖管理员 / Hub 管理员密码改成强密码；Hub 保持 `login_hints = false`、`login_throttle = true`；按人分配工程师 / 操作工账号
- DSM 控制面板 → 安全性 → 保护：开启自动封锁（Auto Block），登录失败多次自动封 IP
- SSH 仅局域网可达（防火墙已限制）；建议不用时关闭 Telnet（当前 23 端口在 LAN 监听）、保持 SSH 密码仅给管理员用
- 光猫 / Tenda 管理界面不要暴露到公网；Tenda 的 UPnP 当前是开着的（已有 6 条其它设备的映射），如不需要可在路由器里关闭 UPnP
- 生产/调试数据目录只放 NAS 本地卷，不放 SMB/NFS；定期做控制台备份 + Hyper Backup

## 9. 安全与清理记录

2026-12-31 已做：

- 移除 NAS 上的源码目录 `/volume1/docker/testsystem/src`（466 MB，包含 `.git`；clone 走公开 HTTPS，`.git/config` 里只有仓库 URL，没有 token / 凭据）；
- 清理 Docker 构建缓存（约 924 MB），删除构建期镜像 `python:3.12-slim`、`ghcr.io/astral-sh/uv:0.13.10`，移除临时安装的 buildx 插件 `/usr/local/lib/docker/cli-plugins/docker-buildx`，删除 `/tmp/deploy-nas.sh`、`/tmp/deploy.log`；
- 检查部署目录、`/root`、`/tmp`、`/volume1/homes` 下的 `id_*` / `*.pem` / `.git-credentials` / `.netrc`：除 Syncthing 自己的 `https-cert.pem/https-key.pem` 和系统临时 CA 证书外，没有 git 私钥或令牌；`hub.db` 的 `settings` 表里也没有 GitHub token（只有站点 / 时区 / 限流 / 认证密钥等）；
- **唯一剩下的 SSH 公钥**是 `/root/.ssh/authorized_keys` 里的运维登录公钥（注释 `testsystem-Admin`，2026-12-31 添加，用于本次部署）。生产环境如果不保留这个公钥，直接 `rm -f /root/.ssh/authorized_keys`（之后只能靠密码 SSH）；需要继续远程维护就先留着。
- 旧 Windows 的 `E:\hub-data` 保持原样作为本地备份；旧 Windows Hub 已停止，不要再启动 / 恢复其开机自启，避免两套 Hub 各自产生数据。
- 生产数据迁移自 `E:\hub-data`：报告 175 个旧文件 + 部署后新报告、固件 6 个文件、历史备份 8 个、更新包 10 个（2.6 GB）均已到位；部署前数据库与旧 `hub.db` 一致（SHA-256 `2239bb45…3bc5`），NAS 上没有覆盖已有最新数据。

## 10. 验收清单

- [ ] 生产 `http://192.168.0.164:8100/api/health` 返回 `role: hub`、版本 `0.17.8`
- [ ] 调试 `http://192.168.0.164:8101/api/health` 返回 `role: hub`、版本 `0.17.8`
- [ ] `docker compose ps`：`testsystem-hub-1`、`testsystem-debug-hub-1` 都是 `Up (healthy)`
- [ ] 生产端口：TCP 8100 + UDP 8100；调试端口：仅 TCP 8101
- [ ] 终端「数据同步」地址为 `http://192.168.0.164:8100`，测试连接成功、队列清空
- [ ] 群晖防火墙仅对局域网放行 8100（TCP/UDP）、8101（TCP）；公网只按第 8 节开 443
- [ ] 控制台管理员密码已改、`login_hints = false`、`login_throttle = true`
- [ ] 生产数据备份（控制台自动备份 + NAS Hyper Backup / 快照）已开启
- [ ] 旧 Windows Hub 保持停止；`E:\hub-data` 留档
