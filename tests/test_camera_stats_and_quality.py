"""Hub 端抓图画质分析（含预留 numpy 钩子接口）、图片收集与 Hub 摄像头专项统计。

终端执行逻辑与测试脚本人工判定不改：画质指标在 Hub 收到上传图片时计算并落 index.json。
"""
from __future__ import annotations

import base64
import io
import json

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageFilter

from testsystem.hub.app import create_app as create_hub_app
from testsystem.hub.database import HubDatabase
from testsystem.hub.storage import ArtifactStorage
from testsystem.hubsync import ingest as edge_ingest
from testsystem.image_quality import analyze_jpeg
from testsystem.utils import utc_now


def _jpeg_bytes(image: Image.Image) -> bytes:
    buf = io.BytesIO()
    image.convert("RGB").save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def _pattern_image() -> Image.Image:
    img = Image.new("RGB", (320, 240))
    px = img.load()
    for y in range(240):
        for x in range(320):
            v = 245 if ((x // 4) + (y // 4)) % 2 else 15
            px[x, y] = (v, v, v)
    return img


SHARP_JPG = _jpeg_bytes(_pattern_image())
MID_JPG = _jpeg_bytes(_pattern_image().filter(ImageFilter.GaussianBlur(radius=1.5)))
BLUR_JPG = _jpeg_bytes(_pattern_image().filter(ImageFilter.GaussianBlur(radius=4)))


def test_analyze_jpeg_quality_metrics():
    sharp = analyze_jpeg(SHARP_JPG)
    blurred = analyze_jpeg(BLUR_JPG)
    assert set(sharp) == {"sharpness", "brightness", "uniformity", "contrast", "red_green", "blue_green"}
    assert sharp["sharpness"] > blurred["sharpness"] * 3, (sharp, blurred)
    assert 0 < sharp["brightness"] < 255 and 0.5 < sharp["uniformity"] < 1.8

    bright = analyze_jpeg(_jpeg_bytes(Image.new("RGB", (100, 80), (245, 245, 245))))
    dark = analyze_jpeg(_jpeg_bytes(Image.new("RGB", (100, 80), (10, 10, 10))))
    assert bright["brightness"] > dark["brightness"] + 150

    reddish = analyze_jpeg(_jpeg_bytes(Image.new("RGB", (100, 80), (220, 110, 110))))
    assert reddish["red_green"] > 1.5 and reddish["blue_green"] < 1.0


def test_numpy_metric_hook_interface():
    import importlib.util

    from testsystem import image_quality as iq

    def numpy_gray_height(ctx: iq.ImageAnalysisContext) -> float:
        # 后期真实 numpy 钩子的写法：从 ctx 懒加载 numpy 数组；numpy 未装时抛 RuntimeError，被 analyze_jpeg 隔离跳过
        return float(ctx.np_gray().shape[0])

    iq.register_metric_hook("fake_height_px", numpy_gray_height, label="图像行数", digits=1)
    iq.register_metric_hook("fake_stripe", lambda ctx: 0.75, label="条纹指数", digits=3)
    iq.register_metric_hook("bad_hook", lambda ctx: float("nan"))
    iq.register_metric_hook("boom_hook", lambda ctx: 1 / 0)
    try:
        assert "fake_height_px" in iq.QUALITY_LABELS
        result = iq.analyze_jpeg(SHARP_JPG)
        assert result["fake_stripe"] == 0.75 and result["sharpness"] > 0
        assert "bad_hook" not in result and "boom_hook" not in result
        if importlib.util.find_spec("numpy") is not None:
            assert result["fake_height_px"] == 240.0
        else:
            assert "fake_height_px" not in result
        text = iq.format_quality_text(result)
        assert "条纹指数 0.750" in text

        with pytest.raises(ValueError):
            iq.register_metric_hook("sharpness", lambda ctx: 1)
        with pytest.raises(ValueError):
            iq.register_metric_hook("Bad-Name", lambda ctx: 1)
    finally:
        for key in ("fake_height_px", "fake_stripe", "bad_hook", "boom_hook"):
            iq.unregister_metric_hook(key)
    assert "fake_stripe" not in iq.QUALITY_LABELS and "fake_stripe" not in iq.METRIC_HOOKS


def test_collect_run_images_finds_path_from_existing_print_message(tmp_path):
    """不改脚本时，第 6 步 camera_snapshot 后还有 input 覆盖 actual：从已有的保存提示 print 文本找回本机图片路径。"""
    img = tmp_path / "0100017.jpg"
    img.write_bytes(SHARP_JPG)
    report_json = {
        "items": [{
            "item_id": "mk4_camera_download", "actual": "1",
            "prints": [
                {"label": "摄像头图像自动保存结果", "value": f"摄像头图像已自动保存：{img}（{len(SHARP_JPG)} 字节，320x240），可在上述路径查看"},
                {"label": "十字清晰", "value": 1},
            ],
        }],
    }
    images = edge_ingest.collect_run_images(report_json, [])
    assert len(images) == 1 and images[0]["item_id"] == "mk4_camera_download"
    assert base64.b64decode(images[0]["data"]) == SHARP_JPG


STEP1 = "摄像头测试（1/6 画面清晰度）"
STEP2 = "摄像头测试（2/6 关灯条纹检查）"
STEP6 = "摄像头测试（6/6 下载图像核对）"


def _it(item_id: str, name: str, status: str, attempts: int = 1, message: str = "") -> dict:
    return {
        "item_id": item_id, "item_name": name, "sequence": int(item_id[-1]), "status": status,
        "attempts": attempts, "duration_ms": 2000, "skipped": 0, "message": message,
        "details_json": "[]", "prints_json": "[]",
    }


def _img_entry(item_id: str, name: str, raw: bytes) -> dict:
    return {"item_id": item_id, "name": name, "data": base64.b64encode(raw).decode("ascii")}


def _hub_run(run_id: str, report_no: str, items: list[dict], images: list[dict]) -> dict:
    now = utc_now()
    ok = all(i["status"] == "PASS" for i in items)
    return {
        "run": {
            "id": run_id, "station": "ST-A", "sn": f"SN-{run_id}", "product_model": "P1", "flow_uid": "f_cam",
            "flow_version": 1, "status": "PASS" if ok else "FAIL",
            "operator": items[0].get("operator") or "张三", "started_at": now, "finished_at": now, "duration_ms": 5000,
            "script_snapshot": {"name": "摄像头流程", "steps": []},
        },
        "items": items, "images": images, "controls": [], "flash_records": [],
        "report": {
            "report_no": report_no, "status": "PASS" if ok else "FAIL",
            "summary": {"passed": sum(1 for i in items if i["status"] == "PASS"), "failed": sum(1 for i in items if i["status"] != "PASS")},
            "report_json": {"report_no": report_no, "sn": f"SN-{run_id}", "status": "PASS", "items": []},
            "started_at": now, "finished_at": now, "duration_ms": 5000,
        },
    }


@pytest.fixture()
def hub(tmp_path):
    db = HubDatabase(tmp_path / "hub.db")
    storage = ArtifactStorage(tmp_path / "artifacts")
    app = create_hub_app(db, storage=storage)
    with TestClient(app) as client:
        assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
        token = client.post("/api/hub/devices", json={"station_code": "ST-A"}).json()["token"]
        headers = {"Authorization": f"Bearer {token}"}
        pushed = client.post(
            "/api/v1/master/push", headers=headers,
            json={"entity": "station", "key": "ST-A", "base_revision": 0,
                  "payload": {"code": "ST-A", "name": "A 工站", "enabled": True}},
        )
        assert pushed.status_code == 200, pushed.text
        yield client, db, storage, headers


def test_camera_stats_and_hub_side_quality(hub):
    client, _db, storage, headers = hub
    r1 = _hub_run("run_cam_1", "RPT-C1", [
        _it("c1", STEP1, "PASS", attempts=1),
        _it("c6", STEP6, "PASS", attempts=1),
    ], [_img_entry("c1", "c1.jpg", BLUR_JPG), _img_entry("c6", "c6.jpg", SHARP_JPG)])
    r2 = _hub_run("run_cam_2", "RPT-C2", [
        _it("c1", STEP1, "PASS", attempts=1),
        _it("c6", STEP6, "PASS", attempts=2),
    ], [_img_entry("c6", "c6.jpg", MID_JPG)])
    r3 = _hub_run("run_cam_3", "RPT-C3", [
        _it("c1", STEP1, "PASS", attempts=1),
        _it("c6", STEP6, "FAIL", attempts=1, message="十字模糊"),
    ], [_img_entry("c6", "c6bad.jpg", BLUR_JPG), _img_entry("c1", "decoy.jpg", SHARP_JPG)])

    for payload in (r1, r2, r3):
        resp = client.post("/api/v1/ingest/run", headers=headers, json=payload)
        assert resp.status_code == 200, resp.text

    # 报告详情 images 带 Hub 算好的 quality 和 sha256
    detail = client.get("/api/reports/RPT-C3").json()
    c6_img = [i for i in detail["images"] if i["item_id"] == "c6"][0]
    assert c6_img["quality"]["sharpness"] == analyze_jpeg(BLUR_JPG)["sharpness"]
    assert len(c6_img["sha256"]) == 64

    data = client.get("/api/hub/stats/camera", params={"range": "7d"}).json()
    summary = data["summary"]
    assert summary["runs"] == 3 and summary["pass_runs"] == 2 and summary["fail_runs"] == 1
    assert summary["pass_rate"] == 66.7 and summary["fail_rate"] == 33.3
    assert summary["fpy_runs"] == 1 and summary["fpy_rate"] == 33.3

    steps = {s["item"]: s for s in data["steps"]}
    assert set(steps) == {STEP1, STEP6}
    s6 = steps[STEP6]
    assert (s6["tests"], s6["pass"], s6["fail"]) == (3, 2, 1)
    assert s6["first_pass_rate"] == 33.3 and s6["retry_rate"] == 33.3
    # 清晰度统计只算 c6 自己匹配的 3 张图（sharp/mid/blur），不混入 c1 的干扰图
    expected_mean = round(sum(analyze_jpeg(j)["sharpness"] for j in (SHARP_JPG, MID_JPG, BLUR_JPG)) / 3, 2)
    assert s6["quality"]["sharpness"]["n"] == 3
    assert s6["quality"]["sharpness"]["mean"] == pytest.approx(expected_mean, abs=0.05)
    assert steps[STEP1]["quality"]["sharpness"]["n"] == 2  # r2 没传 c1 图
    assert s6["fail_messages"][0]["message"] == "十字模糊"

    assert data["by_station"][0]["station"] == "ST-A" and data["by_station"][0]["runs"] == 3
    assert sum(point for point in data["trend"]["runs"]) == 3

    assert len(data["failures"]) == 1
    fail = data["failures"][0]
    assert fail["item_id"] == "c6" and len(fail["images"]) == 1 and fail["images"][0]["name"] == "c6bad.jpg"
    assert fail["quality"]["sharpness"] == analyze_jpeg(BLUR_JPG)["sharpness"]
    img_resp = client.get(f"/api/reports/{fail['report_no']}/images/{fail['images'][0]['filename']}")
    assert img_resp.status_code == 200 and img_resp.content == BLUR_JPG

    empty = client.get("/api/hub/stats/camera", params={"range": "7d", "prefix": "不存在的前缀"}).json()
    assert empty["summary"]["runs"] == 0 and empty["summary"]["pass_rate"] is None and empty["steps"] == []

    assert client.delete("/api/reports/RPT-C3").status_code == 200
    after = client.get("/api/hub/stats/camera", params={"range": "7d"}).json()
    assert after["summary"]["runs"] == 2 and after["failures"] == []


def test_registered_extension_hook_runs_on_hub_ingest(hub):
    from testsystem import image_quality as iq

    iq.register_metric_hook("hook_img_w", lambda ctx: float(ctx.width), label="分析宽度", digits=1)
    try:
        client, _db, storage, headers = hub
        payload = _hub_run("run_hook", "RPT-HOOK", [_it("c6", STEP6, "PASS")], [_img_entry("c6", "a.jpg", SHARP_JPG)])
        assert client.post("/api/v1/ingest/run", headers=headers, json=payload).status_code == 200
        detail = client.get("/api/reports/RPT-HOOK").json()
        assert detail["images"][0]["quality"]["hook_img_w"] == 320.0
        data = client.get("/api/hub/stats/camera", params={"range": "7d"}).json()
        assert data["quality_labels"]["hook_img_w"] == "分析宽度"
        step_q = data["steps"][0]["quality"]
        assert step_q["hook_img_w"]["n"] == 1 and step_q["hook_img_w"]["mean"] == 320.0
    finally:
        iq.unregister_metric_hook("hook_img_w")


def test_camera_view_auto_frame_end_to_end_to_hub(tmp_path, monkeypatch):
    """端到端：camera_view 点确认自动抓帧存本机 → 打包随报告传 Hub → Hub 算画质并提供失败图；人工判定不受影响。"""
    import time

    import testsystem.app as app_module
    from testsystem import protocols as protocols_module
    from testsystem.database import Database

    database = Database(tmp_path / "terminal.db")
    database.initialize()
    cam_root = tmp_path / "cam-data"
    monkeypatch.setenv("TESTSYSTEM_DATA_DIR", str(tmp_path / "env-data"))
    monkeypatch.setattr(protocols_module, "data_dir", lambda: cam_root)
    monkeypatch.setattr(app_module, "database", database)
    monkeypatch.setattr(app_module.executor, "db", database)
    monkeypatch.setattr(app_module.auth_service, "db", database)

    client = TestClient(app_module.app)
    assert client.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200
    script_def = {
        "schema_version": 1, "name": "摄像头自动抓帧", "product_model": "CAM-AUTO", "variables": {},
        "steps": [{
            "id": "mk4_camera", "name": STEP1, "protocol": "simulator", "timeout_ms": 20000,
            "retries": 0, "on_fail": "stop",
            "actions": [
                {"type": "camera_view", "message": "看画面是否清晰"},
                {"type": "input", "variable": "judge_cam_normal", "message": "清晰正常？", "min": 0, "max": 1},
                {"type": "assert", "actual": "judge_cam_normal", "operator": "equals", "expected": 1},
            ],
        }],
    }
    created = client.post("/api/scripts", headers={"X-Change-Note": "Regression: test_camera_stats_and_quality"}, json={"definition": script_def})
    assert created.status_code == 201, created.text
    script_id = created.json()["id"]

    hub_db = HubDatabase(tmp_path / "hub.db")
    storage = ArtifactStorage(tmp_path / "hub-artifacts")
    hub_app = create_hub_app(hub_db, storage=storage)
    with TestClient(hub_app) as hclient:
        assert hclient.post("/api/auth/login", json={"username": "admin", "password": "admin123"}).status_code == 200

        bundles = []
        for idx, judge in enumerate((1, 0), start=1):
            sn = f"SN-AUTO-{idx:07d}"
            assert client.post("/api/test-runs/scan", json={"sn": sn, "script_id": script_id}).status_code == 200
            started = client.post("/api/test-runs", json={"sn": sn, "script_id": script_id})
            assert started.status_code == 201, started.text
            run_id = started.json()["id"]
            deadline = time.monotonic() + 20
            seen: set[str] = set()
            run = client.get(f"/api/test-runs/{run_id}").json()
            while time.monotonic() < deadline:
                run = client.get(f"/api/test-runs/{run_id}").json()
                for popup in run.get("interactions") or []:
                    if popup["id"] in seen:
                        continue
                    seen.add(popup["id"])
                    action = "camera_view" if popup["kind"] == "camera_view" else "input"
                    val = None if action == "camera_view" else judge
                    r = client.post(
                        f"/api/test-runs/{run_id}/interaction",
                        json={"interaction_id": popup["id"], "action": action, "value": val},
                    )
                    assert r.status_code == 200, r.text
                if run["status"] != "RUNNING":
                    break
                time.sleep(0.05)
            assert run["status"] == ("PASS" if judge == 1 else "FAIL")
            item = run["items"][0]
            assert item["actual"] == str(judge)  # 实测值仍是人工输入的判定，没有被抓图覆盖
            auto_prints = [p for p in item["prints"] if p.get("label") == "自动抓图"]
            assert len(auto_prints) == 1 and auto_prints[0]["snapshot"]["path"]
            assert __import__("pathlib").Path(auto_prints[0]["snapshot"]["path"]).is_file()

            report_row = database.one("SELECT report_json FROM reports WHERE run_id = ?", (run_id,))
            report_json = json.loads(report_row["report_json"])
            conn = database.connect()
            try:
                bundle = edge_ingest.build_run_bundle(
                    conn, run_id, report_no=report_json["report_no"],
                    report_status="PASS" if judge == 1 else "FAIL",
                    summary={"passed": judge, "failed": 1 - judge}, report_json=report_json,
                )
            finally:
                conn.close()
            assert len(bundle["images"]) == 1 and bundle["images"][0]["item_id"] == item["item_id"]
            bundles.append(bundle)

        station = bundles[0]["run"]["station"]
        token = hclient.post("/api/hub/devices", json={"station_code": station}).json()["token"]
        headers = {"Authorization": f"Bearer {token}"}
        pushed = hclient.post(
            "/api/v1/master/push", headers=headers,
            json={"entity": "station", "key": station, "base_revision": 0,
                  "payload": {"code": station, "name": station, "enabled": True}},
        )
        assert pushed.status_code == 200, pushed.text
        for bundle in bundles:
            ing = hclient.post("/api/v1/ingest/run", headers=headers, json=bundle)
            assert ing.status_code == 200, ing.text

        data = hclient.get("/api/hub/stats/camera", params={"range": "7d"}).json()
        assert data["summary"]["runs"] == 2 and data["summary"]["pass_rate"] == 50.0
        assert len(data["failures"]) == 1
        fail = data["failures"][0]
        assert len(fail["images"]) == 1
        assert fail["quality"]["sharpness"] >= 0 and fail["quality"]["brightness"] > 0
        img_resp = hclient.get(f"/api/reports/{fail['report_no']}/images/{fail['images'][0]['filename']}")
        assert img_resp.status_code == 200 and img_resp.content.startswith(bytes([0xFF, 0xD8]))
        step = data["steps"][0]
        assert step["quality"]["sharpness"]["n"] == 2

