"""上线清单必须能识别错误设置、重复设备和同版本不同内容。"""
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from runpy import run_path

import pytest

audit = run_path(str(Path(__file__).resolve().parents[1] / "tools" / "line_preflight.py"))["audit"]


@pytest.fixture()
def ready():
    flow = {"version": 3, "station_code": "A", "product_model": "M"}
    pc = {"station": "A", "device_id": "pc1", "flows": ["u"], "mes_endpoint": "http://mes"}
    plan = {"hub": "http://hub", "flows": {"u": flow}, "terminals": [pc, {**pc, "device_id": "pc2"}]}
    snapshot = {
        "status": {"config": {"url": "http://hub", "enabled": True, "has_token": True, "interval_seconds": 10},
                   "device_id": "pc1", "station_code": "A", "debug_mode": False,
                   "last_success_at": datetime.now(UTC).isoformat(), "last_error": "", "pending_total": 0,
                   "conflicts": 0, "errors": 0, "master_cursor": 1, "latest_revision": 1},
        "settings": {"station_id": "A", "sn_hub_guard": True, "sn_offline_policy": "forbid", "auto_upload": True},
        "mes": {"endpoint": "http://mes", "repeat_test_guard": {"enabled": True}},
        "scripts": [{**flow, "enabled": True, "uid": "u", "definition": {"name": "flow"}}],
    }
    other = deepcopy(snapshot)
    other["status"]["device_id"] = "pc2"
    assert audit(plan, [snapshot, other]) == []
    return plan, [snapshot, other]


@pytest.mark.parametrize(("section", "field", "invalid"), [
    ("settings", "auto_upload", False), ("settings", "sn_offline_policy", "local"),
    ("settings", "sn_hub_guard", False), ("status", "station_code", "B"),
    ("status", "device_id", "pc1"), ("status", "pending_total", 1),
    ("status", "last_success_at", "2020-01-01T00:00:00Z"), ("status", "conflicts", 1),
    ("status", "debug_mode", True), ("status", "latest_revision", 2),
    ("mes", "endpoint", "http://wrong"), ("mes", "repeat_test_guard", {"enabled": False}),
])
def test_configuration_mismatch(ready, section, field, invalid):
    plan, rows = ready
    rows[1][section][field] = invalid
    assert audit(plan, rows)


def test_missing_device_or_different_definition(ready):
    plan, rows = ready
    assert audit(plan, rows[:1])
    rows[1]["scripts"][0]["definition"]["name"] = "changed"
    assert audit(plan, rows)

