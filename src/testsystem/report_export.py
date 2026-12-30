"""测试报告本地归档：正式测试结束后把报告自动存成本地 PDF 文件。

设置 ``report_save_dir`` 为空时关闭；相对路径按数据目录解析。文件按
「产品型号_SN_完成时间.pdf」命名（完成时间取报告的本地时间），存进保存目录下的
PASS / FAIL 子目录——合格与不合格都保存，同秒重测时追加 -2、-3。PDF 自带版式、
可直接打印，供产线留档与追溯（库里 report_json 仍是最完整的原始数据）。

PDF 用 reportlab 生成：中文优先用系统字体（Windows 微软雅黑 / Linux Noto Sans CJK，
字形嵌入文件、任何查看器都正常），都没有时退回 reportlab 内置的 STSong-Light CID
字体（不嵌字库，由查看器替换，跨平台兜底）。
"""
from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timezone
from pathlib import Path
from typing import Any

from .report_item_format import (
    format_item_expected,
    format_report_actual,
    item_print_sections,
    summarize_assertions,
)

# Windows 文件名非法字符与路径分隔符：产品型号 / SN 里混入时替换成下划线
_FILENAME_UNSAFE = re.compile(r'[\\/:*?"<>|\r\n\t]+')
#: 断言 / 控制流明细进 PDF 的 JSON 上限：明细太长会把版面撑爆，截断并注明完整数据在系统里
_JSON_PREVIEW_LIMIT = 1200
#: 结果 →（显示文本, 颜色）: PASS 绿 / FAIL 红 / SKIP 灰
_STATUS_COLORS = {
    "PASS": ("PASS", "#16a34a"),
    "FAIL": ("FAIL", "#dc2626"),
    "SKIP": ("SKIP", "#71717a"),
}

_FONT_KEY: tuple[str, str] | None = None


def _filename_part(value: Any) -> str:
    """文件名分段：非法字符替换成下划线，空段返回空串（拼名时跳过）。"""
    return _FILENAME_UNSAFE.sub("_", str(value or "").strip())


def _parse_time(value: Any) -> datetime | None:
    """ISO 时间戳 → datetime；库里时间统一是 UTC（Z 后缀），解析失败返回 None。"""
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None


def _local_stamp(value: Any) -> str:
    """报告完成时间 → 本地时间戳文本（文件名用）：凌晨测的机器不该落到前一天的文件夹里。"""
    parsed = _parse_time(value)
    if parsed is None:
        parsed = datetime.now(UTC)
    return parsed.astimezone().strftime("%Y%m%d_%H%M%S")


def _format_time(value: Any) -> str:
    parsed = _parse_time(value)
    if parsed is None:
        return str(value or "—")
    return parsed.astimezone().strftime("%Y-%m-%d %H:%M:%S")


def _format_duration(value: Any) -> str:
    ms = int(value or 0)
    return f"{ms} ms" if ms < 1000 else f"{ms / 1000:.2f} s"


def _display(value: Any) -> str:
    """实测 / 期望值的展示：空值显示 —，对象转 JSON（与页面 displayValue 同一套）。"""
    if value is None or value == "":
        return "—"
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _print_lines(item: dict[str, Any]) -> str:
    """「打印变量」动作的输出：一行一条「显示名 = 值」，重试时注明第几次（曲线图条目除外）。"""
    lines = []
    attempts = int(item.get("attempts") or 0)
    for entry in item.get("prints") or []:
        if entry.get("label") in ("__item_chart__", "误差曲线图"):
            continue  # 曲线 JSON 与图片条目单独以曲线图区块呈现，明细打印区不重复刷屏
        line = f"{entry.get('label')} = {entry.get('value')}"
        if attempts > 1 and entry.get("attempt"):
            line += f"（第 {entry.get('attempt')} 次）"
        lines.append(str(line))
    return "\n".join(lines)


def _json_preview(value: Any) -> str:
    try:
        text = json.dumps(value, ensure_ascii=False, indent=1)
    except TypeError:
        text = str(value)
    if len(text) > _JSON_PREVIEW_LIMIT:
        text = text[:_JSON_PREVIEW_LIMIT] + " …（已截断，完整数据见系统内报告）"
    return text


def _register_chinese_fonts() -> tuple[str, str]:
    """注册中文字体，返回（常规、粗体）字体名；只注册一次，结果进程内缓存。

    候选按优先级：Windows 微软雅黑（含粗体）→ Linux Noto Sans CJK → reportlab 内置
    STSong-Light CID 字体。CID 字体不嵌字库，靠查看器替换，是装不上系统字体时的兜底。
    """
    global _FONT_KEY
    if _FONT_KEY is not None:
        return _FONT_KEY
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.cidfonts import UnicodeCIDFont
    from reportlab.pdfbase.ttfonts import TTFont

    candidates = [
        ("MSYaHei", "C:/Windows/Fonts/msyh.ttc", 0, False),
        ("MSYaHeiBold", "C:/Windows/Fonts/msyhbd.ttc", 0, True),
        ("NotoSansCJK", "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", 0, False),
        ("NotoSansCJKBold", "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc", 0, True),
    ]
    regular = bold = ""
    for name, path, index, is_bold in candidates:
        file = Path(path)
        if not file.exists():
            continue
        try:
            pdfmetrics.registerFont(TTFont(name, str(file), subfontIndex=index))
        except Exception:  # noqa: BLE001 - 单个字体坏了就跳过，别把归档弄挂
            continue
        if is_bold and not bold:
            bold = name
        elif not is_bold and not regular:
            regular = name
    if not regular:
        pdfmetrics.registerFont(UnicodeCIDFont("STSong-Light"))
        regular = bold = "STSong-Light"
    if not bold:
        bold = regular
    # Paragraph 里的 <b> 标记按字体族解析：常规/粗体都登记进族里（缺粗体时映射到常规）
    pdfmetrics.registerFontFamily(regular, normal=regular, bold=bold, italic=regular, boldItalic=bold)
    _FONT_KEY = (regular, bold)
    return _FONT_KEY


def render_report_pdf(report: dict[str, Any]) -> bytes:
    """整份报告 → PDF 字节流：判定、汇总、测试项明细、控制流与烧录记录，A4 可直接打印。"""
    from io import BytesIO

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    regular, bold = _register_chinese_fonts()
    muted = colors.Color(0.44, 0.44, 0.48)
    line = colors.Color(0.83, 0.83, 0.85)
    head_bg = colors.Color(0.957, 0.957, 0.961)

    title_style = ParagraphStyle("title", fontName=bold, fontSize=16, leading=20, spaceAfter=2)
    verdict_style = ParagraphStyle("verdict", fontName=regular, fontSize=11, leading=16, spaceAfter=6)
    heading_style = ParagraphStyle(
        "heading", fontName=bold, fontSize=11, leading=15, spaceBefore=10, spaceAfter=4,
    )
    cell_style = ParagraphStyle("cell", fontName=regular, fontSize=8.5, leading=12)
    cell_label = ParagraphStyle("cellLabel", fontName=regular, fontSize=8.5, leading=12, textColor=muted)

    def esc(value: Any) -> str:
        from xml.sax.saxutils import escape

        return escape(_display(value))

    def paragraph_cell(parts: list[str], style: ParagraphStyle = cell_style) -> Paragraph:
        return Paragraph("<br/>".join(part for part in parts if part), style)

    summary = report.get("summary") or {}
    passed = int(summary.get("passed") or 0)
    failed = int(summary.get("failed") or 0)
    skipped = int(summary.get("skipped") or 0)
    status = str(report.get("status") or "FAIL")
    ok = status == "PASS"
    verdict_text, verdict_color = ("合格", "#16a34a") if ok else ("不合格", "#dc2626")
    script = report.get("script") or {}
    report_no = str(report.get("report_no") or "")
    stats = f"{passed} PASS / {failed} FAIL" + (f" / {skipped} SKIP" if skipped else "")
    skipped_note = f"；另有 {skipped} 项已屏蔽（不参与判定）" if skipped else ""
    verdict_line = (
        f'<font color="{verdict_color}"><b>{status}</b> {verdict_text}</font>'
        f'<font color="#71717a">　共 {passed + failed} 项参与判定：{passed} 项通过，{failed} 项失败{skipped_note}</font>'
    )

    story: list = [
        Paragraph("生产测试报告", title_style),
        Paragraph(verdict_line, verdict_style),
        Spacer(1, 2),
    ]

    info_rows = [
        ["报告编号", esc(report.get("report_no")), "产品 SN", esc(report.get("sn"))],
        ["产品型号", esc(report.get("product_model")), "工位 / 操作员", f"{esc(report.get('station'))} / {esc(report.get('operator'))}"],
        ["测试流程", f"{esc(script.get('name'))} · v{esc(script.get('version'))}", "结果统计", esc(stats)],
        ["开始时间", esc(_format_time(report.get("started_at"))), "完成时间", esc(_format_time(report.get("finished_at")))],
        ["总耗时", esc(_format_duration(report.get("duration_ms"))), "", ""],
    ]
    info_data = []
    for row in info_rows:
        cells = []
        for label, value in zip(row[::2], row[1::2]):
            cells += [Paragraph(f"<b>{label}</b>", cell_label), Paragraph(str(value), cell_style)]
        info_data.append(cells)
    info_table = Table(info_data, colWidths=[52, 199, 52, 199], splitInRow=1, hAlign="LEFT")
    info_table.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.5, line),
        ("BACKGROUND", (0, 0), (0, -1), head_bg),
        ("BACKGROUND", (2, 0), (2, -1), head_bg),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
    ]))
    story += [info_table]

    # ---- 测试项明细 ----
    items = report.get("items") or []
    item_style = TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.5, line),
        ("BACKGROUND", (0, 0), (-1, 0), head_bg),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
    ])
    item_rows = [[
        Paragraph("<b>#</b>", cell_label), Paragraph("<b>测试项</b>", cell_label),
        Paragraph("<b>实测</b>", cell_label), Paragraph("<b>期望</b>", cell_label),
        Paragraph("<b>重试</b>", cell_label), Paragraph("<b>耗时</b>", cell_label),
        Paragraph("<b>结果</b>", cell_label),
    ]]
    for index, item in enumerate(items, start=1):
        status_text = str(item.get("status") or "")
        parts = [f"<b>{esc(item.get('name'))}</b>"]
        if item.get("message"):
            parts.append(f'<font color="#71717a">{esc(item.get("message"))}</font>')
        for kind, title, block_lines in item_print_sections(item):
            if kind == "summary":
                body = "<br/>".join(esc(line) for line in block_lines)
                parts.append(f'<font color="#0f766e"><b>{esc(title)}</b><br/>{body}</font>')
            elif kind == "normal":
                parts.append(f'<font color="#0f766e">{esc(block_lines[0])}</font>')
            elif kind == "points":
                body = "<br/>".join(esc(line) for line in block_lines)
                parts.append(f'<font size="8" color="#115e59"><b>{esc(title)}</b><br/>{body}</font>')
            else:
                body = "<br/>".join(esc(line) for line in block_lines)
                parts.append(f'<font size="7" color="#71717a">{esc(title)}<br/>{body}</font>')
        assertion_lines = summarize_assertions(item.get("assertions"))
        if assertion_lines:
            body = "<br/>".join(esc(line) for line in assertion_lines)
            parts.append(f'<font size="7" color="#4b5563"><b>断言判定（共 {len(item.get("assertions") or [])} 条）</b><br/>{body}</font>')
        badge_text, badge_color = _STATUS_COLORS.get(status_text, (status_text or "—", "#71717a"))
        item_rows.append([
            Paragraph(str(index), cell_style),
            paragraph_cell(parts),
            Paragraph(esc(format_report_actual(item.get("actual"))), cell_style),
            Paragraph(esc(format_item_expected(item) or "—"), cell_style),
            Paragraph(str(int(item.get("attempts") or 0)), cell_style),
            Paragraph("—" if status_text == "SKIP" else esc(_format_duration(item.get("duration_ms"))), cell_style),
            Paragraph(f'<font color="{badge_color}"><b>{esc(badge_text)}</b></font>', cell_style),
        ])
    items_table = Table(
        item_rows,
        colWidths=[20, 216, 68, 68, 26, 53, 52],
        repeatRows=1,
        splitInRow=1,  # 单个测量项的逐点打印就可能超过一整页。
        hAlign="LEFT",
    )
    items_table.setStyle(item_style)
    story += [Paragraph("测试项与判定明细", heading_style), items_table]

    # ---- 测试曲线图（按 SN 命名的 PNG 曲线图直接嵌入本地 PDF 报告）----
    from reportlab.platypus import Image as RLImage, KeepTogether

    chart_snaps: list[tuple[str, dict[str, Any]]] = []
    for item in items:
        for entry in item.get("prints") or []:
            if not isinstance(entry, dict) or entry.get("label") != "误差曲线图":
                continue
            snap = entry.get("snapshot")
            if isinstance(snap, dict) and snap.get("path"):
                chart_snaps.append((str(item.get("name") or ""), snap))
    if chart_snaps:
        story.append(Paragraph("测试误差曲线图", heading_style))
        max_w = A4[0] - 28 * mm
        max_h = 115 * mm
        for item_name, snap in chart_snaps:
            p = Path(str(snap["path"]))
            if not p.is_file():
                continue
            w_px = float(snap.get("width") or 1500)
            h_px = float(snap.get("height") or 860)
            w = max_w
            h = w * h_px / w_px
            if h > max_h:
                h = max_h
                w = h * w_px / h_px
            caption = Paragraph(f"{esc(item_name)} · {esc(snap.get('title') or p.name)}", cell_style)
            story.append(KeepTogether([
                caption, Spacer(1, 4), RLImage(str(p), width=w, height=h), Spacer(1, 10),
            ]))

    # ---- 控制流执行记录 ----
    controls = report.get("controls") or []
    if controls:
        control_rows = [[
            Paragraph("<b>节点</b>", cell_label), Paragraph("<b>类型</b>", cell_label),
            Paragraph("<b>路径</b>", cell_label), Paragraph("<b>结果</b>", cell_label),
            Paragraph("<b>明细</b>", cell_label),
        ]]
        for control in controls:
            badge_text, badge_color = _STATUS_COLORS.get(str(control.get("status") or ""), ("—", "#71717a"))
            control_rows.append([
                Paragraph(esc(control.get("name")), cell_style),
                Paragraph(esc(control.get("type")), cell_style),
                Paragraph(esc(control.get("path")), cell_style),
                Paragraph(f'<font color="{badge_color}"><b>{esc(badge_text)}</b></font>', cell_style),
                Paragraph(f'<font size="7">{esc(_json_preview(control.get("details")))}</font>', cell_style),
            ])
        control_table = Table(control_rows, colWidths=[95, 68, 108, 45, 187], repeatRows=1, splitInRow=1, hAlign="LEFT")
        control_table.setStyle(item_style)
        story += [Paragraph("控制流执行记录", heading_style), control_table]

    # ---- 固件烧录记录 ----
    flash_records = report.get("flash_records") or []
    if flash_records:
        flash_rows = [[
            Paragraph("<b>固件</b>", cell_label), Paragraph("<b>版本</b>", cell_label),
            Paragraph("<b>后端</b>", cell_label), Paragraph("<b>结果</b>", cell_label),
            Paragraph("<b>耗时</b>", cell_label), Paragraph("<b>完成时间</b>", cell_label),
        ]]
        for record in flash_records:
            firmware = record.get("firmware") or {}
            sha = str(firmware.get("sha256") or "")
            ok_flash = bool(record.get("ok"))
            badge_color = "#16a34a" if ok_flash else "#dc2626"
            flash_rows.append([
                paragraph_cell([
                    f"<b>{esc(firmware.get('name'))}</b>",
                    f'<font size="7" color="#71717a">{esc(sha[:16])}…</font>' if sha else "",
                ]),
                Paragraph(esc(firmware.get("version")), cell_style),
                Paragraph(esc(record.get("backend")), cell_style),
                Paragraph(f'<font color="{badge_color}"><b>{"PASS" if ok_flash else "FAIL"}</b></font>', cell_style),
                Paragraph(esc(_format_duration(record.get("duration_ms"))), cell_style),
                Paragraph(esc(_format_time(record.get("finished_at"))), cell_style),
            ])
        flash_table = Table(flash_rows, colWidths=[128, 68, 68, 45, 58, 136], repeatRows=1, splitInRow=1, hAlign="LEFT")
        flash_table.setStyle(item_style)
        story += [Paragraph("固件烧录记录", heading_style), flash_table]

    generated = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")

    def footer(canvas, doc) -> None:  # noqa: ARG001 - platypus 回调签名
        canvas.saveState()
        canvas.setFont(regular, 7)
        canvas.setFillColor(muted)
        canvas.drawString(14 * mm, 10 * mm, f"由测试系统自动保存于 {generated} · 编号 {report_no}")
        canvas.drawRightString(A4[0] - 14 * mm, 10 * mm, f"第 {canvas.getPageNumber()} 页")
        canvas.restoreState()

    buffer = BytesIO()
    document = SimpleDocTemplate(
        buffer,
        pagesize=A4,
        leftMargin=14 * mm,
        rightMargin=14 * mm,
        topMargin=12 * mm,
        bottomMargin=18 * mm,
        title=f"测试报告 {report_no}",
        author="testsystem",
    )
    document.build(story, onFirstPage=footer, onLaterPages=footer)
    return buffer.getvalue()


def save_report_local(database: Any, report_id: str) -> Path | None:
    """把一份已落库的报告写成本地 PDF 文件，返回文件路径；功能关闭（目录为空）或报告不存在返回 None。

    写盘失败由调用方兜底（executor 只记日志）：目录不可写不能影响产线下一台测试。
    """
    setting = str(database.setting("report_save_dir", "") or "").strip()
    if not setting:
        return None
    row = database.one("SELECT report_json, finished_at FROM reports WHERE id = ?", (report_id,))
    if row is None:
        return None
    report = json.loads(row["report_json"])
    root = Path(setting)
    if not root.is_absolute():
        # 相对路径按数据目录解析：源码运行 / 打包版的工作目录不同，跟数据库放一起最稳
        root = Path(database.path).parent / root
    # 合格与不合格都保存，分 PASS / FAIL 子目录方便产线按结果归档浏览
    target_dir = root / ("PASS" if report.get("status") == "PASS" else "FAIL")
    target_dir.mkdir(parents=True, exist_ok=True)
    parts = [
        _filename_part(report.get("product_model")),
        _filename_part(report.get("sn")),
        _local_stamp(report.get("finished_at") or row["finished_at"]),
    ]
    base = "_".join(part for part in parts if part)
    path = target_dir / f"{base}.pdf"
    # 同一秒重测（或手工重跑归档）时文件已存在：追加序号，两份都保留
    suffix = 2
    while path.exists():
        path = target_dir / f"{base}-{suffix}.pdf"
        suffix += 1
    path.write_bytes(render_report_pdf(report))
    return path
