"""Synthetic tests for LAND v5.0 (32B), CV charge 0x05 (16B/32B),
cross-rest continuation, native_cycle=0 startup, 32B tail recovery,
and point-level read_land_cell() across all three LAND layouts.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
import struct
import tempfile
import unittest

import numpy as np

from cell_model import CHARGE as CM_CHARGE, DISCHARGE as CM_DISCHARGE, REST as CM_REST
from land_extract import V5_VERIFICATION_NOTE, extract, read_cex, read_land_cell
from land_statistics import CHARGE, DISCHARGE
from land_tail import last_cycle_boundary
from neware_extract import ExtractionError
from test_land_energy import header as header16, marker as marker16, step as step16, point as point16


# --- Synthetic v5.0 (32B) binary builders ---------------------------------

def v5_header(*, first=CHARGE, mass_g=0.01, ranges=(0xe005, 0xc005)):
    data = bytearray(64)
    data[:8] = b'\x10\x11\x09\x88\x00\x00\x05\x00'
    struct.pack_into('<HHfB', data, 24, ranges[0], ranges[1], mass_g, int(first == DISCHARGE))
    return bytes(data)


def v5_block(kind, payload):
    if kind == 0x15:
        assert len(payload) % 16 == 0
        size_field = len(payload) // 16
    else:
        size_field = len(payload)
    w1 = (size_field << 16) | (kind & 0xffff)
    head = struct.pack('<4I', 0xffffaaaa, w1, 0, 0) + bytes(16)
    tail = struct.pack('<4I', 0xffffbbbb, w1, 0, 0) + bytes(16)
    return head + payload + tail


def v5_plan_block(*, plan_ver=0x50, flags=0, payload_len=128):
    plan = bytearray(payload_len)
    plan[:4] = b'\x22\x11\x09\x88'
    struct.pack_into('<H', plan, 4, plan_ver)
    struct.pack_into('<H', plan, 46, flags)
    return v5_block(0x15, bytes(plan))


def v5_cc_block(cell_name='SYN-V5-CELL', payload_len=128):
    payload = bytearray(payload_len)
    encoded = cell_name.encode('gbk')[:47]
    payload[16:16 + len(encoded)] = encoded
    return v5_block(0xcc, bytes(payload))


def v5_ctrl(kind, word2=0, word3=0):
    return struct.pack('<4I', 0xffffccc1, kind & 0xffff, word2, word3) + bytes(16)


def v5_marker(mode, native=0, step_code=0x8001):
    flag = int(mode == DISCHARGE)
    w3 = ((step_code & 0xffff) << 16) | (native & 0xffff)
    return v5_ctrl(0x44, flag, w3)


def v5_ref(kind, value, flags=0x8200):
    return struct.pack('<IIfI', 0xffffccc1, kind, value, flags) + bytes(16)


def v5_step(mode_byte, *, ts=1795400000, native=0, step_code=0x8001, kind=0x22, sub_mode=None):
    if sub_mode is None:
        sub_mode = {0x70: 0x70, 0x76: 0x03, 0x03: 0x03, 0x05: 0x05, 0x75: 0x02, 0x02: 0x02}.get(mode_byte, mode_byte)
    raw = bytearray(32)
    struct.pack_into('<IIQ', raw, 0, 0xffffccc2, kind & 0xffff, ts)
    raw[16] = mode_byte
    raw[17] = sub_mode
    struct.pack_into('<HH', raw, 20, native, step_code)
    return bytes(raw)


def v5_point(t_ms, V, I_A, Q_Ah, E_Wh, *, sig=0xffffccc3, pad=0):
    return struct.pack('<IIQffff', sig, pad, t_ms, V, I_A, Q_Ah, E_Wh)


def v5_full_two_cycle_stream(*, include_markers=True, include_resume_25=False,
                             include_c4=False, first=CHARGE, plan_flags=0):
    """Build a realistic 2-cycle v5.0 stream:
    Cycle 1 (native=0): Rest -> CC_Chg -> CV_Chg (0x05) -> Rest -> CC_DChg -> Rest -> CC_DChg -> Rest
    Cycle 2 (native=1): CC_Chg (+ optional 0x25 resume) -> CV_Chg -> Rest -> CC_DChg -> Rest
    """
    blob = bytearray(v5_header(first=first, mass_g=0.01))
    blob += v5_block(0xaa, bytes(64))
    blob += v5_block(0x56, bytes(96))
    blob += v5_block(0x78, bytes(64))
    blob += v5_plan_block(flags=plan_flags)
    blob += v5_ctrl(0x88, 0x60002, 2)
    blob += v5_ctrl(0x55, 0, 0)
    blob += v5_ctrl(0x33, 0x201, 1795400000)

    sig_alt = 0xffffccc4 if include_c4 else 0xffffccc3

    # Cycle 1 charge group (native=0): leading rest + CC + CV share marker
    if include_markers:
        blob += v5_marker(CHARGE, 0, 0x8001)
    blob += v5_step(0x70, ts=1795400000, native=0, step_code=0x8001)
    blob += v5_point(0, 3.10, 0.0, 0.0, 0.0)
    blob += v5_point(60_000, 3.11, 0.0, 0.0, 0.0)

    blob += v5_step(0x76, ts=1795400060, native=0, step_code=0x8002)
    blob += v5_point(60_100, 3.15, 0.001, 0.0, 0.0)
    blob += v5_point(1_860_100, 3.50, 0.001, 0.0005, 0.00165)
    blob += v5_point(3_660_100, 3.75, 0.001, 0.0010, 0.00345, sig=sig_alt)

    # CV charge 0x05 continues Q/E from 0.0010 Ah / 0.00345 Wh -> 0.0012 Ah / 0.00420 Wh
    blob += v5_step(0x05, ts=1795403660, native=0, step_code=0x8003)
    blob += v5_point(3_660_600, 3.75, 0.0009, 0.0010, 0.00345)
    blob += v5_point(4_560_600, 3.75, 0.0002, 0.0012, 0.00420, sig=sig_alt)

    blob += v5_step(0x70, ts=1795404560, native=0, step_code=0x8004)
    blob += v5_point(4_560_700, 3.70, 0.0, 0.0012, 0.00420)
    blob += v5_point(4_860_700, 3.60, 0.0, 0.0012, 0.00420)

    # Cycle 1 discharge group (native=0): CC_DChg -> Rest -> supplement CC_DChg
    if include_markers:
        blob += v5_marker(DISCHARGE, 0, 0x8005)
    blob += v5_step(0x75, ts=1795404860, native=0, step_code=0x8005)
    blob += v5_point(4_860_800, 3.55, -0.001, 0.0, 0.0)
    blob += v5_point(8_460_800, 2.00, -0.001, 0.0010, 0.00330)

    blob += v5_step(0x70, ts=1795408460, native=0, step_code=0x8006)
    blob += v5_point(8_460_900, 2.10, 0.0, 0.0010, 0.00330)
    blob += v5_point(8_760_900, 2.70, 0.0, 0.0010, 0.00330)

    blob += v5_step(0x75, ts=1795408760, native=0, step_code=0x8007)
    blob += v5_point(8_761_000, 2.65, -0.0002, 0.0010, 0.00330)
    blob += v5_point(9_661_000, 2.00, -0.0002, 0.00105, 0.00342)

    blob += v5_step(0x70, ts=1795409660, native=0, step_code=0x8008)
    blob += v5_point(9_661_100, 2.20, 0.0, 0.00105, 0.00342)

    # Cycle 2 charge group (native=1)
    if include_markers:
        blob += v5_marker(CHARGE, 1, 0x8009)
    blob += v5_step(0x76, ts=1795409960, native=1, step_code=0x8009)
    blob += v5_point(9_961_100, 2.50, 0.001, 0.0, 0.0)
    blob += v5_point(11_761_100, 3.40, 0.001, 0.0005, 0.00160)
    if include_resume_25:
        blob += v5_step(0x76, ts=1795411761, native=1, step_code=0x8009, kind=0x25)
        blob += v5_point(11_761_200, 3.41, 0.001, 0.0005, 0.00160)
        blob += v5_point(13_561_200, 3.75, 0.001, 0.0010, 0.00340)
    else:
        blob += v5_point(13_561_100, 3.75, 0.001, 0.0010, 0.00340)

    blob += v5_step(0x05, ts=1795413562, native=1, step_code=0x800a)
    blob += v5_point(13_561_700, 3.75, 0.0008, 0.0010, 0.00340)
    blob += v5_point(14_461_700, 3.75, 0.0001, 0.00115, 0.00396)

    # Cycle 2 discharge group (native=1)
    if include_markers:
        blob += v5_marker(DISCHARGE, 1, 0x800b)
    blob += v5_step(0x02, ts=1795414500, native=1, step_code=0x800b, sub_mode=0x02)
    blob += v5_point(14_500_000, 3.55, -0.001, 0.0, 0.0)
    blob += v5_point(18_100_000, 2.00, -0.001, 0.00095, 0.00310)

    blob += v5_step(0x70, ts=1795418100, native=1, step_code=0x800c)
    blob += v5_point(18_100_100, 2.20, 0.0, 0.00095, 0.00310)
    blob += v5_cc_block('SYN-V5-CELL')
    return bytes(blob)


def v5_three_cycle_stream(first=CHARGE, start_native=0):
    """Build a 3-cycle v5.0 stream for tail recovery testing."""
    blob = bytearray(v5_header(first=first, mass_g=0.01))
    blob += v5_plan_block(flags=0)
    starts, endpoints = [], []
    native = start_native
    t_ms = 0
    ts = 1795400000
    for idx in range(6):
        mode = first if idx % 2 == 0 else (DISCHARGE if first == CHARGE else CHARGE)
        if idx > 0 and mode == CHARGE:
            native += 1
        if idx % 2 == 0:
            starts.append(len(blob))
        blob += v5_marker(mode, native, 0x8001 + idx)
        blob += v5_step(mode, ts=ts, native=native, step_code=0x8001 + idx)
        cur = 0.001 if mode == CHARGE else -0.001
        blob += v5_point(t_ms, 3.2, cur, 0.0, 0.0)
        blob += v5_point(t_ms + 1_000_000, 3.5, cur, 0.0005, 0.0017)
        endpoints.append(len(blob))
        blob += v5_point(t_ms + 2_000_000, 3.7 if mode == CHARGE else 2.0, cur, 0.0010, 0.0034)
        t_ms += 2_100_000
        ts += 2100
    return bytes(blob), starts, endpoints


# --- Synthetic 16B builders with 0x05 CV charge and (0xe005, 0xc005) ------

def float16_c005_header(first=CHARGE, mass_g=0.01):
    head = bytearray(64)
    head[:8] = b'\x10\x11\x09\x88\x07\x00\x04\x00'
    struct.pack_into('<HHfB', head, 24, 0xe005, 0xc005, mass_g, int(first == DISCHARGE))
    return bytes(head)


def step16_with_range(mode, range_code=5, ts=1775205000, step_code=0x8001):
    w1 = ((step_code & 0xffff) << 16) | 0x22
    w2 = ((range_code & 0x0f) << 8) | (mode & 0xff)
    return struct.pack('<4I', 0xffffcccd, w1, w2, ts)


def pt16_float(t_10ms, v_raw, i_raw, q_Ah, e_Wh):
    return struct.pack('<Ihhff', t_10ms, v_raw, i_raw, q_Ah, e_Wh)


class LandV5AndCvTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def write_cex(self, name, blob):
        path = self.base / name
        path.write_bytes(blob)
        return path

    # ---- 1. 16B CV charge 0x05 + native_cycle=0 + cross-rest + scaling ----

    def test_16b_float16_cv_charge_zero_start_and_cross_rest_split_discharge(self):
        # Simulate a 16B float16 file with (0xe005, 0xc005), 10ms timer,
        # rng=5 (1 mA full scale) in Cycle 1 and rng=4 (5 mA full scale) in Cycle 2.
        # Cycle 1: Rest + CC_Chg (0x76) + CV_Chg (0x05) under native=0;
        #          CC_DChg (0x75) + Rest + CC_DChg (0x75) under native=0.
        # Cycle 2: CC_Chg (0x76, rng=4) + CV_Chg (0x05, rng=4) under native=1;
        #          CC_DChg (0x75, rng=4) under native=1.
        blob = bytearray(float16_c005_header(CHARGE, mass_g=0.01))
        # Cycle 1 Charge marker (native=0)
        blob += marker16('float16', CHARGE, 0)
        blob += step16_with_range(0x70, range_code=5, ts=1775205000, step_code=0x8001)
        blob += pt16_float(0, 20644, 0, 0.0, 0.0)
        blob += pt16_float(360000, 20644, 0, 0.0, 0.0)
        # CC charge: 0.2 mA -> i_raw = round(0.2 * 32256 / 1.0) = 6451; dt = 3600s (360000 ticks) -> dQ = 0.0002 Ah
        blob += step16_with_range(0x76, range_code=5, ts=1775208600, step_code=0x8002)
        blob += pt16_float(360010, 20644, 6451, 0.0, 0.0)
        blob += pt16_float(720010, 24192, 6451, 0.00020, 0.00070)
        # CV charge 0x05 continues Q from 0.00020 -> 0.00025 Ah at 3.75V (v_raw=24192)
        blob += step16_with_range(0x05, range_code=5, ts=1775212200, step_code=0x8003)
        blob += pt16_float(720020, 24192, 5000, 0.00020, 0.00070)
        blob += pt16_float(840020, 24192, 1451, 0.00025, 0.0008875)
        blob += step16_with_range(0x70, range_code=5, ts=1775213400, step_code=0x8004)
        blob += pt16_float(840030, 24000, 0, 0.00025, 0.0008875)
        # Cycle 1 Discharge marker (native=0): split across rest
        blob += marker16('float16', DISCHARGE, 0)
        blob += step16_with_range(0x75, range_code=5, ts=1775213500, step_code=0x8005)
        blob += pt16_float(850000, 23000, -6451, 0.0, 0.0)
        blob += pt16_float(1210000, 12902, -6451, 0.00020, 0.00066)
        blob += step16_with_range(0x70, range_code=5, ts=1775217100, step_code=0x8006)
        blob += pt16_float(1210010, 15000, 0, 0.00020, 0.00066)
        blob += step16_with_range(0x75, range_code=5, ts=1775217200, step_code=0x8007)
        blob += pt16_float(1220000, 15000, -3226, 0.00020, 0.00066)
        blob += pt16_float(1328000, 12902, -3226, 0.00023, 0.00073)
        # Cycle 2 Charge marker (native=1, rng=4 -> 5 mA full scale): 1.0 mA -> i_raw = 6451
        blob += marker16('float16', CHARGE, 1)
        blob += step16_with_range(0x76, range_code=4, ts=1775218300, step_code=0x8008)
        blob += pt16_float(1330000, 16000, 6451, 0.0, 0.0)
        blob += pt16_float(1402000, 24192, 6451, 0.00020, 0.00068)
        blob += step16_with_range(0x05, range_code=4, ts=1775219020, step_code=0x8009)
        blob += pt16_float(1402010, 24192, 3226, 0.00020, 0.00068)
        blob += pt16_float(1438010, 24192, 645, 0.00022, 0.000755)
        # Cycle 2 Discharge marker (native=1, rng=4)
        blob += marker16('float16', DISCHARGE, 1)
        blob += step16_with_range(0x75, range_code=4, ts=1775219380, step_code=0x800a)
        blob += pt16_float(1440000, 23000, -6451, 0.0, 0.0)
        blob += pt16_float(1515600, 12902, -6451, 0.00021, 0.00067)

        path = self.write_cex('float16_cv.cex', bytes(blob))
        res = extract(path)
        self.assertEqual(len(res['cycles']), 2)
        self.assertEqual(res['audit']['continued_steps'], 3)
        self.assertIn(0x05, res['audit']['source_step_modes'])
        # Exact final values (not doubled!)
        self.assertAlmostEqual(res['cycles'][0]['charge_capacity_mAh'], 0.25, places=6)
        self.assertAlmostEqual(res['cycles'][0]['discharge_capacity_mAh'], 0.23, places=6)
        self.assertAlmostEqual(res['cycles'][1]['charge_capacity_mAh'], 0.22, places=6)
        self.assertAlmostEqual(res['cycles'][1]['discharge_capacity_mAh'], 0.21, places=6)
        self.assertEqual(res['cycles'][0]['source_step_endpoints'][0]['source_modes'], [0x76, 0x05])

        # Verify read_land_cell(): units, voltage/current scaling, and ZERO double-counting
        cell = read_land_cell(path)
        self.assertEqual(cell.source, 'LAND .cex (float16)')
        self.assertEqual(cell.cycles, [1, 2])
        self.assertEqual(cell.info['layout'], 'float16')
        self.assertEqual(cell.info['format'], 'land_cex')
        self.assertAlmostEqual(cell.mass_mg, 10.0, places=5)
        self.assertEqual(cell.t.dtype, np.float64)
        self.assertEqual(cell.V.dtype, np.float32)
        self.assertEqual(cell.I.dtype, np.float32)
        self.assertEqual(cell.Q.dtype, np.float32)
        self.assertEqual(cell.E.dtype, np.float32)
        self.assertTrue(np.all(np.diff(cell.t) >= 0))
        # Voltage scale: 24192 * 5 / 32256 == 3.75 V exact
        cv_steps = [s for s in cell.steps if s.mode == 'CV_Chg']
        self.assertEqual(len(cv_steps), 2)
        self.assertAlmostEqual(cv_steps[0].V_end, 3.75, places=4)
        # Current scale: Cycle 1 CC (rng=5) ~ 0.20 mA; Cycle 2 CC (rng=4) ~ 1.00 mA
        cc_chg_steps = [s for s in cell.steps if s.mode == 'CC_Chg']
        self.assertAlmostEqual(cc_chg_steps[0].I_mean_mA, 6451 * 1.0 / 32256.0, places=5)
        self.assertAlmostEqual(cc_chg_steps[1].I_mean_mA, 6451 * 5.0 / 32256.0, places=5)
        # Rest steps have zero Q and E
        for s in cell.steps:
            if s.kind == CM_REST:
                self.assertEqual(s.capacity_mAh, 0.0)
                self.assertEqual(s.energy_mWh, 0.0)
            else:
                self.assertAlmostEqual(float(cell.Q[s.start]), 0.0, places=6)
        # Per-cycle totals match extract() with zero double-counting
        for row in res['cycles']:
            c = row['cycle']
            self.assertAlmostEqual(
                sum(s.capacity_mAh for s in cell.steps if s.cycle == c and s.kind == CM_CHARGE),
                row['charge_capacity_mAh'], places=6)
            self.assertAlmostEqual(
                sum(s.capacity_mAh for s in cell.steps if s.cycle == c and s.kind == CM_DISCHARGE),
                row['discharge_capacity_mAh'], places=6)
            self.assertAlmostEqual(
                sum(s.energy_mWh for s in cell.steps if s.cycle == c and s.kind == CM_CHARGE),
                row['charge_energy_mWh'], places=6)
            self.assertAlmostEqual(
                sum(s.energy_mWh for s in cell.steps if s.cycle == c and s.kind == CM_DISCHARGE),
                row['discharge_energy_mWh'], places=6)

    def test_16b_counter16_cv_charge_and_current_integrity(self):
        # counter16 CC + CV 0x05 under same marker
        blob = header16('counter16', CHARGE) + marker16('counter16', CHARGE, 0)
        blob += step16(CHARGE, 100) + point16('counter16', 0, 0, 0, CHARGE) + point16('counter16', 10, 1000, 2000, CHARGE)
        blob += step16(0x05, 110) + point16('counter16', 11, 1000, 2000, CHARGE) + point16('counter16', 20, 1500, 3000, CHARGE)
        path = self.write_cex('counter16_cv.cex', blob)
        res = extract(path)
        self.assertEqual(res['audit']['continued_steps'], 1)
        self.assertEqual(res['cycles'][0]['source_step_endpoints'][0]['source_modes'], [0x76, 0x05])
        cell = read_land_cell(path)
        self.assertEqual(cell.source, 'LAND .cex (counter16)')
        self.assertAlmostEqual(
            sum(s.capacity_mAh for s in cell.steps if s.cycle == 1 and s.kind == CM_CHARGE),
            res['cycles'][0]['charge_capacity_mAh'], places=7)
        # Interior non-positive current inside 0x05 must fail
        bad = bytearray(blob)
        bad_off = len(blob) - 32  # first point of 0x05 step
        struct.pack_into('<h', bad, bad_off + 6, 0)
        with self.assertRaises(ExtractionError):
            read_cex(bytes(bad))

    # ---- 2. 32B v5.0 full pipeline & validation ---------------------------

    def test_v5_full_pipeline_cv_split_discharge_resume_25_and_c4(self):
        for include_markers in (True, False):
            for include_resume_25 in (False, True):
                with self.subTest(include_markers=include_markers, include_resume_25=include_resume_25):
                    blob = v5_full_two_cycle_stream(
                        include_markers=include_markers,
                        include_resume_25=include_resume_25,
                        include_c4=True,
                    )
                    path = self.write_cex(f'v5_{include_markers}_{include_resume_25}.cex', blob)
                    res = extract(path)
                    self.assertEqual(res['audit']['layout'], 'float32_v5')
                    self.assertEqual(res['audit']['verification_note'], V5_VERIFICATION_NOTE)
                    self.assertEqual(res['warnings'], [])
                    self.assertEqual(res['audit']['embedded_blocks_skipped'], 5)
                    self.assertEqual(res['audit']['continued_steps'], 3)
                    self.assertEqual(len(res['cycles']), 2)
                    c1, c2 = res['cycles']
                    self.assertAlmostEqual(c1['charge_capacity_mAh'], 1.20, places=5)
                    self.assertAlmostEqual(c1['discharge_capacity_mAh'], 1.05, places=5)
                    self.assertAlmostEqual(c1['charge_energy_mWh'], 4.20, places=5)
                    self.assertAlmostEqual(c1['discharge_energy_mWh'], 3.42, places=5)
                    self.assertAlmostEqual(c2['charge_capacity_mAh'], 1.15, places=5)
                    self.assertAlmostEqual(c2['discharge_capacity_mAh'], 0.95, places=5)
                    self.assertAlmostEqual(c2['charge_energy_mWh'], 3.96, places=5)
                    self.assertAlmostEqual(c2['discharge_energy_mWh'], 3.10, places=5)
                    self.assertEqual(c1['source_step_endpoints'][0]['source_modes'], [0x76, 0x05])
                    expected_c2_chg_modes = [0x76, 0x76, 0x05] if include_resume_25 else [0x76, 0x05]
                    self.assertEqual(c2['source_step_endpoints'][0]['source_modes'], expected_c2_chg_modes)

                    # Point-level CellData must match extract() with ZERO double-counting
                    cell = read_land_cell(path)
                    self.assertEqual(cell.source, 'LAND .cex (v5)')
                    self.assertEqual(cell.info['cell_name'], 'SYN-V5-CELL')
                    self.assertEqual(cell.info['layout'], 'float32_v5')
                    self.assertEqual(cell.info['format'], 'land_cex')
                    self.assertEqual(cell.cycles, [1, 2])
                    self.assertEqual(cell.warnings, [])
                    self.assertTrue(np.all(np.diff(cell.t) >= 0))
                    self.assertEqual(float(cell.t[0]), 0.0)
                    for row in res['cycles']:
                        cyc = row['cycle']
                        qch = sum(s.capacity_mAh for s in cell.steps if s.cycle == cyc and s.kind == CM_CHARGE)
                        qdis = sum(s.capacity_mAh for s in cell.steps if s.cycle == cyc and s.kind == CM_DISCHARGE)
                        ech = sum(s.energy_mWh for s in cell.steps if s.cycle == cyc and s.kind == CM_CHARGE)
                        edis = sum(s.energy_mWh for s in cell.steps if s.cycle == cyc and s.kind == CM_DISCHARGE)
                        self.assertAlmostEqual(qch, row['charge_capacity_mAh'], places=5)
                        self.assertAlmostEqual(qdis, row['discharge_capacity_mAh'], places=5)
                        self.assertAlmostEqual(ech, row['charge_energy_mWh'], places=5)
                        self.assertAlmostEqual(edis, row['discharge_energy_mWh'], places=5)
                    # Every step's Q starts at 0.0 (no inherited offset in Step Q)
                    for s in cell.steps:
                        self.assertAlmostEqual(float(cell.Q[s.start]), 0.0, places=6)

    def test_v5_rest_only_raises_no_active_data(self):
        blob = (v5_header() + v5_plan_block() + v5_ctrl(0x88, 0x60002, 2) + v5_ctrl(0x55)
                + v5_marker(CHARGE, 0) + v5_step(0x70, ts=1795400000, native=0)
                + v5_point(0, 0.18, 0.0, 0.0, 0.0) + v5_point(10_000, 0.18, 0.0, 0.0, 0.0)
                + v5_cc_block())
        path = self.write_cex('rest_only.cex', blob)
        with self.assertRaisesRegex(ExtractionError, 'CEX 中没有充放电数据'):
            extract(path)
        with self.assertRaisesRegex(ExtractionError, 'CEX 中没有充放电数据'):
            read_land_cell(path)

    def test_v5_validation_rejections_and_edge_cases(self):
        # 1) Bad plan version in 0x15
        bad_ver = v5_header() + v5_plan_block(plan_ver=0x37) + v5_marker(CHARGE, 0) + v5_step(0x76) + v5_point(0, 3.2, 0.001, 0.0, 0.0)
        with self.assertRaises(ExtractionError):
            read_cex(bad_ver)
        # 2) Bad retention flags in 0x15
        bad_flags = v5_header() + v5_plan_block(flags=0x1234) + v5_marker(CHARGE, 0) + v5_step(0x76) + v5_point(0, 3.2, 0.001, 0.0, 0.0)
        with self.assertRaises(ExtractionError):
            read_cex(bad_flags)
        # 3) Corrupted config block trailer
        bad_blk = bytearray(v5_header() + v5_block(0xaa, bytes(64)) + v5_marker(CHARGE, 0) + v5_step(0x76) + v5_point(0, 3.2, 0.001, 0.0, 0.0))
        bad_blk[64 + 32 + 64] = 0x00
        with self.assertRaises(ExtractionError):
            read_cex(bytes(bad_blk))
        # 4) Unknown 0xffffccc1 control kind
        bad_ctrl = v5_header() + v5_ctrl(0x99) + v5_marker(CHARGE, 0) + v5_step(0x76) + v5_point(0, 3.2, 0.001, 0.0, 0.0)
        with self.assertRaises(ExtractionError):
            read_cex(bad_ctrl)
        # 5) Unknown 0xffffccc2 step kind
        bad_skind = v5_header() + v5_marker(CHARGE, 0) + v5_step(0x76, kind=0x29) + v5_point(0, 3.2, 0.001, 0.0, 0.0)
        with self.assertRaises(ExtractionError):
            read_cex(bad_skind)
        # 6) Mismatched step_native_cycle vs 0x44 native_cycle
        bad_nat = v5_header() + v5_marker(CHARGE, 0) + v5_step(0x76, native=1) + v5_point(0, 3.2, 0.001, 0.0, 0.0)
        with self.assertRaises(ExtractionError):
            read_cex(bad_nat)
        # 7) Nonzero current in 0x70 rest step
        bad_rest_i = v5_header() + v5_marker(CHARGE, 0) + v5_step(0x70) + v5_point(0, 3.2, 0.0001, 0.0, 0.0)
        with self.assertRaises(ExtractionError):
            read_cex(bad_rest_i)
        # 8) Non-zero pad is audited rather than silently lost
        with_pad = (v5_header() + v5_marker(CHARGE, 0) + v5_step(0x76)
                    + v5_point(0, 3.2, 0.001, 0.0, 0.0, pad=7)
                    + v5_point(1000, 3.3, 0.001, 0.0001, 0.0003))
        meta = {}
        read_cex(with_pad, metadata=meta)
        self.assertEqual(meta['nonzero_data_pad_count'], 1)
        # 9) Terminal current mismatch accepted ONLY with following steady rest holding same Q/E
        term_ok = (v5_header() + v5_marker(CHARGE, 0) + v5_step(0x76, ts=1000)
                   + v5_point(0, 3.2, 0.001, 0.0, 0.0)
                   + v5_point(1000, 3.7, 0.0, 0.0005, 0.0017)
                   + v5_step(0x70, ts=1001)
                   + v5_point(1001, 3.65, 0.0, 0.0005, 0.0017))
        meta = {}
        read_cex(term_ok, metadata=meta)
        self.assertEqual(meta['terminal_current_anomaly_count'], 1)
        # Without rest -> rejected
        with self.assertRaises(ExtractionError):
            read_cex(term_ok[:-64])
        # 10) Negative energy / energy decrease audited while preserving final value
        neg_e = (v5_header() + v5_marker(CHARGE, 0) + v5_step(0x76, ts=1000)
                 + v5_point(0, 0.0, 0.001, 0.0, 0.0)
                 + v5_point(1000, 1.0, 0.001, 0.0005, 0.0002)
                 + v5_point(2000, -0.5, 0.001, 0.0010, -0.0001))
        path = self.write_cex('v5_neg_e.cex', neg_e)
        res = extract(path)
        self.assertAlmostEqual(res['cycles'][0]['charge_energy_Wh'], -0.0001, places=6)
        self.assertEqual(res['audit']['energy_decrease_count'], 1)
        self.assertEqual(res['audit']['negative_energy_record_count'], 1)
        # 11) Mixed synthetic (no 0x44) followed by later 0x44 rejected
        mixed = (v5_header() + v5_step(0x76, ts=1000, native=0) + v5_point(0, 3.2, 0.001, 0.0, 0.0)
                 + v5_marker(DISCHARGE, 0) + v5_step(0x75, ts=1001, native=0) + v5_point(1000, 3.0, -0.001, 0.0, 0.0))
        with self.assertRaises(ExtractionError):
            read_cex(mixed)

    def test_v5_discharge_first_and_b1_b2_references(self):
        blob = bytearray(v5_header(first=DISCHARGE, mass_g=0.01))
        blob += v5_plan_block(flags=0)
        blob += v5_marker(DISCHARGE, 0) + v5_step(0x75, ts=1000, native=0)
        blob += v5_point(0, 3.5, -0.001, 0.0, 0.0) + v5_point(1000, 2.0, -0.001, 0.0010, 0.0030)
        blob += v5_marker(CHARGE, 1) + v5_step(0x76, ts=2000, native=1)
        blob += v5_point(2000, 2.5, 0.001, 0.0, 0.0) + v5_point(3000, 3.7, 0.001, 0.0012, 0.0040)
        blob += v5_ref(0xb1, 0.0012, 0x8200) + v5_ref(0xb2, 0.0040, 0x8200)
        blob += v5_marker(DISCHARGE, 1) + v5_step(0x75, ts=4000, native=1)
        blob += v5_point(4000, 3.5, -0.001, 0.0, 0.0) + v5_point(5000, 2.0, -0.001, 0.0009, 0.0027)
        blob += v5_marker(CHARGE, 2) + v5_step(0x76, ts=6000, native=2)
        blob += v5_point(6000, 2.5, 0.001, 0.0, 0.0) + v5_point(7000, 3.7, 0.001, 0.00096, 0.0032)
        path = self.write_cex('v5_dis_first.cex', bytes(blob))
        res = extract(path)
        self.assertEqual(len(res['cycles']), 2)
        self.assertEqual(res['audit']['capacity_retention_mode'], 'file_reference')
        self.assertAlmostEqual(res['cycles'][1]['capacity_retention_percent'], 80.0, places=3)
        self.assertAlmostEqual(res['cycles'][1]['energy_retention_percent'], 80.0, places=3)

    # ---- 3. 32B v5.0 & 16B CV/zero-start tail recovery --------------------

    def test_v5_tail_recovery_and_strict_rejections(self):
        for first in (CHARGE, DISCHARGE):
            for start_native in ((0, 1) if first == CHARGE else (0,)):
                with self.subTest(first=first, start_native=start_native):
                    good, starts, ends = v5_three_cycle_stream(first=first, start_native=start_native)
                    path_good = self.write_cex('good.cex', good)
                    expected = extract(path_good)['cycles'][:2]

                    # NaN in last cycle (either half-cycle) salvages first 2 cycles
                    for offset in ends[-2:]:
                        bad = bytearray(good)
                        struct.pack_into('<f', bad, offset + 28, float('nan'))
                        p_bad = self.write_cex('bad_nan.cex', bytes(bad))
                        res = extract(p_bad)
                        self.assertEqual(res['cycles'], expected)
                        self.assertTrue(res['audit']['tail_cycle_omitted'])
                        self.assertEqual(res['source_sha256'], hashlib.sha256(bytes(bad)).hexdigest())
                        self.assertEqual(res['audit']['omitted_tail']['start_offset'], starts[2])
                        self.assertIn('部分提取', res['warnings'][-1])
                        # read_land_cell() also salvages first 2 cycles cleanly
                        cell = read_land_cell(p_bad)
                        self.assertEqual(cell.cycles, [1, 2])
                        self.assertTrue(cell.info['tail_cycle_omitted'])
                        self.assertIn('部分提取', cell.warnings[-1])
                        with self.assertRaises(ExtractionError):
                            extract(p_bad, allow_tail_skip=False)

                    # Truncated 32B data record (c3) in final cycle is salvaged
                    p_trunc = self.write_cex('trunc_data.cex', good[:-12])
                    self.assertEqual(extract(p_trunc)['cycles'], expected)

                    # Empty final step (marker + step header, no points yet) is salvaged
                    p_empty = self.write_cex('empty_final.cex', good[:starts[2] + 64])
                    self.assertEqual(extract(p_empty)['cycles'], expected)

                    # Truncated control record at tail is NEVER salvaged
                    p_partial_ctrl = self.write_cex('partial_ctrl.cex', good + b'\xc1\xcc\xff\xff\x44\x00')
                    with self.assertRaises(ExtractionError):
                        extract(p_partial_ctrl)

        # Rejection cases: middle error, 0xb1 ref in tail, 0x15 plan in tail,
        # unknown ctrl in tail, single bad cycle, wrong native counter
        good, starts, ends = v5_three_cycle_stream(first=CHARGE, start_native=0)
        mid_bad = bytearray(good)
        struct.pack_into('<f', mid_bad, ends[2] + 28, float('nan'))
        with self.assertRaises(ExtractionError):
            extract(self.write_cex('mid_bad.cex', bytes(mid_bad)))

        tail_bad = bytearray(good)
        struct.pack_into('<f', tail_bad, ends[-1] + 28, float('nan'))
        rejected_variants = [
            bytes(tail_bad) + v5_ref(0xb1, 0.001, 0x8200),
            bytes(tail_bad) + v5_plan_block(flags=0),
            bytes(tail_bad) + v5_ctrl(0x99),
            v5_header() + bytes(tail_bad[starts[2]:]),  # single bad cycle
        ]
        bad_nat = bytearray(tail_bad)
        struct.pack_into('<H', bad_nat, starts[2] + 12, 9)  # wrong native cycle in 0x44
        rejected_variants.append(bytes(bad_nat))
        for idx, variant in enumerate(rejected_variants):
            with self.subTest(rejected_variant=idx), self.assertRaises(ExtractionError):
                extract(self.write_cex(f'rej_{idx}.cex', variant))

        # Short inputs return None from last_cycle_boundary
        self.assertIsNone(last_cycle_boundary(v5_header(), 'auto', 64))
        self.assertIsNone(last_cycle_boundary(v5_header() + bytes(16), 'auto', 64))

    def test_16b_float16_zero_start_and_cv_tail_recovery(self):
        # 3 cycles in 16B float16 starting at native=0 with 0x05 CV charge; corrupt Cycle 3 CV point
        blob = bytearray(float16_c005_header(CHARGE, mass_g=0.01))
        starts = []
        t = 0
        ts = 1775205000
        for cyc in range(3):
            starts.append(len(blob))
            blob += marker16('float16', CHARGE, cyc)
            if cyc == 0:
                blob += step16_with_range(0x70, 5, ts=ts)
                blob += pt16_float(t, 20000, 0, 0.0, 0.0)
                t += 1000; ts += 10
            blob += step16_with_range(0x76, 5, ts=ts)
            blob += pt16_float(t, 21000, 5000, 0.0, 0.0)
            blob += pt16_float(t + 10000, 24192, 5000, 0.0010, 0.0034)
            t += 10010; ts += 101
            blob += step16_with_range(0x05, 5, ts=ts)
            blob += pt16_float(t, 24192, 3000, 0.0010, 0.0034)
            cv_end_off = len(blob)
            blob += pt16_float(t + 5000, 24192, 1000, 0.0011, 0.0038)
            t += 5010; ts += 51
            blob += marker16('float16', DISCHARGE, cyc)
            blob += step16_with_range(0x75, 5, ts=ts)
            blob += pt16_float(t, 23000, -5000, 0.0, 0.0)
            blob += pt16_float(t + 10000, 12902, -5000, 0.0010, 0.0032)
            t += 10010; ts += 101
        good = bytes(blob)
        expected = extract(self.write_cex('f16_good.cex', good))['cycles'][:2]
        bad = bytearray(good)
        struct.pack_into('<f', bad, cv_end_off + 12, float('nan'))
        res = extract(self.write_cex('f16_bad.cex', bytes(bad)))
        self.assertEqual(res['cycles'], expected)
        self.assertTrue(res['audit']['tail_cycle_omitted'])
        self.assertEqual(res['audit']['omitted_tail']['start_offset'], starts[2])


if __name__ == '__main__':
    unittest.main()
