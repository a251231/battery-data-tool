"""Unit tests for CHI EIS/CV parsing, delimited-text handling, and text_batch export."""
from __future__ import annotations

import csv
import math
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from openpyxl import Workbook, load_workbook

import text_batch
from text_batch import (
    MERGE_MODES,
    add_sheet,
    peak_tables,
    run_text_batch,
    save_tables,
    table_data,
    text_identity,
    text_source_root,
)
import text_extract
from text_extract import (
    cv_columns,
    delimiter_for,
    detect_kind,
    eis_columns,
    find_peaks,
    numeric_or_text,
    parse_text,
    read_text,
    split_cv,
    validate_ranges,
)


def make_eis_text(header="Freq/Hz, Z'/ohm, Z\"/ohm, Z/ohm, Phase/deg", rows=None, extra_lines=()):
    if rows is None:
        rows = [
            "1.000e+5, 10.5, -2.5, 10.7935, -13.39",
            "1.000e+4, 15.0, -5.0, 15.8114, -18.43",
        ]
    lines = [
        "May 12, 2025   14:20:00",
        "A.C. Impedance",
        "File: sample_eis.txt",
        "Instrument Model: CHI660E",
        "Init E (V) = 0.01",
        "High Frequency (Hz) = 1e+5",
        "",
        header,
        *rows,
        *extra_lines,
    ]
    return "\n".join(lines) + "\n"


def make_cv_rows(cycles_count=2, partial_tail=True):
    """Build deterministic CV points turning at High E=1.0 and Low E=0.0 (step 0.25)."""
    # One full cycle: up 0.0->1.0, down 1.0->0.0 (2 boundary reversals).
    up = [0.0, 0.25, 0.5, 0.75, 1.0]
    down = [0.75, 0.5, 0.25, 0.0]
    potentials = [0.0]
    for _ in range(cycles_count):
        potentials.extend(up[1:])
        potentials.extend(down)
    if partial_tail:
        potentials.extend([0.25, 0.5])
    return [[e, round((e - 0.5) * 1e-3, 9)] for e in potentials]


def make_cv_text(rows, header="Potential/V, Current/A", include_bounds=True, extra_meta=()):
    lines = [
        "May 12, 2025   15:00:00",
        "Cyclic Voltammetry",
        "File: sample_cv.txt",
        "Instrument Model: CHI660E",
    ]
    if include_bounds:
        lines.extend([
            "High E (V) = 1.0",
            "Low E (V) = 0.0",
            "Sample Interval (V) = 0.25",
        ])
    lines.extend(extra_meta)
    lines.extend(["", header])
    for row in rows:
        lines.append(", ".join(f"{v:g}" for v in row))
    return "\n".join(lines) + "\n"


class ReadTextTests(unittest.TestCase):
    def test_utf8_without_and_with_bom(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            plain = root / "utf8.txt"
            bom = root / "utf8_bom.txt"
            sample = "编号,电压\n001,3.7\n"
            plain.write_bytes(sample.encode("utf-8"))
            bom.write_bytes(sample.encode("utf-8-sig"))
            text1, enc1 = read_text(plain)
            text2, enc2 = read_text(bom)
            self.assertEqual((text1, enc1), (sample, "utf-8-sig"))
            self.assertEqual((text2, enc2), (sample, "utf-8-sig"))
            self.assertFalse(text2.startswith("\ufeff"))

    def test_utf16_le_and_be_with_bom(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            sample = "电位/V\t电流/A\n0.1\t0.002\n"
            le_path = root / "utf16le.txt"
            be_path = root / "utf16be.txt"
            le_path.write_bytes(b"\xff\xfe" + sample.encode("utf-16-le"))
            be_path.write_bytes(b"\xfe\xff" + sample.encode("utf-16-be"))
            self.assertEqual(read_text(le_path), (sample, "UTF-16"))
            self.assertEqual(read_text(be_path), (sample, "UTF-16"))

    def test_gb18030_chinese_text(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "gb.txt"
            sample = "样品名称,阻抗实部\n正极材料,12.5\n"
            path.write_bytes(sample.encode("gb18030"))
            text, enc = read_text(path)
            self.assertEqual(text, sample)
            self.assertEqual(enc, "gb18030")

    def test_rejects_nul_character(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            nul_file = root / "nul.txt"
            nul_file.write_bytes(b"a,b\x00\n1,2\n")
            with self.assertRaisesRegex(ValueError, "空字符"):
                read_text(nul_file)
            # BOM-less UTF-16LE ASCII text contains NUL bytes and must be rejected.
            bomless = root / "utf16_no_bom.txt"
            bomless.write_bytes("a,b\n1,2\n".encode("utf-16-le"))
            with self.assertRaisesRegex(ValueError, "空字符"):
                read_text(bomless)

    def test_rejects_invalid_encoding_bytes(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "bad.txt"
            path.write_bytes(b"\xff\x81\x80\xff")
            with self.assertRaisesRegex(ValueError, "无法识别文本编码"):
                read_text(path)


class DetectDelimiterNumericTests(unittest.TestCase):
    def test_detect_kind(self):
        self.assertEqual(detect_kind("Header\nA.C. Impedance\n"), "EIS")
        self.assertEqual(detect_kind("Header\ncyclic voltammetry\n"), "CV")
        self.assertEqual(detect_kind("x,y\n1,2\n"), "通用")
        # Keyword past the first 30 lines should not misclassify ordinary tables.
        late = "\n".join(["1,2"] * 35 + ["A.C. Impedance"])
        self.assertEqual(detect_kind(late), "通用")

    def test_delimiter_for_auto_and_manual(self):
        self.assertEqual(delimiter_for("a,b,c\n1,2,3"), ",")
        self.assertEqual(delimiter_for("a\tb\tc\n1\t2\t3"), "\t")
        self.assertEqual(delimiter_for("a;b;c\n1;2;3"), ";")
        self.assertIsNone(delimiter_for("a   b   c\n1   2   3"))
        self.assertEqual(delimiter_for("a\tb", "逗号"), ",")
        self.assertEqual(delimiter_for("a,b", "制表符"), "\t")
        self.assertEqual(delimiter_for("a,b", "分号"), ";")
        self.assertIsNone(delimiter_for("a,b", "空白"))

    def test_numeric_or_text_rules(self):
        self.assertIsNone(numeric_or_text(""))
        self.assertIsNone(numeric_or_text("   "))
        self.assertEqual(numeric_or_text("0"), 0)
        self.assertIsInstance(numeric_or_text("0"), int)
        self.assertEqual(numeric_or_text("-42"), -42)
        self.assertEqual(numeric_or_text("001"), "001")
        self.assertEqual(numeric_or_text("-007"), "-007")
        self.assertEqual(numeric_or_text("00"), "00")
        self.assertEqual(numeric_or_text("123456789012345"), 123456789012345)
        self.assertEqual(numeric_or_text("1234567890123456"), "1234567890123456")
        self.assertAlmostEqual(numeric_or_text("1.23e-4"), 1.23e-4)
        self.assertAlmostEqual(numeric_or_text("-5.5E+2"), -550.0)
        self.assertEqual(numeric_or_text("1.2345678901234567"), "1.2345678901234567")
        for non_finite in ("inf", "-inf", "+inf", "nan", "NaN", "1e400", "-1e400"):
            self.assertEqual(numeric_or_text(non_finite), non_finite)

    def test_generic_header_inference_and_explicit_modes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            with_header = root / "with_header.csv"
            with_header.write_text("编号,电压,电流\n001,3.7,1.5e-3\n002,3.8,inf\n", encoding="utf-8")
            parsed = parse_text(with_header)
            self.assertEqual(parsed["kind"], "通用")
            self.assertEqual(parsed["headers"], ["编号", "电压", "电流"])
            self.assertEqual(parsed["rows"], [["001", 3.7, 0.0015], ["002", 3.8, "inf"]])

            no_header = parse_text(with_header, header="无表头")
            self.assertIsNone(no_header["headers"])
            self.assertEqual(no_header["rows"][0], ["编号", "电压", "电流"])
            self.assertEqual(len(no_header["rows"]), 3)

            numeric_first = root / "numeric.tsv"
            numeric_first.write_text("1\t2\n3\t4\n", encoding="utf-8")
            auto_num = parse_text(numeric_first)
            self.assertIsNone(auto_num["headers"])
            self.assertEqual(auto_num["rows"], [[1, 2], [3, 4]])

            forced_header = parse_text(numeric_first, header="首行为表头")
            self.assertEqual(forced_header["headers"], ["1", "2"])
            self.assertEqual(forced_header["rows"], [[3, 4]])

            spaced = root / "spaced.txt"
            spaced.write_text("A  B\n001  2.5\n", encoding="utf-8")
            parsed_spaced = parse_text(spaced, delimiter="空白")
            self.assertEqual(parsed_spaced["headers"], ["A", "B"])
            self.assertEqual(parsed_spaced["rows"], [["001", 2.5]])


class EisParseAndExportTests(unittest.TestCase):
    def test_chi_standard_five_columns_full_and_simple_export(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "eis.txt"
            path.write_text(make_eis_text(rows=[
                "1.000e+5, 10.5, -2.5, 10.7935, -13.39",
                "",
                "   ",
                "1.000e+4, 15.0, -5.0, 15.8114, -18.43",
            ]), encoding="utf-8")
            result = parse_text(path)
            self.assertEqual(result["kind"], "EIS")
            self.assertEqual(result["columns"], {"z_real": 1, "z_imag": 2})
            self.assertEqual(result["metadata"]["Init E (V)"], "0.01")
            self.assertEqual(result["metadata"]["Instrument Model"], "CHI660E")
            self.assertEqual(len(result["rows"]), 2)

            full_rows, full_headers = table_data(result, {"eis_simple": False})
            self.assertEqual(full_headers, 1)
            self.assertEqual(full_rows[0], ["Freq/Hz", "Z'/ohm", 'Z"/ohm', "Z/ohm", "Phase/deg", '-Z"/ohm'])
            self.assertEqual(full_rows[1], [100000.0, 10.5, -2.5, 10.7935, -13.39, 2.5])
            self.assertEqual(full_rows[2], [10000.0, 15.0, -5.0, 15.8114, -18.43, 5.0])

            simple_rows, simple_headers = table_data(result, {"eis_simple": True})
            self.assertEqual(simple_headers, 1)
            self.assertEqual(simple_rows, [["Z'/ohm", '-Z"/ohm'], [10.5, 2.5], [15.0, 5.0]])

    def test_eis_reordered_columns_and_unicode_primes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            swapped = root / "swapped_eis.txt"
            swapped.write_text(make_eis_text(
                header="Freq/Hz, Z\"/ohm, Z'/ohm, Phase/deg, Z/ohm",
                rows=["1000, -4.2, 12.8, -18.2, 13.47"],
            ), encoding="utf-8")
            result = parse_text(swapped)
            self.assertEqual(result["columns"], {"z_real": 2, "z_imag": 1})
            simple_rows, _ = table_data(result, {"eis_simple": True})
            self.assertEqual(simple_rows, [["Z'/ohm", '-Z"/ohm'], [12.8, 4.2]])
            full_rows, _ = table_data(result, {"eis_simple": False})
            self.assertEqual(full_rows[1][-1], 4.2)

            unicode_tab = root / "unicode_eis.tsv"
            unicode_tab.write_text(make_eis_text(
                header="Freq/Hz\t|Z|/ohm\tZ′/ohm\tPhase/deg\tZ″/ohm",
                rows=["1000\t13.47\t12.8\t-18.2\t-4.2"],
            ), encoding="utf-8")
            result_u = parse_text(unicode_tab)
            self.assertEqual(result_u["columns"], {"z_real": 2, "z_imag": 4})
            simple_u, _ = table_data(result_u, {"eis_simple": True})
            self.assertEqual(simple_u, [["Z'/ohm", '-Z"/ohm'], [12.8, 4.2]])

            # Whitespace-delimited EIS works via the delim is None branch.
            ws_eis = root / "ws_eis.txt"
            ws_eis.write_text(make_eis_text(
                header="Freq/Hz   Z'/ohm   Z\"/ohm   Z/ohm   Phase/deg",
                rows=["1000   8.0   -3.0   8.54   -20.5"],
            ), encoding="utf-8")
            result_ws = parse_text(ws_eis)
            self.assertEqual(result_ws["rows"], [[1000.0, 8.0, -3.0, 8.54, -20.5]])

    def test_eis_missing_or_ambiguous_impedance_columns_raises(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            missing = root / "missing_z.txt"
            missing.write_text(make_eis_text(
                header="Freq/Hz, |Z|/ohm, Phase/deg, Time/s, Current/A",
                rows=["1000, 10.0, -5.0, 1.0, 0.01"],
            ), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, r"EIS 文件缺少可识别的 Z'/Z\" 阻抗列"):
                parse_text(missing)

            # Already-negated -Z"/ohm must not be misidentified as Z"/ohm and double-negated.
            neg_only = root / "neg_only.txt"
            neg_only.write_text(make_eis_text(
                header="Freq/Hz, Z'/ohm, -Z\"/ohm, Z/ohm, Phase/deg",
                rows=["1000, 10.0, 5.0, 11.18, -26.5"],
            ), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, r"EIS 文件缺少可识别的 Z'/Z\" 阻抗列"):
                parse_text(neg_only)

            with self.assertRaisesRegex(ValueError, r"重复"):
                eis_columns(["Freq/Hz", "Z'/ohm", "Z'/ohm", 'Z"/ohm', "Phase/deg"])

    def test_eis_bad_data_row_reports_exact_line_number(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            # Header is line 8; row 1 = line 9; blank = line 10; bad row = line 11.
            bad_val = root / "bad_val.txt"
            bad_val.write_text(make_eis_text(rows=[
                "1000, 10.0, -2.0, 10.2, -11.3",
                "",
                "500, bad_num, -3.0, 11.0, -15.0",
            ]), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "EIS 第 11 行"):
                parse_text(bad_val)

            bad_nan = root / "bad_nan.txt"
            bad_nan.write_text(make_eis_text(rows=[
                "1000, 10.0, -2.0, 10.2, -11.3",
                "500, 11.0, nan, 11.0, -15.0",
            ]), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "EIS 第 10 行"):
                parse_text(bad_nan)

            bad_cols = root / "bad_cols.txt"
            bad_cols.write_text(make_eis_text(rows=[
                "1000, 10.0, -2.0, 10.2, -11.3",
                "500, 11.0, -3.0",
            ]), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "EIS 第 10 行"):
                parse_text(bad_cols)

            # Unclosed CSV quote on line 10 must report line 10, not silently swallow line 11.
            bad_quote = root / "bad_quote.txt"
            bad_quote.write_text(make_eis_text(rows=[
                "1000, 10.0, -2.0, 10.2, -11.3",
                '500,"11.0,-3.0,11.4,-15.0',
                "200, 12.0, -4.0, 12.6, -18.4",
            ]), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "EIS 第 10 行"):
                parse_text(bad_quote)

            # Whitespace-delimited bad line also reports exact line number.
            bad_ws = root / "bad_ws.txt"
            bad_ws.write_text(make_eis_text(
                header="Freq/Hz  Z'/ohm  Z\"/ohm  Z/ohm  Phase/deg",
                rows=[
                    "1000  10.0  -2.0  10.2  -11.3",
                    "500  11.0  inf  11.0  -15.0",
                ],
            ), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "EIS 第 10 行"):
                parse_text(bad_ws)

    def test_eis_uses_single_csv_reader_for_data_rows(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "many_rows.txt"
            rows = [f"{1000 - i}, {10 + i * 0.1:.3f}, {-2 - i * 0.05:.3f}, 11.0, -10.0" for i in range(50)]
            path.write_text(make_eis_text(rows=rows), encoding="utf-8")
            calls = []
            real_reader = csv.reader

            def counting_reader(*args, **kwargs):
                calls.append(1)
                return real_reader(*args, **kwargs)

            with patch.object(text_extract.csv, "reader", side_effect=counting_reader):
                result = parse_text(path)
            self.assertEqual(len(result["rows"]), 50)
            # One call for the header line and one single-pass call for all 50 data rows.
            self.assertLessEqual(len(calls), 2)


class CvParseSplitPeaksTests(unittest.TestCase):
    def test_cv_multi_cycle_split_partial_tail_and_export_modes(self):
        with tempfile.TemporaryDirectory() as folder:
            rows = make_cv_rows(cycles_count=2, partial_tail=True)
            path = Path(folder) / "cv.txt"
            path.write_text(make_cv_text(rows), encoding="utf-8")
            result = parse_text(path)
            self.assertEqual(result["kind"], "CV")
            self.assertEqual(result["columns"], {"potential": 0, "current": 1})
            self.assertEqual(len(result["cycles"]), 3)
            self.assertEqual(sum(len(c) for c in result["cycles"]), len(rows))
            # Partial tail (last 2 points after final turning at 0.0 -> 0.25 -> 0.5) is kept.
            self.assertEqual([r[0] for r in result["cycles"][-1]], [0.25, 0.5])

            split_table, split_headers = table_data(result, {"cv_split": True})
            self.assertEqual(split_headers, 2)
            # 3 cycles * 2 cols + 2 blank separator cols = 8 columns.
            self.assertEqual(split_table[0], ["第 1 圈", None, None, "第 2 圈", None, None, "第 3 圈", None])
            self.assertEqual(split_table[1], ["Potential/V", "Current/A", None, "Potential/V", "Current/A", None, "Potential/V", "Current/A"])
            self.assertEqual(len(split_table), 2 + max(len(c) for c in result["cycles"]))
            # Shorter tail cycle pads trailing rows with None.
            self.assertIsNone(split_table[-1][-1])

            cont_table, cont_headers = table_data(result, {"cv_split": False})
            self.assertEqual(cont_headers, 1)
            self.assertEqual(cont_table[0], ["Potential/V", "Current/A"])
            self.assertEqual(len(cont_table), 1 + len(rows))

    def test_cv_missing_or_invalid_bounds_keeps_whole_segment_with_warning(self):
        with tempfile.TemporaryDirectory() as folder:
            rows = make_cv_rows(cycles_count=2, partial_tail=False)
            missing = Path(folder) / "no_bounds.txt"
            missing.write_text(make_cv_text(rows, include_bounds=False), encoding="utf-8")
            result = parse_text(missing)
            self.assertEqual(len(result["cycles"]), 1)
            self.assertEqual(result["cycles"][0], rows)
            self.assertTrue(any("缺少有效的 CV 电压边界" in w for w in result["warnings"]))

            # Direct split_cv call with invalid Low E >= High E also keeps whole segment.
            cycles, note = split_cv(rows, {"High E (V)": "0.5", "Low E (V)": "0.5"})
            self.assertEqual(cycles, [rows])
            self.assertIn("缺少有效的 CV 电压边界", note)

    def test_cv_reordered_columns_split_and_peak_tables(self):
        with tempfile.TemporaryDirectory() as folder:
            base_rows = make_cv_rows(cycles_count=2, partial_tail=False)
            swapped_rows = [[current, potential] for potential, current in base_rows]
            path = Path(folder) / "swapped_cv.txt"
            path.write_text(make_cv_text(swapped_rows, header="Current/A, Potential/V"), encoding="utf-8")
            result = parse_text(path)
            self.assertEqual(result["columns"], {"potential": 1, "current": 0})
            self.assertEqual(len(result["cycles"]), 2)
            result["identity"] = "swapped_cv.txt"

            tables = peak_tables([result], [(0.5, 1.0, "max")])
            val_rows = tables[0][1]
            # Row 1: [identity, cycle1_I, cycle1_E, cycle2_I, cycle2_E]
            self.assertAlmostEqual(val_rows[1][1], 5e-4)
            self.assertAlmostEqual(val_rows[1][2], 1.0)
            self.assertAlmostEqual(val_rows[1][3], 5e-4)
            self.assertAlmostEqual(val_rows[1][4], 1.0)

            with self.assertRaisesRegex(ValueError, "Potential/V 或 Current/A"):
                cv_columns(["Potential/V_Current/A", "Extra"])
            with self.assertRaisesRegex(ValueError, "重复"):
                cv_columns(["Potential/V", "Current/A", "Current/A"])

    def test_find_peaks_ranges_zero_current_empty_and_duplicate_extrema(self):
        cycles = [
            # Cycle 1: duplicate max (0.2 and 0.4 both have +0.01), duplicate min (0.1 and 0.3 both -0.02), zero current at 0.6.
            [[0.1, -0.02], [0.2, 0.01], [0.3, -0.02], [0.4, 0.01], [0.6, 0.0]],
            # Cycle 2: has no points in [0.55, 0.65], has single zero-current max in [0.0, 0.5].
            [[0.1, -0.05], [0.2, 0.0]],
        ]
        peaks = find_peaks(cycles, [
            (0.1, 0.4, "max"),
            (0.1, 0.4, "min"),
            (0.55, 0.65, "max"),
        ])
        self.assertEqual(len(peaks), 3)

        # Duplicate max -> first occurrence (E=0.2, I=0.01).
        self.assertEqual(peaks[0]["values"][0]["potential"], 0.2)
        self.assertEqual(peaks[0]["values"][0]["current"], 0.01)
        self.assertAlmostEqual(peaks[0]["values"][0]["logI"], math.log10(0.01))
        # Cycle 2 max is zero current -> logI is None, potential preserved.
        self.assertEqual(peaks[0]["values"][1], {"potential": 0.2, "current": 0.0, "logI": None})

        # Duplicate min -> first occurrence (E=0.1, I=-0.02).
        self.assertEqual(peaks[1]["values"][0]["potential"], 0.1)
        self.assertEqual(peaks[1]["values"][0]["current"], -0.02)
        self.assertAlmostEqual(peaks[1]["values"][0]["logI"], math.log10(0.02))

        # Cycle 1 zero current at 0.6 -> logI is None; Cycle 2 empty range -> None.
        self.assertEqual(peaks[2]["values"][0], {"potential": 0.6, "current": 0.0, "logI": None})
        self.assertIsNone(peaks[2]["values"][1])

    def test_validate_ranges_rejects_invalid_and_deduplicates(self):
        self.assertEqual(
            validate_ranges([(0.1, 0.5, "max"), ("0.1", "0.5", "max"), (0.2, 0.2, "min")]),
            [(0.1, 0.5, "max"), (0.2, 0.2, "min")],
        )
        for bad in (
            [(0.5, 0.1, "max")],
            [(float("nan"), 0.5, "max")],
            [(0.0, float("inf"), "min")],
            [(0.0, 0.5, "avg")],
            [("abc", 0.5, "max")],
        ):
            with self.assertRaises(ValueError):
                validate_ranges(bad)


class ExcelExportAndBatchTests(unittest.TestCase):
    def test_formula_injection_prevented_in_excel(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            src = root / "formula.csv"
            src.write_text("=HEADER(),数值\n=SUM(A1:A2),10\n=1+1,20\n", encoding="utf-8")
            parsed = parse_text(src)
            rows, header_rows = table_data(parsed, {})
            target = root / "out.xlsx"
            save_tables([("formula", rows, header_rows)], target)

            book = load_workbook(target, data_only=False)
            try:
                sheet = book.active
                self.assertEqual(sheet["A1"].data_type, "s")
                self.assertEqual(sheet["A1"].value, "=HEADER()")
                self.assertEqual(sheet["A2"].data_type, "s")
                self.assertEqual(sheet["A2"].value, "=SUM(A1:A2)")
                self.assertEqual(sheet["A3"].data_type, "s")
                self.assertEqual(sheet["A3"].value, "=1+1")
                self.assertEqual(sheet["B2"].value, 10)
            finally:
                book.close()

    def test_add_sheet_reuses_styles_outside_cell_loop(self):
        wb = Workbook()
        wb.remove(wb.active)
        rows = [["列1", "列2"]] + [[f"r{i}", i * 0.5] for i in range(40)]
        font_calls, fill_calls, align_calls = [], [], []
        real_font, real_fill, real_align = text_batch.Font, text_batch.PatternFill, text_batch.Alignment

        def count_font(*a, **kw):
            font_calls.append(1)
            return real_font(*a, **kw)

        def count_fill(*a, **kw):
            fill_calls.append(1)
            return real_fill(*a, **kw)

        def count_align(*a, **kw):
            align_calls.append(1)
            return real_align(*a, **kw)

        try:
            with patch.object(text_batch, "Font", side_effect=count_font), \
                 patch.object(text_batch, "PatternFill", side_effect=count_fill), \
                 patch.object(text_batch, "Alignment", side_effect=count_align):
                title = add_sheet(wb, "styled", rows, 1, set())
            self.assertEqual(len(font_calls), 2)
            self.assertEqual(len(fill_calls), 1)
            self.assertEqual(len(align_calls), 1)
            sheet = wb[title]
            self.assertTrue(sheet["A1"].font.bold)
            self.assertEqual(sheet["A1"].font.color.rgb[-6:], "FFFFFF")
            self.assertFalse(sheet["A2"].font.bold)
            self.assertEqual(sheet["B2"].number_format, "0.##############")
        finally:
            wb.close()

    def test_batch_three_merge_modes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            src = root / "inputs"
            src.mkdir()
            (src / "s1_eis.txt").write_text(make_eis_text(), encoding="utf-8")
            (src / "s2_cv.txt").write_text(make_cv_text(make_cv_rows(2, False)), encoding="utf-8")
            (src / "s3_gen.csv").write_text("编号,值\n001,1.25\n", encoding="utf-8")

            peak_opt = [(0.2, 0.8, "max")]

            # 1. 全部文件合并
            m_all = run_text_batch(src, root / "out_all", {"merge": MERGE_MODES[0], "peak_ranges": peak_opt})
            self.assertEqual((m_all["success"], m_all["failed"], m_all["excel_errors"]), (3, 0, []))
            names_all = sorted(Path(p).name for p in m_all["workbooks"])
            self.assertEqual(names_all, ["峰分析.xlsx", "文本数据.xlsx"])
            book = load_workbook(Path(m_all["run_directory"]) / "文本数据.xlsx", read_only=True)
            try:
                self.assertEqual(set(book.sheetnames), {"s1_eis", "s2_cv", "s3_gen"})
            finally:
                book.close()

            # 2. 按类型合并
            m_kind = run_text_batch(src, root / "out_kind", {"merge": MERGE_MODES[1], "peak_ranges": peak_opt})
            self.assertEqual((m_kind["success"], m_kind["failed"], m_kind["excel_errors"]), (3, 0, []))
            names_kind = sorted(Path(p).name for p in m_kind["workbooks"])
            self.assertEqual(names_kind, ["CV数据.xlsx", "EIS数据.xlsx", "峰分析.xlsx", "通用数据.xlsx"])

            # 3. 每个文件单独
            m_each = run_text_batch(src, root / "out_each", {"merge": MERGE_MODES[2], "peak_ranges": peak_opt})
            self.assertEqual((m_each["success"], m_each["failed"], m_each["excel_errors"]), (3, 0, []))
            names_each = sorted(Path(p).name for p in m_each["workbooks"])
            self.assertEqual(names_each, ["0001_s1_eis.xlsx", "0002_s2_cv.xlsx", "0003_s3_gen.xlsx", "峰分析.xlsx"])

    def test_cross_directory_folder_and_files_never_crashes(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            dir_a = root / "dir_a"
            sub_a = dir_a / "sub"
            dir_b = root / "dir_b"
            sub_a.mkdir(parents=True)
            dir_b.mkdir(parents=True)
            file_a = sub_a / "a.txt"
            file_b = dir_b / "b.txt"
            file_a.write_text("x,y\n1,2\n", encoding="utf-8")
            file_b.write_text("x,y\n3,4\n", encoding="utf-8")

            # Direct text_identity with unrelated base falls back to POSIX path without ValueError.
            self.assertEqual(text_identity(file_b, dir_a), file_b.as_posix())
            self.assertEqual(text_identity(Path("C:/other/x.txt"), Path("D:/base")), "C:/other/x.txt")

            # Folder containing all files preserves relative subdirectory name.
            self.assertEqual(text_source_root(dir_a, [file_a]), dir_a.resolve())
            m_sub = run_text_batch(dir_a, root / "out_sub", files=[file_a])
            self.assertEqual(m_sub["entries"][0]["identity"], "sub/a.txt")

            # Disjoint folder and files must not raise ValueError.
            m_disjoint = run_text_batch(dir_a, root / "out_disjoint", files=[file_b])
            self.assertEqual((m_disjoint["success"], m_disjoint["failed"]), (1, 0))
            self.assertEqual(m_disjoint["entries"][0]["identity"], "b.txt")

            # Mixed files spanning inside and outside folder stay unique and never crash.
            m_mixed = run_text_batch(dir_a, root / "out_mixed", files=[file_a, file_b])
            self.assertEqual((m_mixed["success"], m_mixed["failed"]), (2, 0))
            identities = [e["identity"] for e in m_mixed["entries"]]
            self.assertEqual(identities, ["dir_a/sub/a.txt", "dir_b/b.txt"])

    def test_single_file_mode_safe_filenames_long_and_trailing_dots(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            src = root / "weird"
            src.mkdir()
            # Long name whose dot falls exactly at the 110-char truncation boundary after "0001_".
            long_dot_boundary = src / ("a" * 104 + ".extra_suffix_beyond_limit.txt")
            trailing_dot_stem = src / "sample..txt"
            trailing_space_stem = src / "sample .txt"
            dots_only_stem = src / "...txt"
            files = [long_dot_boundary, trailing_dot_stem, trailing_space_stem, dots_only_stem]
            for path in files:
                path.write_text("x,y\n1,2\n", encoding="utf-8")

            manifest = run_text_batch(src, root / "out", {"merge": MERGE_MODES[2]}, files=files)
            self.assertEqual((manifest["success"], manifest["failed"], manifest["excel_errors"]), (4, 0, []))
            self.assertEqual(len(manifest["workbooks"]), 4)
            stems = []
            for wb_path in manifest["workbooks"]:
                p = Path(wb_path)
                self.assertTrue(p.is_file())
                self.assertFalse(p.stem.endswith((".", " ")))
                self.assertLessEqual(len(p.stem), 110)
                stems.append(p.stem)
            self.assertEqual(stems[0], "0001_" + "a" * 104)
            self.assertEqual(stems[1], "0002_sample")
            self.assertEqual(stems[2], "0003_sample")
            self.assertEqual(stems[3], "0004_unnamed")


if __name__ == "__main__":
    unittest.main()
