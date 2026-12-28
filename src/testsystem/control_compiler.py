"""v2 控制流流程编译器：校验含条件/循环/并行/子流程的测试流程定义。

节点类型（``NODE_TYPES``）：
- test      测试项（协议 + 动作序列，与 v1 步骤同构）
- condition 条件分支（condition 为断言，then/else 为子节点序列）
- parallel  并行分支（2~8 个分支，max_workers 控制并发度）
- loop      循环（count 固定次数 / while 条件循环，均有 max_iterations 保险丝）
- subflow   子流程引用（inputs 传参，定义在脚本级 subflows 字典中）

编译期保证：节点 ID 全局唯一、嵌套 ≤6 层、节点总数 ≤500、子流程引用存在且无循环调用、
整个流程至少含一个 test 节点。动作与断言字段复用 v1 编译器的校验规则。
"""
from __future__ import annotations

from copy import deepcopy
from typing import Any

from .compiler import (
    ID_PATTERN,
    STATION_CODE_PATTERN,
    SUPPORTED_PROTOCOLS,
    FirmwareResolver,
    ScriptValidationError,
    _normalize_disabled,
    _normalize_max_retests,
    _integer,
    _number,
    _validate_action,
    _validate_comm,
    _validate_cleanup_actions,
    _validate_charts,
    _validate_diagnostic_params,
    _validate_finish_actions,
)


NODE_TYPES = {"test", "condition", "parallel", "loop", "subflow"}
ROOT_FLOW = "__main__"  # 子流程调用图中主流程的占位名


def _register_id(node: dict[str, Any], path: str, errors: list[str], ids: set[str]) -> None:
    """登记节点 ID（全局唯一，含分支与嵌套节点），并校验名称与失败策略、补默认值。"""
    node_id = node.get("id")
    if not isinstance(node_id, str) or not ID_PATTERN.fullmatch(node_id):
        errors.append(f"{path}.id 需以字母开头，仅含字母、数字、下划线或连字符")
    elif node_id in ids:
        errors.append(f"{path}.id 重复：{node_id}")
    else:
        ids.add(node_id)
    if not str(node.get("name", "")).strip():
        errors.append(f"{path}.name 不能为空")
    if node.get("on_fail", "stop") not in {"stop", "continue"}:
        errors.append(f"{path}.on_fail 仅支持 stop 或 continue")
    node.setdefault("on_fail", "stop")


def _condition(value: Any, path: str, errors: list[str]) -> None:
    """校验条件表达式：条件本质是一个 assert 动作（actual/operator/expected）。"""
    if not isinstance(value, dict):
        errors.append(f"{path} 必须是断言对象")
        return
    # 用户在 condition 里写的 type 不能覆盖断言类型：写了 "type": "sleep" 之类的值
    # 会按错误的动作校验通过、运行期在 condition["operator"] 上 KeyError
    condition = {"type": "assert", **{key: item for key, item in value.items() if key != "type"}}
    _validate_action(condition, path, errors)


def _sequence(
    steps: Any,
    path: str,
    errors: list[str],
    ids: set[str],
    depth: int,
    counter: list[int],
    comm_items: dict[str, str] | None = None,
    comm_configs: dict[str, dict[str, Any]] | None = None,
    firmware_resolver: FirmwareResolver | None = None,
) -> None:
    """递归校验一段节点序列（主流程、分支、循环体、子流程体共用）。

    depth 限制嵌套层级（≤6），counter 统计节点总数（≤500），防止失控的深层嵌套拖垮执行器。
    comm_items 为现有通讯项（名字 → 协议类型），用于校验测试节点引用的通讯项；
    comm_configs 为通讯项配置（名字 → 配置字典），用于校验“读取设备信号”勾选的信号存在；
    firmware_resolver 用于确认烧录动作引用的固件存在（不传时查本机固件仓）。
    """
    if not isinstance(steps, list):
        errors.append(f"{path} 必须是节点数组")
        return
    if depth > 6:
        errors.append(f"{path} 嵌套层级超过 6 层")
        return
    for index, node in enumerate(steps):
        node_path = f"{path}[{index}]"
        counter[0] += 1
        if counter[0] > 500:
            errors.append("控制流节点总数不能超过 500")
            return
        if not isinstance(node, dict):
            errors.append(f"{node_path} 必须是对象")
            continue
        _register_id(node, node_path, errors, ids)
        node_type = node.get("type", "test")
        if node_type not in NODE_TYPES:
            errors.append(f"{node_path}.type 不支持：{node_type!r}")
            continue
        node["type"] = node_type
        if node_type == "test":
            if node.get("protocol") not in SUPPORTED_PROTOCOLS:
                errors.append(f"{node_path}.protocol 不受支持")
            _validate_comm(node, node_path, errors, comm_items)
            # 测试项时限上限 1 小时（烧录等长动作需要超过 5 分钟）
            _number(node.get("timeout_ms", 5000), f"{node_path}.timeout_ms", errors, 1, 3_600_000)
            _integer(node.get("retries", 0), f"{node_path}.retries", errors, 0, 10)
            _normalize_disabled(node, node_path, errors)
            value = node.get("retry_ask")
            if value is None or value is False:
                node.pop("retry_ask", None)
            elif value is True:
                node["retry_ask"] = True
            else:
                errors.append(f"{node_path}.retry_ask 必须是布尔值（true 表示失败后询问操作员是否重测）")
            _validate_diagnostic_params(node, node_path, errors)
            _validate_charts(node, node_path, errors)
            actions = node.get("actions")
            if not isinstance(actions, list) or not actions:
                errors.append(f"{node_path}.actions 至少需要一个动作")
                actions = actions if isinstance(actions, list) else []
            if len(actions) > 50:
                errors.append(f"{node_path} 最多 50 个动作")
            for action_index, action in enumerate(actions):
                _validate_action(
                    action, f"{node_path}.actions[{action_index}]", errors,
                    node.get("protocol"), node.get("comm"), comm_configs, firmware_resolver,
                )
            _validate_cleanup_actions(node, node_path, errors, comm_configs, firmware_resolver)
            node.setdefault("timeout_ms", 5000)
            node.setdefault("retries", 0)
            if node.get("comm") == "":
                node.pop("comm", None)  # 空字符串表示用该协议的内置通讯项
        elif node_type == "condition":
            _condition(node.get("condition"), f"{node_path}.condition", errors)
            then_steps = node.get("then", [])
            else_steps = node.get("else", [])
            if not then_steps and not else_steps:
                errors.append(f"{node_path} 的 then 和 else 不能同时为空")
            _sequence(then_steps, f"{node_path}.then", errors, ids, depth + 1, counter, comm_items, comm_configs, firmware_resolver)
            _sequence(else_steps, f"{node_path}.else", errors, ids, depth + 1, counter, comm_items, comm_configs, firmware_resolver)
            node.setdefault("then", [])
            node.setdefault("else", [])
        elif node_type == "parallel":
            branches = node.get("branches")
            if not isinstance(branches, list) or not 2 <= len(branches) <= 8:
                errors.append(f"{node_path}.branches 必须包含 2~8 个分支")
                branches = branches if isinstance(branches, list) else []
            for branch_index, branch in enumerate(branches):
                branch_path = f"{node_path}.branches[{branch_index}]"
                if not isinstance(branch, dict):
                    errors.append(f"{branch_path} 必须是对象")
                    continue
                _register_id(branch, branch_path, errors, ids)
                _sequence(branch.get("steps"), f"{branch_path}.steps", errors, ids, depth + 1, counter, comm_items, comm_configs, firmware_resolver)
            _integer(node.get("max_workers", len(branches)), f"{node_path}.max_workers", errors, 1, 8)
            node.setdefault("max_workers", len(branches))
        elif node_type == "loop":
            mode = node.get("mode", "count")
            if mode not in {"count", "while"}:
                errors.append(f"{node_path}.mode 仅支持 count 或 while")
            if mode == "count":
                _integer(node.get("count", 1), f"{node_path}.count", errors, 1, 100)
            else:
                _condition(node.get("condition"), f"{node_path}.condition", errors)
            # max_iterations 是 while 循环的保险丝：条件恒真时也能终止
            _integer(node.get("max_iterations", 20), f"{node_path}.max_iterations", errors, 1, 100)
            if not isinstance(node.get("break_on_fail", True), bool):
                errors.append(f"{node_path}.break_on_fail 必须是布尔值")
            _sequence(node.get("steps"), f"{node_path}.steps", errors, ids, depth + 1, counter, comm_items, comm_configs, firmware_resolver)
            node.setdefault("mode", mode)  # 执行器直接读 node["mode"]，缺省值在编译期补齐
            node.setdefault("count", 1)
            node.setdefault("max_iterations", 20)
            node.setdefault("break_on_fail", True)
        elif node_type == "subflow":
            if not isinstance(node.get("subflow"), str) or not ID_PATTERN.fullmatch(node["subflow"]):
                errors.append(f"{node_path}.subflow 必须引用合法子流程 ID")
            if not isinstance(node.get("inputs", {}), dict):
                errors.append(f"{node_path}.inputs 必须是对象")
            node.setdefault("inputs", {})


def _subflow_graph(steps: Any, subflows: dict[str, Any]) -> dict[str, set[str]]:
    """构建子流程调用图：{调用方: {被调用的子流程名}}，主流程记为 ROOT_FLOW。"""
    graph: dict[str, set[str]] = {ROOT_FLOW: set()}

    def visit(nodes: Any, owner: str) -> None:
        """递归遍历节点树，把 subflow 调用记录到 owner 名下。"""
        if not isinstance(nodes, list):
            return
        for node in nodes:
            if not isinstance(node, dict):
                continue
            node_type = node.get("type", "test")
            if node_type == "subflow" and isinstance(node.get("subflow"), str):
                graph[owner].add(node["subflow"])
            elif node_type == "condition":
                visit(node.get("then", []), owner)
                visit(node.get("else", []), owner)
            elif node_type == "parallel":
                for branch in node.get("branches", []):
                    if isinstance(branch, dict):
                        visit(branch.get("steps", []), owner)
            elif node_type == "loop":
                visit(node.get("steps", []), owner)

    visit(steps, ROOT_FLOW)
    for name, definition in subflows.items():
        graph[name] = set()
        if isinstance(definition, dict):
            visit(definition.get("steps", []), name)
    return graph


def _check_subflow_calls(
    steps: Any, subflows: dict[str, Any], errors: list[str]
) -> None:
    """基于调用图检查：引用的子流程必须存在；检测循环调用与超过 6 层的调用链。

    层级按“从每个入口出发的最长调用链”计算（缓存递归），不依赖深度优先的首次访问路径——
    子流程定义的先后顺序不能影响检查结果，否则深链被浅层的 visited 标记挡住，超限流程
    保存成功、运行到第 7 层才失败，白耗一次复测。
    """
    graph = _subflow_graph(steps, subflows)
    for name, targets in graph.items():
        for target in targets:
            if target not in subflows:
                owner = "主流程" if name == ROOT_FLOW else f"子流程 {name}"
                errors.append(f"{owner}引用了不存在的 {target}")
    visiting: set[str] = set()

    def detect_cycle(name: str, trail: list[str]) -> None:
        """深度优先检测循环调用；有环时层级没有意义，报完环就不再算深度。"""
        if name in visiting:
            errors.append(f"子流程存在循环调用：{' -> '.join([*trail, name])}")
            return
        visiting.add(name)
        for target in graph.get(name, set()):
            if target in subflows:
                detect_cycle(target, [*trail, name])
        visiting.remove(name)

    for name in subflows:
        detect_cycle(name, [])
    if errors:
        return

    depth_cache: dict[str, int] = {}

    def depth(name: str) -> int:
        """从 name 出发的最长子流程调用链长度（叶子为 1）。"""
        if name not in depth_cache:
            depth_cache[name] = 1  # 先占位再递归：图已确认无环，这里只是防御
            deepest = max((depth(target) for target in graph.get(name, set()) if target in subflows), default=0)
            depth_cache[name] = 1 + deepest
        return depth_cache[name]

    def longest_chain(name: str) -> list[str]:
        """沿最深的孩子走，还原 depth(name) 对应的那条调用链（报错里能看到完整路径）。"""
        chain = [name]
        current = name
        while True:
            targets = [target for target in graph.get(current, set()) if target in subflows]
            if not targets:
                return chain
            current = max(targets, key=depth)
            chain.append(current)

    reported: set[str] = set()  # 已出现在某条报错链里的子流程：它的子链不再重复报
    for name in sorted(subflows, key=depth, reverse=True):
        if name in reported or depth(name) <= 6:
            continue
        chain = longest_chain(name)
        errors.append(f"子流程调用层级超过 6 层：{' -> '.join(chain)}")
        reported.update(chain)


def _contains_test(steps: Any) -> bool:
    """递归判断节点序列中是否包含 test 节点（纯控制节点组成的流程没有可执行测试项）。"""
    if not isinstance(steps, list):
        return False
    for node in steps:
        if not isinstance(node, dict):
            continue
        node_type = node.get("type", "test")
        if node_type == "test":
            return True
        if node_type == "condition" and (_contains_test(node.get("then")) or _contains_test(node.get("else"))):
            return True
        if node_type == "parallel" and any(
            isinstance(branch, dict) and _contains_test(branch.get("steps"))
            for branch in node.get("branches", [])
        ):
            return True
        if node_type == "loop" and _contains_test(node.get("steps")):
            return True
    return False


def compile_control_script(
    source: dict[str, Any],
    comm_items: dict[str, str] | None = None,
    comm_configs: dict[str, dict[str, Any]] | None = None,
    firmware_resolver: FirmwareResolver | None = None,
) -> dict[str, Any]:
    """编译 v2 控制流流程：校验元信息、递归校验节点、检查子流程调用、确认含测试节点。

    comm_items 为现有通讯项（名字 → 协议类型），传入时校验测试节点引用的通讯项存在；
    comm_configs 为通讯项配置（名字 → 配置字典），传入时校验“读取设备信号”勾选的信号存在；
    firmware_resolver 用于确认烧录动作引用的固件存在（不传时查本机固件仓）。
    """
    script = deepcopy(source)
    errors: list[str] = []
    if not str(script.get("name", "")).strip():
        errors.append("脚本名称不能为空")
    if not str(script.get("product_model", "")).strip():
        errors.append("产品型号不能为空")
    station_code = str(script.get("station_code", "")).strip()
    if station_code and not STATION_CODE_PATTERN.fullmatch(station_code):
        errors.append("station_code 仅允许字母、数字、点、下划线、连字符，且以字母或数字开头")
    _normalize_max_retests(script, errors)
    _validate_finish_actions(script, errors, comm_items, comm_configs, firmware_resolver)
    if not isinstance(script.get("variables", {}), dict):
        errors.append("variables 必须是对象")
    steps = script.get("steps")
    if not isinstance(steps, list) or not steps:
        errors.append("主流程至少需要一个节点")
    subflows = script.get("subflows", {})
    if not isinstance(subflows, dict):
        errors.append("subflows 必须是对象")
        subflows = {}
    ids: set[str] = set()
    counter = [0]
    _sequence(steps, "steps", errors, ids, 0, counter, comm_items, comm_configs, firmware_resolver)
    for name, definition in subflows.items():
        if not ID_PATTERN.fullmatch(name):
            errors.append(f"子流程 ID 不合法：{name}")
        if not isinstance(definition, dict):
            errors.append(f"subflows.{name} 必须是对象")
            continue
        if not str(definition.get("name", "")).strip():
            errors.append(f"subflows.{name}.name 不能为空")
        _sequence(definition.get("steps"), f"subflows.{name}.steps", errors, ids, 0, counter, comm_items, comm_configs, firmware_resolver)
    _check_subflow_calls(steps, subflows, errors)
    has_test = _contains_test(steps) or any(
        isinstance(definition, dict) and _contains_test(definition.get("steps"))
        for definition in subflows.values()
    )
    if not has_test:
        errors.append("主流程及子流程中至少需要一个 test 测试节点")
    if errors:
        raise ScriptValidationError(errors)
    script["schema_version"] = 2
    script["name"] = str(script["name"]).strip()
    script["product_model"] = str(script["product_model"]).strip()
    script["station_code"] = station_code
    script.setdefault("variables", {})
    script.setdefault("subflows", {})
    return script
