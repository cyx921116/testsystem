"""Hub 集中 SN 已测记录判定与开测预占租约。

职责分工（与用户需求一致）：
- SN 格式正则校验由终端本地做；这里只管「已经测过的 SN」和「正在别的终端测的 SN」。
- 合格/复测口径按「SN + 流程（flow_uid）」统计 Hub 上所有未删除正式报告（跨全部工站与终端）；
  复测次数上限 ``max_attempts`` 与开关 ``repeat_guard`` 由发起测试的终端按本机流程配置传入。
- 开测走 ``/claim``：在 BEGIN IMMEDIATE 写事务里原子完成「判定 + 占用 SN 租约」，
  两台电脑同时扫同一个 SN 也只有一台能抢到；测试记录运行包上传到 Hub（``ingest_run``）时按 ``run_id`` 自动释放租约；
  测试期间终端心跳定期 ``/renew`` 续约；若终端死机/断网再也起不来，租约到期（``expires_at``）自动失效解锁。
"""
from __future__ import annotations

import sqlite3
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Body, Depends, HTTPException

from ..utils import json_dumps
from .devices import SITE_WIDE, device_dependency

DEFAULT_LEASE_TTL_S = 1800


def _limit(payload: dict[str, Any], key: str, default: int) -> int:
    value = payload.get(key)
    if value is None or value == "":
        return default
    try:
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise ValueError
        return int(value) or default
    except ValueError as exc:
        raise HTTPException(422, f"{key} 必须是整数") from exc


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _clock(ttl_s: int) -> tuple[str, str]:
    now = datetime.now(UTC)
    return _iso(now), _iso(now + timedelta(seconds=int(ttl_s)))


def _one(q: Any, sql: str, params: tuple[Any, ...]) -> Any | None:
    if isinstance(q, sqlite3.Connection):
        return q.execute(sql, params).fetchone()
    return q.one(sql, params)


def _evaluate(
    q: Any,
    params: dict[str, Any],
    *,
    now_iso: str,
    device_id: str,
    run_id: str = "",
    is_claim: bool = False,
) -> dict[str, Any]:
    sn = str(params.get("sn") or "").strip()
    flow_uid = str(params.get("flow_uid") or "").strip()
    product_model = str(params.get("product_model") or "").strip()
    repeat_guard = bool(params.get("repeat_guard", True))
    max_attempts = max(1, _limit(params, "max_attempts", 1)) if repeat_guard else 0

    if not sn:
        return {
            "ok": True, "allowed": False, "reason": "sn_invalid",
            "message": "SN 不能为空", "passed": False, "attempts": 0, "server_time": now_iso,
        }

    if flow_uid:
        stats = _one(
            q,
            "SELECT COUNT(*) AS n, SUM(CASE WHEN status = 'PASS' THEN 1 ELSE 0 END) AS pass_n "
            "FROM reports WHERE sn = ? AND flow_uid = ? AND deleted_at IS NULL",
            (sn, flow_uid),
        )
    else:
        stats = _one(
            q,
            "SELECT COUNT(*) AS n, SUM(CASE WHEN status = 'PASS' THEN 1 ELSE 0 END) AS pass_n "
            "FROM reports WHERE sn = ? AND deleted_at IS NULL",
            (sn,),
        )
    attempts = int(stats["n"] or 0) if stats is not None else 0
    passed = bool(stats is not None and (stats["pass_n"] or 0) > 0)

    lease = _one(q, "SELECT * FROM sn_test_leases WHERE sn = ? AND expires_at > ?", (sn, now_iso))
    same_run = (lease is not None and bool(run_id) and lease["run_id"] == run_id
                and lease["device_id"] == device_id and lease["flow_uid"] == flow_uid[:120])
    if is_claim and same_run:
        return {
            "ok": True, "allowed": True, "reason": "ok", "message": "本运行已持有 SN 预占（幂等重试）",
            "passed": passed, "attempts": attempts, "server_time": now_iso, "idempotent": True,
        }

    reason = ""
    message = ""
    bound_row = _one(q, "SELECT product_model FROM sn_registry WHERE sn = ?", (sn,))
    bound_model = str(bound_row["product_model"] or "") if bound_row is not None else ""
    if bound_model and product_model and bound_model != product_model:
        reason = "binding"
        message = f"该 SN 已绑定产品型号 {bound_model}，与当前流程产品 {product_model} 不一致（Hub 全局型号绑定）"
    elif repeat_guard and passed:
        reason = "passed"
        message = "该 SN 在本流程已测试合格（Hub 全局记录），禁止重复测试"
    elif repeat_guard and max_attempts > 0 and attempts >= max_attempts:
        reason = "max_attempts"
        message = f"该 SN 在本流程复测次数已用完（Hub 全局已测 {attempts}/{max_attempts} 次），禁止重复测试"
    elif lease is not None and not same_run:
        reason = "sn_busy"
        message = (
            f"该 SN 正在其它终端测试中（工站 {lease['station_code'] or '-'}，操作员 {lease['operator'] or '-'}），"
            "请等它结束再测"
        )
    elif is_claim and _one(q, "SELECT 1 FROM sn_test_leases WHERE run_id = ? AND expires_at > ?", (run_id, now_iso)):
        reason = "run_conflict"
        message = "该运行编号已用于另一台产品，请重新扫码"

    return {
        "ok": True,
        "allowed": not reason,
        "reason": reason or "ok",
        "message": message or "SN 通过 Hub 集中已测校验",
        "passed": passed,
        "attempts": attempts,
        "server_time": now_iso,
    }


def create_sn_guard_router(ctx: Any) -> APIRouter:
    router = APIRouter(prefix="/api/v1/sn-guard", tags=["Hub SN 集中校验"])
    require_device = device_dependency(ctx.identity)

    def _db_and_check(device: Any) -> Any:
        if device["station_code"] == SITE_WIDE:
            raise HTTPException(403, "站点接入账号不使用终端 SN 开测校验")
        return ctx.data_for(device["site_code"])

    @router.post("/check")
    def check(payload: dict[str, Any] = Body(...), device: Any = Depends(require_device)) -> dict[str, Any]:
        db = _db_and_check(device)
        now_iso, _ = _clock(DEFAULT_LEASE_TTL_S)
        return _evaluate(db, payload, now_iso=now_iso, device_id=str(device["device_id"] or ""),
                         run_id=str(payload.get("run_id") or "").strip())

    @router.post("/claim")
    def claim(payload: dict[str, Any] = Body(...), device: Any = Depends(require_device)) -> dict[str, Any]:
        db = _db_and_check(device)
        run_id = str(payload.get("run_id") or "").strip()
        sn = str(payload.get("sn") or "").strip()
        device_id = str(device["device_id"] or "")
        if not run_id or len(run_id) > 80:
            raise HTTPException(422, "claim 需要有效的 run_id")
        if not sn:
            now_iso, _ = _clock(DEFAULT_LEASE_TTL_S)
            return _evaluate(db, payload, now_iso=now_iso, device_id=device_id, run_id=run_id, is_claim=True)

        ttl_s = max(300, min(_limit(payload, "lease_ttl_s", DEFAULT_LEASE_TTL_S), 86400))
        now_iso, expires_iso = _clock(ttl_s)
        with db.transaction() as connection:
            connection.execute("DELETE FROM sn_test_leases WHERE expires_at <= ?", (now_iso,))
            verdict = _evaluate(connection, payload, now_iso=now_iso, device_id=device_id, run_id=run_id, is_claim=True)
            if not verdict.get("allowed"):
                return verdict
            connection.execute(
                "INSERT INTO sn_test_leases(sn, flow_uid, run_id, device_id, operator, station_code, started_at, expires_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(sn) DO UPDATE SET flow_uid = excluded.flow_uid, run_id = excluded.run_id, "
                "device_id = excluded.device_id, operator = excluded.operator, station_code = excluded.station_code, "
                "started_at = CASE WHEN sn_test_leases.run_id = excluded.run_id THEN sn_test_leases.started_at "
                "ELSE excluded.started_at END, expires_at = excluded.expires_at",
                (
                    sn,
                    str(payload.get("flow_uid") or "").strip()[:120],
                    run_id,
                    device_id,
                    str(payload.get("operator") or "")[:64],
                    str(payload.get("station_code") or device["station_code"] or "")[:64],
                    now_iso,
                    expires_iso,
                ),
            )
        verdict["expires_at"] = expires_iso
        verdict["lease_ttl_s"] = ttl_s
        return verdict

    @router.post("/release")
    def release(payload: dict[str, Any] = Body(...), device: Any = Depends(require_device)) -> dict[str, Any]:
        db = _db_and_check(device)
        run_id = str(payload.get("run_id") or "").strip()
        if not run_id:
            return {"ok": True, "released": 0}
        with db.transaction() as connection:
            cur = connection.execute("DELETE FROM sn_test_leases WHERE run_id = ? AND device_id = ?",
                                     (run_id, str(device["device_id"] or "")))
            released = int(cur.rowcount or 0)
        return {"ok": True, "released": released}

    @router.post("/renew")
    def renew(payload: dict[str, Any] = Body(...), device: Any = Depends(require_device)) -> dict[str, Any]:
        db = _db_and_check(device)
        raw_ids = payload.get("run_ids") if isinstance(payload.get("run_ids"), list) else []
        run_ids = [str(item).strip() for item in raw_ids if str(item or "").strip()][:100]
        if not run_ids:
            return {"ok": True, "renewed": 0}
        ttl_s = max(300, min(_limit(payload, "lease_ttl_s", DEFAULT_LEASE_TTL_S), 86400))
        now_iso, expires_iso = _clock(ttl_s)
        placeholders = ",".join("?" for _ in run_ids)
        with db.transaction() as connection:
            cur = connection.execute(
                f"UPDATE sn_test_leases SET expires_at = ? WHERE run_id IN ({placeholders}) "
                "AND device_id = ? AND expires_at > ?",
                (expires_iso, *run_ids, str(device["device_id"] or ""), now_iso),
            )
            renewed = int(cur.rowcount or 0)
        return {"ok": True, "renewed": renewed}

    return router
