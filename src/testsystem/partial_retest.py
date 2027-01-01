"""正式局部补测：预览范围解析、运行时过滤、变量依赖与链聚合纯逻辑。"""
from __future__ import annotations

import ast
import json
import re
import threading
from typing import Any

from .protocols import create_protocol
from .utils import CALC_FUNCTION_NAMES, json_dumps, utc_now

BUILTIN_VARIABLES = frozenset({
    "sn", "station", "operator", "run_id", "product_model", "iteration", "iteration0",
    "branches", "subflows", "last_response", "signals",
})
TEMPLATE_VAR_RE = re.compile(r"\$\{\s*([A-Za-z_][A-Za-z0-9_]*)")
IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
PLACEHOLDER_MESSAGE = "未执行"
MAX_CONTEXT_VALUE_BYTES = 16 * 1024


def _row_value(row: Any, key: str, default: Any = None) -> Any:
    if isinstance(row, dict):
        return row.get(key, default)
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return default


def context_snapshot(context: dict[str, Any]) -> dict[str, Any]:
    snapshot: dict[str, Any] = {}
    for key, value in context.items():
        name = str(key)
        if name.startswith("_"):
            continue
        try:
            text = json_dumps(value)
            if len(text.encode("utf-8")) > MAX_CONTEXT_VALUE_BYTES:
                continue
            snapshot[name] = json.loads(text)
        except (TypeError, ValueError):
            text = str(value)
            if len(text.encode("utf-8")) <= MAX_CONTEXT_VALUE_BYTES:
                snapshot[name] = text
    return snapshot


def scope_from_run(row: Any) -> dict[str, Any]:
    raw = _row_value(row, "scope_json")
    if not raw:
        return {}
    try:
        value = json.loads(raw) if isinstance(raw, str) else raw
        return value if isinstance(value, dict) else {}
    except (TypeError, ValueError):
        return {}


def inject_inherited_context(context: dict[str, Any], scope: dict[str, Any]) -> None:
    inherited = scope.get("inherited_context")
    if not isinstance(inherited, dict):
        return
    for key, value in inherited.items():
        if key not in BUILTIN_VARIABLES and not str(key).startswith("_"):
            context[str(key)] = value


class PartialScopeFilter:
    def __init__(
        self,
        mode: str,
        target_item_id: str | None,
        target_node_id: str | None,
        resolved_item_ids: list[str] | set[str],
        resolved_node_ids: list[str] | set[str],
    ):
        self.mode = mode
        self.target_item_id = str(target_item_id or "")
        self.target_node_id = str(target_node_id or "")
        self.item_ids = set(resolved_item_ids)
        self.node_ids = set(resolved_node_ids)
        self.started = False
        self._lock = threading.Lock()

    def should_run(self, node_id: str, path: str) -> bool:
        with self._lock:
            if self.mode == "from":
                if self.started:
                    return True
                if (
                    path == self.target_item_id
                    or node_id == self.target_node_id
                    or path == self.target_node_id
                ):
                    self.started = True
                    return True
                return False
            return path in self.item_ids or node_id in self.node_ids


def scope_filter_for_run(run_row: Any) -> PartialScopeFilter | None:
    if _row_value(run_row, "run_kind", "FULL") != "PARTIAL":
        return None
    scope = scope_from_run(run_row)
    mode = str(scope.get("mode") or "")
    if mode not in {"from", "only", "selected"}:
        return None
    return PartialScopeFilter(
        mode,
        scope.get("target_item_id"),
        scope.get("target_node_id"),
        scope.get("resolved_item_ids") or [],
        scope.get("resolved_node_ids") or [],
    )


def _control_details(control: Any) -> dict[str, Any]:
    details = _row_value(control, "details")
    if isinstance(details, dict):
        return details
    raw = _row_value(control, "details_json", "{}")
    try:
        parsed = json.loads(raw or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except (TypeError, ValueError):
        return {}


def _untaken_prefixes(controls: Any) -> list[str]:
    prefixes: list[str] = []
    for control in controls or []:
        ctype = _row_value(control, "type") or _row_value(control, "node_type")
        cpath = _row_value(control, "path")
        branch = _control_details(control).get("branch")
        if ctype == "condition" and cpath and branch in {"then", "else"}:
            other = "else" if branch == "then" else "then"
            prefixes.append(f"{cpath}.{other}/")
    return prefixes


def _string_template_vars(value: Any, found: set[str]) -> None:
    if isinstance(value, str):
        found.update(TEMPLATE_VAR_RE.findall(value))
    elif isinstance(value, dict):
        for child in value.values():
            _string_template_vars(child, found)
    elif isinstance(value, (list, tuple)):
        for child in value:
            _string_template_vars(child, found)


def _calc_names(expression: str) -> set[str]:
    try:
        tree = ast.parse(expression, mode="eval")
    except (SyntaxError, ValueError, TypeError):
        return set()
    return {
        node.id for node in ast.walk(tree)
        if isinstance(node, ast.Name)
        and node.id not in CALC_FUNCTION_NAMES
        and node.id not in {"true", "false", "True", "False", "None", "and", "or", "not", "in"}
    }


def _action_producers(action: dict[str, Any], producers: set[str]) -> None:
    kind = action.get("type")
    variable = action.get("variable")
    save_as = action.get("save_as")
    if kind in {"set", "calc", "extract", "input", "probe_alloc"} and isinstance(variable, str) and IDENTIFIER_RE.fullmatch(variable):
        producers.add(variable)
    if isinstance(save_as, str) and IDENTIFIER_RE.fullmatch(save_as):
        producers.add(save_as)
    for child in action.get("actions") or []:
        if isinstance(child, dict):
            _action_producers(child, producers)


def _action_references(actions: Any) -> tuple[set[str], set[str]]:
    refs: set[str] = set()
    producers: set[str] = set()
    for action in actions or []:
        if not isinstance(action, dict):
            continue
        if action.get("type") != "foreach":
            _string_template_vars(action, refs)
        else:
            for key, value in action.items():
                if key != "actions":
                    _string_template_vars(value, refs)
        if action.get("type") == "calc" and isinstance(action.get("expression"), str):
            refs.update(_calc_names(action["expression"]))
        _action_producers(action, producers)
    return refs, producers


def _condition_refs(condition: Any) -> set[str]:
    if not isinstance(condition, dict):
        return set()
    refs: set[str] = set()
    for value in condition.values():
        _string_template_vars(value, refs)
    return refs


def _flatten_entries(
    script: dict[str, Any], controls: Any = None,
) -> list[dict[str, Any]]:
    is_v1 = int(script.get("schema_version", 1) or 1) == 1
    subflows = script.get("subflows") or {}
    entries: list[dict[str, Any]] = []

    def walk(nodes: Any, parent_path: str, visiting: set[str], parent_refs: set[str]) -> None:
        for node in nodes or []:
            if not isinstance(node, dict) or not node.get("id"):
                continue
            node_type = node.get("type", "test")
            node_path = f"{parent_path}/{node['id']}"
            if node_type == "test":
                own_refs, _ = _action_references(node.get("actions"))
                own_refs.update(_action_references(node.get("cleanup_actions"))[0])
                entries.append({
                    "item_id": str(node["id"]) if is_v1 else node_path,
                    "node_id": str(node["id"]),
                    "path": str(node["id"]) if is_v1 else node_path,
                    "runtime_path": node_path,
                    "name": str(node.get("name") or node["id"]),
                    "disabled": bool(node.get("disabled")),
                    "node": node,
                    "depends": (own_refs | parent_refs),
                })
            elif node_type == "condition":
                refs = parent_refs | _condition_refs(node.get("condition"))
                walk(node.get("then"), f"{node_path}.then", visiting, refs)
                walk(node.get("else"), f"{node_path}.else", visiting, refs)
            elif node_type == "parallel":
                for branch in node.get("branches") or []:
                    walk(branch.get("steps"), f"{node_path}.{branch.get('id', '?')}", visiting, parent_refs)
            elif node_type == "loop":
                refs = parent_refs | _condition_refs(node.get("condition"))
                walk(node.get("steps"), f"{node_path}[1]", visiting, refs)
            elif node_type == "subflow" and node.get("subflow") and len(visiting) < 6:
                name = str(node["subflow"])
                definition = subflows.get(name)
                if definition is not None and name not in visiting:
                    input_refs = set(parent_refs)
                    _string_template_vars(node.get("inputs", {}), input_refs)
                    walk(definition.get("steps"), f"{node_path}<{name}>", visiting | {name}, input_refs)

    walk(script.get("steps"), "root", set(), set())
    prefixes = _untaken_prefixes(controls)
    filtered = [entry for entry in entries if not any(entry["runtime_path"].startswith(p) for p in prefixes)]
    for index, entry in enumerate(filtered):
        entry["sequence"] = index
        entry["index"] = index + 1
    return filtered


def flatten_preview_items(script: dict[str, Any], controls: Any = None) -> list[dict[str, Any]]:
    return [
        {
            "item_id": entry["item_id"],
            "node_id": entry["node_id"],
            "path": entry["path"],
            "name": entry["name"],
            "sequence": entry["sequence"],
            "disabled": entry["disabled"],
            "index": entry["index"],
        }
        for entry in _flatten_entries(script, controls)
    ]


def is_unexecuted_row(row: Any) -> bool:
    status = str(_row_value(row, "status", "") or "")
    attempts = int(_row_value(row, "attempts", 0) or 0)
    message = str(_row_value(row, "message", "") or "")
    return status == "PENDING" or (attempts == 0 and PLACEHOLDER_MESSAGE in message)


def is_real_result_row(row: Any) -> bool:
    if int(_row_value(row, "carried_forward", 0) or 0):
        return False
    if int(_row_value(row, "skipped", 0) or 0):
        return False
    return not is_unexecuted_row(row) and str(_row_value(row, "status", "")) in {"PASS", "FAIL"}


def _status_from_counts(failed: int, untested: int, passed: int) -> str:
    if failed > 0:
        return "FAIL"
    if untested > 0 or passed == 0:
        return "INCOMPLETE"
    return "PASS"


def _safe_json_loads(value: Any, default: Any) -> Any:
    try:
        return json.loads(value) if value else default
    except (TypeError, ValueError):
        return default


def build_chain_info(
    connection: Any,
    run_id: str,
    in_scope_item_ids: set[str] | None = None,
) -> dict[str, Any] | None:
    anchor = connection.execute("SELECT * FROM test_runs WHERE id = ?", (run_id,)).fetchone()
    if anchor is None:
        return None
    root_id = str(_row_value(anchor, "chain_root_run_id") or anchor["id"])
    runs = connection.execute(
        "SELECT * FROM test_runs WHERE chain_root_run_id = ? OR id = ? "
        "ORDER BY COALESCE(chain_seq, 1), started_at, id",
        (root_id, root_id),
    ).fetchall()
    root = next((row for row in runs if row["id"] == root_id), runs[0] if runs else anchor)
    root_id = str(root["id"])
    script = _safe_json_loads(root["script_snapshot_json"], {})
    control_rows = connection.execute(
        "SELECT node_id, node_name, node_type, path, status, details_json FROM control_events WHERE run_id = ? ORDER BY id",
        (root_id,),
    ).fetchall()
    controls = [
        {
            "node_id": row["node_id"],
            "name": row["node_name"],
            "type": row["node_type"],
            "path": row["path"],
            "status": row["status"],
            "details": _safe_json_loads(row["details_json"], {}),
        }
        for row in control_rows
    ]
    preview = flatten_preview_items(script, controls)
    preview_by_id = {item["item_id"]: item for item in preview}

    run_ids = [row["id"] for row in runs]
    placeholders = ",".join("?" * len(run_ids)) if run_ids else "''"
    reports = connection.execute(
        f"SELECT * FROM reports WHERE run_id IN ({placeholders}) ORDER BY finished_at, rowid",
        tuple(run_ids),
    ).fetchall()
    report_by_run: dict[str, Any] = {}
    for report in reports:
        report_by_run[report["run_id"]] = report

    item_rows = connection.execute(
        f"SELECT * FROM test_items WHERE run_id IN ({placeholders}) ORDER BY sequence, id",
        tuple(run_ids),
    ).fetchall()
    rows_by_run: dict[str, list[Any]] = {rid: [] for rid in run_ids}
    rows_by_key: dict[str, list[Any]] = {}
    for row in item_rows:
        rows_by_run.setdefault(row["run_id"], []).append(row)
        if not int(_row_value(row, "carried_forward", 0) or 0):
            rows_by_key.setdefault(str(row["item_id"]), []).append(row)

    effective: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for item in preview:
        iid = item["item_id"]
        order.append(iid)
        effective[iid] = {
            "item_id": iid,
            "node_id": item["node_id"],
            "path": item["path"],
            "iteration": None,
            "name": item["name"],
            "sequence": item["sequence"],
            "status": "SKIP" if item["disabled"] else "PENDING",
            "untested": not item["disabled"],
            "disabled": item["disabled"],
            "actual": None,
            "expected": None,
            "message": "流程已屏蔽" if item["disabled"] else "尚未执行",
            "duration_ms": 0,
            "assertions": [],
            "prints": [],
            "source_run_id": root_id,
            "source_run_kind": _row_value(root, "run_kind", "FULL") or "FULL",
            "source_chain_seq": int(_row_value(root, "chain_seq", 1) or 1),
            "source_report_id": (report_by_run.get(root_id) or {})["id"] if report_by_run.get(root_id) else None,
            "execution_count": 0,
            "attempts": 0,
        }

    required_ids = {item["item_id"] for item in preview if not item["disabled"]}
    execution_counts: dict[str, int] = {iid: 0 for iid in order}
    runs_by_id = {row["id"]: row for row in runs}

    for run_row in runs:
        rid = run_row["id"]
        report = report_by_run.get(rid)
        for row in rows_by_run.get(rid, []):
            key = str(row["item_id"])
            skipped = bool(_row_value(row, "skipped", 0))
            real = is_real_result_row(row)
            placeholder = is_unexecuted_row(row)
            if skipped and not int(_row_value(row, "carried_forward", 0) or 0):
                if key not in effective:
                    order.append(key)
                    effective[key] = {
                        "item_id": key,
                        "node_id": row["node_id"] or key,
                        "path": row["path"] or key,
                        "iteration": row["iteration"],
                        "name": row["item_name"],
                        "sequence": int(row["sequence"]),
                        "status": "SKIP",
                        "untested": False,
                        "disabled": True,
                        "actual": row["actual"],
                        "expected": row["expected"],
                        "message": row["message"],
                        "duration_ms": row["duration_ms"] or 0,
                        "assertions": _safe_json_loads(row["details_json"], []),
                        "prints": _safe_json_loads(row["prints_json"], []),
                        "source_run_id": rid,
                        "source_run_kind": run_row["run_kind"] or "FULL",
                        "source_chain_seq": int(run_row["chain_seq"] or 1),
                        "source_report_id": report["id"] if report else None,
                        "execution_count": 0,
                        "attempts": int(row["attempts"] or 0),
                    }
                continue
            if not real:
                if placeholder and key in effective and effective[key]["untested"]:
                    effective[key]["message"] = row["message"] or "尚未执行"
                if key not in effective:
                    order.append(key)
                    effective[key] = {
                        "item_id": key,
                        "node_id": row["node_id"] or key,
                        "path": row["path"] or key,
                        "iteration": row["iteration"],
                        "name": row["item_name"],
                        "sequence": int(row["sequence"]),
                        "status": "PENDING",
                        "untested": True,
                        "disabled": False,
                        "actual": None,
                        "expected": None,
                        "message": row["message"] or "尚未执行",
                        "duration_ms": 0,
                        "assertions": [],
                        "prints": [],
                        "source_run_id": rid,
                        "source_run_kind": run_row["run_kind"] or "FULL",
                        "source_chain_seq": int(run_row["chain_seq"] or 1),
                        "source_report_id": report["id"] if report else None,
                        "execution_count": 0,
                        "attempts": 0,
                    }
                continue
            execution_counts[key] = execution_counts.get(key, 0) + 1
            if key not in effective:
                order.append(key)
            effective[key] = {
                "item_id": key,
                "node_id": row["node_id"] or key,
                "path": row["path"] or key,
                "iteration": row["iteration"],
                "name": row["item_name"],
                "sequence": int(row["sequence"]),
                "status": row["status"],
                "untested": False,
                "disabled": False,
                "actual": row["actual"],
                "expected": row["expected"],
                "message": row["message"],
                "duration_ms": row["duration_ms"] or 0,
                "assertions": _safe_json_loads(row["details_json"], []),
                "prints": _safe_json_loads(row["prints_json"], []),
                "source_run_id": rid,
                "source_run_kind": run_row["run_kind"] or "FULL",
                "source_chain_seq": int(run_row["chain_seq"] or 1),
                "source_report_id": report["id"] if report else None,
                "execution_count": execution_counts[key],
                "attempts": int(row["attempts"] or 0),
            }
            if not skipped:
                required_ids.add(key)

    active_run = next((row for row in reversed(runs) if row["status"] == "RUNNING"), None)
    active_item_ids: set[str] = set()
    if active_run is not None:
        active_item_ids = {
            str(row["item_id"])
            for row in rows_by_run.get(active_run["id"], [])
            if row["status"] == "RUNNING" and not int(_row_value(row, "skipped", 0) or 0)
        }

    ordered_items: list[dict[str, Any]] = []
    for key in order:
        item = dict(effective[key])
        item["execution_count"] = execution_counts.get(key, item["execution_count"])
        item["in_scope_current"] = True if in_scope_item_ids is None else key in in_scope_item_ids
        if key in active_item_ids:
            item["status"] = "RUNNING"
        ordered_items.append(item)

    passed = sum(effective[key]["status"] == "PASS" for key in required_ids)
    failed = sum(effective[key]["status"] == "FAIL" for key in required_ids)
    untested = sum(
        effective[key]["untested"] or effective[key]["status"] in {"PENDING", "RUNNING"}
        for key in required_ids
    )
    skipped = sum(1 for item in ordered_items if item["status"] == "SKIP" or effective[item["item_id"]]["status"] == "SKIP")
    effective_status = "RUNNING" if active_run is not None else _status_from_counts(failed, untested, passed)

    root_report = report_by_run.get(root_id)
    latest_run = runs[-1] if runs else root
    runs_out = []
    for run_row in runs:
        rid = run_row["id"]
        rep = report_by_run.get(rid)
        scope = scope_from_run(run_row)
        mode = scope.get("mode")
        if (run_row["run_kind"] or "FULL") == "FULL":
            label = "整机测试"
        elif mode == "only":
            label = "仅补测选中项"
        elif mode == "selected":
            label = "指定项补测"
        else:
            label = "从选中项起补测"
        run_rows = rows_by_run.get(rid, [])
        real_rows = [row for row in run_rows if is_real_result_row(row)]
        runs_out.append({
            "run_id": rid,
            "chain_seq": int(run_row["chain_seq"] or 1),
            "run_kind": run_row["run_kind"] or "FULL",
            "status": run_row["status"],
            "report_id": rep["id"] if rep else None,
            "report_no": rep["report_no"] if rep else None,
            "report_kind": rep["report_kind"] if rep and "report_kind" in rep.keys() else ("FULL" if rep else None),
            "report_status": rep["status"] if rep else None,
            "mes_status": rep["mes_status"] if rep else None,
            "started_at": run_row["started_at"],
            "finished_at": run_row["finished_at"],
            "duration_ms": (rep["duration_ms"] if rep and rep["duration_ms"] is not None else 0),
            "scope_label": label,
            "executed_count": len(real_rows),
            "passed_count": sum(row["status"] == "PASS" for row in real_rows),
            "failed_count": sum(row["status"] == "FAIL" for row in real_rows),
            "reason": str(scope.get("reason") or ""),
        })

    items_out = []
    for item in ordered_items:
        public = {key: value for key, value in item.items() if key != "disabled"}
        items_out.append(public)

    closed_at = _row_value(root, "chain_closed_at")
    return {
        "root_run_id": root_id,
        "chain_root_run_id": root_id,
        "sn": root["sn"],
        "station": root["station"],
        "operator": latest_run["operator"] if len(runs) > 1 else root["operator"],
        "script_id": root["script_id"],
        "script_name": script.get("name") or "",
        "script_version": root["script_version"],
        "root_status": root["status"],
        "root_report_id": root_report["id"] if root_report else None,
        "root_report_no": root_report["report_no"] if root_report else None,
        "closed_at": closed_at,
        "effective_status": effective_status,
        "latest_run_status": latest_run["status"],
        "latest_run_kind": latest_run["run_kind"] or "FULL",
        "active_run_id": active_run["id"] if active_run else None,
        "partial_count": sum((row["run_kind"] or "FULL") == "PARTIAL" for row in runs),
        "total_required": len(required_ids),
        "passed": passed,
        "failed": failed,
        "untested": untested,
        "skipped": skipped,
        "runs": runs_out,
        "items": items_out,
    }


def _public_preview_item(entry: dict[str, Any], origin: str, effective_status: str) -> dict[str, Any]:
    return {
        "item_id": entry["item_id"],
        "node_id": entry["node_id"],
        "name": entry["name"],
        "sequence": entry["sequence"],
        "index": entry["index"],
        "origin": origin,
        "effective_status": effective_status,
    }


def _chain_context_sources(
    connection: Any,
    root_id: str,
    variable: str,
    producer_item_ids: set[str],
    producer_node_ids: set[str],
) -> list[dict[str, Any]]:
    rows = connection.execute(
        "SELECT ti.item_id, ti.node_id, ti.context_json, ti.finished_at, ti.sequence, "
        "r.id AS source_run_id, r.chain_seq, r.started_at AS run_started "
        "FROM test_items ti JOIN test_runs r ON r.id = ti.run_id "
        "WHERE (r.chain_root_run_id = ? OR r.id = ?) AND COALESCE(ti.carried_forward, 0) = 0 "
        "AND COALESCE(ti.context_json, '{}') NOT IN ('', '{}') "
        "ORDER BY COALESCE(r.chain_seq, 1) DESC, ti.sequence DESC, ti.id DESC",
        (root_id, root_id),
    ).fetchall()
    matching: list[dict[str, Any]] = []
    fallback: list[dict[str, Any]] = []
    for row in rows:
        context = _safe_json_loads(row["context_json"], {})
        if not isinstance(context, dict) or variable not in context:
            continue
        entry = {
            "variable": variable,
            "value": context[variable],
            "source_run_id": row["source_run_id"],
            "source_item_id": row["item_id"],
            "source_time": row["finished_at"] or row["run_started"],
        }
        if row["item_id"] in producer_item_ids or row["node_id"] in producer_node_ids:
            matching.append(entry)
        else:
            fallback.append(entry)
    return matching or fallback


def build_partial_plan(
    connection: Any,
    run_id: str,
    request_data: dict[str, Any],
    *,
    resource_conflict: str = "",
    hardware_checks: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    anchor = connection.execute("SELECT * FROM test_runs WHERE id = ?", (run_id,)).fetchone()
    if anchor is None:
        raise LookupError("测试运行记录不存在")
    root_id = str(_row_value(anchor, "chain_root_run_id") or anchor["id"])
    root = connection.execute("SELECT * FROM test_runs WHERE id = ?", (root_id,)).fetchone()
    if root is None:
        raise LookupError("链根运行记录不存在")
    script = _safe_json_loads(root["script_snapshot_json"], {})
    control_rows = connection.execute(
        "SELECT node_type, path, details_json FROM control_events WHERE run_id = ? ORDER BY id",
        (root_id,),
    ).fetchall()
    entries = _flatten_entries(script, control_rows)
    by_item_id = {entry["item_id"]: entry for entry in entries}
    mode = str(request_data.get("mode") or "")
    if mode not in {"from", "only", "selected"}:
        raise ValueError("mode 只能是 from / only / selected")
    raw_target = request_data.get("target_item_id")
    target_item_id = str(raw_target).strip() if isinstance(raw_target, str) and raw_target.strip() else None
    target_entry = by_item_id.get(target_item_id) if target_item_id else None
    raw_ids = request_data.get("item_ids") or []
    selected_ids = {str(value) for value in raw_ids if isinstance(value, str) and value}
    inherit_requested = [
        str(value) for value in (request_data.get("inherit_variables") or [])
        if isinstance(value, str) and IDENTIFIER_RE.fullmatch(value)
    ]

    warnings: list[dict[str, str]] = []
    block_reasons: list[str] = []
    base_entries: list[dict[str, Any]] = []
    origins: dict[str, str] = {}
    target_index: int | None = None

    if mode in {"from", "only"}:
        if target_entry is None:
            raise ValueError(f"目标测试项 {target_item_id or ''} 不在快照预览项里")
        pos = entries.index(target_entry)
        target_index = target_entry["index"]
        if mode == "only":
            base_entries = [target_entry]
            origins[target_entry["item_id"]] = "target"
        else:
            base_entries = [entry for entry in entries[pos:] if not entry["disabled"]]
            for entry in base_entries:
                origins[entry["item_id"]] = "target" if entry is target_entry else "range"
            if target_entry["disabled"] and target_entry["item_id"] not in origins:
                origins[target_entry["item_id"]] = "target"
                base_entries.insert(0, target_entry)
    else:
        base_entries = [entry for entry in entries if entry["item_id"] in selected_ids]
        for entry in base_entries:
            origins[entry["item_id"]] = "selected"
        if not base_entries:
            block_reasons.append("selected 模式未选择任何有效的快照测试项")

    resolved: dict[str, dict[str, Any]] = {entry["item_id"]: entry for entry in base_entries}
    initial_vars = set((script.get("variables") or {}).keys())
    external_refs = {
        entry["item_id"]: (entry["depends"] - BUILTIN_VARIABLES - initial_vars)
        for entry in entries
    }

    def producers_of(variable: str) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for entry in entries:
            if variable in _node_producers(entry["node"]):
                found.append(entry)
        return found

    producer_cache: dict[str, list[dict[str, Any]]] = {}

    def cached_producers(variable: str) -> list[dict[str, Any]]:
        if variable not in producer_cache:
            producer_cache[variable] = producers_of(variable)
        return producer_cache[variable]

    def nearest_producer(variable: str, entry: dict[str, Any]) -> dict[str, Any] | None:
        candidates = cached_producers(variable)
        before = [candidate for candidate in candidates if candidate["sequence"] < entry["sequence"]]
        if before:
            return before[-1]
        return candidates[0] if candidates else None

    if bool(request_data.get("include_prerequisites", False)):
        queue = list(base_entries)
        queued = {entry["item_id"] for entry in base_entries}
        while queue:
            entry = queue.pop(0)
            for variable in sorted(external_refs[entry["item_id"]]):
                if variable in initial_vars:
                    continue
                producer = nearest_producer(variable, entry)
                if producer is None or producer["item_id"] in resolved:
                    continue
                resolved[producer["item_id"]] = producer
                origins[producer["item_id"]] = "prerequisite"
                if producer["item_id"] not in queued:
                    queued.add(producer["item_id"])
                    queue.append(producer)

    ordered_entries = [entry for entry in entries if entry["item_id"] in resolved]
    prerequisite_entries = [entry for entry in ordered_entries if origins[entry["item_id"]] == "prerequisite"]

    missing_map: dict[str, dict[str, Any]] = {}
    for entry in ordered_entries:
        for variable in sorted(external_refs[entry["item_id"]]):
            if variable in initial_vars:
                continue
            producer = nearest_producer(variable, entry)
            if producer is not None and producer["item_id"] in resolved:
                continue
            candidates = cached_producers(variable)
            if variable not in missing_map:
                producer_item_id = producer["item_id"] if producer else (candidates[0]["item_id"] if candidates else "")
                producer_node_ids = list(dict.fromkeys(item["node_id"] for item in candidates))
                missing_map[variable] = {
                    "variable": variable,
                    "producer_item_id": producer_item_id,
                    "producer_item_ids": [item["item_id"] for item in candidates],
                    "producer_name": producer["name"] if producer else (candidates[0]["name"] if candidates else ""),
                    "producer_node_ids": producer_node_ids,
                    "message": (
                        f"变量 {variable} 由前序测试项产生，未纳入本次补测范围且未继承历史值"
                        if producer else f"未找到变量 {variable} 的前序生产者测试项"
                    ),
                }

    inherit_candidates: list[dict[str, Any]] = []
    inherited_context: dict[str, Any] = {}
    inherit_sources: dict[str, dict[str, Any]] = {}
    inherited_names: list[str] = []
    requested_set = set(inherit_requested)
    candidate_vars = list(dict.fromkeys([*missing_map.keys(), *inherit_requested]))
    for variable in candidate_vars:
        info = missing_map.get(variable)
        if info is not None:
            producer_item_ids = set(info["producer_item_ids"])
            producer_node_ids = set(info.pop("producer_node_ids", []))
        else:
            producer_item_ids = {entry["item_id"] for entry in cached_producers(variable)}
            producer_node_ids = {entry["node_id"] for entry in cached_producers(variable)}
        sources = _chain_context_sources(
            connection, root_id, variable, producer_item_ids, producer_node_ids,
        )
        if not sources:
            continue
        candidate = sources[0]
        if variable in missing_map or variable in requested_set:
            inherit_candidates.append(candidate)
        if variable in requested_set and variable not in BUILTIN_VARIABLES:
            inherited_context[variable] = candidate["value"]
            inherit_sources[variable] = {
                "source_run_id": candidate["source_run_id"],
                "source_item_id": candidate["source_item_id"],
                "source_time": candidate["source_time"],
            }
            inherited_names.append(variable)

    missing_variables = [
        {key: value for key, value in info.items() if key != "producer_node_ids"}
        for variable, info in missing_map.items()
        if variable not in inherited_context
    ]
    if missing_variables:
        block_reasons.append("存在未解决的前序变量依赖，请勾选前置补测或继承历史变量")

    chain = build_chain_info(connection, root_id, {entry["item_id"] for entry in ordered_entries})
    chain_item_map = {item["item_id"]: item for item in chain["items"]} if chain else {}
    for item in entries:
        existing = chain_item_map.get(item["item_id"])
        item_status = existing["status"] if existing else ("SKIP" if item["disabled"] else "PENDING")
        if item["item_id"] in resolved:
            item["effective_status"] = item_status
    scope_item_views = [
        _public_preview_item(entry, origins[entry["item_id"]], entry["effective_status"])
        for entry in ordered_entries
    ]

    non_disabled_ids = [entry["item_id"] for entry in entries if not entry["disabled"]]
    resolved_ids_set = set(resolved)
    passed_rerun_count = sum(
        chain_item_map.get(iid, {}).get("status") == "PASS" for iid in resolved_ids_set
    )
    out_of_scope_untested = sum(
        iid not in resolved_ids_set and (
            iid not in chain_item_map or chain_item_map[iid].get("untested", False)
        )
        for iid in non_disabled_ids
    )
    last_non_disabled = next((entry for entry in reversed(entries) if not entry["disabled"]), None)
    closing_missing = bool(last_non_disabled and last_non_disabled["item_id"] not in resolved_ids_set)
    if closing_missing:
        warnings.append({
            "code": "FINISH_ITEM_OUTSIDE_SCOPE",
            "message": f"收尾测试项「{last_non_disabled['name']}」不在本次补测范围内，请确认设备状态已收尾",
        })

    before_summary = {
        "pass": int(chain["passed"]) if chain else 0,
        "fail": int(chain["failed"]) if chain else 0,
        "untested": int(chain["untested"]) if chain else 0,
        "skipped": int(chain["skipped"]) if chain else 0,
    }
    simulated_status = {item["item_id"]: item["status"] for item in chain["items"]} if chain else {}
    for entry in ordered_entries:
        simulated_status[entry["item_id"]] = "PASS"
    after_pass = sum(simulated_status.get(iid) == "PASS" for iid in non_disabled_ids)
    after_untested = sum(simulated_status.get(iid) not in {"PASS", "FAIL", "SKIP"} for iid in non_disabled_ids)
    after_fail = sum(simulated_status.get(iid) == "FAIL" for iid in non_disabled_ids)
    after_if_pass = {
        "pass": after_pass,
        "fail": after_fail,
        "untested": after_untested,
        "skipped": before_summary["skipped"],
        "status": _status_from_counts(after_fail, after_untested, after_pass),
    }

    if hardware_checks is None:
        hardware_checks = hardware_precheck(connection, script, ordered_entries, resource_conflict)
    for check in hardware_checks:
        if check.get("blocking") and check.get("ok") is False:
            block_reasons.append(str(check.get("message") or "硬件只读预检未通过"))

    if root["debug"]:
        block_reasons.append("调试运行不能发起正式局部补测")
        code_closed = False
    else:
        code_closed = bool(
            _row_value(root, "chain_closed_at")
            or (chain and chain["effective_status"] == "PASS" and chain["partial_count"] > 0)
        )
        if code_closed:
            block_reasons.append("补测链已闭环，如需重测请走整机复测")
        elif root["status"] == "PASS" and (not chain or chain["partial_count"] == 0):
            block_reasons.append("根运行已测试合格且未形成补测链，请使用整机复测")

    resolved_item_ids = [entry["item_id"] for entry in ordered_entries]
    resolved_node_ids = list(dict.fromkeys(entry["node_id"] for entry in ordered_entries))
    return {
        "chain_root_run_id": root_id,
        "mode": mode,
        "target_item_id": target_entry["item_id"] if target_entry else (ordered_entries[0]["item_id"] if ordered_entries and mode == "selected" else None),
        "target_node_id": target_entry["node_id"] if target_entry else (ordered_entries[0]["node_id"] if ordered_entries and mode == "selected" else None),
        "target_name": target_entry["name"] if target_entry else (ordered_entries[0]["name"] if ordered_entries and mode == "selected" else ""),
        "target_index": target_index if target_index is not None else (ordered_entries[0]["index"] if ordered_entries and mode == "selected" else None),
        "items": scope_item_views,
        "resolved_item_ids": resolved_item_ids,
        "resolved_node_ids": resolved_node_ids,
        "prerequisite_item_ids": [entry["item_id"] for entry in prerequisite_entries],
        "prerequisite_names": [entry["name"] for entry in prerequisite_entries],
        "skipped_count": len([iid for iid in non_disabled_ids if iid not in resolved_ids_set]),
        "missing_variables": missing_variables,
        "inherit_candidates": inherit_candidates,
        "inherited_variables": inherited_names,
        "passed_rerun_count": passed_rerun_count,
        "out_of_scope_untested_count": out_of_scope_untested,
        "closing_item_missing": closing_missing,
        "warnings": warnings,
        "hardware_checks": hardware_checks,
        "before_summary": before_summary,
        "after_if_pass": after_if_pass,
        "can_start": not block_reasons and bool(resolved_item_ids),
        "block_reasons": block_reasons,
        "_inherited_context": inherited_context,
        "_inherit_sources": inherit_sources,
    }


def _node_producers(node: dict[str, Any]) -> set[str]:
    producers: set[str] = set()
    for key in ("actions", "cleanup_actions"):
        for action in node.get(key) or []:
            if isinstance(action, dict):
                _action_producers(action, producers)
    return producers


def _scope_comm_names(entries: list[dict[str, Any]]) -> list[str]:
    names: list[str] = []

    def add(value: Any) -> None:
        if isinstance(value, str) and value.strip() and value not in names:
            names.append(value.strip())

    def visit_actions(actions: Any) -> None:
        for action in actions or []:
            if not isinstance(action, dict):
                continue
            add(action.get("comm"))
            visit_actions(action.get("actions"))

    for entry in entries:
        node = entry["node"]
        add(node.get("comm") or node.get("protocol") or "simulator")
        visit_actions(node.get("actions"))
        visit_actions(node.get("cleanup_actions"))
    return names


def _has_atc_action(entries: list[dict[str, Any]]) -> bool:
    text = json_dumps([
        {
            "actions": entry["node"].get("actions"),
            "cleanup_actions": entry["node"].get("cleanup_actions"),
        }
        for entry in entries
    ])
    return "operating_mode" in text or '"atc' in text.lower() or "换刀" in text


def hardware_precheck(
    connection: Any,
    script: dict[str, Any],
    entries: list[dict[str, Any]],
    resource_conflict: str = "",
) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    if resource_conflict:
        checks.append({
            "code": "RESOURCE_CONFLICT",
            "ok": False,
            "blocking": True,
            "message": f"设备或通讯资源被占用：{resource_conflict}",
        })
    comm_names = _scope_comm_names(entries)
    carvera_checked: set[str] = set()
    simulator_reported = False
    other_reported = False
    atc_scope = _has_atc_action(entries)

    for comm_name in comm_names:
        row = connection.execute(
            "SELECT name, protocol, config_json, label FROM protocol_configs WHERE name = ?",
            (comm_name,),
        ).fetchone()
        protocol_type = str((row["protocol"] if row and row["protocol"] else comm_name) or "").lower()
        try:
            config = json.loads(row["config_json"]) if row and row["config_json"] else {}
        except (TypeError, ValueError):
            config = {}
        if protocol_type == "simulator":
            if not simulator_reported:
                checks.append({
                    "code": "SIMULATOR",
                    "ok": True,
                    "blocking": False,
                    "message": "仿真协议：跳过实机状态查询",
                })
                simulator_reported = True
            continue
        if protocol_type != "carvera":
            if not other_reported:
                checks.append({
                    "code": "OTHER_PROTOCOL_INFO",
                    "ok": True,
                    "blocking": False,
                    "message": "非 Carvera 通讯协议：未主动发送设备查询，请操作员现场确认",
                })
                other_reported = True
            continue
        config_key = json.dumps(config, sort_keys=True, default=str)
        if config_key in carvera_checked:
            continue
        carvera_checked.add(config_key)
        proto = None
        try:
            proto = create_protocol("carvera", config)
            proto.connect()
            status = proto.execute("status", {"timeout_ms": 1500})
            if not isinstance(status, dict):
                checks.append({
                    "code": "CARVERA_STATUS_UNKNOWN",
                    "ok": None,
                    "blocking": False,
                    "message": f"通讯项「{comm_name}」返回了非标准状态结构，请人工确认设备状态",
                })
            else:
                state = str(status.get("state") or "").strip()
                halt_reason = status.get("halt_reason")
                halted = state.upper() in {"ALARM", "HALT"} or (halt_reason not in (None, "", 0, "0", False))
                if halted:
                    checks.append({
                        "code": "CARVERA_ALARM",
                        "ok": False,
                        "blocking": True,
                        "message": f"Carvera 设备处于 {state or '异常'} 状态（halt_reason={halt_reason}），禁止自动解锁或回零，请人工处理",
                    })
                else:
                    checks.append({
                        "code": "CARVERA_STATUS_OK",
                        "ok": True,
                        "blocking": False,
                        "message": f"Carvera 通讯项「{comm_name}」只读状态正常（{state or 'Idle'}）",
                    })
            if atc_scope:
                try:
                    mode_value = proto.execute(
                        "config_get", {"key": "atc.operating_mode", "timeout_ms": 1500},
                    )
                    if str(mode_value).strip() not in {"", "0", "0.0", "None"}:
                        checks.append({
                            "code": "ATC_MODE_NONZERO",
                            "ok": False,
                            "blocking": False,
                            "message": f"atc.operating_mode 当前值为 {mode_value}，请人工确认刀架模式与补测范围匹配",
                        })
                except Exception:
                    pass
        except Exception as exc:
            checks.append({
                "code": "CARVERA_COMM_FAILED",
                "ok": False,
                "blocking": True,
                "message": f"Carvera 通讯项「{comm_name}」只读状态查询失败：{exc}，请检查设备通讯（系统不会自动回零/解锁）",
            })
        finally:
            if proto is not None:
                try:
                    proto.close()
                except Exception:
                    pass
    return checks


def merge_chain_into_run_items(
    connection: Any,
    run_id: str,
    chain: dict[str, Any],
    script: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """闭环时把沿用结果写入本次 test_items，返回（完整报告项、本次原始执行项）。"""
    original_rows = connection.execute(
        "SELECT * FROM test_items WHERE run_id = ? AND COALESCE(carried_forward, 0) = 0 ORDER BY sequence, id",
        (run_id,),
    ).fetchall()
    original_report_items = [
        row for row in original_rows if is_real_result_row(row)
    ]
    preview_order = {
        item["item_id"]: index
        for index, item in enumerate(flatten_preview_items(script))
    }
    chain_items = {
        item["item_id"]: item
        for item in chain["items"]
        if item["status"] in {"PASS", "FAIL"} and not item["untested"]
    }
    existing = {
        row["item_id"]: row
        for row in connection.execute("SELECT * FROM test_items WHERE run_id = ?", (run_id,)).fetchall()
    }
    now = utc_now()
    for iid, item in chain_items.items():
        current = existing.get(iid)
        if current is not None and is_real_result_row(current):
            connection.execute(
                "UPDATE test_items SET sequence = ?, carried_forward = 0 WHERE id = ?",
                (preview_order.get(iid, 100000 + int(item["sequence"])), current["id"]),
            )
            continue
        status = item["status"]
        params = (
            status,
            item.get("expected"),
            item.get("actual"),
            "沿用前序结果（补测链合并）",
            int(item.get("attempts") or 0),
            json_dumps(item.get("assertions") or []),
            now,
            item.get("duration_ms") or 0,
            json_dumps(item.get("prints") or []),
            preview_order.get(iid, 100000 + int(item["sequence"])),
            item.get("node_id") or iid,
            item.get("path") or iid,
            item.get("iteration"),
            item.get("name") or iid,
        )
        if current is not None:
            connection.execute(
                "UPDATE test_items SET status = ?, expected = ?, actual = ?, message = ?, attempts = ?, "
                "details_json = ?, finished_at = ?, duration_ms = ?, prints_json = ?, sequence = ?, "
                "node_id = ?, path = ?, iteration = ?, item_name = ?, skipped = 0, carried_forward = 1 "
                "WHERE id = ?",
                (*params, current["id"]),
            )
        else:
            connection.execute(
                "INSERT INTO test_items(status, expected, actual, message, attempts, details_json, finished_at, "
                "duration_ms, prints_json, sequence, node_id, path, iteration, item_name, skipped, carried_forward, "
                "context_json, run_id, item_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 1, '{}', ?, ?)",
                (*params, run_id, iid),
            )
    extra_ids = [iid for iid in existing if iid not in chain_items]
    for extra_id in extra_ids:
        connection.execute("DELETE FROM test_items WHERE run_id = ? AND item_id = ?", (run_id, extra_id))
    rows = connection.execute(
        "SELECT * FROM test_items WHERE run_id = ? ORDER BY sequence, id", (run_id,),
    ).fetchall()
    report_items = []
    for row in rows:
        if row["item_id"] not in chain_items and not int(row["carried_forward"] or 0):
            continue
        report_items.append({
            "item_id": row["item_id"],
            "node_id": row["node_id"] or row["item_id"],
            "path": row["path"] or row["item_id"],
            "iteration": row["iteration"],
            "name": row["item_name"],
            "sequence": row["sequence"],
            "status": "SKIP" if row["skipped"] else row["status"],
            "skipped": bool(row["skipped"]),
            "expected": row["expected"],
            "actual": row["actual"],
            "message": row["message"],
            "attempts": row["attempts"],
            "assertions": _safe_json_loads(row["details_json"], []),
            "prints": _safe_json_loads(row["prints_json"], []),
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
            "duration_ms": row["duration_ms"],
        })
    return report_items, [
        {
            "item_id": row["item_id"],
            "node_id": row["node_id"] or row["item_id"],
            "name": row["item_name"],
            "status": row["status"],
            "actual": row["actual"],
            "expected": row["expected"],
            "message": row["message"],
            "attempts": row["attempts"],
            "duration_ms": row["duration_ms"],
        }
        for row in original_report_items
    ]
