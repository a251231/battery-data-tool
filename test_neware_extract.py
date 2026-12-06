"""Behavior tests and optional full reference regression, all stdlib."""
from collections import Counter
import copy
import hashlib
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import neware_extract as ne


def write_synthetic_ndax(path: Path, *, extra_members: dict[str, bytes] | None = None,
                         bad_timestamp: bool = False) -> Path:
    test_info = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<root><config><TestInfo DevID="102" UnitID="6" ChlID="3" TestID="42" '
        'StartTime="2025-11-05 22:31:17" Barcode=""/></config></root>'
    ).encode("utf-8")
    step_xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<root><config version="16" client_version="BTSDA 8.0.0">'
        '<Head_Info><SCQ Is_Select="1" Value="1000"/></Head_Info></config></root>'
    ).encode("utf-8")
    ndc = bytearray(1024)
    ndc[0] = 1
    ndc[2] = 2
    struct.pack_into("<HHB", ndc, 512, 2, 2, 3)
    records = [
        (1, 1, 1, 2, 1000, (0, 360000, 0, 720000), (2025, 13 if bad_timestamp else 11, 5, 22, 31, 17)),
        (2, 1, 2, 1, 2000, (360000, 0, 720000, 0), (2025, 11, 5, 22, 32, 17)),
    ]
    for slot, (index, native_cycle, step_id, status, time_ms, totals, stamp) in enumerate(records):
        pos = 512 + 5 + 94 * slot
        ndc[pos] = 0x55
        ndc[pos + 1] = 6
        ndc[pos + 2] = 3
        struct.pack_into("<I", ndc, pos + 4, 42)
        struct.pack_into("<IIBB", ndc, pos + 8, index, native_cycle, step_id, status)
        struct.pack_into("<Q", ndc, pos + 23, time_ms)
        struct.pack_into("<qqqq", ndc, pos + 43, *totals)
        struct.pack_into("<HBBBBB", ndc, pos + 75, *stamp)
        struct.pack_into("<i", ndc, pos + 82, -1)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("TestInfo.xml", test_info)
        archive.writestr("Step.xml", step_xml)
        archive.writestr("data.ndc", bytes(ndc))
        for member, content in (extra_members or {}).items():
            archive.writestr(member, content)
    return path


def record(index, step, status, qchg=0.0, qdis=0.0, echg=0.0, edis=0.0, time=0):
    return ne.Record(index, 0, step, status, time, (qchg, qdis, echg, edis),
                     "2025-01-01 00:00:00", -1, index * 94)


class LogicTests(unittest.TestCase):
    def test_decimal_half_up_at_exact_ties(self):
        self.assertEqual(ne.format_value(560.125, 2), "560.13")
        self.assertEqual(ne.format_value(648.175, 2), "648.18")
        self.assertEqual(ne.format_value(467.325, 2), "467.33")
        self.assertEqual(ne.format_value(0.0002425, 6), "0.000243")

    def test_discharge_first_and_multistage_charge(self):
        # First cycle: discharge=3; charge=1 CC + 0.5 CV. Second: 2 -> 1.8.
        records = [record(1, 1, 4), record(2, 2, 2, qdis=3, edis=4),
                   record(3, 3, 4), record(4, 4, 1, qchg=1, echg=2),
                   record(5, 5, 3, qchg=0.5, echg=1), record(6, 6, 4),
                   record(7, 2, 2, qdis=2, edis=3),
                   record(8, 4, 1, qchg=1.8, echg=2.5)]
        rows, audit = ne.aggregate_records(records, 1.0)
        self.assertEqual(audit["cycle_count"], 2)
        self.assertEqual(rows[0]["charge_specific_capacity_mAh_g"], 1500)
        self.assertEqual(rows[0]["efficiency_percent"], 50)
        self.assertEqual(rows[0]["charge_energy_Wh"], 0.003)
        self.assertAlmostEqual(rows[1]["capacity_retention_percent"], 200 / 3)

    def test_cumulative_points_are_not_summed(self):
        rows, _ = ne.aggregate_records([record(1, 1, 2, qdis=1, time=1),
                                       record(2, 1, 2, qdis=2, time=2),
                                       record(3, 2, 1, qchg=1.5)], 1.0)
        self.assertEqual(rows[0]["discharge_capacity_mAh"], 2)

    def test_cumulative_reset_fails_explicitly(self):
        with self.assertRaises(ne.ExtractionError):
            ne.aggregate_records([record(1, 1, 2, qdis=2, time=1),
                                  record(2, 1, 2, qdis=1, time=2)], 1.0)

    def test_incomplete_direction_remains_visible(self):
        rows, _ = ne.aggregate_records([record(1, 1, 1, qchg=1)], 1.0)
        self.assertFalse(rows[0]["has_both_directions"])
        self.assertIsNone(rows[0]["efficiency_percent"])
        self.assertIsNone(rows[0]["capacity_retention_percent"])

    def test_name_uses_exact_metadata_suffix(self):
        metadata = {"test_info": {"DevID": "102", "UnitID": "6", "ChlID": "3",
                                  "StartTime": "2025-11-05 22:31:17", "Barcode": ""},
                    "head_info": {}}
        for sample in ("CS55-3.18-1C", "王同学_A_B-01_1C", "很多_下划线_102_6_3"):
            got = ne.resolve_name(Path(sample + "_102_6_3_20251105223117.ndax"), metadata)
            self.assertEqual(got["value"], sample)
            self.assertEqual(got["source"], "filename_with_metadata_verified_suffix")
        mismatched = "名字_999_6_3_20251105223117"
        self.assertEqual(ne.resolve_name(Path(mismatched + ".ndax"), metadata)["value"], mismatched)
        metadata["test_info"]["Barcode"] = "内部条码样品名"
        self.assertEqual(ne.resolve_name(Path("renamed.ndax"), metadata)["value"], "内部条码样品名")

    def test_mass_unknown_profile_needs_override(self):
        metadata = {"step_config": {}, "head_info": {}}
        with self.assertRaises(ne.ExtractionError) as exc:
            ne.mass_from_metadata(metadata, None)
        self.assertNotIn("--mass-mg", str(exc.exception))
        self.assertEqual(ne.mass_from_metadata(metadata, 0.896)[0], 0.896)
        with self.assertRaises(ne.ExtractionError):
            ne.mass_from_metadata(metadata, 0)
        missing_scq = {"step_config": {"version": "16", "client_version": "BTSDA 8.0"}, "head_info": {}}
        with self.assertRaises(ne.ExtractionError) as exc:
            ne.mass_from_metadata(missing_scq, None)
        self.assertNotIn("--mass-mg", str(exc.exception))
        unconfirmed = ne.resolve_name(Path("raw_name.ndax"), {"test_info": {}, "head_info": {}})
        self.assertNotIn("--name", unconfirmed["note"])

    def test_extract_reads_each_zip_member_once_and_preserves_plaintext_search(self):
        sample = "SampleX"
        utf16_bytes = sample.encode("utf-16le")
        utf8_bytes = sample.encode("utf-8")
        extra_blob = b"xx" + utf16_bytes + b"yy" + utf8_bytes
        with tempfile.TemporaryDirectory() as temporary:
            ndax = write_synthetic_ndax(
                Path(temporary) / f"{sample}_102_6_3_20251105223117.ndax",
                extra_members={"extra.bin": extra_blob},
            )
            counts = Counter()
            original_read = zipfile.ZipFile.read

            def counting_read(archive, name, *args, **kwargs):
                key = name.filename if isinstance(name, zipfile.ZipInfo) else name
                counts[key] += 1
                return original_read(archive, name, *args, **kwargs)

            with patch.object(zipfile.ZipFile, "read", counting_read):
                result = ne.extract(ndax)

            self.assertEqual(dict(counts), {"TestInfo.xml": 1, "Step.xml": 1, "data.ndc": 1, "extra.bin": 1})
            self.assertEqual(result["sample_name"]["value"], sample)
            self.assertEqual(result["source_sha256"], hashlib.sha256(ndax.read_bytes()).hexdigest())
            offsets = result["sample_name_plaintext_search_offsets"]
            self.assertEqual(list(offsets.keys()), ["TestInfo.xml", "Step.xml", "data.ndc", "extra.bin"])
            for member in ("TestInfo.xml", "Step.xml", "data.ndc"):
                self.assertEqual(offsets[member], {
                    "utf-8": -1, "utf-16le": -1, "utf-16be": -1, "utf-32le": -1, "utf-32be": -1
                })
            self.assertEqual(offsets["extra.bin"], {
                "utf-8": 2 + len(utf16_bytes) + 2,
                "utf-16le": 2,
                "utf-16be": -1,
                "utf-32le": -1,
                "utf-32be": -1,
            })

    def test_corrupt_record_timestamp_raises_extraction_error_with_index(self):
        with tempfile.TemporaryDirectory() as temporary:
            ndax = write_synthetic_ndax(Path(temporary) / "bad_time.ndax", bad_timestamp=True)
            with self.assertRaises(ne.ExtractionError) as exc:
                ne.extract(ndax)
            self.assertIn("记录 1", str(exc.exception))


@unittest.skipUnless(os.environ.get("NEWARE_TEST_FILE") and os.environ.get("NEWARE_REFERENCE"),
                     "Set NEWARE_TEST_FILE and NEWARE_REFERENCE for the full regression")
class SampleRegression(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.path = Path(os.environ["NEWARE_TEST_FILE"])
        cls.reference = Path(os.environ["NEWARE_REFERENCE"])
        cls.result = ne.extract(cls.path)

    def test_all_reference_values(self):
        self.assertEqual(self.result["audit"]["record_count"], 220101)
        self.assertEqual(self.result["audit"]["cycle_count"], 1505)
        check = ne.verify_reference(self.result["cycles"], self.reference)
        self.assertTrue(check["all_match_at_reference_precision"])
        self.assertEqual(check["matched_value_count"], 9030)

    def test_reference_detects_wrong_value(self):
        rows = copy.deepcopy(self.result["cycles"])
        rows[0]["charge_specific_capacity_mAh_g"] += 0.01
        check = ne.verify_reference(rows, self.reference)
        self.assertFalse(check["all_match_at_reference_precision"])
        self.assertEqual(len(check["differences"]), 1)

    def test_name_is_honestly_identified_as_filename_source(self):
        self.assertEqual(self.result["sample_name"]["value"], "CS55-3.18-1C")
        self.assertEqual(self.result["sample_name"]["source"], "filename_with_metadata_verified_suffix")
        for encodings in self.result["sample_name_plaintext_search_offsets"].values():
            self.assertTrue(all(offset == -1 for offset in encodings.values()))

    def test_missing_record_and_unknown_range_are_rejected(self):
        with zipfile.ZipFile(self.path) as archive:
            blob = bytearray(archive.read("data.ndc"))
        # Corrupt first record index (byte offset 517 + 8).
        blob[525] = 2
        with self.assertRaises(ne.ExtractionError):
            next(ne.read_records(bytes(blob), self.result["metadata"]))
        blob[525] = 1
        blob[599:603] = (1234567).to_bytes(4, "little", signed=True)
        with self.assertRaises(ne.ExtractionError):
            next(ne.read_records(bytes(blob), self.result["metadata"]))


if __name__ == "__main__":
    unittest.main(verbosity=2)
