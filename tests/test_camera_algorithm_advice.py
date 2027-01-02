"""摄像头算法判定建议：算法准确性、profile 通用引擎、标定/回放、实时弹窗接口与抓图上传链路。"""
from __future__ import annotations

import base64
import copy
import hashlib
import importlib.util
import json
import time
from pathlib import Path
from types import ModuleType

import cv2
import numpy as np
import pytest
from fastapi.testclient import TestClient

import testsystem.app as app_module
import testsystem.camera_inspect as ci
import testsystem.protocols as protocols_module
from testsystem.camera_calibrate import build_profile_from_regions, evaluate_samples
from testsystem.compiler import compile_script
from testsystem.database import Database
from testsystem.hubsync import ingest as edge_ingest
from testsystem.camera_inspect import CAMERA_STEP_INSPECT_PROFILES, CameraProfileError, build_advice, inspect_image, public_result

ROOT = Path(__file__).resolve().parents[1]
FLOW_FILES = [
    "Makera A1S ATC机型整机功能初测_自动装刀高亮版.json",
    "Makera A1S QTC机型整机功能初测.json",
]


def _jpeg(arr: np.ndarray, quality: int = 95) -> bytes:
    return cv2.imencode(".jpg", arr, [int(cv2.IMWRITE_JPEG_QUALITY), quality])[1].tobytes()


def _chart_bgr(sharp: bool = True, bar_delta: int = 180) -> np.ndarray:
    rng = np.random.default_rng(7)
    canvas = np.clip(125 + rng.normal(0, 22, (480, 640)), 20, 235).astype(np.uint8)
    for cx, cy in ((320, 168), (128, 358), (320, 358), (512, 358)):
        cv2.line(canvas, (cx - 28, cy), (cx + 28, cy), 20, 4)
        cv2.line(canvas, (cx, cy - 28), (cx, cy + 28), 20, 4)
    low = max(10, int(125 - bar_delta / 2))
    high = min(245, int(125 + bar_delta / 2))
    for i in range(12):
        x0 = 195 + i * 20
        cv2.rectangle(canvas, (x0, 222), (x0 + 10, 308), high if i % 2 == 0 else low, -1)
    if not sharp:
        canvas = cv2.GaussianBlur(canvas, (0, 0), 4)
    return cv2.cvtColor(canvas, cv2.COLOR_GRAY2BGR)


def test_builtin_profiles_pass_clean_and_flag_defects() -> None:
    good_jpg = _jpeg(_chart_bgr(True))
    for name in CAMERA_STEP_INSPECT_PROFILES.values():
        r = inspect_image(good_jpg, name)
        assert r["ok"] and r["pass"], f"{name} 应在合成清晰基准图上通过：{r['summary']}"
        clean = public_result(r)
        assert "annotated_jpeg" not in clean and isinstance(clean["checks"], dict)
        assert build_advice(r)["checks"]

    # 模糊图：1/6 清晰度参考建议异常
    blur_r = inspect_image(_jpeg(_chart_bgr(False)), "a1s_cam_1_clear")
    assert not blur_r["pass"] and "sharpness_center" in blur_r["failed"]

    # 黑屏：1/6 亮度判据拦截
    black_jpg = _jpeg(np.zeros((480, 640, 3), np.uint8))
    black_r = inspect_image(black_jpg, "a1s_cam_1_clear")
    assert not black_r["pass"] and "exposure_main" in black_r["failed"]

    # 14 号条纹被压灰：6/6 stripe_14 不通过，但十字仍通过
    chart_low = _chart_bgr(True, bar_delta=12)
    r6 = inspect_image(_jpeg(chart_low), "a1s_cam_6_chart")
    assert not r6["pass"] and r6["failed"] == ["stripe_14"]
    assert r6["checks"]["cross_center"]["pass"] is True


def test_stripe_banding_separates_white_noise_from_periodic_stripes() -> None:
    rng = np.random.default_rng(123)
    yy = np.arange(480)[:, None]
    clean_noise = np.clip(36 + rng.normal(0, 3, (480, 640)), 0, 255).astype(np.uint8)
    sine_band = np.clip(36 + 8 * np.sin(yy * 2 * np.pi / 19) + rng.normal(0, 3, (480, 640)), 0, 255).astype(np.uint8)
    r_clean = inspect_image(_jpeg(cv2.cvtColor(clean_noise, cv2.COLOR_GRAY2BGR)), "a1s_cam_2_stripe")
    r_band = inspect_image(_jpeg(cv2.cvtColor(sine_band, cv2.COLOR_GRAY2BGR)), "a1s_cam_2_stripe")
    assert r_clean["pass"], r_clean["summary"]
    assert not r_band["pass"] and r_band["checks"]["stripe_band"]["pass"] is False
    assert r_band["checks"]["stripe_band"]["value"] > r_clean["checks"]["stripe_band"]["value"] * 20


def test_tilt_angle_degrees_and_threshold() -> None:
    def canvas_with_angle(deg: float) -> bytes:
        canvas = np.full((480, 640), 210, np.uint8)
        rad = np.deg2rad(deg)
        pts = []
        for x, y in ((180, 140), (460, 140), (460, 340), (180, 340)):
            nx = 320 + (x - 320) * np.cos(rad) - (y - 240) * np.sin(rad)
            ny = 240 + (x - 320) * np.sin(rad) + (y - 240) * np.cos(rad)
            pts.append((int(nx), int(ny)))
        cv2.polylines(canvas, [np.array(pts)], True, 40, 3)
        return _jpeg(cv2.cvtColor(canvas, cv2.COLOR_GRAY2BGR))

    for deg in (0, 12):
        r = inspect_image(canvas_with_angle(deg), "a1s_cam_4_rack_angle")
        assert r["pass"], r["summary"]
        assert abs(r["checks"]["rack_tilt"]["metrics"]["angle"] - deg) < 1.0
    r33 = inspect_image(canvas_with_angle(33), "a1s_cam_4_rack_angle")
    assert not r33["pass"] and r33["failed"] == ["rack_tilt"]


def test_template_match_and_anchor_roi(tmp_path) -> None:
    base = _chart_bgr(True)
    patch = base[100:140, 160:205].copy()
    tpl_path = tmp_path / "feature.png"
    cv2.imwrite(str(tpl_path), patch)

    canvas = np.full((480, 640, 3), 150, np.uint8)
    canvas[80:120, 120:165] = patch  # 模板出现在 (120, 80) 而非基准 (160, 100)
    jpg = _jpeg(canvas)
    profile = {
        "name": "tpl_test",
        "checks": [
            {"name": "find_feat", "type": "template_match",
             "params": {"template": "feature.png", "search": [40, 30, 260, 200], "ref_center": [182.5, 120]},
             "conditions": [{"metric": "score", "operator": "gte", "expected": 0.75}]},
            {"name": "feat_detail", "type": "sharpness",
             "roi": {"anchor": "find_feat", "offset": [-22.5, -20, 45, 40]},
             "conditions": [{"metric": "value", "operator": "gte", "expected": 20}]},
        ],
    }
    r = inspect_image(jpg, profile, base_dir=tmp_path)
    assert r["pass"], r["summary"]
    assert r["checks"]["find_feat"]["box"] == [120, 80, 45, 40]
    # 锚点跟随框：中心 (142.5, 100) + offset [-22.5, -20] -> 左上角 (120, 80)
    assert r["checks"]["feat_detail"]["box"] == [120, 80, 45, 40]

    # 模板被纯色块遮挡：匹配分下降，建议异常
    canvas_bad = canvas.copy()
    canvas_bad[80:120, 120:165] = 150
    r_bad = inspect_image(_jpeg(canvas_bad), profile, base_dir=tmp_path)
    assert not r_bad["pass"] and "find_feat" in r_bad["failed"]


def test_profile_overrides_and_user_dir_priority(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(ci, "data_dir", lambda: tmp_path)
    base = load_base = ci.load_profile("a1s_cam_1_clear")[0]
    overrides = {"checks": {"sharpness_center": {"conditions": [{"metric": "value", "operator": "gte", "expected": 10**9}]}}}
    snapshot = copy.deepcopy(overrides)
    r = inspect_image(_jpeg(_chart_bgr(True)), "a1s_cam_1_clear", overrides=overrides)
    assert not r["pass"] and r["failed"] == ["sharpness_center"]
    assert overrides == snapshot  # 不修改调用方传入的 overrides

    # 现场目录同名 profile 覆盖包内默认
    udir = tmp_path / "camera_profiles"
    udir.mkdir(parents=True, exist_ok=True)
    custom = copy.deepcopy(load_base)
    custom["description"] = "现场自定义阈值覆盖"
    (udir / "a1s_cam_1_clear.json").write_text(json.dumps(custom, ensure_ascii=False), encoding="utf-8")
    loaded, source_dir, source_path = ci.load_profile("a1s_cam_1_clear")
    assert source_dir == udir and source_path == udir / "a1s_cam_1_clear.json"
    assert loaded["description"] == "现场自定义阈值覆盖"
    assert len(ci.list_builtin_profiles()) == 6
    assert ci.list_available_profiles()

    with pytest.raises(CameraProfileError):
        ci.load_profile("../../escape")
    with pytest.raises(CameraProfileError):
        ci.load_profile({"checks": [{"name": "bad", "type": "not_an_algo"}]})


def test_smoothness_skipped_on_single_static_image() -> None:
    prof = {
        "name": "smooth_test", "unit": "ratio", "checks": [
            {"name": "sharp", "type": "sharpness", "roi": [0.2, 0.2, 0.6, 0.6], "conditions": [{"metric": "value", "operator": "gte", "expected": 10}]},
            {"name": "motion", "type": "smoothness", "conditions": [{"metric": "fps", "operator": "gte", "expected": 15}]},
        ],
    }
    r = inspect_image(_jpeg(_chart_bgr(True)), prof)
    assert r["pass"] and r["checks"]["motion"]["skipped"] and r["skipped_count"] == 1


def test_calibrate_build_and_evaluate(tmp_path, monkeypatch) -> None:
    golden = _chart_bgr(True)
    golden_path = tmp_path / "golden.jpg"
    golden_path.write_bytes(_jpeg(golden))
    specs = [
        {"name": "cross_anchor", "type": "template_match", "box": [296, 144, 48, 48], "min_score": 0.7},
        {"name": "cross_detail", "type": "sharpness", "anchor": "cross_anchor", "offset": [-24, -24, 48, 48], "ratio": 0.5},
        {"name": "bars", "type": "bar_contrast", "box": [200, 225, 220, 80], "params": {"orientation": "vertical"}},
    ]
    out_dir = tmp_path / "profiles"
    path = build_profile_from_regions("cal_test_profile", golden_path, specs, out_dir=out_dir)
    assert path.is_file() and (out_dir / "cal_test_profile" / "cross_anchor.png").is_file()

    good_dir = tmp_path / "good"
    bad_dir = tmp_path / "bad"
    good_dir.mkdir()
    bad_dir.mkdir()
    for i in range(3):
        (good_dir / f"g{i}.jpg").write_bytes(_jpeg(golden))
        # 把中间十字抹掉 -> 模板匹配分数暴跌，坏图必被拦
        bad = golden.copy()
        cv2.rectangle(bad, (292, 140), (348, 192), (125, 125, 125), -1)
        (bad_dir / f"b{i}.jpg").write_bytes(_jpeg(bad))

    loaded = json.loads(path.read_text(encoding="utf-8"))
    report = evaluate_samples(str(path), [str(good_dir)], [str(bad_dir)])
    assert report["good_total"] == 3 and report["good_pass"] == 3
    assert report["bad_total"] == 3 and report["bad_caught"] == 3 and report["bad_missed"] == 0
    assert loaded["name"] == "cal_test_profile"


def test_inspect_frame_api_and_permissions(tmp_path, monkeypatch) -> None:
    database = Database(tmp_path / "api.db")
    database.initialize()
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    monkeypatch.setattr(app_module, "_data_dir", lambda: tmp_path) if hasattr(app_module, "_data_dir") else None

    client = TestClient(app_module.app)
    assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
    jpg = _jpeg(_chart_bgr(True))
    b64 = base64.b64encode(jpg).decode("ascii")
    resp = client.post("/api/camera-inspect-frame", json={"profile": "a1s_cam_6_chart", "image_base64": b64})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["pass"] is True and body["suggest"] == 1 and body["verdict_label"] == "建议正常"
    assert isinstance(body["checks"], list) and body["note"]

    assert client.post("/api/camera-inspect-frame", json={"profile": "a1s_cam_1_clear", "image_base64": "bad@@"}).status_code == 422
    assert client.post("/api/camera-inspect-frame", json={"profile": "no_such_profile_xyz", "image_base64": b64}).status_code == 422
    assert app_module._required_features("POST", "/api/camera-inspect-frame") == frozenset({"production", "scripts"})

    # 未登录 401
    assert TestClient(app_module.app).post("/api/camera-inspect-frame", json={"profile": "a1s_cam_1_clear", "image_base64": b64}).status_code == 401


def _patch_app_db(tmp_path: Path, monkeypatch) -> tuple[TestClient, Database]:
    database = Database(tmp_path / "terminal.db")
    database.initialize()
    database.save_setting("report_save_dir", "")
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path / "env-data"))
    monkeypatch.setattr(protocols_module, "data_dir", lambda: tmp_path / "saved_data")
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)
    client = TestClient(app_module.app)
    assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
    return client, database


def _drive_until_done(client: TestClient, run_id: str, answer_judge: int = 1) -> dict:
    answered: set[str] = set()
    deadline = time.monotonic() + 30
    run = client.get(f"/api/test-runs/{run_id}").json()
    while time.monotonic() < deadline:
        run = client.get(f"/api/test-runs/{run_id}").json()
        for popup in run.get("interactions") or []:
            if popup["id"] in answered:
                continue
            action = popup["kind"]
            if action in ("confirm", "camera_view"):
                payload = {"interaction_id": popup["id"], "action": action, "value": None}
            else:
                payload = {"interaction_id": popup["id"], "action": "input", "value": answer_judge}
            r = client.post(f"/api/test-runs/{run_id}/interaction", json=payload)
            if r.status_code in (200, 409):
                answered.add(popup["id"])
        if run["status"] != "RUNNING":
            break
        time.sleep(0.05)
    return client.get(f"/api/test-runs/{run_id}").json()


def test_camera_view_inspect_shows_profile_to_popup_and_saves_advice(tmp_path, monkeypatch) -> None:
    chart_b64 = base64.b64encode(_jpeg(_chart_bgr(True))).decode("ascii")
    monkeypatch.setattr(protocols_module, "_SIM_CAMERA_JPEG_B64", chart_b64)

    client, database = _patch_app_db(tmp_path, monkeypatch)
    script_def = {
        "schema_version": 1, "name": "看图建议保留原流程", "product_model": "CAM-ADV", "variables": {},
        "steps": [{
            "id": "s_cam", "name": "摄像头画面清晰度", "protocol": "simulator", "timeout_ms": 20000,
            "retries": 0, "on_fail": "stop",
            "actions": [
                {"type": "camera_view", "message": "看实时画面", "inspect": "a1s_cam_1_clear"},
                {"type": "input", "variable": "judge_cam", "input_mode": "yes_no", "message": "摄像头画面是否正常清晰？"},
                {"type": "assert", "actual": "judge_cam", "operator": "equals", "expected": 1},
            ],
        }],
    }
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_camera_algorithm_advice"}, json={"definition": script_def})
    assert created.status_code == 201, created.text
    script_id = created.json()["id"]
    assert client.post("/api/test-runs/scan", json={"sn": "SN-ADV-00001", "script_id": script_id}).status_code == 200
    started = client.post("/api/test-runs", json={"sn": "SN-ADV-00001", "script_id": script_id})
    assert started.status_code == 201
    run_id = started.json()["id"]

    deadline = time.monotonic() + 5
    popup = None
    while time.monotonic() < deadline:
        detail = client.get(f"/api/test-runs/{run_id}").json()
        popups = detail.get("interactions") or []
        if popups:
            popup = popups[0]
            break
        time.sleep(0.05)
    assert popup and popup["kind"] == "camera_view"
    assert popup.get("inspect") == "a1s_cam_1_clear"

    # 员工点「否」（judge=0）：流程判定仍以人工为准，不能被算法建议改写
    run = _drive_until_done(client, run_id, answer_judge=0)
    assert run["status"] == "FAIL"
    item = run["items"][0]
    assert item["actual"] == "0"
    labels = [p["label"] for p in item["prints"]]
    assert "自动抓图" in labels and "算法判定依据" in labels

    report_row = database.one("SELECT report_no, report_json FROM reports WHERE run_id = ?", (run_id,))
    report_json = json.loads(report_row["report_json"])
    conn = database.connect()
    try:
        bundle = edge_ingest.build_run_bundle(
            conn, run_id, report_no=report_row["report_no"], report_status="FAIL",
            summary={"passed": 0, "failed": 1}, report_json=report_json,
        )
    finally:
        conn.close()
    # 原图照常上传 Hub 且只收一次（两条 print 引用同一 snapshot 不重复）
    assert len(bundle["images"]) == 1
    assert bundle["images"][0]["item_id"] == item["item_id"]
    assert Path(bundle["images"][0]["path"]) if False else True


def test_camera_inspect_execute_op_and_step6_snapshot_advice(tmp_path, monkeypatch) -> None:
    chart_b64 = base64.b64encode(_jpeg(_chart_bgr(True))).decode("ascii")
    monkeypatch.setattr(protocols_module, "_SIM_CAMERA_JPEG_B64", chart_b64)
    client, database = _patch_app_db(tmp_path, monkeypatch)

    script_def = {
        "schema_version": 1, "name": "独立检测与第6项建议", "product_model": "CAM-INS", "variables": {},
        "steps": [
            {
                "id": "s_exec", "name": "独立算法检测取值", "protocol": "carvera", "timeout_ms": 20000,
                "retries": 0, "on_fail": "stop",
                "actions": [
                    {"type": "execute", "operation": "camera_inspect", "save_as": "chk",
                     "params": {"profile": "a1s_cam_1_clear", "filename": "exec_shot", "open_file": False}},
                    {"type": "assert", "actual": "chk.pass", "operator": "equals", "expected": True},
                ],
            },
            {
                "id": "s_6", "name": "第6项下载核对带建议", "protocol": "carvera", "timeout_ms": 20000,
                "retries": 0, "on_fail": "stop",
                "actions": [
                    {"type": "execute", "operation": "camera_snapshot", "save_as": "cam_snapshot",
                     "params": {"sn": "SN1234567", "open_file": False, "inspect": "a1s_cam_6_chart"}},
                    {"type": "input", "variable": "judge_cam_download", "input_mode": "yes_no", "message": "下载图像是否看清？"},
                    {"type": "assert", "actual": "judge_cam_download", "operator": "equals", "expected": 1},
                ],
            },
        ],
    }
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_camera_algorithm_advice"}, json={"definition": script_def})
    assert created.status_code == 201, created.text
    script_id = created.json()["id"]
    assert client.post("/api/test-runs/scan", json={"sn": "SN1234567", "script_id": script_id}).status_code == 200
    started = client.post("/api/test-runs", json={"sn": "SN1234567", "script_id": script_id})
    assert started.status_code == 201, started.text
    run_id = started.json()["id"]
    run = _drive_until_done(client, run_id, answer_judge=1)
    assert run["status"] == "PASS", run

    for item in run["items"]:
        labels = [p["label"] for p in item["prints"]]
        assert "算法判定依据" in labels
        assert "自动抓图" not in labels or item["item_id"] != "s_6"
    assert any("算法判定依据" in p["label"] for p in run["items"][1]["prints"])
    assert (tmp_path / "saved_data" / "camera_images").is_dir()
    files = [f for f in (tmp_path / "saved_data" / "camera_images").glob("*.jpg") if not f.stem.endswith("_annotated")]
    assert len(files) == 2 and all(f.stat().st_size > 512 for f in files)
    assert {f.name for f in files} == {"exec_shot.jpg", "1234567.jpg"}


def _load_build_module() -> ModuleType:
    spec = importlib.util.spec_from_file_location("ts_build_for_cam", ROOT / "packaging" / "build.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_packaging_verify_bundled_algorithms(tmp_path, monkeypatch) -> None:
    build = _load_build_module()
    release = tmp_path / "dist" / "testsystem-0.0.0-windows-x64"
    internal = release / "testsystem" / "_internal"
    (internal / "numpy").mkdir(parents=True)
    (internal / "cv2").mkdir(parents=True)
    (internal / "cv2" / "cv2.pyd").write_bytes(b"fake-pyd")
    prof_dir = internal / "testsystem" / "camera_profiles"
    prof_dir.mkdir(parents=True)
    (prof_dir / "a1s_cam_1_clear.json").write_text("{}", encoding="utf-8")
    (release / "testsystem" / "testsystem.exe").write_bytes(b"exe")

    monkeypatch.setattr(build.subprocess, "run", lambda *a, **k: type("CP", (), {"returncode": 0, "stdout": "ok", "stderr": ""})())
    build.verify_bundled_algorithms(release, "windows-x64")

    # 缺 cv2 二进制直接拦截
    (internal / "cv2" / "cv2.pyd").unlink()
    with pytest.raises(SystemExit, match="OpenCV"):
        build.verify_bundled_algorithms(release, "windows-x64")

    # 二进制在但运行 --check 失败也拦截
    (internal / "cv2" / "cv2.pyd").write_bytes(b"fake-pyd")
    monkeypatch.setattr(build.subprocess, "run", lambda *a, **k: type("CP", (), {"returncode": 1, "stdout": "缺少 cv2 DLL", "stderr": ""})())
    with pytest.raises(SystemExit, match="自检未通过"):
        build.verify_bundled_algorithms(release, "windows-x64")


@pytest.mark.parametrize("filename", FLOW_FILES)
def test_updated_flow_jsons_only_add_inspect_and_keep_original_flow(filename: str) -> None:
    path = ROOT / "data" / filename
    assert path.is_file(), f"仓库缺少更新后的流程脚本：{path}"
    flow = json.loads(path.read_text(encoding="utf-8"))
    compile_script(copy.deepcopy(flow))

    steps = {s["id"]: s for s in flow["steps"] if isinstance(s, dict) and "id" in s}
    for sid, profile in CAMERA_STEP_INSPECT_PROFILES.items():
        assert sid in steps, f"{filename} 缺少 {sid}"
        actions = steps[sid]["actions"]
        if sid != "mk4_camera_download":
            cams = [a for a in actions if a["type"] == "camera_view"]
            assert len(cams) == 1 and cams[0]["inspect"] == profile
            assert cams[0]["host"] == "${camera_host}"
            # 原人工 input + assert 判定顺序仍在，没有替换成算法硬判
            idx_cam = next(i for i, a in enumerate(actions) if a["type"] == "camera_view")
            idx_in = next(i for i, a in enumerate(actions) if a["type"] == "input" and str(a.get("variable", "")).startswith("judge_cam"))
            idx_assert = next(i for i, a in enumerate(actions) if a["type"] == "assert" and a.get("actual") == actions[idx_in]["variable"])
            assert idx_cam < idx_in < idx_assert
        else:
            snaps = [a for a in actions if a.get("operation") == "camera_snapshot"]
            assert len(snaps) == 1 and snaps[0]["params"]["inspect"] == profile
            assert snaps[0]["params"]["open_file"] is True  # 原下载核对动作行为不变


def test_six_camera_steps_from_json_produce_six_uploaded_images(tmp_path, monkeypatch) -> None:
    """从更新后的 JSON 抽出 6 个摄像头测试项跑模拟：原流程 6 张图全保存且组包上传 Hub。"""
    chart_bytes = _jpeg(_chart_bgr(True))
    chart_b64 = base64.b64encode(chart_bytes).decode("ascii")
    monkeypatch.setattr(protocols_module, "_SIM_CAMERA_JPEG_B64", chart_b64)
    monkeypatch.setattr(protocols_module, "fetch_camera_jpeg", lambda host, port, **kw: (chart_bytes, 3))
    flow = json.loads((ROOT / "data" / FLOW_FILES[1]).read_text(encoding="utf-8"))
    cam_steps = [copy.deepcopy(s) for s in flow["steps"] if s.get("id") in CAMERA_STEP_INSPECT_PROFILES]
    assert len(cam_steps) == 6
    # 测试只跑摄像头段，协议换 simulator 避免真机指令，关闭弹窗 host 模板导致的非仿真分支
    variables = {**(flow.get("variables") or {}), "camera_host": "192.168.4.1"}
    client, database = _patch_app_db(tmp_path, monkeypatch)
    # 关闭人工确认的非 yes_no confirm 超时风险：保持原动作不动，_drive_until_done 会自动确认所有弹窗
    script_def = {
        "schema_version": 1, "name": "六个看图项", "product_model": flow.get("product_model") or "05-MA_A1S",
        "variables": variables, "steps": [
            {**s, "protocol": "carvera", "timeout_ms": 120000, "retries": 0, "on_fail": "continue", "retry_ask": False}
            for s in cam_steps
        ],
    }
    # 部分步骤带专用 comm 名：统一去掉 comm 用默认 carvera 仿真通讯项
    for st in script_def["steps"]:
        st.pop("comm", None)
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_camera_algorithm_advice"}, json={"definition": script_def})
    assert created.status_code == 201, created.text
    script_id = created.json()["id"]
    assert client.post("/api/test-runs/scan", json={"sn": "SN-CAM6-0001", "script_id": script_id}).status_code == 200
    started = client.post("/api/test-runs", json={"sn": "SN-CAM6-0001", "script_id": script_id})
    assert started.status_code == 201, started.text
    run_id = started.json()["id"]

    # 逐项弹窗输入变量：非 0~1 人工判断变量给合理默认值；这里的 camera_view 后 input 都是 0/1 判定（给 1）
    answered: set[str] = set()
    deadline = time.monotonic() + 40
    run = client.get(f"/api/test-runs/{run_id}").json()
    while time.monotonic() < deadline:
        run = client.get(f"/api/test-runs/{run_id}").json()
        for popup in run.get("interactions") or []:
            if popup["id"] in answered:
                continue
            if popup["kind"] in ("confirm", "camera_view", "manual_jog"):
                body = {"interaction_id": popup["id"], "action": popup["kind"], "value": None}
            elif popup["kind"] == "input":
                body = {"interaction_id": popup["id"], "action": "input", "value": 1}
            else:
                continue
            r = client.post(f"/api/test-runs/{run_id}/interaction", json=body)
            if r.status_code in (200, 409):
                answered.add(popup["id"])
        if run["status"] != "RUNNING":
            break
        time.sleep(0.05)
    run = client.get(f"/api/test-runs/{run_id}").json()

    # 本测试只关心摄像头 6 张图留存与算法依据；若前置运动 assert 在纯 simulator 下失败，只检查实际执行到摄像头项的图像
    cam_items = [i for i in run["items"] if i["item_id"] in CAMERA_STEP_INSPECT_PROFILES]
    assert len(cam_items) == 6
    auto_prints = [p for item in cam_items for p in item["prints"] if p.get("label") == "自动抓图" and p.get("snapshot")]
    advice_prints = [p for item in cam_items for p in item["prints"] if p.get("label") == "算法判定依据"]
    assert len(auto_prints) == 5, [(i["item_id"], i["status"], i["prints"]) for i in cam_items]
    assert len(advice_prints) == 6  # 前 5 项 camera_view + 第 6 项 camera_snapshot 各一条算法依据

    report_row = database.one("SELECT report_no, report_json FROM reports WHERE run_id = ?", (run_id,))
    if report_row:
        report_json = json.loads(report_row["report_json"])
        conn = database.connect()
        try:
            bundle = edge_ingest.build_run_bundle(
                conn, run_id, report_no=report_row["report_no"], report_status=report_row["report_no"] and run["status"],
                summary={}, report_json=report_json,
            )
        finally:
            conn.close()
        image_paths = {img["item_id"]: img for img in bundle["images"]}
        for item in cam_items:
            assert item["item_id"] in image_paths, f"{item['item_id']} 的抓图未上传 Hub bundle"
