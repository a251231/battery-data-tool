"""NDAX extraction and point-level reading: NDC v2/type 1 (BTSDA R3) and BTS 8.x v17.

The v2 record layout and range factors were checked against NewareNDA 2026.6.11
(BSD-3-Clause); the v17 page/record layout is adapted from GalvaPlot (MIT License).
See THIRD_PARTY_NOTICES.md and 许可证/galvaplot-LICENSE.txt.
Unsupported layouts fail explicitly.
"""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import math
import re
import struct
import sys
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP, localcontext
from fractions import Fraction
from pathlib import Path
import xml.etree.ElementTree as ET

import numpy as np

from cell_model import CellData, assemble


HEADERS = ["循环号", "充电比容量(mAh/g)", "放电比容量(mAh/g)", "充放电效率(%)",
           "充电能量(Wh)", "放电能量(Wh)", "容量保持率(%)"]
PRECISION = [0, 2, 2, 2, 6, 6, 2]
EXTRACTOR_VERSION = "0.6.1"
CHARGE = {1, 3, 7, 9, 27}
DISCHARGE = {2, 8, 10, 19, 20, 26}
PASSIVE = {4, 5, 13, 21, 22}
STEP_MODE_NAMES = {
    1: "CC_Chg",
    2: "CC_DChg",
    3: "CV_Chg",
    4: "Rest",
    5: "Rest (Cycle)",
    7: "CCCV_Chg",
    8: "CP_DChg",
    9: "CP_Chg",
    10: "CR_DChg",
    13: "Pause",
    19: "CV_DChg",
    20: "CCCV_DChg",
    21: "Rest (Control)",
    22: "OCV",
    26: "CPCV_DChg",
    27: "CPCV_Chg",
}
# Small current ranges used by this validation profile. Extend only with evidence.
RANGE_FACTORS = {-1: 1e-5, -2: 1e-5, -5: 1e-5,
                 -10: 1e-4, -20: 1e-4, -25: 1e-4, -50: 1e-4,
                 -100: 1e-3, -500: 1e-3}

V17_PAGE = 4096
V17_PAGE_HDR = 132
V17_VERSION = 17
_RUN17_DTYPE = np.dtype([
    ("tstep_ms", "<u4"), ("_b4", "u1"), ("qc", "<f4"), ("qd", "<f4"), ("ec", "<f4"),
    ("ed", "<f4"), ("range_A", "<f4"), ("_b25", "u1"), ("_r26", "V3"), ("_d29", "<u4"),
    ("unix", "<u4"), ("step", "<u4"), ("idx", "<u4"), ("_s45", "<u2"), ("qnet", "<f4"),
    ("enet", "<f4"), ("_b55", "u1"), ("_tail", "V44"),
])
_STEP17_DTYPE = np.dtype([
    ("loop", "<u4"), ("sid", "<u4"), ("_r8", "V16"), ("type", "u1"), ("t0_ms", "<i8"),
    ("idx0", "<u4"), ("_tail", "V63"),
])
assert _RUN17_DTYPE.itemsize == 100 and _STEP17_DTYPE.itemsize == 100


class ExtractionError(ValueError):
    pass


def read_xml(blob: bytes) -> ET.Element:
    match = re.search(br'encoding=["\']([^"\']+)', blob[:200], re.I)
    candidates: list[str] = []
    if match:
        declared = match.group(1).decode("ascii", errors="ignore").strip()
        lower = declared.lower()
        if lower in ("gb2312", "gbk", "cp936"):
            candidates.append("gb18030")
        elif lower in ("utf-8", "utf8"):
            candidates.append("utf-8-sig")
        if declared and lower not in {c.lower() for c in candidates}:
            candidates.append(declared)
    for fallback in ("utf-8-sig", "gb18030"):
        if fallback.lower() not in {c.lower() for c in candidates}:
            candidates.append(fallback)
    text = None
    for encoding in candidates:
        try:
            text = blob.decode(encoding)
            break
        except (UnicodeDecodeError, LookupError):
            continue
    if text is None:
        raise ExtractionError("无法解码 XML 元数据文件。")
    # Decode in Python and strip the XML encoding declaration so expat handles GB2312/GBK cleanly.
    text = text.lstrip("\ufeff")
    text = re.sub(r"^\s*<\?xml[^>]*\?>", "", text)
    return ET.fromstring(text)


def metadata_from_archive(archive: zipfile.ZipFile, *, raw_members: dict[str, bytes] | None = None,
                          require_xml: bool = True) -> dict:
    trees: dict[str, ET.Element] = {}
    for name in archive.namelist():
        if name.lower().endswith(".xml") and name not in trees:
            data = archive.read(name)
            if raw_members is not None:
                raw_members[name] = data
            try:
                trees[name] = read_xml(data)
            except (ET.ParseError, ExtractionError):
                if require_xml:
                    raise
    test_tree = trees.get("TestInfo.xml")
    step_tree = trees.get("Step.xml")
    edit_tree = trees.get("EditStep.xml")
    if require_xml and (test_tree is None or step_tree is None):
        raise ExtractionError("缺少 TestInfo.xml 或 Step.xml。")
    test = test_tree.find("config/TestInfo") if test_tree is not None else None
    if test is None and test_tree is not None and not require_xml:
        test = test_tree.find(".//TestInfo")
    config = step_tree.find("config") if step_tree is not None else None
    head = step_tree.find("config/Head_Info") if step_tree is not None else None
    if head is None and step_tree is not None and not require_xml:
        head = step_tree.find(".//Head_Info")
    if require_xml and (test is None or config is None or head is None):
        raise ExtractionError("无法识别 XML 元数据结构。")
    edit_head = None
    if edit_tree is not None:
        edit_head = edit_tree.find("config/Head_Info")
        if edit_head is None:
            edit_head = edit_tree.find(".//Head_Info")
    metadata = {
        "test_info": dict(test.attrib) if test is not None else {},
        "step_config": dict(config.attrib) if config is not None else {},
        "head_info": {node.tag: dict(node.attrib) for node in head} if head is not None else {},
        "archive_entries": [{"name": i.filename, "size": i.file_size}
                            for i in archive.infolist()],
        "xml_fields": {name: [{"tag": n.tag, "attributes": dict(n.attrib),
                                 "text": (n.text or "").strip()}
                                for n in tree.iter()]
                       for name, tree in trees.items()},
    }
    if edit_head is not None:
        metadata["edit_head_info"] = {node.tag: dict(node.attrib) for node in edit_head}
    return metadata


def resolve_name(path: Path, metadata: dict, override: str | None = None) -> dict:
    info, head = metadata["test_info"], metadata["head_info"]
    candidates = {"TestInfo.xml/config/TestInfo/@Barcode": info.get("Barcode", ""),
                  "TestInfo.xml/config/TestInfo/@SN": info.get("SN", ""),
                  "Step.xml/config/Head_Info/PN/@Value": head.get("PN", {}).get("Value", ""),
                  "Step.xml/config/Head_Info/Remark/@Value": head.get("Remark", {}).get("Value", "")}
    if override:
        return {"value": override, "source": "explicit_user_name", "internal_candidates": candidates}
    barcode = info.get("Barcode", "").strip()
    if barcode:
        return {"value": barcode, "source": "TestInfo.xml/config/TestInfo/@Barcode",
                "internal_candidates": candidates}
    # Remove only a FULL suffix proven by this file's own instrument metadata.
    # Do not split at a fixed underscore/hyphen position in the sample name.
    try:
        timestamp = datetime.strptime(info["StartTime"], "%Y-%m-%d %H:%M:%S").strftime("%Y%m%d%H%M%S")
        suffix = "_" + "_".join([info["DevID"], info["UnitID"], info["ChlID"], timestamp])
    except (KeyError, ValueError):
        suffix = ""
    if suffix and path.stem.endswith(suffix) and len(path.stem) > len(suffix):
        return {"value": path.stem[:-len(suffix)], "source": "filename_with_metadata_verified_suffix",
                "removed_suffix": suffix, "internal_candidates": candidates,
                "note": "来自外部文件名；内部信息只用于核实设备、通道及时间后缀。"}
    return {"value": path.stem, "source": "full_filename_stem_unconfirmed",
            "internal_candidates": candidates,
            "note": "未能确定样品名，保留完整文件名。"}


def _start_time_from_metadata(metadata: dict) -> datetime | None:
    raw = metadata.get("test_info", {}).get("StartTime", "")
    if raw:
        try:
            return datetime.strptime(raw.strip(), "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    return None


def _unix_to_datetime(unix_s: int) -> datetime | None:
    if unix_s <= 0:
        return None
    try:
        return datetime.fromtimestamp(int(unix_s), timezone.utc).astimezone().replace(tzinfo=None)
    except (OSError, OverflowError, ValueError):
        try:
            return datetime.fromtimestamp(int(unix_s), timezone.utc).replace(tzinfo=None)
        except (OSError, OverflowError, ValueError):
            return None


def _format_unix_timestamp(unix_s: int) -> str | None:
    dt = _unix_to_datetime(unix_s)
    return dt.isoformat(sep=" ") if dt is not None else None


def _validate_cycle_mode(cycle_mode: str) -> str:
    if cycle_mode not in ("auto", "charge", "discharge"):
        raise ExtractionError(f"无效的循环统计模式：{cycle_mode}。")
    return cycle_mode


def _assign_step_cycles(directions: list[str | None], cycle_mode: str = "auto") -> tuple[list[int], str | None]:
    _validate_cycle_mode(cycle_mode)
    first_direction = None if cycle_mode == "auto" else cycle_mode
    last_direction = None
    cycle = 1
    cycles: list[int] = []
    for direction in directions:
        if direction:
            if first_direction is None:
                first_direction = direction
            if direction == first_direction and last_direction not in (None, first_direction):
                cycle += 1
            last_direction = direction
        cycles.append(cycle)
    return cycles, first_direction


def mass_from_metadata(metadata: dict, override_mg: float | None, *, ndc_version: int = 2) -> tuple[float, str]:
    if override_mg is not None:
        mass_mg, source = float(override_mg), "explicit_user_mass_mg"
    elif ndc_version == V17_VERSION:
        mass_mg, source = None, ""
        for xml_name, head in (("Step.xml", metadata.get("head_info", {})),
                               ("EditStep.xml", metadata.get("edit_head_info", {}))):
            scq = head.get("SCQ", {})
            if scq.get("Is_Select") == "1" and scq.get("Value"):
                try:
                    raw_value = float(scq["Value"])
                except ValueError as exc:
                    raise ExtractionError(f"{xml_name} 中的 SCQ 活性物质质量格式无效。") from exc
                mass_mg = raw_value / 1000.0
                source = f"{xml_name}/config/Head_Info/SCQ/@Value divided by 1000 (mg); NDC v17"
                break
        if mass_mg is None:
            raise ExtractionError("文件内缺少可用的 SCQ 活性物质质量。")
    else:
        # Validated here for the user's BTSDA 8.0 R3 Step File v16.
        # SCQ=896 -> 0.896 mg -> 0.000896 g reproduces all 3010 capacities.
        config, head = metadata["step_config"], metadata["head_info"]
        if config.get("version") != "16" or "BTSDA 8.0" not in config.get("client_version", ""):
            raise ExtractionError("该元数据版本的活性物质质量换算尚未验证，无法自动读取。")
        scq = head.get("SCQ", {})
        if scq.get("Is_Select") != "1" or not scq.get("Value"):
            raise ExtractionError("文件内缺少可用的 SCQ 活性物质质量。")
        try:
            mass_mg = float(scq["Value"]) / 1000
        except ValueError as exc:
            raise ExtractionError("Step.xml 中的 SCQ 活性物质质量格式无效。") from exc
        source = "Step.xml/config/Head_Info/SCQ/@Value divided by 1000 (mg); validated R3 profile"
    if not math.isfinite(mass_mg) or mass_mg <= 0:
        raise ExtractionError("活性物质质量必须为正数，单位 mg。")
    return mass_mg, source


def _optional_mass_mg(metadata: dict, ndc_version: int) -> float | None:
    try:
        mass_mg, _ = mass_from_metadata(metadata, None, ndc_version=ndc_version)
        return mass_mg
    except ExtractionError:
        return None


@dataclass(frozen=True)
class Record:
    index: int
    native_cycle: int
    step: int
    status: int
    time_ms: int
    totals: tuple[float, float, float, float]
    timestamp: str
    range_code: int
    offset: int
    raw_totals: tuple[int, int, int, int] | None = None
    voltage_V: float | None = None
    current_mA: float | None = None

    @property
    def direction(self) -> str | None:
        if self.status in CHARGE:
            return "charge"
        if self.status in DISCHARGE:
            return "discharge"
        return None


def read_records(blob: bytes, metadata: dict):
    if len(blob) < 1024 or blob[0] != 1 or blob[2] != 2:
        raise ExtractionError("当前验证版仅支持 NDC version 2 / filetype 1。")
    if len(blob) % 512:
        raise ExtractionError("NDC 数据页不完整，拒绝静默截断。")
    info = metadata["test_info"]
    try:
        expected_unit = int(info["UnitID"])
        expected_channel = int(info["ChlID"])
        expected_test_id = int(info["TestID"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ExtractionError("缺少有效的 TestInfo 通道标识（UnitID/ChlID/TestID）。") from exc
    previous_index = 0
    for page in range(512, len(blob), 512):
        page_type, count, mask = struct.unpack_from("<HHB", blob, page)
        if (page_type, count, mask) == (0, 0, 0):
            if any(blob[page:page + 512]):
                raise ExtractionError(f"未识别的非空数据页：{page}。")
            continue
        if page_type != 2 or not 1 <= count <= 5 or mask != (1 << count) - 1:
            raise ExtractionError(f"未识别的数据页结构：offset={page}, count={count}, mask={mask}。")
        for slot in range(count):
            offset = page + 5 + 94 * slot
            raw = blob[offset:offset + 94]
            unit, channel, test_id = raw[1], raw[2], struct.unpack_from("<I", raw, 4)[0]
            if (raw[0] != 0x55 or unit != expected_unit or channel != expected_channel
                    or test_id != expected_test_id):
                raise ExtractionError(f"记录归属与 TestInfo 不一致：offset={offset}。")
            index, native_cycle, step, status = struct.unpack_from("<IIBB", raw, 8)
            if index != previous_index + 1:
                raise ExtractionError(f"记录编号缺失、重复或起点不是 1：{previous_index} -> {index}。")
            if status not in CHARGE | DISCHARGE | PASSIVE:
                raise ExtractionError(f"尚未验证的工步类型 {status}，记录 {index}。")
            previous_index = index
            # Verified against NewareNDA NewareNDAx._bytes_to_list_ndc:
            # raw[23:31] u64 time_ms, raw[31:35] i32 voltage (V * 1e4),
            # raw[35:39] i32 current (mA / RANGE_FACTORS[range_code]).
            time_ms, raw_voltage, raw_current = struct.unpack_from("<Qii", raw, 23)
            range_code = struct.unpack_from("<i", raw, 82)[0]
            if range_code not in RANGE_FACTORS:
                raise ExtractionError(f"尚未验证的电流量程 {range_code}，记录 {index}。")
            multiplier = RANGE_FACTORS[range_code]
            voltage_V = raw_voltage / 10000.0
            current_mA = raw_current * multiplier
            raw_totals = struct.unpack_from("<qqqq", raw, 43)
            totals = tuple(n * multiplier / 3600 for n in raw_totals)
            if any(v < 0 for v in totals):
                raise ExtractionError(f"记录 {index} 的累计容量/能量为负，需检查格式。")
            try:
                stamp = datetime(*struct.unpack_from("<HBBBBB", raw, 75)).isoformat(sep=" ")
            except ValueError as exc:
                raise ExtractionError(f"记录 {index} 的时间戳无效：{exc}。") from exc
            yield Record(index, native_cycle, step, status, time_ms, totals, stamp, range_code, offset,
                         raw_totals, voltage_V, current_mA)


def _read_v17_ndc_records(blob: bytes, rec_len: int, ftype: int, name: str) -> np.ndarray:
    """Read fixed-length records from a Neware BTS 8.x v17 .ndc file (4096B pages, 132B page header)."""
    if len(blob) < V17_PAGE:
        raise ExtractionError(f"{name} 太短，文件可能不完整。")
    if len(blob) % V17_PAGE != 0:
        raise ExtractionError(f"{name} 数据页不完整，拒绝静默截断。")
    if blob[0] != ftype or blob[2] != V17_VERSION:
        raise ExtractionError(
            f"{name} 的版本是 v{blob[2]}（类型 {blob[0]}），与预期的 v{V17_VERSION}（类型 {ftype}）不一致。"
        )
    chunks = []
    cap = (V17_PAGE - V17_PAGE_HDR) // rec_len
    for page in range(1, len(blob) // V17_PAGE):
        offset = page * V17_PAGE
        count = struct.unpack_from("<H", blob, offset + 2)[0]
        if count == 0:
            continue
        if count > cap:
            raise ExtractionError(f"{name} 第 {page} 页记录数 {count} 超出页容量 {cap}，文件格式与预期不同。")
        chunks.append(np.frombuffer(blob, np.uint8, count=count * rec_len, offset=offset + V17_PAGE_HDR))
    if not chunks:
        return np.zeros((0, rec_len), np.uint8)
    return np.concatenate(chunks).reshape(-1, rec_len)


def _parse_v17_blobs(data_blob: bytes, run_blob: bytes, step_blob: bytes) -> dict:
    """Parse and validate v17 data.ndc + data_runInfo.ndc + data_step.ndc into aligned point arrays."""
    D = _read_v17_ndc_records(data_blob, 8, 1, "data.ndc").view("<f4").reshape(-1, 2)
    R = _read_v17_ndc_records(run_blob, 100, 18, "data_runInfo.ndc").view(_RUN17_DTYPE).ravel()
    S = _read_v17_ndc_records(step_blob, 100, 7, "data_step.ndc").view(_STEP17_DTYPE).ravel()

    n_data = len(D)
    if n_data == 0 or len(R) == 0 or len(S) == 0:
        raise ExtractionError("文件里没有数据点（测试可能还没开始记录）。")

    warnings: list[str] = []
    # BTS 8.0 frequently writes index 1 twice in data_runInfo.ndc; keep the last record per index.
    order = np.argsort(R["idx"], kind="stable")
    R = R[order]
    R = R[np.r_[R["idx"][1:] != R["idx"][:-1], True]]
    idx = R["idx"].astype(np.int64)
    ok = (idx >= 1) & (idx <= n_data)
    if not ok.all() or len(R) != n_data:
        warnings.append(f"数据点与运行信息条数不一致（{n_data} / {len(R)}），只保留两者都有的点。")
    R = R[ok]
    idx = idx[ok]
    if len(R) == 0:
        raise ExtractionError("文件里没有有效的数据点。")

    rows = idx - 1
    V = D[rows, 0].astype(np.float64)
    I_mA = D[rows, 1].astype(np.float64) * 1000.0
    if not (np.isfinite(V).all() and np.isfinite(I_mA).all()):
        raise ExtractionError("v17 数据点包含非有限的电压或电流值。")

    step = R["step"].astype(np.int64)
    bad = (step < 1) | (step > len(S))
    if bad.any():
        warnings.append(f"{int(bad.sum())} 个数据点的工步号超出工步表，已忽略。")
        keep = ~bad
        R, idx, V, I_mA, step = R[keep], idx[keep], V[keep], I_mA[keep], step[keep]
    if len(R) == 0:
        raise ExtractionError("文件里没有属于有效工步的数据点。")

    step_types = S["type"].astype(int)
    known_types = CHARGE | DISCHARGE | PASSIVE
    for k, stype in enumerate(step_types):
        if stype not in known_types:
            raise ExtractionError(f"尚未验证的工步类型 {stype}，工步 {k + 1}。")

    qc_mAh = R["qc"].astype(np.float64) * 1000.0
    qd_mAh = R["qd"].astype(np.float64) * 1000.0
    ec_mWh = R["ec"].astype(np.float64) * 1000.0
    ed_mWh = R["ed"].astype(np.float64) * 1000.0
    for arr in (qc_mAh, qd_mAh, ec_mWh, ed_mWh):
        if not np.isfinite(arr).all():
            raise ExtractionError("v17 运行信息包含非有限的容量或能量值。")
        if (arr < 0).any():
            bad_pos = int(np.flatnonzero(arr < 0)[0])
            raise ExtractionError(f"记录 {int(idx[bad_pos])} 的累计容量/能量为负，需检查格式。")

    t_ms = S["t0_ms"][step - 1] + R["tstep_ms"].astype(np.int64)
    if len(t_ms) > 1 and (np.diff(t_ms) < 0).any():
        warnings.append("时间不是单调递增，已按记录顺序处理。")

    bnd = np.flatnonzero(np.r_[True, step[1:] != step[:-1], True])
    return {
        "R": R,
        "S": S,
        "idx": idx,
        "V": V,
        "I_mA": I_mA,
        "step": step,
        "step_types": step_types,
        "qc_mAh": qc_mAh,
        "qd_mAh": qd_mAh,
        "ec_mWh": ec_mWh,
        "ed_mWh": ed_mWh,
        "t_ms": t_ms,
        "bnd": bnd,
        "warnings": warnings,
    }


def _aggregate_v17(parsed: dict, mass_mg: float, metadata: dict, cycle_mode: str = "auto") -> tuple[list[dict], dict]:
    _validate_cycle_mode(cycle_mode)
    R, S = parsed["R"], parsed["S"]
    idx, step, step_types = parsed["idx"], parsed["step"], parsed["step_types"]
    qc_mAh, qd_mAh, ec_mWh, ed_mWh = parsed["qc_mAh"], parsed["qd_mAh"], parsed["ec_mWh"], parsed["ed_mWh"]
    tstep_ms = R["tstep_ms"].astype(np.int64)
    bnd = parsed["bnd"]

    mass_g = Fraction(str(mass_mg)) / 1000
    rows: list[dict] = []
    exact_discharges: list[Fraction] = []
    cycle_totals = [Fraction(0)] * 4
    cycle_dirs: set[str] = set()
    endpoints: list[dict] = []
    main_discharge: Fraction | None = None
    cycle_q_3p2v: float | None = None
    cycle_has_voltage = False
    first_direction = None if cycle_mode == "auto" else cycle_mode
    last_direction = None
    step_count = 0
    V_all = parsed["V"]

    def finish_cycle():
        nonlocal cycle_totals, cycle_dirs, endpoints, main_discharge, cycle_q_3p2v, cycle_has_voltage
        if not cycle_dirs:
            return
        q_chg, q_dchg, e_chg, e_dchg = cycle_totals
        q_main = main_discharge if main_discharge is not None else Fraction(0)
        ratio_3p2v = None
        if cycle_has_voltage and q_dchg > 0:
            q_hit = float(q_dchg) if cycle_q_3p2v is None else cycle_q_3p2v
            ratio_3p2v = max(0.0, min(100.0, q_hit / float(q_dchg) * 100.0))
        exact_discharges.append(q_dchg)
        rows.append({
            "cycle": len(rows) + 1,
            "charge_specific_capacity_mAh_g": float(q_chg / mass_g),
            "discharge_specific_capacity_mAh_g": float(q_dchg / mass_g),
            "efficiency_percent": float(q_chg / q_dchg * 100) if q_dchg else None,
            "charge_energy_Wh": float(e_chg / 1000),
            "discharge_energy_Wh": float(e_dchg / 1000),
            "capacity_retention_percent": None,
            "main_discharge_specific_capacity_mAh_g": float(q_main / mass_g),
            "main_discharge_capacity_mAh": float(q_main),
            "main_discharge_efficiency_percent": float(q_chg / q_main * 100) if q_main else None,
            "discharge_3p2v_ratio_percent": ratio_3p2v,
            "charge_capacity_mAh": float(q_chg),
            "discharge_capacity_mAh": float(q_dchg),
            "has_both_directions": cycle_dirs == {"charge", "discharge"},
            "source_step_endpoints": endpoints,
        })
        cycle_totals, cycle_dirs, endpoints = [Fraction(0)] * 4, set(), []
        main_discharge, cycle_q_3p2v, cycle_has_voltage = None, None, False

    for a, b in zip(bnd[:-1], bnd[1:]):
        a_i, b_i = int(a), int(b)
        if b_i - a_i > 1:
            dt = np.diff(tstep_ms[a_i:b_i])
            if (dt < 0).any():
                bad_pos = a_i + 1 + int(np.flatnonzero(dt < 0)[0])
                raise ExtractionError(f"同一工步时间回退，需核实续测逻辑：记录 {int(idx[bad_pos])}。")
            for arr in (qc_mAh, qd_mAh, ec_mWh, ed_mWh):
                seg = arr[a_i:b_i]
                drop = np.flatnonzero(seg[1:] + 1e-12 < seg[:-1])
                if len(drop):
                    bad_pos = a_i + 1 + int(drop[0])
                    raise ExtractionError(f"同一工步累计量回退，需核实续测逻辑：记录 {int(idx[bad_pos])}。")

        s_row = int(step[a_i]) - 1
        status = int(step_types[s_row])
        direction = "charge" if status in CHARGE else ("discharge" if status in DISCHARGE else None)
        step_count += 1
        if direction:
            if first_direction is None:
                first_direction = direction
            if direction == first_direction and last_direction not in (None, first_direction):
                finish_cycle()
            last_direction = direction
            last = b_i - 1
            # Use numpy float32 shortest round-trip decimal string to avoid float32->float64 widening noise.
            precise = [
                Fraction(str(R["qc"][last])) * 1000,
                Fraction(str(R["qd"][last])) * 1000,
                Fraction(str(R["ec"][last])) * 1000,
                Fraction(str(R["ed"][last])) * 1000,
            ]
            if direction == "discharge":
                prior_dchg = float(cycle_totals[1])
                if main_discharge is None:
                    main_discharge = precise[1]
                cycle_has_voltage = True
                if cycle_q_3p2v is None:
                    v_seg = V_all[a_i:b_i]
                    q_seg = qd_mAh[a_i:b_i]
                    below = np.flatnonzero(v_seg < 3.2)
                    if len(below):
                        pos = int(below[0])
                        if pos > 0 and v_seg[pos - 1] > v_seg[pos]:
                            frac = float((v_seg[pos - 1] - 3.2) / (v_seg[pos - 1] - v_seg[pos]))
                            q_hit = float(q_seg[pos - 1] + frac * (q_seg[pos] - q_seg[pos - 1]))
                        else:
                            q_hit = float(q_seg[pos])
                        cycle_q_3p2v = prior_dchg + q_hit
            for k, val in enumerate(precise):
                cycle_totals[k] += val
            cycle_dirs.add(direction)
            endpoints.append({
                "record_index": int(idx[last]),
                "step_index": int(S["sid"][s_row]),
                "executed_step": s_row + 1,
                "status": status,
                "raw_cycle_counter": int(S["loop"][s_row]),
                "capacity_mAh_energy_mWh": [float(val) for val in precise],
            })

    finish_cycle()
    if not rows:
        raise ExtractionError("没有可用的充放电记录。")
    baseline = exact_discharges[0]
    for row, discharge in zip(rows, exact_discharges):
        row["capacity_retention_percent"] = float(discharge / baseline * 100) if baseline else None

    loops = S["loop"][step - 1]
    native_values = {int(v) for v in np.unique(loops)}
    ranges = sorted({float(str(v)) for v in np.unique(R["range_A"]) if math.isfinite(float(v))})
    fallback_stamp = metadata.get("test_info", {}).get("StartTime", "")
    first_ts = _format_unix_timestamp(int(R["unix"][0])) or fallback_stamp
    last_ts = _format_unix_timestamp(int(R["unix"][-1])) or fallback_stamp
    audit = {
        "ndc_version": V17_VERSION,
        "record_count": int(len(R)),
        "step_count": step_count,
        "cycle_count": len(rows),
        "cycle_first_direction": first_direction,
        "cycles_with_both_directions": sum(r["has_both_directions"] for r in rows),
        "raw_cycle_counter_unique_count": len(native_values),
        "raw_cycle_counter_min": min(native_values),
        "raw_cycle_counter_max": max(native_values),
        "record_range_codes": ranges,
        "first_timestamp": first_ts,
        "last_timestamp": last_ts,
        "last_step_completion": "未从本解析器判定；有双向记录不等同于工步已结束",
    }
    return rows, audit


def aggregate_records(records, mass_mg: float, cycle_mode: str = "auto") -> tuple[list[dict], dict]:
    _validate_cycle_mode(cycle_mode)
    rows, step_count, count = [], 0, 0
    cycle_totals = [Fraction(0)] * 4
    exact_discharges = []
    mass_g = Fraction(str(mass_mg)) / 1000
    cycle_dirs: set[str] = set()
    first_direction = None if cycle_mode == "auto" else cycle_mode
    last_direction, previous = None, None
    ranges: set[int] = set()
    native_values: set[int] = set()
    first_timestamp = None
    endpoints = []
    main_discharge: Fraction | None = None
    cycle_q_3p2v: float | None = None
    cycle_has_voltage = False
    step_q_3p2v: float | None = None
    step_has_voltage = False

    def finish_step(rec):
        nonlocal step_count, main_discharge, cycle_q_3p2v, cycle_has_voltage, step_q_3p2v, step_has_voltage
        step_count += 1
        if rec.direction:
            # Accumulate original integer counters as exact rational numbers.
            # Convert to float only for JSON storage, after all arithmetic.
            if rec.raw_totals is not None:
                factor = Fraction(str(RANGE_FACTORS[rec.range_code])) / 3600
                precise = [n * factor for n in rec.raw_totals]
            else:
                precise = [Fraction(str(n)) for n in rec.totals]
            if rec.direction == "discharge":
                prior_dchg = float(cycle_totals[1])
                if main_discharge is None:
                    main_discharge = precise[1]
                if step_has_voltage:
                    cycle_has_voltage = True
                    if cycle_q_3p2v is None and step_q_3p2v is not None:
                        cycle_q_3p2v = prior_dchg + step_q_3p2v
            for k, v in enumerate(precise):
                cycle_totals[k] += v
            cycle_dirs.add(rec.direction)
            endpoints.append({"record_index": rec.index, "byte_offset": rec.offset,
                              "step_index": rec.step, "status": rec.status,
                              "raw_cycle_counter": rec.native_cycle,
                              "capacity_mAh_energy_mWh": list(rec.totals)})
        step_q_3p2v, step_has_voltage = None, False

    def finish_cycle():
        nonlocal cycle_totals, cycle_dirs, endpoints, main_discharge, cycle_q_3p2v, cycle_has_voltage
        if not cycle_dirs:
            return
        q_chg, q_dchg, e_chg, e_dchg = cycle_totals
        q_main = main_discharge if main_discharge is not None else Fraction(0)
        ratio_3p2v = None
        if cycle_has_voltage and q_dchg > 0:
            q_hit = float(q_dchg) if cycle_q_3p2v is None else cycle_q_3p2v
            ratio_3p2v = max(0.0, min(100.0, q_hit / float(q_dchg) * 100.0))
        exact_discharges.append(q_dchg)
        rows.append({"cycle": len(rows) + 1,
                     "charge_specific_capacity_mAh_g": float(q_chg / mass_g),
                     "discharge_specific_capacity_mAh_g": float(q_dchg / mass_g),
                     "efficiency_percent": float(q_chg / q_dchg * 100) if q_dchg else None,
                     "charge_energy_Wh": float(e_chg / 1000),
                     "discharge_energy_Wh": float(e_dchg / 1000),
                     "capacity_retention_percent": None,
                     "main_discharge_specific_capacity_mAh_g": float(q_main / mass_g),
                     "main_discharge_capacity_mAh": float(q_main),
                     "main_discharge_efficiency_percent": float(q_chg / q_main * 100) if q_main else None,
                     "discharge_3p2v_ratio_percent": ratio_3p2v,
                     "charge_capacity_mAh": float(q_chg), "discharge_capacity_mAh": float(q_dchg),
                     "has_both_directions": cycle_dirs == {"charge", "discharge"},
                     "source_step_endpoints": endpoints})
        cycle_totals, cycle_dirs, endpoints = [Fraction(0)] * 4, set(), []
        main_discharge, cycle_q_3p2v, cycle_has_voltage = None, None, False

    for rec in records:
        count += 1
        ranges.add(rec.range_code)
        native_values.add(rec.native_cycle)
        if first_timestamp is None:
            first_timestamp = rec.timestamp
        new_step = previous is not None and (rec.step != previous.step or rec.status != previous.status)
        if previous is not None:
            if new_step:
                finish_step(previous)
            else:
                if rec.time_ms < previous.time_ms:
                    raise ExtractionError(f"同一工步时间回退，需核实续测逻辑：记录 {rec.index}。")
                if any(a + 1e-12 < b for a, b in zip(rec.totals, previous.totals)):
                    raise ExtractionError(f"同一工步累计量回退，需核实续测逻辑：记录 {rec.index}。")
        direction = rec.direction
        if direction:
            if first_direction is None:
                first_direction = direction
            if direction == first_direction and last_direction not in (None, first_direction):
                finish_cycle()
            last_direction = direction
            if direction == "discharge" and rec.voltage_V is not None:
                step_has_voltage = True
                if step_q_3p2v is None and rec.voltage_V < 3.2:
                    if (previous is not None and not new_step and previous.voltage_V is not None
                            and previous.voltage_V > rec.voltage_V):
                        frac = (previous.voltage_V - 3.2) / (previous.voltage_V - rec.voltage_V)
                        step_q_3p2v = previous.totals[1] + frac * (rec.totals[1] - previous.totals[1])
                    else:
                        step_q_3p2v = rec.totals[1]
        previous = rec
    if previous is None:
        raise ExtractionError("没有可用的充放电记录。")
    finish_step(previous)
    finish_cycle()
    if not rows:
        raise ExtractionError("没有可用的充放电记录。")
    baseline = exact_discharges[0]
    for row, discharge in zip(rows, exact_discharges):
        row["capacity_retention_percent"] = float(discharge / baseline * 100) if baseline else None
    return rows, {"record_count": count, "step_count": step_count,
                  "cycle_count": len(rows), "cycle_first_direction": first_direction,
                  "cycles_with_both_directions": sum(r["has_both_directions"] for r in rows),
                  "raw_cycle_counter_unique_count": len(native_values),
                  "raw_cycle_counter_min": min(native_values), "raw_cycle_counter_max": max(native_values),
                  "record_range_codes": sorted(ranges),
                  "first_timestamp": first_timestamp, "last_timestamp": previous.timestamp,
                  "last_step_completion": "未从本解析器判定；有双向记录不等同于工步已结束"}


VALUE_KEYS = ["cycle", "charge_specific_capacity_mAh_g", "discharge_specific_capacity_mAh_g",
              "efficiency_percent", "charge_energy_Wh", "discharge_energy_Wh", "capacity_retention_percent"]


def format_value(value, digits: int) -> str:
    """Use decimal half-up, not Python's default ties-to-even formatting."""
    if value is None:
        return ""
    with localcontext() as context:
        context.prec = 40
        rounded = Decimal(str(value)).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP)
    return f"{rounded:.{digits}f}"


def display_row(row: dict) -> list[str]:
    return [format_value(row[key], digits)
            for key, digits in zip(VALUE_KEYS, PRECISION)]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_reference(rows: list[dict], reference: Path) -> dict:
    parsed = list(csv.reader(io.StringIO(reference.read_text(encoding="utf-8-sig")), delimiter="\t"))
    parsed = [r[:7] for r in parsed if any(x.strip() for x in r)]
    if not parsed or parsed[0] != HEADERS:
        raise ExtractionError("对照表列名/列顺序与本次验证要求不一致。")
    expected = parsed[1:]
    got = {str(row["cycle"]): display_row(row) for row in rows}
    if any(len(r) != 7 for r in expected) or len({r[0] for r in expected}) != len(expected):
        raise ExtractionError("对照表有缺列或重复循环号。")
    by_column = {name: {"matched": 0, "mismatched": 0, "max_abs_unrounded_difference": 0.0}
                 for name in HEADERS[1:]}
    differences = []
    for r in expected:
        cycle = r[0]
        if cycle not in got:
            differences.append({"cycle": cycle, "reason": "missing_extracted_cycle"})
            continue
        actual = got[cycle]
        raw = rows[int(cycle) - 1]
        for i in range(1, 7):
            match = actual[i] == r[i]
            stats = by_column[HEADERS[i]]
            stats["matched" if match else "mismatched"] += 1
            if raw[VALUE_KEYS[i]] is not None:
                stats["max_abs_unrounded_difference"] = max(stats["max_abs_unrounded_difference"],
                    abs(raw[VALUE_KEYS[i]] - float(r[i])))
            if not match:
                differences.append({"cycle": int(cycle), "column": HEADERS[i],
                                    "expected": r[i], "actual": actual[i]})
    expected_ids = {r[0] for r in expected}
    extra = sorted(set(got) - expected_ids, key=int)
    return {"reference_path": str(reference.resolve()),
            "reference_sha256": sha256_file(reference),
            "reference_cycles": len(expected), "extracted_cycles": len(rows),
            "expected_value_count": len(expected) * 6,
            "matched_value_count": sum(v["matched"] for v in by_column.values()),
            "all_match_at_reference_precision": not differences and not extra and len(expected) == len(rows),
            "precision_by_column": dict(zip(HEADERS[1:], PRECISION[1:])),
            "by_column": by_column, "differences": differences, "extra_extracted_cycles": extra,
            "note": "仅比较对照表显示精度；原始未舍入数值另存，不声称与未提供的小数位一致。"}


def _open_ndax(path: Path) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(path)
    except zipfile.BadZipFile as exc:
        raise ExtractionError("这不是有效的新威 .ndax 文件（不是 zip 压缩包）。") from exc


def _detect_ndc_version(data_blob: bytes) -> int:
    if len(data_blob) < 3:
        raise ExtractionError("data.ndc 太短，文件可能不完整。")
    ftype, version = data_blob[0], data_blob[2]
    if ftype == 1 and version == 2:
        return 2
    if ftype == 1 and version == V17_VERSION:
        return V17_VERSION
    raise ExtractionError(
        f"当前仅支持新威 NDC v2（类型 1）与 BTS 8.x v{V17_VERSION}（类型 1），不支持版本 v{version}（类型 {ftype}）。"
    )


def extract(path: Path | str, *, name: str | None = None, mass_mg: float | None = None,
            cycle_mode: str = "auto") -> dict:
    _validate_cycle_mode(cycle_mode)
    path = Path(path)
    with _open_ndax(path) as archive:
        cached: dict[str, bytes] = {}
        names = archive.namelist()
        if "data.ndc" not in names:
            raise ExtractionError("缺少 data.ndc。")
        data_blob = archive.read("data.ndc")
        cached["data.ndc"] = data_blob
        ndc_version = _detect_ndc_version(data_blob)

        metadata = metadata_from_archive(archive, raw_members=cached, require_xml=(ndc_version == 2))
        resolved = resolve_name(path, metadata, name)
        mass, mass_source = mass_from_metadata(metadata, mass_mg, ndc_version=ndc_version)

        warnings: list[str] = []
        if ndc_version == 2:
            rows, audit = aggregate_records(read_records(data_blob, metadata), mass, cycle_mode)
            audit["ndc_version"] = 2
        else:
            missing = [m for m in ("data_runInfo.ndc", "data_step.ndc") if m not in names]
            if missing:
                raise ExtractionError("v17 .ndax 缺少 " + "、".join(missing) + "。")
            run_blob = archive.read("data_runInfo.ndc")
            step_blob = archive.read("data_step.ndc")
            cached["data_runInfo.ndc"] = run_blob
            cached["data_step.ndc"] = step_blob
            parsed = _parse_v17_blobs(data_blob, run_blob, step_blob)
            rows, audit = _aggregate_v17(parsed, mass, metadata, cycle_mode)
            warnings = parsed["warnings"]

        # Search the inferred/user-provided sample name in every decompressed member.
        # A miss rules out these plaintext encodings, not arbitrary unknown encodings.
        needles = {encoding: resolved["value"].encode(encoding)
                   for encoding in ("utf-8", "utf-16le", "utf-16be", "utf-32le", "utf-32be")}
        search = {}
        for entry in names:
            if entry in search:
                continue
            content = cached.pop(entry) if entry in cached else archive.read(entry)
            search[entry] = {encoding: content.find(needle) for encoding, needle in needles.items()}
    result = {
        "schema_version": 2, "extractor_version": EXTRACTOR_VERSION,
        "display_rounding": "decimal ROUND_HALF_UP",
        "source_file": str(path.resolve()),
        "source_sha256": sha256_file(path),
        "sample_name": resolved, "sample_name_plaintext_search_offsets": search,
        "mass_mg": mass, "mass_source": mass_source, "audit": audit,
        "formula": {"specific_capacity": "capacity_mAh / (mass_mg / 1000)",
                    "efficiency": "charge_capacity_mAh / discharge_capacity_mAh * 100",
                    "retention": "discharge_capacity_mAh / first_cycle_discharge_capacity_mAh * 100",
                    "energy": "step_end_energy_mWh / 1000",
                    "aggregation": "sum final recorded cumulative totals of each executed step"},
        "metadata": metadata, "cycles": rows,
    }
    if warnings:
        result["warnings"] = warnings
    return result


def read_neware_cell(path: Path | str, *, cycle_mode: str = "auto") -> CellData:
    """Read a Neware .ndax file (NDC v2/type 1 or BTS 8.x v17) into point-level CellData."""
    _validate_cycle_mode(cycle_mode)
    path = Path(path)
    with _open_ndax(path) as archive:
        names = archive.namelist()
        if "data.ndc" not in names:
            raise ExtractionError("缺少 data.ndc。")
        data_blob = archive.read("data.ndc")
        ndc_version = _detect_ndc_version(data_blob)
        metadata = metadata_from_archive(archive, require_xml=False)
        resolved = resolve_name(path, metadata)
        mass_mg = _optional_mass_mg(metadata, ndc_version)

        if ndc_version == V17_VERSION:
            missing = [m for m in ("data_runInfo.ndc", "data_step.ndc") if m not in names]
            if missing:
                raise ExtractionError("v17 .ndax 缺少 " + "、".join(missing) + "。")
            parsed = _parse_v17_blobs(data_blob, archive.read("data_runInfo.ndc"), archive.read("data_step.ndc"))
            R, S = parsed["R"], parsed["S"]
            step, step_types, bnd = parsed["step"], parsed["step_types"], parsed["bnd"]
            n_pts = len(R)
            run_id = np.empty(n_pts, dtype=np.int64)
            Q = np.zeros(n_pts, dtype=np.float64)
            E = np.zeros(n_pts, dtype=np.float64)
            seg_directions: list[str | None] = []
            mode_of_run: dict[int, str] = {}
            for seg_idx, (a, b) in enumerate(zip(bnd[:-1], bnd[1:])):
                a_i, b_i = int(a), int(b)
                s_row = int(step[a_i]) - 1
                status = int(step_types[s_row])
                run_id[a_i:b_i] = seg_idx
                mode_of_run[seg_idx] = STEP_MODE_NAMES[status]
                if status in CHARGE:
                    seg_directions.append("charge")
                    Q[a_i:b_i] = parsed["qc_mAh"][a_i:b_i]
                    E[a_i:b_i] = parsed["ec_mWh"][a_i:b_i]
                elif status in DISCHARGE:
                    seg_directions.append("discharge")
                    Q[a_i:b_i] = parsed["qd_mAh"][a_i:b_i]
                    E[a_i:b_i] = parsed["ed_mWh"][a_i:b_i]
                else:
                    seg_directions.append(None)
            seg_cycles, _ = _assign_step_cycles(seg_directions, cycle_mode=cycle_mode)
            cycle_of_run = {k: seg_cycles[k] for k in range(len(seg_cycles))}
            t_ms = parsed["t_ms"]
            t_s = (t_ms - t_ms[0]).astype(np.float64) / 1000.0
            start_time = _start_time_from_metadata(metadata) or _unix_to_datetime(int(R["unix"][0]))
            return assemble(
                str(path),
                "Neware .ndax (v17)",
                t=t_s,
                V=parsed["V"],
                I=parsed["I_mA"],
                Q=Q,
                E=E,
                run_id=run_id,
                cycle_of_run=cycle_of_run,
                mode_of_run=mode_of_run,
                start_time=start_time,
                warnings=parsed["warnings"],
                info={
                    "format": "neware_ndax",
                    "ndc_version": V17_VERSION,
                    "sample_name": resolved["value"],
                    "mass_mg": mass_mg,
                    "n_steps": int(len(S)),
                },
            )

        records = list(read_records(data_blob, metadata))
        if not records:
            raise ExtractionError("文件里没有数据点（测试可能还没开始记录）。")
        n_pts = len(records)
        t_s = np.empty(n_pts, dtype=np.float64)
        V = np.empty(n_pts, dtype=np.float64)
        I_mA = np.empty(n_pts, dtype=np.float64)
        Q = np.zeros(n_pts, dtype=np.float64)
        E = np.zeros(n_pts, dtype=np.float64)
        run_id = np.empty(n_pts, dtype=np.int64)
        dts = [datetime.fromisoformat(rec.timestamp) for rec in records]
        first_dt = dts[0]

        step_bounds = [0]
        for i in range(1, n_pts):
            prev, cur = records[i - 1], records[i]
            if cur.step != prev.step or cur.status != prev.status:
                step_bounds.append(i)
            else:
                if cur.time_ms < prev.time_ms:
                    raise ExtractionError(f"同一工步时间回退，需核实续测逻辑：记录 {cur.index}。")
                if any(a + 1e-12 < b for a, b in zip(cur.totals, prev.totals)):
                    raise ExtractionError(f"同一工步累计量回退，需核实续测逻辑：记录 {cur.index}。")
        step_bounds.append(n_pts)

        seg_directions = []
        mode_of_run = {}
        for seg_idx, (a, b) in enumerate(zip(step_bounds[:-1], step_bounds[1:])):
            first_rec = records[a]
            status = first_rec.status
            mode_of_run[seg_idx] = STEP_MODE_NAMES[status]
            direction = first_rec.direction
            seg_directions.append(direction)
            if seg_idx == 0:
                t_first = 0.0
            else:
                wall_t = (dts[a] - first_dt).total_seconds()
                cont_t = t_s[a - 1] + first_rec.time_ms / 1000.0
                t_first = max(cont_t, wall_t)
            ms0 = first_rec.time_ms
            for i in range(a, b):
                rec = records[i]
                run_id[i] = seg_idx
                t_s[i] = t_first + (rec.time_ms - ms0) / 1000.0
                V[i] = rec.voltage_V if rec.voltage_V is not None else 0.0
                I_mA[i] = rec.current_mA if rec.current_mA is not None else 0.0
                if direction == "charge":
                    Q[i] = rec.totals[0]
                    E[i] = rec.totals[2]
                elif direction == "discharge":
                    Q[i] = rec.totals[1]
                    E[i] = rec.totals[3]

        seg_cycles, _ = _assign_step_cycles(seg_directions, cycle_mode=cycle_mode)
        cycle_of_run = {k: seg_cycles[k] for k in range(len(seg_cycles))}
        start_time = _start_time_from_metadata(metadata) or first_dt
        return assemble(
            str(path),
            "Neware .ndax (v2)",
            t=t_s,
            V=V,
            I=I_mA,
            Q=Q,
            E=E,
            run_id=run_id,
            cycle_of_run=cycle_of_run,
            mode_of_run=mode_of_run,
            start_time=start_time,
            info={
                "format": "neware_ndax",
                "ndc_version": 2,
                "sample_name": resolved["value"],
                "mass_mg": mass_mg,
                "n_steps": len(seg_cycles),
            },
        )


def safe_filename(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).rstrip(" .")[:150]
    if not name:
        return "unnamed"
    if re.fullmatch(r"(?i)(CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\..*)?", name):
        name = "_" + name
    return name


def main() -> int:
    parser = argparse.ArgumentParser(description="新威 NDAX 循环指标提取与逐值核验（验证版，无 Excel 输出）")
    parser.add_argument("file", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--reference", type=Path)
    parser.add_argument("--name")
    parser.add_argument("--mass-mg", type=float)
    parser.add_argument("--cycle-mode", choices=["auto", "charge", "discharge"], default="auto")
    args = parser.parse_args()
    result = extract(args.file, name=args.name, mass_mg=args.mass_mg, cycle_mode=args.cycle_mode)
    if args.reference:
        result["verification"] = verify_reference(result["cycles"], args.reference)
    args.out.mkdir(parents=True, exist_ok=True)
    stem = safe_filename(result["sample_name"]["value"])
    output = args.out / f"{stem}.extracted.json"
    # Preserve previous runs and avoid overwriting a different test with the same name.
    if output.exists():
        raise ExtractionError(f"结果已存在：{output}。请使用新的 --out 目录。")
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    summary = {"output": str(output.resolve()), "sample_name": result["sample_name"],
               "mass_mg": result["mass_mg"], "audit": result["audit"],
               "verification": result.get("verification")}
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if not args.reference or result["verification"]["all_match_at_reference_precision"] else 2


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        raise SystemExit(main())
    except (ExtractionError, OSError, zipfile.BadZipFile, ET.ParseError, ValueError, KeyError) as exc:
        print(f"提取失败：{exc}", file=sys.stderr)
        raise SystemExit(1)
