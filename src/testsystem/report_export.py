"""测试报告本地归档：正式测试结束后把报告自动存成本地 HTML 文件。

设置 ``report_save_dir`` 为空时关闭；相对路径按数据目录解析。文件按
「完成时间_产品型号_SN.html」命名（完成时间取报告的本地时间），存进保存目录下的
PASS / FAIL 子目录——合格与不合格都保存，重测同名时追加 -2、-3。文件自带样式、
离线可打开、可直接打印，供产线留档与追溯（库里 report_json 仍是最完整的原始数据）。
"""
from __future__ import annotations

import html
import json
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

# Windows 文件名非法字符与路径分隔符：产品型号 / SN 里混入时替换成下划线
_FILENAME_UNSAFE = re.compile(r'[\\/:*?"<>|\r\n\t]+')
_JSON_PREVIEW_LIMIT = 4000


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


def _esc(value: Any) -> str:
    return html.escape(_display(value))


def _json_block(value: Any) -> str:
    """断言 / 控制流明细的 <pre> 内容：JSON 缩进展示，异常大的截断防单文件失控。"""
    try:
        text = json.dumps(value, ensure_ascii=False, indent=2)
    except TypeError:
        text = str(value)
    if len(text) > _JSON_PREVIEW_LIMIT:
        text = text[:_JSON_PREVIEW_LIMIT] + "\n…（已截断，完整数据见系统内报告）"
    return html.escape(text)


def _print_lines(item: dict[str, Any]) -> str:
    """「打印变量」动作的输出：一行一条「显示名 = 值」，重试时注明第几次（与页面一致）。"""
    lines = []
    attempts = int(item.get("attempts") or 0)
    for entry in item.get("prints") or []:
        line = f"{entry.get('label')} = {entry.get('value')}"
        if attempts > 1 and entry.get("attempt"):
            line += f"（第 {entry.get('attempt')} 次）"
        lines.append(html.escape(str(line)))
    return "\n".join(lines)


#: 状态徽章样式：PASS 绿 / FAIL 红 / SKIP 灰
_BADGES = {
    "PASS": '<span class="badge pass">PASS</span>',
    "FAIL": '<span class="badge fail">FAIL</span>',
    "SKIP": '<span class="badge skip">SKIP</span>',
}


def _badge(status: Any, ok: bool | None = None) -> str:
    if ok is not None:
        status = "PASS" if ok else "FAIL"
    return _BADGES.get(str(status), f'<span class="badge skip">{html.escape(str(status or "—"))}</span>')


def _items_table(report: dict[str, Any]) -> str:
    rows = []
    for index, item in enumerate(report.get("items") or [], start=1):
        status = str(item.get("status") or "")
        detail_blocks = []
        message = str(item.get("message") or "")
        if message:
            detail_blocks.append(f'<div class="muted">{html.escape(message)}</div>')
        prints = _print_lines(item)
        if prints:
            detail_blocks.append(f"<pre class=\"print-lines\">{prints}</pre>")
        assertions = item.get("assertions")
        if assertions:
            detail_blocks.append(
                f'<details><summary>断言明细</summary><pre class="json">{_json_block(assertions)}</pre></details>'
            )
        rows.append(
            "<tr>"
            f"<td>{index}</td>"
            f"<td><div class=\"name\">{html.escape(str(item.get('name') or ''))}</div>"
            + ("".join(detail_blocks) or "")
            + "</td>"
            f"<td>{_esc(item.get('actual'))}</td>"
            f"<td>{_esc(item.get('expected'))}</td>"
            f"<td class=\"center\">{int(item.get('attempts') or 0)}</td>"
            f"<td class=\"center\">{'—' if status == 'SKIP' else _esc(_format_duration(item.get('duration_ms')))}</td>"
            f"<td class=\"center\">{_badge(status)}</td>"
            "</tr>"
        )
    return (
        "<table><thead><tr><th>#</th><th>测试项</th><th>实测</th><th>期望</th>"
        "<th>重试</th><th>耗时</th><th>结果</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
    )


def _controls_table(report: dict[str, Any]) -> str:
    rows = []
    for control in report.get("controls") or []:
        rows.append(
            "<tr>"
            f"<td>{html.escape(str(control.get('name') or ''))}</td>"
            f"<td>{html.escape(str(control.get('type') or ''))}</td>"
            f"<td class=\"muted\">{html.escape(str(control.get('path') or ''))}</td>"
            f"<td class=\"center\">{_badge(control.get('status'))}</td>"
            f"<td><details><summary>明细</summary><pre class=\"json\">{_json_block(control.get('details'))}</pre></details></td>"
            "</tr>"
        )
    return (
        "<h2>控制流执行记录</h2>"
        "<table><thead><tr><th>节点</th><th>类型</th><th>路径</th><th>结果</th><th>明细</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
    )


def _flash_table(report: dict[str, Any]) -> str:
    rows = []
    for record in report.get("flash_records") or []:
        firmware = record.get("firmware") or {}
        rows.append(
            "<tr>"
            f"<td><div class=\"name\">{html.escape(str(firmware.get('name') or ''))}</div>"
            f"<div class=\"muted mono\">{html.escape(str(firmware.get('sha256') or '')[:16])}…</div></td>"
            f"<td>{html.escape(str(firmware.get('version') or ''))}</td>"
            f"<td>{html.escape(str(record.get('backend') or ''))}</td>"
            f"<td class=\"center\">{_badge(None, bool(record.get('ok')))}"
            + (f"<div class=\"muted\">{html.escape(str(record.get('message') or ''))}</div>" if record.get("message") else "")
            + "</td>"
            f"<td class=\"center\">{_esc(_format_duration(record.get('duration_ms')))}</td>"
            f"<td>{_esc(_format_time(record.get('finished_at')))}</td>"
            "</tr>"
        )
    return (
        "<h2>固件烧录记录</h2>"
        "<table><thead><tr><th>固件</th><th>版本</th><th>后端</th><th>结果</th><th>耗时</th><th>完成时间</th></tr></thead>"
        f"<tbody>{''.join(rows)}</tbody></table>"
    )


def render_report_html(report: dict[str, Any]) -> str:
    """整份报告 → 自包含 HTML：离线可打开、可直接打印，结构对齐报告中心的详情弹窗。"""
    summary = report.get("summary") or {}
    passed = int(summary.get("passed") or 0)
    failed = int(summary.get("failed") or 0)
    skipped = int(summary.get("skipped") or 0)
    status = str(report.get("status") or "FAIL")
    ok = status == "PASS"
    script = report.get("script") or {}
    verdict = "合格" if ok else "不合格"
    stats = f"{passed} PASS / {failed} FAIL" + (f" / {skipped} SKIP" if skipped else "")
    skipped_note = f"；另有 {skipped} 项已屏蔽（不参与判定）" if skipped else ""

    def field(label: str, value: Any) -> str:
        return f"<div><span>{label}</span><strong>{_esc(value)}</strong></div>"

    body = f"""
<h1>生产测试报告</h1>
<div class="verdict {'pass' if ok else 'fail'}">
  {_badge(status)}<strong>{verdict}</strong>
  <span>共 {passed + failed} 项参与判定：{passed} 项通过，{failed} 项失败{skipped_note}</span>
</div>
<div class="summary">
  {field("报告编号", report.get("report_no"))}
  {field("产品 SN", report.get("sn"))}
  {field("产品型号", report.get("product_model"))}
  {field("工位 / 操作员", f"{report.get('station')} / {report.get('operator')}")}
  {field("测试流程", f"{script.get('name')} · v{script.get('version')}")}
  {field("开始时间", _format_time(report.get("started_at")))}
  {field("完成时间", _format_time(report.get("finished_at")))}
  {field("总耗时", _format_duration(report.get("duration_ms")))}
  {field("结果统计", stats)}
</div>
<h2>测试项与判定明细</h2>
{_items_table(report)}
"""
    if report.get("controls"):
        body += _controls_table(report)
    if report.get("flash_records"):
        body += _flash_table(report)
    generated = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")
    body += f'<footer>由测试系统自动保存于 {generated} · 编号 {html.escape(str(report.get("report_no") or ""))}</footer>'
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>测试报告 {html.escape(str(report.get("report_no") or ""))} · {html.escape(str(report.get("sn") or ""))}</title>
<style>
  :root {{ --pass: #16a34a; --fail: #dc2626; --line: #d4d4d8; --muted: #71717a; }}
  * {{ box-sizing: border-box; }}
  body {{ font-family: "Microsoft YaHei", "PingFang SC", system-ui, sans-serif; margin: 24px auto;
         max-width: 1080px; color: #18181b; font-size: 14px; line-height: 1.6; padding: 0 12px; }}
  h1 {{ font-size: 20px; margin: 0 0 12px; }}
  h2 {{ font-size: 15px; margin: 24px 0 8px; border-bottom: 1px solid var(--line); padding-bottom: 4px; }}
  .verdict {{ display: flex; align-items: center; gap: 10px; font-size: 15px; margin: 12px 0; }}
  .verdict.pass strong {{ color: var(--pass); }}
  .verdict.fail strong {{ color: var(--fail); }}
  .verdict span {{ color: var(--muted); font-size: 13px; }}
  .badge {{ display: inline-block; padding: 1px 10px; border-radius: 999px; font-weight: 600; font-size: 12px; }}
  .badge.pass {{ background: #dcfce7; color: var(--pass); }}
  .badge.fail {{ background: #fee2e2; color: var(--fail); }}
  .badge.skip {{ background: #e4e4e7; color: var(--muted); }}
  .notice {{ background: #fef2f2; border: 1px solid #fecaca; color: var(--fail); padding: 8px 12px; border-radius: 6px; margin: 12px 0; }}
  .summary {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: 4px 24px;
              border: 1px solid var(--line); border-radius: 8px; padding: 12px 16px; }}
  .summary span {{ display: block; color: var(--muted); font-size: 12px; }}
  .summary strong {{ font-weight: 600; word-break: break-all; }}
  table {{ width: 100%; border-collapse: collapse; margin-top: 8px; }}
  th, td {{ border: 1px solid var(--line); padding: 6px 10px; text-align: left; vertical-align: top; }}
  th {{ background: #f4f4f5; font-size: 12px; white-space: nowrap; }}
  td.center {{ text-align: center; }}
  .name {{ font-weight: 600; }}
  .muted {{ color: var(--muted); font-size: 12px; word-break: break-all; }}
  .mono {{ font-family: Consolas, monospace; }}
  pre {{ margin: 4px 0 0; white-space: pre-wrap; word-break: break-all; font-size: 12px;
         font-family: Consolas, monospace; }}
  pre.print-lines {{ color: #0f766e; }}
  details {{ margin-top: 4px; }}
  summary {{ cursor: pointer; color: #2563eb; font-size: 12px; }}
  footer {{ margin-top: 24px; color: var(--muted); font-size: 12px; border-top: 1px solid var(--line); padding-top: 8px; }}
  @media print {{ body {{ margin: 0; max-width: none; font-size: 12px; }} details {{ display: none; }}
                  summary {{ display: none; }} th, td {{ border-color: #999; }} }}
</style>
</head>
<body>
{body}
</body>
</html>"""


def save_report_local(database: Any, report_id: str) -> Path | None:
    """把一份已落库的报告写成本地 HTML 文件，返回文件路径；功能关闭（目录为空）或报告不存在返回 None。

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
        _local_stamp(report.get("finished_at") or row["finished_at"]),
        _filename_part(report.get("product_model")),
        _filename_part(report.get("sn")),
    ]
    base = "_".join(part for part in parts if part)
    path = target_dir / f"{base}.html"
    # 同一秒重测（或手工重跑归档）时文件已存在：追加序号，两份都保留
    suffix = 2
    while path.exists():
        path = target_dir / f"{base}-{suffix}.html"
        suffix += 1
    path.write_text(render_report_html(report), encoding="utf-8")
    return path
