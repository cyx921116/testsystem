"""Hub 主数据：产品/工站/流程/固件/终端账号(user)/维修的校验、写入与分发。

写入只有一个入口 ``apply_change``——终端推送（设备 token）、控制台（浏览器用户）、以后云端下发都调它：
校验 → 在同一个 BEGIN IMMEDIATE 事务里比较并发基线、写实体行、追加变更日志 → 提交后唤醒长轮询的终端。
以后再加写入方只是多一处调用，不会出现“某个入口忘了记变更日志 / 忘了唤醒终端”。

并发控制：
- 每个实体带 ``revision``（最后一次变更的全局 revision）；
- 写入时带 ``base_revision``；默认与当前一致才接受，否则 409 并返回远端实体；
- 终端自动同步带 ``merge_latest=True`` 时（产品/工站/流程/终端账号）基线不一致按 ``updated_at``
  编辑时间最新者胜出自动收敛（流程版本号自动递增留档历史版本），只有本地版本比 Hub 旧才返回 409；
  固件 ``merge_latest`` 以最后到达 Hub 发布的版本为准；内容一致幂等返回不产生新 revision。

终端用 ``GET /api/v1/master/changes?since=N[&wait=秒]`` 增量拉取：没有新变更时在服务端挂起等待
（长轮询），一有变更立即返回，所以发布到终端生效通常在一秒左右。通知只决定“多快”：丢了也只是
退回到超时后再拉，不会漏数据。

云端汇总服务复用同一套结构，另外提供 ``apply_relayed_changes``：站点 Hub 按变更日志上报，
云端只应用更新的版本，不做冲突判定（见文末）。固件不参与上报——云端不保存固件文件。
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from starlette.concurrency import run_in_threadpool

from ..compiler import FirmwareResolver, ScriptValidationError, compile_script, iter_test_nodes
import secrets

from ..utils import flow_content_hash, json_dumps, new_id, sha256_json, utc_now
from .context import HubContext
from .devices import SITE_WIDE, device_dependency, instance_id
from .firmware import FirmwareStore, flows_using_firmware, valid_firmware_name, valid_sha256
from .stats_common import note_data_changed

#: 主数据实体，按终端的应用顺序排列：固件先于流程（流程编译要查固件仓），产品 / 工站先于流程（引用校验）
ENTITY_ORDER = ("firmware", "product", "station", "flow", "user", "repair")
ENTITIES = frozenset(ENTITY_ORDER)
#: 上报到云端时转发的实体。固件不转发——云端不保存固件文件，只转发一份清单没有意义
RELAY_ENTITIES = frozenset(("product", "station", "flow", "repair"))
#: 维修结果：已修复 / 报废 / 处理中
REPAIR_RESULTS = ("FIXED", "SCRAP", "PENDING")
#: 维修登记里逐字比较的字段（内容相同就不产生新版本）
_REPAIR_FIELDS = (
    "sn", "product_model", "station_code", "flow_uid", "report_no", "defect_code", "phenomenon",
    "cause", "action", "parts", "operator", "result",
)
#: 长轮询最长挂起秒数
MAX_WAIT_S = 60.0

_TABLES = {
    "product": ("products", "code"),
    "station": ("stations", "code"),
    "flow": ("flows", "uid"),
    "user": ("terminal_accounts", "username"),
    "firmware": ("firmware", "name"),
    "repair": ("repairs", "id"),
}


class MasterPushPayload(BaseModel):
    """终端推送一条主数据：entity/key/op/base_revision/payload。"""

    entity: str = Field(pattern="^(product|station|flow|user)$")
    key: str = Field(min_length=1, max_length=120)
    op: str = Field(default="upsert", pattern="^(upsert|delete)$")
    base_revision: int = Field(default=0, ge=0)
    payload: dict[str, Any] = Field(default_factory=dict)
    merge_latest: bool = Field(default=False)


class FlowDraftPushPayload(BaseModel):
    """终端提交调试副本为 Hub 草稿：definition + 副本所基于的 revision + 来源（终端名/工站）。"""

    definition: dict[str, Any]
    base_revision: int = Field(default=0, ge=0)
    saved_by: str = Field(default="", max_length=120)


# ---------- 校验 ----------


def _text(value: Any, limit: int) -> str:
    return str(value or "").strip()[:limit]


def _validate_product(key: str, data: dict[str, Any]) -> dict[str, Any]:
    return {
        "code": key,
        "name": str(data.get("name") or key).strip() or key,
        "spec": str(data.get("spec") or ""),
        "description": str(data.get("description") or ""),
        "enabled": 1 if data.get("enabled", True) else 0,
    }


def _validate_station(key: str, data: dict[str, Any]) -> dict[str, Any]:
    return {
        "code": key,
        "name": str(data.get("name") or key).strip() or key,
        "line": str(data.get("line") or ""),
        "station_type": str(data.get("station_type") or ""),
        "product_model": str(data.get("product_model") or ""),
        "enabled": 1 if data.get("enabled", True) else 0,
    }


def _validate_flow(
    db: Any, key: str, data: dict[str, Any], firmware_resolver: FirmwareResolver | None = None
) -> tuple[dict[str, Any], str, dict[str, Any]]:
    """校验流程：结构编译 + 产品/工站存在性；返回（规范化字段、内容哈希、编译后的定义）。

    烧录步骤引用的固件由 ``firmware_resolver`` 确认（Hub 用自己的固件仓库；不传则查本机固件仓）。
    """
    name = str(data.get("name") or key).strip()
    product_model = str(data.get("product_model") or "").strip()
    station_code = str(data.get("station_code") or "").strip()
    definition = data.get("definition")
    if not name:
        raise HTTPException(422, "流程名称不能为空")
    if not product_model:
        raise HTTPException(422, "流程必须绑定产品型号")
    if not isinstance(definition, dict):
        raise HTTPException(422, "流程定义必须是 JSON 对象")
    if db_has_products(db) and db.one("SELECT 1 FROM products WHERE code = ? AND deleted_at IS NULL", (product_model,)) is None:
        raise HTTPException(422, f"产品 {product_model} 不在主数据中，请先同步产品")
    if station_code and db.one("SELECT 1 FROM stations LIMIT 1") is not None:
        station = db.one("SELECT * FROM stations WHERE code = ? AND deleted_at IS NULL", (station_code,))
        if station is None:
            raise HTTPException(422, f"工站 {station_code} 不在主数据中，请先同步工站")
        if station["product_model"] and station["product_model"] != product_model:
            raise HTTPException(422, f"工站 {station_code} 属于产品 {station['product_model']}，与流程产品不一致")
    comm_items = _comm_items(definition)
    try:
        compiled = compile_script(definition, comm_items, None, firmware_resolver)
    except ScriptValidationError as exc:
        raise HTTPException(422, {"message": "流程校验失败", "errors": exc.errors}) from exc
    normalized = {
        "uid": key,
        "name": name,
        "product_model": product_model,
        "station_code": station_code,
        "version": max(1, int(data.get("version") or 1)),
        "enabled": 1 if data.get("enabled", True) else 0,
        "definition": compiled,
        "step_count": flow_step_count(compiled),
    }
    content_hash = flow_content_hash(
        normalized["name"],
        normalized["product_model"],
        normalized["station_code"],
        normalized["version"],
        normalized["enabled"],
        compiled,
    )
    return normalized, content_hash, compiled


def _comm_items(definition: dict[str, Any]) -> dict[str, str]:
    """从流程自身推断通讯项类型：自定义通讯项在 Hub 侧没有本机配置，只校验名字与协议一致。"""
    items: dict[str, str] = {}
    for node in iter_test_nodes(definition):
        comm = node.get("comm")
        protocol = node.get("protocol")
        if comm and protocol:
            items[str(comm)] = str(protocol)
    return items


def flow_step_count(definition: Any) -> int:
    """流程里的测试项个数（v2 控制流含分支、循环体与子流程里的）；定义读不了时按 0 算。"""
    if not isinstance(definition, dict):
        return 0
    try:
        return sum(1 for node in iter_test_nodes(definition) if isinstance(node, dict))
    except TypeError:
        return 0


def db_has_products(db: Any) -> bool:
    """Hub 是否已有产品主数据：与终端一致，主数据为空时不强制绑定。"""
    return db.one("SELECT 1 FROM products LIMIT 1") is not None


def _validate_firmware(key: str, data: dict[str, Any], store: FirmwareStore | None = None) -> dict[str, Any]:
    """校验一条固件登记：名称能当文件名用、版本 / 内容哈希 / 大小齐全，文件确实已经在仓库里。

    ``set_active=False`` 表示先上传入库但不切当前版本（同名固件已有更新的版本在发布时用）。
    """
    if not valid_firmware_name(key):
        raise HTTPException(
            422, f"固件名 {key!r} 不能用作文件名（不能以点开头或结尾，不能含 / \\ : * ? \" < > |，最长 120 位）"
        )
    sha256 = str(data.get("sha256") or "").strip().lower()
    if not valid_sha256(sha256):
        raise HTTPException(422, "固件内容哈希（sha256）缺失或格式不对")
    version = _text(data.get("version"), 64)
    if not version:
        raise HTTPException(422, "固件版本不能为空")
    try:
        size = max(0, int(data.get("size") or 0))
    except (TypeError, ValueError):
        raise HTTPException(422, "固件大小必须是整数（字节）")
    if store is not None and not store.has(sha256):
        raise HTTPException(422, f"固件 {key} 的文件还没有上传到服务器")
    return {
        "name": key,
        "version": version,
        "product_model": _text(data.get("product_model"), 64),
        "component": _text(data.get("component"), 64),
        "description": _text(data.get("description"), 500),
        "size": size,
        "sha256": sha256,
        "set_active": bool(data.get("set_active", True)),
    }


def _validate_repair(key: str, data: dict[str, Any]) -> dict[str, Any]:
    """校验一条维修登记；key 为空表示新建（id 由 apply_change 在事务里分配）。"""
    try:
        repair_id = int(str(key).strip() or 0)
    except ValueError:
        raise HTTPException(422, "维修记录的编号必须是数字")
    sn = _text(data.get("sn"), 120)
    if not sn:
        raise HTTPException(422, "SN 不能为空")
    result = (_text(data.get("result"), 16) or "PENDING").upper()
    if result not in REPAIR_RESULTS:
        raise HTTPException(422, f"维修结果只能是 {' / '.join(REPAIR_RESULTS)}")
    try:
        minutes = max(0, int(data.get("minutes") or 0))
    except (TypeError, ValueError):
        raise HTTPException(422, "维修工时必须是整数（分钟）")
    normalized = {
        field: _text(data.get(field), 2000 if field in ("phenomenon", "cause", "action") else 200)
        for field in _REPAIR_FIELDS
    }
    normalized.update(
        {
            "id": repair_id,
            "sn": sn,
            "result": result,
            "minutes": minutes,
            "note": _text(data.get("note"), 1000),
            # 登记时间由 Hub 定，只在上报云端 / 下发终端时原样带走
            "created_at": _text(data.get("created_at"), 64),
        }
    )
    return normalized


# ---------- 写入（统一入口） ----------


def next_draft_stamp(previous: str) -> str:
    now = utc_now()
    if not previous or now > previous:
        return now
    value = datetime.fromisoformat(previous.replace("Z", "+00:00")) + timedelta(milliseconds=1)
    return value.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def checked_draft(connection: Any, uid: str, expected: str | None) -> Any:
    draft = connection.execute("SELECT * FROM flow_drafts WHERE uid = ?", (uid,)).fetchone()
    if expected is not None and (draft["saved_at"] if draft else "") != expected:
        raise HTTPException(409, "草稿已被修改或发布，请重新打开并复核内容")
    return draft


def apply_change(
    db: Any,
    entity: str,
    key: str,
    op: str = "upsert",
    payload: dict[str, Any] | None = None,
    base_revision: int = 0,
    *,
    actor: str = "",
    firmware: FirmwareResolver | None = None,
    store: FirmwareStore | None = None,
    notifier: Any = None,
    publish_draft_at: str | None = None,
    move_draft_at: str | None = None,
    merge_latest: bool = False,
) -> dict[str, Any]:
    """写入一条主数据变更并返回 ``{revision, entity, key, content_hash}``（删除时带 ``deleted``）。

    - 校验（流程编译、固件文件是否在仓库）在写锁外完成；
    - 版本比较、实体写入与变更日志在同一个 BEGIN IMMEDIATE 事务里：两个终端并发推送、
      终端推送的同时控制台发布，都不会互相覆盖；
    - ``base_revision`` 与当前不一致且内容不同 → 409（响应里带远端实体）；
    - 提交后 ``notifier.notify(revision)`` 唤醒长轮询中的终端。

    ``actor`` 是谁改的（终端的工站编号 / 控制台的用户名），记进流程版本与维修登记；
    ``firmware`` / ``store`` 是这个部署的固件解析函数与仓库（控制台和终端推送经 HubContext.apply 传入）。
    """
    if entity not in ENTITIES:
        raise HTTPException(422, f"未知的主数据实体：{entity!r}")
    if op not in ("upsert", "delete"):
        raise HTTPException(422, "op 只能是 upsert 或 delete")
    key = str(key or "").strip()
    if entity != "repair" and not key:
        raise HTTPException(422, "key 不能为空")
    payload = payload or {}
    normalized: dict[str, Any] = {}
    content_hash = ""
    if op == "upsert":
        if entity == "product":
            normalized = _validate_product(key, payload)
            content_hash = sha256_json(normalized)
        elif entity == "station":
            normalized = _validate_station(key, payload)
            content_hash = sha256_json(normalized)
        elif entity == "firmware":
            normalized = _validate_firmware(key, payload, store)
            content_hash = normalized["sha256"]
        elif entity == "repair":
            normalized = _validate_repair(key, payload)
        elif entity == "user":
            normalized, content_hash = _validate_user(key, payload)
        else:
            normalized, content_hash, compiled = _validate_flow(db, key, payload, firmware)
            normalized["definition"] = compiled

    result: dict[str, Any] | None = None
    changed = False
    discarded_hash = ""
    with db.transaction() as connection:
        if entity == "flow" and publish_draft_at is not None:
            # 消费经过复核的那份草稿。后续校验或写入失败会一起回滚，绝不清掉别人的新草稿。
            if not connection.execute(
                "DELETE FROM flow_drafts WHERE uid = ? AND saved_at = ?", (key, publish_draft_at)
            ).rowcount:
                raise HTTPException(409, "草稿已被修改或发布，请重新打开并复核内容")
        if entity == "repair" and int(key or 0) == 0:
            # 新建维修记录：id 在事务里分配（MAX + 1），不会与并发登记撞号
            key = str(_next_repair_id_conn(connection))
            normalized["id"] = int(key)
        current = _current_conn(connection, entity, key)
        if op == "delete":
            eff_base = int(base_revision)
            if merge_latest and current is not None and current["deleted_at"] is None:
                inc_ts = str(payload.get("updated_at") or "")
                cur_raw = current["client_updated_at"] if "client_updated_at" in current.keys() else None
                cur_ts = str(cur_raw or current["updated_at"] or "")
                if not inc_ts or inc_ts >= cur_ts:
                    eff_base = int(current["revision"])
            result = _delete_conn(connection, entity, key, current, eff_base)
            changed = bool(result.get("deleted_now"))
            if changed and entity == "firmware":
                discarded_hash = str(current["sha256"] or "")
        else:
            if current is not None and current["deleted_at"] is None:
                if int(base_revision) != int(current["revision"]) and not _same_content(
                    entity, current, normalized, content_hash
                ):
                    superseded = False
                    if merge_latest:
                        if entity == "firmware":
                            superseded = True
                        else:
                            inc_ts = str(payload.get("updated_at") or normalized.get("client_updated_at") or "")
                            cur_ts = str(current["client_updated_at"] or current["updated_at"] or "")
                            superseded = bool(inc_ts and inc_ts >= cur_ts)
                    if not superseded:
                        raise HTTPException(
                            409,
                            detail={"message": "主数据版本冲突", "remote": _remote(entity, current)},
                        )
                    if entity == "flow":
                        candidate_version = max(int(normalized["version"]), int(current["version"]) + 1)
                        while True:
                            candidate_hash = flow_content_hash(
                                normalized["name"], normalized["product_model"], normalized["station_code"],
                                candidate_version, normalized["enabled"], normalized["definition"],
                            )
                            existing_ver = connection.execute(
                                "SELECT content_hash FROM flow_versions WHERE uid = ? AND version = ?",
                                (key, candidate_version),
                            ).fetchone()
                            if existing_ver is None or str(existing_ver["content_hash"]) == candidate_hash:
                                break
                            candidate_version += 1
                        normalized["version"] = candidate_version
                        content_hash = candidate_hash
                if _same_content(entity, current, normalized, content_hash):
                    result = _accepted(entity, key, int(current["revision"]), _current_hash(current, entity))
            if result is None:
                normalized["client_updated_at"] = str(payload.get("updated_at") or normalized.get("client_updated_at") or "") or utc_now()
                if entity == "flow" and current is not None:
                    _check_flow_version_conn(connection, key, current, normalized, content_hash)
                revision = _start_change(connection, entity, key, "upsert")
                _write_conn(connection, entity, key, normalized, content_hash, revision, actor)
                if entity == "flow" and move_draft_at is not None:
                    # 正式版、下发记录、草稿归属必须一起提交。不能把原本过期的草稿自动标成最新。
                    draft = checked_draft(connection, key, move_draft_at)
                    if draft is not None:
                        if int(draft["base_revision"]) != int(base_revision):
                            raise HTTPException(409, "草稿基线已过期，请先处理版本冲突再移动")
                        definition = json.loads(draft["definition_json"])
                        product, station = payload["product_model"], payload["station_code"]
                        definition.update(product_model=product, station_code=station)
                        connection.execute(
                            "UPDATE flow_drafts SET product_model = ?, station_code = ?, definition_json = ?, "
                            "base_revision = ?, saved_at = ?, saved_by = ? WHERE uid = ?",
                            (product, station, json_dumps(definition), revision,
                             next_draft_stamp(move_draft_at), actor, key),
                        )
                result = _accepted(entity, key, revision, content_hash)
                changed = True
    if discarded_hash and store is not None:
        # 已经没有还在使用的固件名指向这份文件时才真删。墓碑行只用来告诉终端“这份固件删了”，
        # 不需要文件；同名固件重新发布时会把文件再传上来
        if db.one("SELECT 1 FROM firmware WHERE sha256 = ? AND deleted_at IS NULL LIMIT 1", (discarded_hash,)) is None:
            store.discard(discarded_hash)
    if changed:
        # 主数据 / 维修登记变了：看板与统计里的名称、数量、维修统计要跟着变，缓存立即失效
        note_data_changed()
    if changed and notifier is not None:
        notifier.notify(int(result["revision"]))
    return result


def _start_change(connection: Any, entity: str, key: str, op: str) -> int:
    """在事务内插入一条变更日志并返回 revision（AUTOINCREMENT 分配）。"""
    cursor = connection.execute(
        "INSERT INTO changes(entity, key, op, changed_at) VALUES (?, ?, ?, ?)",
        (entity, key, op, utc_now()),
    )
    return int(cursor.lastrowid)


def activate_firmware_version(
    db: Any, entry_id: str, actor: str = "", *, notifier: Any = None
) -> dict[str, Any]:
    """把固件的一个历史版本设回当前版本（控制台回滚）。

    换 active 行 + 记变更日志 + 唤醒终端：终端把这一版重新下载并登记为自己的当前版本。
    版本已是当前版本时幂等返回，不产生新变更。entry_id 未登记（或已删）时 404。
    """
    with db.transaction() as connection:
        row = connection.execute(
            "SELECT * FROM firmware WHERE id = ? AND deleted_at IS NULL", (entry_id,)
        ).fetchone()
        if row is None:
            raise HTTPException(404, f"固件版本不存在：{entry_id}")
        revision = int(row["revision"])
        if not int(row["active"] or 0):
            revision = _start_change(connection, "firmware", str(row["name"]), "upsert")
            connection.execute(
                "UPDATE firmware SET active = 0 WHERE name = ? AND deleted_at IS NULL", (row["name"],)
            )
            connection.execute(
                "UPDATE firmware SET active = 1, revision = ?, updated_at = ?, released_by = ? WHERE id = ?",
                (revision, utc_now(), str(actor or ""), entry_id),
            )
        result = _accepted("firmware", str(row["name"]), revision, str(row["sha256"]))
    if notifier is not None:
        notifier.notify(revision)
    return result




def _validate_user(key: str, data: dict[str, Any]) -> tuple[dict[str, Any], str]:
    """校验一条终端账号全量载荷（含密码盐与哈希；Hub 页面改密时可传明文 password 字段在服务端哈希）。"""
    from ..auth import (
        FEATURES as TERMINAL_FEATURES,
        ROLES,
        USERNAME_PATTERN,
        _password_hash,
        _validate_password,
    )

    username = str(key or "").strip()
    if not USERNAME_PATTERN.fullmatch(username):
        raise HTTPException(422, "用户名需以字母开头，2~32 位，仅含字母、数字、点、下划线或连字符")
    display_name = _text(data.get("display_name"), 64)
    if not display_name:
        raise HTTPException(422, "显示名称不能为空")
    role = str(data.get("role") or "operator")
    if role not in ROLES:
        raise HTTPException(422, "角色仅支持 admin、engineer 或 operator")

    features_raw = data.get("features")
    if role == "admin":
        stored_features = None
    elif features_raw is None:
        stored_features = None
    elif isinstance(features_raw, list):
        unknown = [str(item) for item in features_raw if str(item) not in TERMINAL_FEATURES]
        if unknown:
            raise HTTPException(422, f"未知功能：{'、'.join(unknown)}")
        ordered = [key for key in TERMINAL_FEATURES if key in {str(item) for item in features_raw}]
        stored_features = json_dumps(ordered)
    else:
        raise HTTPException(422, "features 必须是功能键列表或 null")

    password_plain = data.get("password")
    if password_plain is not None and str(password_plain) != "":
        password_text = str(password_plain)
        _validate_password(password_text)
        salt = secrets.token_hex(16)
        pwd_hash = _password_hash(password_text, salt)
    else:
        salt = str(data.get("password_salt") or "").strip()
        pwd_hash = str(data.get("password_hash") or "").strip()
        if not salt or not pwd_hash:
            raise HTTPException(422, "账号载荷缺少密码盐或密码哈希")

    enabled = 1 if data.get("enabled", True) else 0
    edit_ts = str(data.get("updated_at") or data.get("client_updated_at") or "").strip() or utc_now()
    normalized = {
        "username": username,
        "display_name": display_name,
        "role": role,
        "features": stored_features,
        "password_salt": salt,
        "password_hash": pwd_hash,
        "enabled": enabled,
        "client_updated_at": edit_ts,
    }
    content_hash = sha256_json({
        "display_name": display_name,
        "role": role,
        "features": stored_features,
        "password_salt": salt,
        "password_hash": pwd_hash,
        "enabled": enabled,
    })
    return normalized, content_hash


def _upsert_user(connection: Any, key: str, data: dict[str, Any], revision: int) -> None:
    now = utc_now()
    connection.execute(
        "INSERT INTO terminal_accounts(username, display_name, role, features, password_salt, password_hash, "
        "enabled, revision, client_updated_at, created_at, updated_at, deleted_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL) "
        "ON CONFLICT(username) DO UPDATE SET display_name = excluded.display_name, role = excluded.role, "
        "features = excluded.features, password_salt = excluded.password_salt, "
        "password_hash = excluded.password_hash, enabled = excluded.enabled, revision = excluded.revision, "
        "client_updated_at = excluded.client_updated_at, updated_at = excluded.updated_at, deleted_at = NULL",
        (
            key, data["display_name"], data["role"], data["features"], data["password_salt"], data["password_hash"],
            data["enabled"], revision, str(data.get("client_updated_at") or now), now, now,
        ),
    )


def _write_conn(
    connection: Any, entity: str, key: str, data: dict[str, Any], content_hash: str, revision: int, actor: str
) -> None:
    if entity == "product":
        _upsert_product(connection, key, data, revision)
    elif entity == "station":
        _upsert_station(connection, key, data, revision)
    elif entity == "firmware":
        _upsert_firmware(connection, key, data, revision, actor)
    elif entity == "repair":
        _upsert_repair(connection, key, data, revision, actor)
    elif entity == "user":
        _upsert_user(connection, key, data, revision)
    else:
        _upsert_flow(connection, key, data, content_hash, revision, actor)


def _delete_conn(
    connection: Any, entity: str, key: str, current: Any, base_revision: int = 0
) -> dict[str, Any]:
    """删除主数据：被未删除流程引用时拒绝；已不存在时幂等返回。

    返回值里的 ``deleted_now`` 表示这次调用真的删了一行（调用方据此做删文件这类事务外的收尾）。
    """
    if current is None or current["deleted_at"] is not None:
        return {
            "revision": int(current["revision"]) if current is not None else 0,
            "entity": entity,
            "key": key,
            "deleted": True,
        }
    # 删除同样要带并发基线：别人已经改过这一行时不能直接删掉
    if int(current["revision"]) != int(base_revision):
        raise HTTPException(
            409,
            detail={"message": "主数据版本冲突（删除基于旧版本）", "remote": _remote(entity, current)},
        )
    in_transaction = lambda sql, params=(): connection.execute(sql, params).fetchall()  # noqa: E731
    if entity == "product":
        if connection.execute(
            "SELECT 1 FROM flows WHERE product_model = ? AND deleted_at IS NULL LIMIT 1", (key,)
        ).fetchone() is not None:
            raise HTTPException(409, f"产品 {key} 仍被流程引用，不能删除")
        if connection.execute(
            "SELECT 1 FROM stations WHERE product_model = ? AND deleted_at IS NULL LIMIT 1", (key,)
        ).fetchone() is not None:
            raise HTTPException(409, f"产品 {key} 仍被工站引用，不能删除")
    if entity == "station":
        if connection.execute(
            "SELECT 1 FROM flows WHERE station_code = ? AND deleted_at IS NULL LIMIT 1", (key,)
        ).fetchone() is not None:
            raise HTTPException(409, f"工站 {key} 仍被流程引用，不能删除")
    if entity == "firmware":
        used_by = flows_using_firmware(in_transaction, key)
        if used_by:
            names = "、".join(f"{item['name']}（v{item['version']}）" for item in used_by[:3])
            more = "" if len(used_by) <= 3 else f" 等 {len(used_by)} 个流程"
            raise HTTPException(409, f"固件 {key} 仍被流程引用，不能删除：{names}{more}")
    if entity == "flow":
        # 控制台上没发布的草稿跟着流程一起删（终端推送的删除同样走这里，不会留下孤儿草稿）
        connection.execute("DELETE FROM flow_drafts WHERE uid = ?", (key,))
    revision = _start_change(connection, entity, key, "delete")
    _tombstone_row(connection, entity, key, revision, utc_now())
    return {"revision": revision, "entity": entity, "key": key, "deleted": True, "deleted_now": True}


def _tombstone_row(
    connection: Any, entity: str, key: str, revision: int, changed_at: str, payload: dict[str, Any] | None = None
) -> bool:
    """把实体行标记为已删除（软删除）：历史运行与报告引用的编号仍然查得到。

    行还不存在时（云端从没收到过这个实体，它就被删了），上报内容足够的话先按内容建出这一行
    再标记删除，让云端与厂内 Hub 的墓碑保持一致；内容不够（流程缺定义）就不建，返回 False。
    """
    if _current_conn(connection, entity, key) is None:
        if not _materializable(entity, payload):
            return False
        _relay_upsert_conn(connection, entity, key, payload or {}, revision)
    table, column = _TABLES[entity]
    enabled = ", enabled = 0" if entity in ("product", "station", "flow", "user") else ""
    if entity in ("product", "station", "flow", "user"):
        connection.execute(
            f"UPDATE {table} SET deleted_at = ?{enabled}, revision = ?, client_updated_at = ? WHERE {column} = ?",
            (changed_at, revision, changed_at, _key_value(entity, key)),
        )
    else:
        connection.execute(
            f"UPDATE {table} SET deleted_at = ?{enabled}, revision = ? WHERE {column} = ?",
            (changed_at, revision, _key_value(entity, key)),
        )
    return True


def _materializable(entity: str, payload: dict[str, Any] | None) -> bool:
    """上报内容够不够建出一行：产品/工站只要有载荷，流程必须带定义。"""
    if not payload:
        return False
    return entity != "flow" or isinstance(payload.get("definition"), dict)


def _key_value(entity: str, key: str) -> Any:
    """实体键在 SQL 里的取值：维修记录的键是数字 id，按整数比较（'07' 与 '7' 是同一条）。"""
    return int(key) if entity == "repair" else key


def _next_repair_id_conn(connection: Any) -> int:
    return int(connection.execute("SELECT COALESCE(MAX(id), 0) + 1 FROM repairs").fetchone()[0])


def _upsert_product(connection: Any, key: str, data: dict[str, Any], revision: int) -> None:
    now = utc_now()
    connection.execute(
        "INSERT INTO products(code, name, spec, description, enabled, revision, updated_at, client_updated_at, deleted_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL) "
        "ON CONFLICT(code) DO UPDATE SET name = excluded.name, spec = excluded.spec, "
        "description = excluded.description, enabled = excluded.enabled, revision = excluded.revision, "
        "updated_at = excluded.updated_at, client_updated_at = excluded.client_updated_at, deleted_at = NULL",
        (key, data["name"], data["spec"], data["description"], data["enabled"], revision, now, str(data.get("client_updated_at") or now)),
    )


def _upsert_station(connection: Any, key: str, data: dict[str, Any], revision: int) -> None:
    now = utc_now()
    connection.execute(
        "INSERT INTO stations(code, name, line, station_type, product_model, enabled, revision, updated_at, client_updated_at, deleted_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL) "
        "ON CONFLICT(code) DO UPDATE SET name = excluded.name, line = excluded.line, "
        "station_type = excluded.station_type, product_model = excluded.product_model, "
        "enabled = excluded.enabled, revision = excluded.revision, updated_at = excluded.updated_at, "
        "client_updated_at = excluded.client_updated_at, deleted_at = NULL",
        (key, data["name"], data["line"], data["station_type"], data["product_model"], data["enabled"], revision, now, str(data.get("client_updated_at") or now)),
    )


_FLOW_NUMERIC_ID_KEY = "flow_numeric_id_highwater"


def next_flow_numeric_id(connection: Any) -> int:
    """分配 Hub 流程数字 id（调用方须在写事务内）：单调递增，删掉的号不复用（含未发布硬删）。

    只看 MAX(id)+1 会在删掉当前最大号的未发布流程后把旧号分给另一条新流程；改用 settings 高位水位记录。
    """
    row = connection.execute("SELECT value_json FROM settings WHERE key = ?", (_FLOW_NUMERIC_ID_KEY,)).fetchone()
    high = 0
    if row is not None:
        try:
            high = int(json.loads(row[0]))
        except (TypeError, ValueError):
            high = 0
    max_existing = int(connection.execute("SELECT COALESCE(MAX(id), 0) FROM flows").fetchone()[0])
    value = max(high, max_existing) + 1
    connection.execute(
        "INSERT INTO settings(key, value_json, updated_at) VALUES (?, ?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at",
        (_FLOW_NUMERIC_ID_KEY, json_dumps(value), utc_now()),
    )
    return value


def _upsert_flow(
    connection: Any, key: str, data: dict[str, Any], content_hash: str, revision: int, actor: str = ""
) -> None:
    now = utc_now()
    existing = connection.execute("SELECT id FROM flows WHERE uid = ?", (key,)).fetchone()
    if existing is not None:
        flow_id = existing["id"]
    else:
        # 数字 id 只分配一次：单调递增，删掉的流程占过的号不复用
        flow_id = next_flow_numeric_id(connection)
    definition_json = json_dumps(data["definition"])
    connection.execute(
        "INSERT INTO flows(uid, id, name, product_model, station_code, version, enabled, definition_json, "
        "content_hash, revision, step_count, updated_at, client_updated_at, deleted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL) "
        "ON CONFLICT(uid) DO UPDATE SET name = excluded.name, product_model = excluded.product_model, "
        "station_code = excluded.station_code, version = excluded.version, enabled = excluded.enabled, "
        "definition_json = excluded.definition_json, content_hash = excluded.content_hash, "
        "revision = excluded.revision, step_count = excluded.step_count, "
        "updated_at = excluded.updated_at, client_updated_at = excluded.client_updated_at, deleted_at = NULL",
        (
            key,
            flow_id,
            data["name"],
            data["product_model"],
            data["station_code"],
            data["version"],
            data["enabled"],
            definition_json,
            content_hash,
            revision,
            int(data.get("step_count") or 0),
            now,
            str(data.get("client_updated_at") or now),
        ),
    )
    connection.execute(
        "INSERT OR REPLACE INTO flow_versions(uid, version, definition_json, content_hash, created_by, created_at) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        (key, data["version"], definition_json, content_hash, str(actor or ""), now),
    )


def _upsert_firmware(connection: Any, key: str, data: dict[str, Any], revision: int, actor: str = "") -> None:
    """固件登记写入：同名固件按内容（sha256）分版本存行。

    内容与当前版本不同 = 新增一个版本行并把它设为当前（同名旧的 live 行让位，文件保留）；
    内容相同 = 只改当前行登记的元信息（版本号/产品/部件/描述），不另增历史。
    版本号唯一：同名固件的同一版本号已被另一份内容占用时拒绝（409），
    防止终端按 名称@版本 钉住的引用随时间悄悄指向不同内容。
    ``set_active=False`` 时新行只入库不动当前指针——不过该固件名一个 live 行都没有时
    （首次发布、整名删除后重发）新行仍然是当前版本。
    """
    now = utc_now()
    version_text = str(data["version"]).strip()
    clash = connection.execute(
        "SELECT sha256 FROM firmware WHERE name = ? AND version = ? AND sha256 != ? AND deleted_at IS NULL LIMIT 1",
        (key, version_text, str(data["sha256"])),
    ).fetchone()
    if clash is not None:
        raise HTTPException(
            409,
            f"版本号已存在：{key} 的 v{version_text} 已登记过另一份内容"
            f"（SHA-256 {str(clash['sha256'])[:12]}…）。"
            "同一固件的版本号不能复用，请改用新版本号；确要替换内容请先删除该版本再上传",
        )
    set_active = bool(data.get("set_active", True))
    current = connection.execute(
        "SELECT * FROM firmware WHERE name = ? AND deleted_at IS NULL AND active = 1 LIMIT 1", (key,)
    ).fetchone()
    if current is not None and str(current["sha256"]) == str(data["sha256"]):
        connection.execute(
            "UPDATE firmware SET version = ?, product_model = ?, component = ?, description = ?, size = ?, "
            "released_by = ?, revision = ?, updated_at = ? WHERE id = ?",
            (
                data["version"],
                data["product_model"],
                data["component"],
                data["description"],
                data["size"],
                str(actor or ""),
                revision,
                now,
                current["id"],
            ),
        )
        return
    if current is not None and set_active:
        connection.execute("UPDATE firmware SET active = 0 WHERE name = ? AND deleted_at IS NULL", (key,))
        active = 1
    elif current is None:
        active = 1  # 没有当前版本的固件名（首次发布 / 墓碑后重发）：新行必须是当前版本
    else:
        active = 0
    connection.execute(
        "INSERT INTO firmware(id, name, active, version, product_model, component, description, size, sha256, "
        "released_by, revision, created_at, updated_at, deleted_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)",
        (
            new_id("fw"),
            key,
            active,
            data["version"],
            data["product_model"],
            data["component"],
            data["description"],
            data["size"],
            data["sha256"],
            str(actor or ""),
            revision,
            now,
            now,
        ),
    )


def _upsert_repair(
    connection: Any, key: str, data: dict[str, Any], revision: int, actor: str = "", *, created_at: str = ""
) -> None:
    now = utc_now()
    connection.execute(
        "INSERT INTO repairs(id, sn, product_model, station_code, flow_uid, report_no, defect_code, phenomenon, "
        "cause, action, parts, operator, result, minutes, note, created_by, created_at, updated_at, deleted_at, "
        "revision) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?) "
        "ON CONFLICT(id) DO UPDATE SET sn = excluded.sn, product_model = excluded.product_model, "
        "station_code = excluded.station_code, flow_uid = excluded.flow_uid, report_no = excluded.report_no, "
        "defect_code = excluded.defect_code, phenomenon = excluded.phenomenon, cause = excluded.cause, "
        "action = excluded.action, parts = excluded.parts, operator = excluded.operator, "
        "result = excluded.result, minutes = excluded.minutes, note = excluded.note, "
        "updated_at = excluded.updated_at, deleted_at = NULL, revision = excluded.revision",
        (
            int(key),
            data["sn"],
            data["product_model"],
            data["station_code"],
            data["flow_uid"],
            data["report_no"],
            data["defect_code"],
            data["phenomenon"],
            data["cause"],
            data["action"],
            data["parts"],
            data["operator"],
            data["result"],
            data["minutes"],
            data["note"],
            str(actor or ""),
            created_at or now,
            now,
            revision,
        ),
    )


def _check_flow_version_conn(
    connection: Any, uid: str, current: Any, data: dict[str, Any], content_hash: str
) -> None:
    """同一版本号不允许对应不同内容；内容变化必须带更高的 version。"""
    version = int(data["version"])
    existing = connection.execute(
        "SELECT content_hash FROM flow_versions WHERE uid = ? AND version = ?", (uid, version)
    ).fetchone()
    if existing is not None and existing["content_hash"] != content_hash:
        raise HTTPException(
            409,
            detail={"message": f"流程版本 {version} 的内容与 Hub 已有版本不一致", "remote": _remote("flow", current)},
        )
    if content_hash != current["content_hash"] and version <= int(current["version"]):
        raise HTTPException(
            409,
            detail={"message": "流程内容已变化，但版本号没有递增", "remote": _remote("flow", current)},
        )


# ---------- 拉取（终端长轮询） ----------


def load_changes(db: Any, since: int, limit: int) -> dict[str, Any]:
    """``since`` 之后的主数据变更：按 revision 升序，载荷是实体的**当前**内容。

    ``next_since`` 是终端接下来该用的游标（这批里最大的 revision）；``has_more`` 表示后面还有
    没取完的变更，终端应当立刻再拉一批，不必等下一轮。
    """
    rows = db.all(
        "SELECT revision, entity, key, op, changed_at FROM changes WHERE revision > ? ORDER BY revision LIMIT ?",
        (int(since), int(limit)),
    )
    items: list[dict[str, Any]] = []
    for row in rows:
        entity = str(row["entity"])
        key = str(row["key"])
        if entity not in _TABLES:
            continue
        current = load_entity(db, entity, key)
        if current is None:
            items.append(
                {
                    "revision": int(row["revision"]),
                    "entity": entity,
                    "key": key,
                    "op": "delete",
                    "payload": {"deleted": True},
                }
            )
            continue
        items.append(
            {
                "revision": int(row["revision"]),
                "entity": entity,
                "key": key,
                "op": "delete" if current["deleted_at"] else "upsert",
                "payload": entity_payload(entity, current),
            }
        )
    latest_row = db.one("SELECT COALESCE(MAX(revision), 0) AS revision FROM changes")
    latest = int(latest_row["revision"] if latest_row else 0)
    next_since = int(rows[-1]["revision"]) if rows else int(since)
    return {"changes": items, "next_since": next_since, "latest": latest, "has_more": next_since < latest}


def record_cursor(
    db: Any, site_code: str, station_code: str, cursor: int, *, device_pk: int | None = None
) -> None:
    """记下一台终端已经拿到的主数据版本（“流程已下发到几台”按它算）。只增不减，同工站多台各记各的。"""
    cursor = int(cursor)
    if cursor <= 0:
        return
    if not device_pk:
        dev = db.one("SELECT id FROM devices WHERE site_code = ? AND station_code = ? ORDER BY id LIMIT 1", (site_code, station_code))
        device_pk = int(dev["id"]) if dev is not None else 0
    row = db.one("SELECT master_cursor FROM device_status WHERE device_pk = ?", (int(device_pk),))
    if row is not None and int(row["master_cursor"]) >= cursor:
        return
    db.execute(
        "INSERT INTO device_status(site_code, device_pk, station_code, master_cursor, reported_at) VALUES (?, ?, ?, ?, ?) "
        "ON CONFLICT(site_code, device_pk) DO UPDATE SET master_cursor = excluded.master_cursor, "
        "station_code = excluded.station_code",
        (site_code, int(device_pk), station_code, cursor, utc_now()),
    )


def create_master_router(ctx: HubContext) -> APIRouter:
    """构建 /api/v1/master 路由。"""
    router = APIRouter(prefix="/api/v1/master", tags=["Hub 主数据"])
    require_device = device_dependency(ctx.identity)

    @router.post("/push")
    def push(payload: MasterPushPayload, device: Any = Depends(require_device)) -> dict[str, Any]:
        """接收一条主数据变更；409 表示版本冲突（响应里带远端实体）。"""
        if device["station_code"] == SITE_WIDE:
            # 云端的站点接入账号代表整个站点，没有“并发基线”可言：主数据只能由 Hub 走变更日志上报
            raise HTTPException(403, "站点接入账号不能直接推送主数据，请使用 /api/v1/uplink/master")
        return ctx.apply(
            ctx.data_for(device["site_code"]),
            payload.entity,
            payload.key,
            payload.op,
            payload.payload,
            payload.base_revision,
            actor=f"终端 {device['name'] or device['station_code']}",
            merge_latest=payload.merge_latest,
        )

    @router.get("/terminal-users")
    def terminal_user_snapshot(device: Any = Depends(require_device)) -> dict[str, Any]:
        """设备侧拉取终端账号全量快照（含口令哈希，供离线登录；初始 revision=0 的种子账号靠它首次对齐）。"""
        if device["station_code"] == SITE_WIDE:
            raise HTTPException(403, "站点接入账号不能拉取终端登录账号")
        db = ctx.data_for(device["site_code"])
        rows = db.all("SELECT * FROM terminal_accounts WHERE deleted_at IS NULL ORDER BY username")
        return {
            "hub_id": instance_id(db),
            "users": [entity_payload("user", r) for r in rows],
            "server_time": utc_now(),
        }

    @router.get("/changes")
    async def changes(
        since: int = Query(default=0, ge=0),
        limit: int = Query(default=200, ge=1, le=500),
        wait: float = Query(default=0, ge=0),
        device: Any = Depends(require_device),
    ) -> dict[str, Any]:
        """返回 since 之后的主数据变更（按 revision 升序，载荷为当前实体）。

        带了 ``wait``（秒，最长 60）且没有新变更时在服务端挂起：期间有变更立即返回，超时返回空列表。
        等待不占工作线程；每台终端拿到的游标顺手记下来，供“已下发到几台”统计。
        """
        db = ctx.data_for(device["site_code"])
        result = await run_in_threadpool(load_changes, db, since, limit)
        if not result["changes"] and wait > 0:
            woken = await ctx.notifier.wait_change(result["latest"], min(float(wait), MAX_WAIT_S))
            if woken:
                result = await run_in_threadpool(load_changes, db, since, limit)
        if device["station_code"] != SITE_WIDE:
            await run_in_threadpool(
                record_cursor, ctx.identity, device["site_code"], device["station_code"], result["next_since"],
                device_pk=int(device["id"]),
            )
        return result

    return router


def create_flow_draft_router(ctx: HubContext) -> APIRouter:
    """终端提交/撤回调试副本草稿：写 flow_drafts（与控制台草稿同一张表，发布守卫同一套）。

    草稿不进 changes 流：各终端看不到别人的草稿，生产版本不受任何影响；
    发布仍走控制台「发布并下发」（expected_draft_at / base_revision 守卫 + diff 确认）。
    """
    router = APIRouter(prefix="/api/v1/flows", tags=["Hub 主数据"])
    require_device = device_dependency(ctx.identity)

    @router.post("/{flow_uid}/draft")
    def push_flow_draft(flow_uid: str, payload: FlowDraftPushPayload, device: Any = Depends(require_device)) -> dict[str, Any]:
        """接收终端调试副本：写入/覆盖该流程的草稿（每流程一份，控制台可见来源）。

        副本所基于的 revision 落后于当前 revision 时照样接收并返回 ``outdated=true``——
        发布时与控制台草稿同一套 409 diff 守卫，由发布人决定覆盖或 rebase。
        """
        db = ctx.data_for(device["site_code"])
        flow = db.one(
            "SELECT uid, name, product_model, station_code, revision FROM flows WHERE uid = ? AND deleted_at IS NULL",
            (flow_uid,),
        )
        if flow is None:
            raise HTTPException(404, "流程在主服务端上不存在（可能已删除）")
        definition = payload.definition
        if not isinstance(definition, dict) or "steps" not in definition:
            raise HTTPException(422, "definition 不是合法的流程定义（缺 steps）")
        outdated = int(payload.base_revision) != int(flow["revision"])
        saved_by = str(payload.saved_by or device["name"] or device["station_code"] or "终端")
        db.execute(
            "INSERT INTO flow_drafts(uid, name, product_model, station_code, definition_json, base_revision, saved_by, saved_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(uid) DO UPDATE SET definition_json = excluded.definition_json, base_revision = excluded.base_revision, "
            "saved_by = excluded.saved_by, saved_at = excluded.saved_at",
            (
                flow["uid"],
                flow["name"],
                flow["product_model"],
                flow["station_code"],
                json_dumps(definition),
                int(payload.base_revision),
                saved_by,
                utc_now(),
            ),
        )
        return {"ok": True, "revision": int(flow["revision"]), "outdated": outdated}

    @router.delete("/{flow_uid}/draft")
    def discard_flow_draft(flow_uid: str, device: Any = Depends(require_device)) -> dict[str, Any]:
        """终端撤回已提交的草稿（放弃调试副本时调用）；草稿本来就不进 changes 流，撤回无下发副作用。"""
        db = ctx.data_for(device["site_code"])
        row = db.one("SELECT uid FROM flow_drafts WHERE uid = ?", (flow_uid,))
        if row is None:
            raise HTTPException(404, "这份流程没有已提交的草稿")
        db.execute("DELETE FROM flow_drafts WHERE uid = ?", (flow_uid,))
        return {"ok": True, "message": "已撤回提交的草稿"}

    return router


# ---------- 云端：应用站点 Hub 上报的主数据 ----------


def apply_relayed_changes(db: Any, changes: list[dict[str, Any]]) -> dict[str, Any]:
    """云端：应用站点 Hub 上报的主数据变更日志。

    返回 ``applied``（应用数）、``skipped``（版本不比云端新或格式不对，直接跳过）、
    ``failed``（单条内容有问题被拒的清单）与 ``latest``（云端最新版本）。

    一个站点在云端只有它的 Hub 这一个写入方，所以不做版本冲突判定；只应用比云端已有的
    最新版本更高的变更——重复上报、断线后重发、重启后续传都安全。每个变更在云端记一条
    同编号的 changes 行，实体内容取上报时的当前状态；删除（含“后来被删掉”的实体）落墓碑。
    单条失败只回滚这一条（SAVEPOINT），不让一条坏数据拖垮整批。
    """
    applied = skipped = 0
    failed: list[dict[str, Any]] = []
    with db.transaction() as connection:
        latest = int(connection.execute("SELECT COALESCE(MAX(revision), 0) FROM changes").fetchone()[0])
        for change in sorted(changes, key=_revision_of):
            revision = _revision_of(change)
            entity = str(change.get("entity") or "")
            key = str(change.get("key") or "").strip()
            if revision <= latest or entity not in RELAY_ENTITIES or not key:
                skipped += 1
                continue
            payload = change.get("payload") if isinstance(change.get("payload"), dict) else {}
            deleted = str(change.get("op") or "upsert") == "delete" or bool(payload.get("deleted"))
            changed_at = str(change.get("changed_at") or utc_now())
            connection.execute("SAVEPOINT relay")
            try:
                if deleted:
                    _tombstone_row(connection, entity, key, revision, changed_at, payload)
                    operation = "delete"
                else:
                    _relay_upsert_conn(connection, entity, key, payload, revision)
                    operation = "upsert"
                connection.execute(
                    "INSERT INTO changes(revision, entity, key, op, changed_at) VALUES (?, ?, ?, ?, ?)",
                    (revision, entity, key, operation, changed_at),
                )
            except Exception as exc:  # noqa: BLE001 - 单条坏数据只影响它自己
                connection.execute("ROLLBACK TO relay")
                connection.execute("RELEASE relay")
                failed.append(
                    {"entity": entity, "key": key, "revision": revision, "message": _error_text(exc)}
                )
                continue
            connection.execute("RELEASE relay")
            latest = revision
            applied += 1
    return {"applied": applied, "skipped": skipped, "failed": failed, "latest": latest}


def _error_text(exc: Exception) -> str:
    """异常 → 页面上能看懂的一句话（HTTPException 取 detail 里的 message）。"""
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict):
        return str(detail.get("message") or detail)[:300]
    return str(detail)[:300] if detail is not None else str(exc)[:300]


def _revision_of(change: dict[str, Any]) -> int:
    """变更的版本号；缺失或不是整数时按 0（会被当成“已经应用过”跳过）。"""
    try:
        return int(change.get("revision") or 0)
    except (TypeError, ValueError):
        return 0


def _relay_upsert_conn(connection: Any, entity: str, key: str, payload: dict[str, Any], revision: int) -> None:
    """云端落一条上报的实体：内容已在厂内 Hub 校验过，这里只做字段规范化，不再编译流程。"""
    if entity == "user":
        raise HTTPException(422, "终端账号不参与云端上报")
    if entity == "product":
        _upsert_product(connection, key, _validate_product(key, payload), revision)
    elif entity == "station":
        _upsert_station(connection, key, _validate_station(key, payload), revision)
    elif entity == "repair":
        data = _validate_repair(key, payload)
        _upsert_repair(
            connection, key, data, revision, str(payload.get("created_by") or ""), created_at=data["created_at"]
        )
    else:
        definition = payload.get("definition")
        if not isinstance(definition, dict):
            raise HTTPException(422, {"message": f"流程 {key} 的上报内容缺少定义", "key": key})
        normalized = {
            "uid": key,
            "name": str(payload.get("name") or key).strip() or key,
            "product_model": str(payload.get("product_model") or ""),
            "station_code": str(payload.get("station_code") or ""),
            "version": max(1, int(payload.get("version") or 1)),
            "enabled": 1 if payload.get("enabled", True) else 0,
            "definition": definition,
            "step_count": flow_step_count(definition),
        }
        content_hash = str(payload.get("content_hash") or "") or flow_content_hash(
            normalized["name"],
            normalized["product_model"],
            normalized["station_code"],
            normalized["version"],
            normalized["enabled"],
            definition,
        )
        _upsert_flow(connection, key, normalized, content_hash, revision, "uplink")


# ---------- 读取 ----------


def _current_conn(connection: Any, entity: str, key: str) -> Any | None:
    """事务内读取当前实体。

    固件同名多版本并存：当前行 = live 的 active 行；整名删光后取登记最新的墓碑行
    （删除幂等与并发基线都靠它）。
    """
    if entity == "firmware":
        return connection.execute(
            "SELECT * FROM firmware WHERE name = ? "
            "ORDER BY (deleted_at IS NULL) DESC, active DESC, revision DESC, rowid DESC LIMIT 1",
            (key,),
        ).fetchone()
    table, column = _TABLES[entity]
    return connection.execute(f"SELECT * FROM {table} WHERE {column} = ?", (_key_value(entity, key),)).fetchone()


def load_entity(db: Any, entity: str, key: str) -> Any | None:
    """读取一个主数据实体的当前行（含已删除的墓碑行）；不存在返回 None。

    固件取当前版本行（变更流的载荷就是它：终端只下载当前版本）。
    """
    if entity == "firmware":
        return db.one(
            "SELECT * FROM firmware WHERE name = ? "
            "ORDER BY (deleted_at IS NULL) DESC, active DESC, revision DESC, rowid DESC LIMIT 1",
            (key,),
        )
    table, column = _TABLES[entity]
    return db.one(f"SELECT * FROM {table} WHERE {column} = ?", (_key_value(entity, key),))


def _accepted(entity: str, key: str, revision: int, content_hash: str) -> dict[str, Any]:
    return {"revision": revision, "entity": entity, "key": key, "content_hash": content_hash}


def _remote(entity: str, row: Any) -> dict[str, Any]:
    return {"revision": int(row["revision"]), "payload": entity_payload(entity, row)}


def entity_payload(entity: str, row: Any) -> dict[str, Any]:
    """主数据行 → 对外载荷：终端拉取、Hub 上报云端、管理页都用这一个形状。"""
    if entity == "product":
        return {
            "code": row["code"],
            "name": row["name"],
            "spec": row["spec"],
            "description": row["description"],
            "enabled": bool(row["enabled"]),
            "deleted": bool(row["deleted_at"]),
            "revision": int(row["revision"]),
        }
    if entity == "station":
        return {
            "code": row["code"],
            "name": row["name"],
            "line": row["line"],
            "station_type": row["station_type"],
            "product_model": row["product_model"],
            "enabled": bool(row["enabled"]),
            "deleted": bool(row["deleted_at"]),
            "revision": int(row["revision"]),
        }
    if entity == "user":
        return {
            "username": row["username"],
            "display_name": row["display_name"],
            "role": row["role"],
            "features": json.loads(row["features"]) if row["features"] else None,
            "password_salt": row["password_salt"],
            "password_hash": row["password_hash"],
            "enabled": bool(row["enabled"]),
            "updated_at": str(row["client_updated_at"] or row["updated_at"] or ""),
            "deleted": bool(row["deleted_at"]),
            "revision": int(row["revision"]),
        }
    if entity == "firmware":
        # 只有清单，没有文件本体：终端看到后按 name 去下载，再按 sha256 / size 校验。
        # id / active 标出这是哪个版本行、是不是当前版本（老终端会忽略这两个新字段）
        return {
            "id": row["id"],
            "name": row["name"],
            "active": bool(row["active"]),
            "version": row["version"],
            "product_model": row["product_model"],
            "component": row["component"],
            "description": row["description"],
            "size": int(row["size"]),
            "sha256": row["sha256"],
            "deleted": bool(row["deleted_at"]),
            "revision": int(row["revision"]),
        }
    if entity == "repair":
        return {
            **{field: row[field] for field in _REPAIR_FIELDS},
            "id": int(row["id"]),
            "minutes": int(row["minutes"]),
            "note": row["note"],
            "created_by": row["created_by"],
            "created_at": row["created_at"],
            "deleted": bool(row["deleted_at"]),
            "revision": int(row["revision"]),
        }
    definition = json.loads(row["definition_json"]) if row["definition_json"] else {}
    return {
        "uid": row["uid"],
        "name": row["name"],
        "product_model": row["product_model"],
        "station_code": row["station_code"],
        "version": int(row["version"]),
        "enabled": bool(row["enabled"]),
        "definition": definition,
        "content_hash": row["content_hash"],
        "updated_at": str(row["client_updated_at"] or row["updated_at"] or ""),
        "deleted": bool(row["deleted_at"]),
        "revision": int(row["revision"]),
    }


def _current_hash(row: Any, entity: str) -> str:
    if entity == "flow":
        return str(row["content_hash"] or "")
    if entity == "firmware":
        return str(row["sha256"] or "")
    return ""


def _same_content(entity: str, row: Any, data: dict[str, Any], content_hash: str) -> bool:
    """当前 Hub 行与本次写入内容是否一致（一致则幂等返回，不产生新版本）。"""
    if entity == "user":
        columns = ("display_name", "role", "features", "password_salt", "password_hash")
        return all(str(row[c] or "") == str(data[c] or "") for c in columns) and int(row["enabled"]) == int(data["enabled"])
    if entity == "flow":
        return str(row["content_hash"] or "") == content_hash and int(row["enabled"]) == int(data["enabled"])
    if entity == "firmware":
        columns = ("version", "product_model", "component", "description", "sha256")
        return all(row[column] == data[column] for column in columns) and int(row["size"]) == int(data["size"])
    if entity == "repair":
        fields = ("minutes", *_REPAIR_FIELDS)
        return all(row[column] == data[column] for column in fields)
    if entity == "product":
        return (
            row["name"] == data["name"]
            and row["spec"] == data["spec"]
            and row["description"] == data["description"]
            and int(row["enabled"]) == int(data["enabled"])
        )
    return (
        row["name"] == data["name"]
        and row["line"] == data["line"]
        and row["station_type"] == data["station_type"]
        and row["product_model"] == data["product_model"]
        and int(row["enabled"]) == int(data["enabled"])
    )
