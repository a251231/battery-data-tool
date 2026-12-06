"""科研作图配色、线型、字体探测、样式上下文与 PDF/SVG/EPS 字体安全策略。

Adapted from GalvaPlot (MIT License; see THIRD_PARTY_NOTICES.md and
许可证/galvaplot-LICENSE.txt).
"""
from __future__ import annotations

import logging
import threading
from functools import lru_cache

import matplotlib

logging.getLogger("matplotlib.font_manager").setLevel(logging.ERROR)
logging.getLogger("fontTools").setLevel(logging.ERROR)

# 10 色色盲友好期刊配色（OKLab ΔE 校验，首几槽贴近常见电化学期刊风格）
PALETTE: list[str] = [
    "#1a1a1a", "#2f5f9e", "#d7261e", "#e8890c", "#d660a0",
    "#9c5a2e", "#1fa3b5", "#7b4fa8", "#2e9a48", "#808080",
]
PALETTE_NAMES: list[str] = ["黑", "蓝", "红", "橙", "粉", "棕", "青", "紫", "绿", "灰"]

LINESTYLES: dict[str, str | tuple] = {
    "solid": "-",
    "dashed": (0, (4, 2.2)),
    "dotted": (0, (1, 1.6)),
    "dashdot": (0, (5, 2, 1.2, 2)),
}
LINESTYLE_LABELS: dict[str, str] = {
    "solid": "实线",
    "dashed": "虚线",
    "dotted": "点线",
    "dashdot": "点划线",
}

# 按圈数渐变着色时的单色系浅->深端点
RAMP_LIGHT = "#86a9d6"
RAMP_DARK = "#0b2347"

# 优先 Windows 常见字体（Arial + Microsoft YaHei），其余作为跨平台回退
_LATIN = ["Arial", "Helvetica", "Liberation Sans", "Arimo"]
_CJK = [
    "Microsoft YaHei", "SimHei", "PingFang SC", "Hiragino Sans GB", "Heiti SC",
    "STHeiti", "Noto Sans CJK SC", "Source Han Sans SC", "WenQuanYi Micro Hei",
    "Arial Unicode MS",
]

# 保护 matplotlib.rc_context 与字体探测缓存的模块级可重入锁，保障后台多线程绘图安全
STYLE_LOCK = threading.RLock()
_CFF_CACHE: dict[str, bool] = {}
_PS42_CACHE: dict[str, bool] = {}


@lru_cache(maxsize=1)
def font_families() -> list[str]:
    """返回按优先级排序的可用字体族列表（Windows 下优先 Arial + Microsoft YaHei）。"""
    from matplotlib import font_manager

    with STYLE_LOCK:
        have = {f.name for f in font_manager.fontManager.ttflist}
    latin = [f for f in _LATIN if f in have][:1]
    cjk = [f for f in _CJK if f in have]
    return latin + cjk + ["DejaVu Sans"]


def outline_is_cff(family: str) -> bool:
    """判断字体文件是否为 CFF (PostScript) 轮廓（不可作为 TrueType Type 42 嵌入 PDF/EPS）。"""
    with STYLE_LOCK:
        if family in _CFF_CACHE:
            return _CFF_CACHE[family]
        cff = False
        try:
            from fontTools.ttLib import TTFont
            from matplotlib import font_manager

            path = font_manager.findfont(
                font_manager.FontProperties(family=family),
                fallback_to_default=False,
            )
            kw = {"fontNumber": 0} if path.lower().endswith((".ttc", ".otc")) else {}
            with TTFont(path, lazy=True, **kw) as font:
                cff = "CFF " in font or "CFF2" in font
        except Exception:
            cff = False
        _CFF_CACHE[family] = cff
        return cff


def type42_ok_for_eps(family: str) -> bool:
    """判断字体是否满足 EPS 的 TrueType (Type 42) 嵌入条件（含 glyf 与命名 post 表）。"""
    with STYLE_LOCK:
        if family in _PS42_CACHE:
            return _PS42_CACHE[family]
        ok = False
        try:
            from fontTools.ttLib import TTFont
            from matplotlib import font_manager

            path = font_manager.findfont(
                font_manager.FontProperties(family=family),
                fallback_to_default=False,
            )
            kw = {"fontNumber": 0} if path.lower().endswith((".ttc", ".otc")) else {}
            with TTFont(path, lazy=True, **kw) as font:
                ok = "glyf" in font and "post" in font and font["post"].formatType in (1.0, 2.0)
        except Exception:
            ok = False
        _PS42_CACHE[family] = ok
        return ok


def cjk_family(families: list[str] | tuple[str, ...]) -> str | None:
    """返回字体族列表中首个可用的中文字体名称。"""
    return next((f for f in families if f in _CJK), None)


def has_cjk(text: object) -> bool:
    """检测文本中是否包含中日韩字符。"""
    return any(ord(ch) >= 0x2E80 for ch in str(text or ""))


def rc(font_size: float = 14.0, cjk: bool = False) -> dict:
    """构造单张科研图表的 rcParams 字典（不修改全局状态）。

    当 ``cjk=True`` 时将 mathtext 主字体切到中文字体，避免中文与上下标公式混排缺字。
    """
    s = float(font_size) / 14.0
    fam = list(font_families())
    latin = fam[0] if fam[0] != "DejaVu Sans" else None
    if cjk:
        cj = cjk_family(fam)
        if cj:
            latin = cj
    params: dict = {
        "font.family": fam,
        "font.size": 14.0 * s,
        "axes.labelsize": 15.0 * s,
        "axes.titlesize": 14.0 * s,
        "xtick.labelsize": 14.0 * s,
        "ytick.labelsize": 14.0 * s,
        "legend.fontsize": 12.5 * s,
        "axes.linewidth": 1.2,
        "axes.grid": False,
        "axes.unicode_minus": True,
        "axes.titlepad": 8.0,
        "xtick.direction": "in",
        "ytick.direction": "in",
        "xtick.major.size": 5.0,
        "ytick.major.size": 5.0,
        "xtick.minor.size": 2.8,
        "ytick.minor.size": 2.8,
        "xtick.major.width": 1.2,
        "ytick.major.width": 1.2,
        "xtick.minor.width": 1.0,
        "ytick.minor.width": 1.0,
        "xtick.major.pad": 6.0,
        "ytick.major.pad": 6.0,
        "xtick.minor.visible": True,
        "ytick.minor.visible": True,
        "legend.frameon": False,
        "legend.handlelength": 2.6,
        "lines.linewidth": 2.0,
        "savefig.facecolor": "white",
        "figure.facecolor": "white",
        "axes.facecolor": "white",
        "svg.fonttype": "path",
        "pdf.fonttype": 42,
        "ps.fonttype": 42,
    }
    if latin:
        params.update(
            {
                "mathtext.fontset": "custom",
                "mathtext.rm": latin,
                "mathtext.it": f"{latin}:italic",
                "mathtext.bf": f"{latin}:bold",
                "mathtext.sf": latin,
            }
        )
    else:
        params["mathtext.fontset"] = "dejavusans"
    return params


class StyleRC(dict):
    """既是标准 rcParams 字典，又可作为线程安全 ``with`` 上下文临时生效。"""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._ctx = None

    def __enter__(self) -> StyleRC:
        STYLE_LOCK.acquire()
        try:
            self._ctx = matplotlib.rc_context(self)
            self._ctx.__enter__()
            return self
        except Exception:
            self._ctx = None
            STYLE_LOCK.release()
            raise

    def __exit__(self, exc_type, exc_val, exc_tb) -> bool:
        try:
            if self._ctx is not None:
                return bool(self._ctx.__exit__(exc_type, exc_val, exc_tb))
            return False
        finally:
            self._ctx = None
            STYLE_LOCK.release()


def apply_style(
    rc_overrides: dict | None = None,
    *,
    font_size: float = 14.0,
    cjk: bool = False,
) -> StyleRC:
    """将默认期刊样式与可选自定义 ``rc`` 覆盖项合并，返回可作上下文使用的 StyleRC 字典。

    用法：
    * ``params = apply_style({"font.size": 12})`` -> 获取合并后的 rcParams 字典；
    * ``with apply_style(params): ...`` -> 在线程锁保护下临时应用，不污染全局状态。
    """
    base = rc(font_size=font_size, cjk=cjk)
    if rc_overrides:
        base.update(rc_overrides)
    return StyleRC(base)


def vector_rc(base_rc: dict, path: str, cjk: bool = False) -> dict:
    """根据导出格式调整 PDF/SVG/EPS 的字体嵌入策略，避免矢量图缺字或空白。"""
    params = dict(base_rc)
    low = str(path).lower()
    if low.endswith(".svg"):
        params["svg.fonttype"] = "path"
        return params
    if not low.endswith((".pdf", ".eps", ".ps")):
        return params

    fam = params.get("font.family") or []
    fam_list = list(fam) if isinstance(fam, (list, tuple)) else [fam]
    used = fam_list[:1]
    if cjk:
        cj = cjk_family(fam_list)
        if cj and cj not in used:
            used.append(cj)

    if low.endswith(".pdf"):
        if any(outline_is_cff(f) for f in used):
            params["pdf.fonttype"] = 3
            params["ps.fonttype"] = 3
    elif not all(type42_ok_for_eps(f) for f in used):
        params["ps.fonttype"] = 3
    return params


def ramp(n: int) -> list[str]:
    """生成 n 个由浅到深的单色系十六进制颜色。"""
    import numpy as np
    from matplotlib.colors import to_hex, to_rgb

    a = np.asarray(to_rgb(RAMP_LIGHT), dtype=np.float64)
    b = np.asarray(to_rgb(RAMP_DARK), dtype=np.float64)
    if n <= 1:
        return [to_hex(b)]
    return [to_hex(a + (b - a) * k / (n - 1)) for k in range(n)]
