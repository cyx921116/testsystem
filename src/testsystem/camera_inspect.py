"""摄像头图像算法判据引擎（OpenCV + numpy）：按可配置的 profile 跑一组指标检查并给出建议判定。

定位：算法给出「建议正常 / 建议异常」与逐项依据，供员工在实时画面弹窗参考，或供流程按需取值断言。
- profile 可以是内置/现场 profile 名称（JSON 文件），也可以直接是流程里内联的 dict。
- 现场覆盖优先级：``<data_dir>/camera_profiles/<name>.json`` > 包内 ``camera_profiles/<name>.json``。
  标定工具或现场调阈值只需把新 JSON 放进数据目录 ``camera_profiles/``，不用改流程、不用重发版。
- 判据 ``conditions`` 与算法测量分离：每条 ``{"metric", "operator", "expected"}`` 引用算法输出的指标键。
"""
from __future__ import annotations

import base64
import copy
import hashlib
import io
import json
import logging
import math
import re
import sys
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageDraw

from .camera_cv import (
    CHECK_ALGORITHMS,
    CameraCvError,
    SkipCheck,
    decode_image,
    encode_jpeg,
    resolve_box,
)
from .config import data_dir

logger = logging.getLogger("testsystem")

PROFILE_NAME_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,80}")

#: A1S 初测 6 个摄像头测试项 ID → 默认建议 profile 名（流程动作结构不变，只在抓图动作上挂 inspect）
CAMERA_STEP_INSPECT_PROFILES: dict[str, str] = {
    "mk4_camera": "a1s_cam_1_clear",
    "mk4_camera_stripe": "a1s_cam_2_stripe",
    "mk4_camera_table_rack": "a1s_cam_3_table_rack",
    "mk4_camera_rack_angle": "a1s_cam_4_rack_angle",
    "mk4_camera_scale": "a1s_cam_5_scale",
    "mk4_camera_download": "a1s_cam_6_chart",
}
CHECK_NAME_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
VALID_OPERATORS = frozenset({"equals", "not_equals", "gt", "gte", "lt", "lte", "between", "truthy"})

OPERATOR_TEXT = {
    "equals": "==", "not_equals": "!=", "gt": ">", "gte": "≥", "lt": "<", "lte": "≤",
    "between": "区间", "truthy": "为真",
}

METRIC_LABELS: dict[str, str] = {
    "value": "实测值", "laplacian": "拉普拉斯清晰度", "tenengrad": "梯度清晰度", "contrast": "对比度",
    "mean": "平均亮度", "p5": "P5亮度", "p50": "P50亮度", "p95": "P95亮度",
    "dark_ratio": "暗像素占比", "white_ratio": "过曝像素占比", "saturation": "饱和度",
    "red_green": "R/G", "blue_green": "B/G", "high_sat_ratio": "高饱和块占比",
    "peak_ratio": "条纹峰值比", "amplitude": "条纹幅度", "wavelength_px": "主条纹周期px",
    "score": "匹配置信度", "dx": "X偏移px", "dy": "Y偏移px", "margin_min": "最小边缘余量px",
    "angle": "主导角度", "angle_diff": "倾角偏差", "line_count": "检出线段数",
    "delta": "黑白灰阶差", "autocorr_peak": "条纹周期自相关", "period_px": "条纹周期px",
    "max_interval_ms": "最大帧间隔ms", "fps": "帧率fps", "interval_std_ms": "帧间隔波动ms",
}


class CameraProfileError(ValueError):
    """profile 不存在、格式非法或引用的模板缺失。"""


def _builtin_dir() -> Path:
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        bundled = Path(meipass) / "testsystem" / "camera_profiles"
        if bundled.is_dir():
            return bundled
    return Path(__file__).resolve().parent / "camera_profiles"


def user_profiles_dir() -> Path:
    return data_dir() / "camera_profiles"


def list_builtin_profiles() -> list[str]:
    folder = _builtin_dir()
    if not folder.is_dir():
        return []
    return sorted(p.stem for p in folder.glob("*.json"))


def list_available_profiles() -> list[dict[str, str]]:
    names = set(list_builtin_profiles())
    udir = user_profiles_dir()
    if udir.is_dir():
        names |= {p.stem for p in udir.glob("*.json") if PROFILE_NAME_PATTERN.fullmatch(p.stem)}
    result = []
    for name in sorted(names):
        try:
            prof, _, source_path = load_profile(name)
            origin = "现场覆盖" if source_path and source_path.parent == udir else "内置默认"
            result.append({"name": name, "label": str(prof.get("description") or prof.get("label") or name), "origin": origin})
        except CameraProfileError:
            continue
    return result


def validate_profile(profile: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(profile, dict):
        raise CameraProfileError("profile 必须是 JSON 对象")
    checks = profile.get("checks")
    if not isinstance(checks, list) or not checks:
        raise CameraProfileError("profile.checks 必须是非空检查项数组")
    seen: set[str] = set()
    for index, check in enumerate(checks):
        if not isinstance(check, dict):
            raise CameraProfileError(f"profile.checks[{index}] 必须是对象")
        name = str(check.get("name") or "")
        if not CHECK_NAME_PATTERN.fullmatch(name):
            raise CameraProfileError(f"检查项 name 不合法（须字母/下划线开头的蛇形标识）：{name!r}")
        if name in seen:
            raise CameraProfileError(f"检查项 name 重复：{name}")
        seen.add(name)
        ctype = str(check.get("type") or "")
        if ctype not in CHECK_ALGORITHMS:
            raise CameraProfileError(f"检查项 {name} 的算法类型不支持：{ctype!r}（支持 {sorted(CHECK_ALGORITHMS)}）")
        conditions = check.get("conditions")
        if conditions is not None:
            if not isinstance(conditions, list) or not conditions:
                raise CameraProfileError(f"检查项 {name}.conditions 必须是非空数组")
            for cond in conditions:
                if not isinstance(cond, dict) or not cond.get("metric") or cond.get("operator") not in VALID_OPERATORS:
                    raise CameraProfileError(f"检查项 {name} 存在非法判据条件（需 metric 与合法 operator）：{cond!r}")
                if "expected" not in cond and cond.get("operator") != "truthy":
                    raise CameraProfileError(f"检查项 {name} 判据缺 expected：{cond!r}")
    return profile


def load_profile(spec: str | dict[str, Any], *, base_dir: str | Path | None = None) -> tuple[dict[str, Any], Path, Path | None]:
    """返回（深拷贝后的 profile, 模板解析基准目录, 实际 JSON 路径或 None）。"""
    if isinstance(spec, dict):
        profile = copy.deepcopy(spec)
        folder = Path(base_dir) if base_dir else user_profiles_dir()
        validate_profile(profile)
        return profile, folder, None
    if isinstance(spec, str) and spec.strip().lower().endswith(".json") and Path(spec.strip()).is_file():
        path = Path(spec.strip()).resolve()
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise CameraProfileError(f"读取 profile 失败（{path}）：{exc}") from exc
        validate_profile(raw)
        return copy.deepcopy(raw), path.parent, path
    name = str(spec or "").strip()
    if not PROFILE_NAME_PATTERN.fullmatch(name):
        raise CameraProfileError(f"profile 名称不合法（只能含字母、数字、下划线、连字符）：{spec!r}")
    udir = user_profiles_dir()
    candidates = [udir / f"{name}.json", _builtin_dir() / f"{name}.json"]
    if base_dir:
        candidates.insert(0, Path(base_dir) / f"{name}.json")
    for path in candidates:
        if path.is_file():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise CameraProfileError(f"读取 profile 失败（{path}）：{exc}") from exc
            validate_profile(raw)
            return copy.deepcopy(raw), path.parent, path
    raise CameraProfileError(f"找不到摄像头算法 profile：{name}（已查找现场目录 {udir} 与包内默认目录）")


def profile_hash(profile: dict[str, Any]) -> str:
    blob = json.dumps(profile, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()[:12]


def _deep_merge(base: dict[str, Any], extra: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for key, value in extra.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = copy.deepcopy(value)
    return out


def apply_overrides(profile: dict[str, Any], overrides: dict[str, Any] | None) -> dict[str, Any]:
    if not overrides:
        return profile
    if not isinstance(overrides, dict):
        raise CameraProfileError("overrides 必须是 JSON 对象")
    result = copy.deepcopy(profile)
    check_map = overrides.get("checks")
    direct_check_overrides = check_map is None and all(isinstance(v, dict) for v in overrides.values()) and overrides
    entries = check_map if isinstance(check_map, dict) else (overrides if direct_check_overrides else {})
    for check in result.get("checks", []):
        patch = entries.get(check.get("name"))
        if isinstance(patch, dict):
            patch_copy = copy.deepcopy(patch)
            if "params" in patch_copy and isinstance(patch_copy["params"], dict) and isinstance(check.get("params"), dict):
                merged = {**check["params"], **patch_copy.pop("params")}
                check.update(patch_copy)
                check["params"] = merged
            else:
                check.update(patch_copy)
    if isinstance(overrides.get("defaults"), dict):
        result["defaults"] = _deep_merge(result.get("defaults") or {}, overrides["defaults"])
    validate_profile(result)
    return result


def _fmt_num(value: Any) -> str:
    if value is None:
        return "未检出"
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        number = float(value)
        if abs(number) >= 100:
            return f"{number:.0f}"
        if abs(number) >= 10:
            return f"{number:.1f}".rstrip("0").rstrip(".")
        return f"{number:.3f}".rstrip("0").rstrip(".") if number else "0"
    return str(value)


def _compare(value: Any, operator: str, expected: Any) -> bool:
    if operator == "truthy":
        return bool(value) and value != 0
    if value is None or not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(float(value)):
        return False
    number = float(value)
    if operator in {"equals", "not_equals"}:
        try:
            eq = abs(number - float(expected)) <= 1e-9 if not isinstance(expected, bool) else bool(value) == expected
        except (TypeError, ValueError):
            eq = value == expected
        return eq if operator == "equals" else not eq
    if operator == "between":
        if not isinstance(expected, (list, tuple)) or len(expected) != 2:
            raise CameraProfileError(f"between 判据 expected 必须是 [下限, 上限]：{expected!r}")
        try:
            lo, hi = float(expected[0]), float(expected[1])
        except (TypeError, ValueError) as exc:
            raise CameraProfileError(f"between 上下限必须是数字：{expected!r}") from exc
        return lo <= number <= hi
    try:
        target = float(expected)
    except (TypeError, ValueError) as exc:
        raise CameraProfileError(f"判据 expected 必须是数字：{expected!r}") from exc
    return {
        "gt": number > target, "gte": number >= target, "lt": number < target, "lte": number <= target,
    }[operator]


def _condition_text(metric: str, operator: str, expected: Any) -> str:
    label = METRIC_LABELS.get(metric, metric)
    if operator == "between" and isinstance(expected, (list, tuple)) and len(expected) == 2:
        return f"{label}在 {_fmt_num(expected[0])}~{_fmt_num(expected[1])}"
    return f"{label} {OPERATOR_TEXT[operator]} {_fmt_num(expected)}"


def _make_template_loader(source_dir: Path):
    cache: dict[str, np.ndarray] = {}

    def load(spec: Any) -> np.ndarray:
        if isinstance(spec, np.ndarray):
            return cv2.cvtColor(spec, cv2.COLOR_BGR2GRAY) if spec.ndim == 3 else spec
        if not isinstance(spec, str) or not spec.strip():
            raise CameraProfileError(f"template 必须是模板图片相对路径或 base64 字符串，收到：{spec!r}")
        text = spec.strip()
        key = text if len(text) < 128 else hashlib.sha256(text.encode()).hexdigest()
        if key in cache:
            return cache[key]
        try:
            if text.startswith("data:"):
                raw = base64.b64decode(text.split(",", 1)[1], validate=True)
                tpl = decode_image(raw)
                tpl_gray = cv2.cvtColor(tpl, cv2.COLOR_BGR2GRAY)
            elif text.startswith("base64:"):
                raw = base64.b64decode(text[len("base64:"):], validate=True)
                tpl = decode_image(raw)
                tpl_gray = cv2.cvtColor(tpl, cv2.COLOR_BGR2GRAY)
            elif len(text) > 260 and re.fullmatch(r"[A-Za-z0-9+/=\r\n]+", text):
                tpl_gray = cv2.imdecode(np.frombuffer(base64.b64decode(text), dtype=np.uint8), cv2.IMREAD_GRAYSCALE)
            else:
                path = Path(text)
                if path.is_absolute():
                    candidate = path
                else:
                    if ".." in path.parts:
                        raise CameraProfileError(f"模板相对路径不能含 .. 跳出目录：{text}")
                    candidate = source_dir / path
                if not candidate.is_file():
                    raise CameraProfileError(f"模板图片不存在：{candidate}")
                tpl_gray = cv2.imread(str(candidate), cv2.IMREAD_GRAYSCALE)
        except CameraProfileError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise CameraProfileError(f"模板图片解码失败（{text[:60]}）：{exc}") from exc
        if tpl_gray is None or tpl_gray.size == 0:
            raise CameraProfileError(f"模板图片无法解码或为空：{text[:80]}")
        cache[key] = tpl_gray
        return tpl_gray

    return load


def _resolve_check_roi(check: dict[str, Any], profile: dict[str, Any], width: int, height: int,
                       done_metrics: dict[str, dict[str, Any]]) -> tuple[int, int, int, int] | None:
    roi_spec = check.get("roi")
    unit = str(check.get("unit") or profile.get("unit") or "pixel")
    if roi_spec is None:
        return None
    anchor = None
    offset = None
    if isinstance(roi_spec, dict):
        box = roi_spec.get("box")
        unit = str(roi_spec.get("unit") or unit)
        anchor = roi_spec.get("anchor")
        offset = roi_spec.get("offset")
        if box is None and offset is not None and anchor:
            box = offset
    else:
        box = roi_spec
    if anchor:
        metrics = done_metrics.get(str(anchor))
        if not metrics or metrics.get("center_x") is None or metrics.get("center_y") is None:
            raise CameraProfileError(f"检查项 {check.get('name')} 引用的锚点 {anchor!r} 不是前置 template_match 定位结果")
        ax, ay = float(metrics["center_x"]), float(metrics["center_y"])
        vals = [float(v) for v in box]
        scale_x = width if unit == "ratio" else 1.0
        scale_y = height if unit == "ratio" else 1.0
        left = ax + vals[0] * scale_x
        top = ay + vals[1] * scale_y
        w = vals[2] * scale_x
        h = vals[3] * scale_y
        return resolve_box([left, top, w, h], width, height, "pixel")
    return resolve_box(box, width, height, unit)


def inspect_image(
    image: bytes | str | Path,
    profile: str | dict[str, Any],
    *,
    overrides: dict[str, Any] | None = None,
    base_dir: str | Path | None = None,
    annotate: bool = False,
) -> dict[str, Any]:
    """对一张 JPEG/PNG 运行 profile 的全部启用检查项，返回建议判定与逐项依据。

    返回 ``ok=True`` 表示算法正常执行完；内容结论看 ``pass`` / ``verdict`` / ``judge``（1 建议正常、0 建议异常）。
    profile / 参数不合法抛 ``CameraProfileError``（调用方决定降级或拦截）。配置 ``annotate=True`` 时返回
    附带 ``annotated_jpeg`` 字节（需传给 JSON 或 context 前用 ``public_result`` 去掉二进制字段）。
    """
    if isinstance(image, (str, Path)):
        path = Path(image)
        if not path.is_file():
            raise CameraProfileError(f"待检测图片不存在：{path}")
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise CameraProfileError(f"读取待检测图片失败（{path}）：{exc}") from exc
    else:
        raw = bytes(image)
    bgr = decode_image(raw)
    height, width = int(bgr.shape[0]), int(bgr.shape[1])
    gray = cv2.cvtColor(bgr, cv2.COLOR_BGR2GRAY)
    prof, source_dir, profile_path = load_profile(profile, base_dir=base_dir)
    prof = apply_overrides(prof, overrides)
    phash = profile_hash(prof)
    defaults = prof.get("defaults") if isinstance(prof.get("defaults"), dict) else {}
    load_template = _make_template_loader(source_dir)
    ctx = {"load_template": load_template, "frame_intervals_ms": None}

    checks_out: list[dict[str, Any]] = []
    checks_map: dict[str, dict[str, Any]] = {}
    done_metrics: dict[str, dict[str, Any]] = {}
    overlay_items: list[tuple[dict[str, Any], dict[str, Any], bool]] = []

    for check in prof["checks"]:
        name = str(check["name"])
        label = str(check.get("label") or name)
        ctype = str(check["type"])
        enabled = check.get("enabled", True)
        if enabled is not True and str(enabled).lower() not in {"true", "1"}:
            item = {"name": name, "label": label, "type": ctype, "pass": True, "skipped": True, "value": None,
                    "metrics": {}, "text": "已停用", "failed": [], "box": None}
            checks_out.append(item)
            checks_map[name] = item
            continue
        merged_params = {**defaults.get("params", {}), **(check.get("params") or {})}
        if unit := (check.get("unit") or profile_unit(prof)):
            merged_params.setdefault("unit", unit)
        roi = _resolve_check_roi(check, prof, width, height, done_metrics)
        try:
            metrics_raw, overlay = CHECK_ALGORITHMS[ctype](gray, bgr, roi, merged_params, ctx)
        except SkipCheck as exc:
            item = {"name": name, "label": label, "type": ctype, "pass": True, "skipped": True, "value": None,
                    "metrics": {}, "text": str(exc), "failed": [], "box": list(roi) if roi else None}
            checks_out.append(item)
            checks_map[name] = item
            continue
        done_metrics[name] = metrics_raw
        conditions = check.get("conditions")
        if not conditions:
            conditions = []
            if "min" in check:
                conditions.append({"metric": str(check.get("metric") or "value"), "operator": "gte", "expected": check["min"]})
            if "max" in check:
                conditions.append({"metric": str(check.get("metric") or "value"), "operator": "lte", "expected": check["max"]})
            if not conditions:
                raise CameraProfileError(f"检查项 {name} 未配置判据（conditions 或 min/max）")
        failed_reasons: list[str] = []
        measured_parts: list[str] = []
        expected_shorts: list[str] = []
        for cond in conditions:
            metric = str(cond["metric"])
            op = str(cond["operator"])
            expected = cond.get("expected")
            val = metrics_raw.get(metric)
            metric_label = METRIC_LABELS.get(metric, metric)
            expected_full = _condition_text(metric, op, expected)
            short_expected = expected_full[len(metric_label) + 1:] if metric == "value" else expected_full
            expected_shorts.append(short_expected if metric == "value" else expected_full)
            measured_parts.append(f"{metric_label} {_fmt_num(val)}" if metric != "value" else f"实测 {_fmt_num(val)}")
            if not _compare(val, op, expected):
                failed_reasons.append(f"{metric_label} {_fmt_num(val)}（要求 {short_expected}）")
        passed = not failed_reasons
        value = metrics_raw.get("value")
        value_round = round(float(value), 4) if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value)) else None
        expected_short = " 且 ".join(expected_shorts)
        main_text = (
            f"{'，'.join(measured_parts)}（参考 {expected_short}）"
            if passed else f"未达标：{'；'.join(failed_reasons)}（判据 {expected_short}）"
        )
        metrics_clean = {
            k: (round(float(v), 4) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) else None)
            for k, v in metrics_raw.items()
        }
        brief = failed_reasons[0] if failed_reasons else f"{measured_parts[0]}（参考 {expected_shorts[0]}{' 等' if len(expected_shorts) > 1 else ''}）"
        item = {
            "name": name, "label": label, "type": ctype, "pass": passed, "skipped": False,
            "value": value_round, "metrics": metrics_clean, "text": main_text, "brief": brief,
            "expected_text": expected_short, "failed": failed_reasons,
            "box": [int(v) for v in overlay["box"]] if overlay.get("box") else (list(roi) if roi else None),
        }
        checks_out.append(item)
        checks_map[name] = item
        overlay_items.append((item, overlay, passed))

    active = [c for c in checks_out if not c["skipped"]]
    failed_checks = [c for c in active if not c["pass"]]
    pass_all = bool(active) and not failed_checks
    verdict = "PASS" if pass_all else "FAIL"
    verdict_label = "建议正常" if pass_all else "建议异常"
    if pass_all:
        summary = f"算法建议「正常」：{len(active)} 项参考指标均达标"
    else:
        brief = "；".join(f"{c['label']}({c['failed'][0]})" if c["failed"] else c["label"] for c in failed_checks[:2])
        extra = f" 等 {len(failed_checks)} 项" if len(failed_checks) > 2 else f" {len(failed_checks)} 项"
        summary = f"算法建议「异常」：{len(failed_checks)}/{len(active)} 项不符合参考判据 — {brief}{extra}"

    annotated_bytes: bytes | None = None
    if annotate:
        annotated_bytes = _render_annotated(bgr, summary, pass_all, checks_out, overlay_items)

    return {
        "ok": True,
        "pass": pass_all,
        "verdict": verdict,
        "verdict_label": verdict_label,
        "judge": 1 if pass_all else 0,
        "suggest": 1 if pass_all else 0,
        "summary": summary,
        "profile": str(prof.get("name") or (profile_path.stem if profile_path else "inline")),
        "profile_hash": phash,
        "width": width,
        "height": height,
        "bytes": len(raw),
        "path": str(Path(image).resolve()) if isinstance(image, (str, Path)) else None,
        "passed_count": len(active) - len(failed_checks),
        "total_count": len(active),
        "skipped_count": len(checks_out) - len(active),
        "checks": checks_map,
        "check_list": checks_out,
        "failed": [c["name"] for c in failed_checks],
        "annotated_jpeg": annotated_bytes,
    }


def profile_unit(prof: dict[str, Any]) -> str:
    return str(prof.get("unit") or "pixel")


def public_result(result: dict[str, Any]) -> dict[str, Any]:
    """去掉标注图字节字段，返回可直接进 JSON / context 的干净字典。"""
    clean = {k: kval for k, kval in result.items() if k != "annotated_jpeg"}
    return clean


def build_advice(result: dict[str, Any]) -> dict[str, Any]:
    """把完整检查结果压成弹窗与报告 prints 用的紧凑建议结构。"""
    check_items = [
        {
            "name": c["name"], "label": c["label"], "pass": c["pass"], "skipped": c.get("skipped", False),
            "value": c["value"], "expected_text": c.get("expected_text", ""),
            "text": c.get("brief") or c["text"], "brief": c.get("brief") or c["text"],
        }
        for c in result.get("check_list", [])
    ]
    return {
        "pass": bool(result.get("pass")),
        "suggest": int(result.get("suggest", 1 if result.get("pass") else 0)),
        "judge": int(result.get("judge", 1 if result.get("pass") else 0)),
        "verdict": str(result.get("verdict") or ("PASS" if result.get("pass") else "FAIL")),
        "verdict_label": str(result.get("verdict_label") or ("建议正常" if result.get("pass") else "建议异常")),
        "summary": str(result.get("summary") or ""),
        "profile": result.get("profile"),
        "profile_hash": result.get("profile_hash"),
        "passed_count": result.get("passed_count", 0),
        "total_count": result.get("total_count", 0),
        "checks": check_items,
        "note": "算法建议仅供参考，请结合实时画面人工判定",
    }


def _render_annotated(bgr: np.ndarray, summary: str, pass_all: bool, checks_out: list[dict[str, Any]],
                      overlay_items: list[tuple[dict[str, Any], dict[str, Any], bool]]) -> bytes:
    canvas = bgr.copy()
    height, width = canvas.shape[:2]
    for item, overlay, ok in overlay_items:
        color = (60, 200, 60) if ok else (0, 0, 230)
        sb = overlay.get("search_box")
        if sb:
            sx, sy, sw, sh = sb
            cv2.rectangle(canvas, (int(sx), int(sy)), (int(sx + sw), int(sy + sh)), (255, 180, 40), 1)
        box = overlay.get("box")
        if box:
            x, y, w, h = box
            cv2.rectangle(canvas, (int(x), int(y)), (int(x + w), int(y + h)), color, 2)
        center = overlay.get("center")
        if center:
            cv2.circle(canvas, (int(round(center[0])), int(round(center[1]))), 4, color, -1)
        origin = overlay.get("origin")
        angle_val = overlay.get("angle_value")
        angle_ref = overlay.get("angle_ref")
        if origin and angle_val is not None:
            ox, oy = float(origin[0]), float(origin[1])
            length = min(width, height) * 0.18
            for ang, col in ((float(angle_ref or 0), (200, 200, 0)), (float(angle_val), color)):
                rad = math.radians(ang)
                dx, dy = math.cos(rad) * length, math.sin(rad) * length
                cv2.line(canvas, (int(ox - dx), int(oy - dy)), (int(ox + dx), int(oy + dy)), col, 2)
        for x1, y1, x2, y2, _w in overlay.get("lines", [])[:8]:
            cv2.line(canvas, (int(x1), int(y1)), (int(x2), int(y2)), (180, 180, 180), 1)
        label = f"{item['name']}: {'SKIP' if item.get('skipped') else ('OK' if ok else 'NG')}"
        tx, ty = (int(box[0]), max(16, int(box[1]) - 5)) if box else (10, 40 + overlay_items.index((item, overlay, ok)) * 20)
        cv2.putText(canvas, label, (tx, ty), cv2.FONT_HERSHEY_SIMPLEX, 0.55, color, 2, cv2.LINE_AA)
    banner = f"{'PASS' if pass_all else 'FAIL'} ({width}x{height}) - algorithm advice only"
    cv2.rectangle(canvas, (0, 0), (width, 30), (0, 0, 0), -1)
    cv2.putText(canvas, banner, (8, 21), cv2.FONT_HERSHEY_SIMPLEX, 0.62, (60, 220, 60) if pass_all else (0, 80, 255), 2, cv2.LINE_AA)
    return encode_jpeg(canvas)
