"""NAS 一键部署脚本的静态检查：packaging/docker/deploy-nas.sh（NAS 侧）与 publish-nas.sh（开发机侧）。

两个脚本都在 Linux / Git Bash 上跑，必须是 LF；文件头部的用法说明就是 ``--help`` 打印的内容，
必须和参数解析 ``case`` 分支里的选项一一对应（改了一处漏另一处，``--help`` 就会骗人）。
真实执行路径（备份、回滚、buildx 清理、上传回退等）在本机用假 docker / 假 ssh 跑过，见 docs/NAS_ONE_CLICK.md。
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
DOCKER = ROOT / "packaging" / "docker"
SCRIPTS = ("deploy-nas.sh", "publish-nas.sh")


def _text(name: str) -> str:
    return (DOCKER / name).read_text(encoding="utf-8")


def _header_options(name: str) -> set[str]:
    """文件头部 ``# 选项：`` 段里列出的长选项（``#   --xxx`` 形式的行，含 ``#   -h, --help``）。

    只看选项段：用法示例里会出现 Hub 程序自己的参数（如 ``--hub --check``），那不是脚本的选项。"""
    header = _text(name).split("set -euo pipefail", 1)[0]
    section = re.search(r"^# 选项：\n(.*?)(?=\n#\n)", header, flags=re.S | re.M)
    assert section, f"{name} 头部缺少 '# 选项：' 段"
    return set(re.findall(r"^#\s+(?:-[a-zA-Z],\s+)?(--[a-z-]+)", section.group(1), flags=re.M))


def _case_options(name: str) -> set[str]:
    """参数解析 case 分支里实现的选项（``--xxx)`` 或 ``-h|--xxx)``）。"""
    return set(re.findall(r"^\s+(?:-[a-zA-Z]\|)?(--[a-z-]+)\)", _text(name), flags=re.M))


@pytest.mark.parametrize("name", SCRIPTS)
def test_script_is_lf_and_strict(name: str) -> None:
    """CRLF 会让 Linux 上的 bash 报错；两个脚本都必须开 set -euo pipefail。"""
    text = _text(name)
    assert "\r" not in text
    assert text.startswith("#!/usr/bin/env bash\n")
    assert "\nset -euo pipefail\n" in text


@pytest.mark.parametrize("name", SCRIPTS)
def test_help_lists_every_implemented_option(name: str) -> None:
    assert _case_options(name) <= _header_options(name), sorted(_case_options(name) - _header_options(name))


@pytest.mark.parametrize("name", SCRIPTS)
def test_every_documented_option_is_implemented(name: str) -> None:
    assert _header_options(name) <= _case_options(name), sorted(_header_options(name) - _case_options(name))


def test_publish_uploads_and_runs_the_nas_script() -> None:
    text = _text("publish-nas.sh")
    assert 'NAS_SCRIPT="$SCRIPT_DIR/deploy-nas.sh"' in text
    assert 'upload "$NAS_SCRIPT" "$REMOTE_DIR/deploy-nas.sh"' in text
    assert 'remote_exec bash "$REMOTE_DIR/deploy-nas.sh" "${args[@]}"' in text


def test_publish_source_tar_only_carries_what_the_image_needs() -> None:
    """源码包只放 Dockerfile 用到的东西：pyproject.toml / uv.lock / README.md / src/ / packaging/；
    不带前端源码（镜像只要 static/ 里的构建产物）和 src/data（不进 wheel，126 MB 白传）。"""
    text = _text("publish-nas.sh")
    assert "--exclude=src/data" in text
    assert "--exclude=src/testsystem/frontend" in text
    assert "pyproject.toml uv.lock README.md packaging src" in text


def test_nas_scripts_handle_the_dockerfile_syntax_directive() -> None:
    """NAS 连不上 Docker Hub：Dockerfile 一旦带 ``# syntax=docker/dockerfile:1``，构建前拉前端镜像就会卡死。
    publish-nas.sh 发前直接拦截；deploy-nas.sh 还要在能访问 Docker Hub 的机器上通用，所以只警告。"""
    assert not (DOCKER / "Dockerfile").read_text(encoding="utf-8").lstrip().startswith("# syntax=")
    assert "syntax=docker/dockerfile:1" in _text("publish-nas.sh")
    assert "syntax=" in _text("deploy-nas.sh")


def test_nas_script_keeps_the_upgrade_safety_steps() -> None:
    """升级链路的三道保险缺一不可：切换前用程序自带 BackupManager 备份、起不来自动回滚、--rollback 可显式回滚。"""
    text = _text("deploy-nas.sh")
    assert 'create(kind="pre-update")' in text
    assert "rollback_to" in text
    assert "docker tag" in text  # 同版本号重打时旧镜像另存 -prev- 标签
    assert "up -d --force-recreate hub" in text


def test_nas_script_leaves_no_build_tools_behind_by_default() -> None:
    text = _text("deploy-nas.sh")
    assert "docker builder prune -a -f" in text
    assert 'rm -f "$BUILDX_PLUGIN_DIR/docker-buildx"' in text
    assert 'rm -rf "$TEMP_SRC_DIR"' in text


def test_one_click_doc_exists_and_names_both_scripts() -> None:
    doc = (ROOT / "docs" / "NAS_ONE_CLICK.md").read_text(encoding="utf-8")
    for needle in ("publish-nas.sh", "deploy-nas.sh", "--rollback", "--target all", "publish-nas.bat"):
        assert needle in doc, needle
