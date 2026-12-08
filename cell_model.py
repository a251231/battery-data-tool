"""Common in-memory point-level model for battery test files.

Adapted from GalvaPlot (MIT License; see THIRD_PARTY_NOTICES.md and
许可证/galvaplot-LICENSE.txt).

Conventions
-----------
* time ``t`` in seconds from the first data point (float64)
* voltage ``V`` in volts (float32)
* current ``I`` in mA, positive = charge, negative = discharge (float32)
* ``Q`` / ``E``: capacity (mAh) and energy (mWh) accumulated *within each
  Step*, starting from 0 at the beginning of that Step (float32). For
  continued sub-steps (such as LAND CV charge 0x05 continuing CC charge
  0x76/0x03 or split discharge under the same cycle marker), readers pass
  per-step incremental Q/E so cycle totals never double-count and voltage
  profiles concatenate smoothly.
* cycle numbers are 1-based positive integers.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import math
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np

CHARGE, DISCHARGE, REST = "charge", "discharge", "rest"

_MODE_KIND = {
    "cc_chg": CHARGE, "cv_chg": CHARGE, "cccv_chg": CHARGE, "cp_chg": CHARGE, "cr_chg": CHARGE,
    "cc_dchg": DISCHARGE, "cv_dchg": DISCHARGE, "cccv_dchg": DISCHARGE, "cp_dchg": DISCHARGE,
    "cr_dchg": DISCHARGE, "rest": REST,
}
_ZH_REST = ("静置", "搁置", "休眠")


@dataclass
class Step:
    number: int          # 1-based logical step index within the file
    cycle: int           # 1-based cycle number
    kind: str            # CHARGE / DISCHARGE / REST
    mode: str            # raw mode label (for display only)
    start: int           # first point index (inclusive)
    stop: int            # last point index (exclusive)
    t_start: float
    t_end: float
    V_start: float
    V_end: float
    I_mean_mA: float
    capacity_mAh: float
    energy_mWh: float

    @property
    def duration_s(self) -> float:
        return self.t_end - self.t_start

    @property
    def n_points(self) -> int:
        return self.stop - self.start


@dataclass
class CellData:
    path: str
    source: str                      # e.g. "LAND .cex (v5)", "Neware .ndax (v17)"
    t: np.ndarray
    V: np.ndarray
    I: np.ndarray
    Q: np.ndarray
    E: np.ndarray
    steps: list[Step]
    start_time: _dt.datetime | None = None
    warnings: list[str] = field(default_factory=list)
    info: dict = field(default_factory=dict)

    @property
    def n_points(self) -> int:
        return int(len(self.t))

    @property
    def cycles(self) -> list[int]:
        return sorted({s.cycle for s in self.steps if s.kind != REST})

    @property
    def duration_h(self) -> float:
        return float(self.t[-1] - self.t[0]) / 3600 if self.n_points else 0.0

    @property
    def mass_mg(self) -> float | None:
        mass = self.info.get("mass_mg")
        if mass is None:
            mass_g = self.info.get("mass_g")
            if mass_g and mass_g > 0:
                mass = float(mass_g) * 1000.0
        return float(mass) if mass and mass > 0 else None


def kind_from_mode(mode: str | None) -> str | None:
    """Direction implied by a mode label, or None if the label is not conclusive."""
    if not mode:
        return None
    m = str(mode).strip()
    k = _MODE_KIND.get(m.lower().replace(" ", "_").replace("-", "_"))
    if k:
        return k
    if any(z in m for z in _ZH_REST):
        return REST
    if "放电" in m:
        return DISCHARGE
    if "充电" in m:
        return CHARGE
    ml = m.lower()
    if "rest" in ml or "pause" in ml or ml == "ocv":
        return REST
    if "dchg" in ml or "discharge" in ml:
        return DISCHARGE
    if "chg" in ml or "charge" in ml:
        return CHARGE
    return None


def kind_from_current(I_mA: np.ndarray, scale_mA: float) -> str:
    """Direction from the median current of a step (positive = charge)."""
    if len(I_mA) == 0:
        return REST
    med = float(np.median(I_mA))
    thr = max(1e-6, 1e-3 * scale_mA)
    if abs(med) <= thr:
        return REST
    return CHARGE if med > 0 else DISCHARGE


def _integrate(y: np.ndarray, t: np.ndarray) -> np.ndarray:
    """Cumulative trapezoid integral of y dt / 3600 (mA -> mAh, mW -> mWh), starting at 0."""
    if len(y) < 2:
        return np.zeros(len(y), dtype=np.float64)
    inc = 0.5 * (y[1:] + y[:-1]) * np.diff(t) / 3600.0
    return np.r_[0.0, np.cumsum(inc)]


def assemble(path, source, t, V, I, Q, E, run_id, cycle_of_run, mode_of_run,
             start_time=None, warnings=None, info=None) -> CellData:
    """Build a CellData from per-point arrays.

    run_id        per-point integer id of the step the point belongs to; a new
                  Step starts wherever run_id changes.
    cycle_of_run  mapping run_id -> 1-based cycle number
    mode_of_run   mapping run_id -> raw mode label (may be None)
    Q, E          per-step accumulated capacity / energy starting at 0 per step,
                  or None to integrate them from the current.
    """
    warnings = list(warnings or [])
    t = np.asarray(t, dtype=np.float64)
    V = np.asarray(V, dtype=np.float64)
    I = np.asarray(I, dtype=np.float64)
    run_id = np.asarray(run_id)
    n = len(t)
    if n == 0:
        raise ValueError("文件里没有数据点。")
    Qout = np.zeros(n, dtype=np.float64) if Q is None else np.abs(np.asarray(Q, dtype=np.float64)).copy()
    Eout = np.zeros(n, dtype=np.float64) if E is None else np.asarray(E, dtype=np.float64).copy()
    bnd = np.flatnonzero(np.r_[True, run_id[1:] != run_id[:-1], True])
    scale = float(np.nanmax(np.abs(I))) if n else 0.0
    steps: list[Step] = []
    for k, (a, b) in enumerate(zip(bnd[:-1], bnd[1:])):
        rid = int(run_id[a])
        mode = mode_of_run.get(rid) if hasattr(mode_of_run, "get") else None
        kind = kind_from_mode(mode)
        kind_I = kind_from_current(I[a:b], scale)
        if kind is None:
            kind = kind_I
        elif kind != kind_I and kind_I != REST and kind != REST:
            warnings.append(f"工步 {k + 1}（{mode}）的电流方向与工步类型不一致，按工步类型处理。")
        if Q is None or not np.isfinite(Qout[a:b]).all():
            Qout[a:b] = np.abs(_integrate(np.abs(I[a:b]), t[a:b]))
        if E is None or not np.isfinite(Eout[a:b]).all():
            Eout[a:b] = _integrate(np.abs(V[a:b] * I[a:b]), t[a:b])
        if kind == REST:
            cap, en = 0.0, 0.0
        else:
            cap, en = float(Qout[b - 1]), float(Eout[b - 1])
        steps.append(Step(
            number=k + 1,
            cycle=int(cycle_of_run.get(rid, 1)),
            kind=kind,
            mode=str(mode) if mode else kind,
            start=int(a),
            stop=int(b),
            t_start=float(t[a]),
            t_end=float(t[b - 1]),
            V_start=float(V[a]),
            V_end=float(V[b - 1]),
            I_mean_mA=float(np.mean(I[a:b], dtype=np.float64)),
            capacity_mAh=cap,
            energy_mWh=en,
        ))
    t0 = t[0]
    f32 = np.float32
    return CellData(
        path=str(path),
        source=source,
        t=t - t0,
        V=V.astype(f32, copy=False),
        I=I.astype(f32, copy=False),
        Q=Qout.astype(f32, copy=False),
        E=Eout.astype(f32, copy=False),
        steps=steps,
        start_time=start_time,
        warnings=warnings,
        info=dict(info or {}),
    )


def _finite_round(value: float | None, ndigits: int) -> float | None:
    if value is None:
        return None
    num = float(value)
    if not math.isfinite(num):
        return None
    rounded = round(num, ndigits)
    return 0.0 if rounded == 0.0 else rounded


def _format_num(value: float, ndigits: int) -> str:
    num = float(value)
    if not math.isfinite(num):
        return "0"
    rounded = round(num, ndigits)
    if rounded == 0.0:
        return "0"
    text = f"{rounded:.{ndigits}f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def _pack_array(arr: np.ndarray, ndigits: int) -> str:
    return ",".join(_format_num(v, ndigits) for v in np.asarray(arr, dtype=np.float64))


def _unpack_array(raw, dtype) -> np.ndarray:
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return np.array([], dtype=dtype)
        return np.fromstring(text, sep=",", dtype=dtype)
    return np.asarray(raw, dtype=dtype)


def _decimate_step_indices(t: np.ndarray, V: np.ndarray, Q: np.ndarray, budget: int) -> np.ndarray:
    n = len(t)
    budget = max(int(budget), 2)
    if n <= budget:
        return np.arange(n, dtype=np.intp)
    x = Q if float(np.ptp(Q)) > 1e-12 else t
    fx, fv = np.isfinite(x), np.isfinite(V)
    sx = float(np.ptp(x[fx])) if fx.any() else 1.0
    sv = float(np.ptp(V[fv])) if fv.any() else 1.0
    sx = sx or 1.0
    sv = sv or 1.0
    d = np.hypot(np.diff(x) / sx * 1.5, np.diff(V) / sv)
    d = np.nan_to_num(d, nan=0.0, posinf=0.0, neginf=0.0)
    s = np.r_[0.0, np.cumsum(d)]
    if s[-1] <= 0.0:
        idx = np.linspace(0, n - 1, budget).astype(np.intp)
    else:
        idx = np.searchsorted(s, np.linspace(0.0, s[-1], budget))
        idx = np.clip(idx, 0, n - 1)
    extra = [0, n - 1]
    if fv.any():
        extra.extend((int(np.nanargmin(V)), int(np.nanargmax(V))))
        below = np.flatnonzero(V < 3.2)
        if len(below):
            cross = int(below[0])
            extra.append(cross)
            if cross > 0:
                extra.append(cross - 1)
    return np.unique(np.r_[idx, extra])


def cell_to_json_dict(cell: CellData, *, max_points: int = 3000) -> dict:
    """Serialize a CellData into a compact JSON-friendly plot_profile dict."""
    non_empty = [s for s in cell.steps if s.stop > s.start]
    total_pts = sum(s.n_points for s in non_empty)
    max_points = max(int(max_points), 64)

    budgets: list[int] = []
    if total_pts <= max_points:
        budgets = [s.n_points for s in non_empty]
    else:
        rest_cap = max(2, min(12, max_points // max(len(non_empty) * 4, 1)))
        rest_budgets = [min(s.n_points, rest_cap) if s.kind == REST else 0 for s in non_empty]
        active_indices = [i for i, s in enumerate(non_empty) if s.kind != REST]
        active_total = sum(non_empty[i].n_points for i in active_indices)
        rem = max(max_points - sum(rest_budgets), len(active_indices) * 2)
        min_active = min(8, max(2, rem // max(len(active_indices), 1)))
        budgets = list(rest_budgets)
        for i in active_indices:
            n = non_empty[i].n_points
            share = int(round(rem * (n / active_total))) if active_total > 0 else min_active
            budgets[i] = min(n, max(min_active, share))

    serialized_steps: list[dict] = []
    stored_points = 0
    for step, budget in zip(non_empty, budgets):
        a, b = step.start, step.stop
        t_seg = np.asarray(cell.t[a:b], dtype=np.float64)
        v_seg = np.asarray(cell.V[a:b], dtype=np.float64)
        i_seg = np.asarray(cell.I[a:b], dtype=np.float64)
        q_seg = np.asarray(cell.Q[a:b], dtype=np.float64)
        e_seg = np.asarray(cell.E[a:b], dtype=np.float64)
        idx = _decimate_step_indices(t_seg, v_seg, q_seg, budget)
        stored_points += len(idx)
        serialized_steps.append({
            "number": int(step.number),
            "cycle": int(step.cycle),
            "kind": step.kind,
            "mode": step.mode,
            "I_mean_mA": _finite_round(step.I_mean_mA, 6) or 0.0,
            "capacity_mAh": _finite_round(step.capacity_mAh, 8) or 0.0,
            "energy_mWh": _finite_round(step.energy_mWh, 8) or 0.0,
            "t": _pack_array(t_seg[idx], 3),
            "V": _pack_array(v_seg[idx], 5),
            "I": _pack_array(i_seg[idx], 5),
            "Q": _pack_array(q_seg[idx], 7),
            "E": _pack_array(e_seg[idx], 7),
        })

    return {
        "version": 1,
        "source": cell.source,
        "start_time": cell.start_time.isoformat() if cell.start_time else None,
        "mass_mg": _finite_round(cell.mass_mg, 6),
        "original_points": int(cell.n_points),
        "stored_points": int(stored_points),
        "decimated": bool(stored_points < cell.n_points),
        "steps": serialized_steps,
    }


def cell_from_json_dict(profile: dict, *, path, info=None, warnings=None) -> CellData:
    """Reconstruct a CellData from an embedded plot_profile dictionary."""
    raw_steps = profile.get("steps")
    if not isinstance(raw_steps, list) or not raw_steps:
        raise ValueError("JSON 中的曲线数据为空。")

    ts, vs, is_, qs, es = [], [], [], [], []
    steps: list[Step] = []
    offset = 0
    for idx, item in enumerate(raw_steps, 1):
        t_seg = _unpack_array(item.get("t", ""), np.float64)
        v_seg = _unpack_array(item.get("V", ""), np.float32)
        i_seg = _unpack_array(item.get("I", ""), np.float32)
        q_seg = _unpack_array(item.get("Q", ""), np.float32)
        e_seg = _unpack_array(item.get("E", ""), np.float32)
        n = min(len(t_seg), len(v_seg), len(i_seg), len(q_seg), len(e_seg))
        if n == 0:
            continue
        t_seg, v_seg, i_seg, q_seg, e_seg = t_seg[:n], v_seg[:n], i_seg[:n], q_seg[:n], e_seg[:n]
        ts.append(t_seg)
        vs.append(v_seg)
        is_.append(i_seg)
        qs.append(q_seg)
        es.append(e_seg)
        kind = str(item.get("kind") or REST)
        cap = float(item.get("capacity_mAh", 0.0 if kind == REST else float(q_seg[-1])))
        en = float(item.get("energy_mWh", 0.0 if kind == REST else float(e_seg[-1])))
        i_mean = float(item.get("I_mean_mA", float(np.mean(i_seg, dtype=np.float64))))
        steps.append(Step(
            number=int(item.get("number", idx)),
            cycle=int(item.get("cycle", 1)),
            kind=kind,
            mode=str(item.get("mode") or kind),
            start=offset,
            stop=offset + n,
            t_start=float(t_seg[0]),
            t_end=float(t_seg[-1]),
            V_start=float(v_seg[0]),
            V_end=float(v_seg[-1]),
            I_mean_mA=i_mean,
            capacity_mAh=0.0 if kind == REST else cap,
            energy_mWh=0.0 if kind == REST else en,
        ))
        offset += n

    if not steps:
        raise ValueError("JSON 中没有可绘制的曲线数据点。")

    t_all = np.concatenate(ts).astype(np.float64, copy=False)
    t0 = float(t_all[0])
    if t0 != 0.0:
        t_all = t_all - t0
        for s in steps:
            s.t_start -= t0
            s.t_end -= t0

    start_time = None
    raw_start = profile.get("start_time")
    if isinstance(raw_start, str) and raw_start:
        try:
            start_time = _dt.datetime.fromisoformat(raw_start)
        except ValueError:
            start_time = None

    merged_info = dict(info or {})
    if profile.get("mass_mg") is not None and merged_info.get("mass_mg") is None:
        merged_info["mass_mg"] = float(profile["mass_mg"])
    merged_info["decimated"] = bool(profile.get("decimated", False))
    merged_info["original_points"] = int(profile.get("original_points", len(t_all)))

    return CellData(
        path=str(path),
        source=str(profile.get("source") or "导出 JSON"),
        t=t_all,
        V=np.concatenate(vs).astype(np.float32, copy=False),
        I=np.concatenate(is_).astype(np.float32, copy=False),
        Q=np.concatenate(qs).astype(np.float32, copy=False),
        E=np.concatenate(es).astype(np.float32, copy=False),
        steps=steps,
        start_time=start_time,
        warnings=list(warnings or []),
        info=merged_info,
    )


def _cell_from_summary_cycles(data: dict, path: Path, info: dict) -> CellData:
    """Fallback CellData for legacy .extracted.json without plot_profile or live source."""
    cycles = data.get("cycles")
    if not isinstance(cycles, list) or not cycles:
        raise ValueError("该 JSON 文件不含可绘制的循环数据。")
    basis = data.get("capacity_basis", "specific")
    mass_mg = data.get("mass_mg")
    mass_g = (float(mass_mg) / 1000.0) if (mass_mg is not None and float(mass_mg) > 0) else None
    is_land = data.get("format") == "land_cex"

    ts, vs, is_, qs, es = [], [], [], [], []
    steps: list[Step] = []
    offset = 0
    step_no = 0
    t_cursor = 0.0

    def _cap_mAh(row: dict, direction: str) -> float:
        if basis == "absolute":
            val = row.get(f"{direction}_capacity_mAh")
            return float(val) if val is not None else 0.0
        spec = row.get(f"{direction}_specific_capacity_mAh_g")
        if spec is None:
            return 0.0
        return float(spec) * (mass_g if mass_g is not None else 1.0)

    def _en_mWh(row: dict, direction: str) -> float:
        if basis == "absolute":
            val = row.get(f"{direction}_energy_mWh")
            return float(val) if val is not None else 0.0
        if is_land:
            spec = row.get(f"{direction}_specific_energy_Wh_kg")
            return float(spec) * (mass_g if mass_g is not None else 1.0) if spec is not None else 0.0
        wh = row.get(f"{direction}_energy_Wh")
        return float(wh) * 1000.0 if wh is not None else 0.0

    for row in cycles:
        if not isinstance(row, dict) or "cycle" not in row:
            continue
        cyc = int(row["cycle"])
        for kind, direction, sign in ((CHARGE, "charge", 1.0), (DISCHARGE, "discharge", -1.0)):
            cap = _cap_mAh(row, direction)
            en = _en_mWh(row, direction)
            if cap <= 0.0:
                continue
            step_no += 1
            v_avg = (en / cap) if en > 0 else 3.5
            ts.append(np.array([t_cursor, t_cursor + 3600.0], dtype=np.float64))
            vs.append(np.array([v_avg, v_avg], dtype=np.float32))
            is_.append(np.array([sign * cap, sign * cap], dtype=np.float32))
            qs.append(np.array([0.0, cap], dtype=np.float32))
            es.append(np.array([0.0, en], dtype=np.float32))
            steps.append(Step(
                number=step_no,
                cycle=cyc,
                kind=kind,
                mode=kind,
                start=offset,
                stop=offset + 2,
                t_start=t_cursor,
                t_end=t_cursor + 3600.0,
                V_start=v_avg,
                V_end=v_avg,
                I_mean_mA=sign * cap,
                capacity_mAh=cap,
                energy_mWh=en,
            ))
            offset += 2
            t_cursor += 3600.0

    if not steps:
        raise ValueError("该 JSON 文件不含可绘制的循环容量数据。")

    summary_info = dict(info)
    summary_info["summary_only"] = True
    summary_info["loaded_from"] = "json_summary_only"
    if mass_g is None and basis != "absolute":
        summary_info["mass_mg"] = 1000.0
    warn = "该旧版 JSON 仅含逐圈汇总且原文件不可访问，仅支持绘制「循环性能」图。"
    return CellData(
        path=str(path),
        source="导出 JSON（仅循环汇总）",
        t=np.concatenate(ts),
        V=np.concatenate(vs),
        I=np.concatenate(is_),
        Q=np.concatenate(qs),
        E=np.concatenate(es),
        steps=steps,
        warnings=[warn],
        info=summary_info,
    )


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _is_extracted_dict(data) -> bool:
    return (isinstance(data, dict)
            and isinstance(data.get("cycles"), list)
            and ("sample_name" in data or "plot_profile" in data or "source_file" in data))


def _is_manifest_dict(data) -> bool:
    return (isinstance(data, dict)
            and isinstance(data.get("entries"), list)
            and "extractor_version" in data
            and "run_directory" in data)


def _resolve_manifest_data_path(manifest_path: Path, data: dict, entry: dict) -> Path | None:
    raw = entry.get("data")
    if not raw:
        return None
    direct = Path(raw)
    if direct.is_file():
        return direct.resolve()
    run_dir = data.get("run_directory")
    if run_dir:
        try:
            rel = direct.relative_to(Path(run_dir))
            relocated = manifest_path.parent / rel
            if relocated.is_file():
                return relocated.resolve()
        except ValueError:
            pass
    fallback = manifest_path.parent / "原始提取记录" / direct.parent.name / direct.name
    if fallback.is_file():
        return fallback.resolve()
    return None


def _read_json_file(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError):
        return None


def expand_plot_paths(paths: list[Path], recursive: bool = True) -> list[Path]:
    """Collect plottable inputs (.cex, .ndax, .extracted.json, and 批次记录.json manifests)."""
    result: list[Path] = []
    seen: set[str] = set()

    def _add(p: Path) -> None:
        full = p.resolve()
        key = str(full).casefold()
        if key not in seen:
            seen.add(key)
            result.append(full)

    def _add_json(file: Path) -> None:
        data = _read_json_file(file)
        if _is_manifest_dict(data):
            for entry in data.get("entries", []):
                if isinstance(entry, dict) and entry.get("status") == "success":
                    target = _resolve_manifest_data_path(file, data, entry)
                    if target is not None:
                        _add(target)
        elif _is_extracted_dict(data):
            _add(file)

    for raw in paths:
        path = Path(raw)
        if path.is_file():
            suffix = path.suffix.lower()
            if suffix in (".cex", ".ndax"):
                _add(path)
            elif suffix == ".json":
                _add_json(path)
        elif path.is_dir():
            candidates = sorted(path.rglob("*") if recursive else path.glob("*"))
            raw_files = [f for f in candidates if f.is_file() and f.suffix.lower() in (".cex", ".ndax")]
            if raw_files:
                for f in raw_files:
                    _add(f)
            else:
                manifests = [f for f in candidates if f.is_file() and f.name == "批次记录.json"]
                if manifests:
                    for mf in manifests:
                        _add_json(mf)
                else:
                    for f in candidates:
                        if f.is_file() and f.suffix.lower() == ".json":
                            _add_json(f)
    return result


def load_extracted_json(path: Path) -> CellData:
    """Load an exported .extracted.json into a CellData for plotting."""
    json_path = Path(path).resolve()
    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"无法读取 JSON 文件：{exc}") from exc

    if _is_manifest_dict(data):
        raise ValueError("这是批次记录文件，请通过「添加文件」或拖放导入以自动展开其中的样品记录。")
    if not _is_extracted_dict(data):
        raise ValueError("该 JSON 文件不是本工具导出的电池提取记录。")

    sample_obj = data.get("sample_name")
    sample_name = sample_obj.get("value") if isinstance(sample_obj, dict) else (str(sample_obj) if sample_obj else "")
    mass_mg = data.get("mass_mg")
    base_info = {
        "sample_name": sample_name,
        "json_label": sample_name,
        "mass_mg": float(mass_mg) if mass_mg is not None else None,
        "format": data.get("format"),
        "source_file": data.get("source_file"),
        "json_path": str(json_path),
    }

    # Priority 1: verified original binary file on disk -> full resolution
    raw_src = data.get("source_file")
    if isinstance(raw_src, str) and raw_src.strip():
        src_path = Path(raw_src)
        if src_path.is_file() and src_path.suffix.lower() in (".cex", ".ndax"):
            expected_sha = data.get("source_sha256")
            sha_ok = True
            if expected_sha:
                try:
                    sha_ok = (_sha256_file(src_path) == expected_sha)
                except OSError:
                    sha_ok = False
            if sha_ok:
                try:
                    import battery_extract

                    audit = data.get("audit") or {}
                    policy = audit.get("statistics_policy") or {}
                    if data.get("format") == "land_cex":
                        mode = policy.get("mode", "auto") if policy.get("source") == "explicit_user_choice" else "auto"
                    else:
                        mode = audit.get("cycle_mode", "auto")
                        if mode not in ("auto", "charge", "discharge"):
                            mode = "auto"
                    cell = battery_extract.read_cell(src_path, cycle_mode=mode)
                    cell.path = str(json_path)
                    if sample_name:
                        cell.info["sample_name"] = sample_name
                        cell.info["json_label"] = sample_name
                    if base_info["mass_mg"] is not None and cell.mass_mg is None:
                        cell.info["mass_mg"] = base_info["mass_mg"]
                    cell.info["loaded_from"] = "json_original_source"
                    cell.info["original_source"] = str(src_path)
                    return cell
                except Exception:
                    # Fall through to embedded profile or cycle summary if live read fails.
                    pass

    # Priority 2: embedded compact plot_profile inside .extracted.json (works completely offline)
    embedded = data.get("plot_profile")
    if isinstance(embedded, dict) and embedded.get("steps"):
        profile_info = dict(base_info)
        profile_info["loaded_from"] = "json_embedded_profile"
        return cell_from_json_dict(embedded, path=json_path, info=profile_info)

    # Priority 3: legacy .extracted.json without plot_profile -> cycling summary fallback
    return _cell_from_summary_cycles(data, json_path, base_info)
