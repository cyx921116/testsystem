"""黑盒测试：固件仓 / 烧录配置与档案 / 烧录任务与记录 / Carvera 手动控制（内置仿真）。

驱动方式：HTTP 接口 + 模拟数据（自造固件字节、仿真烧录后端 simulator、Carvera 内置仿真）。
不使用 pytest，不修改项目源码；只在 blackbox_test/ 下产生文件。
运行：PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe blackbox_test/scripts/test_flash_fw.py
"""
from __future__ import annotations

import hashlib
import json
import shutil
import sys
import time
from pathlib import Path
from urllib.parse import urlencode

BB_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BB_DIR))

from bb_common import Env, Client, Recorder, RESULTS_DIR, record_crash, unique_sn  # noqa: E402

MODULE = "flash_fw"

# 确认根因后回填的 bug 字典（id → bug）；未回填的 FAIL 先挂“待定位”占位，分析后补全重跑。
BUGS: dict[str, dict] = {}  # 在 main 前按用例顺序回填（见下方 BUGS.update）


def make_bug(summary, root_cause, location, reproduce, severity, suggestion):
    return {"summary": summary, "root_cause": root_cause, "location": location,
            "reproduce": reproduce, "severity": severity, "suggestion": suggestion}


BUGS.update({
    "FLS-013": make_bug(
        "上传 255 字符文件名（接口上限内）返回 500",
        "暂存路径=系统临时目录+文件名超过 Windows MAX_PATH(260)，staged.write_bytes 抛 "
        "FileNotFoundError；stage_and_register 只把 FlashError 转 422，OSError 未捕获直接冒泡成 500",
        "src/testsystem/app.py:1959（stage_and_register 的 staged.write_bytes）；上下文 1946-1965",
        "POST /api/firmware/upload?name=<251个L>.bin&version=1.0.0，body 为任意非空字节 → 500 Internal Server Error",
        "一般",
        "stage_and_register 捕获 OSError 转 422 可读错误；或预校验文件名+暂存目录总路径长度、缩短暂存前缀"),
    "FLS-016": make_bug(
        "上传含冒号文件名（bb:bad.bin）返回 500，且固件仓遗留 0 字节宿主文件",
        "文件名仅做 Path().name 净化，未校验 Windows 非法字符 ':'；NTFS 下 bb:bad.bin 是 ADS（交换数据流）路径，"
        "暂存写入生成宿主文件 bb 的数据流后，shutil.copy2 抛 OSError WinError 87 未捕获 → 500，"
        "并在固件仓目录遗留 0 字节文件 bb（污染固件仓）",
        "src/testsystem/app.py:1946-1948（文件名净化/校验缺失）；src/testsystem/flasher.py:299（shutil.copy2）",
        "POST /api/firmware/upload?name=bb:bad.bin&version=1.0.0 → 500；data/firmware/ 下出现 0 字节文件 bb",
        "一般",
        "登记/上传入口拒绝 Windows 非法字符 <>:\"/\\|?* 与控制字符（422）；捕获 OSError 转 4xx；失败时清理暂存/残留文件"),
})


# ---------- 独立实现的帧编解码（不复用被测源码，黑盒核对协议） ----------

def crc16_xmodem(data: bytes) -> int:
    crc = 0
    for byte in data:
        crc ^= byte << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) & 0xFFFF if crc & 0x8000 else (crc << 1) & 0xFFFF
    return crc


def pack(msg_type: int, payload: bytes = b"") -> bytes:
    length = 1 + len(payload) + 2
    body = length.to_bytes(2, "big") + bytes([msg_type]) + payload
    return b"\x86\x68" + body + crc16_xmodem(body).to_bytes(2, "big") + b"\x55\xaa"


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def main() -> int:
    # 重跑前清理旧结果与旧环境数据（保证初始空仓/自动编号确定）
    for name in (f"cases_{MODULE}.jsonl", f"hits_{MODULE}.jsonl"):
        (RESULTS_DIR / name).unlink(missing_ok=True)
    data_dir = BB_DIR / "envs" / MODULE
    if data_dir.exists():
        shutil.rmtree(data_dir, ignore_errors=True)

    rec = Recorder(MODULE)
    counter = {"n": 0}

    def nid() -> str:
        counter["n"] += 1
        return f"FLS-{counter['n']:03d}"

    def check(title, cond, expected, actual, boundary=False, steps="", cid=None):
        cid = cid or nid()  # 默认顺序编号；补挂旧编号段（如 FLS-150/151）时显式指定
        bug, severity = None, ""
        if not cond:
            bug = BUGS.get(cid) or make_bug(title, "待定位", "待定", steps or title, "一般", "待分析")
            severity = bug["severity"]
        rec.check(cid, title, bool(cond), expected, str(actual)[:400],
                  boundary=boundary, steps=steps, bug=bug, severity=severity)
        return bool(cond)

    def msg(body) -> str:
        if isinstance(body, dict):
            return str(body.get("detail") or body.get("message") or body)
        return str(body)

    env = Env(MODULE, 8825, 8735, 8745).start()
    try:
        c = Client(env.base_url, MODULE)
        assert c.login("admin", "admin123")[0] == 200

        def upload_fw(name, content, version="1.0.0", timeout=120, **extra):
            query = {"name": name, "version": version, **extra}
            return c.request("POST", "/api/firmware/upload?" + urlencode(query),
                             raw_body=content, content_type="application/octet-stream", timeout=timeout)

        def submit(items, station="BB-ST"):
            return c.post("/api/flash-jobs", {"items": items, "station": station})

        def wait_job(job_id, timeout=40):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                _, jobs, _ = c.get("/api/flash-jobs?limit=200")
                for job in jobs or []:
                    if job["id"] == job_id:
                        return job
                time.sleep(0.1)
            raise TimeoutError(f"job {job_id} 未在 {timeout}s 内结束")

        def wait_active_status(job_id, status, timeout=10):
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                _, jobs, _ = c.get("/api/flash-jobs/active")
                for job in jobs or []:
                    if job["id"] == job_id and job["status"] == status:
                        return job
                time.sleep(0.05)
            return None

        # ================= A. 固件仓 =================
        st, body, _ = c.get("/api/firmware")
        check("初始固件仓为空列表", st == 200 and body == [], "200 []", f"{st} {body}")

        fw_a = "bb_fw_a.bin"
        fw_a_bytes = bytes(range(256)) * 4  # 1KB 自造固件
        st, body, _ = upload_fw(fw_a, fw_a_bytes, version="1.0.0")
        ok = (st == 201 and isinstance(body, dict) and body.get("name") == fw_a
              and body.get("size") == len(fw_a_bytes) and body.get("sha256") == sha256(fw_a_bytes))
        check("上传合法 bin：201 且大小/SHA-256 正确", ok,
              f"201 size={len(fw_a_bytes)} sha256={sha256(fw_a_bytes)[:16]}…", f"{st} {body}")

        st, body, _ = c.get("/api/firmware")
        entry = next((e for e in body if e["name"] == fw_a), None) if isinstance(body, list) else None
        check("固件列表含登记条目（版本/大小/校验和）",
              st == 200 and entry and entry["version"] == "1.0.0" and entry["sha256"] == sha256(fw_a_bytes),
              "列表含 bb_fw_a.bin v1.0.0 及正确 sha256", f"{st} {entry}")

        fw_a_v2 = b"\xA5" * 2048
        v1_sha = sha256(fw_a_bytes)  # v1.0.0 的原始内容校验和
        st, body, _ = upload_fw(fw_a, fw_a_v2, version="2.0.0")
        st2, lst, _ = c.get("/api/firmware")
        same = [e for e in lst if e["name"] == fw_a]
        by_ver = {e["version"]: e for e in same}
        check("同名不同版本上传 → 版本历史两条并存（内容寻址版本管理，register_firmware 语义）",
              st == 201 and len(same) == 2
              and by_ver.get("1.0.0", {}).get("sha256") == v1_sha
              and by_ver.get("2.0.0", {}).get("sha256") == sha256(fw_a_v2)
              and by_ver.get("2.0.0", {}).get("active") is True
              and by_ver.get("1.0.0", {}).get("active") is False,
              "201；同名固件 v1.0.0/v2.0.0 两条并存，各自 sha256 正确，新版本为当前版本(active)",
              f"{st} {same}", boundary=True)
        fw_a_bytes = fw_a_v2

        # 固件版本管理语义（v0.13 起）：同名同版本同内容 = 幂等；同名同版本不同内容 = 拒绝
        st, body, _ = upload_fw(fw_a, fw_a_v2, version="2.0.0")
        st2, lst2, _ = c.get("/api/firmware")
        same2 = [e for e in lst2 if e["name"] == fw_a]
        check("同名同版本同内容重复登记 → 幂等不另增历史",
              st == 201 and len(same2) == 2
              and {e["id"] for e in same2} == {e["id"] for e in same}
              and {e["version"] for e in same2} == {"1.0.0", "2.0.0"},
              "201；清单仍 2 条且条目 id/版本不变", f"{st} {same2}", boundary=True, cid="FLS-150")

        st, body, _ = upload_fw(fw_a, b"\x5A" * 128, version="2.0.0")
        st2, lst3, _ = c.get("/api/firmware")
        same3 = [e for e in lst3 if e["name"] == fw_a]
        check("同名同版本不同内容 → 拒绝（版本号唯一，防 名称@版本 引用被偷换）",
              st == 422 and "版本号已存在" in msg(body) and len(same3) == 2,
              "422 版本号已存在；清单仍 2 条不受影响", f"{st} {msg(body)} 条数={len(same3)}",
              boundary=True, cid="FLS-151")

        st, body, _ = upload_fw("bb_empty.bin", b"")
        check("上传空文件拒绝", st == 422 and "为空" in msg(body), "422 固件文件内容为空", f"{st} {msg(body)}", boundary=True)

        big = b"\x00" * (256 * 1024 * 1024 + 1)
        st, body, _ = upload_fw("bb_big.bin", big, timeout=300)
        del big
        check("上传超过 256MB 上限拒绝", st == 422 and "256" in msg(body), "422 超过 256 MB 上限", f"{st} {msg(body)}", boundary=True)

        st, body, _ = upload_fw("../bb_trav.bin", b"TRAVERSAL")
        check("文件名 ../ 穿越被净化为 basename（不入仓外目录）",
              st == 201 and body.get("name") == "bb_trav.bin"
              and not (data_dir.parent / "bb_trav.bin").exists(),
              "201 name=bb_trav.bin（Path().name 净化）", f"{st} {body}", boundary=True)

        st, body, _ = upload_fw("..\\bb_trav2.bin", b"TRAVERSAL2")
        check("文件名 ..\\ 反斜杠穿越同样净化", st == 201 and body.get("name") == "bb_trav2.bin",
              "201 name=bb_trav2.bin", f"{st} {body}", boundary=True)

        st, body, _ = upload_fw("..", b"X")
        check("文件名 .. 拒绝", st == 422, "422 文件名不能为空", f"{st} {msg(body)}", boundary=True)

        st, body, _ = upload_fw("/", b"X")
        check("文件名 / （basename 为空）拒绝", st == 422, "422 文件名不能为空", f"{st} {msg(body)}", boundary=True)

        st, body, _ = upload_fw("firmware.json", b"{}")
        check("文件名 firmware.json（与清单冲突）拒绝", st == 422 and "firmware.json" in msg(body),
              "422 与固件清单文件冲突", f"{st} {msg(body)}", boundary=True)

        st, body, _ = upload_fw("FIRMWARE.JSON", b"{}")
        check("文件名 FIRMWARE.JSON 大小写不敏感同样拒绝", st == 422, "422 与固件清单文件冲突", f"{st} {msg(body)}", boundary=True)

        long_name = "L" * 251 + ".bin"  # 255 字符 = Query 上限
        st, body, _ = upload_fw(long_name, b"LONGNAME")
        ok = st in (201, 422)
        check("文件名 255 字符（上限）不应 500", ok, "201 登记或明确 4xx（Windows 路径上限需可读错误）", f"{st} {msg(body)}", boundary=True)
        if st == 201:
            c.delete(f"/api/firmware/{long_name}")

        st, body, _ = upload_fw("L" * 252 + ".bin", b"X")
        check("文件名 256 字符（超上限）拒绝", st == 422, "422 参数校验", f"{st} {msg(body)}", boundary=True)

        st, body, _ = upload_fw("bb sp;#.bin", b"SPECIAL")
        check("文件名含空格/分号/#：按源码无额外限制应登记", st == 201 and body.get("name") == "bb sp;#.bin",
              "201 原名入仓", f"{st} {body}", boundary=True)

        st, body, _ = upload_fw("bb:bad.bin", b"COLON")
        check("文件名含冒号（Windows 非法/NTFS ADS）应明确拒绝", st == 422,
              "422 明确错误（不应 500，也不应登记出无法校验的条目）", f"{st} {msg(body)}", boundary=True)

        st, body, _ = upload_fw("NUL.bin", b"RESERVED")
        # Windows 11 新构建已放开 DOS 保留设备名：NUL.bin 可能是合法普通文件（201 且可校验），
        # 老 Windows 上应明确 422；两种都不应 500/登记出无法校验的条目
        if st == 201:
            stv, bv, _ = c.post("/api/firmware/NUL.bin/verify")
            nul_ok = stv == 200 and bv.get("ok") is True
            c.delete("/api/firmware/NUL.bin")
            nul_actual = f"{st} 登记且 verify={stv}"
        else:
            nul_ok = st == 422
            nul_actual = f"{st} {msg(body)}"
        check("保留设备名 NUL.bin：明确拒绝或真实落盘可校验（随 OS），不应 500", nul_ok,
              "422 或 201+verify 通过", nul_actual, boundary=True)

        st, body, _ = c.request("POST", "/api/firmware/upload?" + urlencode({"name": "bb_nover.bin"}),
                                raw_body=b"X", content_type="application/octet-stream")
        check("上传缺 version 拒绝", st == 422, "422 参数校验", f"{st} {msg(body)}", boundary=True)

        st, body, _ = upload_fw("bb_longver.bin", b"X", version="9" * 65)
        check("version 65 字符（超上限 64）拒绝", st == 422, "422 参数校验", f"{st} {msg(body)}", boundary=True)

        # POST /api/firmware：按工作站本地路径登记
        src_dir = data_dir / "bb_src"
        src_dir.mkdir(parents=True, exist_ok=True)
        local_fw = src_dir / "bb_local.bin"
        local_bytes = b"LOCAL-FW-IMAGE" * 10
        local_fw.write_bytes(local_bytes)
        st, body, _ = c.post("/api/firmware", {"source": str(local_fw), "version": "0.9.0",
                                               "product_model": "BB-M1", "description": "本地登记"})
        check("POST /api/firmware 本地路径登记成功",
              st == 201 and body.get("name") == "bb_local.bin" and body.get("sha256") == sha256(local_bytes),
              "201 复制入仓并登记校验和", f"{st} {body}")

        st, body, _ = c.post("/api/firmware", {"source": str(src_dir / "nope.bin"), "version": "1"})
        check("登记不存在的源文件拒绝", st == 422 and "不存在" in msg(body), "422 固件文件不存在", f"{st} {msg(body)}")

        st, body, _ = c.post("/api/firmware", {"source": str(local_fw), "version": "   "})
        check("登记版本全空白拒绝", st == 422 and "版本" in msg(body), "422 固件版本不能为空", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.post("/api/firmware", {"source": str(local_fw), "version": "1", "component": "不存在的部件"})
        check("登记非法部件拒绝", st == 422 and "部件" in msg(body), "422 部件应为枚举之一", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.post("/api/firmware", {"source": str(local_fw), "version": "1", "component": "运控"})
        check("登记合法部件（运控）成功", st == 201 and body.get("component") == "运控", "201 component=运控", f"{st} {body}")

        st, body, _ = c.post("/api/firmware", {"source": str(src_dir), "version": "1"})
        check("登记源为目录拒绝", st == 422, "422 固件文件不存在", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.post(f"/api/firmware/{fw_a}/verify")
        check("verify 校验通过", st == 200 and body.get("ok") is True, "200 ok=true SHA-256 一致", f"{st} {body}")

        st, body, _ = c.post("/api/firmware/bb_not_exist.bin/verify")
        check("verify 未登记固件拒绝", st == 422 and "未登记" in msg(body), "422 固件未登记", f"{st} {msg(body)}")

        # 固件文件按内容寻址存 blobs/<sha256><扩展名>（清单条目 stored_name），篡改必须落在真实 blob 上
        fw_blob = data_dir / "firmware" / "blobs" / f"{sha256(fw_a_bytes)}.bin"
        fw_blob.write_bytes(b"TAMPERED" * 100)
        st, body, _ = c.post(f"/api/firmware/{fw_a}/verify")
        check("篡改固件 blob 文件后 verify 失败（校验和不匹配）", st == 422 and "校验和不匹配" in msg(body),
              "422 固件校验和不匹配", f"{st} {msg(body)}", boundary=True)
        fw_blob.write_bytes(fw_a_bytes)  # 恢复 blob 内容（同内容重复登记会复用已有 blob，不会重拷）
        st, body, _ = c.post(f"/api/firmware/{fw_a}/verify")
        assert st == 200 and body.get("ok") is True, f"blob 恢复失败，后续烧录用例会失真：{st} {body}"

        st, body, _ = c.delete("/api/firmware/bb_trav.bin")
        st2, body2, _ = c.post("/api/firmware/bb_trav.bin/verify")
        st3, lst, _ = c.get("/api/firmware")
        check("DELETE 固件后 verify 422 且清单不含", st == 200 and st2 == 422
              and all(e["name"] != "bb_trav.bin" for e in lst),
              "200 删除；verify 422；清单移除", f"{st}/{st2}")

        st, body, _ = c.delete("/api/firmware/bb_trav.bin")
        check("重复 DELETE 同一固件 404", st == 404 and "未登记" in msg(body), "404 固件未登记", f"{st} {msg(body)}", boundary=True)

        # 被启用流程引用的固件删除 → 409
        upload_fw("bb_ref.bin", b"REF-FW")
        st, body, _ = c.post("/api/scripts", {"definition": {
            "name": "bb-ref-flow", "product_model": "BB-M1",
            "steps": [{"id": "s1", "name": "烧录", "protocol": "simulator",
                       "actions": [{"type": "flash", "firmware": "bb_ref.bin"}]}]}})
        script_id = body.get("id") if st == 201 else None
        st2, body2, _ = c.delete("/api/firmware/bb_ref.bin")
        check("被启用流程引用的固件删除拒绝 409", st == 201 and st2 == 409 and "引用" in msg(body2),
              "流程创建 201；删除 409 正被流程引用", f"{st}/{st2} {msg(body2)}", boundary=True)
        if script_id:
            c.delete(f"/api/scripts/{script_id}")
        st, body, _ = c.delete("/api/firmware/bb_ref.bin")
        check("解除引用后固件可删除", st == 200, "200 删除成功", f"{st} {msg(body)}")

        # ================= B. 烧录后端与配置/档案 =================
        st, body, _ = c.get("/api/flashers")
        names = [e["name"] for e in body] if isinstance(body, list) else []
        sim = next((e for e in body if e["name"] == "simulator"), None) if isinstance(body, list) else None
        check("GET /api/flashers 列出 8 个后端且 simulator 可用",
              st == 200 and set(names) == {"simulator", "esptool", "pyocd", "forge_writer",
                                           "flashmagic", "cc2530", "jlink", "external_tool"}
              and sim and sim["driver_available"] is True,
              "8 后端，simulator driver_available=true", f"{st} {names}")

        st, body, _ = c.get("/api/flasher/config")
        check("GET flasher/config 默认 simulator", st == 200 and body.get("backend") == "simulator",
              "200 backend=simulator", f"{st} {body}")

        st, body, _ = c.put("/api/flasher/config", {"backend": "simulator", "config": {"step_delay_ms": 20}})
        st2, body2, _ = c.get("/api/flasher/config")
        check("PUT flasher/config 合法保存并回读", st == 200 and st2 == 200
              and body2.get("config", {}).get("step_delay_ms") == 20,
              "200 保存；GET 回读 step_delay_ms=20", f"{st}/{st2} {body2}")

        st, body, _ = c.put("/api/flasher/config", {"backend": "nope_backend", "config": {}})
        check("PUT flasher/config 未知 backend 拒绝", st == 422 and "不支持" in msg(body),
              "422 不支持的烧录后端", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.put("/api/flasher/config", {"backend": "", "config": {}})
        check("PUT flasher/config 空 backend 拒绝", st == 422, "422 参数校验", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.put("/api/flasher/config", {"backend": "x" * 33, "config": {}})
        check("PUT flasher/config backend 33 字符拒绝", st == 422, "422 参数校验", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.put("/api/flasher/config", {"backend": "simulator", "config": [1, 2]})
        check("PUT flasher/config config 非对象拒绝", st == 422, "422 参数校验", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.get("/api/flasher/profiles")
        check("GET profiles 初始含 default 通道（simulator）",
              st == 200 and body.get("default") == "default"
              and body["profiles"][0]["backend"] == "simulator",
              "200 default=default simulator", f"{st} {body}")

        two = {"default": "simfast", "profiles": [
            {"name": "simfast", "backend": "simulator", "config": {"step_delay_ms": 5}},
            {"name": "simslow", "backend": "simulator", "config": {"step_delay_ms": 400}},
            {"name": "simfail", "backend": "simulator", "config": {"fail_at_stage": "写入固件", "step_delay_ms": 5}},
        ]}
        st, body, _ = c.put("/api/flasher/profiles", two)
        st2, body2, _ = c.get("/api/flasher/profiles")
        st3, body3, _ = c.get("/api/flasher/config")
        check("PUT profiles 多通道保存并同步默认通道视图",
              st == 200 and st2 == 200 and body2.get("default") == "simfast"
              and len(body2["profiles"]) == 3 and body3.get("config", {}).get("step_delay_ms") == 5,
              "200；GET profiles 3 通道；config 视图=simfast", f"{st}/{st2}/{st3}")

        dup = {"default": "a", "profiles": [
            {"name": "a", "backend": "simulator", "config": {}},
            {"name": "a", "backend": "simulator", "config": {}}]}
        st, body, _ = c.put("/api/flasher/profiles", dup)
        check("profiles 通道名重复拒绝", st == 422 and "重复" in msg(body), "422 通道名字重复", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.put("/api/flasher/profiles", {"default": "a", "profiles": []})
        check("profiles 空列表拒绝", st == 422, "422 至少一条通道", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.put("/api/flasher/profiles", {"default": "ghost", "profiles": [
            {"name": "a", "backend": "simulator", "config": {}}]})
        check("profiles 默认通道不在列表拒绝", st == 422 and "不在" in msg(body), "422 默认通道不存在", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.put("/api/flasher/profiles", {"default": "a", "profiles": [
            {"name": "a", "backend": "ghost", "config": {}}]})
        check("profiles 未知 backend 拒绝", st == 422 and "不支持" in msg(body), "422 后端不支持", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.put("/api/flasher/profiles", {"default": "n" * 41, "profiles": [
            {"name": "n" * 41, "backend": "simulator", "config": {}}]})
        check("profiles 通道名 41 字符拒绝", st == 422, "422 参数校验", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.put("/api/flasher/profiles", {"default": "a", "profiles": [
            {"name": "a", "backend": "simulator", "config": "notdict"}]})
        check("profiles config 非对象拒绝", st == 422, "422 参数校验", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.put("/api/flasher/profiles", {"default": "n" * 40, "profiles": [
            {"name": "n" * 40, "backend": "simulator", "config": {}}]})
        check("profiles 通道名 40 字符（上限）接受", st == 200, "200 保存成功", f"{st} {msg(body)}", boundary=True)
        c.put("/api/flasher/profiles", two)  # 恢复测试通道

        st, body, _ = c.post("/api/flasher/test", {"backend": "simulator", "config": {}})
        check("flasher/test simulator 连接测试成功", st == 200 and body.get("ok") is True,
              "200 ok=true 仿真烧录器就绪", f"{st} {body}")

        st, body, _ = c.post("/api/flasher/test", {"backend": "external_tool", "config": {}})
        check("flasher/test external_tool 未配命令：明确不可用不 500",
              st == 200 and body.get("ok") is False and "命令" in msg(body),
              "200 ok=false 未配置烧录命令模板", f"{st} {body}")

        st, body, _ = c.post("/api/flasher/test", {"backend": "flashmagic",
                                                  "config": {"tool_path": "Z:/nope/fm.exe", "serialport": "COM99"}})
        check("flasher/test flashmagic 工具不存在：明确不可用不 500",
              st == 200 and body.get("ok") is False, "200 ok=false 工具不存在", f"{st} {body}")

        st, body, _ = c.post("/api/flasher/test", {"backend": "forge_writer", "config": {"tool_path": "Z:/nope/fw.exe"}})
        check("flasher/test forge_writer 工具不存在：明确不可用不 500",
              st == 200 and body.get("ok") is False, "200 ok=false 工具不存在", f"{st} {body}")

        st, body, _ = c.post("/api/flasher/test", {"backend": "cc2530", "config": {"tool_path": "Z:/nope/cc.exe"}})
        check("flasher/test cc2530 工具不存在：明确不可用不 500",
              st == 200 and body.get("ok") is False, "200 ok=false 工具不存在", f"{st} {body}")

        st, body, _ = c.post("/api/flasher/test", {"backend": "ghost", "config": {}})
        check("flasher/test 未知后端拒绝", st == 422 and "不支持" in msg(body), "422 不支持的烧录后端", f"{st} {msg(body)}", boundary=True)

        # ================= C. 烧录任务 =================
        sn1 = unique_sn("FLS")
        st, body, _ = submit([{"profile": "simfast", "firmware": fw_a, "sn": sn1}])
        job1 = body[0] if st == 201 and isinstance(body, list) and body else {}
        check("POST flash-jobs（simfast+固件+SN）创建任务",
              st == 201 and job1.get("status") in ("QUEUED", "RUNNING") and job1.get("sn") == sn1
              and job1.get("firmware_sha256") == sha256(fw_a_bytes),
              "201 QUEUED/RUNNING，SN/固件校验和快照正确", f"{st} {body}")

        done1 = wait_job(job1["id"]) if job1 else {}
        check("任务轮询到 OK（progress=100）", done1.get("status") == "OK" and done1.get("progress") == 100,
              "status=OK progress=100", f"{done1.get('status')} {done1.get('progress')} {done1.get('message')}")

        st, body, _ = c.get(f"/api/flash-records?sn={sn1}")
        rec1 = body["items"][0] if st == 200 and body.get("items") else {}
        check("烧录记录可查且字段正确", st == 200 and body.get("total") == 1
              and rec1.get("ok") is True and rec1.get("backend") == "simulator"
              and rec1.get("firmware_sha256") == sha256(fw_a_bytes) and rec1.get("has_log") is True,
              "total=1 ok=true backend=simulator sha256 一致 has_log", f"{st} {rec1}")

        st, body, _ = c.get(f"/api/flash-records/{rec1.get('id', 0)}/log")
        check("记录日志可下载且含阶段时间线", st == 200 and isinstance(body, str)
              and "写入固件" in body and "[OK ]" in body,
              "200 文本含 写入固件/[OK ]", f"{st} {str(body)[:120]}")

        sn_slow = unique_sn("SLOW")
        st, body, _ = submit([{"profile": "simslow", "firmware": fw_a, "sn": sn_slow}])
        job_slow = body[0] if st == 201 else {}
        running = wait_active_status(job_slow.get("id", 0), "RUNNING")
        check("active 列表可见运行中任务", running is not None,
              "active 含该任务 status=RUNNING", f"{running}")
        wait_job(job_slow["id"])

        st, body, _ = submit([{"profile": "simfast", "firmware": fw_a}])
        auto_job = body[0] if st == 201 else {}
        auto_ok = st == 201 and str(auto_job.get("sn", "")).startswith("AUTO-") and len(auto_job.get("sn", "")) == 11
        wait_job(auto_job["id"]) if auto_job else None
        check("未填 SN 自动生成 AUTO-XXXXXX 编号", auto_ok, "201 sn=AUTO-000001 形式", f"{st} {auto_job.get('sn')}", boundary=True)

        # 排队取消 / 运行中取消 / 删除保护：并行=1 + 慢速通道
        c.put("/api/settings", {"flash_job_parallel": 1})
        sn_a, sn_b = unique_sn("CA"), unique_sn("CB")
        st, body, _ = submit([{"profile": "simslow", "firmware": fw_a, "sn": sn_a}])
        job_a = body[0]
        wait_active_status(job_a["id"], "RUNNING")
        st, body, _ = submit([{"profile": "simslow", "firmware": fw_a, "sn": sn_b}])
        job_b = body[0]
        st_q, active, _ = c.get("/api/flash-jobs/active")
        b_queued = any(j["id"] == job_b["id"] and j["status"] == "QUEUED" for j in active)
        check("并行=1 时第二个任务排队（active 可见 QUEUED）", st == 201 and b_queued,
              "201；active 含 QUEUED", f"{st} {[(j['id'], j['status']) for j in active]}", boundary=True)

        st, body, _ = c.post(f"/api/flash-jobs/{job_b['id']}/cancel")
        check("取消排队任务 → CANCELLED", st == 200 and body.get("status") == "CANCELLED",
              "200 status=CANCELLED", f"{st} {body}")

        st, body, _ = c.post(f"/api/flash-jobs/{job_a['id']}/cancel")
        check("取消运行中任务拒绝 409（半砖保护）", st == 409 and "不支持中途取消" in msg(body),
              "409 已在执行不支持中途取消", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.delete(f"/api/flash-jobs/{job_a['id']}")
        check("删除运行中任务拒绝 409", st == 409, "409 还在排队/执行中", f"{st} {msg(body)}", boundary=True)

        wait_job(job_a["id"])
        st, body, _ = c.post(f"/api/flash-jobs/{job_a['id']}/cancel")
        check("取消已完成任务拒绝 409", st == 409, "409 已在执行（OK）", f"{st} {msg(body)}", boundary=True)
        c.put("/api/settings", {"flash_job_parallel": 4})

        st, body, _ = c.post("/api/flash-jobs/999999/cancel")
        check("取消不存在任务 409 明确错误", st == 409 and "不存在" in msg(body), "409 任务不存在", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.delete(f"/api/flash-jobs/{job_a['id']}")
        st2, body2, _ = c.get(f"/api/flash-records?sn={sn_a}")
        check("删除已结束任务成功且追溯记录保留", st == 200 and st2 == 200 and body2.get("total") == 1,
              "200 删除；records 仍可按 SN 查到", f"{st}/{st2}")

        st, body, _ = submit([{"profile": "simfast", "firmware": fw_a, "sn": unique_sn()},
                              {"profile": "simfast", "firmware": fw_a, "sn": unique_sn()}])
        check("同批两次选同一通道拒绝 409", st == 409 and "两次" in msg(body), "409 同一通道一次只能烧一台", f"{st} {msg(body)}", boundary=True)

        st, body, _ = submit([{"backend": "flashmagic", "config": {"serialport": "COM99"}, "firmware": fw_a},
                              {"backend": "flashmagic", "config": {"serialport": "COM99"}, "firmware": fw_a}])
        check("同批两个任务挤同一串口拒绝 409", st == 409 and "两次" in msg(body), "409 同一串口一次只能烧一台", f"{st} {msg(body)}", boundary=True)

        st, body, _ = submit([{"backend": "flashmagic", "config": {}, "firmware": fw_a}])
        check("串口后端未选串口拒绝 409", st == 409 and "串口" in msg(body), "409 未选择串口", f"{st} {msg(body)}", boundary=True)

        st, body, _ = submit([{"profile": "ghost_profile", "firmware": fw_a}])
        check("不存在的烧录通道拒绝 409", st == 409 and "不存在" in msg(body), "409 通道不存在", f"{st} {msg(body)}")

        st, body, _ = submit([{"profile": "simfast", "firmware": "bb_ghost.bin"}])
        check("固件未登记拒绝 409", st == 409 and "未登记" in msg(body), "409 固件未登记", f"{st} {msg(body)}")

        st, body, _ = c.post("/api/flash-jobs", {"items": []})
        check("空 items 拒绝 422", st == 422, "422 至少一条任务", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.post("/api/flash-jobs", {"items": [{"profile": "simfast", "firmware": fw_a}] * 33})
        check("33 条任务（超上限 32）拒绝 422", st == 422, "422 参数校验", f"{st} {msg(body)}", boundary=True)

        st, body, _ = submit([{"backend": "ghost_backend", "firmware": fw_a}])
        check("未知手动烧录方式拒绝 409", st == 409 and "不支持" in msg(body), "409 烧录方式不支持", f"{st} {msg(body)}", boundary=True)

        upload_fw("bb_pm.bin", b"PRODUCT-FW", product_model="BB-P1")
        st, body, _ = submit([{"profile": "simfast", "firmware": "bb_pm.bin", "product_model": "BB-P2"}])
        check("固件产品与所选产品不一致拒绝", st in (409, 422) and "不一致" in msg(body),
              "4xx 明确产品不一致（源码 409）", f"{st} {msg(body)}", boundary=True)

        sn_fail = unique_sn("FAIL")
        st, body, _ = submit([{"profile": "simfail", "firmware": fw_a, "sn": sn_fail}])
        job_fail = body[0] if st == 201 else {}
        done_fail = wait_job(job_fail["id"]) if job_fail else {}
        st2, body2, _ = c.get(f"/api/flash-records?sn={sn_fail}")
        rec_fail = body2["items"][0] if st2 == 200 and body2.get("items") else {}
        check("注入失败（fail_at_stage=写入固件）→ 任务 FAIL 且失败记录留痕",
              done_fail.get("status") == "FAIL" and "写入固件" in str(done_fail.get("message"))
              and rec_fail.get("ok") is False and rec_fail.get("has_log") is True,
              "任务 FAIL 消息含阶段；记录 ok=false 有日志", f"{done_fail.get('status')} {done_fail.get('message')} {rec_fail}")

        st, body, _ = submit([{"backend": "simulator", "config": {"step_delay_ms": 5}, "firmware": fw_a, "sn": unique_sn()}])
        manual_job = body[0] if st == 201 else {}
        done_manual = wait_job(manual_job["id"]) if manual_job else {}
        check("行内手动方式（backend+config，无 profile）烧录成功",
              st == 201 and done_manual.get("status") == "OK" and "烧录台-simulator" in str(manual_job.get("profile")),
              "201 → OK，展示名 烧录台-simulator-*", f"{st} {manual_job.get('profile')} {done_manual.get('status')}")

        st, body, _ = c.delete("/api/flash-jobs")
        st2, hist, _ = c.get("/api/flash-jobs")
        st3, recs, _ = c.get(f"/api/flash-records?sn={sn1}")
        check("清空历史任务：任务清空但追溯保留",
              st == 200 and body.get("cleared", 0) >= 1 and hist == [] and recs.get("total") == 1,
              "200 cleared>=1；历史空；records 保留", f"{st} {body} hist={len(hist)}")

        st, body, _ = c.get("/api/flash-jobs?limit=0")
        check("flash-jobs limit=0 拒绝 422", st == 422, "422 参数校验", f"{st} {msg(body)}", boundary=True)
        st, body, _ = c.get("/api/flash-jobs?limit=201")
        check("flash-jobs limit=201 拒绝 422", st == 422, "422 参数校验", f"{st} {msg(body)}", boundary=True)

        # ================= D. 烧录记录查询/导出 =================
        st, body, _ = c.get("/api/flash-records?ok=1&limit=200")
        all_ok = st == 200 and body.get("total", 0) >= 1 and all(i["ok"] is True for i in body["items"])
        st2, body2, _ = c.get("/api/flash-records?ok=0")
        all_fail = st2 == 200 and body2.get("total", 0) >= 1 and all(i["ok"] is False for i in body2["items"])
        check("记录按结果筛选 ok=1/ok=0 正确", all_ok and all_fail,
              "ok=1 全成功；ok=0 全失败", f"{st}/{st2} totals={body.get('total')}/{body2.get('total')}")

        st, body, _ = c.get("/api/flash-records?ok=2")
        check("记录结果筛选非法值 ok=2 拒绝 422", st == 422, "422 应为 1 或 0", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.get("/api/flash-records?date_from=2026-13-99")
        check("记录日期格式非法拒绝 422", st == 422, "422 日期格式 YYYY-MM-DD", f"{st} {msg(body)}", boundary=True)

        today = time.strftime("%Y-%m-%d")
        yesterday = time.strftime("%Y-%m-%d", time.localtime(time.time() - 86400))
        st, body, _ = c.get(f"/api/flash-records?date_from={today}")
        st2, body2, _ = c.get(f"/api/flash-records?date_to={today}")
        st3, body3, _ = c.get(f"/api/flash-records?date_to={yesterday}")
        check("日期边界：date_from/date_to 含当天（闭区间），date_to=昨天不含今天",
              st == 200 and body.get("total", 0) >= 1 and st2 == 200 and body2.get("total", 0) >= 1
              and st3 == 200 and body3.get("total") == 0,
              "from=今天 total>=1；to=今天 total>=1；to=昨天 total=0",
              f"{body.get('total')}/{body2.get('total')}/{body3.get('total')}", boundary=True)

        st, body, _ = c.get(f"/api/flash-records?sn={sn1[-8:]}")
        check("SN 模糊筛选命中子串", st == 200 and body.get("total") == 1 and body["items"][0]["sn"] == sn1,
              "total=1 且 SN 完整返回", f"{st} {body.get('total')}")

        st, body, _ = c.get("/api/flash-records?limit=0")
        check("记录 limit=0 拒绝 422", st == 422, "422 参数校验", f"{st} {msg(body)}", boundary=True)
        st, body, _ = c.get("/api/flash-records?offset=-1")
        check("记录 offset=-1 拒绝 422", st == 422, "422 参数校验", f"{st} {msg(body)}", boundary=True)

        st, body, hdrs = c.get("/api/flash-records/export.csv")
        csv_ok = (st == 200 and isinstance(body, str) and body.startswith("\ufeff")
                  and "记录号,SN,产品,烧录结果" in body and sn1 in body and sn_fail in body
                  and "text/csv" in hdrs.get("content-type", "")
                  and "attachment" in hdrs.get("content-disposition", ""))
        check("export.csv：BOM/表头/内容/下载头正确", csv_ok,
              "200 BOM+表头+两条 SN 记录+attachment", f"{st} {str(body)[:100]}")

        st, body, _ = c.get("/api/flash-records/export.csv?ok=0")
        lines = [ln for ln in str(body).splitlines()[1:] if ln.strip()]
        check("export.csv 按 ok=0 筛选只含失败记录", st == 200 and lines and all(",失败," in ln for ln in lines),
              "全部数据行含 失败", f"{st} rows={len(lines)}")

        st, body, _ = c.get("/api/flash-records/999999/log")
        check("不存在记录下载日志 404", st == 404 and "不存在" in msg(body), "404 记录不存在", f"{st} {msg(body)}", boundary=True)
        st, body, _ = c.get("/api/flash-records/abc/log")
        check("记录 id 非整数 422", st == 422, "422 参数校验", f"{st} {msg(body)}", boundary=True)

        # ================= E. Carvera 手动控制（内置仿真） =================
        st, body, _ = c.post("/api/manual/carvera/execute", {"operation": "status"})
        check("未连接时 execute 拒绝 409", st == 409 and "未连接" in msg(body), "409 设备未连接", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.post("/api/manual/carvera/connect", {"transport": "simulator"})
        conn = body.get("connection", {}) if isinstance(body, dict) else {}
        check("connect 内置仿真成功并返回状态", st == 200 and body.get("ok") is True
              and conn.get("connected") is True and body.get("status", {}).get("state") == "Idle",
              "200 ok=true connected=true state=Idle", f"{st} {msg(body)}")

        st, body, _ = c.get("/api/manual/carvera/connection")
        check("connection 状态：connected=true transport=simulator",
              st == 200 and body.get("connected") is True and body.get("transport") == "simulator",
              "200 connected=true simulator", f"{st} {body}")

        st, body, _ = c.post("/api/manual/carvera/execute", {"operation": "status"})
        result = body.get("result") if isinstance(body, dict) else None
        check("execute status 返回结构化状态", st == 200 and isinstance(result, dict)
              and result.get("state") == "Idle" and "mpos" in result,
              "200 result.state=Idle 含 mpos", f"{st} {str(result)[:120]}")

        st, body, _ = c.post("/api/manual/carvera/execute", {"operation": "version"})
        check("execute version 返回仿真固件版本", st == 200 and body.get("result") == "0.0.13.0.0.9",
              "200 result=0.0.13.0.0.9（仿真器对齐 A1S 新一代固件默认版本）", f"{st} {body}")

        for percent, expect_ok, label in ((50, True, "下界 50"), (200, True, "上界 200"),
                                          (49, False, "下界外 49"), (201, False, "上界外 201")):
            st, body, _ = c.post("/api/manual/carvera/execute",
                                 {"operation": "set_feed_override", "params": {"percent": percent}})
            if expect_ok:
                check(f"倍率边界 {label} 接受", st == 200, "200 ok", f"{st} {msg(body)}", boundary=True)
            else:
                check(f"倍率边界 {label} 拒绝 422", st == 422 and "50~200" in msg(body),
                      "422 倍率取值范围 50~200", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.post("/api/manual/carvera/execute", {"operation": "no_such_op"})
        check("execute 未知操作拒绝 422", st == 422 and "不支持" in msg(body), "422 不支持的 Carvera 操作", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.post("/api/manual/carvera/execute", {"operation": "play", "params": {"path": "/sd/gcodes/nope.nc"}})
        check("play 不存在文件拒绝 422（设备返回错误）", st == 422 and "open file failed" in msg(body),
              "422 设备返回错误 Error:open file failed[P0]（仿真器对齐真机文案）", f"{st} {msg(body)}", boundary=True)

        raw_status = pack(0xA1, b"?")
        st, body, _ = c.post("/api/manual/carvera/frame", {"mode": "text", "data": "?"})
        check("frame text '?' 组帧：0xA1 + 独立 CRC16 核对",
              st == 200 and body.get("type") == 0xA1 and body.get("frame_hex") == raw_status.hex(" ").upper()
              and body.get("length") == len(raw_status),
              f"200 type=161 frame_hex={raw_status.hex(' ').upper()}", f"{st} {body}")

        st, body, _ = c.post("/api/manual/carvera/frame", {"mode": "text", "data": "version"})
        check("frame text 'version' 组帧为 0xA2 多字节指令", st == 200 and body.get("type") == 0xA2
              and body.get("payload_text") == "version", "200 type=162 payload=version", f"{st} {body}")

        st, body, _ = c.post("/api/manual/carvera/frame", {"mode": "hex", "data": raw_status.hex(" ")})
        check("frame hex 合法帧解析回读", st == 200 and body.get("type") == 0xA1 and body.get("payload_text") == "?",
              "200 type=161 payload=?", f"{st} {body}")

        bad_crc = bytearray(raw_status); bad_crc[-3] ^= 0xFF
        st, body, _ = c.post("/api/manual/carvera/frame", {"mode": "hex", "data": bytes(bad_crc).hex(" ")})
        check("frame hex CRC 错误拒绝 422", st == 422 and "CRC16" in msg(body), "422 CRC16 校验失败", f"{st} {msg(body)}", boundary=True)

        bad_head = b"\x86\x69" + raw_status[2:]
        st, body, _ = c.post("/api/manual/carvera/frame", {"mode": "hex", "data": bad_head.hex(" ")})
        check("frame hex 帧头错误拒绝 422", st == 422 and "帧头" in msg(body), "422 帧头不正确", f"{st} {msg(body)}", boundary=True)

        bad_tail = raw_status[:-2] + b"\x55\xAB"
        st, body, _ = c.post("/api/manual/carvera/frame", {"mode": "hex", "data": bad_tail.hex(" ")})
        check("frame hex 帧尾错误拒绝 422", st == 422 and "帧尾" in msg(body), "422 帧尾不正确", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.post("/api/manual/carvera/frame", {"mode": "hex", "data": "86 68 00 03 A1"})
        check("frame hex 太短（<7 字节）拒绝 422", st == 422 and "太短" in msg(body), "422 帧太短", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.post("/api/manual/carvera/frame", {"mode": "hex", "data": "866"})
        check("frame hex 奇数个字符拒绝 422", st == 422 and "偶数" in msg(body), "422 HEX 字符个数必须是偶数", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.post("/api/manual/carvera/frame", {"mode": "hex", "data": "ZZ YY"})
        check("frame hex 非十六进制字符拒绝 422", st == 422 and "十六进制" in msg(body), "422 非十六进制字符", f"{st} {msg(body)}", boundary=True)

        bad_len = bytearray(raw_status); bad_len[3] += 1
        st, body, _ = c.post("/api/manual/carvera/frame", {"mode": "hex", "data": bytes(bad_len).hex(" ")})
        check("frame hex 长度字段与实际不符拒绝 422", st == 422 and "长度" in msg(body), "422 帧长度不符", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.post("/api/manual/carvera/frame", {"mode": "oct", "data": "?"})
        check("frame 非法 mode 拒绝 422", st == 422, "422 参数校验", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.post("/api/manual/carvera/execute",
                             {"operation": "raw_frame", "params": {"frame": raw_status.hex(" "), "timeout_ms": 1500}})
        result = body.get("result", {}) if isinstance(body, dict) else {}
        received = result.get("received", [])
        check("execute raw_frame 原始帧收发：发 0xA1 收 0x81 状态帧",
              st == 200 and result.get("sent", {}).get("type") == 0xA1
              and any(f.get("type") == 0x81 and "Idle" in f.get("text", "") for f in received),
              "200 sent.type=161 received 含 0x81 Idle", f"{st} {str(received)[:150]}")

        st, body, _ = c.post("/api/manual/carvera/execute",
                             {"operation": "raw_frame", "params": {"frame": bytes(bad_crc).hex(" ")}})
        check("execute raw_frame 坏帧拒绝 422（不打进设备）", st == 422 and "帧解析失败" in msg(body),
              "422 帧解析失败 CRC16", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.get("/api/manual/carvera/comm-log?limit=500")
        total = body.get("total", 0) if isinstance(body, dict) else 0
        st2, body2, _ = c.get("/api/manual/carvera/comm-log?limit=1")
        check("comm-log 有收发记录且 limit=1 只回 1 条",
              st == 200 and total > 0 and st2 == 200 and len(body2.get("entries", [])) == 1
              and body2["entries"][0].get("direction") in ("TX", "RX", "EVT", "ERR"),
              "total>0；limit=1 entries 长度 1", f"{st}/{st2} total={total}")

        st, body, _ = c.get("/api/manual/carvera/comm-log?limit=0")
        check("comm-log limit=0 拒绝 422", st == 422, "422 参数校验", f"{st} {msg(body)}", boundary=True)
        st, body, _ = c.get("/api/manual/carvera/comm-log?limit=501")
        check("comm-log limit=501 拒绝 422", st == 422, "422 参数校验", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.delete("/api/manual/carvera/comm-log")
        st2, body2, _ = c.get("/api/manual/carvera/comm-log")
        check("DELETE comm-log 清空", st == 200 and st2 == 200 and body2.get("total") == 0,
              "200 清空；total=0", f"{st}/{st2} total={body2.get('total')}")

        st, body, _ = c.get("/api/protocols/carvera/files?path=/sd/gcodes")
        entries = body.get("entries", []) if isinstance(body, dict) else []
        check("设备文件列表（仿真目录）含 demo.nc", st == 200
              and any(e["name"] == "demo.nc" and e["path"] == "/sd/gcodes/demo.nc" for e in entries),
              "200 entries 含 /sd/gcodes/demo.nc", f"{st} {entries}")

        st, body, _ = c.get("/api/protocols/carvera/files?path=/etc")
        check("设备路径不以 /sd 开头拒绝 422", st == 422 and "/sd" in msg(body), "422 必须以 /sd 开头", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.get("/api/protocols/carvera/files?path=/sd/no_such_dir")
        check("设备目录不存在拒绝 422", st == 422 and "directory" in msg(body).lower(),
              "422 Could not open directory", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.post("/api/manual/carvera/disconnect")
        st2, body2, _ = c.get("/api/manual/carvera/connection")
        check("disconnect 断开且 connection=false", st == 200 and "断开" in msg(body)
              and st2 == 200 and body2.get("connected") is False,
              "200 已断开；connected=false", f"{st}/{st2} {body2}")

        st, body, _ = c.post("/api/manual/carvera/execute", {"operation": "status"})
        check("断开后 execute 拒绝 409", st == 409 and "未连接" in msg(body), "409 设备未连接", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.post("/api/manual/carvera/disconnect")
        check("重复 disconnect 提示当前没有连接", st == 200 and "没有连接" in msg(body),
              "200 当前没有连接", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.get("/api/protocols/carvera/files")
        check("未连接时文件列表回退保存配置（默认仿真）仍可用", st == 200 and body.get("entries"),
              "200 entries 非空（临时建连即释放）", f"{st} {str(body)[:120]}")

        started = time.monotonic()
        st, body, _ = c.get("/api/manual/carvera/discover?timeout_ms=200")
        elapsed = time.monotonic() - started
        check("discover 无设备：200 空列表且按时返回不崩溃",
              st == 200 and isinstance(body.get("devices"), list) and elapsed < 5,
              "200 devices=[]，约 0.2s 返回", f"{st} {body} elapsed={elapsed:.2f}s", boundary=True)

        st, body, _ = c.get("/api/manual/carvera/discover?timeout_ms=199")
        check("discover timeout_ms=199（低于下界）拒绝 422", st == 422, "422 参数校验", f"{st} {msg(body)}", boundary=True)
        st, body, _ = c.get("/api/manual/carvera/discover?timeout_ms=10001")
        check("discover timeout_ms=10001（超上界）拒绝 422", st == 422, "422 参数校验", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.get("/api/manual/carvera/ports")
        check("ports 串口枚举接口可用", st == 200 and isinstance(body.get("ports"), list)
              and "driver_available" in body, "200 ports 列表 + driver_available", f"{st} {str(body)[:120]}")

        st, body, _ = c.post("/api/manual/carvera/connect", {"transport": "carrier_pigeon"})
        check("connect 非法 transport 拒绝 422", st == 422, "422 连接方式仅支持…", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.post("/api/manual/carvera/connect", {"transport": "tcp", "host": ""})
        check("connect tcp 空 host 拒绝 422", st == 422 and "IP" in msg(body), "422 请填写 IP", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.post("/api/manual/carvera/connect", {"transport": "tcp", "host": "127.0.0.1", "tcp_port": 0})
        check("connect tcp 端口 0 拒绝 422", st == 422 and "端口" in msg(body), "422 TCP 端口超出范围", f"{st} {msg(body)}", boundary=True)
        st, body, _ = c.post("/api/manual/carvera/connect", {"transport": "tcp", "host": "127.0.0.1", "tcp_port": 65536})
        check("connect tcp 端口 65536 拒绝 422", st == 422 and "端口" in msg(body), "422 TCP 端口超出范围", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.post("/api/manual/carvera/connect", {"transport": "serial", "port": ""})
        check("connect serial 无串口且无 MakeraZ1：422 明确错误", st == 422, "422 串口错误说明", f"{st} {msg(body)}", boundary=True)

        st, body, _ = c.post("/api/manual/carvera/connect", {"transport": "simulator", "timeout_ms": 1})
        check("connect timeout_ms=1 被钳到下界仍成功", st == 200 and body.get("ok") is True,
              "200（钳到 200ms）", f"{st} {msg(body)}", boundary=True)
        c.post("/api/manual/carvera/disconnect")

        # ================= F. 权限 =================
        anon = Client(env.base_url, MODULE)
        st, body, _ = anon.get("/api/firmware")
        check("未登录访问固件仓 401", st == 401, "401 登录已失效", f"{st} {msg(body)}")

        st, body, _ = c.post("/api/auth/users", {"username": "bbop", "display_name": "BB操作工",
                                                 "role": "operator", "password": "bbpass1234"})
        st2, body2, _ = c.post("/api/auth/users", {"username": "bbflash", "display_name": "BB烧录工",
                                                   "role": "operator", "password": "bbpass1234", "features": ["flash"]})
        op = Client(env.base_url, MODULE)
        fl = Client(env.base_url, MODULE)
        assert op.login("bbop", "bbpass1234")[0] == 200
        assert fl.login("bbflash", "bbpass1234")[0] == 200

        st, body, _ = op.request("POST", "/api/firmware/upload?" + urlencode({"name": "op.bin", "version": "1"}),
                                 raw_body=b"X", content_type="application/octet-stream")
        check("operator（默认功能）上传固件 403", st == 403, "403 没有该功能的访问权限", f"{st} {msg(body)}")

        st, body, _ = op.delete(f"/api/firmware/{fw_a}")
        check("operator 删除固件 403", st == 403, "403", f"{st} {msg(body)}")

        st, body, _ = op.post("/api/flash-jobs", {"items": [{"profile": "simfast", "firmware": fw_a}]})
        check("operator 提交烧录任务 403", st == 403, "403", f"{st} {msg(body)}")

        st, body, _ = op.get("/api/flash-records")
        check("operator 查烧录记录 200（默认含 reports 功能）", st == 200 and "items" in body,
              "200（reports 功能放行）", f"{st} {msg(body)}")

        st, body, _ = op.post("/api/manual/carvera/connect", {"transport": "simulator"})
        check("operator 手动控制连接 403（无 manual 功能）", st == 403, "403", f"{st} {msg(body)}")

        st, body, _ = op.put("/api/flasher/config", {"backend": "simulator", "config": {}})
        check("operator 改烧录配置 403", st == 403, "403", f"{st} {msg(body)}")

        st, body, _ = fl.get("/api/firmware")
        check("仅 flash 功能账号读固件仓 200", st == 200 and isinstance(body, list), "200（flash 放行只读）", f"{st} {msg(body)}")

        st, body, _ = fl.request("POST", "/api/firmware/upload?" + urlencode({"name": "fl.bin", "version": "1"}),
                                 raw_body=b"X", content_type="application/octet-stream")
        check("仅 flash 功能账号上传固件 403（写需 firmware 功能）", st == 403, "403", f"{st} {msg(body)}")

        st, body, _ = fl.post("/api/flash-jobs", {"items": [{"profile": "simfast", "firmware": fw_a, "sn": unique_sn("FL")}]})
        fl_job = body[0] if st == 201 else {}
        if fl_job:
            wait_job(fl_job["id"])
        check("仅 flash 功能账号提交烧录任务 201", st == 201, "201（flash 功能）", f"{st} {msg(body)}")

        st, body, _ = fl.get("/api/manual/carvera/connection")
        check("仅 flash 功能账号访问手动控制 403", st == 403, "403", f"{st} {msg(body)}")

        # ================= G. 环境不具备（SKIP，不算失败） =================
        cid = nid()
        rec.skip(cid, "真实硬件烧录后端联机烧录（jlink/esptool/pyocd/flashmagic/forge_writer/cc2530）",
                 "本机无真实烧录器/探针与厂商工具，无法联机烧录（环境不具备记 SKIP）；"
                 "烧录任务全流程已用 simulator 仿真后端覆盖，各硬件后端探测路径的"
                 "明确不可用应答（不 500）已由 flasher/test 用例验证")

        # ================= 覆盖率统计 =================
        required = {
            "GET /api/firmware", "POST /api/firmware", "POST /api/firmware/upload",
            "DELETE /api/firmware/{name}", "POST /api/firmware/{name}/verify",
            "GET /api/flashers", "GET /api/flasher/config", "PUT /api/flasher/config",
            "GET /api/flasher/profiles", "PUT /api/flasher/profiles", "POST /api/flasher/test",
            "GET /api/flash-jobs", "POST /api/flash-jobs", "DELETE /api/flash-jobs",
            "GET /api/flash-jobs/active", "DELETE /api/flash-jobs/{job_id}", "POST /api/flash-jobs/{job_id}/cancel",
            "GET /api/flash-records", "GET /api/flash-records/export.csv", "GET /api/flash-records/{record_id}/log",
            "POST /api/manual/carvera/connect", "POST /api/manual/carvera/disconnect",
            "GET /api/manual/carvera/connection", "GET /api/manual/carvera/discover",
            "GET /api/manual/carvera/ports", "POST /api/manual/carvera/execute",
            "POST /api/manual/carvera/frame", "GET /api/manual/carvera/comm-log",
            "DELETE /api/manual/carvera/comm-log", "GET /api/protocols/carvera/files",
        }
        hits = set()
        hits_path = RESULTS_DIR / f"hits_{MODULE}.jsonl"
        if hits_path.exists():
            for line in hits_path.read_text(encoding="utf-8").splitlines():
                item = json.loads(line)
                if item.get("hit"):
                    hits.add(item["hit"])
        missing = required - hits
        print(f"\n接口命中：{len(required & hits)}/{len(required)}；未命中：{sorted(missing) or '无'}")

        cases = [json.loads(ln) for ln in (RESULTS_DIR / f"cases_{MODULE}.jsonl").read_text(encoding="utf-8").splitlines()]
        passed = sum(1 for x in cases if x["status"] == "PASS")
        skipped = sum(1 for x in cases if x["status"] == "SKIP")
        failed = len(cases) - passed - skipped
        boundary = sum(1 for x in cases if x["boundary"])
        print(f"用例 {len(cases)}：PASS {passed} / FAIL {failed} / SKIP {skipped}；边界用例 {boundary}")
        for x in cases:
            if x["status"] == "FAIL" and x["severity"] != "阻塞":
                print(f"  FAIL {x['id']} {x['title']} | 期望 {x['expected']} | 实际 {x['actual']}")
        return 0
    except Exception as exc:  # noqa: BLE001 - 驱动脚本中途异常也要落一条失败用例，汇总照常出
        record_crash(MODULE, exc)
        return 1
    finally:
        env.stop()


if __name__ == "__main__":
    sys.exit(main())