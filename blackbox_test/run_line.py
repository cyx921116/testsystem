"""五终端并线验收。临时库、回环网络、仿真动作、虚拟 MES。"""
import argparse
import json
import math
import os
import socket
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from pathlib import Path

import httpx

import bb_common as bb
import line_preflight  # bb_common 已将项目 tools 目录加入模块路径

PRODUCT = "LINE-100"
STATIONS = {"A1": "LINE-A", "A2": "LINE-A", "B1": "LINE-B"}


def check(ok, detail):
    if not ok:
        raise AssertionError(detail)


def parallel(fn, items):
    with ThreadPoolExecutor(12) as pool:
        return list(pool.map(fn, items))


def until(fn, label, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = fn()
        if result:
            return result
        time.sleep(.25)
    raise TimeoutError(label)


class Client(httpx.Client):
    def api(self, path, data=None, method=None, codes=(200, 201)):
        method = method or ("GET" if data is None else "POST")
        r = self.request(method, path, json=data)
        if r.status_code == 401 and path != "/api/auth/login":
            self.login()
            r = self.request(method, path, json=data)
        check(r.status_code in codes, (method, path, r.status_code, r.text[:240]))
        return r.json() if r.content else {}

    def login(self):
        self.api("/api/auth/login", {"username": "admin", "password": "admin123"})


def flow(key):
    return {"name": "Line-" + key, "schema_version": 1, "product_model": PRODUCT,
            "station_code": STATIONS[key], "variables": {}, "steps": [
                {"id": "s1", "name": key, "protocol": "simulator", "timeout_ms": 60000,
                 "retries": 0, "on_fail": "stop", "actions": [
                     {"type": "confirm", "message": key},
                     {"type": "request", "data": "AT+SELFTEST?", "save_as": "v"},
                     {"type": "assert", "actual": "${v}", "operator": "equals", "expected": "PASS"}]}]}


def commission(hub, cloud, pcs, mes):
    token = cloud.api("/api/hub/sites", {"code": "line", "name": "Line"})["token"]
    hub.api("/api/hub/uplink/config", {"url": str(cloud.base_url), "token": token, "interval_seconds": 5}, "PUT")
    hub.api("/api/hub/uplink/test", {})
    hub.api("/api/hub/uplink/config", {"enabled": True}, "PUT")
    hub.api("/api/hub/enrollment", {"mode": "open"}, "PUT")
    hub.api("/api/mes/products", {"code": PRODUCT, "name": PRODUCT})
    for station in sorted(set(STATIONS.values())):
        hub.api("/api/mes/stations", {"code": station, "name": station})
    uids = {}
    for key in STATIONS:
        row = hub.api("/api/scripts", {"definition": flow(key)})
        hub.api(f"/api/scripts/{row['id']}/publish", {})
        uids[key] = row["uid"]
    check(len(set(uids.values())) == 3, uids)

    def enroll(c):
        for script in c.api("/api/scripts"):
            if script["product_model"] == "DEMO-100":
                c.api(f"/api/scripts/{script['id']}", method="DELETE", codes=(200, 204))
        c.api("/api/settings", {"station_id": "LINE-A", "auto_upload": True,
                               "sn_hub_guard": True, "sn_offline_policy": "forbid"}, "PUT")
        cfg = c.api("/api/mes/config")
        cfg["endpoint"] = f"http://127.0.0.1:{mes.port}/api/mes/test-reports"
        cfg["repeat_test_guard"] = {"enabled": True}
        c.api("/api/mes/config", {"config": cfg}, "PUT")
        c.api("/api/hub/config", {"enabled": True, "station_code": "LINE-A",
                                  "url": str(hub.base_url), "interval_seconds": 5, "discovery": False}, "PUT")
        c.api("/api/hub/test", {})
        c.api("/api/hub/sync-now", {})

        def pulled():
            rows = {x["uid"]: x["id"] for x in c.api("/api/scripts")}
            if set(uids.values()) <= rows.keys():
                return {k: rows[u] for k, u in uids.items()}

        return until(pulled, "流程未全部下发")

    ids = parallel(enroll, pcs)
    hub.api("/api/hub/enrollment", {"mode": "off"}, "PUT")
    return ids, uids


def exercise(hub, cloud, pcs, mes, ids, uids, out, args):
    began = time.monotonic()
    ledger = set()
    devices = [c.api("/api/hub/status")["device_id"] for c in pcs]
    check(len(set(devices)) == len(pcs) and all(devices), "终端身份重复")
    batches = 0
    scan_ms = []

    def payload(i, key, sn):
        return {"station": STATIONS[key], "script_id": ids[i][key], "sn": sn}

    def batch(keys, race=False, reuse=None, disconnect=False):
        nonlocal batches
        tick = time.monotonic()
        numbers = range(len(keys))
        prefix = f"LINE{batches:07}-"
        work = [payload(i, k, reuse or prefix + str(0 if race else i)) for i, k in enumerate(keys)]

        def scan(i):
            started = time.monotonic()
            r = pcs[i].api("/api/test-runs/scan", work[i])
            scan_ms.append(round((time.monotonic() - started) * 1000, 1))
            check(r["can_start"], r)

        parallel(scan, numbers)

        def launch(i):
            r = pcs[i].post("/api/test-runs", json=work[i])
            check(r.status_code == 201 or (race and r.status_code == 409), (i, r.status_code, r.text[:180]))
            return (i, r.json()["id"]) if r.status_code == 201 else None

        runs = [r for r in parallel(launch, numbers) if r]
        check(len(runs) == (1 if race else len(keys)), runs)

        def waiting(pair):
            i, rid = pair
            path = "/api/test-runs/" + rid
            state = until(lambda: pcs[i].api(path).get("interactions"), path)
            check(state[0]["message"] == keys[i], state)
            return i, rid, state[0]["id"]

        # 全部已进入各自的人工确认步骤，才放行任何一台。
        active = parallel(waiting, runs)
        if disconnect:
            # 领取租约后暂停一台的上行，其他终端继续测试和上传。
            pcs[0].api("/api/hub/config", {"enabled": False}, "PUT")

        def finish(triple):
            i, rid, iid = triple
            c = pcs[i]
            c.api(f"/api/test-runs/{rid}/interaction", {"interaction_id": iid, "action": "confirm"})
            sn = work[i]["sn"]

            def local():
                rows = c.api("/api/reports?sn=" + sn)["items"]
                return next((x for x in rows if x["run_id"] == rid and x["mes_status"] == "SUCCESS"), None)

            row = until(local, f"MES {rid}")
            check(row["status"] == "PASS", row)
            if not disconnect or i:
                c.api("/api/hub/sync-now", {})
            return row["report_no"], (rid, sn, STATIONS[keys[i]], uids[keys[i]], devices[i])

        receipts = parallel(finish, active)
        if disconnect:
            check(pcs[0].api("/api/hub/status")["pending_total"] > 0, "断网期间报告未排队")
            sn = work[0]["sn"]
            check(hub.api("/api/reports?sn=" + sn)["total"] == 0, "暂停上行未生效")
            check(not pcs[1].api("/api/test-runs/scan", payload(1, keys[0], sn))["can_start"], "补传前失去租约")
            pcs[0].api("/api/hub/config", {"enabled": True}, "PUT")
            pcs[0].api("/api/hub/sync-now", {})
        for report, expected in receipts:
            check(report not in ledger, report)
            ledger.add(report)

        def received(c):
            data = c.api("/api/reports?limit=20")
            check(data["total"] <= len(ledger), data["total"])
            rows = {x["report_no"]: x for x in data["items"]}
            for report, expected in receipts:
                if report not in rows or rows[report]["mes_status"] != "SUCCESS":
                    return False
                row = rows[report]
                actual = (row["run_id"], row["sn"], row.get("station") or row.get("station_code"), row["flow_uid"], row["device_id"])
                check(actual == expected and row["status"] == "PASS", (actual, expected))
            return data["total"] == len(ledger)

        until(lambda: received(hub), "Hub 报告核对超时")
        hub.api("/api/hub/uplink/sync", {})
        until(lambda: received(cloud), "云端报告核对超时")
        check(len(mes.received) == len(receipts), ("MES 次数", len(mes.received), len(receipts)))
        got = {}
        for entry in mes.received:
            data = entry["payload"]["data"]
            check(entry["idempotency_key"] == data["report_no"] and data["status"] == "PASS", "MES 幂等键或结果错误")
            got[data["report_no"]] = tuple(data[k] for k in ("run_id", "sn", "station", "flow_uid", "device_id"))
        check(got == dict(receipts), "MES 明细与终端不一致")
        mes.received.clear()
        result = {"flows": keys, "disconnect": disconnect, "overlap": len(active), "rejected": len(keys)-len(active),
                  "seconds": round(time.monotonic()-tick, 3), "reports": len(ledger)}
        print(result, flush=True)
        batches += 1
        with (out / "batches.jsonl").open("a", encoding="utf8") as log:
            log.write(json.dumps({**result, "receipts": receipts}) + "\n")
        return work[0]["sn"]

    first = batch(["A1"] * 5)
    data = payload(2, "A1", first)
    check(not pcs[2].api("/api/test-runs/scan", data)["can_start"], "跨机已测重扫")
    pcs[2].api("/api/test-runs", data, codes=(409,))
    batch(["A2"], reuse=first)
    batch(["A1", "A2", "B1", "A2", "B1"], race=True)
    pc = pcs[0]
    pc.api("/api/hub/config", {"enabled": False}, "PUT")
    data = payload(0, "A1", "LINE-OFFLINE")
    check(not pc.api("/api/test-runs/scan", data)["can_start"], "离线预检")
    pc.api("/api/test-runs", data, codes=(409,))
    pc.api("/api/hub/config", {"enabled": True}, "PUT")
    n = 0
    while n < args.rounds or time.monotonic() - began < args.hours * 3600:
        batch(["A1"] * 4, disconnect=n == 0)
        batch(["A1", "A2", "A1", "A2", "A1"])
        batch(["A1", "B1", "A2", "B1", "A1"])
        if len(pcs) > 5:
            batch(["A1"] * len(pcs))
        n += 1
    for c in pcs:
        c.api("/api/hub/sync-now", {})
        until(lambda: c.api("/api/hub/status")["pending_total"] == 0, "终端积压")
        status = c.api("/api/hub/status")
        check(status["errors"] == status["conflicts"] == 0, "终端同步错误或冲突")
    hub.api("/api/hub/uplink/sync", {})
    until(lambda: hub.api("/api/hub/uplink")["pending_total"] == 0, "云端积压")
    status = hub.api("/api/hub/uplink")
    check(status["errors"] == 0 and status["reports_unsynced"] == 0, "云端上报失败")
    published = hub.api("/api/scripts")
    plan = {
        "hub": str(hub.base_url),
        "flows": {r["uid"]: {k: r[k] for k in ("version", "station_code", "product_model")}
                  for r in published if r["uid"] in uids.values()},
        "terminals": [{"url": str(c.base_url), "station": "LINE-A", "device_id": devices[i],
                       "username": "admin", "password_env": "PILOT_SIM_PASSWORD",
                       "mes_endpoint": f"http://127.0.0.1:{mes.port}/api/mes/test-reports",
                       "flows": list(uids.values())} for i, c in enumerate(pcs)],
    }
    (out / "plan.json").write_text(json.dumps(plan, indent=2), encoding="utf8")
    os.environ["PILOT_SIM_PASSWORD"] = "admin123"
    snapshots = parallel(line_preflight.collect, plan["terminals"])
    problems = line_preflight.audit(plan, snapshots)
    check(not problems, problems)
    check(line_preflight.audit(plan, [snapshots[0]] * len(pcs)), "重复终端未拦截")
    return {"preflight": True, "rounds": n, "batches": batches, "reports": len(ledger), "peak": len(pcs),
            "scan_p95_ms": sorted(scan_ms)[math.ceil(.95 * len(scan_ms))-1],
            "elapsed_s": round(time.monotonic()-began, 2), "passed": True}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--terminals", type=int, choices=range(5, 13), default=5)
    parser.add_argument("--hours", type=float, default=0)
    args = parser.parse_args()
    check(args.rounds >= 1 and args.hours >= 0, "参数越界")
    bb.RESULTS_DIR.mkdir(exist_ok=True)
    out = Path(tempfile.mkdtemp(prefix="line-", dir=bb.RESULTS_DIR))
    print(out, flush=True)
    bb.ENVS_DIR = out / "envs"
    bb.PY = sys.executable
    config = out / "testsystem.conf"
    config.touch()
    for key in list(os.environ):
        if key.startswith("TESTSYSTEM_"):
            del os.environ[key]
    os.environ.update(TESTSYSTEM_CONFIG=str(config), TESTSYSTEM_NO_BROWSER="1")
    with ExitStack() as stack:
        with ExitStack() as reserve:
            ports = []
            for _ in range(3 * (args.terminals + 2)):
                sock = reserve.enter_context(socket.socket())
                sock.bind(("127.0.0.1", 0))
                ports.append(sock.getsockname()[1])
        envs = []
        for i, role in enumerate(["hub", "cloud"] + ["terminal"] * args.terminals):
            server = bb.Env(f"{role}{i}", *ports[3*i:3*i+3], role=role)
            server.log_path = out / f"{server.name}.log"
            envs.append(server)
            stack.callback(server.stop)
        parallel(lambda e: e.start(), envs)
        clients = [stack.enter_context(Client(base_url=e.base_url, trust_env=False, timeout=30, headers={"X-Change-Note": "Commission simulator flows"})) for e in envs]
        parallel(Client.login, clients)
        hub, cloud, *pcs = clients
        mes = envs[0].mes
        ids, uids = commission(hub, cloud, pcs, mes)
        print("三条流程下发成功", flush=True)
        result = exercise(hub, cloud, pcs, mes, ids, uids, out, args)
        (out / "summary.json").write_text(json.dumps(result, indent=2), encoding="utf8")
        print(result, flush=True)


if __name__ == "__main__":
    main()
