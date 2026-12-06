"""「曲线作图」工作区端到端 UI、异步渲染、导出、拖放与关闭保护测试。"""
from __future__ import annotations

import io
from pathlib import Path
import tempfile
import time
import tkinter as tk
import unittest
from unittest.mock import patch

import numpy as np
from openpyxl import load_workbook
from PIL import Image

from file_drop import receive_drop
from land_statistics import CHARGE, DISCHARGE
from neware_app import ExtractorApp
from plot_style import PALETTE, PALETTE_NAMES
from test_app_preferences import cancel_callbacks
from test_land_v5_cv import (
    v5_cc_block,
    v5_ctrl,
    v5_header,
    v5_marker,
    v5_plan_block,
    v5_point,
    v5_step,
)
from test_neware_extract import write_synthetic_v17_ndax


def build_dense_v5_cex(path: Path, *, mass_g: float = 0.01, n_cycles: int = 2) -> Path:
    """构造含恒压充 0x05 且采样点充足的蓝电 v5.0 (32B) .cex 文件。"""
    blob = bytearray(v5_header(first=CHARGE, mass_g=mass_g))
    blob += v5_plan_block(flags=0)
    blob += v5_ctrl(0x88, 0x60002, 2)
    blob += v5_ctrl(0x55, 0, 0)
    blob += v5_ctrl(0x33, 0x201, 1795400000)

    t_ms = 0
    ts = 1795400000
    step_code = 0x8001
    n_pts = 36

    for cyc in range(n_cycles):
        fade = 1.0 - 0.05 * cyc
        q_cc = 0.0010 * fade   # Ah (= 1.0 mAh)
        q_cv = 0.0002 * fade   # Ah (= 0.2 mAh)
        q_dc = 0.0011 * fade   # Ah (= 1.1 mAh)

        # Charge group: Rest -> CC_Chg (0x76) -> CV_Chg (0x05)
        blob += v5_marker(CHARGE, cyc, step_code)
        blob += v5_step(0x70, ts=ts, native=cyc, step_code=step_code)
        blob += v5_point(t_ms, 3.05, 0.0, 0.0, 0.0)
        t_ms += 60_000
        blob += v5_point(t_ms, 3.06, 0.0, 0.0, 0.0)
        ts += 60
        step_code += 1

        blob += v5_step(0x76, ts=ts, native=cyc, step_code=step_code)
        vs = np.linspace(3.10, 3.90, n_pts)
        qs = np.linspace(0.0, q_cc, n_pts)
        es = qs * 3.55
        for k in range(n_pts):
            t_ms += 100_000
            blob += v5_point(t_ms, float(vs[k]), 0.001, float(qs[k]), float(es[k]))
        ts += 3600
        step_code += 1

        # CV charge 0x05 continues cumulative Q/E from CC end
        blob += v5_step(0x05, ts=ts, native=cyc, step_code=step_code)
        for k in range(6):
            frac = k / 5.0
            t_ms += 120_000
            cur = 0.0008 * (1.0 - 0.8 * frac) + 0.0001
            q_val = q_cc + q_cv * frac
            e_val = es[-1] + (q_cv * frac) * 3.90
            blob += v5_point(t_ms, 3.90, float(cur), float(q_val), float(e_val))
        ts += 720
        step_code += 1

        # Discharge group: CC_DChg (0x75)
        blob += v5_marker(DISCHARGE, cyc, step_code)
        blob += v5_step(0x75, ts=ts, native=cyc, step_code=step_code)
        vs_d = np.linspace(3.85, 2.80, n_pts)
        qs_d = np.linspace(0.0, q_dc, n_pts)
        es_d = qs_d * 3.40
        for k in range(n_pts):
            t_ms += 100_000
            blob += v5_point(t_ms, float(vs_d[k]), -0.001, float(qs_d[k]), float(es_d[k]))
        ts += 3600
        step_code += 1

    blob += v5_cc_block("SYN-V5-PLOT")
    path.write_bytes(bytes(blob))
    return path


def build_dense_v17_ndax(path: Path, *, scq_value: str = "2000", n_cycles: int = 2) -> Path:
    """构造采样点充足的新威 v17 .ndax 文件（2000 -> 2.0 mg 活性质量）。"""
    steps = []
    t0_ms = 0
    n_pts = 36
    for cyc in range(n_cycles):
        fade = 1.0 - 0.04 * cyc
        q_chg = 0.30 * fade
        q_dc = 0.28 * fade
        # CC Charge
        pts_c = []
        vs = np.linspace(3.15, 4.10, n_pts)
        qs = np.linspace(0.0, q_chg, n_pts)
        for k in range(n_pts):
            tstep = k * 90_000
            pts_c.append((tstep, float(vs[k]), 0.3, float(qs[k]), 0.0, float(qs[k] * 3.65), 0.0))
        steps.append((cyc, 1, 1, t0_ms, pts_c))
        t0_ms += n_pts * 90_000

        # CC Discharge
        pts_d = []
        vs_d = np.linspace(4.05, 3.00, n_pts)
        qs_d = np.linspace(0.0, q_dc, n_pts)
        for k in range(n_pts):
            tstep = k * 90_000
            pts_d.append((tstep, float(vs_d[k]), -0.3, 0.0, float(qs_d[k]), 0.0, float(qs_d[k] * 3.50)))
        steps.append((cyc, 2, 2, t0_ms, pts_d))
        t0_ms += n_pts * 90_000

    return write_synthetic_v17_ndax(path, steps=steps, scq_value=scq_value)


class PlotUITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.root = tk.Tk()
        self.root.withdraw()
        self.errors = []
        self.root.report_callback_exception = lambda kind, value, tb: self.errors.append(f"{kind.__name__}: {value}")
        self.app = ExtractorApp(self.root, settings_path=self.base / "settings.json")
        self.panel = self.app.plot_panel
        self.root.update_idletasks()

    def _root_alive(self) -> bool:
        try:
            return bool(self.root.winfo_exists())
        except tk.TclError:
            return False

    def tearDown(self):
        if self._root_alive():
            self.panel.cleanup()
            cancel_callbacks(self.root)
            self.root.destroy()
        self.temp.cleanup()
        self.assertEqual(self.errors, [])

    def wait_plot(self, timeout: float = 20.0):
        deadline = time.monotonic() + timeout
        while (
            self.panel.busy
            or self.panel._render_after_id is not None
            or self.panel._edit_after_id is not None
        ) and time.monotonic() < deadline:
            self.root.update()
            time.sleep(0.01)
        self.root.update()
        self.assertFalse(self.panel.busy, "PlotPanel 后台任务未在超时内完成")

    def test_add_files_smart_defaults_and_all_four_plot_kinds(self):
        cex = build_dense_v5_cex(self.base / "20261206_LFP_CellA_006_2.cex")
        ndax = build_dense_v17_ndax(self.base / "20261206_LFP_CellB_1-1-2-20261206120000.ndax")

        with patch("plot_panel.filedialog.askopenfilenames", return_value=(str(cex), str(ndax))):
            self.panel.add_button.invoke()
        self.wait_plot()

        self.assertEqual(len(self.panel.series), 2)
        self.assertEqual(self.panel.p_cycles_var.get(), "1-2")
        self.assertEqual(self.panel.d_cycles_var.get(), "2")
        self.assertTrue(self.panel.include_last_var.get())
        self.assertEqual(self.panel.cap_unit_var.get(), "mAh/g")
        self.assertNotIn("没有这些圈", self.panel.detail.get())

        prev_result = None
        for kind in ("profiles", "cycling", "vt", "dqdv"):
            self.panel.kind_buttons[kind].invoke()
            self.wait_plot()
            res = self.panel.last_result
            self.assertIsNotNone(res, f"{kind} 未产出 FigureResult")
            self.assertFalse(res._closed)
            if prev_result is not None and prev_result is not res:
                self.assertTrue(prev_result._closed, "旧的 FigureResult 必须已关闭释放内存")
            prev_result = res

            self.assertGreaterEqual(len(res.panels), 1)
            total_curves = sum(len(p.get("curves", ())) for p in res.panels)
            self.assertGreater(total_curves, 0, f"{kind} 应绘制至少一条有效曲线")
            self.assertIsNotNone(self.panel.last_png)
            self.assertTrue(self.panel.last_png.startswith(b"\x89PNG\r\n\x1a\n"))
            with Image.open(io.BytesIO(self.panel.last_png)) as img:
                self.assertGreater(img.width, 100)
                self.assertGreater(img.height, 80)
            self.assertEqual(str(self.panel.copy_button["state"]), "normal")
            self.assertEqual(str(self.panel.save_button["state"]), "normal")
            self.assertEqual(str(self.panel.export_button["state"]), "normal")

        # 切换中文图注与叠加布局
        self.panel.set_kind("profiles")
        self.panel.lang_var.set("中文")
        self.panel.p_arrange_var.set("同图叠加")
        self.panel.request_render()
        self.wait_plot()
        self.assertTrue(self.panel.last_result.cjk)
        self.assertEqual(len(self.panel.last_result.panels), 1)

        # 窗口 resize 仅缩放当前 PNG，不重新调用 Matplotlib build
        with patch("plot_panel.plot_figures.build", side_effect=AssertionError("resize 不应重算 Matplotlib")):
            self.panel.on_canvas_resize()
            time.sleep(0.06)
            self.root.update()
        self.assertIsNotNone(self.panel._photo_image)

    def test_import_from_battery_edit_series_shorten_remove_and_clear(self):
        cex = build_dense_v5_cex(self.base / "20261206_NMC_Control_001_1.cex")
        ndax = build_dense_v17_ndax(self.base / "20261206_NMC_Modified_1-1-1-20261206101010.ndax")
        self.app.add_paths([cex, ndax])
        # 仅勾选第一个文件导入
        self.app.tree.selection_set("0")
        self.panel.import_button.invoke()
        self.wait_plot()
        self.assertEqual(len(self.panel.series), 1)

        # 全不勾选时应导入全部提取列表（自动跳过已存在的第 1 个）
        self.app.tree.selection_set(())
        self.panel.import_button.invoke()
        self.wait_plot()
        self.assertEqual(len(self.panel.series), 2)

        # 精简名称：去掉公共日期与 NMC 前缀
        self.panel.shorten_button.invoke()
        self.wait_plot()
        self.assertEqual([s.label for s in self.panel.series], ["Control", "Modified"])

        # 选中第一条曲线修改图例、质量、颜色、线型
        self.panel.file_list.selection_set("0")
        self.panel.on_select_series()
        self.panel.edit_label_var.set("LiFePO_{4}")
        self.panel.edit_mass_var.set("12.5")
        self.panel.edit_color_var.set(PALETTE_NAMES[2])  # 红
        self.panel.edit_ls_var.set("虚线")
        self.panel.apply_selected_edits()
        self.wait_plot()

        s0 = self.panel.series[0]
        self.assertEqual(s0.label, "LiFePO_{4}")
        self.assertAlmostEqual(s0.mass_mg, 12.5, places=6)
        self.assertEqual(s0.color, PALETTE[2])
        self.assertEqual(s0.linestyle, "dashed")
        self.assertEqual(self.panel.file_list.item("0", "values")[0], "LiFePO_{4}")

        # 质量清空应恢复文件内质量
        self.panel.edit_mass_var.set("")
        self.panel.apply_selected_edits()
        self.wait_plot()
        self.assertAlmostEqual(s0.mass_mg, s0.cell.mass_mg, places=6)

        # 移除选中
        self.panel.file_list.selection_set("0")
        self.panel.on_select_series()
        self.panel.remove_button.invoke()
        self.wait_plot()
        self.assertEqual(len(self.panel.series), 1)
        self.assertEqual(self.panel.series[0].label, "Modified")

        # 清空
        old_res = self.panel.last_result
        self.panel.clear_button.invoke()
        self.root.update()
        self.assertTrue(old_res._closed)
        self.assertEqual(self.panel.series, [])
        self.assertIsNone(self.panel.last_result)
        self.assertIsNone(self.panel.last_png)
        self.assertEqual(str(self.panel.copy_button["state"]), "disabled")
        self.assertEqual(str(self.panel.save_button["state"]), "disabled")
        self.assertEqual(str(self.panel.export_button["state"]), "disabled")

    def test_copy_save_and_export_data_end_to_end(self):
        cex = build_dense_v5_cex(self.base / "cell_v5.cex")
        self.panel.add_paths([cex])
        self.wait_plot()

        with Image.open(io.BytesIO(self.panel.last_png)) as preview_img:
            preview_w = preview_img.width

        # 1) 复制图片（300 dpi -> 剪贴板）
        copied_blobs = []
        with patch("plot_panel.plot_export.copy_png_to_clipboard", side_effect=copied_blobs.append) as copy_mock:
            self.panel.copy_button.invoke()
            copy_mock.assert_called_once()
        self.assertEqual(len(copied_blobs), 1)
        with Image.open(io.BytesIO(copied_blobs[0])) as hi_img:
            self.assertGreater(hi_img.width, preview_w)
        self.assertIn("已复制高清图片到剪贴板", self.panel.status.get())

        # 2) 保存图片（PNG 与 SVG）
        png_out = self.base / "out_curve.png"
        with patch("plot_panel.filedialog.asksaveasfilename", return_value=str(png_out)):
            self.panel.save_button.invoke()
        self.assertTrue(png_out.is_file())
        self.assertTrue(png_out.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))

        svg_out = self.base / "out_curve.svg"
        with patch("plot_panel.filedialog.asksaveasfilename", return_value=str(svg_out)):
            self.panel.save_button.invoke()
        self.assertTrue(svg_out.is_file())
        self.assertIn("<svg", svg_out.read_text(encoding="utf-8"))

        # 3) 导出作图数据（XLSX）
        xlsx_out = self.base / "out_data.xlsx"
        with patch("plot_panel.filedialog.asksaveasfilename", return_value=str(xlsx_out)):
            self.panel.export_button.invoke()
        self.assertTrue(xlsx_out.is_file())
        wb = load_workbook(xlsx_out, read_only=True)
        try:
            self.assertGreaterEqual(len(wb.sheetnames), 3)
            self.assertTrue(any("Files" in name or "文件信息" in name for name in wb.sheetnames))
        finally:
            wb.close()

        # 4) 导出失败时不抛未捕获异常
        with patch("plot_panel.plot_export.copy_png_to_clipboard", side_effect=OSError("clipboard busy")), \
             patch("plot_panel.messagebox.showerror") as err_box:
            self.panel.copy_button.invoke()
            err_box.assert_called_once()
        self.assertIn("clipboard busy", self.panel.detail.get())

    def test_drop_on_plot_tab_stays_on_plot_tab_and_preserves_other_routes(self):
        cex = build_dense_v5_cex(self.base / "drop_plot.cex")
        txt = self.base / "drop_table.txt"
        txt.write_text("x,y\n1,2\n3,4\n", encoding="utf-8")

        # 在「曲线作图」页（索引 1）拖入 .cex -> 直接加入作图页且保持在索引 1
        self.app.nav_buttons[1].invoke()
        self.assertEqual(self.app.notebook.index("current"), 1)
        data = self.root.tk.call("list", str(cex))
        self.assertEqual(receive_drop(self.app, data), "copy")
        self.wait_plot()
        self.assertEqual(self.app.notebook.index("current"), 1)
        self.assertEqual(len(self.panel.series), 1)
        self.assertEqual(self.app.files, [])

        # 忙时拒绝拖放
        self.panel.busy = True
        try:
            self.assertEqual(receive_drop(self.app, data), "refuse_drop")
        finally:
            self.panel.busy = False

        # 在「电池文件提取」页（索引 0）拖入 .cex 与 .txt -> 保持原有 0 / 2 分流逻辑
        self.app.nav_buttons[0].invoke()
        self.assertEqual(receive_drop(self.app, self.root.tk.call("list", str(txt))), "copy")
        self.assertEqual(self.app.notebook.index("current"), 2)
        self.assertEqual(self.app.text_panel.files, [txt.resolve()])

        self.assertEqual(receive_drop(self.app, self.root.tk.call("list", str(cex))), "copy")
        self.assertEqual(self.app.notebook.index("current"), 0)
        self.assertEqual(self.app.files, [cex.resolve()])

    def test_close_blocked_while_plot_panel_busy_and_file_limit(self):
        # 1) plot_panel.busy = True 时阻止关闭
        self.panel.busy = True
        try:
            self.app.close()
            self.assertTrue(self.root.winfo_exists())
            self.assertIn("等待", self.panel.detail.get())
        finally:
            self.panel.busy = False

        # 2) 超过 10 个文件时最多仅加载 10 个
        many = [build_dense_v5_cex(self.base / f"cell_{i:02d}.cex", n_cycles=1) for i in range(12)]
        self.panel.add_paths(many)
        self.wait_plot()
        self.assertEqual(len(self.panel.series), 10)
        res = self.panel.last_result
        self.assertIsNotNone(res)

        # 3) 空闲时正常关闭并释放 FigureResult
        cancel_callbacks(self.root)
        self.app.close()
        self.assertFalse(self._root_alive())
        self.assertTrue(res._closed)


if __name__ == "__main__":
    unittest.main()
