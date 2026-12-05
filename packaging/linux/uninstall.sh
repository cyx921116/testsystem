#!/usr/bin/env bash
# 卸载 Pilot 生产测试系统：停止并删除 systemd 服务和程序目录。
#
#   sudo ./uninstall.sh            卸载，保留数据目录和配置文件
#   sudo ./uninstall.sh --purge    连数据目录和配置文件一起删除（不可恢复，删之前先在系统设置页做备份）
set -euo pipefail

INSTALL_DIR="/opt/testsystem"
DATA_DIR="/var/lib/testsystem"
CONFIG_DIR="/etc/testsystem"
UNIT_FILE="/etc/systemd/system/testsystem.service"
SERVICE="testsystem.service"

if [ "$(id -u)" -ne 0 ]; then
  echo "请用 root 运行：sudo $0" >&2
  exit 1
fi

systemctl disable --now "$SERVICE" 2>/dev/null || true
rm -f "$UNIT_FILE"
systemctl daemon-reload

rm -rf "$INSTALL_DIR"

if [ "${1:-}" = "--purge" ]; then
  rm -rf "$DATA_DIR" "$CONFIG_DIR"
  echo "已停止并删除服务、程序、数据目录（$DATA_DIR）和配置（$CONFIG_DIR）。"
else
  echo "已停止并删除服务和程序。"
  echo "数据目录 $DATA_DIR 和配置 $CONFIG_DIR 已保留；确认不再需要时可用下面的命令一并删除："
  echo "  sudo $0 --purge"
fi
