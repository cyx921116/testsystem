# -*- coding: utf-8 -*-
"""生成 QTC X / Y / Z 轴丝杆导程补偿「原表公式版」流程 JSON（只写导出 JSON，不改数据库）。

与 A1S 原表公式版（build_a1s_leadscrew_excel_formula_flows.py）口径一致：
- 新脉冲 = round(b_ppm - (L/T - 1)/(1/b_ppm), 1)，只写 1 位小数；
- L 取两轮 |err| 最大点的实测行程 gp，T 为该点目标理论行程 pos（排除 pos=0，并列取先出现者），b_ppm 实时读 SD（缺省回退 640）；
- X/Y 按两轮最大误差 me_max < 0.03 / 0.02 跳过脉冲写参与本次重启，Z 始终写参重启；
- 校准后 ISO 一趟只记录数据与表格，不做误差 ≤0.02 合格判断；
- 导出到 dist/最新流程脚本_20261231_按内容命名，文件名与内部 name 一致。

QTC 刀架屏蔽与免写差异（用户确认）：
- QTC 的 X、Y、Z 三个轴全部不写 atc.operating_mode 等刀架/ATC 屏蔽参数；
- X/Y 顶层节点为 pre1、pre2、免写条件分支（me_max >= 阈值才写参重启）、verify；
  Z 顶层节点为 pre1、pre2、直接写参重启节点、verify；
  全程唯一的脉冲 config_set 只出现在写参分支/写参节点中（本轴 *_steps_per_mm）。
"""
from __future__ import annotations

import argparse
import importlib.util
import json
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent


def _load_sibling(mod_name: str, filename: str):
    path = Path(__file__).resolve().with_name(filename)
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


ef = _load_sibling("a1s_excel_formula_for_qtc", "build_a1s_leadscrew_excel_formula_flows.py")
v2 = ef.v2

DEFAULT_OUT_DIR = ef.DEFAULT_OUT_DIR


def script_name_for(axis: str, alarm_guard: bool = False) -> str:
    suffix = "（原表公式1位小数·只记录不判合格·报警自恢复版）" if alarm_guard else "（原表公式1位小数·只记录不判合格·普通版）"
    return f"Makera A1S QTC机型{axis}轴丝杆误差补偿{suffix}"


def build_flow(
    axis: str, alarm_guard: bool = False, product_model: str = "05-MA_A1S", station_code: str = "",
) -> dict[str, Any]:
    if axis not in ("X", "Y", "Z"):
        raise ValueError(axis)
    pre1 = v2.build_pre1_step(axis, alarm_guard)
    pre2 = ef.build_pre2_step(axis, alarm_guard)
    stage = ef.build_ppm_stage_nodes(axis)
    verify = ef.build_verify_step(axis, alarm_guard, atc_restore=False)
    steps = [pre1, pre2, *stage, verify]
    flow = {
        "schema_version": 2, "name": script_name_for(axis, alarm_guard),
        "product_model": product_model, "station_code": station_code,
        "variables": {}, "subflows": {}, "max_retests": 10, "steps": steps,
    }
    ef._self_check(flow, axis)
    dumped = json.dumps(flow, ensure_ascii=False)
    assert "operating_mode" not in dumped and "_atc_" not in dumped
    return flow


def compile_for_db(db_path: str | Path, flow: dict[str, Any]) -> dict[str, Any]:
    return ef.compile_for_db(db_path, flow)


def export_all(out_dir: Path = DEFAULT_OUT_DIR) -> list[dict[str, Any]]:
    from testsystem.compiler import lint_script

    db_path = ROOT / "src" / "data" / "testsystem.db"
    out_dir.mkdir(parents=True, exist_ok=True)
    summary: list[dict[str, Any]] = []
    for axis in ("X", "Y", "Z"):
        for alarm_guard in (False, True):
            flow = build_flow(axis, alarm_guard=alarm_guard)
            compiled = compile_for_db(db_path, flow)
            warnings = lint_script(compiled)
            assert not warnings, warnings
            out_path = out_dir / f"{compiled['name']}.json"
            out_path.write_text(json.dumps(compiled, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            summary.append({
                "axis": axis, "alarm_guard": alarm_guard, "json_out": str(out_path),
                "steps": [s["id"] for s in compiled["steps"]],
                "top_actions": [len(s.get("actions") or []) for s in compiled["steps"]],
                "lint_warnings": warnings,
            })
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="生成 QTC 原表公式版 X/Y/Z 丝杆补偿 6 份 JSON（默认输出到按内容命名整理目录）")
    parser.add_argument("--out-dir", default=str(DEFAULT_OUT_DIR))
    args = parser.parse_args()
    print(json.dumps(export_all(Path(args.out_dir).resolve()), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
