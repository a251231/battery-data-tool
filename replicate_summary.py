"""Replicate cell grouping and trimmed-mean (drop high/low) summary."""
from __future__ import annotations

import json
import math
from pathlib import Path
import re
from statistics import mean

_LAND_CHANNEL_SUFFIX = re.compile(r"_\d{3}_\d+$")
_NEWARE_CHANNEL_SUFFIX = re.compile(r"_\d+[_-]\d+[_-]\d+[_-]\d{14}$")


def strip_channel_suffix(name: str) -> tuple[str, bool]:
    """Return (group_name, had_channel_suffix)."""
    text = str(name or "").strip()
    for pattern in (_NEWARE_CHANNEL_SUFFIX, _LAND_CHANNEL_SUFFIX):
        cleaned = pattern.sub("", text).strip(" _-")
        if cleaned and cleaned != text:
            return cleaned, True
    return text, False


def _finite(value) -> float | None:
    if value is None:
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def _avg(values: list[float | None]) -> float | None:
    valid = [v for v in values if v is not None]
    return mean(valid) if valid else None


def _cycle_map(result: dict) -> dict[int, dict]:
    return {int(row["cycle"]): row for row in result.get("cycles", []) if "cycle" in row}


def _extract_metrics(row: dict | None, basis: str) -> dict:
    if not row:
        return {
            "charge": None, "main_discharge": None, "supplement_discharge": None,
            "total_discharge": None, "main_efficiency": None, "total_efficiency": None,
            "ratio_3p2v": None,
        }
    cap_chg_key = "charge_capacity_mAh" if basis == "absolute" else "charge_specific_capacity_mAh_g"
    cap_dis_key = "discharge_capacity_mAh" if basis == "absolute" else "discharge_specific_capacity_mAh_g"
    cap_main_key = "main_discharge_capacity_mAh" if basis == "absolute" else "main_discharge_specific_capacity_mAh_g"

    q_chg = _finite(row.get(cap_chg_key))
    q_dis = _finite(row.get(cap_dis_key))
    q_main = _finite(row.get(cap_main_key))
    if q_main is None:
        q_main = q_dis
    q_supp = max(0.0, q_dis - q_main) if (q_dis is not None and q_main is not None) else None
    eff_tot = _finite(row.get("efficiency_percent"))
    eff_main = _finite(row.get("main_discharge_efficiency_percent"))
    if eff_main is None and q_main is not None and q_chg is not None and q_chg > 0:
        eff_main = q_main / q_chg * 100.0
    ratio_3p2v = _finite(row.get("discharge_3p2v_ratio_percent"))
    return {
        "charge": q_chg,
        "main_discharge": q_main,
        "supplement_discharge": q_supp,
        "total_discharge": q_dis,
        "main_efficiency": eff_main,
        "total_efficiency": eff_tot,
        "ratio_3p2v": ratio_3p2v,
    }


def _rank_value(result: dict, basis: str) -> tuple[float | None, int | None]:
    """Primary ranking value for trimming: cycle-1 main discharge (fallback to first discharge cycle)."""
    cmap = _cycle_map(result)
    for cyc in sorted(cmap):
        m = _extract_metrics(cmap[cyc], basis)
        if m["main_discharge"] is not None and m["main_discharge"] > 0:
            return m["main_discharge"], cyc
    return None, None


def summarize_replicates(records: list[tuple[dict, dict]], *, mode: str = "auto") -> list[dict]:
    """Compute per-group replicate trimmed means from [(entry, result), ...].

    mode:
      - 'off'  : disabled, returns [].
      - 'auto' : group channels that share a base sample name after stripping
                 LAND/Neware channel suffixes (requires >= 2 channels in group).
      - 'all'  : group by stripped base name first; if no multi-channel suffix
                 group exists and >= 2 records share the same capacity basis,
                 summarize the batch as one replicate group.
    """
    if mode == "off" or len(records) < 2:
        return []
    if mode not in ("auto", "all"):
        raise ValueError(f"无效的平行样汇总模式：{mode}")

    buckets: dict[tuple[str, str], list[tuple[dict, dict, bool]]] = {}
    order: list[tuple[str, str]] = []
    for entry, result in records:
        sample = str(entry.get("sample_name") or result.get("sample_name", {}).get("value") or "")
        basis = result.get("capacity_basis", "specific")
        group, had_suffix = strip_channel_suffix(sample)
        key = (group, basis)
        if key not in buckets:
            buckets[key] = []
            order.append(key)
        buckets[key].append((entry, result, had_suffix))

    selected_groups: list[tuple[str, str, list[tuple[dict, dict]]]] = []
    for key in order:
        items = buckets[key]
        if len(items) >= 2 and any(had for _, _, had in items):
            selected_groups.append((key[0], key[1], [(e, r) for e, r, _ in items]))

    if not selected_groups and mode == "all":
        by_basis: dict[str, list[tuple[dict, dict]]] = {}
        for entry, result in records:
            by_basis.setdefault(result.get("capacity_basis", "specific"), []).append((entry, result))
        for basis, items in by_basis.items():
            if len(items) >= 2:
                selected_groups.append(("本批平行样", basis, items))

    summaries: list[dict] = []
    for group_name, basis, items in selected_groups:
        ranked: list[tuple[float, int]] = []
        for idx, (_, res) in enumerate(items):
            val, _ = _rank_value(res, basis)
            if val is not None:
                ranked.append((val, idx))
        ranked.sort(key=lambda pair: (pair[0], pair[1]))

        dropped_low: set[int] = set()
        dropped_high: set[int] = set()
        trimmed_applied = len(ranked) >= 3
        if trimmed_applied:
            dropped_low.add(ranked[0][1])
            dropped_high.add(ranked[-1][1])

        has_cycle2 = any(2 in _cycle_map(res) for _, res in items)
        max_cycle = max((max(_cycle_map(res).keys(), default=0) for _, res in items), default=0)

        channels: list[dict] = []
        kept_indices: list[int] = []
        for idx, (entry, res) in enumerate(items):
            if idx in dropped_low:
                status = "最低剔除"
            elif idx in dropped_high:
                status = "最高剔除"
            elif trimmed_applied:
                status = "保留"
                kept_indices.append(idx)
            else:
                status = "保留（样本不足未剔除）"
                kept_indices.append(idx)
            cmap = _cycle_map(res)
            c1 = _extract_metrics(cmap.get(1), basis)
            c2 = _extract_metrics(cmap.get(2), basis) if has_cycle2 else None
            channels.append({
                "index": entry.get("index", idx),
                "sample_name": entry.get("sample_name") or res.get("sample_name", {}).get("value", ""),
                "status": status,
                "kept": idx in kept_indices,
                "mass_mg": _finite(res.get("mass_mg")),
                "c1": c1,
                "c2": c2,
            })

        def _mean_summary(indices: list[int]) -> dict:
            sub = [channels[i] for i in indices]
            c1_avg = {k: _avg([ch["c1"][k] for ch in sub]) for k in channels[0]["c1"]}
            c2_avg = ({k: _avg([ch["c2"][k] for ch in sub if ch["c2"]]) for k in channels[0]["c1"]}
                      if has_cycle2 else None)
            return {
                "count": len(sub),
                "mass_mg": _avg([ch["mass_mg"] for ch in sub]),
                "c1": c1_avg,
                "c2": c2_avg,
            }

        all_indices = list(range(len(channels)))
        trimmed_mean = _mean_summary(kept_indices) if kept_indices else _mean_summary(all_indices)
        all_mean = _mean_summary(all_indices)

        per_cycle: list[dict] = []
        use_indices = kept_indices or all_indices
        for cyc in range(1, max_cycle + 1):
            metrics_list = [_extract_metrics(_cycle_map(items[i][1]).get(cyc), basis) for i in use_indices]
            present = [m for m in metrics_list if any(v is not None for v in m.values())]
            if not present:
                continue
            per_cycle.append({
                "cycle": cyc,
                "count": len(present),
                "charge": _avg([m["charge"] for m in present]),
                "main_discharge": _avg([m["main_discharge"] for m in present]),
                "supplement_discharge": _avg([m["supplement_discharge"] for m in present]),
                "total_discharge": _avg([m["total_discharge"] for m in present]),
                "main_efficiency": _avg([m["main_efficiency"] for m in present]),
                "total_efficiency": _avg([m["total_efficiency"] for m in present]),
                "ratio_3p2v": _avg([m["ratio_3p2v"] for m in present]),
            })

        summaries.append({
            "group": group_name,
            "capacity_basis": basis,
            "unit": "mAh" if basis == "absolute" else "mAh/g",
            "total_channels": len(channels),
            "kept_channels": len(kept_indices),
            "trimmed": trimmed_applied,
            "trim_rule": "按首圈主放电容量剔除1最高与1最低" if trimmed_applied else "样本数不足3，未剔除极值",
            "has_cycle2": has_cycle2,
            "channels": channels,
            "trimmed_mean": trimmed_mean,
            "all_mean": all_mean,
            "per_cycle": per_cycle,
        })
    return summaries


def summarize_entries(entries: list[dict], *, mode: str = "auto") -> list[dict]:
    """Load successful batch entries from their cached JSON files and summarize replicates."""
    if mode == "off":
        return []
    records: list[tuple[dict, dict]] = []
    for entry in entries:
        if entry.get("status") != "success" or not entry.get("data"):
            continue
        try:
            result = json.loads(Path(entry["data"]).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        records.append((entry, result))
    return summarize_replicates(records, mode=mode)
