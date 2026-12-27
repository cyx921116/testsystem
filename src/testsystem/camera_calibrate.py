"""摄像头算法 profile 标定与样本回放工具（用标准机好图生成模板/阈值，用好/坏样本验证误判与漏判率）。

命令行用法（源码环境 ``uv run python -m testsystem.camera_calibrate …``；打包版可用内部 Python 或调 HTTP 接口）::

    # 按区域规格 JSON 从标准机基准图生成 profile（写到 <data_dir>/camera_profiles/，现场优先于包内默认）
    python -m testsystem.camera_calibrate build --name my_chart_profile --image good_6.jpg --spec regions.json

    # 有显示器时交互鼠标框选生成（cv2.selectROI）
    python -m testsystem.camera_calibrate build --name my_chart_profile --image good_6.jpg --interactive

    # 用一批好图与坏图回放验证当前 profile 的通过率/拦截率与各指标分布
    python -m testsystem.camera_calibrate evaluate --profile my_chart_profile --good good_dir --bad bad_dir

区域规格 ``regions.json`` 是检查项列表，每项在 profile 字段基础上补充 ``box: [x, y, w, h]``（像素）：
- ``template_match`` 会从基准图裁出模板 PNG 存到 ``<out_dir>/<profile名>/<check名>.png``，自动生成 ``search`` 搜索窗与 ``ref_center``；
- 未显式写 ``conditions`` 时按基准图实测指标乘安全系数自动生成（如 ``ratio`` 默认清晰度 0.6、条纹对比 0.65）；
- 其它项支持 ``anchor`` + ``offset: [dx左, dy上, w, h]``（相对锚点定位中心的左上角偏移）实现位置跟随。
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from pathlib import Path
from typing import Any

import cv2

from .camera_inspect import (
    CameraProfileError,
    inspect_image,
    list_available_profiles,
    load_profile,
    user_profiles_dir,
    validate_profile,
)


def _collect_images(paths: list[str]) -> list[Path]:
    exts = {".jpg", ".jpeg", ".png"}
    result: list[Path] = []
    for raw in paths:
        p = Path(raw)
        if p.is_dir():
            result.extend(sorted(x for x in p.rglob("*") if x.is_file() and x.suffix.lower() in exts))
        elif p.is_file():
            result.append(p)
    return result


def _measure_golden_item(bgr: Any, box: list[int], params: dict[str, Any]) -> dict[str, Any]:
    raw = cv2.imencode(".png", bgr)[1].tobytes()
    clean_params = {k: v for k, v in params.items() if k != "_type"}
    profile = {
        "name": "_cal_measure",
        "checks": [{
            "name": "m", "type": params["_type"], "roi": box, "params": clean_params,
            "conditions": [{"metric": "value", "operator": "lte", "expected": 1e18}],
        }],
    }
    result = inspect_image(raw, profile)
    return result["checks"]["m"]["metrics"]


def build_profile_from_regions(
    name: str,
    golden_image: str | Path,
    specs: list[dict[str, Any]],
    *,
    out_dir: str | Path | None = None,
    description: str = "",
) -> Path:
    """按基准图与区域规格生成现场 profile JSON 与模板 PNG，返回写出的 JSON 路径。"""
    image_path = Path(golden_image)
    if not image_path.is_file():
        raise CameraProfileError(f"基准图片不存在：{image_path}")
    bgr = cv2.imread(str(image_path), cv2.IMREAD_COLOR)
    if bgr is None:
        raise CameraProfileError(f"基准图片解码失败：{image_path}")
    img_w, img_h = int(bgr.shape[1]), int(bgr.shape[0])
    out_root = Path(out_dir) if out_dir else user_profiles_dir()
    tpl_dir = out_root / name
    tpl_dir.mkdir(parents=True, exist_ok=True)
    out_root.mkdir(parents=True, exist_ok=True)

    checks: list[dict[str, Any]] = []
    known_names: set[str] = set()
    anchor_centers: dict[str, tuple[float, float]] = {}
    for index, spec in enumerate(specs):
        if not isinstance(spec, dict):
            raise CameraProfileError(f"第 {index + 1} 个区域规格必须是对象")
        spec = dict(spec)
        check_name = str(spec.get("name") or f"check_{index + 1}")
        ctype = str(spec.get("type") or ("template_match" if spec.get("box") and not spec.get("anchor") else "sharpness"))
        anchor = spec.get("anchor")
        offset = spec.get("offset")
        raw_box = spec.get("box")
        box = raw_box or offset
        params = dict(spec.get("params") or {})
        label = str(spec.get("label") or check_name)
        item: dict[str, Any] = {
            "name": check_name, "label": label, "type": ctype,
        }
        if check_name in known_names:
            raise CameraProfileError(f"区域规格中 name 重复：{check_name}")
        known_names.add(check_name)

        if anchor:
            if not offset and not raw_box:
                raise CameraProfileError(f"带锚点的区域 {check_name} 需要 offset: [dx, dy, w, h]")
            roi_box = [float(v) for v in (offset or raw_box)]
            item["roi"] = {"anchor": str(anchor), "offset": roi_box}
            if spec.get("unit"):
                item["roi"]["unit"] = spec["unit"]
        elif box is not None:
            if len(box) != 4:
                raise CameraProfileError(f"{check_name}.box 必须是 [x, y, w, h]")
            item["roi"] = [int(round(float(v))) for v in box]

        explicit_conditions = spec.get("conditions")
        ratio = float(spec.get("ratio", 0.6))
        if ctype == "template_match":
            if anchor:
                raise CameraProfileError(f"template_match {check_name} 不能挂在其它锚点上（它是定位源）")
            if box is None:
                raise CameraProfileError(f"template_match {check_name} 需要 box 指定模板裁剪区域")
            tx, ty, tw, th = [int(round(float(v))) for v in box]
            tx = max(0, min(img_w - 4, tx))
            ty = max(0, min(img_h - 4, ty))
            tw = max(4, min(img_w - tx, tw))
            th = max(4, min(img_h - ty, th))
            patch = bgr[ty:ty + th, tx:tx + tw]
            tpl_name = f"{name}/{check_name}.png"
            cv2.imwrite(str(tpl_dir / f"{check_name}.png"), patch)
            pad = float(spec.get("search_pad", 40))
            rel_box = [tx - pad, ty - pad, tw + 2 * pad, th + 2 * pad] if spec.get("unit") != "ratio" else [0, 0, 1, 1]
            # search 直接用像素框（与 ratio unit 隔离，避免把像素 box 再乘宽高）
            search_px = [max(0, int(round(rel_box[0]))), max(0, int(round(rel_box[1]))),
                         min(img_w - max(0, int(round(rel_box[0]))), int(round(rel_box[2]))),
                         min(img_h - max(0, int(round(rel_box[1]))), int(round(rel_box[3])))]
            params["template"] = tpl_name
            params["search"] = search_px
            params["search_unit"] = "pixel"
            params["ref_center"] = [tx + tw / 2.0, ty + th / 2.0]
            anchor_centers[check_name] = (tx + tw / 2.0, ty + th / 2.0)
            item.pop("roi", None)
            item["conditions"] = explicit_conditions or [{"metric": "score", "operator": "gte", "expected": float(spec.get("min_score", 0.7))}]
            if spec.get("margin_min") is not None:
                item["conditions"].append({"metric": "margin_min", "operator": "gte", "expected": float(spec["margin_min"])})
        elif "roi" in item and item["roi"] is not None and box is not None:
            # 测量基准图对应 ROI 实测指标用于自动定初始阈值（锚点项先按基准锚点中心换算回像素框）
            if anchor:
                if anchor not in anchor_centers:
                    raise CameraProfileError(f"{check_name} 的锚点 {anchor} 必须是排在它前面的 template_match 项")
                ax, ay = anchor_centers[anchor]
                ox, oy, ow, oh = [float(v) for v in box]
                measure_box = [int(round(ax + ox)), int(round(ay + oy)), int(round(ow)), int(round(oh))]
            else:
                measure_box = [int(round(float(v))) for v in box]
            rx, ry, rw, rh = measure_box
            measure_params = {**params, "_type": ctype}
            try:
                golden_m = _measure_golden_item(bgr, [rx, ry, rw, rh], measure_params)
            except Exception as exc:  # noqa: BLE001
                raise CameraProfileError(f"基准图测量 {check_name} 指标失败：{exc}") from exc
            if explicit_conditions is not None:
                item["conditions"] = explicit_conditions
            elif ctype == "sharpness":
                method = str(params.get("method") or "laplacian")
                key = "tenengrad" if method == "tenengrad" else "laplacian"
                gval = float(golden_m.get(key) or golden_m.get("value") or 0)
                item["conditions"] = [{"metric": "value", "operator": "gte", "expected": round(gval * ratio, 1)}]
            elif ctype == "tilt_angle":
                g_angle = golden_m.get("angle")
                params["reference_angle"] = round(float(g_angle), 2) if g_angle is not None else 0.0
                item["conditions"] = [{"metric": "angle_diff", "operator": "lt", "expected": float(spec.get("max_diff", 30))}]
            elif ctype == "bar_contrast":
                g_delta = float(golden_m.get("delta") or 0)
                item["conditions"] = [{"metric": "delta", "operator": "gte", "expected": round(max(10.0, g_delta * ratio), 1)}]
            elif ctype == "stripe_banding":
                g_peak = float(golden_m.get("peak_ratio") or 0)
                item["conditions"] = [{"metric": "peak_ratio", "operator": "lte", "expected": round(max(15.0, g_peak * ratio * 5), 1)}]
            elif ctype == "exposure":
                gm = float(golden_m.get("mean") or 0)
                item["conditions"] = [{"metric": "mean", "operator": "between", "expected": [max(5, round(gm * 0.5, 1)), min(250, round(gm * 1.5, 1))]}]
            elif ctype == "color_cast":
                rg, bg = float(golden_m.get("red_green") or 1), float(golden_m.get("blue_green") or 1)
                item["conditions"] = [
                    {"metric": "red_green", "operator": "between", "expected": [round(rg * 0.8, 3), round(rg * 1.25, 3)]},
                    {"metric": "blue_green", "operator": "between", "expected": [round(bg * 0.8, 3), round(bg * 1.25, 3)]},
                ]
            else:
                raise CameraProfileError(f"{ctype} 未配置显式 conditions（请在该项显式给 conditions）")
        elif explicit_conditions is not None:
            item["conditions"] = explicit_conditions
        elif ctype in {"sharpness", "tilt_angle", "bar_contrast", "stripe_banding", "exposure", "color_cast"}:
            # 无 ROI 整图测量
            measure_params = {**params, "_type": ctype}
            golden_m = _measure_golden_item(bgr, [0, 0, img_w, img_h], measure_params)
            if ctype == "sharpness":
                gval = float(golden_m.get("value") or 0)
                item["conditions"] = [{"metric": "value", "operator": "gte", "expected": round(gval * ratio, 1)}]
            elif ctype == "tilt_angle":
                params["reference_angle"] = round(float(golden_m.get("angle") or 0), 2)
                item["conditions"] = [{"metric": "angle_diff", "operator": "lt", "expected": float(spec.get("max_diff", 30))}]
            elif ctype == "bar_contrast":
                item["conditions"] = [{"metric": "delta", "operator": "gte", "expected": round(max(10.0, float(golden_m.get("delta") or 0) * ratio), 1)}]
            elif ctype == "stripe_banding":
                item["conditions"] = [{"metric": "peak_ratio", "operator": "lte", "expected": round(max(15.0, float(golden_m.get("peak_ratio") or 0) * 3), 1)}]
            elif ctype == "exposure":
                gm = float(golden_m.get("mean") or 0)
                item["conditions"] = [{"metric": "mean", "operator": "between", "expected": [max(5, round(gm * 0.5, 1)), min(250, round(gm * 1.5, 1))]}]
            else:
                raise CameraProfileError(f"{ctype} 请显式配置 conditions")
        else:
            raise CameraProfileError(f"检查项 {check_name} 缺少 box/roi 或 conditions")

        if params:
            item["params"] = params
        checks.append(item)

    profile = {
        "name": name, "version": 1, "unit": "pixel",
        "label": description or name, "description": description or "标定工具生成",
        "checks": checks,
    }
    validate_profile(profile)
    out_path = out_root / f"{name}.json"
    out_path.write_text(json.dumps(profile, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out_path


def interactive_prompts(kind: str) -> list[dict[str, Any]]:
    """6 项常用检查项的交互框选顺序模板。"""
    presets = {
        "cam1": [
            {"name": "sharpness_center", "label": "中心清晰区域", "type": "sharpness"},
            {"name": "exposure_main", "label": "整体曝光区域", "type": "exposure", "conditions": [{"metric": "mean", "operator": "between", "expected": [30, 225]}, {"metric": "p95", "operator": "gte", "expected": 50}]},
        ],
        "cam2": [
            {"name": "stripe_band", "label": "条纹观察区", "type": "stripe_banding", "params": {"orientation": "horizontal"}},
        ],
        "cam3": [
            {"name": "rack_feature", "label": "刀架定位特征框", "type": "template_match", "min_score": 0.65},
            {"name": "table_feature", "label": "台面定位特征框", "type": "template_match", "min_score": 0.65},
        ],
        "cam4": [
            {"name": "rack_feature", "label": "刀架定位特征框", "type": "template_match", "min_score": 0.65},
            {"name": "rack_tilt", "label": "刀架倾角边缘框（框内应只有刀架边）", "type": "tilt_angle", "max_diff": 30, "params": {"min_line_len": 30}},
        ],
        "cam5": [
            {"name": "scale_anchor", "label": "标尺图形定位模板框", "type": "template_match", "min_score": 0.65},
            {"name": "scale_sharp", "label": "标尺刻度清晰度框（offset 已相对锚点中心算好）", "type": "sharpness", "_anchor_prev": True, "ratio": 0.6},
        ],
        "cam6": [
            {"name": "cross_center", "label": "中间十字模板框", "type": "template_match", "min_score": 0.65},
            {"name": "cross_bottom_1", "label": "下方第1个十字模板框", "type": "template_match", "min_score": 0.65},
            {"name": "cross_bottom_2", "label": "下方第2个十字模板框", "type": "template_match", "min_score": 0.65},
            {"name": "cross_bottom_3", "label": "下方第3个十字模板框", "type": "template_match", "min_score": 0.65},
            {"name": "stripe_14", "label": "14号黑白条纹框", "type": "bar_contrast", "orientation": "vertical", "ratio": 0.65},
        ],
    }
    return presets.get(kind, presets["cam6"])


def run_interactive_build(name: str, golden_image: str | Path, kind: str, out_dir: str | Path | None = None) -> Path:
    bgr = cv2.imread(str(golden_image), cv2.IMREAD_COLOR)
    if bgr is None:
        raise CameraProfileError(f"读不到基准图片：{golden_image}")
    prompts = interactive_prompts(kind)
    specs: list[dict[str, Any]] = []
    last_anchor = ""
    last_anchor_box: list[int] | None = None
    try:
        win = "Select ROI -> ENTER/SPACE confirm"
        cv2.namedWindow(win, cv2.WINDOW_NORMAL)
        for p in prompts:
            print(f"请在弹窗中用鼠标框选：{p['label']}（回车确认，c 取消）", flush=True)
            x, y, w, h = cv2.selectROI(win, bgr, fromCenter=False, showCrosshair=True)
            cv2.destroyWindow(win)
            if w <= 0 or h <= 0:
                raise CameraProfileError(f"框选被取消（区域宽高为 0）：{p['label']}")
            spec: dict[str, Any] = {"name": p["name"], "label": p["label"], "type": p["type"], "box": [int(x), int(y), int(w), int(h)]}
            for extra_key in ("params", "conditions", "min_score", "ratio", "max_diff"):
                if extra_key in p:
                    spec[extra_key] = p[extra_key]
            if p.get("orientation"):
                spec.setdefault("params", {})["orientation"] = p["orientation"]
            if p.get("_anchor_prev") and last_anchor_box is not None:
                ax = last_anchor_box[0] + last_anchor_box[2] / 2.0
                ay = last_anchor_box[1] + last_anchor_box[3] / 2.0
                spec.pop("box")
                spec["anchor"] = last_anchor
                spec["offset"] = [x - ax, y - ay, int(w), int(h)]
            if p["type"] == "template_match":
                last_anchor = p["name"]
                last_anchor_box = [int(x), int(y), int(w), int(h)]
            specs.append(spec)
        cv2.destroyAllWindows()
    except cv2.error as exc:
        cv2.destroyAllWindows()
        raise CameraProfileError(f"当前环境不支持 OpenCV 弹窗框选（无显示桌面？）：{exc}；请改用 --spec 区域 JSON 非交互方式") from exc
    return build_profile_from_regions(name, golden_image, specs, out_dir=out_dir, description=f"现场标定 profile {name}")


def evaluate_samples(profile: str | dict[str, Any], good_paths: list[str], bad_paths: list[str]) -> dict[str, Any]:
    prof_dict, source_dir, _ = load_profile(profile)
    good_files = _collect_images(good_paths)
    bad_files = _collect_images(bad_paths)
    if not good_files:
        raise CameraProfileError("evaluate 未找到任何好图（--good 目录或文件为空）")

    def run_one(p: Path) -> dict[str, Any]:
        try:
            r = inspect_image(p, prof_dict, base_dir=source_dir)
            return {"path": str(p), "pass": r["pass"], "summary": r["summary"], "checks": r["checks"]}
        except Exception as exc:  # noqa: BLE001 - 单张解码失败按未通过计入并展示原因
            return {"path": str(p), "pass": False, "summary": f"分析失败：{exc}", "checks": {}}

    good_rows = [run_one(p) for p in good_files]
    bad_rows = [run_one(p) for p in bad_files]

    check_names: list[str] = []
    for row in good_rows:
        for key in row["checks"]:
            if key not in check_names:
                check_names.append(key)

    check_dist: list[dict[str, Any]] = []
    for name in check_names:
        gv = [row["checks"][name]["value"] for row in good_rows if row["checks"].get(name, {}).get("value") is not None]
        bv = [row["checks"][name]["value"] for row in bad_rows if row["checks"].get(name, {}).get("value") is not None]
        entry: dict[str, Any] = {"name": name}
        if gv:
            entry["good_min"] = round(min(gv), 4)
            entry["good_median"] = round(statistics.median(gv), 4)
            entry["good_max"] = round(max(gv), 4)
        if bv:
            entry["bad_min"] = round(min(bv), 4)
            entry["bad_median"] = round(statistics.median(bv), 4)
            entry["bad_max"] = round(max(bv), 4)
        check_dist.append(entry)

    good_pass = sum(1 for r in good_rows if r["pass"])
    bad_total = len(bad_rows)
    bad_caught = sum(1 for r in bad_rows if not r["pass"])
    return {
        "profile": profile if isinstance(profile, str) else profile.get("name"),
        "good_total": len(good_rows), "good_pass": good_pass,
        "good_false_fail": len(good_rows) - good_pass,
        "good_pass_rate": round(good_pass / len(good_rows), 4) if good_rows else None,
        "bad_total": bad_total, "bad_caught": bad_caught,
        "bad_missed": bad_total - bad_caught,
        "bad_catch_rate": round(bad_caught / bad_total, 4) if bad_total else None,
        "check_value_ranges": check_dist,
        "failures": [
            {"path": r["path"], "kind": "好图误判" if row_is_good else "坏图未拦截", "summary": r["summary"]}
            for row_is_good, rows in ((True, good_rows), (False, bad_rows)) for r in rows
            if (row_is_good and not r["pass"]) or (not row_is_good and r["pass"])
        ],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="camera_calibrate", description="摄像头图像算法 profile 标定与样本回放工具")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_build = sub.add_parser("build", help="从标准机基准图生成 profile JSON 与模板")
    p_build.add_argument("--name", required=True, help="profile 名称（字母数字下划线连字符）")
    p_build.add_argument("--image", required=True, help="标准机基准图路径（注意机位、灯光、图卡摆放与该项一致）")
    p_build.add_argument("--spec", help="区域规格 JSON 文件路径（与 --interactive 二选一）")
    p_build.add_argument("--interactive", action="store_true", help="鼠标弹窗框选区域")
    p_build.add_argument("--kind", default="cam6", help="交互框选预设顺序：cam1~cam6（默认 cam6）")
    p_build.add_argument("--out-dir", default="", help="输出目录（默认 <data_dir>/camera_profiles）")

    p_eval = sub.add_parser("evaluate", help="用好图与坏图目录/文件回放验证阈值")
    p_eval.add_argument("--profile", required=True, help="profile 名称（或 JSON 文件路径）")
    p_eval.add_argument("--good", nargs="+", required=True, help="已知好图目录或文件列表")
    p_eval.add_argument("--bad", nargs="*", default=[], help="已知坏图目录或文件列表")

    p_list = sub.add_parser("list", help="列出当前可用的全部 profile")

    args = parser.parse_args(argv)
    try:
        if args.cmd == "build":
            out_dir = args.out_dir or None
            if args.interactive:
                path = run_interactive_build(args.name, args.image, args.kind, out_dir)
            else:
                if not args.spec:
                    raise CameraProfileError("build 需要 --spec <区域 JSON> 或 --interactive")
                specs = json.loads(Path(args.spec).read_text(encoding="utf-8"))
                path = build_profile_from_regions(args.name, args.image, specs, out_dir=out_dir)
            print(f"已生成 profile：{path}")
            print("放在 <data_dir>/camera_profiles/ 下后自动优先于包内同名默认 profile 生效（无需改流程）。")
            return 0
        if args.cmd == "evaluate":
            prof: str | dict[str, Any] = args.profile
            p = Path(args.profile)
            if p.is_file():
                prof = json.loads(p.read_text(encoding="utf-8"))
            report = evaluate_samples(prof, args.good, args.bad)
            print(json.dumps(report, ensure_ascii=False, indent=2))
            return 0
        if args.cmd == "list":
            print(json.dumps(list_available_profiles(), ensure_ascii=False, indent=2))
            return 0
    except CameraProfileError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
