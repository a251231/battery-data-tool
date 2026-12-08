"""Offline XLSX export: one batch, one workbook, one worksheet per test."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import tempfile

from openpyxl import Workbook
from openpyxl.comments import Comment
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from neware_columns import selected_columns
from battery_schema import profile, available_columns, display_values
from replicate_summary import summarize_replicates


def _shorten(text: str, limit: int) -> str:
    # Excel's limit is measured in UTF-16 code units; do not split an emoji.
    return text.encode("utf-16-le")[:limit * 2].decode("utf-16-le", errors="ignore")


def worksheet_name(name: str, used: set[str]) -> str:
    base = re.sub(r"[\[\]:*?/\\\x00-\x1f]", "_", str(name)).strip().strip("'") or "测试数据"
    if base.casefold() == "history":
        base += "_"
    candidate = _shorten(base, 31).rstrip("'")
    counter = 2
    while candidate.casefold() in used:
        suffix = f" ({counter})"
        candidate = _shorten(base, 31 - len(suffix)).rstrip("'") + suffix
        counter += 1
    used.add(candidate.casefold())
    return candidate


def _display_width(text: str) -> int:
    return sum(2 if ord(ch) > 127 else 1 for ch in str(text))


def _round_cell(value: float | None, precision: int) -> float | None:
    if value is None:
        return None
    return round(float(value), precision)


def _write_replicate_sheet(workbook: Workbook, summaries: list[dict], used: set[str]) -> str:
    name = worksheet_name("平行样汇总", used)
    sheet = workbook.create_sheet(name)
    sheet.sheet_properties.tabColor = "244568"
    sheet.sheet_format.defaultRowHeight = 20
    sheet.sheet_view.showGridLines = False

    title_font = Font(name="Microsoft YaHei", size=11, bold=True, color="172B4D")
    note_font = Font(name="Microsoft YaHei", size=9, color="5B6B82")
    header_font = Font(name="Microsoft YaHei", size=10, bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="244568")
    header_border = Border(right=Side(style="thin", color="FFFFFF"))
    data_font = Font(name="Microsoft YaHei", size=10, color="172B4D")
    dropped_font = Font(name="Microsoft YaHei", size=10, color="8A94A6")
    dropped_fill = PatternFill("solid", fgColor="F5F7FA")
    mean_font = Font(name="Microsoft YaHei", size=10, bold=True, color="172B4D")
    mean_fill = PatternFill("solid", fgColor="E8F1FC")
    all_mean_fill = PatternFill("solid", fgColor="F8FAFC")
    align_left = Alignment(horizontal="left", vertical="center")
    align_center = Alignment(horizontal="center", vertical="center")
    align_right = Alignment(horizontal="right", vertical="center")

    col_widths: dict[int, int] = {}

    def _track_width(col_idx: int, value) -> None:
        if value is None:
            return
        w = _display_width(str(value)) + 4
        if w > col_widths.get(col_idx, 0):
            col_widths[col_idx] = w

    row_cursor = 1
    for g_idx, group in enumerate(summaries):
        if g_idx > 0:
            row_cursor += 2
        unit = group["unit"]
        cap_prec = 4 if group["capacity_basis"] == "absolute" else 2
        cap_fmt = "0." + "0" * cap_prec
        pct_fmt = "0.00"
        mass_fmt = "0.000"
        has_c2 = bool(group.get("has_cycle2"))

        title_cell = sheet.cell(
            row=row_cursor, column=1,
            value=f"平行样组：{group['group']}（共 {group['total_channels']} 通道，保留 {group['kept_channels']} 通道；单位：{unit}）",
        )
        title_cell.font = title_font
        title_cell.alignment = align_left
        sheet.row_dimensions[row_cursor].height = 24
        row_cursor += 1

        note_cell = sheet.cell(row=row_cursor, column=1, value=f"统计规则：{group['trim_rule']}")
        note_cell.font = note_font
        note_cell.alignment = align_left
        row_cursor += 1

        headers = [
            "通道 / 汇总项", "状态", "质量(mg)",
            f"首圈充电({unit})", f"首圈主放电(不含补放,{unit})", f"首圈补放({unit})",
            "首圈主放电效率(%)", f"首圈总放电({unit})", "首圈总效率(%)", "首圈3.2V平台(%)",
        ]
        fmts = [None, None, mass_fmt, cap_fmt, cap_fmt, cap_fmt, pct_fmt, cap_fmt, pct_fmt, pct_fmt]
        if has_c2:
            headers += [
                f"第2圈充电({unit})", f"第2圈主放电({unit})", "第2圈主放电效率(%)", "第2圈3.2V平台(%)",
            ]
            fmts += [cap_fmt, cap_fmt, pct_fmt, pct_fmt]

        for col_idx, text in enumerate(headers, 1):
            c = sheet.cell(row=row_cursor, column=col_idx, value=text)
            c.font = header_font
            c.fill = header_fill
            c.border = header_border
            c.alignment = align_center
            _track_width(col_idx, text)
        sheet.row_dimensions[row_cursor].height = 26
        row_cursor += 1

        def _metric_values(item_c1: dict, item_c2: dict | None) -> list[float | None]:
            vals = [
                _round_cell(item_c1["charge"], cap_prec),
                _round_cell(item_c1["main_discharge"], cap_prec),
                _round_cell(item_c1["supplement_discharge"], cap_prec),
                _round_cell(item_c1["main_efficiency"], 2),
                _round_cell(item_c1["total_discharge"], cap_prec),
                _round_cell(item_c1["total_efficiency"], 2),
                _round_cell(item_c1["ratio_3p2v"], 2),
            ]
            if has_c2:
                c2 = item_c2 or {}
                vals += [
                    _round_cell(c2.get("charge"), cap_prec),
                    _round_cell(c2.get("main_discharge"), cap_prec),
                    _round_cell(c2.get("main_efficiency"), 2),
                    _round_cell(c2.get("ratio_3p2v"), 2),
                ]
            return vals

        def _write_summary_row(label: str, status_text: str, mass_val, c1: dict, c2: dict | None,
                               row_font: Font, row_fill: PatternFill | None) -> None:
            nonlocal row_cursor
            values = [label, status_text, _round_cell(mass_val, 3)] + _metric_values(c1, c2)
            for col_idx, (val, fmt) in enumerate(zip(values, fmts), 1):
                cell = sheet.cell(row=row_cursor, column=col_idx, value=val)
                cell.font = row_font
                if row_fill is not None:
                    cell.fill = row_fill
                if col_idx == 1:
                    cell.alignment = align_left
                elif col_idx == 2:
                    cell.alignment = align_center
                else:
                    cell.alignment = align_right
                    if fmt and val is not None:
                        cell.number_format = fmt
                _track_width(col_idx, label if col_idx == 1 else (status_text if col_idx == 2 else val))
            row_cursor += 1

        for ch in group["channels"]:
            dropped = not ch["kept"]
            _write_summary_row(
                ch["sample_name"], ch["status"], ch["mass_mg"], ch["c1"], ch["c2"],
                dropped_font if dropped else data_font,
                dropped_fill if dropped else None,
            )

        tm = group["trimmed_mean"]
        _write_summary_row(
            f"去极值均值（保留 {tm['count']} 通道）" if group["trimmed"] else f"平行样均值（共 {tm['count']} 通道）",
            "去极值汇总" if group["trimmed"] else "全部汇总",
            tm["mass_mg"], tm["c1"], tm["c2"],
            mean_font, mean_fill,
        )

        if group["trimmed"]:
            am = group["all_mean"]
            _write_summary_row(
                f"全部通道均值（共 {am['count']} 通道）",
                "参考均值",
                am["mass_mg"], am["c1"], am["c2"],
                data_font, all_mean_fill,
            )

        per_cycle = group.get("per_cycle") or []
        if per_cycle:
            row_cursor += 1
            sub_title = sheet.cell(
                row=row_cursor, column=1,
                value=f"{group['group']} · 逐圈去极值均值（保留通道平均）",
            )
            sub_title.font = title_font
            sub_title.alignment = align_left
            row_cursor += 1

            cyc_headers = [
                "循环序号", "参与通道数", f"充电({unit})", f"主放电(不含补放,{unit})",
                f"补放({unit})", f"总放电({unit})", "主放电效率(%)", "总效率(%)", "3.2V平台占比(%)",
            ]
            cyc_fmts = ["0", "0", cap_fmt, cap_fmt, cap_fmt, cap_fmt, pct_fmt, pct_fmt, pct_fmt]
            for col_idx, text in enumerate(cyc_headers, 1):
                c = sheet.cell(row=row_cursor, column=col_idx, value=text)
                c.font = header_font
                c.fill = header_fill
                c.border = header_border
                c.alignment = align_center
                _track_width(col_idx, text)
            sheet.row_dimensions[row_cursor].height = 25
            row_cursor += 1

            for crow in per_cycle:
                vals = [
                    int(crow["cycle"]),
                    int(crow["count"]),
                    _round_cell(crow["charge"], cap_prec),
                    _round_cell(crow["main_discharge"], cap_prec),
                    _round_cell(crow["supplement_discharge"], cap_prec),
                    _round_cell(crow["total_discharge"], cap_prec),
                    _round_cell(crow["main_efficiency"], 2),
                    _round_cell(crow["total_efficiency"], 2),
                    _round_cell(crow["ratio_3p2v"], 2),
                ]
                for col_idx, (val, fmt) in enumerate(zip(vals, cyc_fmts), 1):
                    cell = sheet.cell(row=row_cursor, column=col_idx, value=val)
                    cell.font = data_font
                    cell.alignment = align_right
                    if val is not None:
                        cell.number_format = fmt
                row_cursor += 1

    for col_idx, width in col_widths.items():
        sheet.column_dimensions[get_column_letter(col_idx)].width = min(max(width, 13), 34)
    return name


def export_workbook(entries: list[dict], target: Path, columns=None, *, replicate_summary: str = "off") -> list[dict]:
    """Read cached extraction data; write numeric columns without re-parsing NDAX.

    Save through a sibling temporary file. A failed save leaves any existing
    workbook intact, including when it is open and locked by Excel.
    """
    columns = selected_columns(columns)
    successful = [entry for entry in entries if entry["status"] == "success"]
    if not successful:
        raise ValueError("没有成功提取的文件，无法生成 Excel。")
    target = Path(target)
    if target.suffix.lower() != ".xlsx":
        raise ValueError("请使用 .xlsx 扩展名保存 Excel。")
    workbook = Workbook()
    workbook.remove(workbook.active)
    mappings, used, loaded = [], set(), []
    temporary = None
    font = Font(name="Microsoft YaHei", size=10, color="172B4D")
    header_font = Font(name="Microsoft YaHei", size=10, bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="244568")
    header_border = Border(right=Side(style="thin", color="FFFFFF"))
    try:
        for entry in successful:
            result = json.loads(Path(entry["data"]).read_text(encoding="utf-8"))
            if result.get('format') == 'land_cex' and not result.get('audit', {}).get('statistics_policy'):
                raise ValueError(f"{entry['sample_name']} 是旧版蓝电提取记录，请用原始 CEX 重新提取以校验循环口径。")
            loaded.append((entry, result))
            schema = profile(result)
            effective = available_columns(columns, schema)
            if not effective:
                raise ValueError(f"{entry['sample_name']} 没有所选字段；请至少勾选一项通用字段。")
            rows = result["cycles"]
            if len(rows) > 1048575:
                raise ValueError(f"{entry['sample_name']} 超过 Excel 单个工作表的行数上限。")
            name = worksheet_name(entry["sample_name"], used)
            sheet = workbook.create_sheet(name)
            sheet.append([schema['headers'][i] for i in effective])
            if result.get('audit', {}).get('tail_cycle_omitted'):
                tail = result['audit']['omitted_tail']
                sheet.sheet_properties.tabColor = 'D99A24'
                sheet['A1'].comment = Comment(
                    f"部分提取：第 {tail['cycle']} 圈异常，已跳过尾圈，仅导出前 {len(rows)} 圈。\n"
                    f"原因：{tail['error']}\n原文件未修改，可反馈原始文件。", '电池数据处理工具')
            for row in rows:
                rounded = display_values(row, schema)
                # Numeric values equal the verified display precision. Percent
                # columns contain e.g. 81.09 (header says %), never text or 0.8109.
                sheet.append([None if rounded[i] == '' else int(rounded[i]) if i == 0 else float(rounded[i]) for i in effective])
            for cell in sheet[1]:
                cell.font = header_font
                cell.fill = header_fill
                cell.border = header_border
                cell.alignment = Alignment(horizontal="center", vertical="center")
            sheet.row_dimensions[1].height = 27
            for j, source_column in enumerate(effective, 1):
                sheet.column_dimensions[get_column_letter(j)].width = 12 if source_column == 0 else 28
                precision = schema['precision'][source_column]
                number_format = "0" if precision == 0 else "0." + "0" * precision
                for cells in sheet.iter_rows(min_row=2, max_row=len(rows) + 1, min_col=j, max_col=j):
                    cell = cells[0]
                    cell.number_format = number_format
                    cell.font = font
                    cell.alignment = Alignment(horizontal="right", vertical="center")
            sheet.sheet_format.defaultRowHeight = 19
            sheet.sheet_view.showGridLines = False
            sheet.freeze_panes = "B2" if effective[0] == 0 and len(effective) > 1 else "A2"
            sheet.auto_filter.ref = sheet.dimensions
            mappings.append({"index": entry["index"], "sample_name": entry["sample_name"],
                             "sheet_name": name, "source": entry["source"], "rows": len(rows),
                             "columns": list(effective), "format": result.get('format', 'neware_ndax')})
        if replicate_summary != "off":
            summaries = summarize_replicates(loaded, mode=replicate_summary)
            if summaries:
                _write_replicate_sheet(workbook, summaries, used)
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".neware_", suffix=".xlsx", delete=False) as handle:
            temporary = Path(handle.name)
        workbook.save(temporary)
        os.replace(temporary, target)
        return mappings
    finally:
        workbook.close()
        if temporary is not None:
            temporary.unlink(missing_ok=True)
