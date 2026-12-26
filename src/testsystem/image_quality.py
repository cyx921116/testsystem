"""摄像头 JPEG 画质指标：内置 6 项 Pillow 基础指标 + 可插拔 numpy 扩展指标接口。

基础指标（拉普拉斯清晰度、亮度、均匀度、对比度、R/G、B/G）用 Pillow 直接算，不强制依赖 numpy。
后期要上 FFT 条纹指数、模板匹配、倾角、坏点等 numpy 算法时，不用改抓图/报告/Hub 链路，只调一次::

    from testsystem.image_quality import register_metric_hook

    def stripe_index(ctx):  # ctx 是 ImageAnalysisContext
        gray = ctx.np_gray()          # numpy uint8 二维数组（已缩放到统一宽度），numpy 未装时给明确报错
        # …用 numpy / FFT 计算条纹强度…
        return 0.123

    register_metric_hook("stripe_index", stripe_index, label="条纹指数", digits=4)

注册后的指标会自动并入 ``analyze_jpeg`` 返回的 ``quality`` 字典。画质分析在 **Hub 端图片入库时**调用：
指标随 ``index.json`` 落盘 → 报告详情 ``images[].quality`` 与摄像头专项统计 ``quality`` → 前端画质表
自动多出这一列（全程在 Hub 服务端计算，不需要改测试脚本或终端执行逻辑）。numpy 本身留作可选依赖，
钩子在运行时懒加载（没装 numpy 时基础 6 项照常出，扩展钩子记日志跳过，绝不影响图片入库）。
"""
from __future__ import annotations

import io
import importlib
import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from PIL import Image, ImageFilter, ImageStat

#: 3x3 拉普拉斯核（中心 4 邻域）：方差即常用“拉普拉斯清晰度”；offset=128 保留负响应，方差不受平移影响
_LAPLACIAN = ImageFilter.Kernel((3, 3), (0, -1, 0, -1, 4, -1, 0, -1, 0), scale=1, offset=128)
MAX_ANALYSIS_WIDTH = 640
_HOOK_NAME_PATTERN = re.compile(r"[a-z][a-z0-9_]{0,40}")

#: 指标键 → 展示名（报告 prints 与 Hub 统计页共用）
QUALITY_LABELS: dict[str, str] = {
    "sharpness": "清晰度",
    "brightness": "亮度",
    "uniformity": "均匀度",
    "contrast": "对比度",
    "red_green": "R/G",
    "blue_green": "B/G",
}
_CORE_KEYS = frozenset(QUALITY_LABELS)
_RATIO_KEYS = frozenset({"uniformity", "red_green", "blue_green"})
_HOOK_DIGITS: dict[str, int] = {}


@dataclass
class ImageAnalysisContext:
    """传给扩展指标钩子的图像上下文：Pillow 图像常驻，numpy 数组按需懒转换并缓存。"""

    rgb: Image.Image
    gray: Image.Image
    _np_gray: Any = field(default=None, init=False, repr=False)
    _np_rgb: Any = field(default=None, init=False, repr=False)

    @property
    def width(self) -> int:
        return self.gray.width

    @property
    def height(self) -> int:
        return self.gray.height

    def _numpy(self) -> Any:
        try:
            return importlib.import_module("numpy")
        except ImportError as exc:
            raise RuntimeError("numpy 未安装：numpy 画质扩展指标需先安装 numpy 并重启服务") from exc

    def np_gray(self) -> Any:
        """灰度图的 numpy ``uint8`` 二维数组（shape=(H, W)，值域 0~255）。"""
        np = self._numpy()
        if self._np_gray is None:
            self._np_gray = np.asarray(self.gray, dtype=np.uint8)
        return self._np_gray

    def np_rgb(self) -> Any:
        """RGB 图的 numpy ``uint8`` 三维数组（shape=(H, W, 3)，最后一维 R/G/B）。"""
        np = self._numpy()
        if self._np_rgb is None:
            self._np_rgb = np.asarray(self.rgb, dtype=np.uint8)
        return self._np_rgb


#: 扩展指标钩子：收 ImageAnalysisContext，返回单个有限数值（返回 None/NaN 或抛异常则跳过该指标）
MetricHook = Callable[[ImageAnalysisContext], float | int | None]
METRIC_HOOKS: dict[str, MetricHook] = {}


def register_metric_hook(name: str, hook: MetricHook, *, label: str | None = None, digits: int = 2) -> None:
    """注册一个扩展画质指标（如同名重复注册则覆盖）。``name`` 用小写下划线蛇形命名，不能占用内置 6 项键名。"""
    if not _HOOK_NAME_PATTERN.fullmatch(str(name or "")):
        raise ValueError(f"画质扩展指标名必须是小写字母开头的小写蛇形标识：{name!r}")
    if name in _CORE_KEYS:
        raise ValueError(f"{name} 是内置画质指标，不能作为扩展钩子覆盖")
    if not callable(hook):
        raise ValueError("画质扩展指标的 hook 必须可调用")
    METRIC_HOOKS[name] = hook
    _HOOK_DIGITS[name] = max(0, min(int(digits), 8))
    if label:
        QUALITY_LABELS[name] = str(label)
    elif name not in QUALITY_LABELS:
        QUALITY_LABELS[name] = name


def unregister_metric_hook(name: str) -> None:
    """注销扩展画质指标（清理测试或热更新插件用）。"""
    METRIC_HOOKS.pop(name, None)
    _HOOK_DIGITS.pop(name, None)
    if name not in _CORE_KEYS:
        QUALITY_LABELS.pop(name, None)


def analyze_jpeg(jpg: bytes, max_width: int = MAX_ANALYSIS_WIDTH) -> dict[str, float]:
    """计算一帧 JPEG 的内置画质指标 + 全部已注册扩展指标；JPEG 解码失败抛异常（调用方按降级策略处理）。"""
    with Image.open(io.BytesIO(jpg)) as opened:
        img = opened.convert("RGB")
    if img.width > max_width:
        height = max(1, round(img.height * max_width / img.width))
        img = img.resize((max_width, height), Image.Resampling.BILINEAR)

    gray = img.convert("L")
    gray_stat = ImageStat.Stat(gray)
    sharpness = ImageStat.Stat(gray.filter(_LAPLACIAN)).var[0]
    brightness = gray_stat.mean[0]
    contrast = gray_stat.stddev[0]

    w, h = gray.size
    center_mean = ImageStat.Stat(gray.crop((w // 3, h // 3, max(w // 3 + 1, 2 * w // 3), max(h // 3 + 1, 2 * h // 3)))).mean[0]
    cw, ch = max(1, w // 5), max(1, h // 5)
    corners = [
        (0, 0, cw, ch),
        (max(0, w - cw), 0, w, ch),
        (0, max(0, h - ch), cw, h),
        (max(0, w - cw), max(0, h - ch), w, h),
    ]
    corner_mean = sum(ImageStat.Stat(gray.crop(box)).mean[0] for box in corners) / len(corners)
    uniformity = center_mean / corner_mean if corner_mean > 0.01 else 0.0

    r_mean, g_mean, b_mean = ImageStat.Stat(img).mean[:3]
    quality: dict[str, float] = {
        "sharpness": round(float(sharpness), 2),
        "brightness": round(float(brightness), 2),
        "uniformity": round(float(uniformity), 4),
        "contrast": round(float(contrast), 2),
        "red_green": round(float(r_mean / g_mean), 4) if g_mean > 0.01 else 0.0,
        "blue_green": round(float(b_mean / g_mean), 4) if g_mean > 0.01 else 0.0,
    }

    if METRIC_HOOKS:
        ctx = ImageAnalysisContext(rgb=img, gray=gray)
        for name, hook in list(METRIC_HOOKS.items()):
            try:
                value = hook(ctx)
                if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
                    quality[name] = round(float(value), _HOOK_DIGITS.get(name, 2))
            except Exception as exc:  # noqa: BLE001 - 单个扩展算法失败不能影响基础指标与抓图
                import logging

                logging.getLogger("testsystem").warning("扩展画质指标 %s 计算失败已跳过：%s", name, exc)
    return quality


def format_quality_text(quality: dict[str, Any]) -> str:
    """把画质指标转成一行可读文本（报告 prints 展示用）：内置项在前，扩展项按名称排后。"""
    parts: list[str] = []
    ordered_keys = list(QUALITY_LABELS) + sorted(k for k in quality if k not in QUALITY_LABELS)
    for key in ordered_keys:
        if key not in quality:
            continue
        value = quality.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            digits = _HOOK_DIGITS.get(key, 4 if key in _RATIO_KEYS else 2)
            parts.append(f"{QUALITY_LABELS.get(key, key)} {value:.{digits}f}")
    return " · ".join(parts)
