#!/usr/bin/env bash
# Pilot 生产测试系统 —— 主数据服务端（Hub）NAS 一键部署 / 升级 / 回滚脚本（在 NAS 上执行）
#
# 适用：群晖 DSM 7（Container Manager）/ 威联通 / 任意已装 Docker 的 Linux（bash 4+）。
# 首次部署：建目录 -> 构建 / 导入镜像 -> 生成配置与 docker-compose.yml -> 修正数据目录属主 ->
#           --hub --check 自检 -> 后台启动 -> 等健康检查通过。可重复执行：数据、已有配置不会被覆盖。
# 升级（部署目录里已经跑着 Hub）：升级前备份 -> 构建 / 导入新镜像 -> 只改 docker-compose.yml 里的镜像标签 ->
#           自检 -> 重建容器 -> 等健康检查通过；新版本起不来时自动回滚到旧镜像，并用升级前的备份还原数据。
#           同一版本号重打时，旧镜像会另存为 testsystem:<版本>-prev-<时间>，回滚不受影响。
#
# 用法（在 NAS 上以 root / sudo 执行。一般不用手工跑：开发机上执行 packaging/docker/publish-nas.sh，
#       它会把本脚本和源码包传上来再调用本脚本）：
#   sudo bash deploy-nas.sh --source-tar /tmp/testsystem-src-0.18.1.tar.gz      # 用开发机传来的源码包构建并部署 / 升级
#   sudo bash deploy-nas.sh --source /volume1/docker/testsystem/src              # 用 NAS 本机上的源码目录构建
#   sudo bash deploy-nas.sh --image-tar /volume1/docker/testsystem/backups/testsystem-0.18.1-amd64.tar
#                                                                                # 导入别处 docker save 的镜像，不在本机构建
#   sudo bash deploy-nas.sh --skip-build                                         # 镜像已在本机，只做配置 / 启动 / 升级
#   sudo bash deploy-nas.sh --restore /volume1/docker/testsystem/backups/testsystem-20261231-120000.zip
#   sudo bash deploy-nas.sh --status                                             # 只看状态，不改任何东西
#   sudo bash deploy-nas.sh --rollback                                           # 回到上一次升级前的镜像和数据
#
# 选项：
#   --dir DIR             部署目录（默认 /volume1/docker/testsystem；调试环境用 /volume1/docker/testsystem-debug）
#   --port PORT           宿主机网页端口（默认 8100；容器内固定 8100。调试环境用 8101）
#   --nas-ip IP           NAS 局域网 IP（默认自动探测；只在生成新配置时用于 advertise_url）
#   --source DIR          源码仓库目录（默认按脚本位置推断：<仓库>/packaging/docker/）
#   --source-tar FILE     源码包（.tar.gz / .tgz / .tar，由 publish-nas.sh 生成）：解压到临时目录当源码用，结束后删除
#   --version VER         镜像版本标签（默认取源码 pyproject.toml 的 version）
#   --image NAME:TAG      直接指定镜像名（默认 testsystem:<version>）
#   --image-tar FILE      导入别处 docker save 得到的 .tar / .tar.gz（不在本机构建）
#   --rebuild             镜像已存在也重新构建（默认：同一份源码构建过就跳过）
#   --skip-build          不构建，直接用本机已有镜像
#   --no-backup           切换镜像前不做数据备份（默认做：控制台同款 zip，落在 hub-data/backups/）
#   --no-rollback         新版本起不来时不自动回滚（默认回滚到旧镜像，并用升级前的备份还原数据）
#   --rollback            回滚上一次升级：换回旧镜像 + 用升级前备份还原数据（没有升级记录时提示手工步骤）
#   --status              只查看状态（镜像、容器健康、版本、升级记录、本机的 testsystem 镜像）
#   --regenerate-compose  已有 docker-compose.yml 也按本脚本的模板重新生成（默认升级只改 image 那一行）
#   --https               生成配置时 secure_cookie = true（先配好 HTTPS 反向代理再用）
#   --no-discovery        关闭终端自动发现（不映射 UDP 端口，新配置里 discovery_port = 0；调试环境用）
#   --restore ZIP         启动前先用备份 zip 恢复数据（会先停掉现有 Hub 容器）
#   --site-code CODE      站点标识（默认 default，仅在生成新配置时生效）
#   --keep-source         结束后保留解压出来的源码（默认删除）
#   --keep-build-cache    结束后保留构建缓存与构建期基础镜像（默认构建成功后清理：生产 NAS 只留运行所需）
#   --keep-buildx         结束后保留临时安装的 buildx 插件（默认删除）
#   -h, --help            显示帮助
#
# 环境变量（命令行同名选项优先）：DEPLOY_DIR / HOST_PORT / NAS_IP / VERSION / IMAGE / IMAGE_TAR /
#   SECURE_COOKIE / SITE_CODE / BUILDX_VERSION（临时安装的 buildx 版本，默认 0.12.1）/
#   BUILDX_PLUGIN_DIR（buildx 插件目录，默认 /usr/local/lib/docker/cli-plugins）/ WORK_ROOT（临时目录，默认 /tmp）
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)

DEPLOY_DIR="${DEPLOY_DIR:-/volume1/docker/testsystem}"
HOST_PORT="${HOST_PORT:-8100}"
NAS_IP="${NAS_IP:-}"
VERSION="${VERSION:-}"
IMAGE="${IMAGE:-}"
IMAGE_TAR="${IMAGE_TAR:-}"
SOURCE_TAR="${SOURCE_TAR:-}"
SECURE_COOKIE="${SECURE_COOKIE:-false}"
SITE_CODE="${SITE_CODE:-default}"
BUILDX_VERSION="${BUILDX_VERSION:-0.12.1}"
BUILDX_PLUGIN_DIR="${BUILDX_PLUGIN_DIR:-/usr/local/lib/docker/cli-plugins}"
WORK_ROOT="${WORK_ROOT:-/tmp}"
SOURCE_DIR=""
RESTORE_ZIP=""
SKIP_BUILD="${SKIP_BUILD:-0}"
REBUILD="${REBUILD:-0}"
ENABLE_DISCOVERY="${ENABLE_DISCOVERY:-1}"
DO_BACKUP=1
AUTO_ROLLBACK=1
DO_ROLLBACK=0
SHOW_STATUS=0
REGENERATE_COMPOSE=0
KEEP_SOURCE=0
KEEP_BUILD_CACHE=0
KEEP_BUILDX=0
IMAGE_SPECIFIED=0
# 运行期状态（cleanup 会用到）
REPO_ROOT=""
TEMP_SRC_DIR=""
SRC_HASH=""
BASE_IMAGES=""
PREBUILD_TAG=""
BUILT=0
INSTALLED_BUILDX=0
BUILDX_HAD_STATE=0
COMPOSE_BACKUP=""

usage() {
  # 打印文件头部的用法与选项说明（第 2 行到 set -euo 之前）
  awk 'NR > 1 && /^set -euo pipefail/ { exit } NR > 1' "${BASH_SOURCE[0]}" | sed 's/^# \{0,1\}//'
}

die() {
  echo "错误：$*" >&2
  exit 1
}

info() {
  echo "==> $*"
}

warn() {
  echo "警告：$*" >&2
}

while [ $# -gt 0 ]; do
  case "$1" in
    --dir)
      [ $# -ge 2 ] || die "--dir 需要参数"
      DEPLOY_DIR="$2"
      shift 2
      ;;
    --port)
      [ $# -ge 2 ] || die "--port 需要参数"
      HOST_PORT="$2"
      shift 2
      ;;
    --nas-ip)
      [ $# -ge 2 ] || die "--nas-ip 需要参数"
      NAS_IP="$2"
      shift 2
      ;;
    --source)
      [ $# -ge 2 ] || die "--source 需要参数"
      SOURCE_DIR="$2"
      shift 2
      ;;
    --source-tar)
      [ $# -ge 2 ] || die "--source-tar 需要参数"
      SOURCE_TAR="$2"
      shift 2
      ;;
    --version)
      [ $# -ge 2 ] || die "--version 需要参数"
      VERSION="$2"
      shift 2
      ;;
    --image)
      [ $# -ge 2 ] || die "--image 需要参数"
      IMAGE="$2"
      IMAGE_SPECIFIED=1
      shift 2
      ;;
    --image-tar)
      [ $# -ge 2 ] || die "--image-tar 需要参数"
      IMAGE_TAR="$2"
      shift 2
      ;;
    --restore)
      [ $# -ge 2 ] || die "--restore 需要参数"
      RESTORE_ZIP="$2"
      shift 2
      ;;
    --site-code)
      [ $# -ge 2 ] || die "--site-code 需要参数"
      SITE_CODE="$2"
      shift 2
      ;;
    --rebuild)
      REBUILD=1
      shift
      ;;
    --skip-build)
      SKIP_BUILD=1
      shift
      ;;
    --no-backup)
      DO_BACKUP=0
      shift
      ;;
    --no-rollback)
      AUTO_ROLLBACK=0
      shift
      ;;
    --rollback)
      DO_ROLLBACK=1
      shift
      ;;
    --status)
      SHOW_STATUS=1
      shift
      ;;
    --regenerate-compose)
      REGENERATE_COMPOSE=1
      shift
      ;;
    --https)
      SECURE_COOKIE=true
      shift
      ;;
    --no-discovery)
      ENABLE_DISCOVERY=0
      shift
      ;;
    --keep-source)
      KEEP_SOURCE=1
      shift
      ;;
    --keep-build-cache)
      KEEP_BUILD_CACHE=1
      shift
      ;;
    --keep-buildx)
      KEEP_BUILDX=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "未知参数：$1（用 --help 查看用法）"
      ;;
  esac
done

# ---------- 基本检查 ----------
[ "$(id -u)" -eq 0 ] || die "需要 root 权限，请用：sudo bash $0 ..."

case "$HOST_PORT" in
  ''|*[!0-9]*) die "端口必须是数字：$HOST_PORT" ;;
esac
[ "$HOST_PORT" -ge 1 ] && [ "$HOST_PORT" -le 65535 ] || die "端口超出范围：$HOST_PORT"

case "$SITE_CODE" in
  ''|*[!A-Za-z0-9_.-]*) die "站点标识只能用字母、数字、下划线、点和横线：$SITE_CODE" ;;
esac

if ! command -v docker >/dev/null 2>&1; then
  for candidate in /usr/local/bin/docker /usr/bin/docker /var/packages/ContainerManager/target/usr/bin/docker; do
    if [ -x "$candidate" ]; then
      PATH="$(dirname "$candidate"):$PATH"
      export PATH
      break
    fi
  done
fi
command -v docker >/dev/null 2>&1 || die "没有找到 docker。群晖请先在套件中心安装 Container Manager。"

if docker compose version >/dev/null 2>&1; then
  COMPOSE=(docker compose)
elif command -v docker-compose >/dev/null 2>&1 && docker-compose version >/dev/null 2>&1; then
  COMPOSE=(docker-compose)
else
  die "没有找到 docker compose / docker-compose。请升级 Container Manager（或安装 docker compose 插件）。"
fi

# ---------- 部署目录 ----------
if [ ! -d "$DEPLOY_DIR" ] && [ "$SHOW_STATUS" = "1" ]; then
  echo "部署目录不存在（尚未部署）：$DEPLOY_DIR"
  exit 0
fi
info "部署目录：$DEPLOY_DIR"
mkdir -p "$DEPLOY_DIR/hub-data" "$DEPLOY_DIR/backups" || die "无法创建部署目录：$DEPLOY_DIR"
DEPLOY_DIR=$(cd "$DEPLOY_DIR" && pwd)
CONF_FILE="$DEPLOY_DIR/testsystem-hub.conf"
COMPOSE_FILE="$DEPLOY_DIR/docker-compose.yml"
MARKER_FILE="$DEPLOY_DIR/last-upgrade.env"
PID_FILE="$DEPLOY_DIR/hub-data/testsystem-hub.pid"

cleanup() {
  local rc=$?
  trap - EXIT
  if [ "$BUILT" = "1" ] && [ "$KEEP_BUILD_CACHE" != "1" ] && [ "$rc" = "0" ]; then
    info "清理构建缓存与构建期基础镜像（$BASE_IMAGES；要保留加 --keep-build-cache）"
    docker builder prune -a -f >/dev/null 2>&1 || true
    if [ -n "$BASE_IMAGES" ]; then
      # 基础镜像的层仍被 testsystem 镜像引用，这里只是去掉标签；下次构建重新拉取
      docker image rm $BASE_IMAGES >/dev/null 2>&1 || true
    fi
  fi
  if [ "$INSTALLED_BUILDX" = "1" ] && [ "$KEEP_BUILDX" != "1" ]; then
    rm -f "$BUILDX_PLUGIN_DIR/docker-buildx" || true
    if [ "$BUILDX_HAD_STATE" != "1" ]; then
      rm -rf "${HOME:-/root}/.docker/buildx" || true
    fi
    info "已移除临时安装的 buildx 插件"
  fi
  if [ -n "$TEMP_SRC_DIR" ] && [ "$KEEP_SOURCE" != "1" ]; then
    rm -rf "$TEMP_SRC_DIR" || true
    info "已删除临时解压的源码"
  fi
  exit "$rc"
}
trap cleanup EXIT

# ---------- 小工具 ----------
compose() {
  "${COMPOSE[@]}" -f "$COMPOSE_FILE" "$@"
}

container_id() {
  compose ps -q hub 2>/dev/null | head -n1 || true
}

# docker inspect --format <fmt> <容器 ID>（容器 ID 为空时输出空）
container_field() {
  local fmt="$1" cid="$2"
  [ -n "$cid" ] || { echo ""; return 0; }
  docker inspect --format "$fmt" "$cid" 2>/dev/null || true
}

image_exists() {
  docker image inspect "${1:-$IMAGE}" >/dev/null 2>&1
}

image_id() {
  docker image inspect --format '{{.Id}}' "${1:-$IMAGE}" 2>/dev/null || true
}

image_label() {
  docker image inspect --format '{{json .Config.Labels}}' "$1" 2>/dev/null \
    | sed -n "s/.*\"$2\":\"\([^\"]*\)\".*/\1/p" | head -n1
}

# docker-compose.yml 里的镜像名（文件或 image 行不存在时为空；去掉可能有的引号）
compose_image() {
  [ -f "$COMPOSE_FILE" ] || { echo ""; return 0; }
  sed -n 's/^[[:space:]]*image:[[:space:]]*//p' "$COMPOSE_FILE" | head -n1 | sed -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//"
}

health_body() {
  curl -fsS --max-time 5 "http://127.0.0.1:$HOST_PORT/api/health" 2>/dev/null || true
}

health_version() {
  health_body | sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' | head -n1
}

# 等容器健康检查通过（最长 90 秒）；通过返回 0
wait_healthy() {
  local cid status="unknown" waited=0
  while [ "$waited" -lt 90 ]; do
    cid=$(container_id)
    if [ -n "$cid" ]; then
      status=$(container_field '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' "$cid")
    fi
    case "$status" in
      healthy) return 0 ;;
      unhealthy) break ;;
    esac
    sleep 2
    waited=$((waited + 2))
  done
  return 1
}

marker_value() {
  [ -f "$MARKER_FILE" ] || { echo ""; return 0; }
  sed -n "s/^$1=//p" "$MARKER_FILE" | head -n1
}

mark_line() {
  # 在升级记录里设置一个字段：去掉同名的旧行，再追加一行（值原样写入，不当表达式解析）
  local key="$1" value="$2" tmp
  [ -f "$MARKER_FILE" ] || return 0
  tmp=$(mktemp) || return 0
  grep -v "^$key=" "$MARKER_FILE" >"$tmp" || true
  cat "$tmp" >"$MARKER_FILE"
  rm -f "$tmp"
  printf '%s=%s\n' "$key" "$value" >>"$MARKER_FILE"
}

# ---------- 只看状态 ----------
show_status() {
  local cid ref
  echo "部署目录：$DEPLOY_DIR"
  if [ -f "$COMPOSE_FILE" ]; then
    ref=$(compose_image)
    echo "compose 镜像：${ref:-（没有 image 行）}"
  else
    echo "docker-compose.yml：不存在（尚未部署）"
  fi
  cid=$(container_id)
  if [ -n "$cid" ]; then
    echo "容器：$(echo "$cid" | cut -c1-12)  状态 $(container_field '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}' "$cid" | awk '{$1=$1};1')  镜像 $(container_field '{{.Image}}' "$cid" | cut -c8-19)"
  else
    echo "容器：无"
  fi
  echo "健康接口：http://127.0.0.1:$HOST_PORT/api/health → $(health_body)"
  if [ -f "$MARKER_FILE" ]; then
    echo "最近一次升级："
    sed 's/^/  /' "$MARKER_FILE"
  else
    echo "最近一次升级：无记录"
  fi
  echo "本机的 testsystem 镜像："
  docker images --format '{{.Repository}}:{{.Tag}}  {{.ID}}  {{.CreatedSince}}  {{.Size}}' 2>/dev/null | grep -E '^testsystem' | sed 's/^/  /' || echo "  （无）"
  echo "hub-data/backups/ 里最近的备份："
  ls -1t "$DEPLOY_DIR/hub-data/backups"/testsystem-*.zip 2>/dev/null | head -n5 | sed 's/^/  /' || true
}

# ---------- compose：镜像标签 ----------
# 把现有 docker-compose.yml 的 image 行改成 $1（只动这一行，先留一份备份）；没有 image 行就不改
set_compose_image() {
  local want="$1" current n
  current=$(compose_image)
  if [ "$current" = "$want" ]; then
    info "docker-compose.yml 的镜像已是 $want"
    return 0
  fi
  n=$(grep -c -E '^[[:space:]]*image:' "$COMPOSE_FILE" || true)
  [ "$n" = "1" ] || die "docker-compose.yml 里有 $n 行 image:（期望 1 行），不敢自动修改。请手工把镜像改成 $want，或加 --regenerate-compose 按本脚本的模板重新生成"
  COMPOSE_BACKUP="$COMPOSE_FILE.bak.$(date +%Y%m%d-%H%M%S)"
  cp -p "$COMPOSE_FILE" "$COMPOSE_BACKUP"
  sed -i -E "s|^([[:space:]]*image:)[[:space:]]*.*$|\1 $want|" "$COMPOSE_FILE"
  info "docker-compose.yml 镜像：$current → $want（旧文件备份为 $(basename "$COMPOSE_BACKUP")）"
}

# 按本脚本的模板生成 docker-compose.yml（内容没变就不动；变了先备份旧文件）
write_compose() {
  local tmp
  tmp=$(mktemp) || die "mktemp 失败"
  {
    cat <<EOF
# 由 deploy-nas.sh 生成；部署目录：$DEPLOY_DIR
services:
  hub:
    image: $IMAGE
    command: ["--hub"]
    init: true
    user: "10001:10001"
    ports:
      - "$HOST_PORT:8100"
EOF
    if [ "$ENABLE_DISCOVERY" = "1" ]; then
      echo "      - \"$HOST_PORT:8100/udp\""
    fi
    cat <<EOF
    environment:
      TZ: Asia/Shanghai
      TESTSYSTEM_HOST: 0.0.0.0
      TESTSYSTEM_PORT: "8100"
      TESTSYSTEM_DATA_DIR: /data
      TESTSYSTEM_LOGIN_HINTS: "false"
      TESTSYSTEM_CONFIG: /etc/testsystem/testsystem-hub.conf
    volumes:
      - "$DEPLOY_DIR/hub-data:/data"
      - "$CONF_FILE:/etc/testsystem/testsystem-hub.conf:ro"
    restart: unless-stopped
    stop_grace_period: 30s
EOF
  } >"$tmp"
  if [ -f "$COMPOSE_FILE" ]; then
    if cmp -s "$tmp" "$COMPOSE_FILE"; then
      rm -f "$tmp"
      return 0
    fi
    COMPOSE_BACKUP="$COMPOSE_FILE.bak.$(date +%Y%m%d-%H%M%S)"
    cp -p "$COMPOSE_FILE" "$COMPOSE_BACKUP"
    echo "已备份旧的 docker-compose.yml → $COMPOSE_BACKUP"
  fi
  cat "$tmp" >"$COMPOSE_FILE"
  rm -f "$tmp"
}

# ---------- 回滚 ----------
# 回滚核心：$1 = 旧镜像，$2 = 升级前备份文件名（空 = 只换镜像，不还原数据）
rollback_to() {
  local prev="$1" backup="${2:-}" cid
  [ -n "$(image_id "$prev")" ] || die "升级前的镜像 $prev 已不在本机（被删了），无法回滚到它"
  info "回滚：镜像换成 $prev${backup:+，数据用升级前备份 $backup 还原}"
  cid=$(container_id)
  if [ -n "$cid" ]; then
    compose stop hub || true
  fi
  rm -f "$PID_FILE"
  set_compose_image "$prev"
  if [ -n "$backup" ]; then
    [ -f "$DEPLOY_DIR/hub-data/backups/$backup" ] || die "升级前备份不在了：$DEPLOY_DIR/hub-data/backups/$backup（可以只换镜像不还原数据：手工执行 docker compose up -d）"
    compose run --rm -T hub --hub --restore "/data/backups/$backup" ||
      die "用备份恢复失败：确认 zip 是 Hub 控制台导出的备份，且没有别的容器在用这个数据目录"
    chown -R 10001:10001 "$DEPLOY_DIR/hub-data" || true
  fi
  compose up -d || die "docker compose up 失败"
  wait_healthy || { compose logs --tail=50 hub || true; die "回滚后服务仍未就绪，请检查上面的日志"; }
}

do_rollback() {
  [ -f "$COMPOSE_FILE" ] || die "没有 $COMPOSE_FILE，无从回滚"
  [ -f "$MARKER_FILE" ] || die "没有升级记录（$MARKER_FILE），只能手工回滚：把 docker-compose.yml 的 image 改回旧镜像；新版本启动过的话数据库已迁移，还要先用 hub-data/backups 里的升级前备份执行 docker compose run --rm -T hub --hub --restore /data/backups/<文件名>"
  local prev backup
  prev=$(marker_value from_image)
  backup=$(marker_value backup)
  [ -n "$prev" ] || die "升级记录里没有 from_image，只能手工回滚"
  rollback_to "$prev" "$backup"
  mark_line rolled_back "$(date '+%Y-%m-%d %H:%M:%S')"
  mark_line rolled_back_to "$prev"
  info "已回滚到 $prev"
  health_body
  exit 0
}

# ---------- 升级前备份 ----------
# 用正在运行的容器（$1 非空）或以镜像 $2 起一次性容器，调程序自带的 BackupManager 做一份控制台同款备份
# （hub.db 在线备份 + 固件仓 / 报告等数据目录 + 清单），落在 hub-data/backups/，可用 --restore / 回滚还原
BACKUP_SNIPPET='import os, sqlite3
from pathlib import Path
from testsystem.backup import BackupManager


class _Source:
    path = Path(os.environ.get("TESTSYSTEM_DATA_DIR", "/data")) / "hub.db"

    def backup_to(self, target):
        target = Path(target)
        target.parent.mkdir(parents=True, exist_ok=True)
        source = sqlite3.connect(self.path)
        try:
            destination = sqlite3.connect(target)
            try:
                source.backup(destination)
            finally:
                destination.close()
        finally:
            source.close()
        return target.stat().st_size


print("BACKUP_ZIP=" + BackupManager(_Source(), db_file_name="hub.db").create(kind="pre-update")["path"])'

create_backup() {
  local cid="$1" image="$2" out
  info "升级前备份（控制台同款 zip，落在 hub-data/backups/）…"
  if [ -n "$cid" ]; then
    out=$(docker exec -i -e TESTSYSTEM_DATA_DIR=/data "$cid" python - <<<"$BACKUP_SNIPPET" 2>&1) || { echo "$out"; die "备份失败，没有做任何改动"; }
  else
    out=$(docker run --rm -i --user 10001:10001 -e TESTSYSTEM_DATA_DIR=/data -v "$DEPLOY_DIR/hub-data:/data" --entrypoint python "$image" - <<<"$BACKUP_SNIPPET" 2>&1) || { echo "$out"; die "备份失败，没有做任何改动"; }
  fi
  BACKUP_NAME=$(printf '%s\n' "$out" | sed -n 's/^BACKUP_ZIP=//p' | tail -n1 | xargs basename 2>/dev/null || true)
  case "$BACKUP_NAME" in
    testsystem-*.zip) ;;
    *)
      echo "$out"
      die "备份输出无法识别，没有做任何改动"
      ;;
  esac
  info "备份完成：hub-data/backups/$BACKUP_NAME"
}

# ---------- buildx：Dockerfile 用了 RUN --mount=type=cache，群晖 Docker 24 自带的构建器不带 buildx 插件 ----------
ensure_buildx() {
  if docker buildx version >/dev/null 2>&1; then
    return 0
  fi
  local arch url
  case "$(uname -m)" in
    x86_64|amd64) arch=linux-amd64 ;;
    aarch64|arm64) arch=linux-arm64 ;;
    *) die "不支持的 CPU 架构 $(uname -m)：请手工安装 docker buildx 插件后重试，或改用 --image-tar 导入镜像" ;;
  esac
  if [ -e "${HOME:-/root}/.docker/buildx" ]; then BUILDX_HAD_STATE=1; fi
  url="https://github.com/docker/buildx/releases/download/v${BUILDX_VERSION}/buildx-v${BUILDX_VERSION}.${arch}"
  info "本机没有 buildx 插件，临时安装 v$BUILDX_VERSION 到 $BUILDX_PLUGIN_DIR（结束后删除，要保留加 --keep-buildx）"
  mkdir -p "$BUILDX_PLUGIN_DIR" || die "无法创建插件目录：$BUILDX_PLUGIN_DIR"
  curl -fsSL --connect-timeout 20 --retry 2 --retry-delay 3 -o "$BUILDX_PLUGIN_DIR/docker-buildx" "$url" ||
    die "下载 buildx 失败：$url
NAS 访问不了 GitHub 时：在别的机器下载后放到 $BUILDX_PLUGIN_DIR/docker-buildx 并 chmod +x 再重跑，或改用 --image-tar 导入镜像。"
  chmod +x "$BUILDX_PLUGIN_DIR/docker-buildx"
  docker buildx version >/dev/null 2>&1 || die "buildx 安装后仍不可用：$BUILDX_PLUGIN_DIR/docker-buildx"
  INSTALLED_BUILDX=1
}

# ---------- 镜像 ----------
read_version() {
  local root="$1"
  if [ -n "$root" ] && [ -f "$root/pyproject.toml" ]; then
    awk -F'"' '/^version[[:space:]]*=/{print $2; exit}' "$root/pyproject.toml"
  fi
}

# 1) 源码：--source-tar 解压到临时目录；--source 用现成目录；否则按脚本位置推断
if [ -n "$SOURCE_TAR" ]; then
  [ -f "$SOURCE_TAR" ] || die "源码包不存在：$SOURCE_TAR"
  SRC_HASH=$(sha256sum "$SOURCE_TAR" | awk '{print $1}')
  TEMP_SRC_DIR=$(mktemp -d "$WORK_ROOT/testsystem-src.XXXXXX") || die "无法在 $WORK_ROOT 建临时目录（可用 WORK_ROOT 换一个）"
  info "解压源码包：$SOURCE_TAR → $TEMP_SRC_DIR"
  case "$SOURCE_TAR" in
    *.gz|*.tgz) tar -xzf "$SOURCE_TAR" -C "$TEMP_SRC_DIR" ;;
    *) tar -xf "$SOURCE_TAR" -C "$TEMP_SRC_DIR" ;;
  esac
  [ -f "$TEMP_SRC_DIR/pyproject.toml" ] || die "源码包根目录没有 pyproject.toml（publish-nas.sh 打的包根目录直接含 pyproject.toml、uv.lock、README.md、src/、packaging/）"
  REPO_ROOT="$TEMP_SRC_DIR"
elif [ -n "$SOURCE_DIR" ]; then
  REPO_ROOT=$(cd "$SOURCE_DIR" 2>/dev/null && pwd) || die "源码目录不存在：$SOURCE_DIR"
else
  REPO_ROOT=$(cd "$SCRIPT_DIR/../.." 2>/dev/null && pwd || true)
  # 脚本单独拷到 NAS 上运行时的默认约定：源码放在 <部署目录>/src
  if { [ -z "$REPO_ROOT" ] || [ ! -f "$REPO_ROOT/pyproject.toml" ]; } && [ -f "$DEPLOY_DIR/src/pyproject.toml" ]; then
    REPO_ROOT="$DEPLOY_DIR/src"
  fi
fi

# 2) 版本与镜像名
if [ -z "$VERSION" ]; then
  VERSION=$(read_version "$REPO_ROOT" || true)
  [ -n "$VERSION" ] || VERSION="latest"
fi
if [ -z "$IMAGE" ]; then
  IMAGE="testsystem:$VERSION"
fi

# 3) 只看状态 / 回滚：到此为止，不需要源码和镜像
if [ "$SHOW_STATUS" = "1" ]; then
  show_status
  exit 0
fi
if [ "$DO_ROLLBACK" = "1" ]; then
  do_rollback
fi

# 4) 镜像：导入 tar / 用已有的 / 构建
build_image() {
  local need_build=0 old_hash python_image uv_version
  if image_exists && [ "$REBUILD" != "1" ]; then
    if [ -n "$SRC_HASH" ]; then
      # 源码包带哈希：镜像上记录的哈希相同就是同一份源码，不用重建
      old_hash=$(image_label "$IMAGE" "testsystem.source_sha256")
      if [ "$old_hash" = "$SRC_HASH" ]; then
        info "镜像已存在且源码没有变化，跳过构建：$IMAGE"
      else
        info "镜像 $IMAGE 已存在，但源码有变化，重新构建"
        need_build=1
      fi
    else
      info "镜像已存在，跳过构建：$IMAGE（要重新构建加 --rebuild）"
    fi
  else
    need_build=1
  fi
  [ "$need_build" = "1" ] || return 0
  [ -n "$REPO_ROOT" ] && [ -f "$REPO_ROOT/pyproject.toml" ] ||
    die "找不到源码仓库（${REPO_ROOT:-未推断出}）。请用 --source 指定仓库目录、--source-tar 给源码包，或用 --image-tar 导入已构建的镜像。"
  [ -f "$REPO_ROOT/packaging/docker/Dockerfile" ] || die "源码目录缺少 packaging/docker/Dockerfile：$REPO_ROOT"
  [ -f "$REPO_ROOT/src/testsystem/static/index.html" ] && [ -f "$REPO_ROOT/src/testsystem/static/hub.html" ] ||
    die "缺少前端构建产物 src/testsystem/static/index.html 或 hub.html，请先在源码目录构建前端（开发机：npm run build）。"
  if image_exists; then
    # 同一个标签要被覆盖：先把现有镜像另存一个标签，升级失败时还能回到它
    PREBUILD_TAG="${IMAGE}-prev-$(date +%Y%m%d-%H%M%S)"
    docker tag "$IMAGE" "$PREBUILD_TAG"
    info "镜像 $IMAGE 已存在，旧的一份另存为 $PREBUILD_TAG（回滚用）"
  fi
  python_image=$(awk -F= '/^ARG PYTHON_IMAGE=/{print $2; exit}' "$REPO_ROOT/packaging/docker/Dockerfile")
  python_image=${python_image:-python:3.12-slim}
  uv_version=$(awk -F= '/^ARG UV_VERSION=/{print $2; exit}' "$REPO_ROOT/packaging/docker/Dockerfile")
  uv_version=${uv_version:-0.13.10}
  BASE_IMAGES="$python_image ghcr.io/astral-sh/uv:$uv_version"
  if grep -q -E '^#[[:space:]]*syntax=' "$REPO_ROOT/packaging/docker/Dockerfile"; then
    warn "Dockerfile 带 # syntax 指令：连不上 Docker Hub 的 NAS 会在构建前卡住（要先拉 dockerfile 前端镜像）。用 publish-nas.sh 发布会在开发机上提前拦下；能访问 Docker Hub 的机器可忽略本提示。"
  fi
  ensure_buildx
  info "构建镜像 $IMAGE（架构 $(uname -m)；首次要拉依赖，可能要十来分钟）…"
  DOCKER_BUILDKIT=1 docker build \
    --label "testsystem.version=$VERSION" \
    --label "testsystem.source_sha256=$SRC_HASH" \
    -f "$REPO_ROOT/packaging/docker/Dockerfile" -t "$IMAGE" "$REPO_ROOT" ||
    die "镜像构建失败。NAS 访问不了 Docker Hub / ghcr.io / PyPI 时，可在别的机器构建后 docker save，再用 --image-tar 导入。"
  BUILT=1
  info "构建完成：$IMAGE"
}

if [ -n "$IMAGE_TAR" ]; then
  [ -f "$IMAGE_TAR" ] || die "镜像文件不存在：$IMAGE_TAR"
  info "导入镜像：$IMAGE_TAR"
  load_out=$(docker load -i "$IMAGE_TAR") || die "docker load 失败：$IMAGE_TAR"
  printf '%s\n' "$load_out"
  if ! image_exists; then
    loaded=$(printf '%s\n' "$load_out" | sed -n 's/^Loaded image: //p' | head -n1)
    if [ "$IMAGE_SPECIFIED" = "0" ] && [ -n "$loaded" ]; then
      IMAGE="$loaded"
    fi
    image_exists || die "导入后仍找不到镜像 $IMAGE；用 docker images 查看实际标签后用 --image 指定"
  fi
elif [ "$SKIP_BUILD" = "1" ]; then
  image_exists || die "本机没有镜像 $IMAGE（--skip-build 不构建），请先构建或用 --image-tar 导入"
  info "使用本机已有镜像：$IMAGE"
else
  build_image
fi

# ---------- 现状：正在跑的容器、compose 里的镜像 ----------
PREV_IMAGE=""
BACKUP_NAME=""
IS_UPGRADE=0
cid_before=$(container_id)
state_before=$(container_field '{{.State.Status}}' "$cid_before")
old_image_id=$(container_field '{{.Image}}' "$cid_before")
compose_ref_before=$(compose_image)
new_image_id=$(image_id "$IMAGE")

# 容器在跑的镜像不是要换成的镜像 = 升级（同一版本号重打、镜像 ID 变了也算）
if [ -n "$cid_before" ] && [ -n "$old_image_id" ] && [ "$old_image_id" != "$new_image_id" ]; then
  IS_UPGRADE=1
fi

if [ "$IS_UPGRADE" = "1" ]; then
  PREV_IMAGE="$compose_ref_before"
  if [ -z "$PREV_IMAGE" ] || [ "$(image_id "$PREV_IMAGE")" != "$old_image_id" ]; then
    # compose 里的标签已不是容器正在跑的镜像（同版本号重打、或上次改了 compose 没重启）：按容器实际的镜像另存一个回滚标签
    if [ -n "$PREBUILD_TAG" ] && [ "$(image_id "$PREBUILD_TAG")" = "$old_image_id" ]; then
      PREV_IMAGE="$PREBUILD_TAG"
    else
      PREV_IMAGE="${IMAGE}-prev-$(date +%Y%m%d-%H%M%S)"
      docker tag "$old_image_id" "$PREV_IMAGE"
    fi
    info "容器正在跑的旧镜像已另存标签：$PREV_IMAGE（回滚用）"
  fi
fi

# ---------- 升级前备份（数据目录里已经有 hub.db、且这次要切换或重新启动时） ----------
if [ "$DO_BACKUP" = "1" ] && [ -f "$DEPLOY_DIR/hub-data/hub.db" ] && { [ "$IS_UPGRADE" = "1" ] || [ "$state_before" != "running" ]; }; then
  if [ "$state_before" = "running" ]; then
    create_backup "$cid_before" ""
  elif [ "$IS_UPGRADE" = "1" ] && [ -n "$(image_id "$PREV_IMAGE")" ]; then
    create_backup "" "$PREV_IMAGE"
  else
    create_backup "" "$IMAGE"
  fi
fi

if [ "$IS_UPGRADE" = "1" ]; then
  # 先记下升级记录（哪怕中途失败，也能按它手工回滚）
  {
    echo "time=$(date '+%Y-%m-%d %H:%M:%S')"
    echo "from_image=$PREV_IMAGE"
    echo "to_image=$IMAGE"
    echo "backup=${BACKUP_NAME:-}"
    echo "result=pending"
  } >"$MARKER_FILE"
  chmod 600 "$MARKER_FILE" 2>/dev/null || true
fi

# ---------- 配置文件（已有则不覆盖，迁移过来的配置会原样保留） ----------
if [ ! -f "$CONF_FILE" ]; then
  info "生成配置文件：$CONF_FILE"
  if [ "$ENABLE_DISCOVERY" = "1" ]; then
    DISCOVERY_BLOCK="discovery_port = 8100
advertise_url = \"http://$NAS_IP:$HOST_PORT\""
  else
    DISCOVERY_BLOCK="# 已关闭终端自动发现（--no-discovery）
discovery_port = 0"
  fi
  cat >"$CONF_FILE" <<EOF
# Pilot 主数据服务端（Hub）运行配置（由 deploy-nas.sh 生成）
# 容器内路径：数据目录挂载在 /data；改完执行 sudo docker compose up -d --force-recreate hub 生效
[server]
host = "0.0.0.0"
port = 8100

[paths]
data_dir = "/data"

[security]
# 经 HTTPS 反向代理访问时应为 true；配好证书后改这里并重建容器（或重跑脚本时加 --https）
secure_cookie = $SECURE_COOKIE
login_hints = false

[log]
level = "info"

[hub]
site_code = "$SITE_CODE"
utc_offset_minutes = 480
login_throttle = true
$DISCOVERY_BLOCK
EOF
  chmod 644 "$CONF_FILE"
else
  info "已存在配置文件，保持不动：$CONF_FILE"
  CONF_DATA_DIR=$(awk -F'"' '/^[[:space:]]*data_dir[[:space:]]*=/{print $2; exit}' "$CONF_FILE" || true)
  if [ -n "$CONF_DATA_DIR" ] && [ "$CONF_DATA_DIR" != "/data" ]; then
    echo "警告：配置文件里 data_dir = \"$CONF_DATA_DIR\"，容器内必须写 \"/data\"（挂载点是 /data），请改成 \"/data\"。"
  fi
  if [ "$SECURE_COOKIE" = "true" ] && ! grep -Eq '^[[:space:]]*secure_cookie[[:space:]]*=[[:space:]]*true' "$CONF_FILE"; then
    echo "提示：已指定 --https，但现有配置里 secure_cookie 不是 true；请手工改成 true 后重建容器（脚本不覆盖已有配置）。"
  fi
fi

# ---------- docker-compose.yml：已有的只改镜像标签，没有（或 --regenerate-compose）才按模板生成 ----------
if [ -f "$COMPOSE_FILE" ] && [ "$REGENERATE_COMPOSE" != "1" ]; then
  set_compose_image "$IMAGE"
else
  write_compose
fi

# ---------- 数据目录属主（升级时容器一直在跑，属主已经是对的，不用再递归改一遍） ----------
if [ "$state_before" != "running" ]; then
  info "修正数据目录属主（10001:10001）…"
  chown -R 10001:10001 "$DEPLOY_DIR/hub-data" || die "chown 失败：$DEPLOY_DIR/hub-data（若共享文件夹 ACL 限制，见 docs/HUB_MIGRATE_WIN_TO_NAS.md 3.4 命名卷方案）"
  chmod -R u+rwX "$DEPLOY_DIR/hub-data" || true
fi

# ---------- 可选：用备份 zip 恢复 ----------
if [ -n "$RESTORE_ZIP" ]; then
  [ -f "$RESTORE_ZIP" ] || die "备份文件不存在：$RESTORE_ZIP"
  RESTORE_NAME=$(basename "$RESTORE_ZIP")
  RESTORE_ABS="$(cd "$(dirname "$RESTORE_ZIP")" && pwd)/$RESTORE_NAME"
  if [ "$RESTORE_ABS" != "$DEPLOY_DIR/backups/$RESTORE_NAME" ]; then
    cp -f "$RESTORE_ZIP" "$DEPLOY_DIR/backups/$RESTORE_NAME" || die "复制备份到 backups/ 失败"
  fi
  chmod 644 "$DEPLOY_DIR/backups/$RESTORE_NAME"
  info "恢复前先停止现有 Hub 容器…"
  compose stop hub >/dev/null 2>&1 || true
  rm -f "$PID_FILE"
  info "用备份恢复数据：$RESTORE_NAME"
  compose run --rm -T -v "$DEPLOY_DIR/backups:/backup:ro" hub --hub --restore "/backup/$RESTORE_NAME" ||
    die "恢复失败：确认 zip 是 Hub 控制台导出的备份（不是终端备份），且数据目录没有被占用"
  chown -R 10001:10001 "$DEPLOY_DIR/hub-data" || true
else
  if [ "$state_before" != "running" ] && [ -f "$PID_FILE" ]; then
    rm -f "$PID_FILE"
    echo "已清理残留的 testsystem-hub.pid（上次异常退出留下）"
  fi
fi

# ---------- 自检（用新镜像对现网数据目录做一遍 --hub --check；它不会动数据库） ----------
info "执行自检（--hub --check，镜像 $IMAGE）…"
if ! compose run --rm -T hub --hub --check; then
  if [ -n "$COMPOSE_BACKUP" ]; then
    cp -p "$COMPOSE_BACKUP" "$COMPOSE_FILE"
    info "自检未通过：已把 docker-compose.yml 恢复成改动前的内容（镜像 ${compose_ref_before:-无}）；正在运行的旧版本没有受影响"
  else
    info "自检未通过，尚未启动服务"
  fi
  die "按上面的提示修正后重跑，或查看 $DEPLOY_DIR/hub-data/logs/testsystem.log"
fi

# ---------- 启动 / 切换并等健康检查 ----------
info "启动 Hub 容器…"
if [ "$IS_UPGRADE" = "1" ] && [ "$compose_ref_before" = "$IMAGE" ]; then
  # 同版本号重打：compose 看不出标签变了，强制重建容器
  compose up -d --force-recreate hub || die "docker compose up 失败"
else
  compose up -d || die "docker compose up 失败"
fi

if ! wait_healthy; then
  echo "健康检查未通过。最近日志："
  compose logs --tail=50 hub || true
  if [ "$IS_UPGRADE" = "1" ] && [ "$AUTO_ROLLBACK" = "1" ]; then
    info "新版本 $IMAGE 没有通过健康检查，自动回滚到 $PREV_IMAGE…"
    rollback_to "$PREV_IMAGE" "$BACKUP_NAME"
    mark_line result rolled-back
    mark_line rolled_back "$(date '+%Y-%m-%d %H:%M:%S')"
    rolled_back_note="，数据已用升级前备份 $BACKUP_NAME 还原"
    [ -n "$BACKUP_NAME" ] || rolled_back_note=""
    die "升级失败，已回滚到 $PREV_IMAGE${rolled_back_note}。用上面打印的日志排查；修好后再跑一次升级。"
  fi
  die "服务未就绪，请检查上面的日志"
fi

running_version=$(health_version)
if [ "$IS_UPGRADE" = "1" ]; then
  mark_line result ok
  info "升级完成：$PREV_IMAGE → $IMAGE（升级前备份：hub-data/backups/${BACKUP_NAME:-无}；旧镜像 $PREV_IMAGE 保留着供回滚，确认没问题后可 docker image rm）"
elif [ -n "$cid_before" ] && [ "$state_before" = "running" ]; then
  info "镜像没有变化，容器照常运行（没有重启，登录会话不受影响）"
fi
health_json=$(health_body)
if [ -n "$health_json" ]; then
  echo "接口自检：$health_json"
fi
if [ -n "$running_version" ] && [ "$VERSION" != "latest" ] && [ "$running_version" != "$VERSION" ]; then
  echo "提示：接口上报的版本是 $running_version，镜像标签是 $VERSION（源码 pyproject.toml / version.py 与标签不一致时会出现）。"
fi

if command -v curl >/dev/null 2>&1 && [ -z "$(health_body)" ]; then
  echo "提示：本机 curl 没取到 /api/health（容器已 healthy），可从局域网其它电脑打开 http://$NAS_IP:$HOST_PORT 确认。"
fi

discovery_hint=""
if [ "$ENABLE_DISCOVERY" = "1" ]; then
  discovery_hint="、UDP $HOST_PORT（终端自动发现用）"
fi

cat <<EOF

========================================
 Hub 部署完成
========================================
 控制台地址 : http://$NAS_IP:$HOST_PORT
 数据目录   : $DEPLOY_DIR/hub-data （容器内 /data）
 配置文件   : $CONF_FILE
 镜像       : $IMAGE
 回滚       : sudo bash deploy-nas.sh --dir $DEPLOY_DIR --rollback
              （开发机上：bash packaging/docker/publish-nas.sh --rollback）

 下一步：
 1. 首次部署：浏览器打开控制台，默认账号 admin / admin123，登录后立即修改密码。
 2. 群晖防火墙（控制面板 → 安全性 → 防火墙）放行局域网 TCP $HOST_PORT$discovery_hint。
 3. Windows 终端「数据同步」页：主服务端地址填 http://$NAS_IP:$HOST_PORT → 保存 → 测试连接。
 4. 公网访问：群晖 控制面板 → 登录门户 → 高级 → 反向代理 新增：
      来源 HTTPS 443（你的域名）→ 目标 HTTP 127.0.0.1:$HOST_PORT
    配好证书后把 $CONF_FILE 里 secure_cookie 改成 true 并重建容器：
      cd $DEPLOY_DIR && sudo ${COMPOSE[*]} up -d --force-recreate hub
    路由器只对外开 443，不要把 8100 / UDP 8100 映射到公网。
EOF
