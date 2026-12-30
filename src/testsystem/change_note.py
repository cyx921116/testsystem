"""操作台写入的前置变更记录。自动同步和只读校验不重复索取说明。"""
import logging
import re
from urllib.parse import unquote

from fastapi import HTTPException, Request

from .utils import json_dumps, utc_now

logger = logging.getLogger(__name__)


def require_change_note(request: Request) -> None:
    """变更前先提交登记记录。操作日志再记录实际结果并带回同一登记号。"""
    ctx = getattr(request.app.state, "context", None)
    if ctx and ctx.cloud:
        raise HTTPException(403, "云端汇总服务只读，请在厂内 Hub 修改")
    raw = request.headers.get("X-Change-Note", "")
    try:
        if re.search(r"%(?![0-9a-fA-F]{2})", raw):
            raise ValueError
        note = unquote(raw, errors="strict").strip()
    except ValueError:
        raise HTTPException(422, "变更说明编码无效，请按 UTF-8 进行百分号编码") from None
    if not 1 <= len(note) <= 500 or not any(c.isalnum() for c in note) or "\x00" in note:
        raise HTTPException(422, "请填写变更说明（1 至 500 字，至少包含一个文字或数字）")
    user = request.state.user
    db = ctx.identity if ctx else request.app.state.change_database()
    target = f"{request.method} {request.url.path}"
    if request.query_params.get("name"):
        target += " " + request.query_params["name"]
    detail = {"change_note": note}
    args = (utc_now(), user["username"], user["role"], "登记变更说明", target[:200],
            json_dumps(detail), request.client.host if request.client else "")
    try:
        if ctx:
            row_id = db.insert(
                "INSERT INTO console_audit(created_at,username,role,action,target,detail_json,ip,success) "
                "VALUES (?,?,?,?,?,?,?,1)", args)
        else:
            row_id = db.insert(
                "INSERT INTO audit_logs(created_at,username,role,action,target,detail_json,ip,status_code,success) "
                "VALUES (?,?,?,?,?,?,?,200,1)", args)
    except Exception as exc:
        logger.exception("变更登记失败，操作已阻止")
        raise HTTPException(503, "变更说明未能写入操作日志，已阻止本次操作，请检查数据库和磁盘") from exc
    request.state.change = {**detail, "change_id": row_id}

