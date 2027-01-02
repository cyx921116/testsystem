#!/usr/bin/env bash
# Pilot 生产测试系统 —— 主数据服务端（Hub）NAS 一键发布脚本（在开发机上执行）
#
# 一条命令完成：构建前端 -> 把当前工作区（含未提交的改动）打成源码包 -> 上传到 NAS -> 在 NAS 上构建镜像 ->
# 升级前备份 -> 切换 / 首次部署 -> 等健康检查；生产、调试两套环境可以一起发。看状态、回滚也是它。
# NAS 侧的活由 packaging/docker/deploy-nas.sh 干（会一并上传，NAS 上不用事先放任何东西；结束后不留源码和构建缓存）。
#
# 用法（在仓库任意位置执行都行；Windows 用 Git Bash，或在 cmd / PowerShell 里运行 packaging\docker\publish-nas.bat）：
#   bash packaging/docker/publish-nas.sh                  # 生产环境：构建前端 + 源码包，NAS 上构建并升级
#   bash packaging/docker/publish-nas.sh --target all     # 生产 + 调试两套都发
#   bash packaging/docker/publish-nas.sh --target debug   # 只发调试环境（8101）
#   bash packaging/docker/publish-nas.sh --status         # 只看 NAS 上两套环境的现状
#   bash packaging/docker/publish-nas.sh --dry-run        # 只打印计划和 NAS 现状，不改任何东西
#   bash packaging/docker/publish-nas.sh --rollback       # 生产环境回滚到上一次升级前（--target all 两套都回滚）
#   bash packaging/docker/publish-nas.sh --image-tar dist/testsystem-0.18.1-amd64.tar   # 用别处 docker save 的镜像，不在 NAS 上构建
#
# 选项：
#   --target prod|debug|all   发到哪套环境（默认 prod；--status 固定看两套）
#   --nas user@host           NAS 的 SSH 地址（默认 root@192.168.0.164；也可用环境变量 NAS_SSH）
#   --prod-dir DIR            生产部署目录（默认 /volume1/docker/testsystem）
#   --debug-dir DIR           调试部署目录（默认 /volume1/docker/testsystem-debug）
#   --prod-port PORT          生产宿主机端口（默认 8100）
#   --debug-port PORT         调试宿主机端口（默认 8101）
#   --no-frontend             不重新构建前端（源码包里带的是现有的 src/testsystem/static）
#   --allow-stale-frontend    前端产物比源码旧也继续（默认拒绝：Dockerfile 不会替你构建前端）
#   --image-tar FILE          上传别处 docker save 的镜像 tar 并导入，不在 NAS 上构建
#   --skip-build              不构建，直接用 NAS 上已有的镜像
#   --rebuild                 源码没变也重新构建
#   --no-backup               切换前不做数据备份（不建议）
#   --no-rollback             新版本起不来时不自动回滚（不建议）
#   --keep-source             在 NAS 上保留解压出来的源码（默认删除）
#   --keep-build-cache        在 NAS 上保留构建缓存和构建期基础镜像（默认清理）
#   --nas-args "…"            追加给 deploy-nas.sh 的其它参数（如 "--regenerate-compose"）
#   -y, --yes                 不询问确认
#   --dry-run                 只打印计划和 NAS 现状，不上传、不执行
#   --status                  只查看 NAS 上两套环境的现状
#   --rollback                回滚到上一次升级前的镜像和数据
#   -h, --help                显示帮助
#
# 前提：开发机有 bash、tar、ssh、scp（Git for Windows 自带）和 Node.js / npm（构建前端）；
#       能用 SSH 密钥或密码登录 NAS（群晖禁了 SFTP 时 scp 会自动改走 ssh 流式上传）；NAS 上已装 Docker / Container Manager。
set -euo pipefail

SCRIPT_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO_ROOT=$(cd "$SCRIPT_DIR/../.." && pwd)
NAS_SCRIPT="$SCRIPT_DIR/deploy-nas.sh"

NAS_SSH="${NAS_SSH:-root@192.168.0.164}"
PROD_DIR="${PROD_DIR:-/volume1/docker/testsystem}"
DEBUG_DIR="${DEBUG_DIR:-/volume1/docker/testsystem-debug}"
PROD_PORT="${PROD_PORT:-8100}"
DEBUG_PORT="${DEBUG_PORT:-8101}"
# scp 的附加参数：默认 -O（群晖禁了 SFTP 子系统，要走传统 scp 协议）；本机 scp 不认 -O 时脚本会自动改走 ssh 流式上传
SCP_OPTS="${SCP_OPTS:--O}"
WORK_ROOT="${WORK_ROOT:-${TMPDIR:-/tmp}}"

TARGET="prod"
BUILD_FRONTEND=1
ALLOW_STALE=0
IMAGE_TAR=""
SKIP_BUILD=0
REBUILD=0
NO_BACKUP=0
NO_ROLLBACK=0
KEEP_SOURCE=0
KEEP_BUILD_CACHE=0
NAS_ARGS=""
ASSUME_YES=0
DRY_RUN=0
SHOW_STATUS=0
DO_ROLLBACK=0
VERSION=""
MODE="source"
TMP_DIR=""
REMOTE_DIR="/tmp/testsystem-deploy-$(date +%Y%m%d-%H%M%S)"
REMOTE_STATE=""
SSH_OPTS=(-o ConnectTimeout=15)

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

need_cmd() {
  if ! command -v "$1" >/dev/null 2>&1; then
    die "缺少命令 $1。$2"
  fi
}

read_version() {
  awk -F'"' '/^version[[:space:]]*=/{print $2; exit}' "$REPO_ROOT/pyproject.toml"
}

confirm() {
  if [ "$ASSUME_YES" = "1" ]; then
    return 0
  fi
  local reply=""
  printf '%s [y/N]: ' "$1"
  if [ -t 0 ]; then
    read -r reply || reply=""
  else
    read -r reply </dev/tty || reply=""
  fi
  case "$reply" in
    y|Y|yes|YES) return 0 ;;
  esac
  info "已取消，没有改动任何东西"
  exit 1
}

while [ $# -gt 0 ]; do
  case "$1" in
    --target)
      [ $# -ge 2 ] || die "--target 需要参数"
      TARGET="$2"
      shift 2
      ;;
    --nas)
      [ $# -ge 2 ] || die "--nas 需要参数"
      NAS_SSH="$2"
      shift 2
      ;;
    --prod-dir)
      [ $# -ge 2 ] || die "--prod-dir 需要参数"
      PROD_DIR="$2"
      shift 2
      ;;
    --debug-dir)
      [ $# -ge 2 ] || die "--debug-dir 需要参数"
      DEBUG_DIR="$2"
      shift 2
      ;;
    --prod-port)
      [ $# -ge 2 ] || die "--prod-port 需要参数"
      PROD_PORT="$2"
      shift 2
      ;;
    --debug-port)
      [ $# -ge 2 ] || die "--debug-port 需要参数"
      DEBUG_PORT="$2"
      shift 2
      ;;
    --no-frontend)
      BUILD_FRONTEND=0
      shift
      ;;
    --allow-stale-frontend)
      ALLOW_STALE=1
      shift
      ;;
    --image-tar)
      [ $# -ge 2 ] || die "--image-tar 需要参数"
      IMAGE_TAR="$2"
      shift 2
      ;;
    --skip-build)
      SKIP_BUILD=1
      shift
      ;;
    --rebuild)
      REBUILD=1
      shift
      ;;
    --no-backup)
      NO_BACKUP=1
      shift
      ;;
    --no-rollback)
      NO_ROLLBACK=1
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
    --nas-args)
      [ $# -ge 2 ] || die "--nas-args 需要参数"
      NAS_ARGS="$2"
      shift 2
      ;;
    -y|--yes)
      ASSUME_YES=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --status)
      SHOW_STATUS=1
      shift
      ;;
    --rollback)
      DO_ROLLBACK=1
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

case "$TARGET" in
  prod|debug|all) ;;
  *) die "--target 只能是 prod、debug 或 all" ;;
esac
for port in "$PROD_PORT" "$DEBUG_PORT"; do
  case "$port" in
    ''|*[!0-9]*) die "端口必须是数字：$port" ;;
  esac
done

# 本次要处理的环境：name|部署目录|端口（--status 固定看两套）
targets=()
add_targets() {
  if [ "$1" != "debug" ]; then targets+=("prod|$PROD_DIR|$PROD_PORT"); fi
  if [ "$1" != "prod" ]; then targets+=("debug|$DEBUG_DIR|$DEBUG_PORT"); fi
}
add_targets "$TARGET"
if [ "$SHOW_STATUS" = "1" ]; then
  targets=()
  add_targets all
fi

cleanup() {
  local rc=$?
  trap - EXIT
  if [ -n "$TMP_DIR" ]; then
    if [ "$KEEP_SOURCE" = "1" ]; then
      echo "本机的源码包保留在：$TMP_DIR"
    else
      rm -rf "$TMP_DIR" || true
    fi
  fi
  exit "$rc"
}
trap cleanup EXIT

# ---------- ssh / scp ----------
# Git Bash（MSYS）会把以 / 开头的参数改写成 Windows 路径；传给 ssh / scp 的都是 NAS 上的路径，不能改。
# 只在这几个调用前关掉转换（全局关掉会让本机的 git / node 等原生程序认不出 /d/... 路径）
# 在 NAS 上执行命令：每个参数按 bash 规则转义后拼成一条远程命令（ssh 只接受一个命令字符串）
remote_exec() {
  local quoted=() a
  for a in "$@"; do
    quoted+=("$(printf '%q' "$a")")
  done
  MSYS_NO_PATHCONV=1 ssh "${SSH_OPTS[@]}" "$NAS_SSH" "${quoted[*]}"
}

upload() {
  local src="$1" dst="$2" dst_quoted scp_opts=()
  # shellcheck disable=SC2206  # SCP_OPTS 故意按空白拆成多个参数（默认只有 -O）
  read -r -a scp_opts <<<"$SCP_OPTS"
  if MSYS_NO_PATHCONV=1 scp ${scp_opts[@]+"${scp_opts[@]}"} "${SSH_OPTS[@]}" "$src" "$NAS_SSH:$dst"; then
    return 0
  fi
  # 群晖禁了 SFTP 子系统、或本机 scp 不认 -O：改用 ssh 流式上传（二进制安全）
  dst_quoted="'${dst//\'/\'\\\'\'}'"
  warn "scp 上传失败，改用 ssh 流式上传：$(basename "$src")"
  MSYS_NO_PATHCONV=1 ssh "${SSH_OPTS[@]}" "$NAS_SSH" "cat > $dst_quoted" <"$src"
}

# NAS 上各环境的现状。远端脚本只读：看 compose 里的镜像与端口、容器状态、/api/health 上报的版本
remote_state() {
  local specs=() t
  for t in "${targets[@]}"; do
    specs+=("${t//|/=}")
  done
  MSYS_NO_PATHCONV=1 ssh "${SSH_OPTS[@]}" "$NAS_SSH" bash -s "${specs[@]}" <<'REMOTE'
export PATH=/var/packages/ContainerManager/target/usr/bin:$PATH
for spec in "$@"; do
  name=${spec%%=*}
  rest=${spec#*=}
  dir=${rest%%=*}
  port=${rest#*=}
  image="(未部署)"
  state="-"
  version="-"
  if [ -f "$dir/docker-compose.yml" ]; then
    image=$(sed -n 's/^[[:space:]]*image:[[:space:]]*//p' "$dir/docker-compose.yml" | head -n1 | tr -d "\"'")
    mapped=$(sed -n 's/^[[:space:]]*-[[:space:]]*"\([0-9][0-9]*\):8100".*/\1/p' "$dir/docker-compose.yml" | head -n1)
    port=${mapped:-$port}
    if command -v docker >/dev/null 2>&1; then
      cid=$(cd "$dir" && docker compose ps -q hub 2>/dev/null | head -n1)
      if [ -n "$cid" ]; then
        state=$(docker inspect --format '{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{end}}' "$cid" 2>/dev/null | awk '{$1=$1};1')
        version=$(curl -fsS --max-time 3 "http://127.0.0.1:$port/api/health" 2>/dev/null | sed -n 's/.*"version"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p')
      else
        state="无容器"
      fi
    else
      state="找不到 docker"
    fi
  fi
  printf '%s|%s|%s|%s|%s|%s\n' "$name" "$dir" "$port" "$image" "${state:--}" "${version:--}"
done
REMOTE
}

print_remote_state() {
  local lines name dir port image state version
  info "NAS 现状（$NAS_SSH）…"
  lines=$(remote_state) || die "取不到 NAS 现状：确认能 SSH 登录 $NAS_SSH，且 NAS 上装了 Docker / Container Manager"
  REMOTE_STATE="$lines"
  while IFS='|' read -r name dir port image state version; do
    printf '  [%s] %s\n        镜像 %s   容器 %s   版本 %s   http://%s:%s\n' "$name" "$dir" "$image" "$state" "$version" "${NAS_SSH#*@}" "$port"
  done <<<"$lines"
}

# 前端产物是否比源码旧（Dockerfile 只拷贝 src/testsystem/static，不会替你构建）：missing / stale / fresh
frontend_state() {
  local static="$REPO_ROOT/src/testsystem/static" src="$REPO_ROOT/src/testsystem/frontend/src" newer=""
  if [ ! -f "$static/index.html" ] || [ ! -f "$static/hub.html" ]; then
    echo missing
    return 0
  fi
  if [ -d "$src" ]; then
    newer=$(find "$src" -type f -newer "$static/index.html" 2>/dev/null | head -n1 || true)
    if [ -z "$newer" ]; then
      newer=$(find "$src" -type f -newer "$static/hub.html" 2>/dev/null | head -n1 || true)
    fi
  fi
  if [ -n "$newer" ]; then echo stale; else echo fresh; fi
}

build_frontend() {
  info "构建前端（npm run build = vue-tsc --noEmit && vite build）…"
  if [ ! -d "$REPO_ROOT/node_modules" ]; then
    npm ci
  fi
  npm run build
  info "前端构建完成：src/testsystem/static"
}

make_source_tar() {
  local out="$1"
  info "打源码包（工作区现状：pyproject.toml、uv.lock、README.md、src/、packaging；不含前端源码与依赖、缓存、本地数据）…"
  tar -czf "$out" -C "$REPO_ROOT" \
    --exclude=src/data --exclude=src/testsystem/frontend --exclude='__pycache__' --exclude='*.pyc' \
    pyproject.toml uv.lock README.md packaging src
  info "源码包：$out（$(du -h "$out" | cut -f1)）"
}

# 某个环境要传给 deploy-nas.sh 的公共参数：目录、端口、调试环境不带自动发现、各种透传开关
base_args_for() {
  local name="$1" dir="$2" port="$3"
  BASE_ARGS=(--dir "$dir" --port "$port")
  if [ "$name" = "debug" ]; then
    BASE_ARGS+=(--no-discovery)
  fi
  if [ "$NO_BACKUP" = "1" ]; then BASE_ARGS+=(--no-backup); fi
  if [ "$NO_ROLLBACK" = "1" ]; then BASE_ARGS+=(--no-rollback); fi
  if [ "$KEEP_SOURCE" = "1" ]; then BASE_ARGS+=(--keep-source); fi
  if [ "$KEEP_BUILD_CACHE" = "1" ]; then BASE_ARGS+=(--keep-build-cache); fi
  if [ -n "$NAS_ARGS" ]; then
    local extra=()
    read -r -a extra <<<"$NAS_ARGS"
    BASE_ARGS+=("${extra[@]}")
  fi
}

need_cmd ssh "Windows 请用 Git for Windows 自带的 Git Bash 运行本脚本（或 packaging\\docker\\publish-nas.bat）"
need_cmd tar "Windows 请用 Git Bash 运行本脚本"

# ---------- 只看状态 ----------
if [ "$SHOW_STATUS" = "1" ]; then
  print_remote_state
  exit 0
fi

# ---------- 预检 ----------
[ -f "$NAS_SCRIPT" ] || die "找不到 NAS 侧脚本：$NAS_SCRIPT"
for script in "$NAS_SCRIPT" "${BASH_SOURCE[0]}"; do
  if grep -q $'\r' "$script"; then
    die "$script 是 CRLF 换行，传到 NAS 上跑不起来。执行 git add --renormalize packaging/docker/*.sh，或用编辑器把换行改成 LF"
  fi
done
if grep -q -E '^#[[:space:]]*syntax=' "$REPO_ROOT/packaging/docker/Dockerfile"; then
  die "packaging/docker/Dockerfile 带 # syntax=docker/dockerfile:1：NAS 连不上 Docker Hub，构建一开始就会卡住。删掉这一行再发"
fi
VERSION=$(read_version || true)
[ -n "$VERSION" ] || die "读不到版本号：$REPO_ROOT/pyproject.toml 的 version"
TAR_NAME="testsystem-src-$VERSION.tar.gz"

# 发布方式：source = 上传源码包在 NAS 上构建；image = 上传别处构建好的镜像 tar；skip = 用 NAS 上已有镜像
if [ -n "$IMAGE_TAR" ]; then
  [ -f "$IMAGE_TAR" ] || die "镜像文件不存在：$IMAGE_TAR"
  MODE="image"
elif [ "$SKIP_BUILD" = "1" ]; then
  MODE="skip"
fi

FRONTEND_STATE="-"
if [ "$MODE" = "source" ]; then
  FRONTEND_STATE=$(frontend_state)
  if [ "$FRONTEND_STATE" = "stale" ] && [ "$BUILD_FRONTEND" != "1" ] && [ "$ALLOW_STALE" != "1" ]; then
    die "前端产物比源码旧（src/testsystem/static 早于 frontend/src 里的改动）：去掉 --no-frontend 让脚本先 npm run build，或确认不要紧时加 --allow-stale-frontend"
  fi
  if [ "$BUILD_FRONTEND" = "1" ]; then
    need_cmd node "构建前端需要 Node.js（https://nodejs.org）"
    need_cmd npm "构建前端需要 npm（随 Node.js 安装）"
  fi
fi

uncommitted=""
if git -C "$REPO_ROOT" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  uncommitted=$(git -C "$REPO_ROOT" status --porcelain 2>/dev/null | wc -l | tr -d ' ')
fi

print_remote_state

# ---------- 计划 ----------
plan=()
if [ "$DO_ROLLBACK" = "1" ]; then
  plan+=("回滚：把 $(echo "$TARGET" | tr '[:lower:]' '[:upper:]') 环境换回上一次升级前的镜像，并用升级前备份还原数据（没有记录的环境会报错跳过）")
else
  case "$MODE" in
    source)
      if [ "$BUILD_FRONTEND" = "1" ]; then
        plan+=("前端：npm run build（当前产物：$FRONTEND_STATE）")
      else
        plan+=("前端：不重新构建（用现有的 src/testsystem/static，状态 $FRONTEND_STATE）")
      fi
      plan+=("源码：把工作区打成 $TAR_NAME（pyproject.toml、uv.lock、README.md、src/、packaging）")
      ;;
    image)
      plan+=("镜像：上传 $(basename "$IMAGE_TAR") 并在 NAS 上 docker load")
      ;;
    skip)
      plan+=("镜像：用 NAS 上已有的 testsystem:$VERSION，不构建")
      ;;
  esac
  if [ -n "$uncommitted" ] && [ "$uncommitted" != "0" ]; then
    plan+=("注意：工作区有 $uncommitted 个未提交的改动，镜像里装的就是现在磁盘上的这份代码")
  fi
fi
for t in "${targets[@]}"; do
  IFS='|' read -r name dir port <<<"$t"
  base_args_for "$name" "$dir" "$port"
  args=("${BASE_ARGS[@]}")
  if [ "$DO_ROLLBACK" = "1" ]; then
    args+=(--rollback)
  else
    case "$MODE" in
      source) args+=(--source-tar "$REMOTE_DIR/$TAR_NAME") ;;
      image) args+=(--image-tar "$REMOTE_DIR/$(basename "$IMAGE_TAR")") ;;
      skip) args+=(--skip-build) ;;
    esac
    if [ "$REBUILD" = "1" ] && [ "$MODE" = "source" ]; then args+=(--rebuild); fi
  fi
  plan+=("NAS：[$name] deploy-nas.sh ${args[*]}")
done

echo
echo "================ 发布计划 ================"
echo " 版本   : testsystem $VERSION"
echo " NAS    : $NAS_SSH"
for line in "${plan[@]}"; do
  printf ' %s\n' "$line"
done
echo "=========================================="

if [ "$DRY_RUN" = "1" ]; then
  info "干跑结束：没有上传、没有执行任何命令"
  exit 0
fi
if [ "$DO_ROLLBACK" = "1" ]; then
  confirm "按上面的计划回滚？"
else
  confirm "按上面的计划发布 testsystem $VERSION 到 NAS？"
fi

# ---------- 干活 ----------
remote_exec mkdir -p "$REMOTE_DIR"
upload "$NAS_SCRIPT" "$REMOTE_DIR/deploy-nas.sh"

if [ "$DO_ROLLBACK" != "1" ] && [ "$MODE" = "source" ]; then
  if [ "$BUILD_FRONTEND" = "1" ]; then
    build_frontend
  fi
  TMP_DIR=$(mktemp -d "$WORK_ROOT/testsystem-publish.XXXXXX") || die "无法在 $WORK_ROOT 建临时目录"
  make_source_tar "$TMP_DIR/$TAR_NAME"
  upload "$TMP_DIR/$TAR_NAME" "$REMOTE_DIR/$TAR_NAME"
fi
if [ "$DO_ROLLBACK" != "1" ] && [ "$MODE" = "image" ]; then
  upload "$IMAGE_TAR" "$REMOTE_DIR/$(basename "$IMAGE_TAR")"
fi

for t in "${targets[@]}"; do
  IFS='|' read -r name dir port <<<"$t"
  base_args_for "$name" "$dir" "$port"
  args=("${BASE_ARGS[@]}")
  if [ "$DO_ROLLBACK" = "1" ]; then
    args+=(--rollback)
  else
    case "$MODE" in
      source) args+=(--source-tar "$REMOTE_DIR/$TAR_NAME") ;;
      image) args+=(--image-tar "$REMOTE_DIR/$(basename "$IMAGE_TAR")") ;;
      skip) args+=(--skip-build) ;;
    esac
    if [ "$REBUILD" = "1" ] && [ "$MODE" = "source" ]; then args+=(--rebuild); fi
  fi
  info "[$name] 在 NAS 上执行 deploy-nas.sh（目录 $dir，端口 $port）"
  if remote_exec bash "$REMOTE_DIR/deploy-nas.sh" "${args[@]}"; then
    :
  else
    rc=$?
    warn "NAS 上的工作目录保留着，方便排查或手工重跑：$REMOTE_DIR"
    warn "登录 NAS 后可重跑：bash $REMOTE_DIR/deploy-nas.sh ${args[*]}"
    exit "$rc"
  fi
done

# shellcheck disable=SC2115
remote_exec rm -rf "$REMOTE_DIR/" || warn "清理 NAS 临时目录失败：$REMOTE_DIR（可登录 NAS 手工删除）"
info "已清理 NAS 上的临时目录 $REMOTE_DIR（NAS 上不留源码、脚本）"
echo
print_remote_state
echo
echo "================ 发布完成 ================"
echo " testsystem $VERSION 已发布到 $NAS_SSH（${TARGET}）"
for t in "${targets[@]}"; do
  IFS='|' read -r name dir port <<<"$t"
  printf '  [%s] http://%s:%s   %s\n' "$name" "${NAS_SSH#*@}" "$port" "$dir"
done
echo " 回滚：bash packaging/docker/publish-nas.sh --rollback --target $TARGET"
echo "=========================================="
