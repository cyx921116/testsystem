"""MES 报告上传：按配置的报文模板把测试报告推送到 MES HTTP 接口。

要点：
- 报文模式：full 直接发送标准报告 JSON；mapped 按 payload_mapping 模板渲染
  （模板中可用 ${report_no}、${sn}、${report} 等占位符，见 utils.render_template）；
- 幂等：报告编号写入幂等请求头（默认 Idempotency-Key），MES 端可据此去重；
- 每次上传（无论成败）都写入 mes_upload_logs，报告行记录最新状态与响应摘要，
  失败可在报告中心手动重试；上传全程用 urllib 实现，无第三方依赖；
- 上传结果随同一事务排进同步发件箱上报主数据服务端（``hubsync.ingest.enqueue_mes_state``），
  服务器上据此统计 MES 上传成功率。
"""
from __future__ import annotations

import json
import ssl
import urllib.error
import urllib.request
from typing import Any

from .database import Database
from .utils import json_dumps, render_template, utc_now


class MESUploadError(RuntimeError):
    """上传失败：response 保留 MES 返回原文（截断后入库），便于排查对端问题。"""

    def __init__(self, message: str, response: str = ""):
        """记录失败消息与 MES 响应原文。"""
        super().__init__(message)
        self.response = response


class MESUploadInProgress(MESUploadError):
    """同一报告已有一次上传正在进行（并发请求被拒绝，未发起网络请求）。"""


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """禁止自动跟随重定向：urllib 跟随 301/302 时会把 POST 改写成无请求体的 GET，
    最终拿到对端 200 却从未把报告送到 MES，因此任何 3xx 都按失败处理。"""

    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> None:
        """拒绝跟随：返回 None 让 urllib 以 HTTPError(3xx) 形式抛出。"""
        return None


def build_payload(report: dict[str, Any], config: dict[str, Any]) -> Any:
    """构造待发送报文：full 模式原样返回报告；mapped 模式渲染字段映射模板。

    模板上下文中报告字段平铺可用，同时提供 ${report} 引用完整报告对象。
    """
    context = {**report, "report": report}
    if config.get("payload_mode", "mapped") == "full":
        return report
    mapping = config.get("payload_mapping")
    if not isinstance(mapping, (dict, list)):
        raise MESUploadError("MES payload_mapping 必须是 JSON 对象或数组")
    return render_template(mapping, context)


def _sync_state(connection: Any, report_id: str) -> None:
    """把这次上传的结果排进同步发件箱（主数据服务端）；入队失败不影响上传结果本身。"""
    from .hubsync import ingest as hub_ingest
    from .utils import log_exception

    try:
        hub_ingest.enqueue_mes_state(connection, report_id)
    except Exception:  # noqa: BLE001 - 同步失败不能回滚上传结果
        log_exception()


class MESUploader:
    """上传器：状态机 PENDING → UPLOADING → SUCCESS/FAILED，每次尝试都留痕。"""

    def __init__(self, database: Database):
        """绑定数据库实例。"""
        self.db = database

    def upload(self, report_id: str) -> dict[str, Any]:
        """上传一份报告；已成功过的报告直接返回，不重复发送（本地幂等）。"""
        # 先在事务内占位为 UPLOADING 并递增尝试次数，防止并发重复上传
        with self.db.transaction() as connection:
            row = connection.execute("SELECT * FROM reports WHERE id = ?", (report_id,)).fetchone()
            if row is None:
                raise MESUploadError("报告不存在")
            if row["deleted_at"]:
                raise MESUploadInProgress("报告已在回收站里，请先恢复再上传 MES")
            if "report_kind" in row.keys() and (row["report_kind"] or "FULL") == "PARTIAL":
                raise MESUploadError("局部范围报告不能单独上传 MES，请上传闭环后的链报告")
            if row["mes_status"] == "SUCCESS":
                return {"status": "SUCCESS", "message": "报告已上传，无需重复上传"}
            if row["mes_status"] == "UPLOADING":
                # 事务内占位后另一请求进来：不再递增次数、不重复发送
                raise MESUploadInProgress("报告正在上传中，请稍后刷新查看结果")
            attempt = int(row["mes_attempts"]) + 1
            connection.execute(
                "UPDATE reports SET mes_status = 'UPLOADING', mes_attempts = ? WHERE id = ?",
                (attempt, report_id),
            )
            report = json.loads(row["report_json"])

        config = self.db.setting("mes", {})
        payload: Any = None
        try:
            payload = build_payload(report, config)
            response = self._send(payload, report, config)
        except Exception as exc:
            # 失败路径：状态置 FAILED、记录响应与上传日志后，把错误抛给调用方提示
            error = exc if isinstance(exc, MESUploadError) else MESUploadError(f"MES 上传异常：{exc}")
            response_text = error.response or str(error)
            with self.db.transaction() as connection:
                connection.execute(
                    "UPDATE reports SET mes_status = 'FAILED', mes_response = ? WHERE id = ?",
                    (response_text[:8000], report_id),
                )
                connection.execute(
                    "INSERT INTO mes_upload_logs(report_id, attempt, request_json, success, response, created_at) "
                    "VALUES (?, ?, ?, 0, ?, ?)",
                    (report_id, attempt, json_dumps(payload), response_text[:8000], utc_now()),
                )
                _sync_state(connection, report_id)
            raise error

        with self.db.transaction() as connection:
            connection.execute(
                "UPDATE reports SET mes_status = 'SUCCESS', mes_response = ?, uploaded_at = ? WHERE id = ?",
                (response[:8000], utc_now(), report_id),
            )
            connection.execute(
                "INSERT INTO mes_upload_logs(report_id, attempt, request_json, success, response, created_at) "
                "VALUES (?, ?, ?, 1, ?, ?)",
                (report_id, attempt, json_dumps(payload), response[:8000], utc_now()),
            )
            _sync_state(connection, report_id)
        return {"status": "SUCCESS", "response": response, "attempt": attempt}

    def _send(self, payload: Any, report: dict[str, Any], config: dict[str, Any]) -> str:
        """发送 HTTP 请求并返回响应文本；非 2xx、网络错误都包装为 MESUploadError。"""
        endpoint = str(config.get("endpoint", "")).strip()
        if not endpoint.startswith(("http://", "https://")):
            raise MESUploadError("MES 地址必须是有效的 HTTP/HTTPS URL")
        method = str(config.get("method", "POST")).upper()
        if method not in {"POST", "PUT", "PATCH"}:
            raise MESUploadError("MES 请求方法仅支持 POST、PUT、PATCH")
        headers = {str(key): str(value) for key, value in config.get("headers", {}).items()}
        headers.setdefault("Content-Type", "application/json; charset=utf-8")
        # 幂等请求头：报告编号作为幂等键，MES 端重复接收时可安全去重
        idempotency_header = str(config.get("idempotency_header", "")).strip()
        if idempotency_header:
            headers[idempotency_header] = str(report["report_no"])
        request = urllib.request.Request(
            endpoint,
            data=json_dumps(payload).encode("utf-8"),
            headers=headers,
            method=method,
        )
        # 产线自签名证书场景可配置 verify_tls=false 跳过校验（默认校验）
        handlers: list[Any] = [_NoRedirectHandler()]
        if endpoint.startswith("https://") and config.get("verify_tls", True) is False:
            handlers.append(urllib.request.HTTPSHandler(context=ssl._create_unverified_context()))
        opener = urllib.request.build_opener(*handlers)
        try:
            with opener.open(request, timeout=float(config.get("timeout_seconds", 10))) as response:
                body = response.read(65536).decode("utf-8", errors="replace")
                if not 200 <= response.status < 300:
                    raise MESUploadError(f"MES 返回 HTTP {response.status}", body)
                return body or f"HTTP {response.status}"
        except urllib.error.HTTPError as exc:
            body = exc.read(65536).decode("utf-8", errors="replace")
            if 300 <= exc.code < 400:
                location = exc.headers.get("Location", "") if exc.headers else ""
                raise MESUploadError(
                    f"MES 返回重定向 HTTP {exc.code}（Location: {location or '无'}），"
                    f"报告未被接收，请把 MES 地址改为最终地址", body
                ) from exc
            raise MESUploadError(f"MES 返回 HTTP {exc.code}：{body[:500]}", body) from exc
        except urllib.error.URLError as exc:
            raise MESUploadError(f"MES 网络连接失败：{exc.reason}") from exc
