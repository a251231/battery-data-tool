"""科研电化学图表构建、PNG 预览渲染与多格式矢量/位图原子保存。

Adapted from GalvaPlot (MIT License; see THIRD_PARTY_NOTICES.md and
许可证/galvaplot-LICENSE.txt).

零 Qt / 零 tkinter / 零 pyplot 依赖：全部使用 ``matplotlib.figure.Figure`` +
``FigureCanvasAgg``，并在样式锁保护下运行，可在后台工作线程安全渲染。
"""
from __future__ import annotations

import io
import math
import os
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Sequence

import numpy as np
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.lines import Line2D
from matplotlib.ticker import AutoMinorLocator, MaxNLocator

import plot_analysis as A
from cell_model import CHARGE, DISCHARGE, CellData
from plot_style import (
    LINESTYLES,
    PALETTE,
    apply_style,
    cjk_family,
    font_families,
    has_cjk,
    ramp,
    rc,
    vector_rc as _style_vector_rc,
)
from plot_textfmt import default_name, plain, rich

CM = 1.0 / 2.54

PLOT_KINDS: tuple[tuple[str, str], ...] = (
    ("profiles", "充放电曲线"),
    ("cycling", "循环性能"),
    ("vt", "电压–时间"),
    ("dqdv", "dQ/dV 曲线"),
)
FIG_TYPES: dict[str, str] = dict(PLOT_KINDS)

DEFAULTS: dict = dict(
    # 通用参数
    lang="en",
    font_size=14.0,
    panel_w_cm=16.5,
    panel_h_cm=12.0,
    letters=True,
    legend="auto",
    footnote="",
    xmin=None,
    xmax=None,
    ymin=None,
    ymax=None,
    ce_mode="dchg/chg",
    area_cm2=None,
    ref_cycle=None,
    include_last=False,
    cap_unit="mAh",
    line_width=2.0,
    # 充放电曲线
    p_cycles="1, 2, 5",
    p_show="both",
    p_arrange="by_cycle",
    # 循环性能
    c_metrics=["dchg_cap", "CE"],
    c_from=None,
    c_to=None,
    # 电压–时间
    t_unit="h",
    t_arrange="overlay",
    t_cycles="",
    t_zero="cycle",
    # dQ/dV
    d_cycles="2",
    d_show="both",
    d_dv_mV=5.0,
    d_smooth=5,
    d_arrange="by_cycle",
)

METRICS: dict[str, tuple[str, str, bool]] = {
    # key: (英文标签, 中文标签, 是否依赖容量单位)
    "dchg_cap": ("Discharge capacity", "放电容量", True),
    "chg_cap": ("Charge capacity", "充电容量", True),
    "CE": ("Coulombic efficiency (%)", "库仑效率 (%)", False),
    "EE": ("Energy efficiency (%)", "能量效率 (%)", False),
    "retention": ("Capacity retention (%)", "容量保持率 (%)", False),
    "Vavg_dchg": ("Average discharge voltage (V)", "平均放电电压 (V)", False),
    "Vavg_chg": ("Average charge voltage (V)", "平均充电电压 (V)", False),
    "dV": ("ΔV (V)", "ΔV (V)", False),
}
METRIC_ZH_SHORT: dict[str, str] = {
    "dchg_cap": "放电容量",
    "chg_cap": "充电容量",
    "CE": "库仑效率",
    "EE": "能量效率",
    "retention": "容量保持率",
    "Vavg_dchg": "平均放电电压",
    "Vavg_chg": "平均充电电压",
    "dV": "充放电电压差 ΔV",
}

SUPPORTED_SAVE_FORMATS: dict[str, str] = {
    ".png": "png",
    ".svg": "svg",
    ".pdf": "pdf",
    ".eps": "eps",
    ".tif": "tiff",
    ".tiff": "tiff",
}

MAX_PANELS = 12
MAX_CYCLE = 100000
LETTERS = "abcdefghijklmnopqrstuvwxyz"
CYCLE_LS = ["-", "--", ":", "-."]
TIME_DIV = {"s": 1.0, "min": 60.0, "h": 3600.0, "d": 86400.0}
T_ZERO = {"cycle": "每圈从 0 开始", "first": "从所选第一圈开始", "test": "测试开始"}

_CAP_UNIT_ALIAS = {
    "mAh": "mAh",
    "mAh/g": "mAh/g",
    "mAh/cm2": "mAh/cm2",
    "mAh/cm²": "mAh/cm2",
    "%": "%",
}


@dataclass
class Series:
    """参与作图的单条电池曲线配置。"""

    cell: CellData
    label: str = ""
    color: str = PALETTE[0]
    linestyle: str = "solid"
    mass_mg: float | None = None
    area_cm2: float | None = None
    _tables: dict[str, list[dict]] = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not self.label:
            json_label = self.cell.info.get("json_label") if isinstance(self.cell.info, dict) else None
            self.label = str(json_label).strip() if json_label else default_name(self.cell.path)
        if self.mass_mg is None:
            self.mass_mg = getattr(self.cell, "mass_mg", None)

    @property
    def ls(self) -> str:
        return self.linestyle

    @ls.setter
    def ls(self, value: str) -> None:
        self.linestyle = value

    def table(self, ce_mode: str = "dchg/chg") -> list[dict]:
        if ce_mode not in self._tables:
            self._tables[ce_mode] = A.cycle_table(self.cell, ce_mode)
        return self._tables[ce_mode]


@dataclass
class FigureResult:
    """图表构建结果，包含 Figure、各子图原始曲线、说明与警告，并支持显式关闭释放内存。"""

    fig: Figure
    panels: list[dict]
    notes: list[str]
    warnings: list[str] = field(default_factory=list)
    rc: dict = field(default_factory=dict)
    all_panels: list[tuple[str, str]] = field(default_factory=list)
    axes: list = field(default_factory=list)
    cjk: bool = False
    _closed: bool = field(default=False, init=False, repr=False, compare=False)

    def close(self) -> None:
        """显式清理 Matplotlib Figure 与 Axes，释放渲染缓存（幂等可重入）。"""
        if self._closed:
            return
        self._closed = True
        try:
            if self.fig is not None:
                self.fig.clear()
        finally:
            self.axes.clear()

    def __enter__(self) -> FigureResult:
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        self.close()
        return False


def _add_warning(notes: list[str], warnings: list[str], msg: str) -> None:
    if msg not in notes:
        notes.append(msg)
    if msg not in warnings:
        warnings.append(msg)


def _norm_cap_unit(unit: str | None) -> str:
    key = _CAP_UNIT_ALIAS.get(str(unit or "mAh").strip())
    if key is None:
        raise ValueError(f"不支持的容量单位：{unit!r}，可选 mAh / mAh/g / mAh/cm² / %。")
    return key


def select_panels(items, key, title, opts, notes):
    """按用户面板开关筛选子图（``opts['hidden_panels']`` 存放隐藏的 panel key）。"""
    if len(items) > MAX_PANELS:
        notes.append(f"子图最多 {MAX_PANELS} 个，只画前 {MAX_PANELS} 个")
        items = items[:MAX_PANELS]
    allp = [(key(x), title(x)) for x in items]
    hidden = set(opts.get("hidden_panels") or ())
    shown = [x for x in items if key(x) not in hidden]
    return (shown or list(items)), allp


# ------------------------------------------------------------------ 文本与圈数解析
def T(opts: dict, en: str, zh: str) -> str:
    return zh if opts.get("lang") == "zh" else en


def parse_cycles(text) -> list[int]:
    """将 ``'1, 2, 5-7'`` 解析为去重保序的正整数圈号列表 ``[1, 2, 5, 6, 7]``。"""
    out: list[int] = []
    for part in re.split(r"[,，;；\s]+", str(text or "").strip()):
        if not part:
            continue
        m = re.match(r"^(\d+)\s*[-–~～]\s*(\d+)$", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            lo = max(1, min(a, b))
            hi = min(max(a, b), MAX_CYCLE)
            if lo <= hi:
                out.extend(range(lo, hi + 1))
        elif part.isdigit():
            val = int(part)
            if 1 <= val <= MAX_CYCLE:
                out.append(val)
    seen: set[int] = set()
    res: list[int] = []
    for c in out:
        if c not in seen:
            seen.add(c)
            res.append(c)
    return res


def cycle_ranges(cs: Sequence[int]) -> str:
    """将整数圈号合并为紧凑区间字符串，如 ``[1, 2, 3, 7, 9, 10]`` -> ``'1–3、7、9–10'``。"""
    ordered = sorted({int(c) for c in cs})
    if not ordered:
        return ""
    out: list[str] = []
    i = 0
    while i < len(ordered):
        j = i
        while j + 1 < len(ordered) and ordered[j + 1] == ordered[j] + 1:
            j += 1
        out.append(str(ordered[i]) if i == j else f"{ordered[i]}–{ordered[j]}")
        i = j + 1
    return "、".join(out)


def keep_cycles_with_data(
    cycles: list[int],
    cells: Sequence[CellData],
    notes: list[str],
    warnings: list[str],
) -> list[int]:
    """过滤掉在所有电池中均无数据点的圈号，并生成缺失提示。"""
    have = {st.cycle for c in cells for st in c.steps if st.stop > st.start}
    absent = [c for c in cycles if c not in have]
    if absent:
        _add_warning(notes, warnings, f"所有电池都没有这些圈：第 {cycle_ranges(absent)} 圈")
    return [c for c in cycles if c in have]


def cycle_title(opts: dict, c: int) -> str:
    return T(opts, f"Cycle {c}", f"第 {c} 圈")


# ------------------------------------------------------------------ 容量单位换算
def ref_capacity(s: Series, opts: dict) -> tuple[float | None, int | None]:
    tab = s.table(opts["ce_mode"])
    ref = opts.get("ref_cycle")
    if ref:
        r = [x for x in tab if x["cycle"] == int(ref)]
        if r and np.isfinite(r[0]["dchg_mAh"]) and r[0]["dchg_mAh"] > 0:
            return float(r[0]["dchg_mAh"]), int(ref)
    c = A.first_discharge_cycle(s.cell)
    if c is not None:
        r = [x for x in tab if x["cycle"] == c]
        if r and np.isfinite(r[0]["dchg_mAh"]) and r[0]["dchg_mAh"] > 0:
            return float(r[0]["dchg_mAh"]), c
    return None, None


def cap_factor(s: Series, opts: dict) -> tuple[float | None, str | None]:
    """返回将 ``mAh`` 换算为所选容量单位的系数，或返回 ``(None, 错误提示)``。"""
    u = _norm_cap_unit(opts.get("cap_unit", "mAh"))
    if u == "mAh":
        return 1.0, None
    if u == "mAh/g":
        if not s.mass_mg or s.mass_mg <= 0:
            return None, f"“{s.label}”没有填写活性物质质量，无法换算比容量"
        return 1000.0 / float(s.mass_mg), None
    if u == "mAh/cm2":
        area = s.area_cm2 if s.area_cm2 is not None else opts.get("area_cm2")
        if not area or area <= 0:
            return None, f"“{s.label}”没有填写电极面积，无法换算面容量"
        return 1.0 / float(area), None
    if u == "%":
        q, _ = ref_capacity(s, opts)
        if not q:
            return None, f"“{s.label}”没有可作参考的放电容量"
        return 100.0 / q, None
    return 1.0, None


def cap_unit_text(opts: dict) -> str:
    u = _norm_cap_unit(opts.get("cap_unit", "mAh"))
    return {"mAh": "mAh", "mAh/g": "mAh g$^{-1}$", "mAh/cm2": "mAh cm$^{-2}$", "%": "%"}[u]


def _zh_kind(kind: str) -> str:
    return {"Capacity": "容量", "Discharge capacity": "放电容量", "Charge capacity": "充电容量"}.get(kind, kind)


def cap_label(opts: dict, kind: str = "Capacity") -> str:
    u = _norm_cap_unit(opts.get("cap_unit", "mAh"))
    if u == "%":
        ref = opts.get("ref_cycle")
        if ref:
            return T(opts, f"{kind} (% of cycle-{ref} discharge)", f"{_zh_kind(kind)} (第 {ref} 圈放电容量的 %)")
        return T(opts, f"{kind} (% of 1st discharge)", f"{_zh_kind(kind)} (首次放电容量的 %)")
    if u == "mAh/g":
        kind_en = "Specific capacity" if kind == "Capacity" else f"Specific {kind[0].lower() + kind[1:]}"
        return T(opts, f"{kind_en} (mAh g$^{{-1}}$)", f"比{_zh_kind(kind)} (mAh g$^{{-1}}$)")
    if u == "mAh/cm2":
        kind_en = "Areal capacity" if kind == "Capacity" else f"Areal {kind[0].lower() + kind[1:]}"
        return T(opts, f"{kind_en} (mAh cm$^{{-2}}$)", f"面{_zh_kind(kind)} (mAh cm$^{{-2}}$)")
    return T(opts, f"{kind} (mAh)", f"{_zh_kind(kind)} (mAh)")


# ------------------------------------------------------------------ 排版与图例防遮挡
def _grid(n: int) -> tuple[int, int]:
    if n <= 3:
        return 1, max(n, 1)
    if n == 4:
        return 2, 2
    if n <= 6:
        return 2, 3
    if n <= 9:
        return 3, 3
    return 3, 4


def new_figure(n: int, opts: dict):
    rows, cols = _grid(n)
    w_in = float(opts["panel_w_cm"]) * CM * cols
    h_in = float(opts["panel_h_cm"]) * CM * rows
    fig = Figure(figsize=(w_in, h_in))
    FigureCanvasAgg(fig)
    axes = []
    for k in range(rows * cols):
        ax = fig.add_subplot(rows, cols, k + 1)
        if k >= n:
            ax.set_visible(False)
        else:
            axes.append(ax)
    for ax in axes:
        ax.xaxis.set_minor_locator(AutoMinorLocator(2))
        ax.yaxis.set_minor_locator(AutoMinorLocator(2))
    return fig, axes, rows, cols


def _text_width_pt(s: str, fs: float) -> float:
    w = 0.0
    for ch in re.sub(r"\$[^$]*\$", "xx", s):
        w += fs * (1.0 if ord(ch) > 0x2E80 else 0.55)
    return w


def _wrap(text: str, fs: float, width_pt: float) -> list[str]:
    out: list[str] = []
    for para in text.split("\n"):
        words = para.split(" ")
        line = ""
        for w in words:
            trial = (line + " " + w) if line else w
            if line and _text_width_pt(trial, fs) > width_pt:
                out.append(line)
                line = w
            else:
                line = trial
        out.append(line)
    return out


def _fix_cjk_math(texts) -> None:
    """中英文与上下标公式混排时强制把中文字体提到首位，防止 mathtext 缺字方框。"""
    fam = font_families()
    cj = cjk_family(fam)
    if not cj:
        return
    ordered = [cj] + [f for f in fam if f != cj]
    for t in texts:
        if t is None:
            continue
        s = t.get_text()
        if "$" in s and has_cjk(s):
            t.set_fontfamily(ordered)


def _all_texts(fig: Figure, axes) -> list:
    out = []
    for ax in axes:
        out += [ax.xaxis.label, ax.yaxis.label, ax.title, ax._left_title, ax._right_title]
        out += list(ax.texts)
        lg = ax.get_legend()
        if lg:
            out += list(lg.get_texts())
    out += list(fig.texts)
    for lg in fig.legends:
        out += list(lg.get_texts())
    return out


def _legend_covers_data(fig: Figure, ax, legend) -> bool:
    """像素级检测图内图例框是否遮挡任意曲线数据点。"""
    fig.canvas.draw()
    box = legend.get_window_extent(fig.canvas.get_renderer()).padded(2)
    for line in ax.get_lines():
        if line.get_transform() != ax.transData:
            continue
        xy = np.asarray(line.get_xydata(), dtype=np.float64)
        if xy.ndim != 2 or not len(xy):
            continue
        xy = xy[np.isfinite(xy).all(axis=1)]
        if not len(xy):
            continue
        px = ax.transData.transform(xy)
        inside = (
            (px[:, 0] >= box.x0)
            & (px[:, 0] <= box.x1)
            & (px[:, 1] >= box.y0)
            & (px[:, 1] <= box.y1)
        )
        if inside.any():
            return True
    return False


def _draw_empty_placeholder(ax, opts: dict) -> None:
    ax.text(
        0.5,
        0.5,
        T(opts, "No data for selected options", "当前条件下暂无可绘制数据"),
        transform=ax.transAxes,
        ha="center",
        va="center",
        color="#666666",
        fontsize=12.5 * float(opts["font_size"]) / 14.0,
    )


def finalize(fig: Figure, axes, handles, labels, opts: dict, n_rows: int = 1) -> None:
    """完成图例防遮挡排布、脚注换行、紧凑布局与多子图字母编号。"""
    s = float(opts["font_size"]) / 14.0
    renderer = fig.canvas.get_renderer()
    _fix_cjk_math(_all_texts(fig, axes))
    w_in, h0_in = fig.get_size_inches()
    n = len(axes)
    letters = bool(opts.get("letters")) and n > 1
    mode = opts.get("legend", "auto")
    auto = mode == "auto"
    if auto:
        mode = "inside" if (n == 1 and len(handles) <= 6) else "below"
    if not handles or (len(handles) == 1 and mode != "none" and n == 1 and len(labels) == 1 and not labels[0]):
        mode = "none"

    fs_leg = 12.5 * s
    fs_foot = 13.5 * s
    if mode == "inside":
        lg = axes[0].legend(handles, labels, loc="best", fontsize=fs_leg * 0.96, handlelength=2.6)
        _fix_cjk_math(lg.get_texts())
        if auto and _legend_covers_data(fig, axes[0], lg):
            lg.remove()
            mode = "below"

    foot, h_foot = None, 0.0
    text = (opts.get("footnote") or "").strip()
    if text:
        lines = _wrap(text, fs_foot, w_in * 72.0 * 0.94)
        foot = fig.text(
            0.5,
            0.0,
            "\n".join(rich(line) for line in lines),
            ha="center",
            va="bottom",
            fontsize=fs_foot,
            linespacing=1.45,
        )
        _fix_cjk_math([foot])
        h_foot = foot.get_window_extent(renderer).height / fig.dpi

    leg, h_leg = None, 0.0
    if mode == "below":
        maxlen = max((_text_width_pt(lbl, fs_leg) for lbl in labels), default=0.0)
        ncol = max(1, min(len(handles), int((w_in * 72.0 * 0.94) // (maxlen + fs_leg * 5.5)) or 1, 4))
        ncol = math.ceil(len(handles) / math.ceil(len(handles) / ncol))
        while True:
            leg = fig.legend(
                handles,
                labels,
                loc="lower center",
                ncol=ncol,
                fontsize=fs_leg,
                handlelength=2.6,
                columnspacing=2.0,
                frameon=False,
            )
            _fix_cjk_math(leg.get_texts())
            wpx = leg.get_window_extent(renderer).width / fig.dpi
            if wpx <= w_in * 0.98 or ncol == 1:
                break
            leg.remove()
            ncol -= 1
        h_leg = leg.get_window_extent(renderer).height / fig.dpi

    pad, gap = 0.10, 0.14
    letter_h = 19.0 * s / 72.0
    top = (letter_h + 0.18) if letters else 0.12
    h_in = h0_in + pad + (h_foot + gap if foot else 0.0) + (h_leg + gap if leg else 0.0) + top
    fig.set_size_inches(w_in, h_in)
    y = pad
    if foot:
        foot.set_y(y / h_in)
        y += h_foot + gap
    if leg:
        leg.set_bbox_to_anchor((0.5, y / h_in), transform=fig.transFigure)
        y += h_leg + gap
    h_pad = 2.8 if (letters and n_rows > 1) else 1.6
    fig.tight_layout(rect=(0.0, y / h_in, 1.0, 1.0 - top / h_in), w_pad=2.2, h_pad=h_pad)
    if letters:
        fig.canvas.draw()
        renderer = fig.canvas.get_renderer()
        inv = fig.transFigure.inverted()
        boxes = [ax.get_tightbbox(renderer).transformed(inv) for ax in axes]
        row_top: dict[float, float] = {}
        for ax, bb in zip(axes, boxes):
            key = round(ax.get_position().y1, 3)
            row_top[key] = max(row_top.get(key, 0.0), bb.y1)
        for k, (ax, bb) in enumerate(zip(axes, boxes)):
            y1 = row_top[round(ax.get_position().y1, 3)]
            fig.text(bb.x0, y1 + 0.06 / h_in, LETTERS[k], fontsize=19.0 * s, va="bottom", ha="left")


def apply_limits(axes, opts: dict, x: bool = True, y: bool = True) -> None:
    for ax in axes:
        if x and (opts.get("xmin") is not None or opts.get("xmax") is not None):
            ax.set_xlim(left=opts.get("xmin"), right=opts.get("xmax"))
        if y and (opts.get("ymin") is not None or opts.get("ymax") is not None):
            ax.set_ylim(bottom=opts.get("ymin"), top=opts.get("ymax"))


def line_kw(s: Series, opts: dict, lw: float | None = None) -> dict:
    return dict(
        color=s.color,
        ls=LINESTYLES.get(s.linestyle, "-"),
        lw=lw if lw is not None else float(opts["line_width"]),
    )


def marker_kw(s: Series, opts: dict, n_pts: int) -> dict:
    if n_pts > 150:
        ms, lw, ls = 3.0, 0.0, "none"
    elif n_pts > 40:
        ms, lw, ls = 4.5, 1.2, LINESTYLES.get(s.linestyle, "-")
    else:
        ms, lw, ls = 6.5, float(opts["line_width"]) * 0.8, LINESTYLES.get(s.linestyle, "-")
    filled = s.linestyle == "solid"
    return dict(
        color=s.color,
        ls=ls,
        lw=lw,
        marker="o",
        ms=ms,
        mec=s.color,
        mfc=s.color if filled else "white",
        mew=1.5,
    )


def legend_line(s: Series, opts: dict) -> Line2D:
    return Line2D([], [], **line_kw(s, opts))


def legend_marker(s: Series, opts: dict) -> Line2D:
    return Line2D([], [], **marker_kw(s, opts, 10))


def tint(color: str, f: float) -> str:
    """将颜色与白色按比例 ``f`` 混合（``f=1`` 原色，``f->0`` 变浅）。"""
    from matplotlib.colors import to_hex, to_rgb

    c = np.asarray(to_rgb(color), dtype=np.float64)
    return to_hex(1.0 - (1.0 - c) * f)


def cycle_styles(n: int) -> list[tuple[str, float]]:
    """同图叠加多圈多电池时，<=4 圈用线型区分，超过 4 圈用同色由浅到深区分。"""
    if n <= len(CYCLE_LS):
        return [(ls, 1.0) for ls in CYCLE_LS[:n]]
    return [("-", 0.28 + 0.72 * k / (n - 1)) for k in range(n)]


def overlay_legend(use: Sequence[Series], cycles: Sequence[int], opts: dict):
    styles = cycle_styles(len(cycles))
    lw = float(opts["line_width"])
    handles, labels = [], []
    if len(use) > 1 or len(cycles) == 1:
        handles += [Line2D([], [], color=s.color, lw=lw) for s in use]
        labels += [rich(s.label) for s in use]
    if len(cycles) > 1:
        base = use[0].color if len(use) == 1 else "#3a3a3a"
        pairs = list(zip(cycles, styles))
        if len(pairs) > 6:
            pairs = [pairs[0], pairs[-1]]
        handles += [Line2D([], [], color=tint(base, f), ls=ls, lw=lw) for _, (ls, f) in pairs]
        labels += [cycle_title(opts, c) for c, _ in pairs]
    return handles, labels


def _kinds(show: str) -> tuple[str, ...]:
    mapping = {"both": (CHARGE, DISCHARGE), "charge": (CHARGE,), "discharge": (DISCHARGE,)}
    if show not in mapping:
        raise ValueError(f"不支持的充放电显示选项：{show!r}")
    return mapping[show]


def _share_y(axes) -> None:
    """同组电压子图统一 y 轴范围（忽略完全无曲线的空白轴）。"""
    non_empty = [ax for ax in axes if ax.lines]
    if len(non_empty) < 2:
        return
    lo = min(ax.get_ylim()[0] for ax in non_empty)
    hi = max(ax.get_ylim()[1] for ax in non_empty)
    for ax in non_empty:
        ax.set_ylim(lo, hi)


# ------------------------------------------------------------------ 图表 1：充放电曲线
def fig_profiles(series: Sequence[Series], opts: dict) -> FigureResult:
    notes: list[str] = []
    warnings: list[str] = []
    panels: list[dict] = []
    cycles = parse_cycles(opts["p_cycles"])
    if not cycles:
        cycles = [1]
        _add_warning(notes, warnings, "没有输入有效圈数，已画第 1 圈")
    kinds = _kinds(opts["p_show"])
    facs: dict[int, float] = {}
    for s in series:
        f, err = cap_factor(s, opts)
        if err:
            _add_warning(notes, warnings, err)
        elif f is not None:
            facs[id(s)] = f
    use = [s for s in series if id(s) in facs]
    if use:
        cycles = keep_cycles_with_data(cycles, [s.cell for s in use], notes, warnings)

    by_cell = opts["p_arrange"] == "by_cell"
    overlay = opts["p_arrange"] == "all"
    cells_p: list[Series] = []
    cyc_p: list[int] = []
    if overlay:
        n, allp = 1, []
    elif by_cell:
        cells_p, allp = select_panels(use, lambda x: "cell:" + x.cell.path, lambda x: x.label, opts, notes)
        n = len(cells_p)
    else:
        cyc_p, allp = select_panels(cycles, lambda c: f"cycle:{c}", lambda c: cycle_title(opts, c), opts, notes)
        n = len(cyc_p)

    fig, axes, rows, cols = new_figure(max(n, 1), opts)
    try:
        xl, yl = cap_label(opts), T(opts, "Voltage (V)", "电压 (V)")
        handles, labels = [], []
        colors = ramp(len(cycles))
        missing: list[str] = []

        if not use or not cycles:
            _draw_empty_placeholder(axes[0], opts)
        elif overlay:
            ax = axes[0]
            pdata = {"title": T(opts, "All cells", "所有电池"), "xlabel": xl, "ylabel": yl, "curves": []}
            for s in use:
                for c, (ls, f) in zip(cycles, cycle_styles(len(cycles))):
                    got = False
                    for k in kinds:
                        pr = A.profile(s.cell, c, k)
                        if pr is None:
                            continue
                        got = True
                        q_full = pr[0] * facs[id(s)]
                        q, v = A.decimate(q_full, pr[1])
                        ax.plot(q, v, color=tint(s.color, f), ls=ls, lw=float(opts["line_width"]))
                        pdata["curves"].append((f"{s.label} | cycle {c} {k}", q_full, pr[1]))
                    if not got:
                        missing.append(f"{s.label} 第 {c} 圈")
            panels.append(pdata)
            handles, labels = overlay_legend(use, cycles, opts)
            if len(cycles) > len(CYCLE_LS):
                notes.append(f"{len(cycles)} 圈用同一颜色由浅到深区分（第 {cycles[0]} 圈最浅）")
        elif by_cell:
            for ax, s in zip(axes, cells_p):
                pdata = {"title": s.label, "xlabel": xl, "ylabel": yl, "curves": []}
                for c, col in zip(cycles, colors):
                    got = False
                    for k in kinds:
                        pr = A.profile(s.cell, c, k)
                        if pr is None:
                            continue
                        got = True
                        q_full = pr[0] * facs[id(s)]
                        q, v = A.decimate(q_full, pr[1])
                        ax.plot(q, v, color=col, lw=float(opts["line_width"]), ls="-")
                        pdata["curves"].append((f"{s.label} | cycle {c} {k}", q_full, pr[1]))
                    if not got:
                        missing.append(f"{s.label} 第 {c} 圈")
                ax.set_title(rich(s.label), fontsize=13.5 * float(opts["font_size"]) / 14.0)
                panels.append(pdata)
            handles = [Line2D([], [], color=col, lw=float(opts["line_width"])) for col in colors]
            labels = [cycle_title(opts, c) for c in cycles]
        else:
            for ax, c in zip(axes, cyc_p):
                pdata = {"title": cycle_title(opts, c), "xlabel": xl, "ylabel": yl, "curves": []}
                for s in use:
                    got = False
                    for k in kinds:
                        pr = A.profile(s.cell, c, k)
                        if pr is None:
                            continue
                        got = True
                        q_full = pr[0] * facs[id(s)]
                        q, v = A.decimate(q_full, pr[1])
                        ax.plot(q, v, **line_kw(s, opts))
                        pdata["curves"].append((f"{s.label} | {k}", q_full, pr[1]))
                    if not got:
                        missing.append(f"{s.label} 第 {c} 圈")
                ax.set_title(cycle_title(opts, c))
                panels.append(pdata)
            handles = [legend_line(s, opts) for s in use]
            labels = [rich(s.label) for s in use]

        for ax in axes:
            ax.set_xlabel(xl)
        for k, ax in enumerate(axes):
            if k % cols == 0:
                ax.set_ylabel(yl)
        _share_y(axes)
        apply_limits(axes, opts)
        if missing:
            _add_warning(
                notes,
                warnings,
                "没有数据：" + "、".join(missing[:8]) + (" 等" if len(missing) > 8 else ""),
            )
        finalize(fig, axes, handles, labels, opts, rows)
        return FigureResult(fig, panels, notes, warnings, rc(opts["font_size"], opts.get("_cjk", False)), allp)
    except Exception:
        fig.clear()
        raise


# ------------------------------------------------------------------ 图表 2：循环性能
def fig_cycling(series: Sequence[Series], opts: dict) -> FigureResult:
    notes: list[str] = []
    warnings: list[str] = []
    panels: list[dict] = []
    metrics = [m for m in opts["c_metrics"] if m in METRICS] or ["dchg_cap"]
    metrics, allp = select_panels(
        metrics,
        lambda m: "metric:" + m,
        lambda m: T(opts, METRICS[m][0], METRICS[m][1]),
        opts,
        notes,
    )
    fig, axes, rows, cols = new_figure(len(metrics), opts)
    try:
        cfrom, cto = opts.get("c_from"), opts.get("c_to")
        dropped: list[str] = []
        capfac: dict[int, float | None] = {}
        need_cap = any(METRICS[m][2] for m in metrics)
        for s in series:
            f, err = cap_factor(s, opts)
            if err and need_cap:
                _add_warning(notes, warnings, err)
            capfac[id(s)] = f

        xl = T(opts, "Cycle number", "循环圈数")
        for ax, m in zip(axes, metrics):
            en, zh, is_cap = METRICS[m]
            if is_cap:
                yl = cap_label(opts, en)
            elif m == "retention":
                yl = T(opts, "Capacity retention (%)", "容量保持率 (%)")
            else:
                yl = T(opts, en, zh)
            pdata = {"title": T(opts, en, zh), "xlabel": xl, "ylabel": yl, "curves": []}
            for s in series:
                tab = s.table(opts["ce_mode"])
                if tab and not tab[-1]["complete"] and not opts.get("include_last"):
                    if m == metrics[0]:
                        dropped.append(f"{s.label} 第 {tab[-1]['cycle']} 圈")
                    tab = tab[:-1]
                if cfrom is not None:
                    tab = [r for r in tab if r["cycle"] >= int(cfrom)]
                if cto is not None:
                    tab = [r for r in tab if r["cycle"] <= int(cto)]
                if is_cap and capfac[id(s)] is None:
                    continue
                xs, ys = [], []
                qref, _ = ref_capacity(s, opts) if m == "retention" else (None, None)
                for r in tab:
                    if m == "dchg_cap":
                        v = r["dchg_mAh"] * capfac[id(s)]
                    elif m == "chg_cap":
                        v = r["chg_mAh"] * capfac[id(s)]
                    elif m == "retention":
                        v = 100.0 * r["dchg_mAh"] / qref if qref else float("nan")
                    else:
                        v = r[m]
                    if v is not None and np.isfinite(v):
                        xs.append(r["cycle"])
                        ys.append(float(v))
                if xs:
                    ax.plot(xs, ys, **marker_kw(s, opts, len(xs)))
                pdata["curves"].append((s.label, np.asarray(xs, dtype=np.float64), np.asarray(ys, dtype=np.float64)))
            if m == "CE":
                ax.axhline(100.0, color="black", lw=1.0, ls=(0, (3, 2)), zorder=0)
            ax.set_ylabel(yl)
            ax.set_xlabel(xl)
            ax.xaxis.set_major_locator(MaxNLocator(integer=True, nbins=8, steps=[1, 2, 5, 10]))
            panels.append(pdata)

        if dropped:
            notes.append("已去掉可能未完成的最后一圈：" + "、".join(dropped) + "（可勾选保留末圈）")
        apply_limits(axes, opts)
        handles = [legend_marker(s, opts) for s in series]
        labels = [rich(s.label) for s in series]
        finalize(fig, axes, handles, labels, opts, rows)
        return FigureResult(fig, panels, notes, warnings, rc(opts["font_size"], opts.get("_cjk", False)), allp)
    except Exception:
        fig.clear()
        raise


# ------------------------------------------------------------------ 图表 3：电压–时间
def vt_segments(cell: CellData, cycles: Sequence[int], zero: str, split: bool = False):
    """提取单个电池的电压–时间片段：``([(cycles, point_indices, t0_s)], missing_cycles)``。"""
    if not cycles:
        return [(None, np.arange(len(cell.t)), 0.0)], []
    pts = {c: A.cycle_points(cell, c) for c in cycles}
    missing = [c for c in cycles if pts[c] is None]
    have = [c for c in cycles if pts[c] is not None]
    if not have:
        return [], missing
    t_first = float(cell.t[pts[min(have)][0]]) if zero == "first" else 0.0
    if zero == "cycle" or split:
        return [
            ([c], pts[c], float(cell.t[pts[c][0]]) if zero == "cycle" else t_first)
            for c in have
        ], missing
    pieces = []
    for c in sorted(have):
        idx = pts[c]
        if pieces and pieces[-1][1][-1] + 1 == idx[0]:
            pieces[-1] = (pieces[-1][0] + [c], np.r_[pieces[-1][1], idx], t_first)
        else:
            pieces.append(([c], idx, t_first))
    return pieces, missing


def _cycles_name(cs) -> str:
    if not cs:
        return ""
    return f"cycle {cs[0]}" if len(cs) == 1 else f"cycles {cs[0]}–{cs[-1]}"


def fig_vt(series: Sequence[Series], opts: dict) -> FigureResult:
    notes: list[str] = []
    warnings: list[str] = []
    panels: list[dict] = []
    cycles = parse_cycles(opts.get("t_cycles"))
    if cycles:
        kept = keep_cycles_with_data(cycles, [s.cell for s in series], notes, warnings)
        if kept:
            cycles = kept
    zero = opts.get("t_zero", "cycle") if cycles else "test"
    if zero not in T_ZERO:
        zero = "cycle"
    arrange = opts["t_arrange"]
    if arrange == "by_cycle" and not cycles:
        arrange = "overlay"
        notes.append("“每圈一个子图”要先填圈数；现在画的是整个测试")
    u = opts["t_unit"]
    if u not in TIME_DIV:
        raise ValueError(f"不支持的时间单位：{u!r}，可选 s / min / h / d。")
    div = TIME_DIV[u]
    xl = T(opts, f"Time ({u})", f"时间 ({u})")
    yl = T(opts, "Voltage (V)", "电压 (V)")
    split = arrange == "by_cycle"
    joined = zero != "cycle" and not split
    lw = float(opts["line_width"]) * (0.6 if (not cycles or (joined and len(cycles) > 5)) else 1.0)
    state = {"thinned": False}
    missing: list[str] = []

    pieces = {}
    for s in series:
        ps, miss = vt_segments(s.cell, cycles, zero, split)
        pieces[id(s)] = ps
        missing += [f"{s.label} 第 {c} 圈" for c in miss]
    use = [s for s in series if pieces[id(s)]]
    got = {c for s in use for cs, _, _ in pieces[id(s)] for c in (cs or [])}
    present = [c for c in cycles if c in got]

    def xy(s: Series, idx: np.ndarray, t0: float, n_pieces: int):
        x = (s.cell.t[idx] - t0) / div
        limit = 8000 if n_pieces <= 1 else max(1500, 8000 // n_pieces)
        if len(x) > limit:
            state["thinned"] = True
        return A.decimate(x, s.cell.V[idx], max_pts=limit)

    def curve_name(s: Series, cs) -> str:
        return f"{s.label} | {_cycles_name(cs)}" if cs else s.label

    handles, labels = [], []
    if arrange == "by_cycle":
        cyc_p, allp = select_panels(present or cycles, lambda c: f"cycle:{c}", lambda c: cycle_title(opts, c), opts, notes)
        fig, axes, rows, cols = new_figure(max(len(cyc_p), 1), opts)
    elif arrange == "by_cell":
        cells_p, allp = select_panels(
            use or list(series),
            lambda x: "cell:" + x.cell.path,
            lambda x: x.label,
            opts,
            notes,
        )
        fig, axes, rows, cols = new_figure(max(len(cells_p), 1), opts)
    else:
        allp = []
        fig, axes, rows, cols = new_figure(1, opts)

    try:
        if not use:
            _draw_empty_placeholder(axes[0], opts)
        elif arrange == "by_cycle":
            for ax, c in zip(axes, cyc_p):
                pdata = {"title": cycle_title(opts, c), "xlabel": xl, "ylabel": yl, "curves": []}
                for s in use:
                    for cs, idx, t0 in pieces[id(s)]:
                        if cs == [c]:
                            xd, yd = xy(s, idx, t0, 1)
                            ax.plot(xd, yd, **line_kw(s, opts, lw=lw))
                            pdata["curves"].append((s.label, xd, yd))
                ax.set_title(cycle_title(opts, c))
                panels.append(pdata)
            handles = [legend_line(s, opts) for s in use]
            labels = [rich(s.label) for s in use]
        elif arrange == "by_cell":
            several = zero == "cycle" and len(present) > 1
            colors = dict(zip(present, ramp(len(present)))) if several else {}
            for ax, s in zip(axes, cells_p):
                pdata = {"title": s.label, "xlabel": xl, "ylabel": yl, "curves": []}
                ps = pieces.get(id(s), [])
                for cs, idx, t0 in ps:
                    xd, yd = xy(s, idx, t0, len(ps))
                    kw = line_kw(s, opts, lw=lw)
                    kw["ls"] = "-"
                    if several:
                        kw["color"] = colors[cs[0]]
                    ax.plot(xd, yd, **kw)
                    pdata["curves"].append((curve_name(s, cs), xd, yd))
                ax.set_title(rich(s.label), fontsize=13.5 * float(opts["font_size"]) / 14.0)
                panels.append(pdata)
            if several:
                handles = [Line2D([], [], color=colors[c], lw=lw) for c in present]
                labels = [cycle_title(opts, c) for c in present]
        else:
            ax = axes[0]
            title = cycle_title(opts, cycles[0]) if len(cycles) == 1 else ""
            pdata = {"title": title, "xlabel": xl, "ylabel": yl, "curves": []}
            several = zero == "cycle" and len(present) > 1
            styles = dict(zip(present, cycle_styles(len(present)))) if several else {}
            for s in use:
                ps = pieces[id(s)]
                for cs, idx, t0 in ps:
                    xd, yd = xy(s, idx, t0, len(ps))
                    kw = line_kw(s, opts, lw=lw)
                    if several:
                        ls, f = styles[cs[0]]
                        kw.update(color=tint(s.color, f), ls=ls)
                    ax.plot(xd, yd, **kw)
                    pdata["curves"].append((curve_name(s, cs), xd, yd))
            if title:
                ax.set_title(title)
            panels.append(pdata)
            if several:
                handles, labels = overlay_legend(use, present, opts)
                if len(present) > len(CYCLE_LS):
                    notes.append(f"{len(present)} 圈用同一颜色由浅到深区分（第 {present[0]} 圈最浅）")
            else:
                handles = [legend_line(s, opts) for s in use]
                labels = [rich(s.label) for s in use]

        for k, ax in enumerate(axes):
            ax.set_xlabel(xl)
            if k % cols == 0:
                ax.set_ylabel(yl)
        if arrange == "by_cycle":
            _share_y(axes)
        apply_limits(axes, opts)
        finalize(fig, axes, handles, labels, opts, rows)
        if cycles:
            notes.append(
                {
                    "cycle": "横轴从每圈的第一个数据点开始计时（含该圈的静置）",
                    "first": "横轴从所选第一圈开始计时",
                    "test": "横轴是从测试开始算起的时间",
                }[zero]
            )
        if missing:
            _add_warning(
                notes,
                warnings,
                "没有数据：" + "、".join(missing[:8]) + (" 等" if len(missing) > 8 else ""),
            )
        if state["thinned"]:
            notes.append("电压–时间图为显示做了抽稀（保留尖峰与转折）；导出数据同为抽稀后的点")
        return FigureResult(fig, panels, notes, warnings, rc(opts["font_size"], opts.get("_cjk", False)), allp)
    except Exception:
        fig.clear()
        raise


# ------------------------------------------------------------------ 图表 4：dQ/dV
def dqdv_label(opts: dict) -> str:
    u = _norm_cap_unit(opts.get("cap_unit", "mAh"))
    unit = {
        "mAh": "mAh V$^{-1}$",
        "mAh/g": "mAh g$^{-1}$ V$^{-1}$",
        "mAh/cm2": "mAh cm$^{-2}$ V$^{-1}$",
        "%": "% V$^{-1}$",
    }[u]
    return f"dQ/dV ({unit})"


def fig_dqdv(series: Sequence[Series], opts: dict) -> FigureResult:
    notes: list[str] = []
    warnings: list[str] = []
    panels: list[dict] = []
    cycles = parse_cycles(opts["d_cycles"])
    if not cycles:
        cycles = [2]
        _add_warning(notes, warnings, "没有输入有效圈数，已画第 2 圈")
    kinds = _kinds(opts["d_show"])
    facs: dict[int, float] = {}
    for s in series:
        f, err = cap_factor(s, opts)
        if err:
            _add_warning(notes, warnings, err)
        elif f is not None:
            facs[id(s)] = f
    use = [s for s in series if id(s) in facs]
    if use:
        cycles = keep_cycles_with_data(cycles, [s.cell for s in use], notes, warnings)

    by_cell = opts["d_arrange"] == "by_cell"
    overlay = opts["d_arrange"] == "all"
    cells_p: list[Series] = []
    cyc_p: list[int] = []
    if overlay:
        n, allp = 1, []
    elif by_cell:
        cells_p, allp = select_panels(use, lambda x: "cell:" + x.cell.path, lambda x: x.label, opts, notes)
        n = len(cells_p)
    else:
        cyc_p, allp = select_panels(cycles, lambda c: f"cycle:{c}", lambda c: cycle_title(opts, c), opts, notes)
        n = len(cyc_p)

    fig, axes, rows, cols = new_figure(max(n, 1), opts)
    try:
        xl, yl = T(opts, "Voltage (V)", "电压 (V)"), dqdv_label(opts)
        dv = max(float(opts["d_dv_mV"]), 0.1) / 1000.0
        sm = int(opts["d_smooth"])
        colors = ramp(len(cycles))
        missing: list[str] = []
        handles, labels = [], []

        def curve(s: Series, c: int, k: str):
            x, y = A.dqdv(s.cell, c, k, dv=dv, smooth=sm, scale=facs[id(s)])
            return (x, y) if len(x) else None

        if not use or not cycles:
            _draw_empty_placeholder(axes[0], opts)
        elif overlay:
            ax = axes[0]
            pdata = {"title": T(opts, "All cells", "所有电池"), "xlabel": xl, "ylabel": yl, "curves": []}
            for s in use:
                for c, (ls, f) in zip(cycles, cycle_styles(len(cycles))):
                    got = False
                    for k in kinds:
                        r = curve(s, c, k)
                        if r:
                            got = True
                            ax.plot(r[0], r[1], color=tint(s.color, f), ls=ls, lw=float(opts["line_width"]) * 0.8)
                            pdata["curves"].append((f"{s.label} | cycle {c} {k}", r[0], r[1]))
                    if not got:
                        missing.append(f"{s.label} 第 {c} 圈")
            panels.append(pdata)
            handles, labels = overlay_legend(use, cycles, opts)
            if len(cycles) > len(CYCLE_LS):
                notes.append(f"{len(cycles)} 圈用同一颜色由浅到深区分（第 {cycles[0]} 圈最浅）")
        elif by_cell:
            for ax, s in zip(axes, cells_p):
                pdata = {"title": s.label, "xlabel": xl, "ylabel": yl, "curves": []}
                for c, col in zip(cycles, colors):
                    got = False
                    for k in kinds:
                        r = curve(s, c, k)
                        if r:
                            got = True
                            ax.plot(r[0], r[1], color=col, lw=float(opts["line_width"]) * 0.8)
                            pdata["curves"].append((f"{s.label} | cycle {c} {k}", r[0], r[1]))
                    if not got:
                        missing.append(f"{s.label} 第 {c} 圈")
                ax.set_title(rich(s.label), fontsize=13.5 * float(opts["font_size"]) / 14.0)
                panels.append(pdata)
            handles = [Line2D([], [], color=col, lw=float(opts["line_width"])) for col in colors]
            labels = [cycle_title(opts, c) for c in cycles]
        else:
            for ax, c in zip(axes, cyc_p):
                pdata = {"title": cycle_title(opts, c), "xlabel": xl, "ylabel": yl, "curves": []}
                for s in use:
                    got = False
                    for k in kinds:
                        r = curve(s, c, k)
                        if r:
                            got = True
                            ax.plot(r[0], r[1], **line_kw(s, opts, lw=float(opts["line_width"]) * 0.8))
                            pdata["curves"].append((f"{s.label} | {k}", r[0], r[1]))
                    if not got:
                        missing.append(f"{s.label} 第 {c} 圈")
                ax.set_title(cycle_title(opts, c))
                panels.append(pdata)
            handles = [legend_line(s, opts) for s in use]
            labels = [rich(s.label) for s in use]

        for ax in axes:
            ax.axhline(0.0, color="#999999", lw=0.8, zorder=0)
            ax.set_xlabel(xl)
        for k, ax in enumerate(axes):
            if k % cols == 0:
                ax.set_ylabel(yl)
        apply_limits(axes, opts)
        if missing:
            _add_warning(
                notes,
                warnings,
                "没有数据：" + "、".join(missing[:8]) + (" 等" if len(missing) > 8 else ""),
            )
        notes.append(f"dQ/dV：每 {float(opts['d_dv_mV']):g} mV 取点差分，{sm} 点滑动平均；放电为负值")
        finalize(fig, axes, handles, labels, opts, rows)
        return FigureResult(fig, panels, notes, warnings, rc(opts["font_size"], opts.get("_cjk", False)), allp)
    except Exception:
        fig.clear()
        raise


BUILDERS = {
    "profiles": fig_profiles,
    "cycling": fig_cycling,
    "vt": fig_vt,
    "dqdv": fig_dqdv,
}


def build(kind: str, series: Sequence[Series], opts: dict | None = None) -> FigureResult:
    """统一图表构建入口（线程安全、零 pyplot）。"""
    if kind not in BUILDERS:
        raise ValueError(f"不支持的图表类型：{kind!r}，可选 {tuple(BUILDERS)}。")
    o = dict(DEFAULTS)
    if opts:
        o.update(opts)
    o["cap_unit"] = _norm_cap_unit(o.get("cap_unit", "mAh"))
    cjk = o["lang"] == "zh" or has_cjk(o.get("footnote")) or any(has_cjk(s.label) for s in series)
    o["_cjk"] = cjk
    style_rc = rc(o["font_size"], cjk)

    with apply_style(style_rc):
        if not series:
            fig = Figure(figsize=(float(o["panel_w_cm"]) * CM, float(o["panel_h_cm"]) * CM))
            FigureCanvasAgg(fig)
            msg = "请先添加数据文件"
            return FigureResult(fig, [], [msg], [msg], style_rc, [], [], cjk)
        skipped_summary: list[str] = []
        active_series = list(series)
        if kind != "cycling":
            waveform = [s for s in series if not s.cell.info.get("summary_only")]
            skipped_summary = [s.label for s in series if s.cell.info.get("summary_only")]
            if not waveform:
                warn_rc = rc(o["font_size"], True)
                with apply_style(warn_rc):
                    fig = Figure(figsize=(float(o["panel_w_cm"]) * CM, float(o["panel_h_cm"]) * CM))
                    FigureCanvasAgg(fig)
                    ax = fig.add_subplot(111)
                    ax.axis("off")
                    msg = "所选旧版 JSON 仅含逐圈汇总，不支持该类波形图，请切换到「循环性能」图。"
                    ax.text(0.5, 0.5, msg, ha="center", va="center", fontsize=11, color="#5B6B82", wrap=True)
                return FigureResult(fig, [], [msg], [msg], warn_rc, [], [ax], True)
            active_series = waveform
        res = BUILDERS[kind](active_series, o)

    res.axes = [ax for ax in res.fig.axes if ax.get_visible()]
    res.cjk = cjk
    if skipped_summary:
        msg = f"已跳过仅含循环汇总的旧版 JSON：{'、'.join(skipped_summary)}"
        if msg not in res.warnings:
            res.warnings.append(msg)
    for s in series:
        for w in getattr(s.cell, "warnings", ()):
            text = f"{s.label}：{w}"
            if text not in res.warnings:
                res.warnings.append(text)
    return res


def rich_plain(text: str | None) -> str:
    """去除 mathtext 标记，返回菜单/表格可用的纯文本。"""
    return plain(text)


def panel_text(panel: dict) -> str:
    """将单个子图曲线转为制表符分隔文本（可直接粘贴至 Excel / Origin）。"""
    def num(v) -> str:
        val = float(v)
        return f"{val:.7g}" if math.isfinite(val) else ""

    cols: list[list[str]] = []
    for name, x, y in panel["curves"]:
        cols.append([plain(name), plain(panel["xlabel"])] + [num(v) for v in x])
        cols.append([plain(name), plain(panel["ylabel"])] + [num(v) for v in y])
    if not cols:
        return ""
    n = max(len(c) for c in cols)
    return "\n".join("\t".join(c[r] if r < len(c) else "" for c in cols) for r in range(n)) + "\n"


def vector_rc(res: FigureResult, path: str | os.PathLike[str]) -> dict:
    """结合 FigureResult 的中英文状态返回导出目标格式的字体安全 rcParams。"""
    return _style_vector_rc(res.rc, os.fspath(path), cjk=res.cjk)


def render_png(res: FigureResult, dpi: float = 150) -> bytes:
    """将图表渲染为 PNG 字节流（线程安全，自动释放临时缓冲区）。"""
    if res._closed:
        raise ValueError("图表对象已关闭，无法渲染 PNG。")
    buf = io.BytesIO()
    try:
        with apply_style(res.rc):
            res.fig.savefig(buf, format="png", dpi=dpi)
        return buf.getvalue()
    finally:
        buf.close()


def save(res: FigureResult, path: str | os.PathLike[str], dpi: int = 300) -> Path:
    """原子保存图表至 ``.png`` / ``.svg`` / ``.pdf`` / ``.eps`` / ``.tif`` / ``.tiff``。

    通过同目录临时文件写入并 ``os.replace`` 替换目标文件，异常失败时不残留半成品，
    亦不破坏已存在的同名目标文件。
    """
    if res._closed:
        raise ValueError("图表对象已关闭，无法保存。")
    target = Path(path)
    ext = target.suffix.lower()
    fmt = SUPPORTED_SAVE_FORMATS.get(ext)
    if fmt is None:
        raise ValueError(
            f"不支持的图像保存格式：{ext or '(无扩展名)'}，仅支持 "
            f"{' / '.join(SUPPORTED_SAVE_FORMATS)}。"
        )
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=target.parent,
            prefix=".plot_",
            suffix=ext,
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
        with apply_style(vector_rc(res, target)):
            res.fig.savefig(tmp_path, format=fmt, dpi=dpi)
        os.replace(tmp_path, target)
        tmp_path = None
        return target
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)
