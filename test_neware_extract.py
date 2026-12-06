"""Behavior tests and optional full reference regression, all stdlib."""
from collections import Counter
import copy
import hashlib
import json
import os
from pathlib import Path
import struct
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import numpy as np

import battery_extract as be
import cell_model as cm
import land_extract as le
import neware_batch as nb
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


def _pack_v17_ndc(ftype: int, records_bytes: list[bytes], rec_len: int) -> bytes:
    page_size = ne.V17_PAGE
    hdr_size = ne.V17_PAGE_HDR
    cap = (page_size - hdr_size) // rec_len
    header = bytearray(page_size)
    header[0] = ftype
    header[2] = ne.V17_VERSION
    pages = [bytes(header)]
    for start in range(0, len(records_bytes), cap):
        chunk = records_bytes[start:start + cap]
        page = bytearray(page_size)
        struct.pack_into("<HH", page, 0, ftype, len(chunk))
        for slot, rec in enumerate(chunk):
            assert len(rec) == rec_len
            off = hdr_size + slot * rec_len
            page[off:off + rec_len] = rec
        pages.append(bytes(page))
    return b"".join(pages)


def _default_v17_fixture():
    # Cycle 1: Rest(4) -> CC_Chg(1, +1 mA, 1 h -> 1.0 mAh) + CV_Chg(3, +0.5 mA, 0.5 h -> 0.25 mAh)
    #          -> Rest(4) -> CC_DChg(2, -1 mA, 1.0 h -> 1.0 mAh)
    # Cycle 2: CC_Chg(1, +1 mA, 0.9 h -> 0.9 mAh) + CV_Chg(3, +0.4 mA, 0.5 h -> 0.2 mAh)
    #          -> CC_DChg(2, -1 mA, 0.95 h -> 0.95 mAh)
    base_unix = 1762353077
    steps = [
        # (loop, sid, step_type, t0_ms, points: list of (tstep_ms, V, I_mA, qc_mAh, qd_mAh, ec_mWh, ed_mWh))
        (0, 1, 4, 0, [
            (0, 3.20, 0.0, 0.0, 0.0, 0.0, 0.0),
            (60_000, 3.20, 0.0, 0.0, 0.0, 0.0, 0.0),
        ]),
        (0, 2, 1, 60_000, [
            (0, 3.30, 1.0, 0.0, 0.0, 0.0, 0.0),
            (1_800_000, 3.60, 1.0, 0.5, 0.0, 1.725, 0.0),
            (3_600_000, 3.90, 1.0, 1.0, 0.0, 3.600, 0.0),
        ]),
        (0, 3, 3, 3_660_000, [
            (0, 3.90, 0.5, 0.0, 0.0, 0.0, 0.0),
            (1_800_000, 3.90, 0.5, 0.25, 0.0, 0.975, 0.0),
        ]),
        (0, 4, 4, 5_460_000, [
            (0, 3.85, 0.0, 0.0, 0.0, 0.0, 0.0),
            (60_000, 3.84, 0.0, 0.0, 0.0, 0.0, 0.0),
        ]),
        (0, 5, 2, 5_520_000, [
            (0, 3.80, -1.0, 0.0, 0.0, 0.0, 0.0),
            (1_800_000, 3.50, -1.0, 0.0, 0.5, 0.0, 1.825),
            (3_600_000, 3.20, -1.0, 0.0, 1.0, 0.0, 3.500),
        ]),
        (1, 2, 1, 9_120_000, [
            (0, 3.30, 1.0, 0.0, 0.0, 0.0, 0.0),
            (3_240_000, 3.90, 1.0, 0.9, 0.0, 3.240, 0.0),
        ]),
        (1, 3, 3, 12_360_000, [
            (0, 3.90, 0.4, 0.0, 0.0, 0.0, 0.0),
            (1_800_000, 3.90, 0.4, 0.2, 0.0, 0.780, 0.0),
        ]),
        (1, 5, 2, 14_160_000, [
            (0, 3.80, -1.0, 0.0, 0.0, 0.0, 0.0),
            (3_420_000, 3.20, -1.0, 0.0, 0.95, 0.0, 3.325),
        ]),
    ]
    return base_unix, steps


def write_synthetic_v17_ndax(
    path: Path,
    *,
    steps=None,
    scq_value: str | None = "2000",
    scq_select: str = "1",
    scq_in_edit_step: bool = False,
    barcode: str = "",
    xml_encoding: str = "utf-8",
    no_step_xml_decl: bool = False,
    duplicate_idx1: bool = True,
    omit_members: set[str] | None = None,
    extra_members: dict[str, bytes] | None = None,
) -> Path:
    base_unix, default_steps = _default_v17_fixture()
    steps = default_steps if steps is None else steps
    omit_members = set(omit_members or ())

    data_recs: list[bytes] = []
    run_recs: list[bytes] = []
    step_recs: list[bytes] = []

    pt_idx = 0
    for step_row, (loop, sid, stype, t0_ms, pts) in enumerate(steps, start=1):
        idx0 = pt_idx + 1
        srec = bytearray(100)
        struct.pack_into("<II", srec, 0, loop, sid)
        srec[24] = stype
        struct.pack_into("<qI", srec, 25, t0_ms, idx0)
        step_recs.append(bytes(srec))

        for tstep_ms, v, i_ma, qc_mah, qd_mah, ec_mwh, ed_mwh in pts:
            pt_idx += 1
            data_recs.append(struct.pack("<ff", v, i_ma / 1000.0))
            unix_s = base_unix + (t0_ms + tstep_ms) // 1000
            rrec = bytearray(100)
            struct.pack_into("<I", rrec, 0, tstep_ms)
            struct.pack_into(
                "<fffff", rrec, 5,
                qc_mah / 1000.0, qd_mah / 1000.0, ec_mwh / 1000.0, ed_mwh / 1000.0, 0.005,
            )
            struct.pack_into("<III", rrec, 33, unix_s, step_row, pt_idx)
            if duplicate_idx1 and pt_idx == 1:
                dup = bytearray(rrec)
                # Write an earlier duplicate for index 1; parser must keep the last record.
                struct.pack_into("<f", dup, 5, 999.0)
                run_recs.append(bytes(dup))
            run_recs.append(bytes(rrec))

    test_xml_str = (
        f'<?xml version="1.0" encoding="{xml_encoding}"?>'
        f'<root><config><TestInfo DevID="102" UnitID="6" ChlID="3" TestID="88" '
        f'StartTime="2025-11-05 22:31:17" Barcode="{barcode}"/></config></root>'
    )
    scq_tag = f'<SCQ Is_Select="{scq_select}" Value="{scq_value}"/>' if scq_value is not None else ""
    step_scq = "" if scq_in_edit_step else scq_tag
    step_decl = "" if no_step_xml_decl else f'<?xml version="1.0" encoding="{xml_encoding}"?>'
    step_xml_str = (
        f'{step_decl}<root><config version="17" client_version="BTS Client 8.0">'
        f'<Head_Info>{step_scq}<Remark Value="测试备注"/></Head_Info></config></root>'
    )
    encode_as = "gb18030" if xml_encoding.lower() in ("gb2312", "gbk") else xml_encoding

    members: dict[str, bytes] = {
        "TestInfo.xml": test_xml_str.encode(encode_as),
        "Step.xml": step_xml_str.encode(encode_as),
        "data.ndc": _pack_v17_ndc(1, data_recs, 8),
        "data_runInfo.ndc": _pack_v17_ndc(18, run_recs, 100),
        "data_step.ndc": _pack_v17_ndc(7, step_recs, 100),
    }
    if scq_in_edit_step:
        edit_xml_str = (
            f'<?xml version="1.0" encoding="{xml_encoding}"?>'
            f'<root><config version="17"><Head_Info>{scq_tag}</Head_Info></config></root>'
        )
        members["EditStep.xml"] = edit_xml_str.encode(encode_as)
    for key in omit_members:
        members.pop(key, None)
    if extra_members:
        members.update(extra_members)

    with zipfile.ZipFile(path, "w") as archive:
        for member, content in members.items():
            archive.writestr(member, content)
    return path


def write_synthetic_v2_cell_ndax(path: Path, *, with_scq: bool = True) -> Path:
    test_info = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<root><config><TestInfo DevID="102" UnitID="6" ChlID="3" TestID="42" '
        'StartTime="2025-11-05 22:31:17" Barcode="V2Cell"/></config></root>'
    ).encode("utf-8")
    scq_xml = '<SCQ Is_Select="1" Value="1000"/>' if with_scq else '<SCQ Is_Select="0" Value="1000"/>'
    step_xml = (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<root><config version="16" client_version="BTSDA 8.0.0">'
        f'<Head_Info>{scq_xml}</Head_Info></config></root>'
    ).encode("utf-8")
    # Build 2 cycles with exact V, I, and raw_totals matching trapezoid integrals:
    # Step 1 (CC_DChg, range -1 -> 1e-5): I = -1.0 mA, V = 3.5->3.0 V over 3600 s => Q=1.0 mAh, E=3.25 mWh
    # Step 2 (CC_Chg,  range -1 -> 1e-5): I = +1.0 mA, V = 3.2->3.8 V over 2880 s => Q=0.8 mAh, E=2.80 mWh
    # Step 3 (CV_Chg,  range -10 -> 1e-4): I = +0.5 mA, V = 3.8->3.8 V over 1440 s => Q=0.2 mAh, E=0.76 mWh
    # Step 4 (Rest,    range -1 -> 1e-5): I =  0.0 mA, V = 3.78 V over 60 s => Q=0, E=0
    # Step 5 (CC_DChg, range -1 -> 1e-5): I = -1.0 mA, V = 3.5->3.0 V over 3240 s => Q=0.9 mAh, E=2.925 mWh
    # Step 6 (CC_Chg,  range -1 -> 1e-5): I = +1.0 mA, V = 3.2->3.8 V over 3240 s => Q=0.9 mAh, E=3.15 mWh
    from datetime import datetime, timedelta
    t0 = datetime(2025, 11, 5, 22, 31, 17)
    specs = [
        # (native_cycle, step_id, status, range_code, t_base_s, pts: (time_ms, V, I_mA, qchg, qdchg, echg, edchg))
        (0, 1, 2, -1, 0, [
            (0, 3.50, -1.0, 0.0, 0.0, 0.0, 0.0),
            (1_800_000, 3.25, -1.0, 0.0, 0.5, 0.0, 1.6875),
            (3_600_000, 3.00, -1.0, 0.0, 1.0, 0.0, 3.2500),
        ]),
        (0, 2, 1, -1, 3600, [
            (0, 3.20, 1.0, 0.0, 0.0, 0.0, 0.0),
            (2_880_000, 3.80, 1.0, 0.8, 0.0, 2.80, 0.0),
        ]),
        (0, 3, 3, -10, 6480, [
            (0, 3.80, 0.5, 0.0, 0.0, 0.0, 0.0),
            (1_440_000, 3.80, 0.5, 0.2, 0.0, 0.76, 0.0),
        ]),
        (0, 4, 4, -1, 7920, [
            (0, 3.78, 0.0, 0.0, 0.0, 0.0, 0.0),
            (60_000, 3.78, 0.0, 0.0, 0.0, 0.0, 0.0),
        ]),
        (1, 1, 2, -1, 7980, [
            (0, 3.50, -1.0, 0.0, 0.0, 0.0, 0.0),
            (3_240_000, 3.00, -1.0, 0.0, 0.9, 0.0, 2.925),
        ]),
        (1, 2, 1, -1, 11220, [
            (0, 3.20, 1.0, 0.0, 0.0, 0.0, 0.0),
            (3_240_000, 3.80, 1.0, 0.9, 0.0, 3.15, 0.0),
        ]),
    ]
    raw_records = []
    index = 0
    for native_cycle, step_id, status, range_code, t_base_s, pts in specs:
        mult = ne.RANGE_FACTORS[range_code]
        for time_ms, v, i_ma, qchg, qdchg, echg, edchg in pts:
            index += 1
            raw = bytearray(94)
            raw[0] = 0x55
            raw[1] = 6
            raw[2] = 3
            struct.pack_into("<I", raw, 4, 42)
            struct.pack_into("<IIBB", raw, 8, index, native_cycle, step_id, status)
            raw_v = int(round(v * 10000))
            raw_i = int(round(i_ma / mult))
            struct.pack_into("<Qii", raw, 23, time_ms, raw_v, raw_i)
            totals_raw = [int(round(val * 3600 / mult)) for val in (qchg, qdchg, echg, edchg)]
            struct.pack_into("<qqqq", raw, 43, *totals_raw)
            dt = t0 + timedelta(seconds=t_base_s + time_ms / 1000.0)
            struct.pack_into("<HBBBBB", raw, 75, dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second)
            struct.pack_into("<i", raw, 82, range_code)
            raw_records.append(bytes(raw))

    header = bytearray(512)
    header[0] = 1
    header[2] = 2
    pages = [bytes(header)]
    for start in range(0, len(raw_records), 5):
        chunk = raw_records[start:start + 5]
        page = bytearray(512)
        struct.pack_into("<HHB", page, 0, 2, len(chunk), (1 << len(chunk)) - 1)
        for slot, rec in enumerate(chunk):
            pos = 5 + 94 * slot
            page[pos:pos + 94] = rec
        pages.append(bytes(page))

    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("TestInfo.xml", test_info)
        archive.writestr("Step.xml", step_xml)
        archive.writestr("data.ndc", b"".join(pages))
    return path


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


class V17AndCellModelTests(unittest.TestCase):
    def test_v17_extract_multicycle_cc_cv_and_batch_export(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ndax = write_synthetic_v17_ndax(root / "NMC811_102_6_3_20251105223117.ndax")
            counts = Counter()
            original_read = zipfile.ZipFile.read

            def counting_read(archive, name, *args, **kwargs):
                key = name.filename if isinstance(name, zipfile.ZipInfo) else name
                counts[key] += 1
                return original_read(archive, name, *args, **kwargs)

            with patch.object(zipfile.ZipFile, "read", counting_read):
                result = ne.extract(ndax)

            self.assertEqual(dict(counts), {
                "TestInfo.xml": 1, "Step.xml": 1, "data.ndc": 1, "data_runInfo.ndc": 1, "data_step.ndc": 1,
            })
            # Ensure JSON serializability with allow_nan=False
            json.dumps(result, ensure_ascii=False, allow_nan=False)

            self.assertEqual(result["schema_version"], 2)
            self.assertEqual(result["sample_name"]["value"], "NMC811")
            self.assertEqual(result["sample_name"]["source"], "filename_with_metadata_verified_suffix")
            self.assertEqual(result["mass_mg"], 2.0)
            self.assertEqual(result["audit"]["ndc_version"], 17)
            self.assertEqual(result["audit"]["cycle_count"], 2)
            self.assertEqual(result["audit"]["cycle_first_direction"], "charge")
            self.assertEqual(result["audit"]["record_count"], 18)
            self.assertEqual(result["source_sha256"], hashlib.sha256(ndax.read_bytes()).hexdigest())
            self.assertNotIn("warnings", result)

            c1, c2 = result["cycles"]
            # Cycle 1: charge = 1.0 + 0.25 = 1.25 mAh -> 625 mAh/g; discharge = 1.0 mAh -> 500 mAh/g
            self.assertAlmostEqual(c1["charge_capacity_mAh"], 1.25, places=6)
            self.assertAlmostEqual(c1["discharge_capacity_mAh"], 1.0, places=6)
            self.assertAlmostEqual(c1["charge_specific_capacity_mAh_g"], 625.0, places=4)
            self.assertAlmostEqual(c1["discharge_specific_capacity_mAh_g"], 500.0, places=4)
            self.assertAlmostEqual(c1["efficiency_percent"], 125.0, places=4)
            self.assertAlmostEqual(c1["charge_energy_Wh"], (3.600 + 0.975) / 1000, places=8)
            self.assertAlmostEqual(c1["discharge_energy_Wh"], 3.500 / 1000, places=8)
            self.assertAlmostEqual(c1["capacity_retention_percent"], 100.0, places=4)
            self.assertTrue(c1["has_both_directions"])

            # Cycle 2: charge = 0.9 + 0.2 = 1.1 mAh -> 550 mAh/g; discharge = 0.95 mAh -> 475 mAh/g
            self.assertAlmostEqual(c2["charge_capacity_mAh"], 1.1, places=6)
            self.assertAlmostEqual(c2["discharge_capacity_mAh"], 0.95, places=6)
            self.assertAlmostEqual(c2["charge_specific_capacity_mAh_g"], 550.0, places=4)
            self.assertAlmostEqual(c2["discharge_specific_capacity_mAh_g"], 475.0, places=4)
            self.assertAlmostEqual(c2["efficiency_percent"], 1.1 / 0.95 * 100, places=4)
            self.assertAlmostEqual(c2["charge_energy_Wh"], (3.240 + 0.780) / 1000, places=8)
            self.assertAlmostEqual(c2["discharge_energy_Wh"], 3.325 / 1000, places=8)
            self.assertAlmostEqual(c2["capacity_retention_percent"], 95.0, places=4)

            # Seamless compatibility with batch runner and Excel exporter
            manifest = nb.run_batch([ndax], root / "out", columns=range(7))
            self.assertEqual((manifest["success"], manifest["failed"]), (1, 0))
            self.assertTrue(Path(manifest["workbook"]).exists())

    def test_v17_mass_sources_override_and_missing_scq(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            # SCQ in EditStep.xml fallback
            edit_ndax = write_synthetic_v17_ndax(root / "edit_mass.ndax", scq_value="1500", scq_in_edit_step=True)
            res = ne.extract(edit_ndax)
            self.assertEqual(res["mass_mg"], 1.5)
            self.assertIn("EditStep.xml", res["mass_source"])

            # Missing SCQ fails in extract() unless override_mg is given
            no_mass = write_synthetic_v17_ndax(root / "no_mass.ndax", scq_value=None)
            with self.assertRaises(ne.ExtractionError):
                ne.extract(no_mass)
            res_override = ne.extract(no_mass, mass_mg=2.5)
            self.assertEqual(res_override["mass_mg"], 2.5)
            self.assertEqual(res_override["mass_source"], "explicit_user_mass_mg")

            # Unselected SCQ (Is_Select="0") also fails in extract()
            unselected = write_synthetic_v17_ndax(root / "unselected.ndax", scq_value="2000", scq_select="0")
            with self.assertRaises(ne.ExtractionError):
                ne.extract(unselected)

            # But read_neware_cell() allows mass_mg=None so plotting works in mAh
            cell = ne.read_neware_cell(no_mass)
            self.assertIsNone(cell.mass_mg)
            self.assertIsNone(cell.info["mass_mg"])
            self.assertEqual(cell.cycles, [1, 2])
            cell_unselected = ne.read_neware_cell(unselected)
            self.assertIsNone(cell_unselected.mass_mg)

    def test_v17_gb2312_and_gbk_no_decl_xml_decoding(self):
        with tempfile.TemporaryDirectory() as temporary:
            ndax = write_synthetic_v17_ndax(
                Path(temporary) / "gb_sample.ndax",
                barcode="正极样品_测试",
                xml_encoding="GB2312",
                no_step_xml_decl=True,
            )
            result = ne.extract(ndax)
            self.assertEqual(result["sample_name"]["value"], "正极样品_测试")
            self.assertEqual(result["mass_mg"], 2.0)
            cell = ne.read_neware_cell(ndax)
            self.assertEqual(cell.info["sample_name"], "正极样品_测试")
            self.assertEqual(cell.mass_mg, 2.0)

    def test_v17_extended_step_codes_and_error_validation(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            # Extended verified step codes: 22(OCV), 7(CCCV_Chg), 21(Control), 20(CCCV_DChg)
            ext_steps = [
                (0, 1, 22, 0, [(0, 3.2, 0.0, 0.0, 0.0, 0.0, 0.0)]),
                (0, 2, 7, 1000, [(0, 3.3, 1.0, 0.0, 0.0, 0.0, 0.0), (3_600_000, 3.9, 1.0, 1.0, 0.0, 3.6, 0.0)]),
                (0, 3, 21, 3_601_000, [(0, 3.85, 0.0, 0.0, 0.0, 0.0, 0.0)]),
                (0, 4, 20, 3_602_000, [(0, 3.8, -1.0, 0.0, 0.0, 0.0, 0.0), (3_600_000, 3.2, -1.0, 0.0, 0.9, 0.0, 3.15)]),
            ]
            ext_ndax = write_synthetic_v17_ndax(root / "extended_codes.ndax", steps=ext_steps)
            res = ne.extract(ext_ndax)
            self.assertEqual(res["audit"]["cycle_count"], 1)
            cell = ne.read_neware_cell(ext_ndax)
            self.assertEqual([s.kind for s in cell.steps], [cm.REST, cm.CHARGE, cm.REST, cm.DISCHARGE])
            self.assertEqual(cell.warnings, [])

            # Unknown step code 99 fails explicitly
            bad_steps = [(0, 1, 99, 0, [(0, 3.3, 1.0, 0.0, 0.0, 0.0, 0.0)])]
            bad_code = write_synthetic_v17_ndax(root / "bad_code.ndax", steps=bad_steps)
            with self.assertRaises(ne.ExtractionError):
                ne.extract(bad_code)
            with self.assertRaises(ne.ExtractionError):
                ne.read_neware_cell(bad_code)

            # Missing data_step.ndc fails explicitly
            missing_step = write_synthetic_v17_ndax(root / "missing_step.ndax", omit_members={"data_step.ndc"})
            with self.assertRaises(ne.ExtractionError):
                ne.extract(missing_step)
            with self.assertRaises(ne.ExtractionError):
                ne.read_neware_cell(missing_step)

            # Truncated data.ndc fails explicitly
            truncated = write_synthetic_v17_ndax(
                root / "truncated.ndax",
                extra_members={"data.ndc": bytes([1, 0, 17]) + b"\x00" * 5000},
            )
            with self.assertRaises(ne.ExtractionError):
                ne.extract(truncated)

            # Unsupported NDC version fails explicitly
            unsupported = write_synthetic_v17_ndax(
                root / "v14.ndax",
                extra_members={"data.ndc": bytes([1, 0, 14]) + b"\x00" * 4093},
            )
            with self.assertRaises(ne.ExtractionError):
                ne.read_neware_cell(unsupported)

    def test_v17_read_neware_cell_matches_extract_and_integrals(self):
        with tempfile.TemporaryDirectory() as temporary:
            ndax = write_synthetic_v17_ndax(Path(temporary) / "cell_v17_102_6_3_20251105223117.ndax")
            extracted = ne.extract(ndax)
            cell = ne.read_neware_cell(ndax)

            self.assertEqual(cell.source, "Neware .ndax (v17)")
            self.assertEqual(cell.info["format"], "neware_ndax")
            self.assertEqual(cell.info["ndc_version"], 17)
            self.assertEqual(cell.info["sample_name"], "cell_v17")
            self.assertEqual(cell.mass_mg, 2.0)
            self.assertEqual(cell.cycles, [1, 2])
            self.assertEqual(cell.warnings, [])
            self.assertEqual(float(cell.t[0]), 0.0)
            self.assertTrue(np.all(np.diff(cell.t) >= 0))

            # Verify per-step incremental Q/E starts at 0 and matches ∫|I|dt and ∫V|I|dt
            for s in cell.steps:
                self.assertEqual(float(cell.Q[s.start]), 0.0)
                self.assertEqual(float(cell.E[s.start]), 0.0)
                if s.kind == cm.REST:
                    self.assertEqual(s.capacity_mAh, 0.0)
                    self.assertEqual(s.energy_mWh, 0.0)
                else:
                    t_seg = cell.t[s.start:s.stop]
                    i_seg = cell.I[s.start:s.stop].astype(np.float64)
                    v_seg = cell.V[s.start:s.stop].astype(np.float64)
                    if s.kind == cm.CHARGE:
                        self.assertTrue(np.all(i_seg > 0))
                    else:
                        self.assertTrue(np.all(i_seg < 0))
                    q_int = float(np.trapezoid(np.abs(i_seg), t_seg) / 3600.0)
                    e_int = float(np.trapezoid(v_seg * np.abs(i_seg), t_seg) / 3600.0)
                    self.assertAlmostEqual(s.capacity_mAh, q_int, places=5)
                    self.assertAlmostEqual(s.energy_mWh, e_int, places=4)

            # Verify per-cycle sums in CellData match extract() totals
            for cyc_row in extracted["cycles"]:
                cyc = cyc_row["cycle"]
                chg_q = sum(s.capacity_mAh for s in cell.steps if s.cycle == cyc and s.kind == cm.CHARGE)
                dchg_q = sum(s.capacity_mAh for s in cell.steps if s.cycle == cyc and s.kind == cm.DISCHARGE)
                chg_e = sum(s.energy_mWh for s in cell.steps if s.cycle == cyc and s.kind == cm.CHARGE) / 1000.0
                dchg_e = sum(s.energy_mWh for s in cell.steps if s.cycle == cyc and s.kind == cm.DISCHARGE) / 1000.0
                self.assertAlmostEqual(chg_q, cyc_row["charge_capacity_mAh"], places=5)
                self.assertAlmostEqual(dchg_q, cyc_row["discharge_capacity_mAh"], places=5)
                self.assertAlmostEqual(chg_e, cyc_row["charge_energy_Wh"], places=7)
                self.assertAlmostEqual(dchg_e, cyc_row["discharge_energy_Wh"], places=7)

            # cycle_mode='discharge' should match extract(..., cycle_mode='discharge')
            ex_d = ne.extract(ndax, cycle_mode="discharge")
            cell_d = ne.read_neware_cell(ndax, cycle_mode="discharge")
            self.assertEqual(cell_d.cycles, [r["cycle"] for r in ex_d["cycles"]])

    def test_v2_read_neware_cell_voltage_current_integrals_and_missing_mass(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            ndax = write_synthetic_v2_cell_ndax(root / "v2_cell.ndax", with_scq=True)
            extracted = ne.extract(ndax)
            cell = ne.read_neware_cell(ndax)

            self.assertEqual(cell.source, "Neware .ndax (v2)")
            self.assertEqual(cell.info["format"], "neware_ndax")
            self.assertEqual(cell.info["ndc_version"], 2)
            self.assertEqual(cell.info["sample_name"], "V2Cell")
            self.assertEqual(cell.mass_mg, 1.0)
            self.assertEqual(cell.cycles, [1, 2])
            self.assertEqual(cell.warnings, [])
            self.assertEqual(float(cell.t[0]), 0.0)
            self.assertTrue(np.all(np.diff(cell.t) >= 0))

            # Cross-verify decoded V, I against ∫|I|dt and ∫V|I|dt vs raw_totals
            for s in cell.steps:
                self.assertEqual(float(cell.Q[s.start]), 0.0)
                self.assertEqual(float(cell.E[s.start]), 0.0)
                if s.kind == cm.REST:
                    self.assertEqual(s.capacity_mAh, 0.0)
                    continue
                t_seg = cell.t[s.start:s.stop]
                i_seg = cell.I[s.start:s.stop].astype(np.float64)
                v_seg = cell.V[s.start:s.stop].astype(np.float64)
                q_int = float(np.trapezoid(np.abs(i_seg), t_seg) / 3600.0)
                e_int = float(np.trapezoid(v_seg * np.abs(i_seg), t_seg) / 3600.0)
                self.assertAlmostEqual(s.capacity_mAh, q_int, places=5)
                self.assertAlmostEqual(s.energy_mWh, e_int, places=4)

            for cyc_row in extracted["cycles"]:
                cyc = cyc_row["cycle"]
                chg_q = sum(s.capacity_mAh for s in cell.steps if s.cycle == cyc and s.kind == cm.CHARGE)
                dchg_q = sum(s.capacity_mAh for s in cell.steps if s.cycle == cyc and s.kind == cm.DISCHARGE)
                self.assertAlmostEqual(chg_q, cyc_row["charge_capacity_mAh"], places=5)
                self.assertAlmostEqual(dchg_q, cyc_row["discharge_capacity_mAh"], places=5)

            # Missing SCQ in v2 fails extract() but succeeds in read_neware_cell() with mass_mg=None
            no_mass_v2 = write_synthetic_v2_cell_ndax(root / "v2_no_mass.ndax", with_scq=False)
            with self.assertRaises(ne.ExtractionError):
                ne.extract(no_mass_v2)
            cell_no_mass = ne.read_neware_cell(no_mass_v2)
            self.assertIsNone(cell_no_mass.mass_mg)
            self.assertEqual(cell_no_mass.cycles, [1, 2])

    def test_battery_extract_read_cell_dispatch(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            v2_path = write_synthetic_v2_cell_ndax(root / "sample_v2.ndax")
            v17_path = write_synthetic_v17_ndax(root / "sample_v17.ndax")

            c_v2 = be.read_cell(v2_path)
            self.assertIsInstance(c_v2, cm.CellData)
            self.assertEqual(c_v2.info["ndc_version"], 2)

            c_v17 = be.read_cell(v17_path)
            self.assertIsInstance(c_v17, cm.CellData)
            self.assertEqual(c_v17.info["ndc_version"], 17)

            sentinel = object()
            cex_path = root / "sample.cex"
            with patch.object(le, "read_land_cell", create=True, return_value=sentinel) as mock_land:
                got = be.read_cell(cex_path, cycle_mode="charge", allow_tail_skip=False)
            self.assertIs(got, sentinel)
            mock_land.assert_called_once_with(cex_path, cycle_mode="charge", allow_tail_skip=False)

            with self.assertRaises(ne.ExtractionError):
                be.read_cell(root / "unsupported.txt")

    def test_v17_multipage_rollback_rest_only_and_non_zip(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            # Multi-page (> 495 points so data.ndc spans 2 pages and data_runInfo.ndc spans 13 pages)
            n_pts = 500
            pts_chg = [
                (i * 1000, 3.3 + 0.6 * i / (n_pts - 1), 1.0,
                 i / 3600.0, 0.0, (3.3 + 0.3 * i / (n_pts - 1)) * i / 3600.0, 0.0)
                for i in range(n_pts)
            ]
            multipage = write_synthetic_v17_ndax(
                root / "multipage.ndax",
                steps=[(0, 1, 1, 0, pts_chg)],
                duplicate_idx1=True,
            )
            res = ne.extract(multipage)
            self.assertEqual(res["audit"]["record_count"], n_pts)
            self.assertAlmostEqual(res["cycles"][0]["charge_capacity_mAh"], (n_pts - 1) / 3600.0, places=5)
            cell = ne.read_neware_cell(multipage)
            self.assertEqual(cell.n_points, n_pts)
            self.assertAlmostEqual(cell.steps[0].capacity_mAh, (n_pts - 1) / 3600.0, places=5)

            # Within-step cumulative rollback rejected by extract()
            rollback_q = write_synthetic_v17_ndax(
                root / "rollback_q.ndax",
                steps=[(0, 1, 1, 0, [
                    (0, 3.3, 1.0, 0.0, 0.0, 0.0, 0.0),
                    (1000, 3.4, 1.0, 0.5, 0.0, 1.7, 0.0),
                    (2000, 3.5, 1.0, 0.2, 0.0, 1.7, 0.0),
                ])],
            )
            with self.assertRaises(ne.ExtractionError):
                ne.extract(rollback_q)

            # Within-step time rollback rejected by extract()
            rollback_t = write_synthetic_v17_ndax(
                root / "rollback_t.ndax",
                steps=[(0, 1, 1, 0, [
                    (0, 3.3, 1.0, 0.0, 0.0, 0.0, 0.0),
                    (2000, 3.4, 1.0, 0.5, 0.0, 1.7, 0.0),
                    (1000, 3.5, 1.0, 0.6, 0.0, 2.0, 0.0),
                ])],
            )
            with self.assertRaises(ne.ExtractionError):
                ne.extract(rollback_t)

            # Rest-only v17 fails extract() for auto & explicit cycle_mode, but succeeds in read_neware_cell()
            rest_only = write_synthetic_v17_ndax(
                root / "rest_only.ndax",
                steps=[(0, 1, 4, 0, [(0, 3.2, 0.0, 0.0, 0.0, 0.0, 0.0), (60_000, 3.21, 0.0, 0.0, 0.0, 0.0, 0.0)])],
            )
            for mode in ("auto", "charge", "discharge"):
                with self.assertRaises(ne.ExtractionError):
                    ne.extract(rest_only, cycle_mode=mode)
            ocv_cell = ne.read_neware_cell(rest_only)
            self.assertEqual(ocv_cell.cycles, [])
            self.assertEqual(ocv_cell.n_points, 2)

            # Non-zip file raises ExtractionError
            not_zip = root / "fake.ndax"
            not_zip.write_bytes(b"NEWARE_LEGACY_NDA_FILE")
            with self.assertRaises(ne.ExtractionError):
                ne.extract(not_zip)
            with self.assertRaises(ne.ExtractionError):
                ne.read_neware_cell(not_zip)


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
