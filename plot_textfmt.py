"""曲线名称清理、化学式上下标与数学文本格式化。

Adapted from GalvaPlot (MIT License; see THIRD_PARTY_NOTICES.md and
许可证/galvaplot-LICENSE.txt).

用户在界面中输入纯文本即可：
* ``AlCl_{3}`` -> AlCl₃（下标）
* ``Li^{+}`` -> Li⁺（上标）
* ``$...$`` 内的内容作为 Matplotlib mathtext 原样保留，非法公式自动转义防报错。
"""
from __future__ import annotations

import os
import re
import threading
from collections.abc import Sequence

_LAND_SUFFIX = re.compile(r"_\d{3}_\d+$")                # 蓝电通道后缀，如 _006_2
_NEWARE_SUFFIX = re.compile(r"_\d+-\d+-\d+-\d{14}$")     # 新威时间戳后缀
_SUB = re.compile(r"_\{([^{}$]*)\}")
_SUP = re.compile(r"\^\{([^{}$]*)\}")
_DATE = re.compile(r"^(19|20)\d{2}(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])$|^\d{4}[.-]\d{1,2}[.-]\d{1,2}$")
_MATH_LOCK = threading.Lock()


def default_name(path: str | os.PathLike[str]) -> str:
    """从文件路径提取简洁的默认样品名，去除常见设备通道与时间戳后缀。"""
    stem = os.path.splitext(os.path.basename(os.fspath(path)))[0]
    if stem.lower().endswith(".extracted"):
        stem = stem[:-len(".extracted")]
    return _NEWARE_SUFFIX.sub("", _LAND_SUFFIX.sub("", stem)) or stem


def shorten_names(names: Sequence[str]) -> list[str]:
    """去除日期片段及所有名称共有的非纯数字片段以缩短图例标签。

    按 '-'、'_' 和空格分词；纯数字片段不删（通常表示平行样编号）。
    若缩短后出现空名或重名，则原样返回输入列表。
    """
    raw = [str(n) for n in names]
    if not raw:
        return []
    parts = [re.split(r"([-_ ]+)", n) for n in raw]
    tok_sets = [{t.lower() for t in p[0::2] if t} for p in parts]
    common = set.intersection(*tok_sets) if len(raw) > 1 else set()
    out: list[str] = []
    for p in parts:
        keep: list[str] = []
        sep = ""
        for i, t in enumerate(p):
            if i % 2:
                sep = t
                continue
            if not t:
                continue
            drop = bool(_DATE.match(t)) or (t.lower() in common and not t.isdigit())
            if not drop:
                keep.append((sep if keep else "") + t)
            sep = ""
        out.append("".join(keep).strip("-_ "))
    if any(not o for o in out) or len(set(out)) < len(out):
        return list(raw)
    return out


def _esc(text: str) -> str:
    return text.replace(" ", r"\ ").replace("%", r"\%")


def _mathtext_ok(text: str) -> bool:
    try:
        from matplotlib.mathtext import MathTextParser

        with _MATH_LOCK:
            parser = MathTextParser("path")
            for seg in re.findall(r"\$([^$]+)\$", text):
                parser.parse(f"${seg}$")
        return True
    except Exception:
        return False


def rich(text: str | None) -> str:
    """将 ``_{...}``/``^{...}`` 化学式简写转为 Matplotlib mathtext，并安全转义非法 ``$``。"""
    if not text:
        return ""
    s = str(text)
    s = _SUB.sub(lambda m: "$_{\\mathrm{" + _esc(m.group(1)) + "}}$", s)
    s = _SUP.sub(lambda m: "$^{\\mathrm{" + _esc(m.group(1)) + "}}$", s)
    s = s.replace("$$", "")
    if "$" not in s:
        return s
    if s.count("$") % 2 or not _mathtext_ok(s):
        return s.replace("$", r"\$")
    return s


def plain(text: str | None) -> str:
    """移除 mathtext 标记，得到适合表格、菜单与 Excel 表头的纯文本。"""
    if not text:
        return ""
    return re.sub(r"\$|\\mathrm|[{}]", "", str(text)).replace("\\", "")
