"""逐圈电化学指标、充放电曲线拼接、微分容量 dQ/dV 与高密度保极值抽稀。

Adapted from GalvaPlot (MIT License; see THIRD_PARTY_NOTICES.md and
许可证/galvaplot-LICENSE.txt).
"""
from __future__ import annotations

import numpy as np

from cell_model import CHARGE, DISCHARGE, REST, CellData, Step

VALID_CE_MODES = ("dchg/chg", "chg/dchg")


def cycle_table(cell: CellData, ce_mode: str = "dchg/chg") -> list[dict]:
    """按圈汇总充放电容量、能量、库仑/能量效率与平均电压。

    参数
    ----
    cell : CellData
        遵循 ``cell_model`` 约定的电池数据（每个 Step 的 Q/E 从 0 起步计增量）。
    ce_mode : str
        ``"dchg/chg"``（先充后放：CE = 放电/充电，正极/全电池）；
        ``"chg/dchg"``（先放后充：CE = 充电/放电，负极半电池）。
        能量效率 EE 与库仑效率 CE 采用同一分子分母口径。
    """
    if ce_mode not in VALID_CE_MODES:
        raise ValueError(f"不支持的效率口径 ce_mode={ce_mode!r}，仅支持 {VALID_CE_MODES}。")

    rows: dict[int, dict] = {}
    for s in cell.steps:
        if s.kind == REST:
            continue
        r = rows.setdefault(
            s.cycle,
            dict(
                cycle=s.cycle,
                chg_mAh=0.0,
                dchg_mAh=0.0,
                chg_mWh=0.0,
                dchg_mWh=0.0,
                n_chg=0,
                n_dchg=0,
            ),
        )
        if s.kind == CHARGE:
            r["chg_mAh"] += float(s.capacity_mAh)
            r["chg_mWh"] += float(s.energy_mWh)
            r["n_chg"] += 1
        elif s.kind == DISCHARGE:
            r["dchg_mAh"] += float(s.capacity_mAh)
            r["dchg_mWh"] += float(s.energy_mWh)
            r["n_dchg"] += 1

    out: list[dict] = []
    nan = float("nan")
    for c in sorted(rows):
        r = rows[c]
        qc, qd, ec, ed = r["chg_mAh"], r["dchg_mAh"], r["chg_mWh"], r["dchg_mWh"]
        r["Vavg_chg"] = ec / qc if r["n_chg"] and qc > 0 else nan
        r["Vavg_dchg"] = ed / qd if r["n_dchg"] and qd > 0 else nan
        r["dV"] = r["Vavg_chg"] - r["Vavg_dchg"]
        if not r["n_chg"]:
            r["chg_mAh"] = r["chg_mWh"] = nan
        if not r["n_dchg"]:
            r["dchg_mAh"] = r["dchg_mWh"] = nan
        both = r["n_chg"] and r["n_dchg"] and qc > 0 and qd > 0
        if both:
            if ce_mode == "chg/dchg":
                r["CE"] = 100.0 * qc / qd
                r["EE"] = 100.0 * ec / ed if ed > 0 else nan
            else:
                r["CE"] = 100.0 * qd / qc
                r["EE"] = 100.0 * ed / ec if ec > 0 else nan
        else:
            r["CE"] = r["EE"] = nan
        r["complete"] = True
        out.append(r)

    if out and last_cycle_incomplete(cell):
        out[-1]["complete"] = False
    return out


def _steep_end(cell: CellData, step: Step, frac: float = 0.02, dv: float = 0.01) -> bool:
    """判断工步末尾 ``frac`` 时长内电压变化是否超过 ``dv`` (V)（电压截止特征）。"""
    if step.stop <= step.start or step.duration_s <= 0:
        return False
    t = cell.t[step.start:step.stop]
    if len(t) < 3:
        return False
    j = int(np.searchsorted(t, t[-1] - frac * step.duration_s))
    j = min(j, len(t) - 2)
    return abs(float(cell.V[step.stop - 1] - cell.V[step.start + j])) > dv


def last_cycle_incomplete(cell: CellData) -> bool:
    """启发式判断最后一圈是否中途截断（测试未完或中途停止）。

    若末圈主动充放电工步数少于前一圈，或末圈最后工步与前一圈对应工步在
    截止电压、持续时间、容量三项判据上均不匹配，则判为未完成。
    """
    act = [s for s in cell.steps if s.kind != REST]
    cyc = sorted({s.cycle for s in act})
    if len(cyc) < 2:
        return False
    last = [s for s in act if s.cycle == cyc[-1]]
    prev = [s for s in act if s.cycle == cyc[-2]]
    if len(last) < len(prev):
        return True
    sl = last[-1]
    same = [s for s in prev if s.kind == sl.kind]
    if not same:
        return False
    sp = same[-1]
    v_ok = (
        abs(sp.V_end) > 0.1
        and _steep_end(cell, sp)
        and abs(sl.V_end - sp.V_end) <= 0.01 * abs(sp.V_end) + 0.005
    )
    t_ok = abs(sl.duration_s - sp.duration_s) <= 0.02 * sp.duration_s + 2.0
    q_ok = sp.capacity_mAh > 0 and abs(sl.capacity_mAh - sp.capacity_mAh) <= 0.02 * sp.capacity_mAh
    return not (v_ok or t_ok or q_ok)


def first_discharge_cycle(cell: CellData) -> int | None:
    """返回首个包含有效放电容量的循环圈号，没有则返回 None。"""
    for s in cell.steps:
        if s.kind == DISCHARGE and s.capacity_mAh > 0:
            return s.cycle
    return None


def profile(cell: CellData, cycle: int, kind: str) -> tuple[np.ndarray, np.ndarray] | None:
    """拼接同一圈、同方向的所有工步，返回 ``(capacity_mAh, voltage_V)``。

    基于 ``cell_model`` 不变量：每个 Step 的 ``Q`` 从 0 起步记本步增量，
    因此在拼接 CC+CV 或跨静置补放等续接子工步时逐段累加上一段末值 ``off``。
    """
    steps = [s for s in cell.steps if s.cycle == cycle and s.kind == kind and s.stop > s.start]
    if not steps:
        return None
    qs: list[np.ndarray] = []
    vs: list[np.ndarray] = []
    off = 0.0
    for s in steps:
        q = np.asarray(cell.Q[s.start:s.stop], dtype=np.float64) + off
        v = np.asarray(cell.V[s.start:s.stop], dtype=np.float64)
        qs.append(q)
        vs.append(v)
        off = float(q[-1])
    return np.concatenate(qs), np.concatenate(vs)


def cycle_points(cell: CellData, cycle: int) -> np.ndarray | None:
    """返回某一圈全部数据点（含静置）按时间顺序排列的索引数组；无点则返回 None。"""
    parts = [np.arange(s.start, s.stop) for s in cell.steps if s.cycle == cycle and s.stop > s.start]
    return np.concatenate(parts) if parts else None


def dqdv_xy(
    Q: np.ndarray,
    V: np.ndarray,
    dv: float = 0.005,
    smooth: int = 5,
) -> tuple[np.ndarray, np.ndarray]:
    """按固定电压步长重采样计算微分容量 ``dQ/dV``。

    每当电压相对上一个保留点变化达到 ``dv`` (V) 时取样并做有限差分，随后执行
    ``smooth`` 点居中滑动平均。放电过程容量上升而电压下降，因此放电 ``dQ/dV`` 为负值。
    """
    empty = (np.array([], dtype=np.float64), np.array([], dtype=np.float64))
    if Q is None or V is None:
        return empty
    q_arr = np.asarray(Q, dtype=np.float64)
    v_arr = np.asarray(V, dtype=np.float64)
    if len(q_arr) != len(v_arr):
        raise ValueError("Q 与 V 数组长度必须一致。")
    mask = np.isfinite(q_arr) & np.isfinite(v_arr)
    if not mask.all():
        q_arr = q_arr[mask]
        v_arr = v_arr[mask]
    if len(q_arr) < 3:
        return empty

    step_dv = max(float(dv), 1e-6)
    keep = [0]
    v0 = float(v_arr[0])
    for i in range(1, len(v_arr)):
        vi = float(v_arr[i])
        if abs(vi - v0) >= step_dv:
            keep.append(i)
            v0 = vi
    if len(keep) < 3:
        return empty

    idx = np.asarray(keep, dtype=np.intp)
    vk = v_arr[idx]
    qk = q_arr[idx]
    delta_v = np.diff(vk)
    delta_q = np.diff(qk)
    x = 0.5 * (vk[1:] + vk[:-1])
    y = delta_q / delta_v

    sm = int(smooth) if smooth else 0
    if sm > 1 and len(y) > sm:
        w = np.ones(sm, dtype=np.float64) / sm
        y = np.convolve(y, w, mode="same")
        half = sm // 2
        x = x[half:len(x) - half]
        y = y[half:len(y) - half]
    return x, y


def dqdv(
    cell: CellData,
    cycle: int,
    kind: str,
    dv: float = 0.005,
    smooth: int = 5,
    *,
    scale: float = 1.0,
) -> tuple[np.ndarray, np.ndarray]:
    """计算指定电池某圈某方向（充/放）的微分容量曲线 ``(V_mid, dQ/dV)``。"""
    pr = profile(cell, cycle, kind)
    if pr is None:
        return np.array([], dtype=np.float64), np.array([], dtype=np.float64)
    q, v = pr
    if scale != 1.0:
        q = q * float(scale)
    return dqdv_xy(q, v, dv=dv, smooth=smooth)


def decimate(
    x: np.ndarray,
    y: np.ndarray,
    max_pts: int = 4000,
) -> tuple[np.ndarray, np.ndarray]:
    """按归一化曲线弧长保极值抽稀至约 ``max_pts`` 个点（仅用于高速清晰绘图）。

    尖峰与拐点处弧长变化大而保留高密度点，长平缓段自动稀疏化，同时强制保留首尾点与
    y 的全局极小/极大值点。
    """
    x_arr = np.asarray(x, dtype=np.float64)
    y_arr = np.asarray(y, dtype=np.float64)
    n = max(int(max_pts), 2)
    if len(x_arr) <= n:
        return x_arr, y_arr

    fx, fy = np.isfinite(x_arr), np.isfinite(y_arr)
    sx = float(np.ptp(x_arr[fx])) if fx.any() else 1.0
    sy = float(np.ptp(y_arr[fy])) if fy.any() else 1.0
    sx = sx or 1.0
    sy = sy or 1.0
    d = np.hypot(np.diff(x_arr) / sx * 1.5, np.diff(y_arr) / sy)
    d = np.nan_to_num(d, nan=0.0, posinf=0.0, neginf=0.0)
    s = np.r_[0.0, np.cumsum(d)]
    if s[-1] <= 0.0:
        idx = np.linspace(0, len(x_arr) - 1, n).astype(np.intp)
    else:
        idx = np.searchsorted(s, np.linspace(0.0, s[-1], n))
        idx = np.clip(idx, 0, len(x_arr) - 1)
        extra = [0, len(x_arr) - 1]
        if fy.any():
            extra.extend((int(np.nanargmin(y_arr)), int(np.nanargmax(y_arr))))
        idx = np.unique(np.r_[idx, extra])
    return x_arr[idx], y_arr[idx]
