# 不用 "# syntax=docker/dockerfile:1"：用 BuildKit 内置前端即可，避免构建前还要从 Docker Hub 拉 dockerfile 前端镜像
# Pilot 生产测试系统 —— 主数据服务端（Hub）/ 云端汇总服务（Cloud）的 Linux 镜像（amd64 / arm64 通用）
#
# 同一个镜像、两种角色，靠启动参数区分（和 Windows / Linux 安装包是同一个程序）：
#   testsystem --hub     厂内主数据服务端，默认 8100 端口
#   testsystem --cloud   云端汇总服务，默认 8200 端口（按站点分库、只读）
#
# 构建（在仓库根目录；前端要先构建好，src/testsystem/static 下要有 index.html 和 hub.html）：
#   docker build -f packaging/docker/Dockerfile -t testsystem:latest .
# 启动（数据目录 /data 必须挂持久卷，否则容器重建后数据就没了）：
#   docker run -d --name testsystem-hub -p 8100:8100 -v testsystem-hub:/data testsystem:latest --hub
# 日常建议直接用同目录的 docker-compose.yml（docker compose up -d --build）。
#
# 本文件必须保持 LF 换行（.gitattributes 已指定）：CRLF 会让 Linux 上的构建报错。

ARG PYTHON_IMAGE=python:3.12-slim
# uv 要能读懂 uv.lock 的格式；默认取与开发机一致的版本，换版本用 --build-arg UV_VERSION=新版本号
ARG UV_VERSION=0.13.10

# ---------- 第一段：建虚拟环境、安装程序 ----------
FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv

FROM ${PYTHON_IMAGE} AS build
COPY --from=uv /uv /uvx /bin/
WORKDIR /app
ENV UV_COMPILEBYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_PROJECT_ENVIRONMENT=/opt/venv
# 依赖单独一层：只有 pyproject.toml / uv.lock 变了才重新安装依赖
COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-install-project
# 程序本身：前端构建产物（src/testsystem/static）随包一起进镜像，缺了就直接报错，
# 免得打出一个打开是空页面的镜像
COPY README.md ./
COPY src ./src
RUN test -f src/testsystem/static/index.html && test -f src/testsystem/static/hub.html \
    || { echo "缺少前端构建产物：请先构建前端（src/testsystem/static 下要有 index.html 和 hub.html）"; exit 1; }
RUN --mount=type=cache,target=/root/.cache/uv uv sync --frozen --no-dev --no-editable

# ---------- 第二段：运行镜像 ----------
FROM ${PYTHON_IMAGE}
# tzdata：让 TZ 环境变量生效（日志里的时间戳）。看板的“今日 / 近 7 天”不看它，
# 由配置文件的 [hub] utc_offset_minutes 决定（缺省东八区）
RUN apt-get update \
    && apt-get install -y --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 testsystem \
    && useradd --system --uid 10001 --gid testsystem --home-dir /app --shell /usr/sbin/nologin testsystem
WORKDIR /app
COPY --from=build /opt/venv /opt/venv
COPY packaging/docker/healthcheck.py /usr/local/bin/testsystem-healthcheck.py
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    TZ=Asia/Shanghai \
    TESTSYSTEM_DATA_DIR=/data \
    TESTSYSTEM_HOST=0.0.0.0
# /data：数据库、报告文件、固件、日志都在这里（挂卷用）。命名卷第一次使用时会沿用这里的属主
RUN mkdir -p /data && chown testsystem:testsystem /data
VOLUME /data
USER testsystem
EXPOSE 8100 8200
HEALTHCHECK --interval=30s --timeout=6s --start-period=30s --retries=3 \
    CMD ["python", "/usr/local/bin/testsystem-healthcheck.py"]
ENTRYPOINT ["testsystem"]
CMD ["--hub"]
