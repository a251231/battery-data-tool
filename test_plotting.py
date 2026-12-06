"""电化学作图引擎单元测试（plot_textfmt / plot_analysis / plot_style / plot_figures / plot_export）。"""
from __future__ import annotations

import ast
import concurrent.futures
import ctypes
import io
import math
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import matplotlib
import numpy as np
from openpyxl import load_workbook
from PIL import Image

import plot_analysis as A
import plot_export as E
import plot_figures as F
import plot_style as S
import plot_textfmt as T
from cell_model import CHARGE, DISCHARGE, REST, CellData, assemble


def _plateau_voltage(frac: np.ndarray, *, v_lo: float, v_hi: float, v_mid: float) -> np.ndarray:
    """生成带电化学平台的单调电压曲线（在 v_mid 附近斜率较小，产生清晰 dQ/dV 峰）。"""
    # 反 S 形函数：首尾陡峭、中间在 v_mid 附近形成平台
    u = 2.0 * frac - 1.0
    shape = 0.5 + 0.5 * (0.25 * u + 0.75 * (u ** 3))
    v = v_lo + (v_hi - v_lo) * shape
    # 微调中点偏移
    shift = (v_mid - 0.5 * (v_lo + v_hi)) * (1.0 - u ** 2)
    return v + shift


def make_synthetic_cell(
    path: str = "20261101_NMC811-A_006_2.cex",
    *,
    n_cycles: int = 3,
    mass_mg: float | None = 10.0,
    cc_q_mAh: float = 1.0,
    cv_q_mAh: float = 0.2,
    ce_ratio: float = 0.95,
    fade_per_cycle: float = 0.02,
    incomplete_last: bool = False,
    discharge_first: bool = False,
    warnings: list[str] | None = None,
) -> CellData:
    """构造含静置 + 恒流充(CC) + 恒压充(CV) + 恒流放的多圈合成 CellData。

    严格遵守 ``cell_model`` 不变量：每个 Step 内的 Q/E 从 0 起步表示本步增量。
    """
    t_parts: list[np.ndarray] = []
    v_parts: list[np.ndarray] = []
    i_parts: list[np.ndarray] = []
    q_parts: list[np.ndarray] = []
    e_parts: list[np.ndarray] = []
    rid_parts: list[np.ndarray] = []
    cycle_of_run: dict[int, int] = {}
    mode_of_run: dict[int, str] = {}

    t_cursor = 0.0
    run_id = 0

    def add_step(cycle: int, mode: str, dt_arr: np.ndarray, v_arr: np.ndarray, i_arr: np.ndarray, q_arr: np.ndarray):
        nonlocal t_cursor, run_id
        run_id += 1
        t_step = t_cursor + dt_arr
        t_cursor = float(t_step[-1]) + 1.0
        if len(q_arr) >= 2:
            dq = np.diff(q_arr)
            v_mid = 0.5 * (v_arr[1:] + v_arr[:-1])
            e_arr = np.r_[0.0, np.cumsum(dq * v_mid)]
        else:
            e_arr = np.zeros_like(q_arr)
        t_parts.append(t_step)
        v_parts.append(v_arr)
        i_parts.append(i_arr)
        q_parts.append(q_arr)
        e_parts.append(e_arr)
        rid_parts.append(np.full(len(dt_arr), run_id, dtype=np.int32))
        cycle_of_run[run_id] = cycle
        mode_of_run[run_id] = mode

    for cyc in range(1, n_cycles + 1):
        scale = max(0.2, 1.0 - fade_per_cycle * (cyc - 1))
        q_cc = cc_q_mAh * scale
        q_cv = cv_q_mAh * scale
        q_chg_total = q_cc + q_cv
        q_dchg = q_chg_total * ce_ratio

        # 圈首静置
        add_step(
            cyc,
            "rest",
            np.linspace(0.0, 60.0, 6),
            np.full(6, 3.05),
            np.zeros(6),
            np.zeros(6),
        )

        def append_charge(frac_cut: float = 1.0, include_cv: bool = True):
            # CC 恒流充电：3.0 V -> 4.2 V，在 ~3.75 V 附近有氧化平台
            n_cc = max(10, int(120 * frac_cut))
            f_cc = np.linspace(0.0, frac_cut, n_cc)
            v_cc = _plateau_voltage(f_cc, v_lo=3.0, v_hi=4.2, v_mid=3.75)
            q_cc_arr = np.linspace(0.0, q_cc * frac_cut, n_cc)
            i_cc_val = 1.0  # 1 mA 恒流
            dt_cc = (q_cc_arr / i_cc_val) * 3600.0
            add_step(cyc, "cc_chg", dt_cc, v_cc, np.full(n_cc, i_cc_val), q_cc_arr)

            if include_cv and q_cv > 0:
                # CV 恒压充电：4.2 V 恒压，电流指数衰减，本步 Q 从 0 增至 q_cv
                n_cv = 40
                f_cv = np.linspace(0.0, 1.0, n_cv)
                v_cv = np.full(n_cv, 4.2)
                i_cv = 1.0 * np.exp(-2.3 * f_cv)
                q_cv_arr = np.linspace(0.0, q_cv, n_cv)
                dt_cv = np.linspace(0.0, 900.0, n_cv)
                add_step(cyc, "cv_chg", dt_cv, v_cv, i_cv, q_cv_arr)

        def append_discharge(frac_cut: float = 1.0):
            # CC 恒流放电：4.2 V -> 3.0 V，在 ~3.55 V 附近有还原平台
            n_dc = max(10, int(120 * frac_cut))
            f_dc = np.linspace(0.0, frac_cut, n_dc)
            v_dc = _plateau_voltage(1.0 - f_dc, v_lo=3.0, v_hi=4.2, v_mid=3.55)
            q_dc_arr = np.linspace(0.0, q_dchg * frac_cut, n_dc)
            i_dc_val = -1.0  # -1 mA 恒流放电
            dt_dc = (q_dc_arr / abs(i_dc_val)) * 3600.0
            add_step(cyc, "cc_dchg", dt_dc, v_dc, np.full(n_dc, i_dc_val), q_dc_arr)

        is_cut_last = incomplete_last and cyc == n_cycles
        if discharge_first:
            append_discharge(0.35 if is_cut_last else 1.0)
            if not is_cut_last:
                append_charge(1.0, include_cv=True)
        else:
            append_charge(0.35 if is_cut_last else 1.0, include_cv=not is_cut_last)
            if not is_cut_last:
                append_discharge(1.0)

    info = {}
    if mass_mg is not None:
        info["mass_mg"] = mass_mg
    return assemble(
        path=path,
        source="synthetic-test",
        t=np.concatenate(t_parts),
        V=np.concatenate(v_parts),
        I=np.concatenate(i_parts),
        Q=np.concatenate(q_parts),
        E=np.concatenate(e_parts),
        run_id=np.concatenate(rid_parts),
        cycle_of_run=cycle_of_run,
        mode_of_run=mode_of_run,
        warnings=warnings or [],
        info=info,
    )


class TestTextFmt(unittest.TestCase):
    def test_default_name(self):
        self.assertEqual(T.default_name(r"D:\data\SampleA_006_2.cex"), "SampleA")
        self.assertEqual(
            T.default_name(Path("C:/exp/CellB_12-1-4-20261101123045.ndax")),
            "CellB",
        )
        self.assertEqual(T.default_name("plain_name.xlsx"), "plain_name")

    def test_shorten_names(self):
        names = [
            "20261101_NMC_Control_1",
            "20261101_NMC_Control_2",
            "20261101_NMC_Modified_1",
        ]
        self.assertEqual(T.shorten_names(names), ["Control_1", "Control_2", "Modified_1"])
        # 缩短后会重名则原样返回
        dup = ["20261101_Cell", "20261102_Cell"]
        self.assertEqual(T.shorten_names(dup), dup)
        self.assertEqual(T.shorten_names([]), [])

    def test_rich_and_plain(self):
        self.assertEqual(T.rich("AlCl_{3}"), r"AlCl$_{\mathrm{3}}$")
        self.assertEqual(T.rich("Li^{+}"), r"Li$^{\mathrm{+}}$")
        self.assertEqual(T.rich("SO_{4}^{2-}"), r"SO$_{\mathrm{4}}^{\mathrm{2-}}$")
        self.assertEqual(T.rich("10% wt_{a b}"), r"10% wt$_{\mathrm{a\ b}}$")
        self.assertEqual(T.rich("$E_{\\mathrm{cell}}$"), "$E_{\\mathrm{cell}}$")
        # 奇数个 $ 或无效公式安全转义
        self.assertEqual(T.rich("cost $5"), r"cost \$5")
        self.assertEqual(T.rich(r"$\unknown_cmd{$"), r"\$\unknown_cmd{\$")
        self.assertEqual(T.rich(""), "")
        self.assertEqual(T.plain("Specific capacity (mAh g$^{-1}$)"), "Specific capacity (mAh g^-1)")


class TestAnalysis(unittest.TestCase):
    def test_cc_cv_cycle_table_and_profile_no_double_count(self):
        cell = make_synthetic_cell(n_cycles=3, cc_q_mAh=1.0, cv_q_mAh=0.2, ce_ratio=0.95, fade_per_cycle=0.0)
        tab = A.cycle_table(cell, ce_mode="dchg/chg")
        self.assertEqual(len(tab), 3)
        r1 = tab[0]
        # CC (1.0) + CV (0.2) = 1.2 mAh，绝不翻倍
        self.assertAlmostEqual(r1["chg_mAh"], 1.2, places=4)
        self.assertAlmostEqual(r1["dchg_mAh"], 1.14, places=4)
        self.assertAlmostEqual(r1["CE"], 95.0, places=3)
        self.assertTrue(0.0 < r1["EE"] < 100.0)
        self.assertGreater(r1["Vavg_chg"], r1["Vavg_dchg"])
        self.assertAlmostEqual(r1["dV"], r1["Vavg_chg"] - r1["Vavg_dchg"], places=6)
        self.assertTrue(all(r["complete"] for r in tab))

        # 负极口径 chg/dchg
        tab_anode = A.cycle_table(cell, ce_mode="chg/dchg")
        self.assertAlmostEqual(tab_anode[0]["CE"], 100.0 * 1.2 / 1.14, places=3)
        self.assertAlmostEqual(tab_anode[0]["EE"], 100.0 * r1["chg_mWh"] / r1["dchg_mWh"], places=3)

        with self.assertRaises(ValueError):
            A.cycle_table(cell, ce_mode="invalid")

        # profile 拼接 CC + CV 后严格单调递增至 1.2 mAh
        pr = A.profile(cell, 1, CHARGE)
        self.assertIsNotNone(pr)
        q, v = pr
        self.assertEqual(len(q), 120 + 40)
        self.assertAlmostEqual(q[0], 0.0, places=6)
        self.assertAlmostEqual(q[-1], 1.2, places=4)
        self.assertTrue(np.all(np.diff(q) >= -1e-6))
        self.assertAlmostEqual(v[-1], 4.2, places=4)
        self.assertIsNone(A.profile(cell, 99, CHARGE))

    def test_incomplete_last_cycle_and_first_discharge(self):
        complete_cell = make_synthetic_cell(n_cycles=3, incomplete_last=False)
        self.assertFalse(A.last_cycle_incomplete(complete_cell))
        self.assertEqual(A.first_discharge_cycle(complete_cell), 1)

        cut_cell = make_synthetic_cell(n_cycles=4, incomplete_last=True)
        self.assertTrue(A.last_cycle_incomplete(cut_cell))
        tab = A.cycle_table(cut_cell)
        self.assertTrue(tab[-2]["complete"])
        self.assertFalse(tab[-1]["complete"])

    def test_dqdv_peaks(self):
        cell = make_synthetic_cell(n_cycles=2)
        vx_c, vy_c = A.dqdv(cell, 2, CHARGE, dv=0.005, smooth=5)
        vx_d, vy_d = A.dqdv(cell, 2, DISCHARGE, dv=0.005, smooth=5)
        self.assertGreater(len(vx_c), 20)
        self.assertGreater(len(vx_d), 20)
        # 充电 dQ/dV 峰为正，位于 3.75 V 平台附近
        peak_c_idx = int(np.argmax(vy_c))
        self.assertGreater(vy_c[peak_c_idx], 0.0)
        self.assertAlmostEqual(vx_c[peak_c_idx], 3.75, delta=0.15)
        # 放电 dQ/dV 峰为负，位于 3.55 V 平台附近
        peak_d_idx = int(np.argmin(vy_d))
        self.assertLess(vy_d[peak_d_idx], 0.0)
        self.assertAlmostEqual(vx_d[peak_d_idx], 3.55, delta=0.15)
        # 不存在的圈返回空数组
        ex, ey = A.dqdv(cell, 99, CHARGE)
        self.assertEqual(len(ex), 0)
        self.assertEqual(len(ey), 0)

    def test_decimate_preserves_extrema_and_endpoints(self):
        n = 10000
        x = np.linspace(0.0, 100.0, n)
        y = np.sin(x / 5.0)
        y[3333] = 25.0   # 尖峰
        y[7777] = -18.0  # 深谷
        xd, yd = A.decimate(x, y, max_pts=500)
        self.assertLessEqual(len(xd), 510)
        self.assertEqual(xd[0], x[0])
        self.assertEqual(xd[-1], x[-1])
        self.assertIn(25.0, yd)
        self.assertIn(-18.0, yd)
        self.assertTrue(np.all(np.diff(xd) > 0))


class TestStyle(unittest.TestCase):
    def test_constants_and_fonts(self):
        self.assertEqual(len(S.PALETTE), 10)
        self.assertEqual(len(S.PALETTE_NAMES), 10)
        self.assertIn("solid", S.LINESTYLES)
        self.assertIn("dashed", S.LINESTYLE_LABELS)
        self.assertEqual(len(S.ramp(5)), 5)
        fams = S.font_families()
        self.assertGreaterEqual(len(fams), 1)
        if sys.platform == "win32":
            self.assertEqual(fams[0], "Arial")
            self.assertIn("Microsoft YaHei", fams)

    def test_apply_style_isolated_and_vector_rc(self):
        before = matplotlib.rcParams["font.size"]
        styled = S.apply_style({"font.size": 17.5}, cjk=True)
        self.assertIsInstance(styled, dict)
        self.assertEqual(styled["font.size"], 17.5)
        with styled:
            self.assertEqual(matplotlib.rcParams["font.size"], 17.5)
        self.assertEqual(matplotlib.rcParams["font.size"], before)

        svg_rc = S.vector_rc(styled, "out.svg", cjk=True)
        self.assertEqual(svg_rc["svg.fonttype"], "path")
        eps_rc = S.vector_rc(styled, "out.eps", cjk=True)
        self.assertIn(eps_rc["ps.fonttype"], (3, 42))
        pdf_rc = S.vector_rc(styled, "out.pdf", cjk=True)
        self.assertIn(pdf_rc["pdf.fonttype"], (3, 42))


class TestFiguresAndExport(unittest.TestCase):
    def setUp(self):
        self.cell_a = make_synthetic_cell("20261101_NMC-A_006_1.cex", n_cycles=3, mass_mg=10.0)
        self.cell_b = make_synthetic_cell(
            "20261101_NMC-B_006_2.cex",
            n_cycles=4,
            mass_mg=12.5,
            cc_q_mAh=1.1,
            cv_q_mAh=0.15,
            incomplete_last=True,
        )
        self.series_a = F.Series(self.cell_a, label="NMC_{A}", color=S.PALETTE[0], linestyle="solid", area_cm2=1.13)
        self.series_b = F.Series(self.cell_b, label="NMC_{B}", color=S.PALETTE[1], linestyle="dashed", area_cm2=1.13)

    def test_plot_kinds_series_defaults_and_cycle_helpers(self):
        self.assertEqual(
            F.PLOT_KINDS,
            (
                ("profiles", "充放电曲线"),
                ("cycling", "循环性能"),
                ("vt", "电压–时间"),
                ("dqdv", "dQ/dV 曲线"),
            ),
        )
        auto_s = F.Series(self.cell_a)
        self.assertEqual(auto_s.mass_mg, 10.0)
        self.assertEqual(auto_s.label, "20261101_NMC-A")
        override_s = F.Series(self.cell_a, mass_mg=8.0)
        self.assertEqual(override_s.mass_mg, 8.0)

        self.assertEqual(F.parse_cycles("1, 2, 5-7，2；0, 10～11"), [1, 2, 5, 6, 7, 10, 11])
        self.assertEqual(F.cycle_ranges([1, 2, 3, 7, 9, 10]), "1–3、7、9–10")
        self.assertEqual(F.cycle_ranges([]), "")

    def test_build_all_four_kinds_and_languages(self):
        for kind, extra in (
            ("profiles", {"p_cycles": "1, 2", "p_arrange": "by_cycle"}),
            ("cycling", {"c_metrics": ["dchg_cap", "CE", "retention", "dV"]}),
            ("vt", {"t_cycles": "1-2", "t_arrange": "overlay", "t_zero": "cycle"}),
            ("dqdv", {"d_cycles": "2", "d_arrange": "by_cycle"}),
        ):
            for lang in ("en", "zh"):
                opts = dict(extra, lang=lang)
                with F.build(kind, [self.series_a, self.series_b], opts) as res:
                    self.assertGreaterEqual(len(res.panels), 1)
                    self.assertGreaterEqual(len(res.axes), 1)
                    if lang == "zh":
                        self.assertTrue(res.cjk)
                    png = F.render_png(res, dpi=100)
                    self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))
                    with Image.open(io.BytesIO(png)) as img:
                        self.assertGreater(img.width, 100)
                        self.assertGreater(img.height, 100)
                # 离开 with 后自动 close，再次渲染应报错
                with self.assertRaises(ValueError):
                    F.render_png(res)

    def test_profiles_arrangements_and_axis_limits(self):
        for arrange in ("by_cycle", "by_cell", "all"):
            with F.build(
                "profiles",
                [self.series_a, self.series_b],
                {"p_cycles": "1, 2", "p_arrange": arrange, "xmin": 0.0, "xmax": 1.5, "ymin": 2.8, "ymax": 4.3},
            ) as res:
                for ax in res.axes:
                    self.assertEqual(ax.get_xlim(), (0.0, 1.5))
                    self.assertEqual(ax.get_ylim(), (2.8, 4.3))

    def test_capacity_units_and_missing_mass_warning(self):
        # mAh -> mAh/g (mass=10 mg => *100) -> mAh/cm² (area=2.0 => *0.5) -> %
        s = F.Series(self.cell_a, label="Cell-1", area_cm2=2.0)
        with F.build("profiles", [s], {"p_cycles": "1", "p_show": "charge", "cap_unit": "mAh"}) as r_mah:
            q_mah = r_mah.panels[0]["curves"][0][1][-1]
            self.assertAlmostEqual(q_mah, 1.2, places=4)
        with F.build("profiles", [s], {"p_cycles": "1", "p_show": "charge", "cap_unit": "mAh/g"}) as r_sp:
            q_sp = r_sp.panels[0]["curves"][0][1][-1]
            self.assertAlmostEqual(q_sp, 120.0, places=3)
            self.assertIn("mAh g$^{-1}$", r_sp.panels[0]["xlabel"])
        with F.build("profiles", [s], {"p_cycles": "1", "p_show": "charge", "cap_unit": "mAh/cm²"}) as r_ar:
            q_ar = r_ar.panels[0]["curves"][0][1][-1]
            self.assertAlmostEqual(q_ar, 0.6, places=4)
            self.assertIn("mAh cm$^{-2}$", r_ar.panels[0]["xlabel"])
        with F.build("profiles", [s], {"p_cycles": "1", "p_show": "discharge", "cap_unit": "%"}) as r_pct:
            q_pct = r_pct.panels[0]["curves"][0][1][-1]
            self.assertAlmostEqual(q_pct, 100.0, places=3)

        # 缺质量时给出提示不崩溃
        no_mass_cell = make_synthetic_cell("no_mass.cex", n_cycles=2, mass_mg=None)
        no_mass_s = F.Series(no_mass_cell, label="NoMass")
        with F.build("profiles", [no_mass_s], {"p_cycles": "1", "cap_unit": "mAh/g"}) as r_warn:
            self.assertTrue(any("活性物质质量" in w for w in r_warn.warnings))
            self.assertTrue(any("活性物质质量" in n for n in r_warn.notes))

    def test_empty_cycle_and_empty_series_notes(self):
        with F.build("profiles", [self.series_a], {"p_cycles": "99"}) as res:
            self.assertEqual(res.panels, [])
            self.assertTrue(any("第 99 圈" in n for n in res.notes))
            self.assertTrue(any("第 99 圈" in w for w in res.warnings))
            png = F.render_png(res, dpi=80)
            self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))

        with F.build("profiles", [], {}) as empty_res:
            self.assertEqual(empty_res.panels, [])
            self.assertTrue(any("请先添加数据文件" in n for n in empty_res.notes))

    def test_save_png_svg_pdf_eps_tiff_atomic(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = Path(tmpdir)
            with F.build("profiles", [self.series_a, self.series_b], {"p_cycles": "1, 2", "lang": "zh"}) as res:
                for ext, magic in (
                    (".png", b"\x89PNG\r\n\x1a\n"),
                    (".svg", b"<"),
                    (".pdf", b"%PDF-"),
                    (".eps", b"%!PS-Adobe-"),
                    (".tiff", b""),
                ):
                    target = root / f"figure{ext}"
                    saved = F.save(res, target, dpi=120)
                    self.assertEqual(saved, target)
                    data = target.read_bytes()
                    self.assertGreater(len(data), 100)
                    if magic:
                        self.assertTrue(data.lstrip().startswith(magic), f"{ext} 头部异常")
                # 不支持格式报错且不留临时文件
                with self.assertRaises(ValueError):
                    F.save(res, root / "bad.jpg")
                leftovers = [p for p in root.iterdir() if p.name.startswith(".plot_")]
                self.assertEqual(leftovers, [])

    def test_export_xlsx_curves_cycles_and_info(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            xlsx_path = Path(tmpdir) / "export_test.xlsx"
            opts = {"p_cycles": "1, 2", "p_arrange": "by_cycle", "lang": "zh", "cap_unit": "mAh/g"}
            with F.build("profiles", [self.series_a, self.series_b], opts) as res:
                out = E.export_xlsx(xlsx_path, res, [self.series_a, self.series_b], opts)
                self.assertEqual(out, xlsx_path)
                self.assertTrue(xlsx_path.exists())

                wb = load_workbook(xlsx_path, data_only=True)
                try:
                    # 2 个子图 sheet + 2 个循环 sheet + 1 个文件信息 sheet = 5
                    self.assertEqual(len(wb.sheetnames), 5)
                    ws0 = wb.worksheets[0]
                    # 每条曲线 2 列，第 1 圈 2 电池 * 充放电 2 条 = 4 条曲线 = 8 列
                    self.assertEqual(ws0.max_column, 8)
                    self.assertNotIn("$", str(ws0.cell(2, 1).value))
                    self.assertIn("mAh g^-1", str(ws0.cell(2, 1).value))
                    # 校验导出曲线末值与 panels 精确吻合
                    expected_q = res.panels[0]["curves"][0][1]
                    self.assertAlmostEqual(ws0.cell(3, 1).value, float(expected_q[0]), places=5)
                    self.assertAlmostEqual(
                        ws0.cell(3 + len(expected_q) - 1, 1).value,
                        float(expected_q[-1]),
                        places=4,
                    )

                    # 循环表校验（第 3 张 sheet 为 series_a）
                    ws_cyc = wb.worksheets[2]
                    self.assertEqual(ws_cyc.max_column, 11)
                    self.assertEqual(ws_cyc.cell(2, 1).value, 1)
                    self.assertAlmostEqual(ws_cyc.cell(2, 2).value, 1.2, places=4)
                    self.assertAlmostEqual(ws_cyc.cell(2, 3).value, 1.14, places=4)
                    self.assertAlmostEqual(ws_cyc.cell(2, 6).value, 95.0, places=3)

                    # 文件信息表
                    ws_info = wb.worksheets[-1]
                    self.assertEqual(ws_info.cell(2, 5).value, 10.0)
                    self.assertEqual(ws_info.cell(3, 5).value, 12.5)
                finally:
                    wb.close()

            with self.assertRaises(ValueError):
                E.export_xlsx(Path(tmpdir) / "bad.csv", mock.MagicMock(panels=[]), [])

    def test_png_to_dib_and_clipboard_win32_safety(self):
        # 构造带透明通道的 RGBA PNG，验证 png_to_dib 正确剥离 14 字节 BMP 头并转为 24-bit DIB
        img = Image.new("RGBA", (32, 20), (47, 95, 158, 128))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        dib = E.png_to_dib(buf.getvalue())
        bi_size, width, height, planes, bit_count = struct.unpack_from("<IiiHH", dib, 0)
        self.assertEqual(bi_size, 40)
        self.assertEqual(width, 32)
        self.assertEqual(height, 20)
        self.assertEqual(planes, 1)
        self.assertEqual(bit_count, 24)

        with self.assertRaises(ValueError):
            E.png_to_dib(b"")

        # 校验 Windows 64 位 ctypes API 签名（指针全部 64 位宽度）
        if sys.platform == "win32":
            k32, u32 = E._load_win32_clipboard_apis()
            ptr_size = ctypes.sizeof(ctypes.c_void_p)
            self.assertEqual(ctypes.sizeof(k32.GlobalAlloc.restype), ptr_size)
            self.assertEqual(ctypes.sizeof(k32.GlobalLock.restype), ptr_size)
            self.assertEqual(ctypes.sizeof(k32.GlobalFree.argtypes[0]), ptr_size)
            self.assertEqual(ctypes.sizeof(u32.SetClipboardData.restype), ptr_size)
            self.assertEqual(ctypes.sizeof(u32.SetClipboardData.argtypes[1]), ptr_size)

        # 用 mock 验证剪贴板内存所有权与各错误分支清理（不污染用户真实剪贴板）
        copied = bytearray()

        def fake_memmove(dst, src, size):
            copied[:] = src[:size]

        # 1) 成功路径：不调用 GlobalFree，必须调用 CloseClipboard
        k32_ok = mock.MagicMock()
        k32_ok.GlobalAlloc.return_value = 0x123456789ABCDEF0
        k32_ok.GlobalLock.return_value = 0x1000
        u32_ok = mock.MagicMock()
        u32_ok.OpenClipboard.return_value = 1
        u32_ok.EmptyClipboard.return_value = 1
        u32_ok.SetClipboardData.return_value = 0x123456789ABCDEF0

        E._copy_dib_to_clipboard(dib, kernel32=k32_ok, user32=u32_ok, memmove=fake_memmove)
        self.assertEqual(bytes(copied), dib)
        u32_ok.SetClipboardData.assert_called_once_with(8, 0x123456789ABCDEF0)
        u32_ok.CloseClipboard.assert_called_once()
        k32_ok.GlobalUnlock.assert_called_once_with(0x123456789ABCDEF0)
        k32_ok.GlobalFree.assert_not_called()

        # 2) GlobalAlloc 失败
        k32_alloc_fail = mock.MagicMock()
        k32_alloc_fail.GlobalAlloc.return_value = 0
        with self.assertRaises(OSError):
            E._copy_dib_to_clipboard(dib, kernel32=k32_alloc_fail, user32=u32_ok, memmove=fake_memmove)
        k32_alloc_fail.GlobalFree.assert_not_called()

        # 3) GlobalLock / OpenClipboard / SetClipboardData 失败均须释放 GlobalFree
        k32_lock_fail = mock.MagicMock()
        k32_lock_fail.GlobalAlloc.return_value = 0x7777
        k32_lock_fail.GlobalLock.return_value = 0
        with self.assertRaises(OSError):
            E._copy_dib_to_clipboard(dib, kernel32=k32_lock_fail, user32=u32_ok, memmove=fake_memmove)
        k32_lock_fail.GlobalFree.assert_called_once_with(0x7777)

        k32_open_fail = mock.MagicMock()
        k32_open_fail.GlobalAlloc.return_value = 0x8888
        k32_open_fail.GlobalLock.return_value = 0x2000
        u32_open_fail = mock.MagicMock()
        u32_open_fail.OpenClipboard.return_value = 0
        with mock.patch.object(E.time, "sleep"):
            with self.assertRaises(OSError):
                E._copy_dib_to_clipboard(dib, kernel32=k32_open_fail, user32=u32_open_fail, memmove=fake_memmove)
        u32_open_fail.CloseClipboard.assert_not_called()
        k32_open_fail.GlobalFree.assert_called_once_with(0x8888)

        k32_set_fail = mock.MagicMock()
        k32_set_fail.GlobalAlloc.return_value = 0x9999
        k32_set_fail.GlobalLock.return_value = 0x2000
        u32_set_fail = mock.MagicMock()
        u32_set_fail.OpenClipboard.return_value = 1
        u32_set_fail.EmptyClipboard.return_value = 1
        u32_set_fail.SetClipboardData.return_value = 0
        with self.assertRaises(OSError):
            E._copy_dib_to_clipboard(dib, kernel32=k32_set_fail, user32=u32_set_fail, memmove=fake_memmove)
        u32_set_fail.CloseClipboard.assert_called_once()
        k32_set_fail.GlobalFree.assert_called_once_with(0x9999)

        # 4) 非 Windows 抛 OSError
        with mock.patch.object(E.sys, "platform", "linux"):
            with self.assertRaises(OSError):
                E.copy_png_to_clipboard(buf.getvalue())

    def test_vt_dqdv_cycling_extended_options_and_panel_text(self):
        # cycling: 未完成末圈默认剔除，勾选 include_last 后保留；支持 c_from/c_to
        with F.build("cycling", [self.series_b], {"c_metrics": ["dchg_cap"], "include_last": False}) as r_drop:
            self.assertEqual(list(r_drop.panels[0]["curves"][0][1]), [1.0, 2.0, 3.0])
            self.assertTrue(any("未完成的最后一圈" in n for n in r_drop.notes))
        with F.build(
            "cycling",
            [self.series_b],
            {"c_metrics": ["dchg_cap", "chg_cap"], "include_last": True, "c_from": 2, "c_to": 4},
        ) as r_keep:
            self.assertEqual(list(r_keep.panels[1]["curves"][0][1]), [2.0, 3.0, 4.0])

        # vt: 全测试、by_cell、by_cycle、时间零点与单位、无圈提示
        for opts in (
            {"t_cycles": "", "t_unit": "min", "t_arrange": "overlay"},
            {"t_cycles": "1, 2", "t_unit": "h", "t_arrange": "by_cell", "t_zero": "cycle"},
            {"t_cycles": "1, 2", "t_unit": "s", "t_arrange": "by_cycle", "t_zero": "first"},
            {"t_cycles": "1-3", "t_unit": "d", "t_arrange": "overlay", "t_zero": "test"},
            {"t_cycles": "99", "t_arrange": "overlay"},
        ):
            with F.build("vt", [self.series_a, self.series_b], opts) as r_vt:
                png = F.render_png(r_vt, dpi=80)
                self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))

        # dqdv: by_cell / all + 中文脚注含化学式 + panel_text 导出
        for arrange in ("by_cell", "all"):
            with F.build(
                "dqdv",
                [self.series_a, self.series_b],
                {
                    "d_cycles": "1, 2",
                    "d_arrange": arrange,
                    "lang": "zh",
                    "footnote": "电解液：1 M LiPF_{6} / EC-DMC，AlCl_{3} 添加剂",
                },
            ) as r_dq:
                self.assertGreaterEqual(len(r_dq.panels), 1)
                tsv = F.panel_text(r_dq.panels[0])
                self.assertIn("\t", tsv)
                self.assertNotIn("$", tsv)
                png = F.render_png(r_dq, dpi=90)
                self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_galvaplot_mit_notice_headers(self):
        root = Path(__file__).resolve().parent
        for mod in (
            "plot_textfmt.py",
            "plot_analysis.py",
            "plot_style.py",
            "plot_figures.py",
            "plot_export.py",
        ):
            head = (root / mod).read_text(encoding="utf-8")[:400]
            self.assertIn("Adapted from GalvaPlot (MIT License", head, f"{mod} 缺少 GalvaPlot MIT 声明")
            self.assertIn("THIRD_PARTY_NOTICES.md", head, f"{mod} 缺少 THIRD_PARTY_NOTICES.md 引用")
            self.assertIn("许可证/galvaplot-LICENSE.txt", head, f"{mod} 缺少许可证路径引用")

    def test_thread_safety_concurrent_builds(self):
        kinds = ["profiles", "cycling", "vt", "dqdv"]

        def worker(i: int) -> bytes:
            kind = kinds[i % len(kinds)]
            lang = "zh" if i % 2 else "en"
            with F.build(kind, [self.series_a, self.series_b], {"lang": lang, "p_cycles": "1, 2"}) as res:
                return F.render_png(res, dpi=90)

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(worker, range(8)))
        self.assertEqual(len(results), 8)
        for png in results:
            self.assertTrue(png.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_no_forbidden_gui_or_pyplot_imports(self):
        root = Path(__file__).resolve().parent
        forbidden = ("PySide6", "PyQt5", "PyQt6", "tkinter", "matplotlib.pyplot")
        modules = (
            "plot_textfmt.py",
            "plot_analysis.py",
            "plot_style.py",
            "plot_figures.py",
            "plot_export.py",
        )
        for mod in modules:
            tree = ast.parse((root / mod).read_text(encoding="utf-8"), filename=mod)
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        for bad in forbidden:
                            self.assertFalse(
                                alias.name == bad or alias.name.startswith(bad + "."),
                                f"{mod} 禁止导入 {alias.name}",
                            )
                elif isinstance(node, ast.ImportFrom):
                    base = node.module or ""
                    for bad in forbidden:
                        self.assertFalse(
                            base == bad or base.startswith(bad + "."),
                            f"{mod} 禁止从 {base} 导入",
                        )
                    if base == "matplotlib":
                        for alias in node.names:
                            self.assertNotEqual(alias.name, "pyplot", f"{mod} 禁止导入 pyplot")


if __name__ == "__main__":
    unittest.main()
