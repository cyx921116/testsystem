"""把测试项解析后的曲线数据渲染成按 SN 命名的 PNG 图片（纯 Pillow，不引入额外绘图库）。

文件名固定为 ``<SN>_01.png`` 等纯 ASCII（SN 中的非法字符替换为 ``_``）：既与 Hub 图片存储的文件名清洗规则
（``[^0-9A-Za-z_.-]`` 替换为 ``_``）保持一致，本地与 Hub 文件名完全相同，又满足按 SN 命名归档。
图片内部绘制完整中文标题、图例、坐标刻度与公差参考线；返回带 ``snapshot`` 元数据信息的字典列表，
由执行器写进打印条目（与摄像头抓图同一 ``snapshot`` 结构），从而同时进入本地 PDF 报告与 Hub ``images`` 上行包。
"""
from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

W, H = 1500, 860
_BG = "#ffffff"
_TEXT = "#111827"
_MUTED = "#6b7280"
_GRID = "#e5e7eb"
_AXIS = "#9ca3af"

_FONT_CACHE: dict[tuple[int, bool], Any] = {}


def sn_file_stem(sn: Any) -> str:
    raw = re.sub(r"[^0-9A-Za-z_.-]", "_", str(sn or "SN").strip()).strip(".-")
    return raw[:50] or "SN"


def _font(size: int, bold: bool = False) -> Any:
    from PIL import ImageFont

    key = (size, bold)
    if key in _FONT_CACHE:
        return _FONT_CACHE[key]
    candidates = (
        ["C:/Windows/Fonts/msyhbd.ttc", "C:/Windows/Fonts/simhei.ttf", "C:/Windows/Fonts/msyh.ttc",
         "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"]
        if bold else
        ["C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/simhei.ttf",
         "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"]
    )
    font: Any = None
    for path in candidates:
        if Path(path).is_file():
            try:
                font = ImageFont.truetype(path, size=size)
                break
            except Exception:  # noqa: BLE001 - 单个字体加载失败换下一个候选
                continue
    if font is None:
        font = ImageFont.load_default()
    _FONT_CACHE[key] = font
    return font


def _hex_color(value: Any, fallback: str) -> str:
    text = str(value or "").strip()
    return text if re.fullmatch(r"#[0-9a-fA-F]{6}", text) else fallback


def _fmt_tick(v: float, span: float) -> str:
    if span >= 100:
        return f"{v:.0f}"
    if span >= 10:
        return f"{v:.1f}"
    return f"{v:.3f}".rstrip("0").rstrip(".") if span >= 0.05 else f"{v:.4f}"


def render_chart_png(chart: dict[str, Any], target: Path) -> dict[str, Any]:
    from PIL import Image, ImageDraw

    series = chart.get("series") or []
    ref_lines = chart.get("ref_lines") or []
    x_labels = [str(x) for x in chart.get("x_labels") or []]
    n_pts = max((len(s.get("points") or []) for s in series), default=0)
    if n_pts == 0:
        n_pts = len(x_labels)
    while len(x_labels) < n_pts:
        x_labels.append(str(len(x_labels)))

    vals: list[float] = []
    for s in series:
        for v in s.get("points") or []:
            if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
                vals.append(float(v))
    for rl in ref_lines:
        try:
            vals.append(float(rl.get("value")))
        except (TypeError, ValueError):
            pass
    if not vals:
        vals = [0.0, 1.0]
    vmin, vmax = min(vals), max(vals)
    if math.isclose(vmin, vmax, abs_tol=1e-9):
        vmin -= 1.0
        vmax += 1.0
    pad = (vmax - vmin) * 0.08
    vmin -= pad
    vmax += pad
    y_span = vmax - vmin

    left, right, top, bottom = 110, W - 55, 115, H - 155
    pw, ph = right - left, bottom - top

    def px(idx: int) -> float:
        if n_pts <= 1:
            return left + pw / 2
        return left + pw * idx / (n_pts - 1)

    def py(v: float) -> float:
        return bottom - (v - vmin) / y_span * ph

    img = Image.new("RGB", (W, H), _BG)
    draw = ImageDraw.Draw(img)

    title = str(chart.get("title") or "测试曲线")
    draw.text((left, 22), title, fill=_TEXT, font=_font(30, bold=True))
    y_unit = str(chart.get("y_unit") or "")
    if y_unit:
        draw.text((24, top - 38), f"单位: {y_unit}", fill=_MUTED, font=_font(18))

    # 网格与坐标刻度
    for t in range(6):
        v = vmin + y_span * t / 5
        y = py(v)
        draw.line([(left, y), (right, y)], fill=_GRID, width=1)
        label = _fmt_tick(v, y_span)
        draw.text((left - 12, y), label, fill=_MUTED, font=_font(17), anchor="rm")

    draw.line([(left, top), (left, bottom)], fill=_AXIS, width=2)
    draw.line([(left, bottom), (right, bottom)], fill=_AXIS, width=2)

    tick_step = 1 if n_pts <= 14 else 2
    for i in range(n_pts):
        x = px(i)
        draw.line([(x, bottom), (x, bottom + 6)], fill=_AXIS, width=1)
        if i % tick_step == 0 or i == n_pts - 1:
            lbl = x_labels[i][:10]
            draw.text((x, bottom + 22), lbl, fill=_MUTED, font=_font(16), anchor="ma")

    # 公差/参考线（虚线）
    for rl in ref_lines:
        try:
            rv = float(rl.get("value"))
        except (TypeError, ValueError):
            continue
        if not math.isfinite(rv) or rv < vmin or rv > vmax:
            continue
        y = py(rv)
        color = _hex_color(rl.get("color"), "#eab308")
        dash, gap = 16, 10
        x = left
        while x < right:
            draw.line([(x, y), (min(x + dash, right), y)], fill=color, width=2)
            x += dash + gap
        draw.text((right - 4, y - 6), str(rl.get("label") or f"{rv:g}"), fill=color, font=_font(15), anchor="rs")

    # 各条曲线折线与数据点
    default_palette = ["#ef4444", "#3b82f6", "#22c55e", "#d946ef", "#14b8a6", "#8b5cf6"]
    for si, s in enumerate(series):
        color = _hex_color(s.get("color"), default_palette[si % len(default_palette)])
        pts = s.get("points") or []
        coords: list[tuple[float, float]] = []
        for i in range(min(n_pts, len(pts))):
            v = pts[i]
            if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
                coords.append((px(i), py(float(v))))
        if len(coords) >= 2:
            draw.line(coords, fill=color, width=3, joint="curve")
        for cx, cy in coords:
            r = 4
            draw.ellipse((cx - r, cy - r, cx + r, cy + r), fill=color, outline=_BG, width=1)

    # 图例（底部自动换行）
    lx, ly = left, H - 68
    draw.text((lx, ly - 22), str(chart.get("x_title") or ""), fill=_MUTED, font=_font(16))
    for si, s in enumerate(series):
        color = _hex_color(s.get("color"), default_palette[si % len(default_palette)])
        name = str(s.get("name") or f"曲线{si + 1}")[:22]
        fnt = _font(18)
        bbox = draw.textbbox((0, 0), name, font=fnt)
        tw = bbox[2] - bbox[0]
        if lx + 38 + tw > right and lx > left:
            lx = left
            ly += 34
        draw.line([(lx, ly + 11), (lx + 28, ly + 11)], fill=color, width=4)
        draw.text((lx + 36, ly), name, fill=_TEXT, font=fnt)
        lx += 36 + tw + 28

    target.parent.mkdir(parents=True, exist_ok=True)
    img.save(str(target), format="PNG", optimize=True)
    size = target.stat().st_size
    return {
        "path": str(target.resolve()),
        "filename": target.name,
        "bytes": size,
        "width": W,
        "height": H,
        "kind": "chart",
        "title": title,
    }


def save_item_charts_png(charts: list[dict[str, Any]], sn: Any, base_dir: Path) -> list[dict[str, Any]]:
    """把一组曲线按 ``<SN>_01.png`` 命名写到 ``base_dir/chart_images/<SN>/`` 下并返回元数据列表。"""
    if not charts:
        return []
    out_dir = Path(base_dir) / "chart_images" / sn_file_stem(sn)
    out_dir.mkdir(parents=True, exist_ok=True)
    snaps: list[dict[str, Any]] = []
    for i, chart in enumerate(charts[:8], start=1):
        filename = f"{sn_file_stem(sn)}_{i:02d}.png"
        snaps.append(render_chart_png(chart, out_dir / filename))
    return snaps
