# 部署手册（Linux 服务器 / Windows 单机与工控机）

本手册说明怎么把 Pilot 生产测试系统装到一台新机器上并长期运行。日常使用见[用户使用手册](USER_MANUAL.md)，开发和改代码见[项目开发说明](PROJECT_GUIDE.md)，运行故障按现象排查见[故障排查手册](TROUBLESHOOTING.md)，发布包由 CI 自动构建（打 tag 即出双平台包）见 [CI/CD 与版本管理](CI_CD.md)。

## 一、三种运行方式

| 方式 | 适用场景 | 需要装什么 |
| --- | --- | --- |
| Windows 免安装包 | 单机电脑、产线工控机 | 什么都不用装，解压后双击「启动.bat」 |
| Linux 安装包 | 服务器（长期在线、局域网访问） | systemd（Ubuntu / Debian / CentOS 等发行版自带） |
| 源码运行 | 开发、调试 | Python 3.12+ 和 uv，见 [README](../README.md) |

两种安装包都由 `packaging/build.py` 生成，里面带着程序运行需要的全部东西（Python、依赖库、前端页面），目标机器不用装 Python。**硬件厂商驱动不在包里**：用 CAN 适配器要先装 PCAN 等厂商驱动，用 J-Link 要先装 SEGGER J-Link Software。

> 服务器和工位机怎么分工：目前是“一台机器跑整套系统”——浏览器访问哪台机器，串口等硬件就接在哪台机器上。“中心服务器统一管流程和报告、各工位机本地跑测试并上报结果”的架构已经可选支持（主数据服务端，见第八节）。

## 二、构建部署包

```bash
# 在 PythonPro-test 目录下（先构建前端）。PyInstaller 不写进项目依赖，用 uv 的临时环境带上；
# --extra hardware 不能省：发布包要带上全部硬件驱动
uv run --extra hardware --with pyinstaller python packaging/build.py
```

- 产物在 `dist/` 下：`testsystem-<版本>-windows-x64.zip` 或 `testsystem-<版本>-linux-x64.tar.gz`。
- **发布包只带程序，不带任何数据、数据库和现网配置**。流程、产品、固件、账号这些以主数据服务端（Hub）的数据为准：终端装好后接入主服务端就自动同步下来；没接主服务端的终端用自己的数据目录。打包脚本的最后一道闸会检查产物里没有 `data/`、`hub-data/`、`*.db` 和现网 `*.conf`，发现就直接中止构建。
- Windows 包的根目录另带 `station-config\testsystem-001.conf ~ testsystem-004.conf` 四个工站预置配置（只含工站编号与接入主服务端的设置，不含账号），双击「选择本机工站.bat」一键套用。
- **PyInstaller 不能交叉打包**：在 Windows 上构建得到 Windows 包，在 Linux 上构建得到 Linux 包。要给 Linux 服务器出包，就在一台 Linux 机器（或 CI）上用同样的命令构建（Linux 上同样先装 uv 和 Node.js 构建前端）。
- 构建前先确认前端是最新的：脚本发现前端源码比构建产物新会直接报错，按提示执行 `npm run build` 即可。

## 三、Windows（单机电脑、工控机）

### 3.1 安装与启动

1. 把 zip 解压到一个**当前用户可写**的目录（比如 `D:\Pilot\`；只有 C 盘的电脑就在 C 盘根目录新建 `C:\Pilot\`，普通权限即可），不要放在 `C:\Program Files` 下——数据目录和配置文件就放在解压目录下（与程序目录并列），在线更新也要在这个目录里暂存新版本。放进去的话普通权限启动会直接提示「数据目录不可写」并退出（要么挪出来，要么以管理员身份运行）。
2. 双击「启动.bat」。会弹出一个服务窗口，里面有一行“监听地址”，用浏览器打开它（默认 <http://127.0.0.1:8000>）。**关闭这个窗口就是停止服务。**
3. 第一次启动会自动建库，初始账号 `admin / admin123`，登录后请立即改密码。

目录结构（程序与数据是分开的：升级只换 `testsystem` 文件夹，别把自己的文件放进去）：

```
Pilot\                                  ← 解压出来的目录（名字随意）
  启动.bat  安装开机自启.bat  取消开机自启.bat  选择本机工站.bat      终端的启动脚本（发布包只带终端脚本）
  DEPLOY.md                             说明文档
  station-config\                       工站预置配置（testsystem-001.conf ~ 004.conf）
  testsystem\                           程序目录（在线更新时整个换掉）
    testsystem.exe                      程序
    _internal\  vendor\                 运行库与随包的烧录工具（不要动）
    testsystem.conf.example             配置样例（只有终端的）
  data\                                 数据目录（第一次启动自动创建）：数据库、固件仓、备份、日志
  testsystem.conf                       配置文件（从样例复制，或由「选择本机工站.bat」生成）
```

### 3.2 让局域网里的其他电脑也能打开

把 `testsystem\testsystem.conf.example` 复制一份，改名为**解压目录下**（与 `testsystem` 文件夹并列）的 `testsystem.conf`，把 `host` 保持为 `"0.0.0.0"`，重启服务。其他电脑在浏览器里输入 `http://<这台机器的 IP>:8000`。只想本机使用就把 `host` 改成 `"127.0.0.1"`。Windows 防火墙第一次启动时如果询问，选“允许专用网络”。

产线终端要接入主数据服务端时不用手改配置：双击「选择本机工站.bat」选本机的工站编号，它会生成带工站编号与主服务端地址的 `testsystem.conf`（见 [DEPLOY_NO_CLOUD.md](DEPLOY_NO_CLOUD.md)）。

### 3.3 开机自启（可选）

双击「安装开机自启.bat」：在**当前用户**的“启动”文件夹里放一个快捷方式，以后每次登录 Windows 后自动弹出服务窗口。不需要管理员权限。取消时双击「取消开机自启.bat」。

工控机如果要“通电就自动运行”，还要在 Windows 里设置自动登录这个用户。

### 3.4 升级

**方式一：在线更新（推荐）。** 终端接入了主数据服务端时，管理员在主服务端控制台的「系统更新」页上传（或从 GitHub Releases 拉取）新版本的更新包，终端会在 30 分钟内自动发现并下载校验；没有接入主服务端的终端，管理员在终端的「系统更新」页「本地上传更新包」里选 CI 发布的整包（`testsystem-<版本>-windows-x64.zip`）。两种来源装起来是同一条流程，在「系统更新」页点「安装并重启」：

1. 先自动留一份数据快照（数据库 + 数据目录里的全部现网数据，见第七节）；备份不了就不装。
2. 服务停机，更新脚本把 `testsystem` 文件夹换成新版本，根目录的启动脚本和说明文档一并换成新版。
3. 重新拉起服务，页面自动恢复。`data\`、`hub-data\`、`testsystem.conf` 都在程序目录旁边，整个过程不碰。

新版本起不来会自动回滚到旧版本，并用安装前的快照还原数据。有测试在执行、烧录台有任务或老化通道在跑时安装会被拒绝，等它们结束再装。安装记录、失败原因、数据目录的位置都在「系统更新」页可见；换下来的旧程序目录 `testsystem.old` 留在解压目录下，用几天确认新版没问题后在同一页「更新留下的目录」里点删除（里面没有数据）。

**方式二：手动升级。** 从 0.15.1 及更早的版本升上来时**第一次只能用这种**：那些版本里的在线安装在 Windows 上有已知问题（更新脚本和暂存目录都放在程序目录里，程序目录一改名脚本就读不下去，服务会停在半路；健康检查的匹配式也有错），而且它们是按“数据放在程序目录里”的旧布局写的。这一版起更新脚本和暂存目录都在程序目录外面，升上来以后的版本之间都可以放心在线更新。

1. 关闭服务窗口（停止服务）。顺手在旧版本的“系统设置 → 数据备份”里点一次备份。
2. 把旧目录里的 `testsystem` 文件夹改名为 `testsystem.old`，把新包里的 `testsystem` 文件夹放到同一位置；再把新包根目录的启动脚本、`DEPLOY.md`、`station-config` 也拷过来（同名覆盖）。
3. 新包不用做别的；**从 0.15.1 或更早版本来的**要多做一步——把旧布局下放在程序目录里面的数据与配置挪到外面来：
   - `testsystem.old\data` 挪出来，与 `testsystem` 并列（变成 `Pilot\data`）；同机还跑着主服务端的话 `testsystem.old\hub-data` 同样挪出来。
   - `testsystem.old\testsystem.conf`（还有 `testsystem-hub.conf`）挪出来与 `testsystem` 并列；配置里 `paths.data_dir` 如果写的是程序目录里的路径，改成 `data`（相对路径按配置文件所在目录算）或者删掉这一行用默认值。
4. 双击「启动.bat」。新版本在 `data\` 里接着用原来的数据库与固件仓；「系统更新」页的「程序与数据的位置」应该显示两个并列的目录。
5. 确认正常后删除 `testsystem.old`。

不要只把新包的文件覆盖到旧的 `_internal` 里：新旧版本的运行库混在一起可能出问题。（万一解压时把新包直接盖在了旧目录上、`data` 和 `testsystem.conf` 还留在程序目录里面：新版本第一次启动会把它们自动挪到程序目录外面，日志里会打印挪到了哪里。）

### 3.5 杀毒软件

PyInstaller 打包的程序偶尔会被杀毒软件误报。被拦截时把整个 `testsystem` 目录加入杀毒软件的信任区，并在 Windows Defender 里添加排除项。

## 四、Linux 服务器

### 4.1 安装

```bash
tar -xzf testsystem-<版本>-linux-x64.tar.gz
cd testsystem-<版本>-linux-x64
sudo ./install.sh
```

`install.sh` 会做这些事（重复执行就是升级，数据和配置都保留）：

- 建一个系统用户 `testsystem`（不能登录），并加入 `dialout` 组以读写串口；
- 把程序装到 `/opt/testsystem`；
- 数据目录 `/var/lib/testsystem`（属主改为服务用户）；
- 没有配置文件时生成 `/etc/testsystem/testsystem.conf`（已有的不覆盖）；
- 安装 systemd 服务 `testsystem`，设为开机自启并启动，最后做一次健康检查。

结束时打印访问地址和常用命令。默认监听 `0.0.0.0:8000`，局域网里的其他电脑用浏览器打开 `http://<服务器 IP>:8000`。

如果服务器的防火墙默认拦截，放行端口（按实际使用的防火墙选一条）：

```bash
sudo ufw allow 8000/tcp                      # Ubuntu / Debian
sudo firewall-cmd --permanent --add-port=8000/tcp && sudo firewall-cmd --reload   # CentOS / RHEL
```

### 4.2 日常运维

```bash
systemctl status testsystem          # 运行状态
systemctl stop testsystem            # 停止（正在跑的测试和老化通道会先收尾）
systemctl restart testsystem         # 重启（改完配置后用）
journalctl -u testsystem -f          # 看服务输出
```

运行日志在 `/var/lib/testsystem/logs/testsystem.log`（5 MB 一份，保留 5 份，UTF-8 编码）。服务异常退出会自动拉起（5 秒后），手动停止的不会。

### 4.3 硬件相关

- **串口**：服务用户已在 `dialout` 组。插上设备后用 `ls /dev/ttyUSB* /dev/ttyACM*` 确认设备名，在“通讯配置”里填这个路径（不是 Windows 的 `COM3`）。
- **CAN**：Linux 上用 SocketCAN——先在系统里建好 `can0`，再在通讯项的“驱动接口”里填 `socketcan`；PCAN 等厂商接口要装厂商的 Linux 驱动。
- **J-Link**：在服务器上安装 SEGGER J-Link Software for Linux。

### 4.4 自检与卸载

```bash
sudo -u testsystem /opt/testsystem/testsystem/testsystem --check   # 不启动服务，检查文件、权限、依赖、端口
sudo ./uninstall.sh              # 卸载服务和程序，保留数据和配置
sudo ./uninstall.sh --purge      # 连数据和配置一起删（不可恢复，先做备份）
```

没有 systemd 的环境（比如容器）不读 `install.sh`，直接运行程序：

```bash
TESTSYSTEM_CONFIG=/etc/testsystem/testsystem.conf /opt/testsystem/testsystem/testsystem
```

## 五、配置

### 5.1 从哪里读配置

优先级：**命令行参数 > 环境变量 > 配置文件 > 默认值**。

配置文件 `testsystem.conf` 的查找顺序：环境变量 `TESTSYSTEM_CONFIG` 指定的文件 → **程序目录的上一级**下的 `testsystem.conf`（打包版：与启动脚本同级，在 `testsystem` 文件夹旁边）→ 程序目录下的 `testsystem.conf`（0.15.1 及更早的老布局；源码运行时是当前工作目录）。都没有时全部用默认值。

```toml
[server]
host = "0.0.0.0"          # 0.0.0.0 = 局域网可访问；127.0.0.1 = 仅本机
port = 8000
# ssl_certfile = "/etc/ssl/testsystem/fullchain.pem"   # 程序自带 TLS（可选）：与 ssl_keyfile 必须一起配，
# ssl_keyfile = "/etc/ssl/testsystem/privkey.pem"      # 配了就以 HTTPS 监听，会话 Cookie 自动带 Secure

[paths]
data_dir = "/var/lib/testsystem"   # 相对路径按配置文件所在目录算

[security]
secure_cookie = false      # 配了 SSL 证书时默认已带 Secure；纯 HTTP + HTTPS 反代部署要手动改 true
login_hints = false        # 默认不显示初始账号明文（缺省即 false，显式写明）

[log]
level = "info"             # debug / info / warning / error

[hub]                     # 接入主服务端的预置（可选）：写了的项「数据同步」页上是锁定的
# url = "http://192.168.1.10:8100"      # 主服务端地址；不写则终端在局域网里自动查找
# enroll_code = "…"                     # 接入码，向主服务端管理员索取
```

| 配置项 | 环境变量 | 命令行 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `server.host` | `TESTSYSTEM_HOST` | `--host` | `127.0.0.1` | 监听地址 |
| `server.port` | `TESTSYSTEM_PORT` | `--port` | `8000` | 端口 |
| `server.ssl_certfile` / `server.ssl_keyfile` | — | — | 空 | 程序自带 TLS：两个一起配就以 HTTPS 监听（都必填，只配一个按缺证书处理） |
| `paths.data_dir` | `TESTSYSTEM_DATA_DIR` | `--data-dir` | 打包版：程序目录旁边的 `data/`（与 `testsystem` 文件夹并列）；源码运行：工作目录下的 `data/` | 数据目录 |
| `security.secure_cookie` | `TESTSYSTEM_SECURE_COOKIE` | — | `false`（配了 SSL 证书则为 `true`） | 会话 Cookie 加 Secure 标记；HTTPS 反代（程序本身 HTTP）部署要手动改 `true` |
| `security.login_hints` | `TESTSYSTEM_LOGIN_HINTS` | — | `false` | 登录页“初始账号”快捷提示（默认关；提示接口免登录、含初始密码明文，显式 true 才开） |
| `log.level` | — | `--log-level` | `info` | 日志级别 |
| `hub.url` | `TESTSYSTEM_HUB_URL` | — | 空 | 预置主服务端地址（写了就启用同步）；不写时终端在局域网里自动查找 |
| `hub.enroll_code` | `TESTSYSTEM_HUB_ENROLL_CODE` | — | 空 | 预置接入码（终端自助接入用，向主服务端管理员索取） |
| `hub.enabled` | `TESTSYSTEM_HUB_ENABLED` | — | 写了地址就是启用 | 这台电脑不需要同步时写 `false` |
| `hub.discovery` | `TESTSYSTEM_HUB_DISCOVERY` | — | `true` | 自动查找主服务端（只在同一网段内有效） |
| `hub.discovery_port` | `TESTSYSTEM_HUB_DISCOVERY_PORT` | — | `8100` | 查找用的 UDP 端口（与主服务端的网页端口同号） |
| — | `TESTSYSTEM_CONFIG` | `--config` | — | 指定配置文件 |
| — | `TESTSYSTEM_ADMIN_PASSWORD` | — | `admin123` | 首次建库时的管理员密码 |
| — | `TESTSYSTEM_OPERATOR_PASSWORD` | — | `operator123` | 首次建库时的操作工密码 |

数据目录里有什么：`testsystem.db`（数据库：账号、流程、产品与工站主数据、测试运行与报告、烧录与老化记录、审计日志……）、`firmware/`（固件仓）、`backups/`（备份）、`logs/`（日志）、`updates/`（收下来的更新包与安装记录）、`testsystem.pid`（运行中才有）。**数据目录与程序目录是分开的**：升级、回滚都不碰它，搬机器只要带走它（见第七节）。

> 注意区分两类配置：上面这些写在 `testsystem.conf` 里、改完要重启；**运行期设置**（工位策略、报告归档目录 `report_save_dir`、烧录并行数 `flash_job_parallel`、烧录卡死判定等）存在数据库里，管理员登录后在「系统设置」页改、立即生效，不要到配置文件里找。

### 5.2 命令行一览

以 Windows 为例（Linux 把 `testsystem\testsystem.exe` 换成 `/opt/testsystem/testsystem/testsystem`，`--restore` 和 `--check` 前面再加 `sudo -u testsystem`）：

```bat
testsystem\testsystem.exe                              启动服务
testsystem\testsystem.exe --check                      自检：配置、页面文件、数据目录、数据库、依赖、端口
testsystem\testsystem.exe --port 9000                  临时换个端口启动
testsystem\testsystem.exe --restore 备份.zip            用备份恢复数据（服务要先停止）
testsystem\testsystem.exe --hub                        启动主数据服务端（默认 8100 端口、hub-data/，见第八节）
testsystem\testsystem.exe --cloud                      启动云端汇总服务（默认 8200 端口，见 HUB_DEPLOY.md）
testsystem\testsystem.exe --hub --check                不启动服务，只对主数据服务端做一遍自检
```

改了配置文件要重启服务才生效。

## 六、HTTPS（可选）

系统默认用 HTTP，适合局域网。需要跨网段或更严格的安全要求时有两种做法：

- **程序自带 TLS**：配置 `[server]` 里把 `ssl_certfile` 与 `ssl_keyfile` 一起配上（必须成对），服务直接以 HTTPS 监听，会话 Cookie 自动带 Secure 标记，不用装代理；
- **反向代理**：在前面的 nginx / Caddy 上做 HTTPS，并把配置里 `security.secure_cookie` 改成 `true`（否则浏览器不会在 HTTPS 下回传会话 Cookie）。nginx 示例：

```nginx
location / {
    proxy_pass http://127.0.0.1:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 300s;     # 烧录、长流程的请求耗时较久
    client_max_body_size 300m;   # 固件上传最大 256 MB
}
```

这时把 `server.host` 改成 `"127.0.0.1"`，只让反向代理访问服务。

服务一旦暴露到本机之外的网络的**不可信网段**（跨厂区、公网入口等），再做两件事：

1. 把 `security.login_hints` 改成 `false`：登录页“初始账号”快捷提示是免登录接口，会直接把仍在用初始密码的账号和密码明文回给浏览器，产线内网是便利设计，跨网段就是泄露面。
2. 知道“服务器目录浏览”（固件登记、烧录工具路径选择用的文件选择器）已收紧为**仅管理员**可用；给普通账号分配的工程师 / 操作工功能里不包含它。

反过来，同一受信产线内网里的多台电脑只是**各自用浏览器访问同一台服务器**：登录各自账号（多台电脑共用同一个操作工账号也没问题），在执行台选好自己的工位——工位会记住在这台电脑上（下次打开自动选中），不同工位的测试互不阻塞，同时最多测几台由工位策略的「最大并行测试数」控制。

## 七、备份、恢复与搬到另一台机器

### 7.1 什么会被备份

每台机器备份自己的数据；主数据服务端备份的是全部终端汇总上来的数据：

| 角色 | 备的是哪里的数据 | 备份文件放在 |
| --- | --- | --- |
| 测试终端 | 本机数据目录 `data\` | `data\backups\` |
| 主数据服务端 | `hub-data\`：所有终端上报的运行、报告、烧录、老化记录，流程 / 产品 / 工站主数据，固件仓，控制台账号 | `hub-data\backups\` |
| 云端汇总服务 | 不做备份（各站点的数据在各自的厂内主数据服务端上） | — |

一份备份是一个 zip，里面有（清单 `manifest.json`，格式 2）：

- **数据库**（`testsystem.db` / `hub.db`）：账号、流程脚本、产品与工站主数据、通讯配置、系统设置、测试运行与报告、烧录记录与任务、老化轮次、操作日志、扫码记录……用 SQLite 在线备份接口导出，服务开着也能备；
- **数据目录下其余全部现网数据**：固件仓 `firmware/`、终端上报的运行包 `artifacts/`（主数据服务端）、TF 卡整包、NC 文件、报告、摄像头图片、同步外发箱 `sync-outbox/`，以及以后新增的任何数据目录——按目录整体带走，新增目录不用改备份逻辑；
- **数据目录下的零散文件**（运行期的 `*.pid` 除外）；
- **生效的配置文件**（放在备份的 `conf/` 下，只留存；恢复时不覆盖现网配置）。

不进备份的只有四样：备份自己（`backups/`）、日志（`logs/`）、更新包缓存（`updates/`，可以重新下载）和恢复留档（`restore-previous/`）。主数据服务端上已发布的更新包也在 `updates/` 里，所以同样不进备份：恢复到新机器后到控制台「系统更新」页重新上传或从 GitHub 再拉一次。

三种备份：**手动**（页面点「立即备份」）、**自动**（服务启动时距上次自动备份超过设定的小时数就备一份，只保留最近 N 份）、**安装更新前的快照**（点「安装并重启」时自动留一份，只保留最近 3 份；单个目录超过 512 MB 的不打进快照，记在清单里，恢复时也不动它）。

### 7.2 恢复

恢复前会校验备份与数据库完整性。清单里登记的每个数据目录都换成备份里的那一份，当前数据先挪到数据目录的 `restore-previous/<时间>/` 下，不会直接丢掉。恢复后所有账号要重新登录。

1. 停止服务：Windows 关掉服务窗口；Linux `systemctl stop testsystem`。
2. Windows 执行 `testsystem\testsystem.exe --restore <备份文件.zip>`；Linux 执行 `sudo -u testsystem /opt/testsystem/testsystem/testsystem --restore <备份文件.zip>`（要用服务用户执行，恢复出来的文件才归它所有）。恢复主数据服务端时带上角色参数：`testsystem.exe --hub --restore <备份文件.zip>`。
3. 启动服务。

老格式的备份（只有数据库和固件仓）照样能恢复。

### 7.3 搬到另一台机器 / 重装

- **整台终端搬家**：旧机器在“系统设置 → 数据备份”里做一份备份，把 zip 拷到新机器 → 新机器按第三节装好新版本，**先别启动** → 按 7.2 恢复 → 启动。配置文件 `testsystem.conf` 不在数据目录里，记得一起拷到新机器的解压目录下（备份的 `conf/` 里也留了一份）；想连历史备份一起带，把旧机器的 `data\backups\` 整个拷到新机器的 `data\` 下。
- **主数据服务端搬家**：同样先在控制台「系统概览 → 数据维护」里备份，新机器装好后 `testsystem.exe --hub --restore`。全部终端的汇总数据都在这一份里，终端不用逐台处理。
- **只搬流程**：“流程编排”里每个流程的「⋯」菜单可以「下载 JSON」，「导出全部」得到全部启用中的流程；在另一台机器上「导入」。步骤式（v1）流程也可以导出 / 导入 Excel 表格（见用户手册 4.5）。通讯项（串口号等）是每台机器自己的配置，需要在那台机器的“通讯配置”页单独设置。
- **只换程序、数据不动**：重装或回退程序版本时，`data\`、`hub-data\` 与 `testsystem.conf` 留在原地，换 `testsystem\` 文件夹即可（见 3.4）。

## 八、主数据服务端（Hub，可选）

要在多台测试终端之间共享流程、产品、工站，汇总测试数据并远程管理，在一台常开的电脑 / 服务器 / NAS 上启动主数据服务端（同一个程序，换一个启动参数）：

- 主数据服务端已迁到 **NAS 上的 Docker 容器**里运行（源码包的 `packaging/docker/`，迁移步骤见 [HUB_MIGRATE_WIN_TO_NAS.md](HUB_MIGRATE_WIN_TO_NAS.md)）。发布包**只带终端的启动脚本**：不再附带 Hub / 云端的启动脚本、配置样例与说明文档，需要手动起 Hub 时用命令行 `testsystem --hub`（默认 8100 端口、`hub-data/` 数据目录）；
- 浏览器打开 `http://<服务端 IP>:8100` 就是它的控制台：生产看板、各统计页、流程编排（发布后几秒内下发到全部终端）、产品与工站、固件仓库、维修登记、终端与账号管理；
- 终端在「数据同步」页填接入码就能自己接入（服务端是「开放接入 + 自动发现」时什么都不用填；见 HUB 部署手册 2.4 节），再点一次「首次上传现有主数据」；
- 终端仍保留本地 SQLite，断网可继续测试，恢复后自动补传；主数据的冲突按“服务端为准 + 本地另存副本”处理。

发布包里必须同时带两套前端构建产物（`index.html` 是终端界面，`hub.html` 是控制台），缺任何一个打包都会报错。
硬件仍接在执行测试的终端上，服务端不控制硬件。详细部署、让异地同事访问到的网络做法、备份与排障见 [HUB 部署手册](HUB_DEPLOY.md)，页面用法见[控制台使用手册](HUB_CONSOLE.md)，协议与数据模型见 [HUB 架构](HUB_ARCHITECTURE.md)。更长期的中心 PostgreSQL / 对象存储方案见[数据架构](DATA_ARCHITECTURE.md)。
