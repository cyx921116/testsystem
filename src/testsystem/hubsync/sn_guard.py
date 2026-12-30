"""终端侧 SN 集中守卫客户端：连上 Hub 时由 Hub 判已测与并发占用；没接 Hub 时按本机配置策略执行。"""
from __future__ import annotations

from typing import Any

from .client import HubClient, HubError, HubResponseError
from .hub_settings import load_config as load_hub_config


def offline_policy(db: Any) -> str:
    value = str(db.setting("sn_offline_policy", "local") or "local").strip()
    return value if value in ("local", "allow", "forbid") else "local"


def hub_guard_active(db: Any) -> bool:
    if offline_policy(db) == "forbid":
        return True
    if not bool(db.setting("sn_hub_guard", True)):
        return False
    cfg = load_hub_config(db)
    return bool(cfg.get("enabled") and str(cfg.get("url") or "").strip())


def _guard_client(db: Any, timeout_s: float) -> HubClient | None:
    cfg = load_hub_config(db)
    token = str(cfg.get("token") or "").strip()
    url = str(cfg.get("url") or "").strip()
    if not cfg.get("enabled") or not url or not token:
        return None
    return HubClient(
        url,
        token,
        timeout=max(3.0, float(timeout_s)),
        verify_tls=bool(cfg.get("verify_tls", True)),
        ca_cert=str(cfg.get("ca_cert") or ""),
    )


def remote_check(
    db: Any,
    *,
    sn: str,
    flow_uid: str,
    product_model: str,
    repeat_guard: bool,
    max_attempts: int,
) -> tuple[str, dict[str, Any] | None]:
    """返回 ``("hub", 结果dict)`` 或 ``("offline", None)``。HTTP 业务拒绝也是 ``"hub"``（allowed=False）。"""
    client = _guard_client(db, 3.0)
    if client is None:
        return "offline", None
    try:
        res = client.sn_guard_check({
            "sn": sn,
            "flow_uid": flow_uid,
            "product_model": product_model,
            "repeat_guard": repeat_guard,
            "max_attempts": max_attempts,
        })
        if not isinstance(res, dict) or not isinstance(res.get("allowed"), bool):
            return "offline", None
        return "hub", res
    except HubResponseError as exc:
        if 400 <= exc.status < 500 and offline_policy(db) == "forbid":
            return "hub", {"allowed": False, "reason": "hub_rejected", "message": f"Hub 拒绝请求（HTTP {exc.status}），请检查终端接入与配置"}
        return "offline", None
    except (HubError, OSError):
        return "offline", None


def remote_claim(
    db: Any,
    *,
    sn: str,
    flow_uid: str,
    product_model: str,
    run_id: str,
    operator: str,
    station_code: str,
    repeat_guard: bool,
    max_attempts: int,
    lease_ttl_s: int = 1800,
) -> tuple[str, dict[str, Any] | None]:
    client = _guard_client(db, 5.0)
    if client is None:
        return "offline", None
    try:
        res = client.sn_guard_claim({
            "sn": sn,
            "flow_uid": flow_uid,
            "product_model": product_model,
            "run_id": run_id,
            "operator": operator,
            "station_code": station_code,
            "repeat_guard": repeat_guard,
            "max_attempts": max_attempts,
            "lease_ttl_s": lease_ttl_s,
        })
        if not isinstance(res, dict) or not isinstance(res.get("allowed"), bool):
            return "offline", None
        return "hub", res
    except HubResponseError as exc:
        if 400 <= exc.status < 500 and offline_policy(db) == "forbid":
            return "hub", {"allowed": False, "reason": "hub_rejected", "message": f"Hub 拒绝请求（HTTP {exc.status}），请检查终端接入与配置"}
        return "offline", None
    except (HubError, OSError):
        return "offline", None


def remote_release(db: Any, *, run_id: str) -> None:
    client = _guard_client(db, 3.0)
    if client is None:
        return
    try:
        client.sn_guard_release({"run_id": run_id})
    except Exception:  # noqa: BLE001 - 释放失败靠租约到期兜底，不影响主流程
        pass


def remote_renew(db: Any, run_ids: list[str], *, client: HubClient | None = None, lease_ttl_s: int = 1800) -> None:
    ids = [str(x) for x in run_ids if x][:100]
    if not ids:
        return
    c = client or _guard_client(db, 3.0)
    if c is None:
        return
    try:
        c.sn_guard_renew({"run_ids": ids, "lease_ttl_s": lease_ttl_s})
    except Exception:  # noqa: BLE001 - 续约偶发失败下一轮再续，不打断心跳
        pass
