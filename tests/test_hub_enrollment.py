"""终端自助接入：终端不用逐台填 token，凭接入码（或开放接入）自己登记换回 token。

验证的是三条接入方式的边界：
- 默认关闭，只能手动登记；开放接入谁都能登记；接入码方式下码不对进不来，错多了按来源地址限流；
- 通用接入码任何工站都能用，但不能顶替已经接入的另一台终端；专属接入码只属于一个工站、一台终端，第一次被使用时允许顶替；
- 已停用的终端任何方式都进不来；重置 token 会解除绑定，终端随后能自己重新接入；
- 明文接入码只在生成时返回一次，库里只有哈希；每次接入（成功或被拒）都进控制台操作日志，
  只有“等管理员处理”的那类被拒在同一终端同一原因下不重复记；
- 云端汇总服务不提供自助接入；控制台的设置只有管理员能改。
"""
from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hub_console_helpers import device_headers, handshake, login, make_device, make_hub
from hub_stats_helpers import make_cloud
from testsystem.hub.schema import SCHEMA_VERSION
from testsystem.hub.database import HubDatabase
from testsystem.hub.enrollment import RejectionMemory, describe, load_settings

PASSWORD = "Passw0rd!x"
ENROLL = "/api/v1/enroll"
SETTINGS = "/api/hub/enrollment"
ACTION = "终端自助接入"
WRONG_CODE = "AAAA-BBBB-CCCC-DDDD"
LOCK_KEY = ("testclient", "<终端自助接入>")


@pytest.fixture()
def hub(tmp_path):
    """一个厂内 Hub：管理员已登录，还没有任何终端。不启动上报线程。"""
    db, app = make_hub(tmp_path, uplink_autostart=False)
    with TestClient(app) as client:
        login(client)
        yield SimpleNamespace(db=db, app=app, client=client)


def enroll(client: TestClient, station: str = "ST-A", device: str = "dev_a_0000001", code: str = "",
           name: str = "A 工位电脑") -> Any:
    return client.post(ENROLL, json={
        "station_code": station, "device_id": device, "code": code, "app_version": "1.2.3", "name": name,
    })


def message(response: Any) -> str:
    """被拒响应里给终端看的那句话（``detail`` 是 {message, code, …}）。"""
    detail = response.json()["detail"]
    return str(detail["message"]) if isinstance(detail, dict) else str(detail)


def set_mode(client: TestClient, **changes: Any) -> dict[str, Any]:
    response = client.put(SETTINGS, json=changes)
    assert response.status_code == 200, response.text
    return response.json()


def global_code(client: TestClient) -> str:
    response = client.post(SETTINGS)
    assert response.status_code == 200, response.text
    return response.json()["enroll_code"]


def station_code(client: TestClient, station: str, **extra: Any) -> tuple[dict[str, Any], str]:
    response = client.post(f"{SETTINGS}/codes", json={"station_code": station, **extra})
    assert response.status_code == 201, response.text
    body = response.json()
    return body["item"], body["enroll_code"]


def devices(client: TestClient) -> dict[str, dict[str, Any]]:
    response = client.get("/api/hub/devices")
    assert response.status_code == 200, response.text
    return {row["station_code"]: row for row in response.json()}


def device_rows(client: TestClient) -> list[dict[str, Any]]:
    response = client.get("/api/hub/devices")
    assert response.status_code == 200, response.text
    return response.json()


def handshake_response(client: TestClient, token: str, station: str = "", device: str = "dev_a_0000001") -> dict[str, Any]:
    response = client.post("/api/v1/handshake", headers=device_headers(token),
                           json={"device_id": device, "station_code": station})
    assert response.status_code == 200, response.text
    return response.json()


def audit_rows(db: Any) -> list[dict[str, Any]]:
    """自助接入留下的操作日志（按先后）。"""
    return [
        {"user": row["username"], "ok": bool(row["success"]), "ip": row["ip"], "target": row["target"],
         "detail": _loads(row["detail_json"])}
        for row in db.all(
            "SELECT username, success, ip, detail_json, target FROM console_audit WHERE action = ? ORDER BY id", (ACTION,)
        )
    ]


def _loads(text: Any) -> dict[str, Any]:
    try:
        value = json.loads(text or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


# ---------- 接入方式 ----------


def test_enrollment_is_off_until_the_admin_turns_it_on(hub):
    """默认关闭：终端自助登记被拒并留下一条失败日志；手动登记照常可用。"""
    client, db = hub.client, hub.db
    state = client.get(SETTINGS).json()
    assert state["mode"] == "off" and state["discovery"] is False
    assert state["global_code"] is None and state["station_codes"] == []

    refused = enroll(client)
    assert refused.status_code == 403 and "没有开放终端自助接入" in message(refused)
    assert devices(client) == {}, "被拒的登记不会留下终端"
    assert audit_rows(db) == [{
        "user": "终端 ST-A", "ok": False, "ip": "testclient", "target": "ST-A",
        "detail": {
            "device_id": "dev_a_0000001", "mode": "off", "code": "",
            "reason": "主服务端没有开放终端自助接入：请管理员在「终端管理」里选择接入方式，或手动登记这台终端",
        },
    }]
    token = make_device(client, "ST-A", "手动登记")
    handshake(client, token, "ST-A", "dev_manual_0001")


def test_open_mode_registers_a_terminal_that_knows_only_its_own_station(hub):
    """开放接入：不需要任何码，登记后拿到的 token 直接能握手；终端显示名是它报上来的电脑名。"""
    client, db = hub.client, hub.db
    assert set_mode(client, mode="open")["mode"] == "open"

    response = enroll(client)
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["created"] is True and body["hub_version"] and body["server_time"]
    device = body["device"]
    assert device == {"id": device["id"], "station_code": "ST-A", "site_code": "default", "name": "A 工位电脑",
                      "device_id": "dev_a_0000001", "app_version": "1.2.3", "enabled": True,
                      "last_seen_at": device["last_seen_at"], "created_at": device["created_at"]}
    token = body["token"]
    assert db.one("SELECT token_hash FROM devices WHERE station_code = 'ST-A'")["token_hash"] != token, "库里只存哈希"
    assert handshake_response(client, token)["hub_id"] == body["hub_id"]

    # 同一台终端再登记一次：换发新 token，旧 token 立即失效，不新建终端
    again = enroll(client).json()
    assert again["created"] is False and again["token"] != token
    assert handshake_response(client, again["token"])["device_id"] == "dev_a_0000001"
    assert client.post("/api/v1/handshake", headers=device_headers(token), json={"device_id": "dev_a_0000001"}
                       ).status_code == 401
    assert len(devices(client)) == 1
    rows = audit_rows(db)
    assert [(row["user"], row["ok"], row["target"]) for row in rows] == [("终端 ST-A", True, "ST-A")] * 2
    assert rows[0]["detail"]["via"] == "开放接入" and rows[0]["detail"]["new"] is True
    assert rows[1]["detail"]["new"] is False and rows[1]["detail"]["replaced"] == "", "自己重新接入不算顶替"


def test_hub_id_is_stable_and_the_same_in_handshake_and_enrollment(tmp_path):
    """握手与自助接入返回同一个服务端标识；它存在库里，重启后不变（终端靠它认准自己那台服务端）。"""
    db, app = make_hub(tmp_path / "one", uplink_autostart=False)
    with TestClient(app) as client:
        login(client)
        set_mode(client, mode="open")
        enrolled = enroll(client).json()
        assert enrolled["hub_id"].startswith("hub_")
        assert handshake_response(client, enrolled["token"])["hub_id"] == enrolled["hub_id"]
    assert db.setting("hub_instance_id", "") == enrolled["hub_id"]
    _, again = make_hub(tmp_path / "one", uplink_autostart=False)
    with TestClient(again) as client:
        login(client)
        assert handshake_response(client, enrolled["token"])["hub_id"] == enrolled["hub_id"]


def test_invalid_requests_are_rejected_before_touching_anything(hub):
    """工站编号是保留字、device_id 太短：422，不登记、不记日志、不计失败次数。"""
    client, db = hub.client, hub.db
    set_mode(client, mode="open")
    assert enroll(client, station="*").status_code == 422
    assert enroll(client, device="short").status_code == 422
    assert enroll(client, station="").status_code == 422
    assert devices(client) == {} and audit_rows(db) == []


# ---------- 接入码 ----------


def test_code_mode_needs_a_working_code_and_throttles_wrong_ones(hub):
    """接入码方式：不带码直接拒绝；码错 8 次后这个来源被锁 10 分钟（连对的码也进不来），不连累登录。"""
    client, db = hub.client, hub.db
    code = global_code(client)
    assert len(code) == 19 and code.count("-") == 3 and all(part.isalnum() for part in code.split("-"))

    missing = enroll(client, device="dev_b_0000001")
    assert missing.status_code == 403 and "要求接入码" in message(missing)
    for _ in range(8):
        wrong = enroll(client, device="dev_b_0000001", code=WRONG_CODE)
        assert wrong.status_code == 403 and message(wrong) == "接入码不正确"
    blocked = enroll(client, device="dev_b_0000001", code=code)
    assert blocked.status_code == 429 and "接入码错误次数过多" in blocked.json()["detail"]
    assert int(blocked.headers["Retry-After"]) > 0

    # 限流按来源地址算：换一个工站编号照样被锁；登录走另一本账，不受影响
    assert enroll(client, station="ST-C", device="dev_c_0000001", code=code).status_code == 429
    assert client.post("/api/auth/login", json={"username": "admin", "password": "wrong"}).status_code == 401
    assert devices(client) == {}
    rows = audit_rows(db)
    assert [(row["ok"], row["target"]) for row in rows] == [(False, "ST-A")] + [(False, "ST-A")] * 8, (
        "没带码 1 次 + 码错 8 次都记了；被限流挡下的那次没有再记"
    )
    assert "接入码不正确" in rows[-1]["detail"]["reason"]


def test_a_success_clears_the_failure_count_and_the_lock_expires(hub):
    """接入成功一次，之前记下的失败次数清零；锁定到期后恢复，能接着接入。"""
    client, throttle = hub.client, hub.app.state.login_throttle
    code = global_code(client)
    for _ in range(7):
        assert enroll(client, device="dev_b_0000001", code=WRONG_CODE).status_code == 403
    assert enroll(client, device="dev_b_0000001", code=code).status_code == 200
    for _ in range(7):
        assert enroll(client, device="dev_b_0000001", code=WRONG_CODE).status_code == 403
    assert enroll(client, device="dev_b_0000001", code=code).status_code == 200, "成功后失败计数已清零"

    for _ in range(8):
        enroll(client, device="dev_b_0000001", code=WRONG_CODE)
    assert LOCK_KEY in throttle._blocked and enroll(client, device="dev_b_0000001", code=code).status_code == 429
    throttle._blocked[LOCK_KEY] = 0.0  # 把锁定期拨回过去
    assert enroll(client, device="dev_b_0000001", code=code).status_code == 200


def test_code_is_accepted_regardless_of_case_and_dashes(hub):
    """接入码不分大小写，空格与连字符可有可无：页面上粘贴进来什么样都认。"""
    client = hub.client
    code = global_code(client)
    assert enroll(client, code=code.lower().replace("-", " ")).status_code == 200
    assert enroll(client, station="ST-B", device="dev_b_0000001", code=code.replace("-", "")).status_code == 200


def test_global_code_and_open_mode_allow_many_terminals_on_same_station(hub):
    """同一业务工站下的多台电脑（不同 device_id）可同时接入：各有独立设备行与 token，互不顶替互不影响。"""
    client, db = hub.client, hub.db
    code = global_code(client)
    first = enroll(client, station="ST-A", device="dev_a_0000001", code=code)
    second = enroll(client, station="ST-B", device="dev_b_0000001", code=code, name="B 工位电脑")
    assert first.status_code == 200 and second.status_code == 200, (first.text, second.text)

    sibling = enroll(client, station="ST-A", device="dev_a_0000002", code=code, name="同工站另一台电脑")
    assert sibling.status_code == 200, sibling.text
    assert sibling.json()["created"] is True
    assert sibling.json()["token"] != first.json()["token"]
    rows_st_a = [r for r in device_rows(client) if r["station_code"] == "ST-A"]
    assert {r["device_id"] for r in rows_st_a} == {"dev_a_0000001", "dev_a_0000002"}
    assert handshake_response(client, first.json()["token"], device="dev_a_0000001")["station_code"] == "ST-A"
    assert handshake_response(client, sibling.json()["token"], device="dev_a_0000002")["station_code"] == "ST-A"

    # 开放接入下同工站第三台电脑同样直接接入，不触发 station_taken
    set_mode(client, mode="open")
    third = enroll(client, station="ST-A", device="dev_a_0000003", name="第三台电脑")
    assert third.status_code == 200, third.text
    assert handshake_response(client, first.json()["token"], device="dev_a_0000001")["station_code"] == "ST-A"
    # 停用只针对指定那一台设备行（按 device_pk），不影响同工站其它终端
    target_pk = third.json()["device"]["id"]
    assert client.put(f"/api/hub/devices/ST-A/enabled?device_pk={target_pk}", json={"enabled": False}).status_code == 200
    assert client.post("/api/v1/handshake", headers=device_headers(third.json()["token"]),
                       json={"device_id": "dev_a_0000003"}).status_code == 401
    assert handshake_response(client, sibling.json()["token"], device="dev_a_0000002")["station_code"] == "ST-A"
    # 多台同站设备时，不指定 device_pk/device_id 的重置接口拒绝批量误伤，提示指定设备
    ambiguous = client.post("/api/hub/devices/ST-A/token")
    assert ambiguous.status_code == 409 and "多台终端设备" in str(ambiguous.json()["detail"])
    # 指定某一台重置：只让那一台旧 token 失效，其它台照旧可用
    assert client.post(f"/api/hub/devices/ST-A/token?device_pk={sibling.json()['device']['id']}").status_code == 200
    assert client.post("/api/v1/handshake", headers=device_headers(sibling.json()["token"]),
                       json={"device_id": "dev_a_0000002"}).status_code == 401
    assert handshake_response(client, first.json()["token"], device="dev_a_0000001")["station_code"] == "ST-A"


def test_station_code_belongs_to_one_station_and_one_terminal_and_may_take_over(hub):
    """专属接入码只能用于指定的工站，只归第一台使用它的终端；它是管理员为这个工站发的，所以允许顶替原来那台。"""
    client, db = hub.client, hub.db
    # ST-A 上已经有一台终端（手动登记 + 握手）
    old_token = make_device(client, "ST-A", "旧电脑")
    handshake(client, old_token, "ST-A", "dev_old_000001")

    item, code = station_code(client, "ST-B", note="新上线工位")
    assert item["scope"] == "station" and item["station_code"] == "ST-B" and item["note"] == "新上线工位"
    assert item["enabled"] is True and item["expired"] is False and item["uses"] == 0 and item["device_id"] == ""
    assert item["expires_at"] and item["created_by"] == "admin"
    assert client.get(SETTINGS).json()["mode"] == "code", "生成专属接入码后自动切到接入码方式"

    wrong_station = enroll(client, station="ST-A", device="dev_a_0000001", code=code)
    assert wrong_station.status_code == 403 and "只能用于工站 ST-B" in message(wrong_station)

    owner = enroll(client, station="ST-B", device="dev_b_0000001", code=code)
    assert owner.status_code == 200, owner.text
    assert enroll(client, station="ST-B", device="dev_b_0000001", code=code).status_code == 200, "同一台可以反复用"
    other = enroll(client, station="ST-B", device="dev_b_0000002", code=code)
    assert other.status_code == 403 and "已经被另一台终端使用" in message(other)
    listing = client.get(SETTINGS).json()["station_codes"]
    assert [(row["id"], row["uses"], row["device_id"]) for row in listing] == [(item["id"], 2, "dev_b_0000001")]
    assert db.one("SELECT device_id FROM devices WHERE station_code = 'ST-B'")["device_id"] == "dev_b_0000001"

    # 为已有终端的工站再发专属码：新电脑接入为同工站的新设备行，不踢掉旧电脑（同工站多机并存）
    _, replacement = station_code(client, "ST-A")
    takeover = enroll(client, station="ST-A", device="dev_a_0000001", code=replacement, name="新电脑")
    assert takeover.status_code == 200, takeover.text
    assert takeover.json()["created"] is True
    assert client.post("/api/v1/handshake", headers=device_headers(old_token),
                       json={"device_id": "dev_old_000001"}).status_code == 200, "同工站旧电脑不受影响"
    rows = audit_rows(db)
    assert rows[-1]["detail"]["via"] == "专属接入码" and rows[-1]["detail"]["replaced"] == ""


def test_used_station_code_binds_only_its_owner_and_coexists_with_other_pcs(hub):
    """专属码仍只归第一次用它的那台 device_id；同工站多台电脑各自接入后不互踢，停用一台不影响其余。"""
    client = hub.client
    _, old_code = station_code(client, "ST-A")
    assert enroll(client, device="dev_old_0000001", code=old_code).status_code == 200
    old_token = enroll(client, device="dev_old_0000001", code=old_code).json()["token"]

    _, new_code = station_code(client, "ST-A")
    new_token = enroll(client, device="dev_new_0000001", code=new_code, name="新电脑").json()["token"]
    assert client.post("/api/v1/handshake", headers=device_headers(old_token),
                       json={"device_id": "dev_old_0000001"}).status_code == 200, "同工站两台终端同时在线"

    # 旧电脑继续用自己的专属码接入：仍换发它自己那一行的 token，不影响新电脑
    again = enroll(client, device="dev_old_0000001", code=old_code)
    assert again.status_code == 200
    assert client.post("/api/v1/handshake", headers=device_headers(old_token),
                       json={"device_id": "dev_old_0000001"}).status_code == 401, "本机重登换发新 token，旧 token 失效"
    assert handshake_response(client, new_token, device="dev_new_0000001")["station_code"] == "ST-A"

    # 管理员按 device_pk 单独停用旧电脑：新电脑照常工作
    rows_st_a = [r for r in device_rows(client) if r["station_code"] == "ST-A" and r["device_id"] == "dev_old_0000001"]
    assert len(rows_st_a) == 1
    pk = rows_st_a[0]["id"]
    assert client.put(f"/api/hub/devices/ST-A/enabled?device_pk={pk}", json={"enabled": False}).status_code == 200
    assert client.post("/api/v1/handshake", headers=device_headers(again.json()["token"]),
                       json={"device_id": "dev_old_0000001"}).status_code == 401
    assert handshake_response(client, new_token, device="dev_new_0000001")["station_code"] == "ST-A"
    assert client.put(f"/api/hub/devices/ST-A/enabled?device_pk={pk}", json={"enabled": True}).status_code == 200


def test_station_code_expires_and_can_be_revoked(hub):
    """专属接入码有有效期、可以作废；过期或作废后 403，列表里看得出来。"""
    client, db = hub.client, hub.db
    item, code = station_code(client, "ST-A", days=7)
    assert item["expires_at"] > item["created_at"]
    db.execute("UPDATE enroll_codes SET expires_at = '2020-01-01T00:00:00.000Z' WHERE id = ?", (item["id"],))
    expired = enroll(client, code=code)
    assert expired.status_code == 403 and "已失效" in message(expired)
    shown = client.get(SETTINGS).json()["station_codes"][0]
    assert shown["expired"] is True and shown["enabled"] is False

    item, code = station_code(client, "ST-A")
    revoked = client.delete(f"{SETTINGS}/codes/{item['id']}")
    assert revoked.status_code == 200 and revoked.json() == {**revoked.json(), "id": item["id"], "enabled": False}
    assert enroll(client, code=code).status_code == 403
    assert client.delete(f"{SETTINGS}/codes/{item['id']}").status_code == 200, "重复作废不出错"
    assert client.delete(f"{SETTINGS}/codes/99999").status_code == 404

    # 有效期的范围；保留字、空编号不能用
    assert client.post(f"{SETTINGS}/codes", json={"station_code": "ST-A", "days": 0}).status_code == 422
    assert client.post(f"{SETTINGS}/codes", json={"station_code": "ST-A", "days": 366}).status_code == 422
    assert client.post(f"{SETTINGS}/codes", json={"station_code": "*"}).status_code == 422
    assert client.post(f"{SETTINGS}/codes", json={"station_code": "  "}).status_code == 422
    set_mode(client, mode="off")
    assert client.post(f"{SETTINGS}/codes", json={"station_code": "ST-A", "days": 365}).status_code == 201
    assert client.get(SETTINGS).json()["mode"] == "code"


def test_regenerating_the_global_code_and_closing_enrollment(hub):
    """重新生成通用接入码后旧码立即作废；关闭自助接入后通用码作废、已接入的终端不受影响。"""
    client, db = hub.client, hub.db
    old = global_code(client)
    assert enroll(client, code=old).status_code == 200
    new = global_code(client)
    assert new != old
    assert "已失效" in message(enroll(client, code=old))
    latest = enroll(client, code=new).json()["token"], "同一台终端重新接入后换发的 token"
    state = client.get(SETTINGS).json()
    assert state["mode"] == "code" and state["global_code"]["uses"] == 1 and state["station_codes"] == []
    assert db.one("SELECT COUNT(*) AS count FROM enroll_codes WHERE scope = 'global' AND enabled = 1")["count"] == 1

    closed = client.delete(SETTINGS)
    assert closed.status_code == 200 and closed.json()["mode"] == "off"
    refused = enroll(client, code=new)
    assert refused.status_code == 403 and "没有开放终端自助接入" in message(refused)
    assert client.get(SETTINGS).json()["global_code"] is None
    assert handshake_response(client, latest[0])["station_code"] == "ST-A", "已接入的终端不受影响"


def test_reset_token_unbinds_the_terminal(hub):
    """管理员重置 token：旧 token 失效、解除设备绑定；之后另一台终端凭通用码也能接入这个工站。"""
    client = hub.client
    code = global_code(client)
    old = enroll(client, code=code).json()
    assert client.post("/api/hub/devices/ST-A/token").json()["device"]["device_id"] == ""
    assert client.post("/api/v1/handshake", headers=device_headers(old["token"]),
                       json={"device_id": "dev_a_0000001"}).status_code == 401
    assert enroll(client, device="dev_a_0000002", code=code).status_code == 200


def test_disabled_terminal_cannot_enroll_by_any_means(hub):
    """停用的终端：开放接入、对的接入码都进不来（403），提示是被停用而不是码不对；重新启用后恢复。"""
    client, db = hub.client, hub.db
    _, code = station_code(client, "ST-A")
    assert enroll(client, code=code).status_code == 200
    assert client.put("/api/hub/devices/ST-A/enabled", json={"enabled": False}).status_code == 200

    set_mode(client, mode="open")
    refused = enroll(client)
    assert refused.status_code == 403 and "已被管理员停用" in message(refused)
    set_mode(client, mode="code")
    refused = enroll(client, code=code)
    assert refused.status_code == 403 and "已被管理员停用" in message(refused)
    # “被停用”是等管理员处理的状态：连试 9 次也不会被限流成 429
    for _ in range(9):
        assert enroll(client, code=code).status_code == 403
    # 操作日志不会被重试刷满：同一终端同一个原因只记了第一条（终端每分钟重试一次，没人管就是一天一千多条）
    assert [row["ok"] for row in audit_rows(db)] == [True, False]
    assert "已被管理员停用" in audit_rows(db)[-1]["detail"]["reason"]

    assert client.put("/api/hub/devices/ST-A/enabled", json={"enabled": True}).status_code == 200
    assert enroll(client, code=code).status_code == 200
    assert [row["ok"] for row in audit_rows(db)] == [True, False, True], "接入成功照常记"

    # 被停用只锁那一台 device_id：同工站另一台新电脑在开放接入下仍能接入；被停用那台自己仍被拒
    target = [r for r in device_rows(client) if r["station_code"] == "ST-A"][0]["id"]
    assert client.put(f"/api/hub/devices/ST-A/enabled?device_pk={target}", json={"enabled": False}).status_code == 200
    set_mode(client, mode="open")
    assert enroll(client, device="dev_a_0000002", name="同工站新电脑").status_code == 200
    assert enroll(client, device="dev_a_0000001").status_code == 403
    assert [row["ok"] for row in audit_rows(db)] == [True, False, True, True, False]
    set_mode(client, mode="code")
    assert enroll(client, device="dev_a_0000002", code=WRONG_CODE).status_code == 403
    assert [row["ok"] for row in audit_rows(db)][-1] is False, "码不对记失败"


def test_rejection_memory_forgets_after_the_window_and_on_success():
    """RejectionMemory：同一终端同一原因在窗口内算“刚记过”；过了窗口、接入成功之后都要重新记。别的终端互不影响。"""
    now = [1000.0]
    memory = RejectionMemory(window=600.0, clock=lambda: now[0])
    assert not memory.seen_recently("dev_a_0000001", "被停用")
    memory.note("dev_a_0000001", "被停用")
    assert memory.seen_recently("dev_a_0000001", "被停用")
    assert not memory.seen_recently("dev_a_0000001", "被占用"), "换了原因要重新记"
    assert not memory.seen_recently("dev_a_0000002", "被停用"), "别的终端互不影响"

    now[0] += 599.0
    assert memory.seen_recently("dev_a_0000001", "被停用")
    now[0] += 1.0
    assert not memory.seen_recently("dev_a_0000001", "被停用"), "过了窗口重新记"

    memory.note("dev_a_0000001", "被停用")
    memory.note("dev_a_0000001", "被占用")
    memory.note("dev_a_0000002", "被停用")
    memory.forget("dev_a_0000001")
    assert not memory.seen_recently("dev_a_0000001", "被停用") and not memory.seen_recently("dev_a_0000001", "被占用")
    assert memory.seen_recently("dev_a_0000002", "被停用"), "只忘掉接入成功的那一台"


def test_terminal_that_changes_its_station_is_moved_between_rows(hub):
    """同一台终端改了工站编号再接入：它自己的那一行更新到新工站（device_id 全库唯一，不遗留旧行）。"""
    client = hub.client
    set_mode(client, mode="open")
    assert enroll(client, station="ST-A", device="dev_a_0000001").status_code == 200
    assert enroll(client, station="ST-B", device="dev_a_0000001").status_code == 200
    listing = devices(client)
    assert set(listing) == {"ST-B"} and listing["ST-B"]["device_id"] == "dev_a_0000001"


def test_enrollments_show_up_in_the_audit_statistics(hub):
    """统计页的「操作日志」里看得到自助接入：按操作、按来源（终端 XX）计数，被拒的进失败排行。"""
    client = hub.client
    code = global_code(client)
    assert enroll(client, code=code).status_code == 200
    assert enroll(client, station="ST-B", device="dev_b_0000001", code=WRONG_CODE).status_code == 403
    stats = client.get("/api/hub/stats/audit", params={"range": "7d"}).json()
    by_action = {row["action"]: row for row in stats["by_action"]}
    assert by_action[ACTION] == {"action": ACTION, "count": 2, "failed": 1}
    assert any("终端 ST-B" in row["username"] and row["action"] == ACTION for row in stats["failures"])
    events = [row for row in stats["events"] if row["action"] == ACTION]
    assert [(row["username"], row["success"]) for row in events] == [("终端 ST-B", False), ("终端 ST-A", True)]


# ---------- 管理接口 ----------


def test_console_settings_are_admin_only_and_never_show_the_code(hub):
    """控制台：查询对所有登录用户开放，改设置只有管理员；明文接入码只在生成时出现一次，库里只有哈希。"""
    client, db, app = hub.client, hub.db, hub.app
    assert TestClient(app).get(SETTINGS).status_code == 401
    assert client.post("/api/auth/users", json={"username": "eng1", "display_name": "工程师", "role": "engineer",
                                                "password": PASSWORD}).status_code == 201
    engineer = TestClient(app)
    assert engineer.post("/api/auth/login", json={"username": "eng1", "password": PASSWORD}).status_code == 200

    code = global_code(client)
    item, exclusive = station_code(client, "ST-A")
    plaintext = {code, exclusive, code.replace("-", ""), exclusive.lower()}
    # 页面能读到的接口里都没有明文；控制台的操作日志里也不能有（中间件会从响应里摘字段）
    for text in (client.get(SETTINGS).text, engineer.get(SETTINGS).text, client.get("/api/hub/devices").text,
                 client.get("/api/hub/audit", params={"limit": 500}).text,
                 client.get("/api/hub/stats/audit", params={"range": "7d"}).text):
        assert not any(value in text for value in plaintext), "明文接入码不能回显"
    stored = [row["code_hash"] for row in db.all("SELECT code_hash FROM enroll_codes")]
    assert len(stored) == 2 and all(len(value) == 64 for value in stored)
    assert not any(value in stored for value in plaintext)

    assert engineer.put(SETTINGS, json={"mode": "open"}).status_code == 403
    assert engineer.post(SETTINGS).status_code == 403
    assert engineer.delete(SETTINGS).status_code == 403
    assert engineer.post(f"{SETTINGS}/codes", json={"station_code": "ST-X"}).status_code == 403
    assert engineer.delete(f"{SETTINGS}/codes/{item['id']}").status_code == 403
    assert client.get(SETTINGS).json()["mode"] == "code", "越权尝试没有改动任何设置"
    assert db.one("SELECT COUNT(*) AS count FROM enroll_codes")["count"] == 2

    assert client.put(SETTINGS, json={"mode": "anything"}).status_code == 422
    assert client.put(SETTINGS, json={}).status_code == 200 and client.get(SETTINGS).json()["mode"] == "code"
    assert client.put(SETTINGS, json={"mode": "off", "discovery": True}).status_code == 200
    state = client.get(SETTINGS).json()
    assert state["mode"] == "off" and state["discovery"] is True and state["discovery_listening"] is False


def test_console_actions_are_logged_with_their_names(hub):
    """控制台上的每次改动都进操作日志，操作名是中文而不是“方法 路径”；工程师的越权尝试也记下。"""
    client, db, app = hub.client, hub.db, hub.app
    item, _ = station_code(client, "ST-A")
    client.put(SETTINGS, json={"mode": "off", "discovery": False})
    client.delete(f"{SETTINGS}/codes/{item['id']}")
    client.post(SETTINGS)
    client.delete(SETTINGS)
    rows = db.all("SELECT action, target, success FROM console_audit WHERE action LIKE '%接入%' ORDER BY id")
    assert [(row["action"], bool(row["success"])) for row in rows] == [
        ("生成专属接入码", True), ("修改终端自助接入设置", True), ("作废接入码", True),
        ("生成通用接入码", True), ("关闭终端自助接入", True),
    ]
    assert "ST-A" in {row["target"] for row in rows}, "生成专属接入码的那条带上工站编号"

    client.post("/api/auth/users", json={"username": "eng1", "display_name": "工程师", "role": "engineer",
                                         "password": PASSWORD})
    engineer = TestClient(app)
    engineer.post("/api/auth/login", json={"username": "eng1", "password": PASSWORD})
    assert engineer.put(SETTINGS, json={"mode": "open"}).status_code == 403
    denied = db.one("SELECT action, target FROM console_audit WHERE username = 'eng1' ORDER BY id DESC")
    assert denied["action"] == "越权访问（已拒绝）" and denied["target"] == "PUT /api/hub/enrollment"


def test_cloud_role_offers_no_enrollment(tmp_path):
    """云端汇总服务：终端自助接入一律 403（终端只连厂内 Hub），也没有控制台的设置接口。"""
    with make_cloud(tmp_path) as (client, ctx):
        refused = enroll(client)
        assert refused.status_code == 403 and "云端汇总服务不接受终端接入" in refused.json()["detail"]
        assert ctx.identity.one("SELECT COUNT(*) AS count FROM devices WHERE station_code != '*'")["count"] == 0
        assert ctx.identity.one("SELECT COUNT(*) AS count FROM enroll_codes")["count"] == 0
        assert client.get(SETTINGS).status_code == 404
        assert client.put(SETTINGS, json={"mode": "open"}).status_code == 404
        assert client.post(f"{SETTINGS}/codes", json={"station_code": "ST-A"}).status_code == 404


def test_old_hub_database_gets_enroll_codes_table(tmp_path):
    """v3 及更早的库没有接入码表：启动时建表并记下新的结构版本；已有的终端不受影响。"""
    database = HubDatabase(tmp_path / "old-hub.db")
    database.initialize()
    with database.session() as connection:
        connection.execute("DROP TABLE enroll_codes")
        connection.execute("INSERT OR REPLACE INTO schema_meta(key, value) VALUES ('schema_version', '3')")
        connection.execute(
            "INSERT INTO devices(station_code, site_code, name, token_hash, created_at) "
            "VALUES ('ST-OLD', 'default', '旧终端', 'x', '2026-01-01T00:00:00.000Z')"
        )
    database.initialize()
    # 结构版本跟当前定义走（在线更新包发布时升到了 v5，别在测试里硬编码具体数字）
    assert database.one("SELECT value FROM schema_meta WHERE key = 'schema_version'")["value"] == str(SCHEMA_VERSION)
    assert database.one("SELECT COUNT(*) AS count FROM enroll_codes")["count"] == 0
    assert database.one("SELECT COUNT(*) AS count FROM devices")["count"] == 1
    assert load_settings(database) == {"mode": "off", "discovery": False}
    assert describe(database)["global_code"] is None
    database.initialize()
    assert describe(database)["mode"] == "off", "重复执行是空操作"


def test_station_codes_are_listed_newest_first(hub):
    """专属接入码按生成的先后倒序列出，页面不用再排序。"""
    client = hub.client
    older, _ = station_code(client, "ST-A")
    newer, _ = station_code(client, "ST-B")
    listing = client.get(SETTINGS).json()["station_codes"]
    assert [row["id"] for row in listing] == [newer["id"], older["id"]]
    assert [row["station_code"] for row in listing] == ["ST-B", "ST-A"]


def test_discovery_switch_is_independent_of_the_enrollment_mode(hub):
    """自动发现开关与接入方式互不影响：关着自助接入也能开自动发现（终端能找到服务端，只是接不进来）。"""
    client = hub.client
    assert set_mode(client, discovery=True)["discovery"] is True
    assert enroll(client).status_code == 403
    assert client.get(SETTINGS).json()["mode"] == "off"
    assert set_mode(client, discovery=False)["discovery"] is False
