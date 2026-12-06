"""作图数据 Excel 导出（适配 Origin 直接导入）与 Windows 剪贴板 PNG/DIB 复制。

Adapted from GalvaPlot (MIT License; see THIRD_PARTY_NOTICES.md and
许可证/galvaplot-LICENSE.txt).
"""
from __future__ import annotations

import ctypes
import io
import os
import re
import sys
import tempfile
import time
from ctypes import wintypes
from pathlib import Path
from typing import Sequence

import numpy as np
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from PIL import Image

from plot_textfmt import plain

CYCLE_COLS_EN: list[tuple[str, str]] = [
    ("cycle", "Cycle"),
    ("chg_mAh", "Charge capacity (mAh)"),
    ("dchg_mAh", "Discharge capacity (mAh)"),
    ("chg_mWh", "Charge energy (mWh)"),
    ("dchg_mWh", "Discharge energy (mWh)"),
    ("CE", "Coulombic efficiency (%)"),
    ("EE", "Energy efficiency (%)"),
    ("Vavg_chg", "Average charge voltage (V)"),
    ("Vavg_dchg", "Average discharge voltage (V)"),
    ("dV", "ΔV = Vchg − Vdchg (V)"),
    ("complete", "Complete cycle"),
]

CYCLE_COLS_ZH: list[tuple[str, str]] = [
    ("cycle", "循环圈数"),
    ("chg_mAh", "充电容量 (mAh)"),
    ("dchg_mAh", "放电容量 (mAh)"),
    ("chg_mWh", "充电能量 (mWh)"),
    ("dchg_mWh", "放电能量 (mWh)"),
    ("CE", "库仑效率 (%)"),
    ("EE", "能量效率 (%)"),
    ("Vavg_chg", "平均充电电压 (V)"),
    ("Vavg_dchg", "平均放电电压 (V)"),
    ("dV", "充放电电压差 ΔV (V)"),
    ("complete", "完整循环"),
]

CYCLE_COLS = CYCLE_COLS_EN

_MAX_EXCEL_ROWS = 1048576
_GMEM_MOVEABLE = 0x0002
_CF_DIB = 8
_BMP_FILE_HEADER_SIZE = 14


def _shorten_utf16(text: str, limit: int) -> str:
    return text.encode("utf-16-le")[: limit * 2].decode("utf-16-le", errors="ignore")


def _sheet_name(name: str, used: set[str]) -> str:
    base = re.sub(r"[\[\]:*?/\\$\x00-\x1f]", "_", str(name or "")).strip().strip("'") or "Sheet"
    if base.casefold() == "history":
        base += "_"
    candidate = _shorten_utf16(base, 31).rstrip("'") or "Sheet"
    counter = 2
    while candidate.casefold() in used:
        suffix = f" ({counter})"
        candidate = _shorten_utf16(base, 31 - len(suffix)).rstrip("'") + suffix
        counter += 1
    used.add(candidate.casefold())
    return candidate


def _clean_cell_value(v):
    if v is None:
        return None
    if isinstance(v, (bool, np.bool_)):
        return bool(v)
    if isinstance(v, (int, np.integer)):
        return int(v)
    try:
        f = float(v)
    except (TypeError, ValueError):
        return str(v)
    return None if not np.isfinite(f) else f


def export_xlsx(path: str | os.PathLike[str], result, series: Sequence, opts: dict | None = None) -> Path:
    """将当前图表各子图曲线（每条曲线两列 X/Y）、各电池循环指标表与文件信息原子导出至 ``.xlsx``。"""
    target = Path(path)
    if target.suffix.lower() != ".xlsx":
        raise ValueError("请使用 .xlsx 扩展名保存作图数据。")

    opts = dict(opts or {})
    zh = opts.get("lang") == "zh"
    ce_mode = opts.get("ce_mode", "dchg/chg")
    cycle_cols = CYCLE_COLS_ZH if zh else CYCLE_COLS_EN

    # 样式对象统一预创建并全表复用，避免逐单元格重复实例化
    header_font = Font(name="Microsoft YaHei", size=10, bold=True, color="FFFFFF")
    sub_font = Font(name="Microsoft YaHei", size=10, bold=True, color="172B4D")
    body_font = Font(name="Microsoft YaHei", size=10, color="172B4D")
    header_fill = PatternFill("solid", fgColor="244568")
    sub_fill = PatternFill("solid", fgColor="E9EFF6")
    center_align = Alignment(horizontal="center", vertical="center")
    right_align = Alignment(horizontal="right", vertical="center")
    left_align = Alignment(horizontal="left", vertical="center")

    wb = Workbook(write_only=False)
    wb.remove(wb.active)
    used: set[str] = set()
    tmp_path: Path | None = None
    try:
        # 1. 各子图曲线表：每条曲线严格两列 X / Y，方便直接导入 Origin
        panels = list(getattr(result, "panels", ()) or ())
        for idx, panel in enumerate(panels):
            raw_title = plain(panel.get("title") or f"Panel {idx + 1}")
            prefix = f"{'abcdefghijkl'[idx]} " if len(panels) > 1 and idx < 12 else ""
            ws = wb.create_sheet(_sheet_name(f"{prefix}{raw_title}", used))
            xlabel = plain(panel.get("xlabel", "X"))
            ylabel = plain(panel.get("ylabel", "Y"))
            col = 1
            for name, x_arr, y_arr in panel.get("curves", ()):
                cname = plain(name)
                c1 = ws.cell(row=1, column=col, value=cname)
                c2 = ws.cell(row=1, column=col + 1, value=cname)
                c1.font = c2.font = header_font
                c1.fill = c2.fill = header_fill
                c1.alignment = c2.alignment = center_align

                u1 = ws.cell(row=2, column=col, value=xlabel)
                u2 = ws.cell(row=2, column=col + 1, value=ylabel)
                u1.font = u2.font = sub_font
                u1.fill = u2.fill = sub_fill
                u1.alignment = u2.alignment = center_align

                n_pts = min(len(x_arr), len(y_arr), _MAX_EXCEL_ROWS - 2)
                for i in range(n_pts):
                    vx = ws.cell(row=3 + i, column=col, value=_clean_cell_value(x_arr[i]))
                    vy = ws.cell(row=3 + i, column=col + 1, value=_clean_cell_value(y_arr[i]))
                    vx.font = vy.font = body_font
                    vx.alignment = vy.alignment = right_align

                ws.column_dimensions[get_column_letter(col)].width = 18
                ws.column_dimensions[get_column_letter(col + 1)].width = 18
                col += 2
            ws.row_dimensions[1].height = 24
            ws.row_dimensions[2].height = 20
            ws.freeze_panes = "A3"

        # 2. 各电池循环性能指标表
        cyc_prefix = "循环 - " if zh else "Cycles - "
        for s in series:
            ws = wb.create_sheet(_sheet_name(cyc_prefix + plain(s.label), used))
            ws.append([h for _, h in cycle_cols])
            for cell in ws[1]:
                cell.font = header_font
                cell.fill = header_fill
                cell.alignment = center_align
            rows = s.table(ce_mode)
            for r in rows[: _MAX_EXCEL_ROWS - 1]:
                ws.append([_clean_cell_value(r.get(k)) for k, _ in cycle_cols])
            for row_cells in ws.iter_rows(min_row=2, max_row=ws.max_row, min_col=1, max_col=len(cycle_cols)):
                for cell in row_cells:
                    cell.font = body_font
                    cell.alignment = right_align
            ws.row_dimensions[1].height = 24
            for j in range(1, len(cycle_cols) + 1):
                ws.column_dimensions[get_column_letter(j)].width = 12 if j == 1 else 22
            ws.freeze_panes = "B2"

        # 3. 文件信息表
        info_ws = wb.create_sheet(_sheet_name("文件信息" if zh else "Files", used))
        info_headers = (
            ["名称", "文件路径", "来源", "数据点数", "活性物质质量 (mg)", "电极面积 (cm²)", "提示与警告"]
            if zh
            else ["Name", "File", "Source", "Points", "Active mass (mg)", "Area (cm²)", "Warnings"]
        )
        info_ws.append(info_headers)
        for cell in info_ws[1]:
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = center_align
        for s in series:
            area = s.area_cm2 if getattr(s, "area_cm2", None) is not None else opts.get("area_cm2")
            info_ws.append(
                [
                    plain(s.label),
                    str(s.cell.path),
                    str(s.cell.source),
                    int(s.cell.n_points),
                    _clean_cell_value(s.mass_mg),
                    _clean_cell_value(area),
                    "; ".join(str(w) for w in getattr(s.cell, "warnings", ())),
                ]
            )
        for row_cells in info_ws.iter_rows(min_row=2, max_row=info_ws.max_row, min_col=1, max_col=len(info_headers)):
            for j, cell in enumerate(row_cells, 1):
                cell.font = body_font
                cell.alignment = right_align if j in (4, 5, 6) else left_align
        info_ws.row_dimensions[1].height = 24
        for j, width in enumerate((22, 42, 22, 14, 20, 16, 40), 1):
            info_ws.column_dimensions[get_column_letter(j)].width = width
        info_ws.freeze_panes = "A2"

        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            dir=target.parent,
            prefix=".plot_",
            suffix=".xlsx",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
        wb.save(tmp_path)
        os.replace(tmp_path, target)
        tmp_path = None
        return target
    finally:
        wb.close()
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def png_to_dib(png_bytes: bytes) -> bytes:
    """将 PNG 字节流转换为 Windows 剪贴板 ``CF_DIB`` 字节流（无 14 字节 BMP 文件头）。"""
    if not png_bytes:
        raise ValueError("PNG 数据为空，无法转换为 DIB。")
    with Image.open(io.BytesIO(png_bytes)) as img:
        if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
            rgba = img.convert("RGBA")
            bg = Image.new("RGB", rgba.size, (255, 255, 255))
            bg.paste(rgba, mask=rgba.split()[3])
            rgb = bg
        else:
            rgb = img.convert("RGB")
        buf = io.BytesIO()
        try:
            rgb.save(buf, format="BMP")
            bmp = buf.getvalue()
        finally:
            buf.close()
    if len(bmp) <= _BMP_FILE_HEADER_SIZE or bmp[:2] != b"BM":
        raise ValueError("生成的 BMP 数据头无效。")
    return bmp[_BMP_FILE_HEADER_SIZE:]


def _load_win32_clipboard_apis():
    """加载独立的 kernel32/user32 句柄并声明 64 位安全的 Win32 API 签名。"""
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    user32 = ctypes.WinDLL("user32", use_last_error=True)

    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL

    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p

    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL

    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL

    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL

    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE

    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL

    return kernel32, user32


def _last_win32_error() -> int:
    getter = getattr(ctypes, "get_last_error", None)
    return int(getter()) if getter is not None else 0


def _copy_dib_to_clipboard(dib_bytes: bytes, *, kernel32=None, user32=None, memmove=ctypes.memmove) -> None:
    """将 ``CF_DIB`` 字节流写入 Windows 剪贴板，严格管理全局内存所有权防止泄漏。"""
    if kernel32 is None or user32 is None:
        if sys.platform != "win32":
            raise OSError("复制图片到剪贴板仅支持 Windows 系统。")
        kernel32, user32 = _load_win32_clipboard_apis()

    size = len(dib_bytes)
    hmem = kernel32.GlobalAlloc(_GMEM_MOVEABLE, size)
    if not hmem:
        raise OSError(_last_win32_error(), "GlobalAlloc 分配剪贴板内存失败。")

    owned_by_system = False
    clipboard_open = False
    try:
        ptr = kernel32.GlobalLock(hmem)
        if not ptr:
            raise OSError(_last_win32_error(), "GlobalLock 锁定剪贴板内存失败。")
        try:
            memmove(ptr, dib_bytes, size)
        finally:
            kernel32.GlobalUnlock(hmem)

        for attempt in range(3):
            if user32.OpenClipboard(None):
                clipboard_open = True
                break
            if attempt < 2:
                time.sleep(0.02)
        if not clipboard_open:
            raise OSError(_last_win32_error(), "无法打开 Windows 剪贴板（可能正被其他程序占用）。")

        if not user32.EmptyClipboard():
            raise OSError(_last_win32_error(), "EmptyClipboard 清空剪贴板失败。")

        if not user32.SetClipboardData(_CF_DIB, hmem):
            raise OSError(_last_win32_error(), "SetClipboardData 写入图片到剪贴板失败。")

        # 仅当 SetClipboardData 成功时，句柄所有权移交操作系统，绝不再调用 GlobalFree
        owned_by_system = True
    finally:
        if clipboard_open:
            user32.CloseClipboard()
        if not owned_by_system:
            kernel32.GlobalFree(hmem)


def copy_png_to_clipboard(png_bytes: bytes) -> None:
    """将 PNG 图像字节流以 ``CF_DIB`` 格式复制到 Windows 系统剪贴板。"""
    if sys.platform != "win32":
        raise OSError("复制图片到剪贴板仅支持 Windows 系统。")
    dib = png_to_dib(png_bytes)
    _copy_dib_to_clipboard(dib)
