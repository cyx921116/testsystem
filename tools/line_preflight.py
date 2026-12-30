"""按批准清单核对多终端配置。只登录、读取和退出，不触发测试、同步、设备操作或 MES 上传。"""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx


def audit(plan: dict, snapshots: list[dict]) -> list[str]:
    problems = []
    pcs = plan["terminals"]
    if not pcs or len(pcs) != len(snapshots):
        return ["实收终端数与清单不一致，或清单为空"]
    seen = set()
    definitions = {}
    for index, (pc, snapshot) in enumerate(zip(pcs, snapshots, strict=True), 1):
        name = pc.get("name") or f"PC{index}"

        def require(ok, message):
            if not ok:
                problems.append(f"{name} · {message}")

        status, settings, mes = snapshot["status"], snapshot["settings"], snapshot["mes"]
        cfg = status["config"]
        did = status["device_id"]
        require(did and did == pc["device_id"], "设备 ID 为空或不符")
        require(did not in seen, "终端身份重复，检查克隆数据目录或重复地址")
        seen.add(did)
        require(pc["station"] and pc["station"] == status["station_code"] == settings["station_id"], "默认工站不一致")
        require(cfg["enabled"] and cfg["has_token"] and cfg["url"].rstrip("/") == plan["hub"].rstrip("/"),
                "Hub 未接入或地址不一致")
        require(not status["debug_mode"], "调试模式未关闭")
        require(settings["sn_hub_guard"] and settings["sn_offline_policy"] == "forbid", "未启用严格联网开测")
        require(settings["auto_upload"] and mes["endpoint"] == pc["mes_endpoint"]
                and mes["endpoint"].startswith(("http://", "https://")), "MES 自动上传或地址不符")
        require(mes["repeat_test_guard"]["enabled"], "已关闭复测限制")
        require(not status["last_error"], "同步连接报错")
        require(status["errors"] == status["conflicts"] == status["pending_total"] == 0, "有同步错误、冲突或待发数据")
        require(status["master_cursor"] >= status["latest_revision"], "主数据版本落后")
        try:
            age = (datetime.now(UTC) - datetime.fromisoformat(status["last_success_at"])).total_seconds()
            require(-30 <= age <= max(120, cfg["interval_seconds"] * 3), "近期无成功同步或时钟异常")
        except (ValueError, TypeError):
            require(False, "缺少有效同步时间")
        actual = {s["uid"]: s for s in snapshot["scripts"] if s["enabled"]}
        require(pc["flows"], "未指定审批流程")
        for uid in pc["flows"]:
            expected = plan["flows"][uid]
            script = actual.get(uid)
            if not script:
                require(False, f"流程 {uid} 缺失或未启用")
                continue
            require(all(script[k] == expected[k] for k in ("version", "station_code", "product_model")),
                    f"流程 {uid} 版本、工站或型号不符")
            require(script["definition"] == definitions.setdefault(uid, script["definition"]),
                    f"流程 {uid} 定义与其他终端不同")
    return problems


def snapshot(get):
    return {"status": get("/api/hub/status"), "settings": get("/api/settings"),
            "mes": get("/api/mes/config"), "scripts": get("/api/scripts?include=definition")}


def collect(pc):
    url = urlsplit(pc["url"])
    if url.username or url.password or not url.hostname or url.query or url.fragment:
        raise ValueError("终端 URL 无效")
    if url.scheme != "https" and not (url.scheme == "http" and url.hostname in ("127.0.0.1", "localhost", "::1")):
        raise ValueError("远程巡检请使用 HTTPS 或经本机端口转发")
    with httpx.Client(base_url=pc["url"], timeout=20, trust_env=False) as client:
        client.post("/api/auth/login", json={"username": pc["username"],
                                             "password": os.environ[pc["password_env"]]}).raise_for_status()
        try:
            return snapshot(lambda path: client.get(path).raise_for_status().json())
        finally:
            client.post("/api/auth/logout").raise_for_status()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan", type=Path)
    args = parser.parse_args()
    try:
        plan = json.loads(args.plan.read_text(encoding="utf-8-sig"))
        rows = []
        for i, pc in enumerate(plan["terminals"], 1):
            try:
                rows.append(collect(pc))
            except (httpx.HTTPError, ValueError, KeyError) as exc:
                print(f"第 {i} 台终端无法完成读取（{type(exc).__name__}），请检查连接、凭证和权限", file=sys.stderr)
                return 2
        problems = audit(plan, rows)
    except (OSError, TypeError, ValueError, KeyError, AttributeError) as exc:
        print(f"清单或接口字段异常（{type(exc).__name__}）", file=sys.stderr)
        return 2
    print(json.dumps({"terminals": len(rows), "passed": not problems, "problems": problems}, ensure_ascii=False, indent=2))
    return int(bool(problems))


if __name__ == "__main__":
    sys.exit(main())
