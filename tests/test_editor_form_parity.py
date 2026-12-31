"""前端编辑器参数表单 / Excel 封装 与后端驱动、真机流程的交叉一致性守卫（防漏项第三次复发）。

检查项全部纯 Python 完成（不依赖 Node）：
1. 后端 CarveraProtocol._execute + FIXED_COMMANDS 支持的全部操作名，必须在前端 carveraOperations 下拉标签里；
2. carveraParamSpecs 里的每个参数规格键都在 carveraOperations 中（无孤儿规格）；
3. ActionFields.vue 必须保留 extraCarveraParamKeys 未列参数兜底渲染（任何 params 键都不会被表单藏起来）；
4. 真机库流程里用到的所有动作类型：编辑器有对应表单代码、Excel 详细格式导出映射覆盖；含 probe_alloc 与 detail 的流程往返不丢字段。
"""
from __future__ import annotations

import ast
import json
import re
import sqlite3
from pathlib import Path

import pytest

from testsystem.compiler import compile_script
from testsystem.flow_table import _ACTION_EXPORT_CORE_KEYS, export_workbook, import_table

ROOT = Path(__file__).resolve().parents[1]
CONSTANTS_TS = ROOT / "src" / "testsystem" / "frontend" / "src" / "lib" / "constants.ts"
ACTION_FIELDS_VUE = ROOT / "src" / "testsystem" / "frontend" / "src" / "flow" / "ActionFields.vue"


def _extract_balanced(txt: str, anchor: str, open_ch: str = "{", close_ch: str = "}") -> str:
    i = txt.index(anchor)
    b = txt.index(open_ch, i)
    depth = 0
    for j in range(b, len(txt)):
        if txt[j] == open_ch:
            depth += 1
        elif txt[j] == close_ch:
            depth -= 1
            if depth == 0:
                return txt[b + 1:j]
    raise AssertionError(f"未闭合块：{anchor}")


def load_frontend_maps() -> tuple[set[str], dict[str, set[str]]]:
    txt = CONSTANTS_TS.read_text(encoding="utf-8")
    ops_body = _extract_balanced(txt, "export const carveraOperations")
    fe_ops = {a or b for a, b in re.findall(r'^\s{2}(?:([A-Za-z_]\w*)|"([^"]+)")\s*:', ops_body, flags=re.M)}
    # 光栅尺中文操作（挂在 Modbus 协议下）也属于 execute 操作下拉表
    sad_body = _extract_balanced(txt, "export const sad350Operations")
    fe_ops |= set(re.findall(r'^\s{2}"([^"]+)"\s*:', sad_body, flags=re.M))

    arrays: dict[str, str] = {}
    for m in re.finditer(r'(?:const|export const)\s+(\w+)\s*:[^=\n]*=\s*\[', txt):
        bs = txt.index("[", m.end() - 1)
        depth = 0
        for j in range(bs, len(txt)):
            if txt[j] == "[":
                depth += 1
            elif txt[j] == "]":
                depth -= 1
                if depth == 0:
                    arrays[m.group(1)] = txt[bs + 1:j]
                    break

    def keys_of_body(body: str) -> set[str]:
        out: set[str] = set()
        for sm in re.finditer(r'\.\.\.(\w+)', body):
            nm = sm.group(1)
            if nm in arrays:
                out |= keys_of_body(arrays[nm])
        out |= set(re.findall(r'key:\s*"([^"]+)"', body))
        return out

    specs_body = _extract_balanced(txt, "export const carveraParamSpecs")
    specs: dict[str, set[str]] = {}
    i, n = 0, len(specs_body)
    while i < n:
        m = re.match(r'\s*(?:([A-Za-z_]\w*)|"([^"]+)")\s*:\s*\[', specs_body[i:])
        if not m:
            i += 1
            continue
        key = m.group(1) or m.group(2)
        bs = i + m.end() - 1
        depth, j = 0, bs
        while j < n:
            if specs_body[j] == "[":
                depth += 1
            elif specs_body[j] == "]":
                depth -= 1
                if depth == 0:
                    break
            j += 1
        specs[key] = keys_of_body(specs_body[bs + 1:j])
        i = j + 1
    return fe_ops, specs


def backend_execute_operations() -> set[str]:
    src = (ROOT / "src" / "testsystem" / "protocols.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "CarveraProtocol")
    ops: set[str] = set()
    for node in cls.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "FIXED_COMMANDS" for t in node.targets):
            if isinstance(node.value, ast.Dict):
                ops |= {k.value for k in node.value.keys if isinstance(k, ast.Constant) and isinstance(k.value, str)}
    exec_fn = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == "_execute")
    for n in ast.walk(exec_fn):
        if isinstance(n, ast.Compare) and isinstance(n.left, ast.Name) and n.left.id == "operation":
            for cmp in n.comparators:
                if isinstance(cmp, ast.Constant) and isinstance(cmp.value, str):
                    ops.add(cmp.value)
                elif isinstance(cmp, (ast.Set, ast.Tuple, ast.List)):
                    ops |= {e.value for e in cmp.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)}
    return ops


def _walk_dicts(obj):
    if isinstance(obj, dict):
        yield obj
        for v in obj.values():
            yield from _walk_dicts(v)
    elif isinstance(obj, list):
        for v in obj:
            yield from _walk_dicts(v)


def _db_definitions() -> list[dict]:
    defs = []
    for rel in ("src/data/testsystem.db", "data/testsystem.db"):
        p = ROOT / rel
        if not p.exists():
            continue
        conn = sqlite3.connect(str(p))
        try:
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "scripts" not in tables:
                continue
            for (raw,) in conn.execute("SELECT definition_json FROM scripts"):
                try:
                    defs.append(json.loads(raw))
                except (TypeError, ValueError):
                    continue
        finally:
            conn.close()
    return defs


def test_backend_ops_all_in_frontend_dropdown_and_specs_valid() -> None:
    fe_ops, specs = load_frontend_maps()
    backend_ops = backend_execute_operations()
    missing = sorted(backend_ops - fe_ops)
    assert not missing, f"后端支持但前端操作下拉表 carveraOperations 缺标签的操作：{missing}"
    orphan_specs = sorted(set(specs) - fe_ops)
    assert not orphan_specs, f"carveraParamSpecs 有不在下拉表里的孤立规格：{orphan_specs}"

    af = ACTION_FIELDS_VUE.read_text(encoding="utf-8")
    assert "const extraCarveraParamKeys = computed" in af, "缺少未列规格参数兜底计算属性 extraCarveraParamKeys"
    assert 'v-for="key in extraCarveraParamKeys"' in af, "模板未渲染 extraCarveraParamKeys，参数可能被表单隐藏"


def test_key_ops_param_specs_complete() -> None:
    _, specs = load_frontend_maps()
    expected = {
        "set_machine_name": {"sn", "write", "separator", "prefix", "timeout_ms"},
        "probe_charge_test": {"sample_ms", "attempts", "timeout_ms"},
        "firmware_upgrade": {"firmware", "target_version", "package_path", "timeout_ms"},
        "signal_check": {"path", "baseline", "active_value", "poll_ms", "hold_ms", "check_halt", "expect_halt_reason"},
        "monitor_motion": {"duration_ms", "require_running", "poll_ms", "sample_every_ms", "stop_at_end", "exit_check_led"},
        "ble_scan": {"device_name", "timeout_ms", "poll_ms"},
        "softap_refresh": {"timeout_ms", "settle_ms"},
        "move_machine": {"axis", "position", "feed", "tolerance", "poll_ms", "timeout_ms"},
        "vcal_wait": {"timeout_ms", "poll_ms"},
        "write_local_file": {"path", "content"},
        "probe_address": {"address", "verify_receiver"},
        "switch_transport": {"transport", "match_name", "host", "tcp_port", "timeout_ms"},
        "host_wifi_connect": {"ssid", "password", "timeout_ms", "ip_prefix"},
    }
    for op, keys in expected.items():
        missing = sorted(keys - specs.get(op, set()))
        assert not missing, f"操作 {op} 的参数规格缺键：{missing}"


def test_db_flows_ops_labels_and_action_types_covered() -> None:
    fe_ops, specs = load_frontend_maps()
    del specs  # 参数键另有 extraCarveraParamKeys 兜底渲染保证不隐藏
    af = ACTION_FIELDS_VUE.read_text(encoding="utf-8")
    assert 'v-for="key in extraCarveraParamKeys"' in af

    used_ops: set[str] = set()
    action_types: set[str] = set()
    for d in _db_definitions():
        for node in _walk_dicts(d):
            t = node.get("type")
            if isinstance(t, str) and t in ("execute", "confirm", "input", "print", "extract", "assert", "sleep",
                                             "calc", "set", "send", "receive", "request", "ble_provision",
                                             "probe_alloc", "camera_view", "flash", "read_signals"):
                action_types.add(t)
                if t == "execute" and node.get("operation"):
                    used_ops.add(str(node["operation"]))

    assert sorted(used_ops - fe_ops) == [], f"数据库流程使用的 execute 操作未注册到前端下拉表：{sorted(used_ops - fe_ops)}"
    for at in sorted(action_types):
        assert f"'{at}'" in af, f"动作类型 {at} 在编辑器表单 ActionFields.vue 中没有任何表单分支"
        assert at in _ACTION_EXPORT_CORE_KEYS, f"动作类型 {at} 未在 Excel 详细导出 _ACTION_EXPORT_CORE_KEYS 注册"


def test_flow_table_roundtrip_probe_alloc_detail_and_new_ops() -> None:
    raw = {
        "schema_version": 1, "name": "封装往返守卫", "product_model": "MAKERA_A1S", "station_code": "001",
        "variables": {"wp_code": ""},
        "steps": [{
            "id": "s1", "name": "综合", "protocol": "carvera", "comm": "carvera", "timeout_ms": 120000,
            "actions": [
                {"type": "probe_alloc", "source": "${sn}", "variable": "wp_code", "save_as": "wp_alloc", "mode": "batch_serial_drop_zero"},
                {"type": "execute", "operation": "set_machine_name", "params": {"sn": "${sn}", "write": False, "timeout_ms": 15000}, "save_as": "mn"},
                {"type": "execute", "operation": "signal_check", "params": {"path": "probe.probe", "baseline": 0, "active_value": 1, "poll_ms": 50}, "save_as": "sig"},
                {"type": "execute", "operation": "probe_charge_test", "params": {"sample_ms": 300, "attempts": 4}, "save_as": "chg"},
                {"type": "confirm", "message": "一句话提示", "detail": "默认折叠的原解释"},
                {"type": "input", "variable": "wp_sn", "input_mode": "text", "label": "无线探针编号", "message": "输入编号", "detail": "编号说明"},
            ],
        }],
    }
    compiled = compile_script(raw, comm_items={"carvera": "carvera"}, firmware_resolver=lambda name: None)
    data = export_workbook(compiled)
    back = import_table(data, comm_items={"carvera": "carvera"})
    assert back["valid"] is True and back["errors"] == [], back.get("errors")
    assert back["definition"] == compiled


MODEL_TS = ROOT / "src" / "testsystem" / "frontend" / "src" / "flow" / "model.ts"


def test_modbus_and_jlink_operation_maps_and_param_keys_match_backend() -> None:
    af = ACTION_FIELDS_VUE.read_text(encoding="utf-8")
    modbus_keys = set(re.findall(r"^\s{2}(\w+):", _extract_balanced(af, "const modbusOperations"), flags=re.M))
    jlink_keys = set(re.findall(r"^\s{2}(\w+):", _extract_balanced(af, "const jlinkOperations"), flags=re.M))
    assert modbus_keys == {
        "read_holding_registers", "read_input_registers", "read_coils", "read_discrete_inputs",
        "write_register", "write_coil",
    }
    assert jlink_keys == {"read_memory", "write_memory", "read_register", "write_register", "reset", "halt", "go"}
    # 参数键名与 protocols.py 的 Modbus / J-Link execute 读取键一致
    for key in ("address", "count", "value"):
        assert f"updateParam('{key}'" in af
    for key in ("address", "size", "data", "register", "value"):
        assert f"updateParam('{key}'" in af


def test_flow_editor_materializes_visible_defaults_and_jlink_default_op() -> None:
    model_ts = MODEL_TS.read_text(encoding="utf-8")
    assert "export function defaultExecuteParams(" in model_ts
    create_fn = model_ts[model_ts.index("export function createAction"):model_ts.index("const defaults")]
    jlink_branch = create_fn[create_fn.index('protocol === "jlink"') : create_fn.index('protocol === "carvera"')]
    assert '"read_memory"' in jlink_branch
    assert "read_holding_registers" not in jlink_branch

    af = ACTION_FIELDS_VUE.read_text(encoding="utf-8")
    change_fn = af[af.index("function onOperationChange"):af.index("function inputValue")]
    assert "defaultExecuteParams(nextOp, effectiveProtocol.value)" in change_fn
    assert "params: {}" not in change_fn
    assert "...defaultExecuteParams(operation.value, effectiveProtocol.value)" in af


def test_carvera_manual_required_validation_and_negative_jog_defaults() -> None:
    const_ts = CONSTANTS_TS.read_text(encoding="utf-8")
    assert "required?: boolean;" in const_ts and "requiredWhen?: string;" in const_ts
    manual_vue = (ROOT / "src" / "testsystem" / "frontend" / "src" / "pages" / "ManualPage.vue").read_text(encoding="utf-8")
    assert 'jog: { axis: "X", distance: -1 }' in manual_vue
    assert 'move: { axis: "X", distance: -10, feed: 1000 }' in manual_vue
    assert "missingRequiredLabels(op, finalParams)" in manual_vue
    # 隐藏条件参数不应被 collectParams 带入请求
    collect_fn = manual_vue[manual_vue.index("function collectParams"):manual_vue.index("function missingRequiredLabels")]
    assert "if (!specVisible(op, spec)) return;" in collect_fn


FLOW_DIR = ROOT / "src" / "testsystem" / "frontend" / "src"


def test_hub_shared_editor_components_adapt_to_console_routes_and_shapes() -> None:
    comm_picker = (FLOW_DIR / "flow" / "CommItemPicker.vue").read_text(encoding="utf-8")
    assert "shown.summary?.connection" in comm_picker and "shown.summary.connection" not in comm_picker
    assert 'router.push({ path: "/comm-items" })' in comm_picker and 'path: "/protocols"' in comm_picker
    assert "hubMode.enabled" in comm_picker

    action_fields = (FLOW_DIR / "flow" / "ActionFields.vue").read_text(encoding="utf-8")
    assert "firmware.filter((entry) => entry.active)" in action_fields
    assert "spec.localPicker && !hubMode.enabled" in action_fields

    comm_signals = (FLOW_DIR / "stores" / "commSignals.ts").read_text(encoding="utf-8")
    fetch_fn = comm_signals[comm_signals.index("export async function loadCommSignals"):]
    assert fetch_fn.index("if (hubMode.enabled)") < fetch_fn.index("api<SignalResponse>")
    signal_selector = (FLOW_DIR / "flow" / "SignalSelector.vue").read_text(encoding="utf-8")
    assert 'v-if="hubMode.enabled"' in signal_selector and "hubMode.enabled || !name.value" in signal_selector

    scripts_vue = (FLOW_DIR / "pages" / "ScriptsPage.vue").read_text(encoding="utf-8")
    assert "if (!hubMode.enabled && !(await validateScript(false, JSON.parse(submitted))))" in scripts_vue
    import_modal = (FLOW_DIR / "components" / "ScriptImportModal.vue").read_text(encoding="utf-8")
    assert "hubMode.enabled || script.enabled" in import_modal and "待发布" in import_modal


def test_firmware_generic_filter_keeps_only_unspecified_rows() -> None:
    for rel in ("pages/FirmwarePage.vue", "hub/pages/FirmwarePage.vue"):
        src = (FLOW_DIR / rel).read_text(encoding="utf-8")
        assert "? Boolean(model) :" in src and "? Boolean(component) :" in src
        assert "? model :" not in src and "? component :" not in src
