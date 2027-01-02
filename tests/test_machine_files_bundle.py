"""内置机器文件目录 machine_files：随包分发、流程相对路径解析、聚合包回退与更新覆盖规则测试。"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import sqlite3
from pathlib import Path
from types import ModuleType

import pytest

import testsystem.protocols as protocols_module
import testsystem.updater as updater_module
from testsystem.protocols import create_protocol

ROOT = Path(__file__).resolve().parents[1]
MACHINE_FILES = ROOT / "machine_files"
AGG_BIN = "firmware-v0.0.14.0.0.10.bin"
AGG_SHA256 = "d06f158ce49bedd4d4c887256be26b0338e4ae7e41f73d472a0c0d448377613a"
LED_NC_NAME = "led-fatigue-test-a1s.nc"


@pytest.fixture(scope="module")
def build() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ts_build_machine_files", ROOT / "packaging" / "build.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_machine_files_source_folder_complete_and_byte_exact() -> None:
    atc_files = [p for p in (MACHINE_FILES / "A1SATC").rglob("*") if p.is_file()]
    qtc_files = [p for p in (MACHINE_FILES / "A1S").rglob("*") if p.is_file()]
    # 01.02：Tests_A1SA / Tests_A1SQ 各新增 TANZHEN.nc 与 led-fatigue-test-a1s.nc（ATC 62→64，QTC 59→61）
    assert len(atc_files) == 64 and len(qtc_files) == 61
    assert not list((MACHINE_FILES / "A1S" / "gcodes" / "Examples" / "Tests").glob("atc-test.nc"))
    assert (MACHINE_FILES / "A1SATC" / "gcodes" / "Examples" / "Tests_A1SA").is_dir()
    assert (MACHINE_FILES / "A1S" / "gcodes" / "Examples" / "Tests_A1SQ").is_dir()
    bundled_led = {}
    for tree, folder in (("A1SATC", "Tests_A1SA"), ("A1S", "Tests_A1SQ")):
        for name in ("TANZHEN.nc", LED_NC_NAME):
            assert (MACHINE_FILES / tree / "gcodes" / "Examples" / folder / name).is_file(), (tree, name)
        bundled_led[tree] = (MACHINE_FILES / tree / "gcodes" / "Examples" / folder / LED_NC_NAME).read_bytes()
    # 两棵源树里的 LED 疲劳 NC 与生成器源文件 data/nc 逐字节一致
    assert bundled_led["A1SATC"] == bundled_led["A1S"] == (ROOT / "data" / "nc" / LED_NC_NAME).read_bytes()

    agg = MACHINE_FILES / AGG_BIN
    assert agg.is_file()
    raw = agg.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == AGG_SHA256
    assert raw[:4] == b"\xee\x73\x51\x4d"
    assert protocols_module._bundled_machine_files_dir() == MACHINE_FILES

    gitattributes = (ROOT / ".gitattributes").read_text(encoding="utf-8")
    assert "machine_files/** -text" in gitattributes


def test_machine_files_relative_resolution_and_sim_upload(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(protocols_module, "data_dir", lambda: tmp_path / "empty_data")
    sample_rel = "A1SATC/config.txt"
    expected_bytes = (MACHINE_FILES / sample_rel).read_bytes()
    resolved = protocols_module.CarveraProtocol._resolve_local_existing_file(f"machine_files/{sample_rel}", "nc")
    assert resolved == MACHINE_FILES / sample_rel

    md5_rel = next(
        p.relative_to(MACHINE_FILES).as_posix()
        for p in (MACHINE_FILES / "A1SATC" / "gcodes" / ".md5").rglob("*")
        if p.is_file()
    )
    md5_bytes = (MACHINE_FILES / md5_rel).read_bytes()
    assert protocols_module.CarveraProtocol._resolve_local_existing_file(
        f"E:/A1SATC/{md5_rel[len('A1SATC/'):]}", "nc",
    ) == MACHINE_FILES / md5_rel

    p = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 2000})
    p.connect()
    try:
        res = p.execute("upload_file", {
            "path": f"/sd/{md5_rel}", "local_path": f"machine_files/{md5_rel}",
            "skip_same": True, "verify_md5": True, "timeout_ms": 3000,
        })
        assert res["device_md5"] == hashlib.md5(md5_bytes).hexdigest()
        assert p._io.device.files[f"/sd/{md5_rel}"] == md5_bytes

        res_cfg = p.execute("upload_file", {
            "path": f"/sd/{sample_rel}", "local_path": f"machine_files/{sample_rel}",
            "skip_same": True, "verify_md5": True, "timeout_ms": 3000,
        })
        assert res_cfg["device_md5"] == hashlib.md5(expected_bytes).hexdigest()
    finally:
        p.close()


def _upload_asserts(step: dict) -> tuple[dict[str, str], dict[str, int]]:
    md5_map: dict[str, str] = {}
    size_map: dict[str, int] = {}
    for a in step.get("actions") or []:
        act = str(a.get("actual") or "")
        if act.startswith("${sd_u") and act.endswith(".device_md5}"):
            var = act[2:-len(".device_md5}")]
            md5_map[var] = str(a["expected"])
        elif act.startswith("sd_u") and act.endswith(".size"):
            size_map[act[:-5]] = int(a["expected"])
    return md5_map, size_map


def _check_flow_uploads(flow: dict, expected_count: int, root_prefix: str) -> None:
    upload_steps = [
        s for s in flow["steps"]
        if s.get("type", "test") == "test" and str(s.get("id", "")).startswith("mk1_sd_sync_")
    ]
    count = 0
    seen_paths = set()
    for st in upload_steps:
        md5_map, size_map = _upload_asserts(st)
        for a in st["actions"]:
            if a.get("operation") != "upload_file":
                continue
            params = a["params"]
            lp = params["local_path"]
            var = a["save_as"]
            assert lp.startswith(f"{root_prefix}/"), lp
            assert lp not in seen_paths
            seen_paths.add(lp)
            src = protocols_module.CarveraProtocol._resolve_local_existing_file(lp, "nc")
            assert src.is_file(), lp
            content = src.read_bytes()
            assert hashlib.md5(content).hexdigest() == md5_map[var], lp
            assert len(content) == size_map[var], lp
            assert params["path"] == "/sd/" + lp.split("/", 2)[2]
            count += 1
    assert count == expected_count, (flow.get("name"), count)

    fw = next(s for s in flow["steps"] if s.get("id") == "mk1_fw_upgrade")
    fw_exec = next(a for a in fw["actions"] if a.get("operation") == "firmware_upgrade")
    pkg_param = fw_exec["params"]["package_path"]
    assert pkg_param == f"machine_files/{AGG_BIN}"
    resolved_pkg = protocols_module.CarveraProtocol._resolve_local_existing_file(
        pkg_param, Path("firmware") / "packages",
    )
    assert resolved_pkg.is_file() and resolved_pkg.read_bytes() == (MACHINE_FILES / AGG_BIN).read_bytes()


def _check_led_play_uses_synced_bundled_nc(flow: dict, root_prefix: str, folder: str) -> None:
    """LED 疲劳 play 必须指向 TF 卡同步步骤已按 MD5 核对上传的包内 Tests_A1Sx 文件（不写开发机绝对路径）。"""
    rel = f"gcodes/Examples/{folder}/{LED_NC_NAME}"
    step = next(s for s in flow["steps"] if s.get("id") == "mk2_led_fatigue")
    play = next(a["params"] for a in step["actions"] if a.get("operation") == "play")
    assert play["path"] == f"/sd/{rel}", play
    assert play["local_path"] == f"{root_prefix}/{rel}", play
    synced = {
        a["params"]["path"]
        for s in flow["steps"] if str(s.get("id", "")).startswith("mk1_sd_sync_")
        for a in s.get("actions") or [] if a.get("operation") == "upload_file"
    }
    assert play["path"] in synced, "LED 疲劳 NC 不在 TF 卡同步清单里"
    assert not str(play["local_path"]).replace("\\", "/").startswith(("C:/", "D:/"))


def test_repo_flows_and_seed_db_use_bundled_machine_files() -> None:
    atc_json = json.loads((ROOT / "data" / "Makera A1S ATC机型整机功能初测.json").read_text(encoding="utf-8"))
    atc_auto_json = json.loads((ROOT / "data" / "Makera A1S ATC机型整机功能初测_自动装刀高亮版.json").read_text(encoding="utf-8"))
    qtc_json = json.loads((ROOT / "data" / "Makera A1S QTC机型整机功能初测.json").read_text(encoding="utf-8"))
    _check_flow_uploads(atc_json, 64, "machine_files/A1SATC")
    _check_flow_uploads(atc_auto_json, 64, "machine_files/A1SATC")
    _check_flow_uploads(qtc_json, 61, "machine_files/A1S")
    _check_led_play_uses_synced_bundled_nc(atc_json, "machine_files/A1SATC", "Tests_A1SA")
    _check_led_play_uses_synced_bundled_nc(atc_auto_json, "machine_files/A1SATC", "Tests_A1SA")
    _check_led_play_uses_synced_bundled_nc(qtc_json, "machine_files/A1S", "Tests_A1SQ")

    conn = sqlite3.connect(f"file:{ROOT / 'src' / 'data' / 'testsystem.db'}?mode=ro", uri=True)
    try:
        row23 = conn.execute("SELECT definition_json FROM scripts WHERE id = 23").fetchone()
        row29 = conn.execute("SELECT definition_json FROM scripts WHERE name = 'Makera A1S QTC机型整机功能初测'").fetchone()
    finally:
        conn.close()
    assert row23 and row29
    assert json.loads(row23[0]) == atc_json
    assert json.loads(row29[0]) == qtc_json


def test_firmware_upgrade_falls_back_to_bundled_aggregate_package(monkeypatch) -> None:
    from testsystem.flasher import FlashError

    monkeypatch.setattr("testsystem.flasher.find_firmware", lambda ref: (_ for _ in ()).throw(FlashError("未登记")))
    p = create_protocol("carvera", {"transport": "simulator", "timeout_ms": 2000})
    monkeypatch.setattr(p, "_io", None, raising=False)
    monkeypatch.setattr(p, "_execute", lambda op, *a, **kw: "0.0.14.0.0.10" if op == "version" else {})
    ok_res = p._firmware_upgrade({
        "target_version": "0.0.14.0.0.10",
        "firmware": f"{AGG_BIN}@0.0.14.0.0.10",
        "package_path": f"machine_files/{AGG_BIN}",
        "timeout_ms": 60000,
    })
    assert ok_res["ok"] is True and ok_res["upgraded"] is False

    miss_res = p._firmware_upgrade({
        "target_version": "0.0.14.0.0.10",
        "firmware": f"{AGG_BIN}@0.0.14.0.0.10",
        "package_path": "machine_files/not-exist.bin",
        "timeout_ms": 60000,
    })
    assert miss_res["ok"] is False and "聚合包" in miss_res["summary"]


def test_updater_and_build_rules_keep_machine_files_in_update_package(build: ModuleType, tmp_path, monkeypatch) -> None:
    for entry in (
        f"testsystem/_internal/testsystem/machine_files/{AGG_BIN}",
        "testsystem/_internal/testsystem/machine_files/A1SATC/config.txt",
        "testsystem/_internal/testsystem/machine_files/A1S/config.txt",
    ):
        assert updater_module._skip_entry(entry) is False, entry

    fake_root = tmp_path / "repo"
    src_mf = fake_root / "machine_files"
    (src_mf / "A1SATC").mkdir(parents=True)
    (src_mf / "A1S").mkdir(parents=True)
    (src_mf / "A1SATC" / "config.txt").write_text("atc", encoding="utf-8")
    (src_mf / "A1S" / "config.txt").write_text("qtc", encoding="utf-8")
    (src_mf / AGG_BIN).write_bytes(b"\xee\x73\x51\x4d" + b"\x00" * 64)
    monkeypatch.setattr(build, "ROOT", fake_root)

    release = tmp_path / "pkg"
    dst_mf = release / "testsystem" / "_internal" / "testsystem" / "machine_files"
    shutil.copytree(src_mf, dst_mf)
    build.verify_bundled_machine_files(release)

    (dst_mf / AGG_BIN).unlink()
    with pytest.raises(SystemExit, match="machine_files"):
        build.verify_bundled_machine_files(release)

    spec_text = (ROOT / "packaging" / "testsystem.spec").read_text(encoding="utf-8")
    assert '"testsystem/machine_files"' in spec_text and '"machine_files"' in spec_text
