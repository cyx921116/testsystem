"""第二轮黑盒报告（BB-TEST-20261212-02）BUG-19/20/21 的回归测试。

报告：blackbox_test/黑盒测试报告_第二轮_多终端与深度业务流程.md。三处缺陷同属 Hub
``/api/v1/ingest/run`` 的写入路径：run_id 唯一维度是全局的、判重又写在写事务外，
冲突撞 ``reports`` 的唯一约束时 ``IntegrityError`` 直接冒成 500，终端发件箱会无限重试。
修复后的契约：

- 重复上行（同报告号同内容）照旧按 duplicate 幂等返回；
- run.id 被别的工站占用 → 409 ``run_station_conflict``；已对应别的报告号 → 409
  ``run_report_conflict``（终端发件箱把 400/409/422 记进 sync_errors 后确认，不再重试）；
- 并发首传同一份新报告由写事务（BEGIN IMMEDIATE）串行化，后到的一定拿到幂等结论。
"""
from __future__ import annotations

import json
import threading
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hub_console_helpers import device_headers, login, make_device, make_hub
from testsystem.utils import utc_now


@pytest.fixture()
def hub(tmp_path):
    """厂内 Hub：数据库、报告制品都在临时目录；client 已用 admin 登录。"""
    db, app = make_hub(tmp_path / "hub", uplink_autostart=False)
    with TestClient(app) as client:
        login(client)
        yield SimpleNamespace(client=client, db=db, app=app, storage=app.state.context.storage_for(""))


def run_payload(report_no: str, *, station: str, sn: str, run_id: str) -> dict[str, Any]:
    """一个正式测试的运行包（结构与终端发件箱一致）。"""
    now = utc_now()
    return {
        "run": {
            "id": run_id, "station": station, "sn": sn, "product_model": "PROD-1",
            "flow_uid": "flow_test_1", "flow_version": 1, "status": "PASS", "operator": "tester",
            "started_at": now, "finished_at": now, "duration_ms": 1000,
        },
        "items": [{"item_id": "i1", "item_name": "测试项 1", "sequence": 1, "status": "PASS", "duration_ms": 100}],
        "controls": [],
        "flash_records": [],
        "report": {
            "report_no": report_no, "status": "PASS", "summary": {"passed": 1, "failed": 0},
            "report_json": {"report_no": report_no, "sn": sn, "product_model": "PROD-1", "status": "PASS"},
            "started_at": now, "finished_at": now, "duration_ms": 1000,
        },
    }


def upload(client: TestClient, headers: dict[str, str], payload: dict[str, Any]):
    return client.post("/api/v1/ingest/run", headers=headers, json=payload)


# ---------- BUG-19：不同工站相同 run_id → 结构化 409（原 500） ----------


def test_bug19_run_id_taken_by_another_station_returns_conflict(hub):
    """MC-040：T1 用 run_shared 上报成功后，另一工站复用同一 run.id 不再撞唯一约束冒 500。"""
    client = hub.client
    a = device_headers(make_device(client, "ST-A", "A 工站"))
    b = device_headers(make_device(client, "ST-B", "B 工站"))

    first = upload(client, a, run_payload("RPT-SH1", station="ST-A", sn="SN-SH1", run_id="run_shared"))
    assert first.status_code == 200, first.text

    second = upload(client, b, run_payload("RPT-SH2", station="ST-B", sn="SN-SH2", run_id="run_shared"))
    assert second.status_code == 409, second.text
    assert second.json()["detail"]["code"] == "run_station_conflict", second.text
    assert "ST-A" in second.json()["detail"]["message"]

    # 先到的工站数据原样保留，冲突那份不落库
    assert hub.db.one("SELECT COUNT(*) AS n FROM reports")["n"] == 1
    row = hub.db.one("SELECT station_code, sn FROM reports WHERE report_no = 'RPT-SH1'")
    assert (row["station_code"], row["sn"]) == ("ST-A", "SN-SH1")
    run = hub.db.one("SELECT station_code FROM test_runs WHERE id = 'run_shared'")
    assert run["station_code"] == "ST-A", "先到工站的运行行不能被后来者覆盖"

    # 制品目录里只有先到那份的文件，没有冲突上传留下的孤儿
    assert all("RPT-SH1" in path.name for path in (hub.storage.root / "reports").iterdir())

    # 单步调试的运行包同样受 run.id 归属约束
    now = utc_now()
    debug = {
        "run": {"id": "run_shared", "station": "ST-B", "debug": True, "status": "PASS",
                "started_at": now, "finished_at": now, "duration_ms": 1},
        "items": [], "controls": [],
    }
    response = upload(client, b, debug)
    assert response.status_code == 409 and response.json()["detail"]["code"] == "run_station_conflict"

    # 同报告号同内容跨终端照旧幂等（MC-038 契约不变：报告号判重先于 run.id 冲突检查）
    payload = run_payload("RPT-SH1", station="ST-A", sn="SN-SH1", run_id="run_shared")
    response = upload(client, b, payload)
    assert response.status_code == 200 and response.json()["duplicate"] is True, response.text
    assert hub.db.one("SELECT COUNT(*) AS n FROM reports")["n"] == 1


# ---------- BUG-20：同工站同 run_id 不同报告号 → 结构化 409（原 500） ----------


def test_bug20_same_run_second_report_returns_conflict(hub):
    """MC-041：同一工站给同一个运行再配一份报告号，按冲突拒收，原有报告与文件不动。"""
    client = hub.client
    a = device_headers(make_device(client, "ST-A", "A 工站"))
    payload = run_payload("RPT-SH1", station="ST-A", sn="SN-SH1", run_id="run_shared")
    assert upload(client, a, payload).status_code == 200
    before = client.get("/api/hub/reports/RPT-SH1/download").content

    response = upload(client, a, run_payload("RPT-SH3", station="ST-A", sn="SN-SH3", run_id="run_shared"))
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["code"] == "run_report_conflict", response.text

    assert hub.db.one("SELECT COUNT(*) AS n FROM reports")["n"] == 1
    assert client.get("/api/hub/reports/RPT-SH1/download").content == before, "已有报告的文件不能被覆盖"
    assert all("RPT-SH1" in path.name for path in (hub.storage.root / "reports").iterdir())
    # 同报告号同内容重传照常幂等
    again = upload(client, a, payload)
    assert again.status_code == 200 and again.json()["duplicate"] is True


# ---------- BUG-21：并发首传同一份新报告 → 幂等而非 500 ----------


def test_bug21_concurrent_first_upload_is_idempotent(hub):
    """MC-055：两路并发首传同一份新报告，判重在写事务里串行化——后到的拿到 duplicate，都不冒 500。"""
    headers = device_headers(make_device(hub.client, "ST-A", "A 工站"))
    payload = run_payload("RPT-CC1", station="ST-A", sn="SN-CC", run_id="run_cc1")
    results: list[tuple[int, str]] = []
    barrier = threading.Barrier(2)

    def send() -> None:
        client = TestClient(hub.app)
        barrier.wait()
        try:
            response = upload(client, headers, payload)
            results.append((response.status_code, response.text))
        except Exception as exc:  # noqa: BLE001 - 并发请求本身的异常也算失败
            results.append((0, str(exc)))

    threads = [threading.Thread(target=send) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    codes = sorted(code for code, _text in results)
    assert codes == [200, 200], results
    bodies = [json.loads(text) for _code, text in results]
    assert sorted(body.get("duplicate", False) for body in bodies) == [False, True], results
    assert hub.db.one("SELECT COUNT(*) AS n FROM reports WHERE report_no = 'RPT-CC1'")["n"] == 1
    assert hub.db.one("SELECT COUNT(*) AS n FROM test_runs WHERE id = 'run_cc1'")["n"] == 1
