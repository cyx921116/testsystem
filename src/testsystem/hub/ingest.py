"""Hub 数据上行接口：运行包、报告状态、烧录、老化、扫码与审计。

- 运行包以报告号幂等：报告号已存在且内容哈希相同按 duplicate 返回，不同则拒绝（报告不可改）。
  run.id 是全局唯一维度（终端 ``run_<uuid>`` 天然不撞），被别的工站占用或已对应别的报告号时按 409
  拒收（detail 带 ``code``：run_station_conflict / run_report_conflict）——终端发件箱把 400/409/422
  记进 sync_errors 后确认，不会像 500 那样无限重试；
  单步调试的运行包不带报告（``run.debug`` 为真），只落运行、测试项与控制事件；
- 报告 JSON 存 artifacts/，数据库只存索引、摘要与校验值；运行包顶层的 ``images``（摄像头抓图 base64）
  解码校验后存到报告旁边的 ``*_images/`` 目录，索引随报告读取、随报告彻底删除一并清理；
- 所有批量接口按自然键 upsert，重复上传不会产生重复行；
- 设备 token 认证终端实例；数据里的工站按主数据校验（一台服务器可服务多个工位）；
- 报告状态（回收站 / 恢复 / 彻底删除 / MES 结果）只能改本终端的报告，见 ``_report_managed_by``；
- 载荷里的批量数组与整数字段都做类型校验：类型不对按 422 拒收（错误信息带字段名），不让异常冒成 500。

状态类数据（老化任务 / 通道快照、烧录台任务、MES 上传结果）在顶层带一个递增的 ``seq``（终端发件箱行号）：
终端某次发送失败后重试时，旧快照可能晚于新快照到达，这里按 seq 丢弃比已存的旧的快照，
通道状态不会从“已结束”倒退回“运行中”。

同一套路由用在两处：厂内 Hub 接收终端数据；云端汇总服务接收 Hub 转发的数据。
厂内 Hub 在落库的同一个事务里把原始载荷记进上行日志（``ctx.journal``），供上报线程转发给云端；
云端没有上行日志（``ctx.journal`` 为 None）。
"""
from __future__ import annotations

import base64
import binascii
import functools
import hashlib
import json
import logging
import sqlite3
from pathlib import Path
from typing import Any
from uuid import uuid4

from fastapi import APIRouter, Body, Depends, HTTPException, Request

import contextvars

from ..hubsync import ingest as edge_ingest
from ..utils import json_dumps, sha256_json, utc_now
from . import audit as audit_log
from .context import HubContext
from .devices import SITE_WIDE, device_dependency
from .stats_common import note_data_changed
from .storage import discard_artifact

logger = logging.getLogger("testsystem")

#: 报告状态事件在拒绝日志里的说法
_STATE_VERBS = {"delete": "移入回收站", "restore": "恢复", "purge": "彻底删除", "mes": "改写 MES 结果"}
# 当前上行请求对应的终端设备键（同工站多台终端各自的 local_id / batch_id 互不覆盖）
_CURRENT_DEVICE_KEY: contextvars.ContextVar[str] = contextvars.ContextVar("hub_ingest_device_key", default="")


def _device_key(device: Any) -> str:
    did = str(device["device_id"] or "").strip()
    if did:
        return did[:64]
    try:
        pk = device["id"]
    except (KeyError, IndexError):
        pk = None
    return f"row-{pk}" if pk is not None else str(device["station_code"] or "unknown")[:64]


def _fresh_statistics(handler):
    """收到一批测试数据后让看板与各统计页的缓存立即失效（不必等它们按秒过期才看到新报告）。

    重复上传、被忽略的批次没有改动任何数据，不作废缓存。
    """
    @functools.wraps(handler)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        result = handler(*args, **kwargs)
        if isinstance(result, dict) and result.get("ok") and not result.get("duplicate") and not result.get("ignored"):
            note_data_changed()
        return result

    return wrapper


def _source_key(device: Any, record: dict[str, Any]) -> str:
    # 只有站点转发账号能代传下游终端的身份。
    if device["station_code"] == SITE_WIDE:
        origin = record.get("device") if isinstance(record.get("device"), dict) else {}
        key = str(record.get("device_key") or origin.get("device_id") or "").strip()[:64]
        if key:
            return key
    return _device_key(device)


def _check_station(db: Any, station: str, device: Any, payload: dict[str, Any]) -> None:
    """校验上传数据的工站：设备自己的工站直接放行；其他工站必须已存在于 Hub 主数据。

    一台服务器可以服务多个工位（各浏览器选不同工站），所以不强制工站必须等于设备 token 的工站；
    但主数据里没有的工站会被拒绝，避免把数据记到不存在的工站上。Hub 还没有工站主数据时放行，
    便于首次启用时先把数据带上来。

    云端的站点接入账号（工站编号为 ``*``）收到的数据是厂内 Hub 转发的，工站在厂内已经按
    厂内主数据校验过，这里不再校验——否则工站后来被删除时，补传的历史运行会在云端永远被拒。
    """
    _CURRENT_DEVICE_KEY.set(_source_key(device, payload))
    if not station:
        raise HTTPException(422, "缺少工站编号")
    if device["station_code"] == SITE_WIDE:
        return
    if station == device["station_code"]:
        return
    if db.one("SELECT 1 FROM stations LIMIT 1") is None:
        return
    if db.one("SELECT 1 FROM stations WHERE code = ? AND deleted_at IS NULL", (station,)) is None:
        raise HTTPException(409, detail={"message": f"工站 {station} 不在主数据中，请先同步工站", "code": "station_missing"})


def _run_conflict(fetch: Any, run_id: str, station: str, report_no: str) -> HTTPException | None:
    """run.id 复用检查：已被别的工站占用、或已对应别的报告号，都按 409 拒收。

    run.id 在库里的唯一维度是全局的（test_runs.id 主键 / reports.run_id 唯一），终端生成的
    ``run_<uuid>`` 天然不会撞；同一 run_id 出现在两个工站说明有一侧的数据是复制或拼出来的，
    运行明细（test_items / control_events 都按 run_id 键）没法按工站分身留档，只能保先到的，
    后到的按冲突拒收。快路径与事务里共用这一段——事务里那次才是权威结论。
    """
    row = fetch("SELECT station_code FROM test_runs WHERE id = ?", (run_id,))
    if row is not None and str(row["station_code"] or "") != station:
        return HTTPException(
            409,
            detail={
                "message": f"运行 {run_id} 已由工站 {row['station_code']} 上传，同一个 run.id 不能再按工站 {station} 上传",
                "code": "run_station_conflict",
            },
        )
    if report_no:
        row = fetch("SELECT report_no FROM reports WHERE run_id = ? AND report_no <> ?", (run_id, report_no))
        if row is not None:
            return HTTPException(
                409,
                detail={
                    "message": f"运行 {run_id} 已对应报告 {row['report_no']}，一个运行只有一份报告",
                    "code": "run_report_conflict",
                },
            )
    return None


def _field_object(payload: dict[str, Any], key: str) -> dict[str, Any]:
    """载荷里的对象字段（run / report / job）：必须是对象，缺省当空对象；类型不对按 422 拒收。"""
    value = payload.get(key)
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise HTTPException(422, f"{key} 必须是对象")
    return value


def _field_list(payload: dict[str, Any], key: str) -> list[dict[str, Any]]:
    """载荷里的批量数组字段：必须是对象数组，缺省当空数组；类型不对按 422 拒收，不让 TypeError 冒成 500。"""
    value = payload.get(key)
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(item, dict) for item in value):
        raise HTTPException(422, f"{key} 必须是对象数组")
    return value


def _parse_run_images(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """校验并解码运行包顶层的 ``images``（摄像头抓图 base64），全部在落文件前完成，坏包按 422 拒收。"""
    raw_list = _field_list(payload, "images")
    if len(raw_list) > edge_ingest.MAX_RUN_IMAGES:
        raise HTTPException(422, f"images 数量超过上限（最多 {edge_ingest.MAX_RUN_IMAGES} 张）")
    decoded: list[dict[str, Any]] = []
    total_bytes = 0
    for entry in raw_list:
        name = str(entry.get("name") or "image.jpg").strip()[:120]
        if not name or "/" in name or "\\" in name or Path(name).suffix.lower() not in edge_ingest.CAMERA_IMAGE_EXTENSIONS:
            raise HTTPException(422, f"images 图片文件名或格式不支持（只支持 jpg/jpeg/png）：{name!r}")
        data = entry.get("data")
        if not isinstance(data, str) or not data:
            raise HTTPException(422, "images[].data 必须是非空 base64 字符串")
        try:
            raw = base64.b64decode(data.encode("ascii"), validate=True)
        except (binascii.Error, ValueError, UnicodeEncodeError):
            raise HTTPException(422, "images[].data 不是有效的 base64") from None
        if not raw or len(raw) > edge_ingest.MAX_IMAGE_BYTES:
            raise HTTPException(422, f"images 单张图片大小超出限制（最大 {edge_ingest.MAX_IMAGE_BYTES} 字节）")
        total_bytes += len(raw)
        if total_bytes > edge_ingest.MAX_IMAGES_TOTAL_BYTES:
            raise HTTPException(422, f"images 图片总大小超出限制（最大 {edge_ingest.MAX_IMAGES_TOTAL_BYTES} 字节）")
        sha256 = hashlib.sha256(raw).hexdigest()
        digest = entry.get("sha256")
        if digest is not None and digest != "":
            if not isinstance(digest, str) or sha256 != digest.lower():
                raise HTTPException(422, "images 图片 sha256 与内容不一致")
        # 画质指标在 Hub 端对入库图片计算（Pillow 基础项 + 在 Hub 注册的扩展钩子），不改终端脚本与判定
        from ..image_quality import analyze_jpeg

        try:
            quality = analyze_jpeg(raw)
        except Exception as exc:  # noqa: BLE001 - 非标准 JPEG 或图像解码失败不影响图片本体入库
            logger.warning("抓图画质分析跳过（%s）：%s", name, exc)
            quality = {}
        decoded.append({
            "item_id": str(entry.get("item_id") or "")[:128], "name": name, "raw": raw,
            "quality": quality, "sha256": sha256,
        })
    return decoded


def _parse_run_attachments(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """校验并解码运行包顶层 ``attachments``（Excel 附件 .xlsx base64），在落文件前全部校验通过。"""
    raw_list = _field_list(payload, "attachments")
    if len(raw_list) > edge_ingest.MAX_RUN_ATTACHMENTS:
        raise HTTPException(422, f"attachments 数量超过上限（最多 {edge_ingest.MAX_RUN_ATTACHMENTS} 个）")
    decoded: list[dict[str, Any]] = []
    total_bytes = 0
    for entry in raw_list:
        name = str(entry.get("name") or "data.xlsx").strip()[:120]
        if not name or "/" in name or "\\" in name or Path(name).suffix.lower() not in edge_ingest.ATTACHMENT_EXTENSIONS:
            raise HTTPException(422, f"attachments 附件文件名或格式不支持（只支持 .xlsx）：{name!r}")
        data = entry.get("data")
        if not isinstance(data, str) or not data:
            raise HTTPException(422, "attachments[].data 必须是非空 base64 字符串")
        try:
            raw = base64.b64decode(data.encode("ascii"), validate=True)
        except (binascii.Error, ValueError, UnicodeEncodeError):
            raise HTTPException(422, "attachments[].data 不是有效的 base64") from None
        if not raw or len(raw) > edge_ingest.MAX_ATTACHMENT_BYTES:
            raise HTTPException(422, f"attachments 单个附件大小超出限制（最大 {edge_ingest.MAX_ATTACHMENT_BYTES} 字节）")
        total_bytes += len(raw)
        if total_bytes > edge_ingest.MAX_ATTACHMENTS_TOTAL_BYTES:
            raise HTTPException(422, f"attachments 附件总大小超出限制（最大 {edge_ingest.MAX_ATTACHMENTS_TOTAL_BYTES} 字节）")
        sha256 = hashlib.sha256(raw).hexdigest()
        digest = entry.get("sha256")
        if digest is not None and digest != "":
            if not isinstance(digest, str) or sha256 != digest.lower():
                raise HTTPException(422, "attachments 附件 sha256 与内容不一致")
        decoded.append({
            "item_id": str(entry.get("item_id") or "")[:128], "name": name, "raw": raw, "sha256": sha256,
        })
    return decoded


def _save_missing_report_media(
    storage: Any,
    relative_path: str,
    images: list[dict[str, Any]],
    attachments: list[dict[str, Any]],
) -> None:
    """报告正文已存在（判重命中）时，只补存此前没传上来的附件/曲线图片，不改动报告 JSON。

    老版本终端可能先把不含附件/PNG 的报告传上来；升级后重发或补传历史数据时，靠这一步把随附文件补齐。
    按 (item_id, sha256) 去重，重复执行幂等。
    """
    if not relative_path or (not images and not attachments):
        return
    try:
        if images:
            existing_images = {
                (str(entry.get("item_id") or ""), str(entry.get("sha256") or ""))
                for entry in storage.list_report_images(relative_path)
            }
            new_images = [
                entry for entry in images
                if (str(entry.get("item_id") or ""), str(entry.get("sha256") or "")) not in existing_images
            ]
            if new_images:
                storage.save_report_images(relative_path, new_images)
        if attachments:
            existing_attachments = {
                (str(entry.get("item_id") or ""), str(entry.get("sha256") or ""))
                for entry in storage.list_report_attachments(relative_path)
            }
            new_attachments = [
                entry for entry in attachments
                if (str(entry.get("item_id") or ""), str(entry.get("sha256") or "")) not in existing_attachments
            ]
            if new_attachments:
                storage.save_report_attachments(relative_path, new_attachments)
    except (OSError, ValueError) as exc:
        logger.warning("报告已存在，补存随附附件/图片失败（%s）：%s", relative_path, exc)


def _field_int(value: Any, field: str, default: int = 0) -> int:
    """载荷里的整数字段：终端只发数字；发来别的类型按 422 拒收（带字段名），不让 ValueError 冒成 500。"""
    if value is None or value == "":
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise HTTPException(422, f"{field} 必须是整数")
    try:
        return int(value)
    except ValueError:
        raise HTTPException(422, f"{field} 必须是整数（收到：{value!r}）") from None


def _field_float(value: Any, field: str, default: float = 0.0) -> float:
    """载荷里的数值字段（通道累计耗时这类小数）；类型不对按 422 拒收。"""
    if value is None or value == "":
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise HTTPException(422, f"{field} 必须是数值")
    try:
        return float(value)
    except ValueError:
        raise HTTPException(422, f"{field} 必须是数值（收到：{value!r}）") from None


def _batch_key(station: str, payload: dict[str, Any], kind: str) -> str:
    """批量数据在发件箱里的实体键。

    要带工站前缀：批次号是各终端本地的自增号（``flash-1`` 在两台终端上都会出现），
    只用批次号的话发件箱会把不同工站的批次合并成一条，丢掉先到的那一批。
    """
    batch_id = str(payload.get("batch_id") or "").strip()
    dev = _CURRENT_DEVICE_KEY.get("")
    prefix = f"{station}:{dev}" if dev else station
    # 状态批次号会复用。旧快照晚到时不能把尚未发往云端的新状态合并掉。
    if batch_id and kind in ("flash", "aging") and payload.get("seq"):
        return f"{prefix}:{batch_id}:{payload['seq']}"
    return f"{prefix}:{batch_id}" if batch_id else f"{prefix}:{kind}:{uuid4().hex}"


def _report_managed_by(db: Any, row: Any, device: Any) -> bool:
    """这台设备能不能改这份报告的状态。

    站点接入账号（工站编号 ``*``）收到的数据是厂内 Hub 转发的，归属在厂内已经校验过。
    同站多机按上传终端匹配。其他工站代传的报告仍归业务工站管理。
    """
    if device["station_code"] == SITE_WIDE:
        return True
    uploader = db.one("SELECT device_id FROM test_runs WHERE id = ?", (row["run_id"],))
    if uploader and uploader["device_id"] == _device_key(device):
        return True
    if row["station_code"] != device["station_code"]:
        return False
    if uploader and uploader["device_id"]:
        registered = db.one("SELECT station_code FROM devices WHERE device_id = ?", (uploader["device_id"],))
        if registered:
            return registered["station_code"] != row["station_code"]
        if device["device_id"]:
            return False
    return db.one("SELECT COUNT(*) FROM devices WHERE station_code = ?", (row["station_code"],))[0] == 1


def _event_actor(payload: dict[str, Any], device: Any) -> str:
    """移入回收站时留在报告上的操作人：事件带的 ``username``（终端上点删除的人）；没带就记上报方。"""
    username = str(payload.get("username") or "").strip()[:64]
    if username:
        return username
    if device["station_code"] == SITE_WIDE:
        return f"站点 {device['name'] or device['site_code']}"
    return f"终端 {device['name'] or device['station_code']}"


def _note_denied_report_state(
    ctx: HubContext, request: Request, device: Any, row: Any, report_no: str, action: str
) -> None:
    """终端想改不归它管的报告：记服务器日志与操作日志，报告本身不动。

    这里不回错误码：终端的发件箱把 403 当成凭据问题无限重试，这条事件会一直挂在队列里。按“已忽略”回，
    发送方确认完就不再重发，痕迹留在服务端。
    """
    ip = str(request.client[0]) if request.client else ""
    logger.warning(
        "终端 %s（工站 %s，%s）试图%s报告 %s（工站 %s）：不是它的报告，已忽略",
        device["name"] or device["station_code"], device["station_code"], ip,
        _STATE_VERBS.get(action, "修改"), report_no, row["station_code"],
    )
    audit_log.write(
        ctx.identity,
        action=audit_log.DENIED_DEVICE_ACTION,
        username=f"终端 {device['name'] or device['station_code']}",
        role="终端",
        ip=ip,
        target=report_no,
        detail={"device_station": device["station_code"], "report_station": row["station_code"], "event": action},
    )


def create_ingest_router(ctx: HubContext) -> APIRouter:
    """构建 /api/v1/ingest 路由。"""
    router = APIRouter(prefix="/api/v1/ingest", tags=["Hub 数据上行"])
    require_device = device_dependency(ctx.identity)
    journal = ctx.journal

    @router.post("/run")
    @_fresh_statistics
    def ingest_run(payload: dict[str, Any] = Body(...), device: Any = Depends(require_device)) -> dict[str, Any]:
        """接收一个运行包：运行、测试项、控制事件、烧录记录与报告一次落库。

        正式测试（``run.debug`` 为假）必须带报告；单步调试不产生报告，只落运行、测试项与控制事件，
        也不写入 SN 谱系（调试不是正式测试，不该改动产品的追溯信息）。
        判重与 run.id 冲突检查都在写事务里做（权威结论）：重复上行按 duplicate 幂等返回；
        run.id 被别的工站占用、或已对应别的报告号时按 409 拒收（detail 带 code）。
        """
        db = ctx.data_for(device["site_code"])
        storage = ctx.storage_for(device["site_code"])
        run = _field_object(payload, "run")
        report = _field_object(payload, "report")
        items = _field_list(payload, "items")
        controls = _field_list(payload, "controls")
        flash_records = _field_list(payload, "flash_records")
        run_id = str(run.get("id") or "").strip()
        station = str(run.get("station") or device["station_code"]).strip()
        debug = bool(run.get("debug"))
        report_no = str(report.get("report_no") or "").strip()
        report_json = report.get("report_json")
        if not run_id:
            raise HTTPException(422, "运行包缺少 run.id")
        if not edge_ingest.valid_run_id(run_id):
            # run.id 会被拼成上报文件名（sync-outbox/<run_id>.json.gz）：带路径分隔符或 .. 就能覆盖别的文件
            raise HTTPException(422, "运行包 run.id 不合法：只能包含字母、数字、下划线、连字符，最长 100 位")
        if not debug and (not report_no or not isinstance(report_json, dict)):
            raise HTTPException(422, "运行包缺少 report.report_no / report.report_json")
        # 整数字段先在这里统一换算：类型不对在落任何文件之前就按 422 拒收
        flow_version = _field_int(run.get("flow_version"), "run.flow_version")
        duration_ms = _field_int(run.get("duration_ms"), "run.duration_ms")
        clock_skew_ms = _field_int(run.get("clock_skew_ms"), "run.clock_skew_ms")
        report_duration_ms = _field_int(report.get("duration_ms") or run.get("duration_ms") or 0, "report.duration_ms")
        mes_attempts = _field_int(report.get("mes_attempts"), "report.mes_attempts")
        images = _parse_run_images(payload)
        attachments = _parse_run_attachments(payload)
        _check_station(db, station, device, payload)

        artifact_path = artifact_sha = ""
        artifact_bytes = 0
        if debug:
            # 快路径判重（不拿写锁）：重复的调试运行绝大多数在这里就返回，省一次写锁；
            # 只认同工站的重复——run.id 已被别的工站占用时落到下面的冲突检查去拒收
            row = db.one("SELECT station_code FROM test_runs WHERE id = ?", (run_id,))
            if row is not None and str(row["station_code"] or "") == station:
                _touch_batch(db, station, payload, "run", 1)
                return {"ok": True, "duplicate": True, "run_id": run_id, "report_no": ""}
        else:
            artifact_sha = sha256_json(report_json)
            existing = db.one(
                "SELECT report_no, run_id, artifact_sha256, artifact_path FROM reports WHERE report_no = ?",
                (report_no,),
            )
            if existing is not None and (existing["artifact_sha256"] != artifact_sha or existing["run_id"] != run_id):
                raise HTTPException(409, f"报告 {report_no} 已存在且内容不同（报告不可修改）")
            if existing is not None:
                _save_missing_report_media(
                    storage, str(existing["artifact_path"] or ""), images, attachments
                )
                _touch_batch(db, station, payload, "run", 1)
                return {"ok": True, "duplicate": True, "run_id": run_id, "report_no": report_no}
        # run.id 冲突的快路径：同样只是省写锁，权威结论在事务里
        conflict = _run_conflict(db.one, run_id, station, report_no)
        if conflict is not None:
            raise conflict

        # 上报云端用原样载荷，只补上原始终端的设备 ID（test_runs.device_id 存的也是它）
        origin = payload.get("device") if isinstance(payload.get("device"), dict) else {}
        origin_device = _CURRENT_DEVICE_KEY.get()
        relayed = {**payload, "device_key": origin_device, "device": {**origin, "device_id": origin_device, "station": station}}
        relative: str | None = None

        now = utc_now()
        snapshot = run.get("script_snapshot") if isinstance(run.get("script_snapshot"), dict) else {}
        snapshot_hash = str(run.get("flow_snapshot_hash") or (sha256_json(snapshot) if snapshot else ""))
        summary = report.get("summary") if isinstance(report.get("summary"), dict) else {}
        try:
            with db.transaction() as connection:
                # 权威判重（BEGIN IMMEDIATE 已拿写锁，判重与写入对并发串行）：两台终端并发首传同一份
                # 新报告时，后到的事务在这里看到先到的提交，按幂等返回，不再撞唯一约束冒 500
                if not debug:
                    stored = connection.execute(
                        "SELECT run_id, artifact_sha256, artifact_path FROM reports WHERE report_no = ?", (report_no,)
                    ).fetchone()
                    if stored is not None and (stored["artifact_sha256"] != artifact_sha or stored["run_id"] != run_id):
                        raise HTTPException(409, f"报告 {report_no} 已存在且内容不同（报告不可修改）")
                    if stored is not None:
                        _save_missing_report_media(
                            storage, str(stored["artifact_path"] or ""), images, attachments
                        )
                        _touch_batch(db, station, payload, "run", 1)
                        return {"ok": True, "duplicate": True, "run_id": run_id, "report_no": report_no}
                conflict = _run_conflict(
                    lambda sql, params: connection.execute(sql, params).fetchone(), run_id, station, report_no
                )
                if conflict is not None:
                    raise conflict
                lease = connection.execute(
                    "SELECT sn, device_id, expires_at FROM sn_test_leases WHERE run_id = ?", (run_id,)
                ).fetchone()
                if lease is not None:
                    if lease["expires_at"] > now and (
                        lease["device_id"] != str(device["device_id"] or "")
                        or lease["sn"] != str(run.get("sn") or "").strip() or debug
                    ):
                        raise HTTPException(409, "运行编号与进行中的终端测试不一致，请核对终端和 SN")
                    connection.execute("DELETE FROM sn_test_leases WHERE run_id = ?", (run_id,))
                if debug and connection.execute("SELECT 1 FROM test_runs WHERE id = ?", (run_id,)).fetchone() is not None:
                    # 调试运行的重复（同工站才会走到这里——别的工站已在上面被冲突检查拒掉）
                    _touch_batch(db, station, payload, "run", 1)
                    return {"ok": True, "duplicate": True, "run_id": run_id, "report_no": ""}
                if not debug:
                    # 判重全部通过才写报告制品：并发下先判重再落盘，不会覆盖已入库报告的文件
                    artifact_path, artifact_sha, artifact_bytes = storage.save_report(report_no, report_json)
                    if images:
                        storage.save_report_images(artifact_path, images)
                    if attachments:
                        storage.save_report_attachments(artifact_path, attachments)
                if journal is not None and journal.active:
                    try:
                        # 上报包以 run.id 为文件名，写在判重之后（同一个事务里）才不会被并发覆盖
                        relative = journal.prepare_run(run_id, relayed)
                    except OSError:
                        # 磁盘满等：报告必须照常入库。这份报告没有云端确认标记，之后可以「上传历史报告」补上
                        logger.exception("运行包 %s 写上报文件失败，本次不入上报队列", run_id)
                connection.execute(
                    "INSERT OR REPLACE INTO test_runs(id, station_code, device_id, sn, product_model, flow_uid, "
                    "flow_version, flow_hash, flow_snapshot_hash, operator, status, error, debug, started_at, "
                    "finished_at, duration_ms, clock_skew_ms, received_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        run_id,
                        station,
                        origin_device,
                        str(run.get("sn") or ""),
                        str(run.get("product_model") or ""),
                        str(run.get("flow_uid") or ""),
                        flow_version,
                        str(run.get("flow_hash") or ""),
                        snapshot_hash,
                        str(run.get("operator") or ""),
                        str(run.get("status") or ""),
                        run.get("error"),
                        1 if run.get("debug") else 0,
                        str(run.get("started_at") or now),
                        run.get("finished_at"),
                        duration_ms,
                        clock_skew_ms,
                        now,
                    ),
                )
                for item in items:
                    _upsert_item(connection, run_id, item)
                for control in controls:
                    _upsert_control(connection, run_id, control)
                for record in flash_records:
                    _upsert_flash(connection, station, record, now)
                if not debug:
                    connection.execute(
                        "INSERT INTO reports(report_no, run_id, station_code, sn, product_model, flow_uid, flow_version, "
                        "status, summary_json, artifact_path, artifact_sha256, artifact_bytes, started_at, finished_at, "
                        "duration_ms, mes_status, mes_attempts, uploaded_at, received_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            report_no,
                            run_id,
                            station,
                            str(report_json.get("sn") or run.get("sn") or ""),
                            str(report_json.get("product_model") or run.get("product_model") or ""),
                            str(run.get("flow_uid") or ""),
                            flow_version,
                            str(report.get("status") or run.get("status") or ""),
                            json_dumps(summary),
                            artifact_path,
                            artifact_sha,
                            artifact_bytes,
                            str(report.get("started_at") or run.get("started_at") or now),
                            str(report.get("finished_at") or run.get("finished_at") or now),
                            report_duration_ms,
                            str(report.get("mes_status") or ""),
                            mes_attempts,
                            report.get("uploaded_at") or None,
                            now,
                        ),
                    )
                    _upsert_sn(
                        connection,
                        str(report_json.get("sn") or run.get("sn") or ""),
                        str(report_json.get("product_model") or run.get("product_model") or ""),
                        station,
                        str(run.get("started_at") or now),
                        str(run.get("finished_at") or now),
                    )
                if snapshot and snapshot_hash:
                    connection.execute(
                        "INSERT OR IGNORE INTO flow_snapshots(hash, definition_json, created_at) VALUES (?, ?, ?)",
                        (snapshot_hash, json_dumps(snapshot), now),
                    )
                if relative is not None:
                    # 运行包与这份报告在同一个事务里入队：要么都成，要么都不成立
                    journal.record_run(connection, run_id, relative)
                    relative = None
        except sqlite3.IntegrityError as exc:
            # 兜底：极端竞态下撞 reports 的唯一约束（常规并发已被上面写锁内的判重挡住）——
            # 重读按幂等/冲突返回，终端发件箱把 409 记进 sync_errors 后确认，不像 500 那样无限重试
            if relative is not None:
                edge_ingest.drop_bundle(journal.data_dir, relative)
            if artifact_path:
                discard_artifact(db, storage, artifact_path)
            stored = db.one("SELECT run_id, artifact_sha256 FROM reports WHERE report_no = ?", (report_no,))
            if stored is not None and stored["artifact_sha256"] == artifact_sha and stored["run_id"] == run_id:
                _touch_batch(db, station, payload, "run", 1)
                return {"ok": True, "duplicate": True, "run_id": run_id, "report_no": report_no}
            conflict = _run_conflict(db.one, run_id, station, report_no)
            if conflict is None:
                conflict = HTTPException(409, f"运行包 {run_id} 与已有数据冲突：{exc}")
            raise conflict from exc
        except BaseException:
            if relative is not None:
                edge_ingest.drop_bundle(journal.data_dir, relative)
            raise
        _touch_batch(db, station, payload, "run", 1)
        return {"ok": True, "run_id": run_id, "report_no": report_no}

    @router.post("/report-state")
    @_fresh_statistics
    def report_state(
        request: Request, payload: dict[str, Any] = Body(...), device: Any = Depends(require_device)
    ) -> dict[str, Any]:
        """报告状态事件：移入回收站 / 恢复 / 彻底删除，以及 MES 上传结果（``action=mes``）。

        运行包是在报告落库那一刻入队的，那时 MES 还没上传；之后每次上传的结果由 ``mes`` 事件补上
        （最新状态、尝试次数、每次上传的留痕）。事件依赖对应的运行包，一定排在运行包之后到达。

        三种情况什么都不改、按 ``ignored`` 返回：报告还没到；报告不归这台设备管（见 ``_report_managed_by``）；
        彻底删除的报告不在回收站里（移入回收站是第一步确认，不能凭一条事件直接销毁一份有效报告）。
        """
        db = ctx.data_for(device["site_code"])
        storage = ctx.storage_for(device["site_code"])
        report_no = str(payload.get("report_no") or "").strip()
        action = str(payload.get("action") or "").strip()
        if not report_no or action not in {"delete", "restore", "purge", "mes"}:
            raise HTTPException(422, "缺少 report_no 或 action 非法")
        row = db.one(
            "SELECT run_id, station_code, artifact_path, deleted_at FROM reports WHERE report_no = ?", (report_no,)
        )
        if row is None:
            return {"ok": True, "ignored": True}
        if not _report_managed_by(db, row, device):
            _note_denied_report_state(ctx, request, device, row, report_no, action)
            return {"ok": True, "ignored": True}
        if action == "purge" and not row["deleted_at"]:
            return {"ok": True, "ignored": True}
        run_id = str(row["run_id"] or "")
        event = {"report_no": report_no, "action": action, "at": str(payload.get("at") or utc_now())}
        if payload.get("username"):
            # 转发给云端时带上操作人，云端的回收站里同样能看到是谁删的
            event["username"] = str(payload["username"])[:64]
        with db.transaction() as connection:
            if action == "mes":
                _apply_mes_state(connection, row["station_code"], report_no, payload)
                event = {**event, "mes": payload.get("mes"), "logs": payload.get("logs")}
            elif action == "delete":
                connection.execute(
                    "UPDATE reports SET deleted_at = ?, deleted_by = ? WHERE report_no = ?",
                    (utc_now(), _event_actor(payload, device), report_no),
                )
            elif action == "restore":
                connection.execute("UPDATE reports SET deleted_at = NULL, deleted_by = NULL WHERE report_no = ?", (report_no,))
            else:
                connection.execute("DELETE FROM reports WHERE report_no = ?", (report_no,))
            if journal is not None and journal.active:
                # 等对应的运行包先送达云端，避免云端出现“报告还没到就被删除/恢复/MES 状态先到”
                journal.record(
                    connection, "report.state", f"{report_no}:{action}", event, depends_on=run_id or None
                )
        if action == "purge":
            discard_artifact(db, storage, str(row["artifact_path"] or ""))
        return {"ok": True}

    @router.post("/flash")
    @_fresh_statistics
    def ingest_flash(payload: dict[str, Any] = Body(...), device: Any = Depends(require_device)) -> dict[str, Any]:
        """烧录记录与烧录台任务上行。"""
        db = ctx.data_for(device["site_code"])
        station = str(payload.get("station") or device["station_code"])
        _check_station(db, station, device, payload)
        records = _field_list(payload, "records")
        job = payload.get("job")
        if job is not None and not isinstance(job, dict):
            raise HTTPException(422, "job 必须是对象")
        # jobs（复数数组，兼容 API.md 的历史口径）：逐个处理，非法元素 422 拒收而不是
        # 静默丢弃（BUG-23：原来只读 job 单对象，按文档发 jobs 的第三方会无声丢数据）
        jobs = payload.get("jobs")
        if jobs is not None and not isinstance(jobs, list):
            raise HTTPException(422, "jobs 必须是数组")
        if jobs is not None and not all(isinstance(item, dict) for item in jobs):
            raise HTTPException(422, "jobs 的元素必须是对象")
        seq = _field_int(payload.get("seq"), "seq")
        now = utc_now()
        with db.transaction() as connection:
            for record in records:
                _upsert_flash(connection, station, record, now)
            if isinstance(job, dict) and str(job.get("id") or ""):
                _upsert_flash_job(connection, station, job, now, seq)
            for item in jobs or []:
                _upsert_flash_job(connection, station, item, now, seq)
            if journal is not None and journal.active and (records or job or jobs):
                journal.record(connection, "flash.batch", _batch_key(station, payload, "flash"),
                               {**payload, "device_key": _CURRENT_DEVICE_KEY.get()})
        _touch_batch(db, station, payload, "flash", len(records) + (1 if job else 0) + len(jobs or []))
        return {"ok": True, "count": len(records) + len(jobs or [])}

    @router.post("/aging")
    @_fresh_statistics
    def ingest_aging(payload: dict[str, Any] = Body(...), device: Any = Depends(require_device)) -> dict[str, Any]:
        """老化任务 / 通道 / 轮次上行。

        - 轮次按 (工站, 终端, local_id) 幂等，重复上传不产生重复行；
        - 批次顶层的 ``seq``：任务 / 通道快照比已存的旧（终端重试造成的晚到）就丢弃；通道换绑了 SN 时，
          先把上一台的最终结果归档进 ``aging_segments``；
        - ``deleted`` 为真：终端删除了这个任务——打墓碑并清掉它的通道、台档案与轮次；
          之后再收到这个任务的数据（断网期间积压的轮次包）一律拒收。
        """
        db = ctx.data_for(device["site_code"])
        station = str(payload.get("station") or device["station_code"])
        _check_station(db, station, device, payload)
        now = utc_now()
        job = _field_object(payload, "job")
        channels = _field_list(payload, "channels")
        cycles = _field_list(payload, "cycles")
        # seq 在整份数据的顶层：同一个批次里的任务 / 通道快照是同一时刻拍的，共用一个新旧号
        seq = _field_int(payload.get("seq"), "seq")
        job_id = str(job.get("id") or "")
        if not job_id:
            for item in (*channels, *cycles):
                job_id = str(item.get("job_id") or "")
                if job_id:
                    break
        if not job_id:
            raise HTTPException(422, "缺少老化任务 id")
        dropped = 0
        relay = bool(job or channels or cycles)
        with db.transaction() as connection:
            if payload.get("deleted"):
                for table in ("aging_cycles", "aging_segments", "aging_channels"):
                    connection.execute(f"DELETE FROM {table} WHERE station_code = ? AND job_id = ?", (station, job_id))
                if connection.execute(
                    "SELECT 1 FROM aging_jobs WHERE station_code = ? AND job_id = ?", (station, job_id)
                ).fetchone() is None:
                    # 服务器上还没见过这个任务（任务建好没多久就删了，状态包排在后面）：补一行任务再打墓碑
                    _upsert_aging_job(connection, station, job, now, seq)
                connection.execute(
                    "UPDATE aging_jobs SET deleted_at = COALESCE(deleted_at, ?) WHERE station_code = ? AND job_id = ?",
                    (now, station, job_id),
                )
                dropped, job = len(channels) + len(cycles), None
                channels, cycles = [], []
            elif connection.execute(
                "SELECT 1 FROM aging_jobs WHERE station_code = ? AND job_id = ? AND deleted_at IS NOT NULL",
                (station, job_id),
            ).fetchone() is not None:
                # 已删除任务的晚到数据：拒收，也不再往云端转发（云端同样会拒收）
                dropped, relay = 1 + len(channels) + len(cycles), False
                job, channels, cycles = None, [], []
            if job:
                dropped += _upsert_aging_job(connection, station, job, now, seq)
                last = connection.execute(
                    "SELECT complete_seq FROM aging_jobs WHERE station_code = ? AND job_id = ?", (station, job_id)
                ).fetchone()
                stale = last is not None and _is_stale(seq, last["complete_seq"])
                if stale:
                    dropped += len(channels)
                else:
                    for channel in channels:
                        dropped += _upsert_aging_channel(connection, station, job_id, channel, now, seq)
                if payload.get("complete") and not stale:
                    # 全量列表只清理不比它新的行。列表为空时也要删除，不可用 NOT IN (NULL)。
                    numbers = [_field_int(item.get("channel_no"), "channels[].channel_no") for item in channels]
                    missing = " AND channel_no NOT IN (" + ",".join("?" for _ in numbers) + ")" if numbers else ""
                    connection.execute(
                        "DELETE FROM aging_channels WHERE station_code = ? AND job_id = ? "
                        "AND (? = 0 OR seq <= ?)" + missing,
                        (station, job_id, seq, seq, *numbers),
                    )
                    connection.execute(
                        "UPDATE aging_jobs SET complete_seq = ? WHERE station_code = ? AND job_id = ?",
                        (seq, station, job_id),
                    )
            for cycle in cycles:
                _upsert_aging_cycle(connection, station, job_id, cycle, now)
            if job:
                _refresh_aging_job(connection, station, job_id)
            if journal is not None and journal.active and relay:
                journal.record(connection, "aging.batch", _batch_key(station, payload, "aging"),
                               {**payload, "device_key": _CURRENT_DEVICE_KEY.get()})
        _touch_batch(db, station, payload, "aging", len(channels) + len(cycles))
        return {"ok": True, "channels": len(channels), "cycles": len(cycles), "dropped": dropped}

    @router.post("/scan")
    @_fresh_statistics
    def ingest_scan(payload: dict[str, Any] = Body(...), device: Any = Depends(require_device)) -> dict[str, Any]:
        """扫码预检结果批量上行：每次扫码的放行 / 拦截结果与原因。"""
        db = ctx.data_for(device["site_code"])
        station = str(payload.get("station") or device["station_code"])
        _check_station(db, station, device, payload)
        events = _field_list(payload, "events")
        now = utc_now()
        with db.transaction() as connection:
            for event in events:
                local_id = _field_int(event.get("id"), "events[].id") or _field_int(event.get("local_id"), "events[].local_id")
                if local_id <= 0:
                    continue
                created_at = str(event.get("created_at") or now)
                connection.execute(
                    "INSERT OR REPLACE INTO scan_events(station_code, device_key, local_id, sn, product_model, flow_uid, "
                    "script_name, username, can_start, reason, created_at, received_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        station,
                        _source_key(device, event),
                        local_id,
                        str(event.get("sn") or "")[:120],
                        str(event.get("product_model") or "")[:64],
                        str(event.get("flow_uid") or "")[:120],
                        str(event.get("script_name") or "")[:200],
                        str(event.get("username") or "")[:64],
                        1 if event.get("can_start") else 0,
                        str(event.get("reason") or "")[:32],
                        created_at,
                        now,
                    ),
                )
                if event.get("can_start") and event.get("sn"):
                    # 放行的扫码说明这个 SN 属于当前流程的产品：并入 SN 谱系。被拦截的不并——
                    # “SN 已绑定别的型号”那次扫码报的是流程的产品，不是 SN 实际的型号
                    _upsert_sn(
                        connection,
                        str(event.get("sn") or "")[:120],
                        str(event.get("product_model") or "")[:64],
                        station,
                        created_at,
                        created_at,
                    )
            if journal is not None and journal.active and events:
                relay_events = [
                    {**e, "device_key": _source_key(device, e)}
                    if isinstance(e, dict) else e
                    for e in events
                ]
                journal.record(connection, "scan.batch", _batch_key(station, payload, "scan"), {**payload, "device_key": _CURRENT_DEVICE_KEY.get(), "events": relay_events})
        _touch_batch(db, station, payload, "scan", len(events))
        return {"ok": True, "count": len(events)}

    @router.post("/audit")
    @_fresh_statistics
    def ingest_audit(payload: dict[str, Any] = Body(...), device: Any = Depends(require_device)) -> dict[str, Any]:
        """审计日志批量上行。"""
        db = ctx.data_for(device["site_code"])
        station = str(payload.get("station") or device["station_code"])
        _check_station(db, station, device, payload)
        records = _field_list(payload, "records")
        now = utc_now()
        with db.transaction() as connection:
            for record in records:
                connection.execute(
                    "INSERT OR REPLACE INTO audit_logs(station_code, device_key, local_id, created_at, username, role, action, "
                    "target, detail_json, ip, status_code, success, received_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        station,
                        _source_key(device, record),
                        _field_int(record.get("id"), "records[].id") or _field_int(record.get("local_id"), "records[].local_id"),
                        str(record.get("created_at") or now),
                        str(record.get("username") or ""),
                        str(record.get("role") or ""),
                        str(record.get("action") or ""),
                        str(record.get("target") or ""),
                        json_dumps(record.get("detail") or {}),
                        str(record.get("ip") or ""),
                        _field_int(record.get("status_code"), "records[].status_code"),
                        1 if record.get("success", True) else 0,
                        now,
                    ),
                )
            if journal is not None and journal.active and records:
                relay_records = [
                    {**r, "device_key": _source_key(device, r)}
                    if isinstance(r, dict) else r
                    for r in records
                ]
                journal.record(connection, "audit.batch", _batch_key(station, payload, "audit"), {**payload, "device_key": _CURRENT_DEVICE_KEY.get(), "records": relay_records})
        _touch_batch(db, station, payload, "audit", len(records))
        return {"ok": True, "count": len(records)}

    return router


def _upsert_item(connection: Any, run_id: str, item: dict[str, Any]) -> None:
    connection.execute(
        "INSERT OR REPLACE INTO test_items(run_id, item_id, node_id, path, iteration, item_name, sequence, status, "
        "expected, actual, message, attempts, details_json, prints_json, started_at, finished_at, duration_ms, skipped) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            run_id,
            str(item.get("item_id") or ""),
            item.get("node_id"),
            item.get("path"),
            item.get("iteration"),
            str(item.get("item_name") or ""),
            _field_int(item.get("sequence"), "items[].sequence"),
            str(item.get("status") or ""),
            item.get("expected"),
            item.get("actual"),
            item.get("message"),
            _field_int(item.get("attempts"), "items[].attempts"),
            _text_json(item.get("details_json"), "[]"),
            _text_json(item.get("prints_json"), "[]"),
            item.get("started_at"),
            item.get("finished_at"),
            _field_int(item.get("duration_ms"), "items[].duration_ms"),
            1 if item.get("skipped") else 0,
        ),
    )


def _upsert_control(connection: Any, run_id: str, control: dict[str, Any]) -> None:
    connection.execute(
        "INSERT OR REPLACE INTO control_events(run_id, node_id, node_name, node_type, path, status, details_json, "
        "started_at, finished_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            run_id,
            str(control.get("node_id") or ""),
            str(control.get("node_name") or ""),
            str(control.get("node_type") or ""),
            str(control.get("path") or ""),
            str(control.get("status") or ""),
            _text_json(control.get("details_json"), "{}"),
            str(control.get("started_at") or ""),
            control.get("finished_at"),
        ),
    )


def _upsert_flash(connection: Any, station: str, record: dict[str, Any], now: str) -> None:
    connection.execute(
        "INSERT OR REPLACE INTO flash_records(station_code, device_key, local_id, run_id, item_path, sn, operator, product_model, "
        "firmware_name, firmware_version, firmware_sha256, backend, ok, message, duration_ms, details_json, "
        "finished_at, received_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            station,
            _CURRENT_DEVICE_KEY.get(),
            _field_int(record.get("local_id"), "records[].local_id") or _field_int(record.get("id"), "records[].id"),
            record.get("run_id"),
            record.get("item_path"),
            str(record.get("sn") or ""),
            str(record.get("operator") or ""),
            str(record.get("product_model") or ""),
            str(record.get("firmware_name") or ""),
            str(record.get("firmware_version") or ""),
            str(record.get("firmware_sha256") or ""),
            str(record.get("backend") or ""),
            1 if record.get("ok") else 0,
            str(record.get("message") or ""),
            _field_int(record.get("duration_ms"), "records[].duration_ms"),
            _text_json(record.get("details_json"), "{}"),
            str(record.get("finished_at") or now),
            now,
        ),
    )


def _is_stale(incoming: Any, stored: Any) -> bool:
    """状态快照比库里已存的旧（终端重试造成的晚到）。不带 seq 的老版本终端发来的数据一律当作不旧。"""
    try:
        new, old = int(incoming or 0), int(stored or 0)
    except (TypeError, ValueError):
        return False
    return new > 0 and new < old


def _apply_mes_state(connection: Any, station: str, report_no: str, payload: dict[str, Any]) -> None:
    """MES 上传结果：更新报告行的最新状态，并把每次上传的留痕补齐（按尝试次数幂等）。"""
    mes = payload.get("mes") if isinstance(payload.get("mes"), dict) else {}
    attempts = _field_int(mes.get("attempts"), "mes.attempts")
    seq = _field_int(payload.get("seq"), "seq")
    logs = _field_list(payload, "logs")
    now = utc_now()
    previous = connection.execute("SELECT mes_seq FROM reports WHERE report_no = ?", (report_no,)).fetchone()
    if previous is not None and _is_stale(seq, previous["mes_seq"]):
        return
    connection.execute(
        "UPDATE reports SET mes_status = ?, mes_attempts = ?, uploaded_at = ?, mes_response = ?, mes_seq = ? "
        "WHERE report_no = ?",
        (
            str(mes.get("status") or "")[:16],
            attempts,
            mes.get("uploaded_at") or None,
            str(mes.get("response") or "")[:8000] or None,
            seq,
            report_no,
        ),
    )
    for log in logs:
        attempt = _field_int(log.get("attempt"), "logs[].attempt")
        if attempt <= 0:
            continue
        connection.execute(
            "INSERT OR REPLACE INTO mes_upload_logs(station_code, report_no, attempt, success, response, "
            "created_at, received_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                station,
                report_no,
                attempt,
                1 if log.get("success") else 0,
                str(log.get("response") or "")[:8000],
                str(log.get("created_at") or now),
                now,
            ),
        )


def _upsert_flash_job(connection: Any, station: str, job: dict[str, Any], now: str, seq: int = 0) -> None:
    """烧录台任务快照（按终端的任务 id 幂等）；``seq`` 比已存的旧就丢弃。"""
    local_id = _field_int(job.get("id"), "job.id")
    if local_id <= 0:
        return
    previous = connection.execute(
        "SELECT seq FROM flash_jobs WHERE station_code = ? AND device_key = ? AND local_id = ?",
        (station, _CURRENT_DEVICE_KEY.get(), local_id)
    ).fetchone()
    if previous is not None and _is_stale(seq, previous["seq"]):
        return
    details = job.get("details") if isinstance(job.get("details"), dict) else {}
    connection.execute(
        "INSERT OR REPLACE INTO flash_jobs(station_code, device_key, local_id, profile, backend, manual, firmware_name, "
        "firmware_version, firmware_sha256, sn, target, product_model, operator, status, progress, message, "
        "duration_ms, details_json, created_at, started_at, finished_at, received_at, seq) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            station,
            _CURRENT_DEVICE_KEY.get(),
            local_id,
            str(job.get("profile") or "")[:64],
            str(job.get("backend") or "")[:32],
            1 if job.get("manual") else 0,
            str(job.get("firmware_name") or "")[:120],
            str(job.get("firmware_version") or "")[:64],
            str(job.get("firmware_sha256") or ""),
            str(job.get("sn") or "")[:120],
            str(job.get("target") or "")[:64],
            str(job.get("product_model") or "")[:64],
            str(job.get("operator") or "")[:64],
            str(job.get("status") or "")[:16],
            _field_int(job.get("progress"), "job.progress"),
            str(job.get("message") or "")[:500],
            _field_int(job.get("duration_ms"), "job.duration_ms"),
            json_dumps(details),
            str(job.get("created_at") or now),
            job.get("started_at"),
            job.get("finished_at"),
            now,
            seq,
        ),
    )


def _upsert_aging_job(connection: Any, station: str, job: dict[str, Any], now: str, seq: int = 0) -> int:
    """老化任务快照；返回 1 表示这是晚到的旧快照（``seq`` 比已存的旧）、已丢弃。"""
    job_id = str(job.get("id") or "")
    if not job_id:
        return 0
    previous = connection.execute(
        "SELECT seq, complete_seq FROM aging_jobs WHERE station_code = ? AND job_id = ?", (station, job_id)
    ).fetchone()
    if previous is not None and _is_stale(seq, previous["seq"]):
        return 1
    connection.execute(
        "INSERT OR REPLACE INTO aging_jobs(station_code, job_id, name, product_model, script_name, "
        "script_version, operator, config_json, created_at, ended_at, received_at, seq, complete_seq) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            station,
            job_id,
            str(job.get("name") or "")[:64],
            str(job.get("product_model") or "")[:64],
            str(job.get("script_name") or "")[:200],
            _field_int(job.get("script_version"), "job.script_version"),
            str(job.get("operator") or "")[:64],
            json_dumps(job.get("config") or {}),
            str(job.get("created_at") or now),
            None,
            now,
            seq,
            previous["complete_seq"] if previous else 0,
        ),
    )
    return 0


def _upsert_aging_channel(
    connection: Any, station: str, job_id: str, channel: dict[str, Any], now: str, seq: int = 0
) -> int:
    """老化通道快照；返回 1 表示这是晚到的旧快照（``seq`` 比已存的旧）、已丢弃。

    通道换绑了 SN（清空后上了新的一台）：上一台的最终结果先归档进 ``aging_segments``，
    老化良率按“台”统计靠的是归档行——通道行只保留当前这一台。
    """
    number = _field_int(channel.get("channel_no"), "channels[].channel_no")
    if number <= 0:
        return 0
    owner = str(channel.get("job_id") or job_id)
    previous = connection.execute(
        "SELECT * FROM aging_channels WHERE station_code = ? AND job_id = ? AND channel_no = ?",
        (station, owner, number),
    ).fetchone()
    if previous is not None and _is_stale(seq, previous["seq"]):
        return 1
    sn = channel.get("sn")
    if previous is not None and previous["sn"] and previous["sn"] != sn:
        connection.execute(
            "INSERT OR REPLACE INTO aging_segments(station_code, job_id, channel_no, sn, status, cycle_count, "
            "pass_count, fail_count, first_fail_at, first_fail_cycle, last_cycle_at, last_message, elapsed_s, "
            "script_name, script_version, started_at, finished_at, stats_json, archived_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                *(previous[key] for key in (
                    "station_code", "job_id", "channel_no", "sn", "status", "cycle_count", "pass_count", "fail_count",
                    "first_fail_at", "first_fail_cycle", "last_cycle_at", "last_message", "elapsed_s", "script_name",
                    "script_version", "started_at", "finished_at", "stats_json",
                )),
                now,
            ),
        )
    # 起止时间 / 统计 / 数值只有完整快照才带：轻量快照（每一轮）不带这四个键，保留库里已有的值
    full = [1 if key in channel else 0 for key in ("started_at", "finished_at", "stats", "values")]
    connection.execute(
        "INSERT INTO aging_channels(station_code, job_id, channel_no, sn, status, "
        "cycle_count, pass_count, fail_count, first_fail_at, first_fail_cycle, last_cycle_at, "
        "last_message, elapsed_s, script_name, script_version, started_at, finished_at, stats_json, "
        "values_json, received_at, seq) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
        "ON CONFLICT(station_code, job_id, channel_no) DO UPDATE SET "
        "sn = excluded.sn, status = excluded.status, cycle_count = excluded.cycle_count, "
        "pass_count = excluded.pass_count, fail_count = excluded.fail_count, "
        "first_fail_at = excluded.first_fail_at, first_fail_cycle = excluded.first_fail_cycle, "
        "last_cycle_at = excluded.last_cycle_at, last_message = excluded.last_message, "
        "elapsed_s = excluded.elapsed_s, script_name = excluded.script_name, "
        "script_version = excluded.script_version, "
        "started_at = CASE WHEN ? THEN excluded.started_at ELSE aging_channels.started_at END, "
        "finished_at = CASE WHEN ? THEN excluded.finished_at ELSE aging_channels.finished_at END, "
        "stats_json = CASE WHEN ? THEN excluded.stats_json ELSE aging_channels.stats_json END, "
        "values_json = CASE WHEN ? THEN excluded.values_json ELSE aging_channels.values_json END, "
        "received_at = excluded.received_at, seq = excluded.seq",
        (
            station,
            owner,
            number,
            sn,
            str(channel.get("status") or "")[:16],
            _field_int(channel.get("cycle_count"), "channels[].cycle_count"),
            _field_int(channel.get("pass_count"), "channels[].pass_count"),
            _field_int(channel.get("fail_count"), "channels[].fail_count"),
            channel.get("first_fail_at"),
            channel.get("first_fail_cycle"),
            channel.get("last_cycle_at"),
            channel.get("last_message"),
            _field_float(channel.get("elapsed_s"), "channels[].elapsed_s"),
            channel.get("script_name"),
            channel.get("script_version"),
            channel.get("started_at"),
            channel.get("finished_at"),
            json_dumps(channel.get("stats") or {}),
            json_dumps(channel.get("values") or {}),
            now,
            seq,
            *full,
        ),
    )
    return 0


def _upsert_aging_cycle(connection: Any, station: str, job_id: str, cycle: dict[str, Any], now: str) -> None:
    connection.execute(
        "INSERT OR REPLACE INTO aging_cycles(station_code, device_key, local_id, job_id, channel_no, cycle_no, sn, "
        "status, started_at, duration_ms, message, values_json, steps_json, script_name, script_version, received_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            station,
            _CURRENT_DEVICE_KEY.get(),
            _field_int(cycle.get("id"), "cycles[].id") or _field_int(cycle.get("local_id"), "cycles[].local_id"),
            str(cycle.get("job_id") or job_id),
            _field_int(cycle.get("channel_no"), "cycles[].channel_no"),
            _field_int(cycle.get("cycle_no"), "cycles[].cycle_no"),
            cycle.get("sn"),
            str(cycle.get("status") or "")[:16],
            str(cycle.get("started_at") or now),
            _field_int(cycle.get("duration_ms"), "cycles[].duration_ms"),
            cycle.get("message"),
            json_dumps(cycle.get("values") or {}),
            json_dumps(cycle.get("steps") or []) if cycle.get("steps") is not None else None,
            cycle.get("script_name"),
            cycle.get("script_version"),
            now,
        ),
    )


def _refresh_aging_job(connection: Any, station: str, job_id: str) -> None:
    """任务的结束时间：全部通道都不再运行、也没有未开始的通道时，取最晚的通道结束时间。"""
    row = connection.execute(
        "SELECT COUNT(*) AS total, COALESCE(SUM(status = 'RUNNING'), 0) AS running, "
        "COALESCE(SUM(status = 'IDLE'), 0) AS idle, MAX(finished_at) AS ended "
        "FROM aging_channels WHERE station_code = ? AND job_id = ?",
        (station, job_id),
    ).fetchone()
    ended = row["ended"] if row is not None and row["total"] and not row["running"] and not row["idle"] else None
    connection.execute(
        "UPDATE aging_jobs SET ended_at = ? WHERE station_code = ? AND job_id = ?", (ended, station, job_id)
    )


def _upsert_sn(connection: Any, sn: str, product_model: str, station: str, first_seen: str, last_seen: str) -> None:
    """并入 SN 谱系。型号绑定只认第一次：之后同一个 SN 又报了别的型号，保留已绑定的型号，仅在还没绑定时写入。

    与终端的规则一致（SN 绑定了别的产品型号就不让开测，绑定只在首次扫码时建立）。后到的数据可能只是晚到
    （补传历史、扫码记录队列空了才补传），也可能是一次错误扫码，都不该改写已经建立的绑定。
    """
    if not sn:
        return
    bound = connection.execute("SELECT product_model FROM sn_registry WHERE sn = ?", (sn,)).fetchone()
    if bound is not None and bound["product_model"] and product_model and bound["product_model"] != product_model:
        logger.warning(
            "SN %s 已绑定型号 %s，忽略后到的型号 %s（工站 %s）", sn, bound["product_model"], product_model, station
        )
    connection.execute(
        "INSERT INTO sn_registry(sn, product_model, first_seen_at, last_seen_at, last_station_code) "
        "VALUES (?, ?, ?, ?, ?) ON CONFLICT(sn) DO UPDATE SET "
        "product_model = CASE WHEN sn_registry.product_model = '' THEN excluded.product_model "
        "ELSE sn_registry.product_model END, "
        "last_seen_at = MAX(sn_registry.last_seen_at, excluded.last_seen_at), "
        "last_station_code = excluded.last_station_code",
        (sn, product_model, first_seen, last_seen, station),
    )


def _text_json(value: Any, fallback: str) -> str:
    """边缘端传来的 details_json/prints_json 可能已经是字符串，统一存文本。"""
    if value is None:
        return fallback
    if isinstance(value, str):
        return value
    return json_dumps(value)


def _touch_batch(db: Any, station: str, payload: dict[str, Any], kind: str, count: int) -> None:
    """记录上行批次（幂等键：工站 + batch_id），便于排障与对账。

    工站取数据自己的工站而不是 token 的工站：一台服务器可以服务多个工位，Hub 上报云端用的是
    站点接入账号（工站编号为 ``*``）。
    """
    batch_id = str(payload.get("batch_id") or "").strip()
    if not batch_id:
        return
    dev = _CURRENT_DEVICE_KEY.get("")
    if dev:
        batch_id = f"{dev}:{batch_id}"
    try:
        db.execute(
            "INSERT OR IGNORE INTO ingest_batches(station_code, batch_id, kind, event_count, received_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (station, batch_id, kind, count, utc_now()),
        )
    except Exception:  # noqa: BLE001 - 批次记录失败不影响数据落库
        pass
