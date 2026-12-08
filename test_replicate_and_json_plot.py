"""Synthetic regression tests for:
1. Main discharge (excluding post-rest supplement discharge) & 3.2V plateau ratio (LAND 16B/32B & Neware v17).
2. Replicate cell grouping, drop-high/low trimmed mean summary, and Excel「平行样汇总」sheet.
3. Re-importing exported .extracted.json and 批次记录.json into read_cell() &「曲线作图」(including offline/relocated/legacy fallback).
"""
from __future__ import annotations

import json
from pathlib import Path
import shutil
import tempfile
import time
import tkinter as tk
import unittest

from openpyxl import load_workbook

import battery_extract
from battery_schema import FIELD_LABELS
from cell_model import cell_from_json_dict, cell_to_json_dict, expand_plot_paths, load_extracted_json
from file_drop import receive_drop
from land_extract import extract as extract_land
from land_statistics import CHARGE, DISCHARGE
from neware_app import ExtractorApp
from neware_batch import run_batch
from neware_excel import export_workbook
from neware_extract import extract as extract_neware
import plot_analysis as A
import plot_figures
from plot_figures import Series
from replicate_summary import strip_channel_suffix, summarize_replicates
from test_land_energy import header as header16, marker as marker16, point as point16, step as step16
from test_land_v5_cv import (
    v5_block, v5_cc_block, v5_ctrl, v5_header, v5_marker, v5_plan_block, v5_point, v5_step,
)
from test_neware_extract import write_synthetic_v17_ndax


def _make_v5_channel(
    path: Path,
    *,
    mass_g: float = 0.01,
    c1_chg_Ah: float = 0.00160,
    c1_main_dchg_Ah: float = 0.00155,
    c1_supp_dchg_Ah: float = 0.00001,
    c2_chg_Ah: float = 0.00150,
    c2_dchg_Ah: float = 0.00148,
    c2_3p2v_frac: float = 0.9123,
) -> Path:
    """Create a 2-cycle LAND v5.0 CEX with:
    Cycle 1: CC+CV charge -> main discharge -> rest -> supplement discharge
    Cycle 2: CC+CV charge -> single discharge crossing 3.2 V at exact fraction c2_3p2v_frac.
    """
    blob = bytearray(v5_header(first=CHARGE, mass_g=mass_g))
    blob += v5_block(0xaa, bytes(64))
    blob += v5_plan_block()
    blob += v5_ctrl(0x88, 0x60002, 2)
    blob += v5_ctrl(0x33, 0x201, 1795400000)

    # Cycle 1 charge: CC + CV
    blob += v5_marker(CHARGE, 0, 0x8001)
    blob += v5_step(0x76, ts=1795400000, native=0, step_code=0x8001)
    blob += v5_point(0, 3.20, 0.001, 0.0, 0.0)
    blob += v5_point(1_800_000, 3.55, 0.001, c1_chg_Ah * 0.85, c1_chg_Ah * 0.85 * 3.45)
    blob += v5_step(0x05, ts=1795401800, native=0, step_code=0x8002)
    blob += v5_point(1_800_500, 3.65, 0.0008, c1_chg_Ah * 0.85, c1_chg_Ah * 0.85 * 3.45)
    blob += v5_point(2_400_000, 3.65, 0.0001, c1_chg_Ah, c1_chg_Ah * 3.50)

    # Cycle 1 discharge: main discharge (crosses 3.2V at 95% of total) -> rest -> supplement discharge
    blob += v5_step(0x70, ts=1795402400, native=0, step_code=0x8003)
    blob += v5_point(2_400_100, 3.60, 0.0, 0.0, 0.0)
    blob += v5_point(2_460_000, 3.58, 0.0, 0.0, 0.0)

    q_total_c1 = c1_main_dchg_Ah + c1_supp_dchg_Ah
    blob += v5_marker(DISCHARGE, 0, 0x8004)
    blob += v5_step(0x75, ts=1795402460, native=0, step_code=0x8004)
    blob += v5_point(2_460_100, 3.45, -0.001, 0.0, 0.0)
    blob += v5_point(3_460_100, 3.30, -0.001, c1_main_dchg_Ah * 0.90, c1_main_dchg_Ah * 0.90 * 3.35)
    blob += v5_point(4_060_100, 3.10, -0.001, c1_main_dchg_Ah, c1_main_dchg_Ah * 3.30)

    blob += v5_step(0x70, ts=1795404060, native=0, step_code=0x8005)
    blob += v5_point(4_060_200, 3.15, 0.0, 0.0, 0.0)
    blob += v5_point(4_120_200, 3.16, 0.0, 0.0, 0.0)

    blob += v5_step(0x75, ts=1795404120, native=0, step_code=0x8006)
    blob += v5_point(4_120_300, 3.14, -0.0002, c1_main_dchg_Ah, c1_main_dchg_Ah * 3.30)
    blob += v5_point(4_300_300, 2.50, -0.0002, q_total_c1, q_total_c1 * 3.28)

    # Cycle 2: charge -> single discharge with exact linear crossing at 3.2V
    blob += v5_marker(CHARGE, 1, 0x8007)
    blob += v5_step(0x76, ts=1795404400, native=1, step_code=0x8007)
    blob += v5_point(4_400_000, 3.10, 0.002, 0.0, 0.0)
    blob += v5_point(5_600_000, 3.65, 0.002, c2_chg_Ah, c2_chg_Ah * 3.45)

    # Linear ramp from (q_hi, 3.30V) to (q_lo, 3.10V): midpoint at 3.20V = 0.5 * (q_hi + q_lo) = c2_3p2v_frac * c2_dchg_Ah
    q_cross = c2_dchg_Ah * c2_3p2v_frac
    half_span = min(q_cross * 0.05, (c2_dchg_Ah - q_cross) * 0.5)
    q_hi = q_cross - half_span
    q_lo = q_cross + half_span

    blob += v5_marker(DISCHARGE, 1, 0x8008)
    blob += v5_step(0x75, ts=1795405700, native=1, step_code=0x8008)
    blob += v5_point(5_700_000, 3.45, -0.002, 0.0, 0.0)
    blob += v5_point(6_300_000, 3.35, -0.002, q_hi * 0.5, q_hi * 0.5 * 3.40)
    blob += v5_point(6_800_000, 3.30, -0.002, q_hi, q_hi * 3.35)
    blob += v5_point(6_900_000, 3.10, -0.002, q_lo, q_lo * 3.30)
    blob += v5_point(7_100_000, 2.50, -0.002, c2_dchg_Ah, c2_dchg_Ah * 3.25)

    blob += v5_cc_block(path.stem)
    path.write_bytes(bytes(blob))
    return path


class MainDischargeAndPlateauTests(unittest.TestCase):
    def test_land_v5_main_discharge_and_3p2v_linear_interpolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = _make_v5_channel(
                Path(tmp) / "CELLA_018_5.cex",
                mass_g=0.01,
                c1_chg_Ah=0.0015943,
                c1_main_dchg_Ah=0.0015517,
                c1_supp_dchg_Ah=0.0000105,
                c2_chg_Ah=0.0015000,
                c2_dchg_Ah=0.0014800,
                c2_3p2v_frac=0.9123,
            )
            res = extract_land(p)
            c1, c2 = res["cycles"]
            # Cycle 1 total discharge includes supplement; main discharge excludes supplement.
            self.assertAlmostEqual(c1["charge_specific_capacity_mAh_g"], 159.43, places=3)
            self.assertAlmostEqual(c1["main_discharge_specific_capacity_mAh_g"], 155.17, places=3)
            self.assertAlmostEqual(c1["discharge_specific_capacity_mAh_g"], 156.22, places=3)
            self.assertAlmostEqual(c1["main_discharge_efficiency_percent"], 155.17 / 159.43 * 100.0, places=3)
            self.assertAlmostEqual(c1["efficiency_percent"], 156.22 / 159.43 * 100.0, places=3)
            # Cycle 2 single discharge: main == total and exact 3.2V linear interpolation = 91.23%
            self.assertAlmostEqual(c2["main_discharge_specific_capacity_mAh_g"], 148.0, places=3)
            self.assertAlmostEqual(c2["discharge_3p2v_ratio_percent"], 91.23, places=2)

    def test_land_16b_float_main_discharge_and_3p2v(self):
        # 16B float16 with ranges=(5, 5), mass_g=0.001 (1 mg), V = raw * (5 / 16128)
        v_raw = lambda v: int(round(v / 5.0 * 16128))
        blob = bytearray(header16("float16", CHARGE))
        blob += marker16("float16", CHARGE, 1)
        blob += step16(0x03)
        blob += point16("float16", 10, 0, 0, mode=CHARGE, voltage=v_raw(3.20))
        blob += point16("float16", 20, 160, 560, mode=CHARGE, voltage=v_raw(3.65))
        blob += marker16("float16", DISCHARGE, 1)
        blob += step16(0x02)
        blob += point16("float16", 30, 0, 0, mode=DISCHARGE, voltage=v_raw(3.40))
        blob += point16("float16", 40, 120, 400, mode=DISCHARGE, voltage=v_raw(3.30))
        blob += point16("float16", 50, 140, 460, mode=DISCHARGE, voltage=v_raw(3.10))
        # Midpoint of (120 uAh, 3.30V) -> (140 uAh, 3.10V) is 130 uAh at 3.20V
        blob += step16(0x70)
        blob += point16("float16", 60, 0, 0, mode=CHARGE, voltage=v_raw(3.15))
        blob += step16(0x02)
        blob += point16("float16", 70, 140, 460, mode=DISCHARGE, voltage=v_raw(3.12))
        blob += point16("float16", 80, 150, 490, mode=DISCHARGE, voltage=v_raw(2.50))
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "CELL16_001_1.cex"
            p.write_bytes(bytes(blob))
            res = extract_land(p)
            c1 = res["cycles"][0]
            self.assertAlmostEqual(c1["main_discharge_specific_capacity_mAh_g"], 140.0, places=2)
            self.assertAlmostEqual(c1["discharge_specific_capacity_mAh_g"], 150.0, places=2)
            self.assertAlmostEqual(c1["main_discharge_efficiency_percent"], 140.0 / 160.0 * 100.0, places=2)
            # 130 / 150 * 100 = 86.6667%
            self.assertAlmostEqual(c1["discharge_3p2v_ratio_percent"], 130.0 / 150.0 * 100.0, places=1)

    def test_neware_v17_main_discharge_3p2v_and_all_columns_excel(self):
        # Cycle 1: CC_Chg(1.6 mAh) -> CC_DChg(1.4 mAh, crosses 3.2V at 1.2 mAh) -> Rest -> Supp CC_DChg(0.1 mAh)
        steps = [
            (0, 1, 1, 0, [
                (0, 3.20, 1.0, 0.0, 0.0, 0.0, 0.0),
                (3_600_000, 3.65, 1.0, 1.6, 0.0, 5.6, 0.0),
            ]),
            (0, 2, 2, 3_600_000, [
                (0, 3.50, -1.0, 0.0, 0.0, 0.0, 0.0),
                (2_000_000, 3.30, -1.0, 0.0, 1.1, 0.0, 3.74),
                (2_500_000, 3.10, -1.0, 0.0, 1.3, 0.0, 4.38),
                (3_000_000, 2.50, -1.0, 0.0, 1.4, 0.0, 4.66),
            ]),
            (0, 3, 4, 6_600_000, [
                (0, 2.80, 0.0, 0.0, 0.0, 0.0, 0.0),
                (60_000, 2.90, 0.0, 0.0, 0.0, 0.0, 0.0),
            ]),
            (0, 4, 2, 6_660_000, [
                (0, 2.90, -0.2, 0.0, 0.0, 0.0, 0.0),
                (600_000, 2.50, -0.2, 0.0, 0.1, 0.0, 0.27),
            ]),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            p = write_synthetic_v17_ndax(Path(tmp) / "NW_1-1-1-20260101000000.ndax", steps=steps, scq_value="10000")
            res = extract_neware(p)
            c1 = res["cycles"][0]
            # mass = 10 mg -> 1.4 mAh = 140 mAh/g main; 1.5 mAh = 150 mAh/g total
            self.assertAlmostEqual(c1["main_discharge_specific_capacity_mAh_g"], 140.0, places=3)
            self.assertAlmostEqual(c1["discharge_specific_capacity_mAh_g"], 150.0, places=3)
            # 3.2V crossing: midpoint between (1.1, 3.30) and (1.3, 3.10) -> 1.2 / 1.5 * 100 = 80.0%
            self.assertAlmostEqual(c1["discharge_3p2v_ratio_percent"], 80.0, places=2)
            # Export all 11 columns -> Neware skips index 7 (蓝电能量保持率), gets 10 headers
            manifest = run_batch([p], Path(tmp) / "out", columns=tuple(range(len(FIELD_LABELS))))
            self.assertEqual(manifest["failed"], 0)
            wb = load_workbook(manifest["workbook"])
            try:
                ws = wb[manifest["entries"][0]["sheet_name"]]
                headers = list(next(ws.values))
                self.assertEqual(len(headers), len(FIELD_LABELS) - 1)
                self.assertIn("主放电比容量(不含补放)(mAh/g)", headers)
                self.assertIn("主放电效率(%)", headers)
                self.assertIn("3.2V平台占比(%)", headers)
            finally:
                wb.close()


class ReplicateSummaryTests(unittest.TestCase):
    def test_strip_channel_suffix(self):
        self.assertEqual(strip_channel_suffix("LFP-BATCH-01_018_5"), ("LFP-BATCH-01", True))
        self.assertEqual(strip_channel_suffix("LFP-BATCH-01_1-2-3-20260101120000"), ("LFP-BATCH-01", True))
        self.assertEqual(strip_channel_suffix("SingleCell"), ("SingleCell", False))

    def test_four_channel_trimmed_mean_and_excel_sheet(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 4 replicate channels: ch5 & ch6 are middle, ch7 is highest (dropped), ch8 is lowest (dropped).
            files = [
                _make_v5_channel(root / "MAT-A_018_5.cex", c1_chg_Ah=0.0015920, c1_main_dchg_Ah=0.0015500, c2_3p2v_frac=0.9100),
                _make_v5_channel(root / "MAT-A_018_6.cex", c1_chg_Ah=0.0015966, c1_main_dchg_Ah=0.0015534, c2_3p2v_frac=0.9146),
                _make_v5_channel(root / "MAT-A_018_7.cex", c1_chg_Ah=0.0016100, c1_main_dchg_Ah=0.0015700, c2_3p2v_frac=0.9300),
                _make_v5_channel(root / "MAT-A_018_8.cex", c1_chg_Ah=0.0015800, c1_main_dchg_Ah=0.0015200, c2_3p2v_frac=0.8800),
            ]
            manifest = run_batch(files, root / "out", columns=tuple(range(len(FIELD_LABELS))), replicate_summary="auto")
            self.assertEqual(manifest["failed"], 0)
            self.assertEqual(len(manifest["replicate_summary"]), 1)
            group = manifest["replicate_summary"][0]
            self.assertEqual(group["group"], "MAT-A")
            self.assertTrue(group["trimmed"])
            self.assertEqual(group["kept_channels"], 2)

            statuses = {ch["sample_name"]: ch["status"] for ch in group["channels"]}
            self.assertEqual(statuses["MAT-A_018_7"], "最高剔除")
            self.assertEqual(statuses["MAT-A_018_8"], "最低剔除")
            self.assertEqual(statuses["MAT-A_018_5"], "保留")
            self.assertEqual(statuses["MAT-A_018_6"], "保留")

            tm = group["trimmed_mean"]
            self.assertAlmostEqual(tm["c1"]["charge"], 159.43, places=2)
            self.assertAlmostEqual(tm["c1"]["main_discharge"], 155.17, places=2)
            self.assertAlmostEqual(tm["c1"]["main_efficiency"], 97.33, places=2)
            self.assertAlmostEqual(tm["c2"]["ratio_3p2v"], 91.23, places=2)

            wb = load_workbook(manifest["workbook"])
            try:
                self.assertIn("平行样汇总", wb.sheetnames)
                ws = wb["平行样汇总"]
                rows = list(ws.iter_rows(values_only=True))
                mean_rows = [r for r in rows if r and isinstance(r[0], str) and r[0].startswith("去极值均值")]
                self.assertEqual(len(mean_rows), 1)
                m = mean_rows[0]
                self.assertEqual(m[3], 159.43)   # 首圈充电
                self.assertEqual(m[4], 155.17)   # 首圈主放电(不含补放)
                self.assertEqual(m[6], 97.33)    # 首圈主放电效率
                self.assertEqual(m[13], 91.23)   # 第2圈3.2V平台
            finally:
                wb.close()

            # replicate_summary="off" suppresses the sheet
            no_rep_xlsx = root / "no_rep.xlsx"
            export_workbook(manifest["entries"], no_rep_xlsx, replicate_summary="off")
            wb2 = load_workbook(no_rep_xlsx)
            try:
                self.assertNotIn("平行样汇总", wb2.sheetnames)
            finally:
                wb2.close()

    def test_two_channel_no_trim_and_non_suffix_ignored_in_auto_mode(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a = _make_v5_channel(root / "PAIR_001_1.cex", c1_main_dchg_Ah=0.00150)
            b = _make_v5_channel(root / "PAIR_001_2.cex", c1_main_dchg_Ah=0.00160)
            manifest = run_batch([a, b], root / "out_pair", replicate_summary="auto")
            self.assertEqual(len(manifest["replicate_summary"]), 1)
            self.assertFalse(manifest["replicate_summary"][0]["trimmed"])
            self.assertAlmostEqual(manifest["replicate_summary"][0]["trimmed_mean"]["c1"]["main_discharge"], 155.0, places=2)

            # Two unrelated files without channel suffix -> auto mode creates no replicate group; all mode does.
            u1 = _make_v5_channel(root / "SampleX.cex", c1_main_dchg_Ah=0.00150)
            u2 = _make_v5_channel(root / "SampleY.cex", c1_main_dchg_Ah=0.00160)
            m_auto = run_batch([u1, u2], root / "out_auto", replicate_summary="auto")
            self.assertEqual(m_auto["replicate_summary"], [])
            records = [
                (e, json.loads(Path(e["data"]).read_text(encoding="utf-8")))
                for e in m_auto["entries"]
            ]
            self.assertEqual(len(summarize_replicates(records, mode="all")), 1)


class JsonReimportPlotTests(unittest.TestCase):
    def test_json_roundtrip_offline_relocated_and_legacy_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            src1 = _make_v5_channel(root / "JPLOT_018_5.cex", c1_chg_Ah=0.00159, c1_main_dchg_Ah=0.00155)
            src2 = _make_v5_channel(root / "JPLOT_018_6.cex", c1_chg_Ah=0.00161, c1_main_dchg_Ah=0.00156)
            manifest = run_batch([src1, src2], root / "export_out")
            self.assertEqual(manifest["failed"], 0)
            run_dir = Path(manifest["run_directory"])
            json1 = Path(manifest["entries"][0]["data"])
            payload = json.loads(json1.read_text(encoding="utf-8"))
            self.assertIn("plot_profile", payload)
            self.assertGreater(len(payload["plot_profile"]["steps"]), 0)

            # 1) When original .cex is intact, read_cell loads full-resolution source via JSON
            live_cell = battery_extract.read_cell(json1)
            self.assertEqual(live_cell.info.get("loaded_from"), "json_original_source")
            live_table = A.cycle_table(live_cell, "dchg/chg")

            # 2) Relocate export folder and delete originals completely -> offline embedded profile still works!
            relocated = root / "moved_results"
            shutil.copytree(run_dir, relocated)
            src1.unlink()
            src2.unlink()
            shutil.rmtree(run_dir)

            moved_manifest = relocated / "批次记录.json"
            expanded = expand_plot_paths([moved_manifest])
            self.assertEqual(len(expanded), 2)
            self.assertTrue(all(p.is_file() and p.suffix == ".json" for p in expanded))

            # Folder drop of relocated result directory also finds the exported JSONs
            expanded_dir = expand_plot_paths([relocated])
            self.assertEqual(expanded_dir, expanded)

            offline_cells = [battery_extract.read_cell(p) for p in expanded]
            self.assertTrue(all(c.info.get("loaded_from") == "json_embedded_profile" for c in offline_cells))
            offline_table = A.cycle_table(offline_cells[0], "dchg/chg")
            self.assertEqual(len(offline_table), len(live_table))
            self.assertAlmostEqual(offline_table[0]["dchg_mAh"], live_table[0]["dchg_mAh"], places=5)
            self.assertAlmostEqual(offline_table[0]["chg_mAh"], live_table[0]["chg_mAh"], places=5)

            # All 4 plot kinds render cleanly from offline JSON cells
            series = [Series(cell=c) for c in offline_cells]
            self.assertEqual([s.label for s in series], ["JPLOT_018_5", "JPLOT_018_6"])
            for kind in ("profiles", "cycling", "vt", "dqdv"):
                res = plot_figures.build(kind, series, {"include_last": True, "p_cycles": "1, 2", "d_cycles": "2"})
                try:
                    png = plot_figures.render_png(res, dpi=100)
                    self.assertTrue(png.startswith(b"\x89PNG"))
                    self.assertGreater(len(res.panels), 0)
                finally:
                    res.close()

            # 3) Legacy .extracted.json without plot_profile and missing source -> summary_only fallback
            legacy_path = root / "legacy_sample.extracted.json"
            legacy_data = dict(payload)
            legacy_data.pop("plot_profile", None)
            legacy_path.write_text(json.dumps(legacy_data, ensure_ascii=False), encoding="utf-8")
            legacy_cell = load_extracted_json(legacy_path)
            self.assertTrue(legacy_cell.info.get("summary_only"))

            res_cyc = plot_figures.build("cycling", [Series(cell=legacy_cell)], {"include_last": True})
            try:
                self.assertGreater(len(res_cyc.panels), 0)
                self.assertTrue(plot_figures.render_png(res_cyc, dpi=90).startswith(b"\x89PNG"))
            finally:
                res_cyc.close()

            res_prof = plot_figures.build("profiles", [Series(cell=legacy_cell)], {})
            try:
                self.assertEqual(res_prof.panels, [])
                self.assertTrue(any("循环性能" in w for w in res_prof.warnings))
            finally:
                res_prof.close()

            # 4) cell_to_json_dict decimation respects max_points while preserving endpoints
            dec = cell_to_json_dict(offline_cells[0], max_points=64)
            rebuilt = cell_from_json_dict(dec, path=expanded[0])
            self.assertEqual(len(rebuilt.steps), len(offline_cells[0].steps))
            self.assertAlmostEqual(rebuilt.steps[0].capacity_mAh, offline_cells[0].steps[0].capacity_mAh, places=6)


class JsonPlotUiIntegrationTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        try:
            self.root = tk.Tk()
        except tk.TclError as exc:
            self._tmp.cleanup()
            self.skipTest(f"Tk display unavailable: {exc}")
        self.root.withdraw()
        self.app = ExtractorApp(self.root, settings_path=self.tmp / "设置.json")
        self.panel = self.app.plot_panel

    def tearDown(self):
        try:
            self.panel.cleanup()
            self.root.destroy()
        finally:
            self._tmp.cleanup()

    def _wait_idle(self, timeout: float = 20.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.root.update()
            if not self.panel.busy and self.panel.events.empty():
                self.root.update()
                if not self.panel.busy and self.panel.events.empty():
                    return
            time.sleep(0.02)
        self.fail("PlotPanel did not become idle in time.")

    def test_drop_batch_manifest_json_and_legacy_summary_autoswitch(self):
        src1 = _make_v5_channel(self.tmp / "UI_001_1.cex")
        src2 = _make_v5_channel(self.tmp / "UI_001_2.cex")
        manifest = run_batch([src1, src2], self.tmp / "batch_out")
        manifest_path = Path(manifest["run_directory"]) / "批次记录.json"
        # Delete raw .cex so UI plotting exercises embedded JSON profile path
        src1.unlink()
        src2.unlink()

        # Dropping 批次记录.json from tab 0 automatically routes to「曲线作图」(tab 1) and plots
        self.app.notebook.select(0)
        action = receive_drop(self.app, self.root.tk.call("list", str(manifest_path)))
        self.assertEqual(action, "copy")
        self.assertEqual(self.app.notebook.index("current"), 1)
        self._wait_idle()
        self.assertEqual(len(self.panel.series), 2)
        self.assertIsNotNone(self.panel.last_png)
        self.assertTrue(self.panel.last_png.startswith(b"\x89PNG"))

        # Legacy summary-only JSON auto-switches PlotPanel to "cycling"
        self.panel.clear()
        self.panel.set_kind("profiles")
        j_data = json.loads(Path(manifest["entries"][0]["data"]).read_text(encoding="utf-8"))
        j_data.pop("plot_profile", None)
        legacy = self.tmp / "old_only.extracted.json"
        legacy.write_text(json.dumps(j_data, ensure_ascii=False), encoding="utf-8")
        self.panel.add_paths([legacy])
        self._wait_idle()
        self.assertEqual(self.panel.kind_var.get(), "cycling")
        self.assertIsNotNone(self.panel.last_png)

        # Verify new UI controls (11 export fields + replicate_summary preference)
        self.assertEqual(len(self.app.field_vars), len(FIELD_LABELS))
        self.assertTrue(self.app.replicate_summary.get())
        self.app.replicate_summary_box.invoke()
        self.assertFalse(self.app.replicate_summary.get())
        self.assertFalse(self.app.preferences.get_flag("replicate_summary", True))


if __name__ == "__main__":
    unittest.main()
