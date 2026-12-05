#!/usr/bin/env bash
# Pilot 生产测试系统 安装 / 升级脚本（Linux，需要 root 和 systemd）。
#
#   sudo ./install.sh            安装，或升级到新版本（保留数据目录和配置文件）
#
# 安装位置：程序 /opt/testsystem，数据 /var/lib/testsystem，配置 /etc/testsystem/testsystem.conf，
# 服务名 testsystem（开机自启）。串口等设备靠 dialout 组拿权限。
# 没有 systemd 的环境（比如容器）不读本脚本，直接运行程序：
#   TESTSYSTEM_CONFIG=/etc/testsystem/testsystem.conf /opt/testsystem/testsystem/testsystem
set -euo pipefail

APP_USER="testsystem"
INSTALL_DIR="/opt/testsystem"
DATA_DIR="/var/lib/testsystem"
CONFIG_DIR="/etc/testsystem"
CONFIG_FILE="$CONFIG_DIR/testsystem.conf"
UNIT_FILE="/etc/systemd/system/testsystem.service"
SERVICE="testsystem.service"
SOURCE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if [ "$(id -u)" -ne 0 ]; then
  echo "请用 root 运行：sudo $0" >&2
  exit 1
fi
if [ ! -x "$SOURCE_DIR/testsystem/testsystem" ]; then
  echo "找不到可执行文件 $SOURCE_DIR/testsystem/testsystem：请在解压出来的目录里运行本脚本" >&2
  exit 1
fi
if ! command -v systemctl >/dev/null 2>&1; then
  echo "本脚本需要 systemd（systemctl）。没有 systemd 的环境请直接运行程序：" >&2
  echo "  TESTSYSTEM_CONFIG=$CONFIG_FILE $INSTALL_DIR/testsystem/testsystem" >&2
  exit 1
fi

echo "==> 系统用户 $APP_USER"
if ! id "$APP_USER" >/dev/null 2>&1; then
  # 发行版的 nologin 位置不同，两处都试
  useradd --system --home-dir "$DATA_DIR" --shell /usr/sbin/nologin "$APP_USER" 2>/dev/null \
    || useradd --system --home-dir "$DATA_DIR" --shell /sbin/nologin "$APP_USER"
fi
# 串口设备（/dev/ttyUSB0、/dev/ttyACM0）一般只有 dialout 组能读写
if getent group dialout >/dev/null 2>&1; then
  usermod -aG dialout "$APP_USER"
fi

if systemctl is-active --quiet "$SERVICE" 2>/dev/null; then
  echo "==> 停止正在运行的服务（升级期间短暂不可用）"
  systemctl stop "$SERVICE"
fi

echo "==> 安装程序到 $INSTALL_DIR"
mkdir -p "$INSTALL_DIR"
chown root:root "$INSTALL_DIR"
rm -rf "$INSTALL_DIR/testsystem.new"
cp -r "$SOURCE_DIR/testsystem" "$INSTALL_DIR/testsystem.new"
rm -rf "$INSTALL_DIR/testsystem"
mv "$INSTALL_DIR/testsystem.new" "$INSTALL_DIR/testsystem"
[ -f "$SOURCE_DIR/DEPLOY.md" ] && cp -f "$SOURCE_DIR/DEPLOY.md" "$INSTALL_DIR/DEPLOY.md"
# 程序目录对服务用户只读；确认主程序有执行权限
chmod -R a+rX "$INSTALL_DIR"
chmod 755 "$INSTALL_DIR/testsystem/testsystem"

echo "==> 数据目录 $DATA_DIR"
mkdir -p "$DATA_DIR"
# 已有的数据库、固件、备份不动，只把属主改成服务用户（否则服务写不进去）
chown -R "$APP_USER:$APP_USER" "$DATA_DIR"
chmod 750 "$DATA_DIR"

echo "==> 配置文件 $CONFIG_FILE"
mkdir -p "$CONFIG_DIR"
if [ ! -f "$CONFIG_FILE" ]; then
  cat > "$CONFIG_FILE" <<EOF
# Pilot 生产测试系统运行配置（安装脚本生成；按需修改后重启服务：systemctl restart testsystem）
[server]
# 0.0.0.0 = 局域网里的其他电脑可以用浏览器访问；只限本机就改成 "127.0.0.1"
host = "0.0.0.0"
port = 8000

[paths]
data_dir = "$DATA_DIR"

[security]
# 通过 HTTPS（反向代理）访问时改成 true
secure_cookie = false

[log]
# debug / info / warning / error；日志文件在 $DATA_DIR/logs/testsystem.log
level = "info"
EOF
else
  # 保留已有配置；老版本的配置里没有数据目录时补上，保证数据落在 $DATA_DIR
  if ! grep -q '^data_dir[[:space:]]*=' "$CONFIG_FILE"; then
    if grep -q '^\[paths\]' "$CONFIG_FILE"; then
      printf '\ndata_dir = "%s"\n' "$DATA_DIR" >> "$CONFIG_FILE"
    else
      printf '\n[paths]\ndata_dir = "%s"\n' "$DATA_DIR" >> "$CONFIG_FILE"
    fi
  fi
fi
chown root:"$APP_USER" "$CONFIG_FILE"
chmod 640 "$CONFIG_FILE"

echo "==> systemd 服务 $SERVICE"
# 模板里的用户、路径按上面的实际设置替换（改了本脚本开头的变量也照样生效）
sed -e "s|^User=.*|User=$APP_USER|" \
    -e "s|^Group=.*|Group=$APP_USER|" \
    -e "s|^WorkingDirectory=.*|WorkingDirectory=$INSTALL_DIR|" \
    -e "s|^Environment=TESTSYSTEM_CONFIG=.*|Environment=TESTSYSTEM_CONFIG=$CONFIG_FILE|" \
    -e "s|^ExecStart=.*|ExecStart=$INSTALL_DIR/testsystem/testsystem|" \
    "$SOURCE_DIR/testsystem.service" > "$UNIT_FILE"
chmod 644 "$UNIT_FILE"
systemctl daemon-reload
systemctl enable "$SERVICE"
systemctl start "$SERVICE"

# 等服务起来再做一次健康检查
PORT="$(sed -n 's/^port[[:space:]]*=[[:space:]]*"\{0,1\}\([0-9]\{1,5\}\).*/\1/p' "$CONFIG_FILE" | head -n 1)"
PORT="${PORT:-8000}"
healthy=0
for _ in 1 2 3 4 5 6 7 8 9 10; do
  if command -v curl >/dev/null 2>&1; then
    curl -fsS -m 2 "http://127.0.0.1:$PORT/api/health" >/dev/null 2>&1 && healthy=1 && break
  else
    systemctl is-active --quiet "$SERVICE" && healthy=1 && break
  fi
  sleep 1
done

echo
if [ "$healthy" -eq 1 ]; then
  echo "安装完成：服务已启动，并已设为开机自启。"
  echo "  浏览器访问：http://<这台机器的 IP>:$PORT"
  echo "  常用命令：systemctl status testsystem  |  systemctl stop testsystem  |  systemctl restart testsystem"
  echo "  运行日志：$DATA_DIR/logs/testsystem.log   （或 journalctl -u testsystem -f）"
  echo "  首次登录：admin / admin123，请登录后立即修改密码。"
else
  echo "警告：服务没有通过健康检查，请查看原因：journalctl -u testsystem -n 50" >&2
  echo "      以及 $DATA_DIR/logs/testsystem.log" >&2
  exit 1
fi
