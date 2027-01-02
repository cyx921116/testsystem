"""Hub 控制台相关测试的公共工具：起一个带临时固件仓库的厂内 Hub、登录、建设备 token、发布固件。

不是测试模块（文件名不以 test_ 开头），由 test_hub_*.py 导入。
"""
from __future__ import annotations

import copy
import io
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from testsystem.compiler import DEFAULT_SCRIPT
from testsystem.hub.app import create_app
from testsystem.hub.database import HubDatabase
from testsystem.hub.storage import ArtifactStorage

FIRMWARE_BYTES = b":020000040000FA\n:10000000903000402030E0218F0E0218F0\n:00000001FF\n"


def make_hub(tmp_path: Path, **kwargs: Any) -> tuple[HubDatabase, Any]:
    """一个厂内 Hub：数据库、报告制品、固件仓库都在临时目录下。

    数据库在这里就建好表，所以不起服务（不进 TestClient 的生命周期）也能直接调 ``app.state.context.apply``。
    """
    db = HubDatabase(tmp_path / "hub.db")
    if kwargs.get("role", "hub") == "hub":
        # 云端角色只建 admin 账号，交给应用启动时做
        db.initialize()
    # 单元测试不在真实的 UDP 端口上监听自动发现的探测（默认端口可能正被本机真实运行的服务端用着）；
    # 自动发现的测试自己传一个空闲端口
    kwargs.setdefault("discovery_port", 0)
    app = create_app(
        db,
        storage=ArtifactStorage(tmp_path / "artifacts"),
        firmware_root=tmp_path / "firmware",
        exports_dir=tmp_path / "exports",
        machine_files_root=tmp_path / "machine_files",
        **kwargs,
    )
    return db, app


def login(client: TestClient, username: str = "admin", password: str = "admin123") -> None:
    response = client.post("/api/auth/login", json={"username": username, "password": password})
    assert response.status_code == 200, response.text


def make_device(client: TestClient, station: str, name: str = "") -> str:
    """建一台终端的接入账号，返回它的一次性 token。"""
    response = client.post("/api/hub/devices", json={"station_code": station, "name": name})
    assert response.status_code == 201, response.text
    return response.json()["token"]


def device_headers(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def handshake(client: TestClient, token: str, station: str, device_id: str) -> None:
    response = client.post(
        "/api/v1/handshake", headers=device_headers(token), json={"device_id": device_id, "station_code": station}
    )
    assert response.status_code == 200, response.text


def flow_payload(
    uid: str = "flow_test_1",
    name: str = "测试流程",
    version: int = 1,
    firmware: str | None = None,
    product_model: str = "PROD-1",
    station_code: str = "ST-A",
) -> dict[str, Any]:
    """一条可推送的流程（基于演示流程）；``firmware`` 给了就在第一个测试项末尾加一个烧录动作。"""
    definition = copy.deepcopy(DEFAULT_SCRIPT)
    definition["name"] = name
    definition["product_model"] = product_model
    definition["station_code"] = station_code
    if firmware is not None:
        definition["steps"][0]["actions"].append({"type": "flash", "firmware": firmware})
    return {
        "uid": uid,
        "name": name,
        "product_model": product_model,
        "station_code": station_code,
        "version": version,
        "enabled": True,
        "definition": definition,
    }


def control_flow_payload(firmware: str, uid: str = "flow_ctrl_1") -> dict[str, Any]:
    """一条 v2 控制流流程：烧录动作藏在条件分支里，用来确认固件解析在嵌套节点里也生效。"""
    return {
        "uid": uid,
        "name": "控制流流程",
        "product_model": "PROD-1",
        "station_code": "ST-A",
        "version": 1,
        "enabled": True,
        "definition": {
            "schema_version": 2,
            "name": "控制流流程",
            "product_model": "PROD-1",
            "station_code": "ST-A",
            "variables": {},
            "steps": [
                {
                    "id": "branch",
                    "type": "condition",
                    "name": "是否需要烧录",
                    "condition": {"actual": "1", "operator": "equals", "expected": "1"},
                    "then": [
                        {
                            "id": "flash_step",
                            "type": "test",
                            "name": "烧录主控",
                            "protocol": "simulator",
                            "actions": [{"type": "flash", "firmware": firmware}],
                        }
                    ],
                    "else": [],
                }
            ],
        },
    }


def product_payload(code: str = "PROD-1") -> dict[str, Any]:
    return {"code": code, "name": f"产品 {code}", "spec": "", "description": "", "enabled": True}


def release_firmware(
    app: Any,
    db: Any,
    name: str,
    content: bytes = FIRMWARE_BYTES,
    *,
    version: str = "1.0.0",
    actor: str = "admin",
    **meta: Any,
) -> dict[str, Any]:
    """发布一份固件：文件收进仓库，再经统一写入入口登记并进变更日志（控制台“上传并释放”背后做的事）。

    并发基线取该固件名的最新 revision（与控制台上传路由一致）：同名固件重新发布 = 登记新版本。
    """
    ctx = app.state.context
    sha256, size = ctx.firmware.save_stream(io.BytesIO(content))
    current = db.one("SELECT COALESCE(MAX(revision), 0) AS revision FROM firmware WHERE name = ?", (name,))
    result = ctx.apply(
        db,
        "firmware",
        name,
        payload={"version": version, "size": size, "sha256": sha256, **meta},
        base_revision=int(current["revision"]),
        actor=actor,
    )
    return {**result, "sha256": sha256, "size": size}
