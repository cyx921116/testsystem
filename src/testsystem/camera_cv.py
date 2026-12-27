"""摄像头图像算法测量原语（OpenCV + numpy）：只负责算数值指标，判据由 camera_inspect 按 profile 判定。

新增一种算法的扩展方式：在本文件写一个 ``fn(gray, bgr, roi, params, ctx) -> (metrics, overlay)``
并注册进 ``CHECK_ALGORITHMS``。``roi`` 为原图像素坐标 ``(x, y, w, h)``；``overlay`` 供画标注图用。
所有 metrics 的键都是蛇形标识、值为有限数值或 None（None 表示未检出，对应判据按不通过处理）。
"""
from __future__ import annotations

import math
from typing import Any, Callable

import cv2
import numpy as np


class CameraCvError(ValueError):
    """算法参数或图像数据不合法。"""


class SkipCheck(Exception):
    """该检查项在当前输入条件下不适用（例如单张静态图跑连帧卡顿检查），由引擎标为跳过。"""


def decode_image(data: bytes) -> np.ndarray:
    if not data:
        raise CameraCvError("图像数据为空")
    arr = np.frombuffer(data, dtype=np.uint8)
    bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if bgr is None or bgr.size == 0:
        raise CameraCvError("图像解码失败（不是有效的 JPEG/PNG 图片字节）")
    return bgr


def encode_jpeg(bgr: np.ndarray, quality: int = 92) -> bytes:
    ok, buf = cv2.imencode(".jpg", bgr, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
    if not ok:
        raise CameraCvError("标注图 JPEG 编码失败")
    return bytes(buf.tobytes())


def resolve_box(box: Any, width: int, height: int, unit: str = "pixel") -> tuple[int, int, int, int]:
    if not isinstance(box, (list, tuple)) or len(box) != 4:
        raise CameraCvError(f"ROI/搜索框必须是 [x, y, w, h] 四元组，收到：{box!r}")
    vals = [float(v) for v in box]
    if unit == "ratio":
        vals = [vals[0] * width, vals[1] * height, vals[2] * width, vals[3] * height]
    x, y, w, h = (int(round(v)) for v in vals)
    x0 = max(0, min(width - 1, x))
    y0 = max(0, min(height - 1, y))
    x1 = max(x0 + 1, min(width, x + w))
    y1 = max(y0 + 1, min(height, y + h))
    bw, bh = x1 - x0, y1 - y0
    if bw < 2 or bh < 2:
        raise CameraCvError(f"ROI 宽高过小（{bw}x{bh}），无法计算指标")
    return x0, y0, bw, bh


def crop_roi(arr: np.ndarray, roi: tuple[int, int, int, int]) -> np.ndarray:
    x, y, w, h = roi
    sub = arr[y:y + h, x:x + w]
    if sub.size == 0:
        raise CameraCvError(f"ROI 超出图像范围：{roi}")
    return sub


def _laplacian_var(roi_gray: np.ndarray) -> float:
    return float(cv2.Laplacian(roi_gray, cv2.CV_64F).var())


def _tenengrad(roi_gray: np.ndarray) -> float:
    gx = cv2.Sobel(roi_gray, cv2.CV_64F, 1, 0, ksize=3)
    gy = cv2.Sobel(roi_gray, cv2.CV_64F, 0, 1, ksize=3)
    return float(np.mean(gx * gx + gy * gy))


def _detrend(profile: np.ndarray, window: int) -> np.ndarray:
    n = len(profile)
    k = max(3, min(int(window), max(3, n // 2)))
    if k % 2 == 0:
        k += 1
    pad = k // 2
    padded = np.pad(profile, (pad, pad), mode="edge")
    smooth = np.convolve(padded, np.ones(k, dtype=np.float64) / k, mode="valid")
    if len(smooth) != n:
        smooth = smooth[:n] if len(smooth) > n else np.pad(smooth, (0, n - len(smooth)), mode="edge")
    return profile - smooth


def algo_sharpness(gray: np.ndarray, bgr: np.ndarray, roi: tuple[int, int, int, int] | None,
                   params: dict[str, Any], ctx: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    sub = crop_roi(gray, roi) if roi is not None else gray
    method = str(params.get("method") or "laplacian").lower()
    lap = _laplacian_var(sub)
    ten = _tenengrad(sub)
    value = ten if method == "tenengrad" else lap
    metrics = {"value": value, "laplacian": lap, "tenengrad": ten, "contrast": float(sub.std())}
    return metrics, {"box": roi} if roi is not None else {}


def algo_exposure(gray: np.ndarray, bgr: np.ndarray, roi: tuple[int, int, int, int] | None,
                  params: dict[str, Any], ctx: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    sub = crop_roi(gray, roi) if roi is not None else gray
    arr = sub.astype(np.float64)
    p5, p50, p95 = (float(v) for v in np.percentile(arr, [5, 50, 95]))
    mean = float(arr.mean())
    dark_ratio = float(np.mean(arr < float(params.get("dark_level", 16))))
    white_ratio = float(np.mean(arr > float(params.get("white_level", 245))))
    metrics = {
        "value": mean, "mean": mean, "p5": p5, "p50": p50, "p95": p95,
        "dark_ratio": dark_ratio, "white_ratio": white_ratio, "contrast": float(arr.std()),
    }
    return metrics, {"box": roi} if roi is not None else {}


def algo_color_cast(gray: np.ndarray, bgr: np.ndarray, roi: tuple[int, int, int, int] | None,
                    params: dict[str, Any], ctx: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    sub = crop_roi(bgr, roi) if roi is not None else bgr
    f = sub.astype(np.float64)
    b, g, r = float(f[:, :, 0].mean()), float(f[:, :, 1].mean()), float(f[:, :, 2].mean())
    hsv = cv2.cvtColor(sub, cv2.COLOR_BGR2HSV)
    saturation = float(hsv[:, :, 1].mean())
    high_sat_ratio = float(np.mean(hsv[:, :, 1] > float(params.get("high_sat", 160))))
    rg = r / g if g > 1e-3 else 0.0
    bg = b / g if g > 1e-3 else 0.0
    metrics = {"value": saturation, "saturation": saturation, "red_green": rg, "blue_green": bg, "high_sat_ratio": high_sat_ratio}
    return metrics, {"box": roi} if roi is not None else {}


def algo_stripe_banding(gray: np.ndarray, bgr: np.ndarray, roi: tuple[int, int, int, int] | None,
                        params: dict[str, Any], ctx: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    sub = crop_roi(gray, roi) if roi is not None else gray
    orientation = str(params.get("orientation") or "horizontal").lower()
    # 横向条纹 -> 行亮度随 y 变化，取每行均值；纵向条纹取每列均值
    profile = sub.mean(axis=1) if orientation != "vertical" else sub.mean(axis=0)
    profile = profile.astype(np.float64)
    n = len(profile)
    if n < 16:
        raise CameraCvError("条纹检测 ROI 太短（沿条纹法向至少 16 像素）")
    detrend_win = int(params.get("detrend_window") or max(15, n // 3))
    det = _detrend(profile, detrend_win)
    windowed = det * np.hanning(n)
    power = np.abs(np.fft.rfft(windowed)) ** 2
    freqs = np.fft.rfftfreq(n, d=1.0)
    with np.errstate(divide="ignore"):
        periods = np.where(freqs > 0, 1.0 / freqs, np.inf)
    min_wave = float(params.get("min_wavelength", 3))
    max_wave = float(params.get("max_wavelength", max(8, min(120, n // 2))))
    mask = (periods >= min_wave) & (periods <= max_wave)
    if not np.any(mask):
        mask = (freqs > 0)
    idx_all = np.flatnonzero(mask)
    local_idx = int(np.argmax(power[idx_all]))
    peak_bin = int(idx_all[local_idx])
    peak_power = float(power[peak_bin])
    # 用主峰两侧 ±3~±14 频点的中位数作本底：白噪声本底平坦不会虚高比值，周期条纹会形成窄尖峰
    neighbors = [
        i for i in list(range(max(1, peak_bin - 14), max(1, peak_bin - 2)))
        + list(range(min(len(power) - 1, peak_bin + 3), min(len(power) - 1, peak_bin + 15)))
        if mask[i]
    ]
    floor = float(np.median(power[neighbors])) if neighbors else float(np.median(power[mask]))
    peak_ratio = peak_power / max(floor, 1e-9)
    p95, p5 = (float(v) for v in np.percentile(det, [95, 5]))
    amplitude = p95 - p5
    wavelength = float(periods[peak_bin]) if math.isfinite(float(periods[peak_bin])) else 0.0
    metrics = {
        "value": peak_ratio, "peak_ratio": peak_ratio, "amplitude": amplitude,
        "std": float(det.std()), "wavelength_px": wavelength,
    }
    return metrics, {"box": roi} if roi is not None else {}


def _load_template(ctx: dict[str, Any], spec: Any) -> np.ndarray:
    loader = ctx.get("load_template")
    if loader is None:
        raise CameraCvError("缺少模板加载器")
    tpl = loader(spec)
    if tpl is None or tpl.size == 0:
        raise CameraCvError("模板图像为空或读取失败")
    return tpl


def algo_template_match(gray: np.ndarray, bgr: np.ndarray, roi: tuple[int, int, int, int] | None,
                        params: dict[str, Any], ctx: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    search_spec = params.get("search")
    if search_spec is not None:
        sx, sy, sw, sh = resolve_box(search_spec, gray.shape[1], gray.shape[0], str(params.get("search_unit") or params.get("unit") or "pixel"))
        search_roi = (sx, sy, sw, sh)
    elif roi is not None:
        search_roi = roi
    else:
        search_roi = (0, 0, gray.shape[1], gray.shape[0])
    sx, sy, sw, sh = search_roi
    search_gray = crop_roi(gray, search_roi)
    tpl_gray = _load_template(ctx, params.get("template"))
    scales = params.get("scales") or [1.0]
    best: tuple[float, int, int, int, int, int, int] | None = None
    for raw_scale in scales:
        scale = float(raw_scale)
        if scale <= 0:
            continue
        tw = max(4, int(round(tpl_gray.shape[1] * scale)))
        th = max(4, int(round(tpl_gray.shape[0] * scale)))
        if tw > sw or th > sh:
            continue
        resized = tpl_gray if (tw == tpl_gray.shape[1] and th == tpl_gray.shape[0]) else cv2.resize(tpl_gray, (tw, th), interpolation=cv2.INTER_AREA)
        res = cv2.matchTemplate(search_gray, resized, cv2.TM_CCOEFF_NORMED)
        _, max_val, _, max_loc = cv2.minMaxLoc(res)
        if best is None or max_val > best[0]:
            best = (float(max_val), sx + int(max_loc[0]), sy + int(max_loc[1]), tw, th, scale, max_loc[0])
    if best is None:
        raise CameraCvError(f"所有尺度下模板都比搜索窗大（搜索窗 {sw}x{sh}）")
    score, bx, by, bw, bh = best[:5]
    cx, cy = bx + bw / 2.0, by + bh / 2.0
    ref_center = params.get("ref_center")
    if isinstance(ref_center, (list, tuple)) and len(ref_center) >= 2:
        ref_cx, ref_cy = float(ref_center[0]), float(ref_center[1])
        if params.get("unit") == "ratio" or params.get("ref_unit") == "ratio":
            ref_cx *= gray.shape[1]
            ref_cy *= gray.shape[0]
    else:
        ref_cx, ref_cy = sx + sw / 2.0, sy + sh / 2.0
    dx, dy = cx - ref_cx, cy - ref_cy
    margin_left = float(bx)
    margin_top = float(by)
    margin_right = float(gray.shape[1] - (bx + bw))
    margin_bottom = float(gray.shape[0] - (by + bh))
    margin_min = min(margin_left, margin_top, margin_right, margin_bottom)
    metrics = {
        "value": score, "score": score, "center_x": cx, "center_y": cy, "dx": dx, "dy": dy,
        "margin_min": margin_min, "margin_left": margin_left, "margin_right": margin_right,
        "margin_top": margin_top, "margin_bottom": margin_bottom,
    }
    return metrics, {"box": (bx, by, bw, bh), "search_box": search_roi, "center": (cx, cy)}


def _angle_diff_180(angle: float, reference: float) -> float:
    return float((angle - reference + 90.0) % 180.0 - 90.0)


def algo_tilt_angle(gray: np.ndarray, bgr: np.ndarray, roi: tuple[int, int, int, int] | None,
                    params: dict[str, Any], ctx: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    sub = crop_roi(gray, roi) if roi is not None else gray
    ox, oy = (roi[0], roi[1]) if roi is not None else (0, 0)
    low = int(params.get("canny_low", 40))
    high = int(params.get("canny_high", 120))
    min_len = float(params.get("min_line_len", max(15, min(sub.shape[:2]) * 0.2)))
    reference = float(params.get("reference_angle", params.get("expected_angle", 0.0)) or 0.0)
    half_range = float(params.get("search_half_range", 60.0) or 60.0)
    edges = cv2.Canny(sub, low, high)
    raw_lines = cv2.HoughLinesP(edges, rho=1, theta=math.pi / 1800, threshold=max(10, int(min_len * 0.6)),
                                minLineLength=max(5, int(min_len)), maxLineGap=int(params.get("max_line_gap", 6)))
    candidates: list[tuple[float, float]] = []
    segments: list[tuple[float, float, float, float, float]] = []
    if raw_lines is not None:
        for x1, y1, x2, y2 in np.asarray(raw_lines).reshape(-1, 4)[:300]:
            dx, dy = float(x2 - x1), float(y2 - y1)
            length = math.hypot(dx, dy)
            if length < min_len * 0.8:
                continue
            angle = math.degrees(math.atan2(dy, dx))
            diff = _angle_diff_180(angle, reference)
            if abs(diff) > half_range:
                continue
            norm_angle = (reference + diff)
            candidates.append((length, norm_angle))
            segments.append((float(x1 + ox), float(y1 + oy), float(x2 + ox), float(y2 + oy), length))
    if not candidates:
        metrics = {"value": None, "angle": None, "angle_diff": None, "line_count": 0}
        return metrics, {"box": roi} if roi is not None else {}
    bins: dict[int, float] = {}
    step = 0.5
    for length, angle in candidates:
        key = int(round((angle + 90.0) / step))
        bins[key] = bins.get(key, 0.0) + length
    peak_key = max(bins, key=lambda k: sum(bins.get(k + d, 0.0) for d in (-1, 0, 1)))
    peak_angle = peak_key * step - 90.0
    near = [(w, a) for w, a in candidates if abs(a - peak_angle) <= 1.5]
    weight_sum = sum(w for w, _ in near)
    dominant = sum(w * a for w, a in near) / weight_sum if weight_sum > 0 else peak_angle
    angle_diff = abs(_angle_diff_180(dominant, reference))
    metrics = {"value": angle_diff, "angle": dominant, "angle_diff": angle_diff, "line_count": len(candidates)}
    return metrics, {
        "box": roi, "lines": segments[:12],
        "angle_ref": reference, "angle_value": dominant, "origin": (ox + sub.shape[1] / 2.0, oy + sub.shape[0] / 2.0),
    }


def algo_bar_contrast(gray: np.ndarray, bgr: np.ndarray, roi: tuple[int, int, int, int] | None,
                      params: dict[str, Any], ctx: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    sub = crop_roi(gray, roi) if roi is not None else gray
    orientation = str(params.get("orientation") or "vertical").lower()
    # vertical=竖条（沿 x 方向明暗交替，取列均值）；horizontal=横条（沿 y 交替，取行均值）
    profile = sub.mean(axis=0) if orientation != "horizontal" else sub.mean(axis=1)
    profile = profile.astype(np.float64)
    n = len(profile)
    if n < 8:
        raise CameraCvError("条纹 ROI 宽度过小（至少 8 像素）")
    white, black = (float(v) for v in np.percentile(profile, [90, 10]))
    delta = white - black
    contrast = delta / max(white + black, 1e-6)
    det = _detrend(profile, max(7, (n // 4) | 1))
    energy = float(np.dot(det, det))
    best_lag = 0
    best_ac = 0.0
    if energy > 1e-6 and n >= 8:
        lags = range(2, max(3, n // 2))
        ac_values: dict[int, float] = {}
        for lag in lags:
            ac_values[lag] = float(np.dot(det[:-lag], det[lag:]) / energy)
        peaks = [
            lag for lag in range(3, max(3, n // 2) - 1)
            if lag in ac_values and lag + 1 in ac_values and ac_values[lag] >= ac_values.get(lag - 1, -1)
            and ac_values[lag] >= ac_values[lag + 1] and ac_values[lag] > 0
        ]
        chosen = peaks[0] if peaks else max(ac_values, key=ac_values.get)
        best_lag = int(chosen)
        best_ac = float(ac_values.get(chosen, 0.0))
    metrics = {
        "value": contrast, "contrast": contrast, "delta": delta, "white_level": white, "black_level": black,
        "autocorr_peak": max(0.0, best_ac), "period_px": float(best_lag),
    }
    return metrics, {"box": roi} if roi is not None else {}


def algo_smoothness(gray: np.ndarray, bgr: np.ndarray, roi: tuple[int, int, int, int] | None,
                    params: dict[str, Any], ctx: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    intervals = ctx.get("frame_intervals_ms")
    if not intervals:
        raise SkipCheck("单张静态图没有连帧时间戳，卡顿/流畅度项跳过（在终端实时抓帧采集时判定）")
    values = np.asarray(list(intervals), dtype=np.float64)
    values = values[values > 0]
    if values.size == 0:
        raise SkipCheck("未采集到有效连帧间隔")
    mean_ms = float(values.mean())
    max_ms = float(values.max())
    std_ms = float(values.std())
    fps = 1000.0 / mean_ms if mean_ms > 0 else 0.0
    dup = ctx.get("duplicate_ratio")
    metrics = {
        "value": max_ms, "max_interval_ms": max_ms, "mean_interval_ms": mean_ms, "interval_std_ms": std_ms,
        "fps": fps, "duplicate_ratio": float(dup) if dup is not None else None, "samples": float(values.size),
    }
    return metrics, {}


AlgorithmFn = Callable[
    [np.ndarray, np.ndarray, tuple[int, int, int, int] | None, dict[str, Any], dict[str, Any]],
    tuple[dict[str, Any], dict[str, Any]],
]

CHECK_ALGORITHMS: dict[str, AlgorithmFn] = {
    "sharpness": algo_sharpness,
    "exposure": algo_exposure,
    "color_cast": algo_color_cast,
    "stripe_banding": algo_stripe_banding,
    "template_match": algo_template_match,
    "tilt_angle": algo_tilt_angle,
    "bar_contrast": algo_bar_contrast,
    "smoothness": algo_smoothness,
}
