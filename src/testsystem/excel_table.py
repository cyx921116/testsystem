"""通用 Excel 表格块写入操作（write_excel）：支持合并单元格、样式与分块增量写入同一工作簿。

纯电脑侧文件写入，不与任何机器动作耦合。流程可通过 `${数组变量}` 在 rows 里直接引用整行或整段数组
（row 元素若本身是数组会按一层展开成连续单元格），多测试项写同一个文件的相邻行块即可拼出完整报表。
"""
from __future__ import annotations

import io
import re
from pathlib import Path
from typing import Any

class ExcelTableError(ValueError):
    """write_excel 参数或写文件错误（调用方转换为 ExcelTableError）。"""

_CELL_REF_RE = re.compile(r"^[A-Za-z]{1,3}[1-9]\d*$")
_RANGE_RE = re.compile(r"^[A-Za-z]{1,3}[1-9]\d*:[A-Za-z]{1,3}[1-9]\d*$")
_SHEET_BAD_RE = re.compile(r"[\\/\?\*\[\]:]")
_COL_LETTER_RE = re.compile(r"^[A-Za-z]{1,3}$")


def _safe_sheet_name(raw: Any) -> str:
    name = str(raw or "Sheet1").strip()[:31]
    if not name or _SHEET_BAD_RE.search(name):
        raise ExcelTableError(f"write_excel 的 sheet 名称不合法：{raw!r}")
    return name


def _flatten_row(row: Any) -> list[Any]:
    if not isinstance(row, (list, tuple)):
        raise ExcelTableError("write_excel 的 rows 每行必须是数组")
    out: list[Any] = []
    for cell in row:
        if isinstance(cell, (list, tuple)):
            out.extend(cell)
        else:
            out.append(cell)
    return out


def write_excel_file(params: dict[str, Any], base_dir: Path) -> dict[str, Any]:
    try:
        import openpyxl
        from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
        from openpyxl.utils import column_index_from_string, get_column_letter
    except ImportError as exc:  # pragma: no cover - 项目已依赖 openpyxl
        raise ExcelTableError(f"服务器缺少 openpyxl，无法生成 Excel：{exc}") from exc

    params = dict(params or {})
    rel = str(params.get("path") or "table.xlsx").strip().replace("\\", "/")
    if not rel or rel.startswith("/") or re.match(r"^[A-Za-z]:", rel) or ".." in rel.split("/"):
        raise ExcelTableError(f"write_excel 路径不合法（仅允许导出目录内相对路径 .xlsx）：{rel!r}")
    if not rel.lower().endswith(".xlsx"):
        raise ExcelTableError(f"write_excel 文件名必须以 .xlsx 结尾：{rel}")
    root = base_dir.resolve()
    target = (root / rel).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        raise ExcelTableError(f"write_excel 路径越界（必须在 {root} 内）") from None

    sheet_name = _safe_sheet_name(params.get("sheet"))
    start_row = int(params.get("start_row") or 1)
    start_col = int(params.get("start_col") or 1)
    if start_row < 1 or start_col < 1 or start_row > 100000 or start_col > 1000:
        raise ExcelTableError("write_excel 的 start_row / start_col 超出允许范围")
    raw_rows = params.get("rows")
    if not isinstance(raw_rows, list) or not raw_rows:
        raise ExcelTableError("write_excel 的 rows 必须是非空二维数组")
    rows = [_flatten_row(r) for r in raw_rows]

    merges: list[str] = []
    for item in params.get("merges") or []:
        text = str(item).strip().upper()
        if not _RANGE_RE.fullmatch(text):
            raise ExcelTableError(f"write_excel 合并区域格式不正确：{item!r}（示例 D3:F3）")
        merges.append(text)

    widths: dict[str, float] = {}
    for key, val in (params.get("widths") or {}).items():
        letter = str(key).strip().upper()
        if not _COL_LETTER_RE.fullmatch(letter):
            raise ExcelTableError(f"write_excel widths 列名不合法：{key!r}")
        width_val = float(val)
        if 2 <= width_val <= 120:
            widths[letter] = width_val

    bold_rel_rows = params.get("bold_rows")
    if not isinstance(bold_rel_rows, list):
        bold_rel_rows = [0]
    bold_rel_set = {int(i) for i in bold_rel_rows}
    blue_cols: set[int] = set()
    for c in params.get("blue_cols") or []:
        blue_cols.add(column_index_from_string(str(c).strip().upper()))
    num_fmt = str(params.get("number_format") or "0.0000")
    title_row = int(params.get("title_row") or 0)
    max_row_limit = int(params.get("max_rows") or 2000)
    for r_idx in range(len(rows)):
        abs_row = start_row + r_idx
        if abs_row > max_row_limit and params.get("trim_rows", True):
            raise ExcelTableError(f"write_excel 写入行数超出单块上限（超过 {max_row_limit} 行），请分块写入")

    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        if target.exists():
            wb = openpyxl.load_workbook(target)
        else:
            wb = openpyxl.Workbook()
        if sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
        else:
            if target.exists():
                ws = wb.create_sheet(sheet_name)
            else:
                ws = wb.active
                ws.title = sheet_name

        from openpyxl.cell.cell import MergedCell

        clear_range = str(params.get("clear_range") or "").strip().upper()
        if clear_range:
            from openpyxl.utils.cell import range_boundaries

            if not _RANGE_RE.fullmatch(clear_range):
                raise ExcelTableError(f"write_excel clear_range 格式不正确：{clear_range!r}（示例 A1:AD30）")
            min_c, min_r, max_c, max_r = range_boundaries(clear_range)
            if (max_r - min_r + 1) * (max_c - min_c + 1) > 20000 or max_r > 100000:
                raise ExcelTableError("write_excel clear_range 范围过大（最多 20000 格）")
            for existing in list(ws.merged_cells.ranges):
                if not (
                    existing.max_col < min_c or existing.min_col > max_c
                    or existing.max_row < min_r or existing.min_row > max_r
                ):
                    ws.unmerge_cells(str(existing))
            for rr in range(min_r, max_r + 1):
                for cc in range(min_c, max_c + 1):
                    ws.cell(row=rr, column=cc).value = None

        thin = Side(style="thin", color="FF9CA3AF")
        border = Border(left=thin, right=thin, top=thin, bottom=thin)
        align = Alignment(horizontal="center", vertical="center", wrap_text=True)
        header_fill = PatternFill("solid", fgColor="FFF5F8FC")

        max_col_touched = start_col
        for r_offset, row_vals in enumerate(rows):
            abs_row = start_row + r_offset
            is_bold = r_offset in bold_rel_set
            is_title = abs_row == title_row and title_row > 0
            for c_offset, val in enumerate(row_vals):
                abs_col = start_col + c_offset
                max_col_touched = max(max_col_touched, abs_col)
                if val is None:
                    continue  # None = 不改动该格（用于合并区域非左上角占位）
                cell = ws.cell(row=abs_row, column=abs_col)
                if isinstance(cell, MergedCell):
                    continue
                cell.value = val
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    cell.number_format = num_fmt if isinstance(val, float) else "0.##"
                font_color = "FF4874CB" if (abs_col in blue_cols and is_bold) else "FF111827"
                cell.font = Font(
                    name="宋体",
                    size=26 if is_title else (11 if is_bold else 10),
                    bold=is_bold or is_title,
                    color=font_color,
                )
                cell.alignment = align
                cell.border = border
                if is_bold and not is_title:
                    cell.fill = header_fill
            if is_title:
                ws.row_dimensions[abs_row].height = 46
            elif is_bold:
                ws.row_dimensions[abs_row].height = max(ws.row_dimensions[abs_row].height or 0, 28)

        for rng in merges:
            # 已有重叠合并先拆开再合并，重复执行同一块写入也幂等
            for existing in list(ws.merged_cells.ranges):
                if existing.coord == rng:
                    ws.unmerge_cells(str(existing))
            try:
                ws.merge_cells(rng)
            except Exception as exc:  # noqa: BLE001
                raise ExcelTableError(f"write_excel 合并单元格 {rng} 失败：{exc}") from exc
            # 给合并区补边框，保证打印预览边框连续
            m = re.match(r"^([A-Z]+)(\d+):([A-Z]+)(\d+)$", rng)
            if m:
                c1, r1 = column_index_from_string(m.group(1)), int(m.group(2))
                c2, r2 = column_index_from_string(m.group(3)), int(m.group(4))
                for rr in range(min(r1, r2), max(r1, r2) + 1):
                    for cc in range(min(c1, c2), max(c1, c2) + 1):
                        ws.cell(row=rr, column=cc).border = border

        for letter, w in widths.items():
            ws.column_dimensions[letter].width = w
        for cc in range(start_col, max_col_touched + 1):
            letter = get_column_letter(cc)
            if letter not in widths:
                ws.column_dimensions[letter].width = 10.5

        raw_charts = params.get("line_charts")
        if not isinstance(raw_charts, list):
            raw_charts = [params["line_chart"]] if isinstance(params.get("line_chart"), dict) else []
        if raw_charts:
            from openpyxl.chart import LineChart, Reference, Series
            from openpyxl.utils.cell import range_boundaries

            # 同一块重跑时先清掉本表旧图表，避免重测叠加多张相同曲线图
            ws._charts = []

            def make_ref(rng_text: Any):
                text = str(rng_text or "").replace("$", "").strip()
                if "!" in text:
                    sheet_part, text = text.split("!", 1)
                    ref_ws = wb[sheet_part.strip("'\"")]
                else:
                    ref_ws = ws
                min_c, min_r, max_c, max_r = range_boundaries(text)
                return Reference(ref_ws, min_col=min_c, min_row=min_r, max_col=max_c, max_row=max_r)

            for c_idx, c_spec in enumerate(raw_charts[:4]):
                if not isinstance(c_spec, dict):
                    raise ExcelTableError("write_excel 的 line_chart 必须是对象")
                anchor = str(c_spec.get("anchor") or "B2").strip().upper()
                if not _CELL_REF_RE.fullmatch(anchor):
                    raise ExcelTableError(f"write_excel line_chart.anchor 单元格引用不合法：{anchor!r}")
                chart = LineChart()
                chart.title = str(c_spec.get("title") or "误差曲线")
                chart.y_axis.title = str(c_spec.get("y_title") or "")
                chart.x_axis.title = str(c_spec.get("x_title") or "")
                chart.y_axis.delete = False
                chart.x_axis.delete = False
                chart.width = float(c_spec.get("width") or 28)
                chart.height = float(c_spec.get("height") or 14)
                chart.style = 2
                cats = c_spec.get("categories")
                series_specs = c_spec.get("series") if isinstance(c_spec.get("series"), list) else []
                if cats:
                    chart.set_categories(make_ref(cats))
                for s_idx, s_spec in enumerate(series_specs[:16]):
                    if not isinstance(s_spec, dict):
                        continue
                    ref = make_ref(s_spec.get("range"))
                    ser = Series(ref, title=str(s_spec.get("title") or f"系列{s_idx + 1}"))
                    ser.smooth = False
                    color = str(s_spec.get("color") or "").lstrip("#")
                    if len(color) == 6:
                        try:
                            ser.graphicalProperties.line.solidFill = color
                            ser.graphicalProperties.line.width = 22000
                        except Exception:  # noqa: BLE001
                            pass
                    chart.series.append(ser)
                # 单独设置一次横轴分类，保证 Series 手动追加后 categories 仍生效
                if cats:
                    chart.set_categories(make_ref(cats))
                ws.add_chart(chart, anchor)

        buf = io.BytesIO()
        wb.save(buf)
        target.write_bytes(buf.getvalue())
    except ExcelTableError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ExcelTableError(f"write_excel 生成 Excel 失败（文件可能被 Excel 打开占用）：{exc}") from exc

    return {"path": str(target), "bytes": target.stat().st_size, "sheet": sheet_name, "rows": len(rows)}
