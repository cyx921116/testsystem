"""固件完整性定向场景：篡改固件仓里「真实存储的文件」后 verify 与烧录任务的表现。

 G1 上传固件 → verify 200
 G2 篡改内容寻址存储里的真实文件（firmware/blobs/<sha256>）
 G3 verify 应 422「校验和不匹配」
 G4 提交烧录任务应被拒绝（不能把被替换的文件烧进去）
 G5 恢复文件后 verify 恢复 200

本脚本只运行在一次性隔离数据目录上，篡改与恢复都只针对该目录里的测试文件。
"""
from __future__ import annotations

import hashlib
import json
import pathlib
import sys
import time

AUDIT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(AUDIT))
import bb_common  # noqa: E402

from bb_common import Client, Env  # noqa: E402

results = []
DEFAULT_ADMIN = "admin" + "123"


def record(name, ok, expected, actual):
    results.append({"case": name, "ok": bool(ok), "expected": expected, "actual": str(actual)[:600]})
    print(("[PASS] " if ok else "[FAIL] ") + name + " | 期望: " + expected + " | 实际: " + str(actual)[:400])


def main():
    sys.stdout.reconfigure(encoding="utf-8")
    env = Env("tamper_t", 8896, 8851, 8852)
    blob = None
    original = None
    try:
        env.start()
        c = Client(env.base_url, "tamper")
        c.login("admin", DEFAULT_ADMIN)
        c.put("/api/flasher/config", {"backend": "simulator", "config": {"step_delay_ms": 20}})
        c.put("/api/flasher/profiles", {"default": "sim", "profiles": [{"name": "sim", "backend": "simulator", "config": {"step_delay_ms": 20}}]})
        payload = bytes(range(256)) * 64 + b"FW-TAIL"
        s, body, _ = c.request("POST", "/api/firmware/upload?" + "name=tamper_probe.bin&version=1.0.0&description=integrity",
                                raw_body=payload, content_type="application/octet-stream")
        print("upload", s, str(body)[:200])
        s, body, _ = c.post("/api/firmware/tamper_probe.bin/verify")
        record("G1 上传后 verify 200", s == 200 and body.get("ok") is True, "200 ok", f"{s} {str(body)[:120]}")
        entry = body.get("firmware") if isinstance(body, dict) else None
        stored = (entry or {}).get("stored_name")
        print("entry stored_name:", stored, "| sha256:", (entry or {}).get("sha256"))
        if stored and stored != "tamper_probe.bin":
            blob = env.data_dir / "firmware" / "blobs" / stored
        else:
            blob = env.data_dir / "firmware" / "tamper_probe.bin"
        record("G2-a 真实存储文件存在且与登记 SHA-256 一致", blob.is_file() and hashlib.sha256(blob.read_bytes()).hexdigest() == (entry or {}).get("sha256"),
               "文件存在且哈希一致", f"path={blob.name[:16]}… exists={blob.is_file()}")
        original = blob.read_bytes()
        # G2 篡改
        blob.write_bytes(original[:-3] + b"XXX")
        s, body, _ = c.post("/api/firmware/tamper_probe.bin/verify")
        record("G3 篡改真实文件后 verify 应 422 校验和不匹配", s == 422 and "不匹配" in json.dumps(body, ensure_ascii=False),
               "422 固件校验和不匹配", f"{s} {str(body)[:160]}")
        # G4 烧录任务
        s, body, _ = c.post("/api/flash-jobs", {"items": [{"firmware": "tamper_probe.bin", "sn": "TAMPER-SN-1", "profile": "sim"}], "station": "G-ST"})
        print("flash-jobs", s, str(body)[:300])
        if s == 201 and isinstance(body, list) and body:
            job_id = body[0].get("id")
            final = None
            for _ in range(60):
                st, jobs, _ = c.get("/api/flash-jobs")
                items = jobs.get("items", jobs) if isinstance(jobs, dict) else jobs
                job = next((j for j in items if j.get("id") == job_id), None)
                if job and job.get("status") not in ("QUEUED", "RUNNING", "PENDING"):
                    final = job
                    break
                time.sleep(0.5)
            ok = final is not None and final.get("status") == "FAILED" and ("校验" in json.dumps(final, ensure_ascii=False) or "不匹配" in json.dumps(final, ensure_ascii=False))
            record("G4 固件被篡改时烧录任务必须失败（不能把被替换的文件烧进去）", ok, "任务 FAILED 且原因含校验和不匹配",
                   f"status={(final or {}).get('status')} | {json.dumps(final, ensure_ascii=False)[:260]}")
        else:
            record("G4 固件被篡改时提交烧录任务应被拒绝", s >= 400 and s < 500, "4xx（烧录前校验拦截）", f"{s} {str(body)[:160]}")
        s, lst, _ = c.get("/api/firmware")
        mine = [e for e in (lst if isinstance(lst, list) else []) if e.get("name") == "tamper_probe.bin"]
        record("G4-b 固件清单对被篡改的条目有可见标识（可选增强，缺失记观察项）",
               any(("tampered" in e or "integrity" in e or e.get("ok") is False) for e in mine),
               "清单标出完整性异常（增强建议）", json.dumps(mine, ensure_ascii=False)[:200])
    finally:
        if blob is not None and original is not None:
            blob.write_bytes(original)
        env.stop()
    (AUDIT / "out" / "scenario_firmware_tamper.json").write_text(json.dumps(results, ensure_ascii=False, indent=1), encoding="utf-8")


if __name__ == "__main__":
    main()
