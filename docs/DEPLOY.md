# 部署手册（Linux 服务器 / Windows 单机与工控机）

本手册说明怎么把 Pilot 生产测试系统装到一台新机器上并长期运行。日常使用见[用户使用手册](USER_MANUAL.md)，开发和改代码见[项目开发说明](PROJECT_GUIDE.md)，运行故障按现象排查见[故障排查手册](TROUBLESHOOTING.md)，发布包由 CI 自动构建（打 tag 即出双平台包）见 [CI/CD 与版本管理](CI_CD.md)。

## 一、三种运行方式

| 方式 | 适用场景 | 需要装什么 |
| --- | --- | --- |
| Windows 免安装包 | 单机电脑、产线工控机 | 什么都不用装，解压后双击「启动.bat」 |
| Linux 安装包 | 服务器（长期在线、局域网访问） | systemd（Ubuntu / Debian / CentOS 等发行版自带） |
| 源码运行 | 开发、调试 | Python 3.12+ 和 uv，见 [README](../README.md) |

两种安装包都由 `packaging/build.py` 生成，里面带着程序运行需要的全部东西（Python、依赖库、前端页面），目标机器不用装 Python。**硬件厂商驱动不在包里**：用 CAN 适配器要先装 PCAN 等厂商驱动，用 J-Link 要先装 SEGGER J-Link Software。

> 服务器和工位机怎么分工：目前是“一台机器跑整套系统”——浏览器访问哪台机器，串口等硬件就接在哪台机器上。“中心服务器统一管流程和报告、各工位机本地跑测试并上报结果”的架构还没有做，见第八节。

## 二、构建部署包

```bash
# 在 PythonPro-test 目录下（先构建前端）。PyInstaller 不写进项目依赖，用 uv 的临时环境带上；
# --extra hardware 不能省：发布包要带上全部硬件驱动
uv run --extra hardware --with pyinstaller python packaging/build.py
```

- 产物在 `dist/` 下：`testsystem-<版本>-windows-x64.zip` 或 `testsystem-<版本>-linux-x64.tar.gz`。
- **带上现网数据（数据库、固件仓、备份）一起打包**：加 `--with-data`（默认取仓库 `src/data`，也可 `--data-dir <目录>` 指定）。数据库用 SQLite backup API 做一致性快照，服务开着也能打；解压后直接启动就带着当前账号、流程、烧录通道与固件仓。**这样的包含账号密码哈希与 MES 密钥，只用于自己部署，不要外发。**
  ```bash
  uv run --extra hardware --with pyinstaller python packaging/build.py --with-data
  ```
- **PyInstaller 不能交叉打包**：在 Windows 上构建得到 Windows 包，在 Linux 上构建得到 Linux 包。要给 Linux 服务器出包，就在一台 Linux 机器（或 CI）上用同样的命令构建（Linux 上同样先装 uv 和 Node.js 构建前端）。
- 构建前先确认前端是最新的：脚本发现前端源码比构建产物新会直接报错，按提示执行 `npm run build` 即可。

## 三、Windows（单机电脑、工控机）

### 3.1 安装与启动

1. 把 zip 解压到一个**当前用户可写**的目录（比如 `D:\Pilot\`），不要放在 `C:\Program Files` 下——数据库和日志默认写在程序目录里。
2. 双击「启动.bat」。会弹出一个服务窗口，里面有一行“监听地址”，用浏览器打开它（默认 <http://127.0.0.1:8000>）。**关闭这个窗口就是停止服务。**
3. 第一次启动会自动建库，初始账号 `admin / admin123`，登录后请立即改密码。

目录结构：

```
testsystem-<版本>-windows-x64\
  启动.bat  安装开机自启.bat  取消开机自启.bat
  DEPLOY.md
  testsystem\
    testsystem.exe            程序
    _internal\                运行库（不要动）
    testsystem.conf.example   配置示例
    data\                     数据（第一次启动自动创建）：数据库、固件仓、备份、日志
```

### 3.2 让局域网里的其他电脑也能打开

复制 `testsystem\testsystem.conf.example`，改名为同目录下的 `testsystem.conf`，把 `host` 保持为 `"0.0.0.0"`，重启服务。其他电脑在浏览器里输入 `http://<这台机器的 IP>:8000`。只想本机使用就把 `host` 改成 `"127.0.0.1"`。Windows 防火墙第一次启动时如果询问，选“允许专用网络”。

### 3.3 开机自启（可选）

双击「安装开机自启.bat」：在**当前用户**的“启动”文件夹里放一个快捷方式，以后每次登录 Windows 后自动弹出服务窗口。不需要管理员权限。取消时双击「取消开机自启.bat」。

工控机如果要“通电就自动运行”，还要在 Windows 里设置自动登录这个用户。

### 3.4 升级

1. 关闭服务窗口（停止服务）。
2. 在“系统设置 → 数据备份”里做一次备份（或者直接复制整个 `testsystem\data` 目录）。
3. 解压新包。把旧目录里的 `testsystem` 改名为 `testsystem.old`，把新包里的 `testsystem` 放到同一位置，再把旧目录里的 `data` 文件夹和 `testsystem.conf`（如果有）挪进新的 `testsystem` 目录。
4. 双击「启动.bat」。确认正常后再删除 `testsystem.old`。

不要只把新包的文件覆盖到旧的 `_internal` 里：新旧版本的运行库混在一起可能出问题。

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

配置文件 `testsystem.conf` 的查找顺序：环境变量 `TESTSYSTEM_CONFIG` 指定的文件 → 程序所在目录下的 `testsystem.conf`（源码运行时是当前工作目录）。都没有时全部用默认值。

```toml
[server]
host = "0.0.0.0"          # 0.0.0.0 = 局域网可访问；127.0.0.1 = 仅本机
port = 8000

[paths]
data_dir = "/var/lib/testsystem"   # 相对路径按配置文件所在目录算

[security]
secure_cookie = false      # 通过 HTTPS 访问时改 true
login_hints = true         # 跨网段 / 非可信网络部署时改 false（登录页不再提示初始账号）

[log]
level = "info"             # debug / info / warning / error
```

| 配置项 | 环境变量 | 命令行 | 默认值 | 说明 |
| --- | --- | --- | --- | --- |
| `server.host` | `TESTSYSTEM_HOST` | `--host` | `127.0.0.1` | 监听地址 |
| `server.port` | `TESTSYSTEM_PORT` | `--port` | `8000` | 端口 |
| `paths.data_dir` | `TESTSYSTEM_DATA_DIR` | `--data-dir` | 程序目录下的 `data/` | 数据目录 |
| `security.secure_cookie` | `TESTSYSTEM_SECURE_COOKIE` | — | `false` | 会话 Cookie 加 Secure 标记 |
| `security.login_hints` | `TESTSYSTEM_LOGIN_HINTS` | — | `true` | 登录页“初始账号”快捷提示；跨网段部署建议关（提示接口免登录、含初始密码明文） |
| `log.level` | — | `--log-level` | `info` | 日志级别 |
| — | `TESTSYSTEM_CONFIG` | `--config` | — | 指定配置文件 |
| — | `TESTSYSTEM_ADMIN_PASSWORD` | — | `admin123` | 首次建库时的管理员密码 |
| — | `TESTSYSTEM_OPERATOR_PASSWORD` | — | `operator123` | 首次建库时的操作工密码 |

数据目录里有什么：`testsystem.db`（数据库）、`firmware/`（固件仓）、`backups/`（备份）、`logs/`（日志）、`testsystem.pid`（运行中才有）。

### 5.2 命令行一览

以 Windows 为例（Linux 把 `testsystem\testsystem.exe` 换成 `/opt/testsystem/testsystem/testsystem`，`--restore` 和 `--check` 前面再加 `sudo -u testsystem`）：

```bat
testsystem\testsystem.exe                              启动服务
testsystem\testsystem.exe --check                      自检：配置、页面文件、数据目录、数据库、依赖、端口
testsystem\testsystem.exe --port 9000                  临时换个端口启动
testsystem\testsystem.exe --restore 备份.zip            用备份恢复数据（服务要先停止）
```

改了配置文件要重启服务才生效。

## 六、HTTPS（可选）

系统默认用 HTTP，适合局域网。需要跨网段或更严格的安全要求时，在前面的反向代理上做 HTTPS，并把配置里 `security.secure_cookie` 改成 `true`（否则浏览器不会在 HTTPS 下回传会话 Cookie）。nginx 示例：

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

- **整库备份与恢复**：“系统设置 → 数据备份”里手动备份或设自动备份，得到含数据库和固件仓的 zip。恢复前先停止服务，再执行 `testsystem --restore <备份文件.zip>`：Windows 是 `testsystem\testsystem.exe --restore <备份文件.zip>`；Linux 先 `systemctl stop testsystem`，再 `sudo -u testsystem /opt/testsystem/testsystem/testsystem --restore <备份文件.zip>`（要用服务用户执行，恢复出来的文件才归它所有），然后 `systemctl start testsystem`。恢复前的数据会挪到数据目录的 `restore-previous/` 下，不会丢。恢复后所有账号要重新登录。
- **只搬流程**：“流程编排”里每个流程可以「下载」成 JSON 文件，「导出全部」得到全部启用中的流程；在另一台机器上「导入流程」。也可以按模板填 Excel 表格再导入。通讯项（串口号等）是每台机器自己的配置，需要在那台机器的“通讯配置”页单独设置。
- **换机器**：新机器按本手册装好后恢复备份，或者只导入流程文件后重新配置通讯项。

## 八、以后的架构：中心服务器 + 多工位机（尚未实现）

一台服务器的**多工位并行**已经实现：各工位电脑用浏览器访问同一台服务器，各自选工位同时测试（见第六节的说明）。还没有做的是“中心服务器统一管理流程、报告和 MES 对接、各工位机本地执行测试并上报结果”的**分机部署**架构——硬件必须接在执行测试的那台机器上，所以服务器放到云端时工厂里的机器够不着串口，这部分需要单独设计（哪些数据下行 / 上行、离线时怎么缓存、冲突怎么处理）。目前已就绪的基础：配置和数据目录可以完全放在程序之外（服务器部署不依赖程序目录）；流程可以用文件在服务器和工位机之间迁移。

> 数据中心化（数据库放中心服务器、工位机本地执行）的方案拆解、分两步走的预留计划与决策点，见[路线图](ROADMAP.md)第二节；更远期的云端中心 + 边缘执行也在同文件第三节。
