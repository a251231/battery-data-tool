"""曲线作图控制器：异步读取 .cex/.ndax、防竞态渲染预览与一键复制/保存/导出。"""
from __future__ import annotations

import io
import math
from pathlib import Path
import queue
import threading
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

from PIL import Image, ImageTk

import battery_extract
import plot_export
import plot_figures
from cell_model import expand_plot_paths
from plot_figures import FIG_TYPES, Series
from plot_style import LINESTYLE_LABELS, PALETTE, PALETTE_NAMES
from plot_textfmt import shorten_names as shorten_label_names
from plot_view import (
    CE_CHOICES,
    CYCLING_METRIC_ITEMS,
    LANG_CHOICES,
    PROFILE_ARRANGE_CHOICES,
    SHOW_CHOICES,
    T_ZERO_CHOICES,
    VT_ARRANGE_CHOICES,
    build_plot_view,
)
from ui_common import MUTED

MAX_FILES = 10

_LANG_MAP = dict(LANG_CHOICES)
_CE_MAP = dict(CE_CHOICES)
_PROFILE_ARRANGE_MAP = dict(PROFILE_ARRANGE_CHOICES)
_SHOW_MAP = dict(SHOW_CHOICES)
_VT_ARRANGE_MAP = dict(VT_ARRANGE_CHOICES)
_T_ZERO_MAP = dict(T_ZERO_CHOICES)
_NAME_TO_COLOR = dict(zip(PALETTE_NAMES, PALETTE))
_COLOR_TO_NAME = dict(zip(PALETTE, PALETTE_NAMES))
_LS_LABEL_TO_KEY = {label: key for key, label in LINESTYLE_LABELS.items()}
_RESAMPLE = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)


def _suggest_profile_cycles(cycles: list[int]) -> str:
    if not cycles:
        return "1"
    if len(cycles) == 1:
        return str(cycles[0])
    if len(cycles) <= 3:
        if cycles == list(range(cycles[0], cycles[-1] + 1)):
            return f"{cycles[0]}-{cycles[-1]}"
        return ", ".join(str(c) for c in cycles)
    if 1 in cycles and 2 in cycles and 5 in cycles:
        return "1, 2, 5"
    picks = [cycles[0], cycles[1], cycles[-1]]
    seen: list[int] = []
    for c in picks:
        if c not in seen:
            seen.append(c)
    return ", ".join(str(c) for c in seen)


def _suggest_dqdv_cycles(cycles: list[int]) -> str:
    if not cycles:
        return "1"
    return "2" if 2 in cycles else str(cycles[0])


class PlotPanel(ttk.Frame):
    """独立曲线作图工作区，所有文件解析与 Matplotlib 渲染均在后台线程完成。"""

    def __init__(self, parent, app, preferences):
        super().__init__(parent)
        self.app = app
        self.preferences = preferences
        self.series: list[Series] = []
        self.events: queue.Queue = queue.Queue()
        self.busy = False

        self._loading_count = 0
        self._rendering = False
        self._pending_paths: set[Path] = set()
        self._clear_gen = 0
        self.render_seq = 0
        self.last_result = None
        self.last_png: bytes | None = None
        self._last_render_series: list[Series] = []
        self._last_render_opts: dict = {}
        self._pil_image: Image.Image | None = None
        self._photo_image: ImageTk.PhotoImage | None = None
        self._selected_index: int | None = None
        self._syncing_selection = False
        self._p_cycles_user_edited = False
        self._d_cycles_user_edited = False
        self._cap_unit_user_edited = False
        self._poll_id = None
        self._render_after_id = None
        self._edit_after_id = None
        self._resize_after_id = None
        self._destroyed = False

        build_plot_view(self)
        self._draw_preview()
        self.bind("<Destroy>", self._on_destroy, add="+")
        self._poll_id = self.after(80, self.poll)

    # ------------------------------ 生命周期与忙态 ------------------------------

    def _cancel_after(self, attr: str) -> None:
        token = getattr(self, attr, None)
        if token is not None:
            setattr(self, attr, None)
            try:
                self.after_cancel(token)
            except tk.TclError:
                pass

    def _close_last_result(self) -> None:
        res, self.last_result = self.last_result, None
        if res is not None:
            try:
                res.close()
            except Exception:
                pass

    def _drain_event_results(self) -> None:
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            res = event.get("result") if isinstance(event, dict) else None
            if res is not None:
                try:
                    res.close()
                except Exception:
                    pass

    def cleanup(self) -> None:
        if self._destroyed:
            return
        self._destroyed = True
        self.render_seq += 1
        self._clear_gen += 1
        for attr in ("_poll_id", "_render_after_id", "_edit_after_id", "_resize_after_id"):
            self._cancel_after(attr)
        self._close_last_result()
        self._drain_event_results()
        self.last_png = None
        self._pil_image = None
        self._photo_image = None

    def _on_destroy(self, event) -> None:
        if event.widget is self:
            self.cleanup()

    def _update_busy(self) -> None:
        working = bool(self._loading_count > 0 or self._rendering)
        self.busy = working
        if working:
            self.progress.grid()
            self.progress.start(14)
        else:
            self.progress.stop()
            self.progress.grid_remove()
        self._update_buttons()

    def _update_buttons(self) -> None:
        has_series = bool(self.series)
        has_selection = bool(self.file_list.selection())
        has_result = self.last_result is not None and not self.busy
        self.clear_button.configure(state="normal" if has_series else "disabled")
        self.remove_button.configure(state="normal" if has_selection else "disabled")
        self.shorten_button.configure(state="normal" if has_series else "disabled")
        export_state = "normal" if has_result else "disabled"
        self.copy_button.configure(state=export_state)
        self.save_button.configure(state=export_state)
        self.export_button.configure(state=export_state)
        self.count_text.set(f"{len(self.series)} / {MAX_FILES} 个文件")

    # ------------------------------ 文件导入与管理 ------------------------------

    def _default_dir(self, key: str = "battery_input") -> str | None:
        return self.preferences.initial_directory(key)

    def _remember_dir(self, **kwargs) -> None:
        try:
            self.preferences.remember(**kwargs)
        except (OSError, ValueError):
            pass

    def choose_files(self) -> None:
        selected = filedialog.askopenfilenames(
            parent=self.winfo_toplevel(),
            title="添加作图文件（最多 10 个）",
            initialdir=self._default_dir("battery_input"),
            filetypes=[
                ("电池文件与导出 JSON", "*.cex *.ndax *.json"),
                ("导出的 JSON 记录", "*.json"),
                ("蓝电 CEX", "*.cex"),
                ("新威 NDAX", "*.ndax"),
            ],
        )
        if not selected:
            return
        self._remember_dir(battery_input=Path(selected[0]).parent)
        self.add_paths(selected)

    def import_from_battery(self) -> None:
        files = list(getattr(self.app, "files", ()))
        if not files:
            self.status.set("电池文件提取列表中还没有文件，请先添加文件。")
            return
        tree = getattr(self.app, "tree", None)
        selected = tree.selection() if tree is not None else ()
        if selected:
            chosen = [files[int(iid)] for iid in selected if int(iid) < len(files)]
        else:
            chosen = files
        if not chosen:
            self.status.set("电池文件提取列表中没有可导入的文件。")
            return
        self.add_paths(chosen)

    def _next_color(self) -> str:
        used = {s.color for s in self.series}
        for color in PALETTE:
            if color not in used:
                return color
        return PALETTE[len(self.series) % len(PALETTE)]

    def add_paths(self, paths) -> int:
        recursive = bool(getattr(self.app, "recursive", None) and self.app.recursive.get())
        try:
            collected = expand_plot_paths([Path(p) for p in paths], recursive)
        except (OSError, ValueError) as exc:
            self.detail.set(f"无法读取所选路径：{exc}")
            return 0
        if not collected:
            self.detail.set("未找到支持的作图文件（.cex / .ndax / 导出的 .json）。")
            return 0

        existing = {Path(s.cell.path).resolve() for s in self.series} | self._pending_paths
        fresh = [p.resolve() for p in collected if p.resolve() not in existing]
        if not fresh:
            self.status.set("所选文件已在作图列表中，重复文件已自动忽略。")
            return 0

        remaining = MAX_FILES - len(self.series) - len(self._pending_paths)
        if remaining <= 0:
            self.status.set(f"最多同时对比 {MAX_FILES} 个文件，请先移除部分曲线再添加。")
            return 0

        truncated = len(fresh) > remaining
        batch = fresh[:remaining]
        gen = self._clear_gen
        self._pending_paths.update(batch)
        self._loading_count += 1
        self._update_busy()
        self.status.set(f"正在读取 {len(batch)} 个文件…")
        if truncated:
            self.detail.set(f"最多同时对比 {MAX_FILES} 个文件，已仅加载前 {len(batch)} 个。")

        def work():
            loaded = []
            errors = []
            for path in batch:
                try:
                    cell = battery_extract.read_cell(path)
                    loaded.append((path, cell))
                except Exception as exc:
                    errors.append((path.name, str(exc)))
            self.events.put({"type": "loaded", "gen": gen, "paths": batch, "loaded": loaded, "errors": errors})

        threading.Thread(target=work, daemon=True).start()
        return len(batch)

    def _refresh_smart_defaults(self) -> None:
        if not self.series:
            return
        all_cycles = sorted({c for s in self.series for c in s.cell.cycles})
        if all_cycles:
            if not self._p_cycles_user_edited:
                self.p_cycles_var.set(_suggest_profile_cycles(all_cycles))
            if not self._d_cycles_user_edited:
                self.d_cycles_var.set(_suggest_dqdv_cycles(all_cycles))
        if not self._cap_unit_user_edited:
            has_mass = any(s.mass_mg and s.mass_mg > 0 for s in self.series)
            self.cap_unit_var.set("mAh/g" if has_mass else "mAh")

    def _format_series_row(self, s: Series) -> tuple[str, str, str]:
        mass_txt = f"{s.mass_mg:.6g}" if (s.mass_mg and s.mass_mg > 0) else "—"
        cname = _COLOR_TO_NAME.get(s.color, s.color)
        ls_label = LINESTYLE_LABELS.get(s.linestyle, "实线")
        return (s.label, mass_txt, f"{cname} · {ls_label}")

    def _rebuild_file_list(self, select_index: int | None = None) -> None:
        self._syncing_selection = True
        try:
            self.file_list.delete(*self.file_list.get_children())
            for idx, s in enumerate(self.series):
                self.file_list.insert("", "end", iid=str(idx), values=self._format_series_row(s))
            if self.series:
                self.empty_hint.place_forget()
                target = select_index if (select_index is not None and 0 <= select_index < len(self.series)) else 0
                self.file_list.selection_set(str(target))
                self.file_list.focus(str(target))
                self._selected_index = target
                self._load_editor_for(target)
            else:
                self.empty_hint.place(relx=0.5, rely=0.62, anchor="center")
                self._selected_index = None
                self._load_editor_for(None)
        finally:
            self._syncing_selection = False
        self._update_buttons()

    def _set_editor_state(self, enabled: bool) -> None:
        entry_state = "normal" if enabled else "disabled"
        combo_state = "readonly" if enabled else "disabled"
        self.label_entry.configure(state=entry_state)
        self.mass_entry.configure(state=entry_state)
        self.color_box.configure(state=combo_state)
        self.ls_box.configure(state=combo_state)

    def _load_editor_for(self, index: int | None) -> None:
        if index is None or not (0 <= index < len(self.series)):
            self.edit_label_var.set("")
            self.edit_mass_var.set("")
            self.edit_color_var.set(PALETTE_NAMES[0])
            self.edit_ls_var.set(LINESTYLE_LABELS["solid"])
            self.color_swatch.configure(background="#DCE5F2")
            self._set_editor_state(False)
            return
        s = self.series[index]
        self._set_editor_state(True)
        self.edit_label_var.set(s.label)
        self.edit_mass_var.set(f"{s.mass_mg:.6g}" if (s.mass_mg and s.mass_mg > 0) else "")
        self.edit_color_var.set(_COLOR_TO_NAME.get(s.color, PALETTE_NAMES[0]))
        self.edit_ls_var.set(LINESTYLE_LABELS.get(s.linestyle, LINESTYLE_LABELS["solid"]))
        self.color_swatch.configure(background=s.color)

    def on_select_series(self, _event=None) -> None:
        if self._syncing_selection:
            return
        sel = self.file_list.selection()
        new_index = int(sel[0]) if sel and int(sel[0]) < len(self.series) else None
        if self._selected_index is not None and self._selected_index != new_index:
            self._cancel_after("_edit_after_id")
            self._commit_edits(self._selected_index, silent=True)
        self._selected_index = new_index
        self._load_editor_for(new_index)
        self._update_buttons()

    def schedule_edit_apply(self, delay_ms: int = 320) -> None:
        self._cancel_after("_edit_after_id")
        self._edit_after_id = self.after(delay_ms, lambda: self.apply_selected_edits(silent=True))

    def _commit_edits(self, index: int | None, *, silent: bool = False) -> bool:
        if index is None or not (0 <= index < len(self.series)):
            return False
        s = self.series[index]
        changed = False

        new_label = self.edit_label_var.get().strip()
        if new_label and new_label != s.label:
            s.label = new_label
            changed = True

        raw_mass = self.edit_mass_var.get().strip()
        if raw_mass == "":
            fallback_mass = s.cell.mass_mg
            if s.mass_mg != fallback_mass:
                s.mass_mg = fallback_mass
                changed = True
        else:
            try:
                val = float(raw_mass)
                if not math.isfinite(val) or val <= 0:
                    raise ValueError("must be positive")
                if s.mass_mg is None or abs(s.mass_mg - val) > 1e-12:
                    s.mass_mg = val
                    changed = True
            except ValueError:
                if not silent:
                    self.detail.set("活性质量需为正数（mg），留空则按文件内值或无质量。")

        new_color = _NAME_TO_COLOR.get(self.edit_color_var.get(), s.color)
        if new_color != s.color:
            s.color = new_color
            changed = True
        self.color_swatch.configure(background=s.color)

        new_ls = _LS_LABEL_TO_KEY.get(self.edit_ls_var.get(), s.linestyle)
        if new_ls != s.linestyle:
            s.linestyle = new_ls
            changed = True

        if changed:
            iid = str(index)
            if self.file_list.exists(iid):
                self.file_list.item(iid, values=self._format_series_row(s))
        return changed

    def apply_selected_edits(self, *, silent: bool = False) -> bool:
        self._cancel_after("_edit_after_id")
        changed = self._commit_edits(self._selected_index, silent=silent)
        if changed:
            self.request_render()
        return changed

    def shorten_names(self) -> None:
        if not self.series:
            return
        self.apply_selected_edits(silent=True)
        current = [s.label for s in self.series]
        shortened = shorten_label_names(current)
        if shortened == current:
            self.status.set("当前曲线名称已最精简（或精简后会重名）。")
            return
        for idx, (s, name) in enumerate(zip(self.series, shortened)):
            s.label = name
            iid = str(idx)
            if self.file_list.exists(iid):
                self.file_list.item(iid, values=self._format_series_row(s))
        self._load_editor_for(self._selected_index)
        self.status.set("已精简曲线名称。")
        self.request_render()

    def remove_selected(self) -> None:
        sel = self.file_list.selection()
        if not sel:
            return
        remove_idx = {int(iid) for iid in sel}
        self._cancel_after("_edit_after_id")
        self.series = [s for idx, s in enumerate(self.series) if idx not in remove_idx]
        if not self.series:
            self.clear()
            return
        next_idx = min(min(remove_idx), len(self.series) - 1)
        self._rebuild_file_list(select_index=next_idx)
        self.request_render()

    def clear(self) -> None:
        self._clear_gen += 1
        self._pending_paths.clear()
        self._cancel_after("_render_after_id")
        self._cancel_after("_edit_after_id")
        self.render_seq += 1
        self._rendering = False
        self.series.clear()
        self._last_render_series = []
        self._last_render_opts = {}
        self._p_cycles_user_edited = False
        self._d_cycles_user_edited = False
        self._cap_unit_user_edited = False
        self._close_last_result()
        self.last_png = None
        self._pil_image = None
        self._photo_image = None
        self._rebuild_file_list(select_index=None)
        self._draw_preview()
        self.detail.set("")
        self.status.set("就绪 · 添加或拖入 .cex / .ndax / 导出 .json 开始作图")
        self._update_busy()

    # ------------------------------ 参数与图表切换 ------------------------------

    def set_kind(self, kind: str) -> None:
        if kind not in FIG_TYPES:
            return
        self.kind_var.set(kind)
        for k, btn in self.kind_buttons.items():
            btn.configure(style="PlotTabActive.TButton" if k == kind else "PlotTab.TButton")
        for k, frame in self.param_frames.items():
            if k == kind:
                frame.grid(row=3, column=0, sticky="ew")
            else:
                frame.grid_remove()
        if self.series:
            self.request_render()

    def on_cap_unit_changed(self, _event=None) -> None:
        self._cap_unit_user_edited = True
        self.request_render()

    def on_cycles_edited(self, kind: str) -> None:
        if kind == "profiles":
            self._p_cycles_user_edited = True
        elif kind == "dqdv":
            self._d_cycles_user_edited = True
        self.schedule_render()

    def collect_options(self) -> dict:
        metrics = [m for m, _ in CYCLING_METRIC_ITEMS if self.metric_vars[m].get()]
        if not metrics:
            metrics = ["dchg_cap"]
        try:
            dv_mv = float(self.d_dv_var.get().strip())
            if not math.isfinite(dv_mv) or dv_mv <= 0:
                dv_mv = 5.0
        except ValueError:
            dv_mv = 5.0
        try:
            smooth = int(float(self.d_smooth_var.get().strip()))
            if smooth < 1:
                smooth = 1
        except ValueError:
            smooth = 5

        return {
            "lang": _LANG_MAP.get(self.lang_var.get(), "en"),
            "cap_unit": self.cap_unit_var.get() or "mAh/g",
            "ce_mode": _CE_MAP.get(self.ce_mode_var.get(), "dchg/chg"),
            "include_last": bool(self.include_last_var.get()),
            "p_cycles": self.p_cycles_var.get().strip(),
            "p_arrange": _PROFILE_ARRANGE_MAP.get(self.p_arrange_var.get(), "by_cycle"),
            "p_show": _SHOW_MAP.get(self.p_show_var.get(), "both"),
            "c_metrics": metrics,
            "t_cycles": self.t_cycles_var.get().strip(),
            "t_unit": self.t_unit_var.get() or "h",
            "t_arrange": _VT_ARRANGE_MAP.get(self.t_arrange_var.get(), "overlay"),
            "t_zero": _T_ZERO_MAP.get(self.t_zero_var.get(), "cycle"),
            "d_cycles": self.d_cycles_var.get().strip(),
            "d_show": _SHOW_MAP.get(self.d_show_var.get(), "both"),
            "d_arrange": _PROFILE_ARRANGE_MAP.get(self.d_arrange_var.get(), "by_cycle"),
            "d_dv_mV": dv_mv,
            "d_smooth": smooth,
        }

    # ------------------------------ 后台异步渲染与轮询 ------------------------------

    def schedule_render(self, delay_ms: int = 200) -> None:
        self._cancel_after("_render_after_id")
        if not self.series:
            return
        self._render_after_id = self.after(delay_ms, self.request_render)

    def _snapshot_series(self) -> list[Series]:
        snaps: list[Series] = []
        for s in self.series:
            snap = Series(
                cell=s.cell,
                label=s.label,
                color=s.color,
                linestyle=s.linestyle,
                mass_mg=s.mass_mg,
                area_cm2=s.area_cm2,
                _tables=dict(s._tables),
            )
            snaps.append(snap)
        return snaps

    def request_render(self) -> None:
        self._cancel_after("_render_after_id")
        if self._destroyed:
            return
        if not self.series:
            self.render_seq += 1
            self._rendering = False
            self._close_last_result()
            self.last_png = None
            self._pil_image = None
            self._photo_image = None
            self._draw_preview()
            self._update_busy()
            return

        self.render_seq += 1
        seq = self.render_seq
        kind = self.kind_var.get()
        opts = self.collect_options()
        series_snap = self._snapshot_series()
        self._rendering = True
        self._update_busy()
        self.status.set(f"正在绘制{FIG_TYPES.get(kind, '图表')}…")

        def work():
            res = None
            try:
                res = plot_figures.build(kind, series_snap, opts)
                png = plot_figures.render_png(res, dpi=150)
                self.events.put(
                    {
                        "type": "rendered",
                        "seq": seq,
                        "result": res,
                        "png": png,
                        "kind": kind,
                        "opts": opts,
                        "series": series_snap,
                    }
                )
                res = None
            except Exception as exc:
                if res is not None:
                    try:
                        res.close()
                    except Exception:
                        pass
                self.events.put({"type": "render_error", "seq": seq, "error": str(exc)})

        threading.Thread(target=work, daemon=True).start()

    def poll(self) -> None:
        self._poll_id = None
        if self._destroyed:
            return
        try:
            while True:
                event = self.events.get_nowait()
                etype = event.get("type")
                if etype == "loaded":
                    self._handle_loaded(event)
                elif etype == "rendered":
                    self._handle_rendered(event)
                elif etype == "render_error":
                    self._handle_render_error(event)
        except queue.Empty:
            pass
        except tk.TclError:
            return
        if not self._destroyed:
            try:
                if self.winfo_exists():
                    self._poll_id = self.after(80, self.poll)
            except tk.TclError:
                pass

    def _handle_loaded(self, event: dict) -> None:
        self._loading_count = max(0, self._loading_count - 1)
        for p in event["paths"]:
            self._pending_paths.discard(p)
        if event["gen"] != self._clear_gen:
            self._update_busy()
            return

        had_files = bool(self.series)
        added = 0
        existing = {Path(s.cell.path).resolve() for s in self.series}
        for path, cell in event["loaded"]:
            if len(self.series) >= MAX_FILES:
                break
            if path in existing:
                continue
            self.series.append(Series(cell=cell, color=self._next_color(), linestyle="solid"))
            existing.add(path)
            added += 1

        errors = event["errors"]
        if errors:
            summary = "；".join(f"{name}: {msg}" for name, msg in errors[:3])
            if len(errors) > 3:
                summary += f" 等 {len(errors)} 个文件读取失败"
            self.detail.set(summary)
        elif added and not self.detail.get().startswith("最多同时对比"):
            self.detail.set("")

        if added:
            if not had_files:
                self._refresh_smart_defaults()
            self._rebuild_file_list(select_index=len(self.series) - 1)
            if all(s.cell.info.get("summary_only") for s in self.series) and self.kind_var.get() != "cycling":
                self.set_kind("cycling")
            else:
                self.request_render()
        else:
            self._update_busy()
            if errors and not self.series:
                self.status.set("读取失败，请查看下方提示。")

    def _handle_rendered(self, event: dict) -> None:
        res = event["result"]
        if event["seq"] != self.render_seq or self._destroyed:
            try:
                res.close()
            except Exception:
                pass
            return

        self._close_last_result()
        self.last_result = res
        self.last_png = event["png"]
        self._last_render_series = event["series"]
        self._last_render_opts = event["opts"]
        self._rendering = False

        # 回填已计算的 cycle_table 缓存，避免后续切换参数重复聚合
        by_path = {s.cell.path: s._tables for s in event["series"]}
        for s in self.series:
            cached = by_path.get(s.cell.path)
            if cached:
                s._tables.update(cached)

        try:
            with Image.open(io.BytesIO(self.last_png)) as im:
                self._pil_image = im.copy()
        except Exception as exc:
            self._pil_image = None
            self.detail.set(f"预览图解码失败：{exc}")

        self._draw_preview()
        kind_label = FIG_TYPES.get(event["kind"], "图表")
        n_panels = len(res.panels)
        self.status.set(f"已绘制{kind_label} · {len(self.series)} 条曲线 · {max(n_panels, 1)} 个子图")
        hints = res.warnings or res.notes
        if hints:
            self.detail.set("；".join(hints[:3]))
        else:
            self.detail.set("")
        self._update_busy()

    def _handle_render_error(self, event: dict) -> None:
        if event["seq"] != self.render_seq or self._destroyed:
            return
        self._rendering = False
        self.status.set("绘图失败，请检查参数或文件数据。")
        self.detail.set(event["error"])
        self._update_busy()

    # ------------------------------ 画布自适应缩放 ------------------------------

    def on_canvas_resize(self, _event=None) -> None:
        self._cancel_after("_resize_after_id")
        self._resize_after_id = self.after(40, self._draw_preview)

    def _draw_preview(self) -> None:
        self._resize_after_id = None
        if self._destroyed:
            return
        canvas = self.preview_canvas
        try:
            cw = max(canvas.winfo_width(), 1)
            ch = max(canvas.winfo_height(), 1)
        except tk.TclError:
            return
        canvas.delete("all")

        if self._pil_image is None:
            text = "正在读取或绘制图表…" if self.busy else "添加或拖入 .cex / .ndax / 导出 .json 生成曲线"
            canvas.create_text(
                max(cw, 320) / 2,
                max(ch, 240) / 2,
                text=text,
                fill=MUTED,
                font=("Microsoft YaHei UI", 11),
                justify="center",
            )
            self._photo_image = None
            return

        avail_w = max(cw - 16, 120) if cw > 24 else 480
        avail_h = max(ch - 16, 90) if ch > 24 else 320
        iw, ih = self._pil_image.size
        scale = min(avail_w / max(iw, 1), avail_h / max(ih, 1), 1.25)
        tw = max(1, int(round(iw * scale)))
        th = max(1, int(round(ih * scale)))
        resized = self._pil_image if (tw == iw and th == ih) else self._pil_image.resize((tw, th), _RESAMPLE)
        self._photo_image = ImageTk.PhotoImage(resized, master=canvas)
        canvas.create_image(max(cw, tw) / 2, max(ch, th) / 2, image=self._photo_image, anchor="center")

    # ------------------------------ 三大一键导出 ------------------------------

    def copy_image(self) -> None:
        if self.busy or self.last_result is None:
            return
        try:
            png_300 = plot_figures.render_png(self.last_result, dpi=300)
            plot_export.copy_png_to_clipboard(png_300)
        except (OSError, ValueError, RuntimeError) as exc:
            self.detail.set(f"复制图片失败：{exc}")
            messagebox.showerror("复制失败", str(exc), parent=self.winfo_toplevel())
            return
        self.status.set("已复制高清图片到剪贴板，可直接粘贴到 PPT / Word")

    def save_image(self) -> None:
        if self.busy or self.last_result is None:
            return
        kind_name = FIG_TYPES.get(self.kind_var.get(), "科研曲线")
        target = filedialog.asksaveasfilename(
            parent=self.winfo_toplevel(),
            title="保存图片（300 dpi）",
            initialdir=self._default_dir("battery_output") or self._default_dir("battery_input"),
            initialfile=f"{kind_name}.png",
            defaultextension=".png",
            filetypes=[
                ("PNG 高清位图", "*.png"),
                ("SVG 矢量图", "*.svg"),
                ("PDF 矢量图", "*.pdf"),
                ("EPS 矢量图", "*.eps"),
                ("TIFF 位图", "*.tiff *.tif"),
            ],
        )
        if not target:
            return
        try:
            saved = plot_figures.save(self.last_result, target, dpi=300)
        except (OSError, ValueError, RuntimeError) as exc:
            self.detail.set(f"保存图片失败：{exc}")
            messagebox.showerror("保存失败", str(exc), parent=self.winfo_toplevel())
            return
        self._remember_dir(battery_output=saved.parent)
        self.status.set(f"已保存图片：{saved.name}")
        self.detail.set(str(saved))

    def export_data(self) -> None:
        if self.busy or self.last_result is None:
            return
        kind_name = FIG_TYPES.get(self.kind_var.get(), "科研曲线")
        target = filedialog.asksaveasfilename(
            parent=self.winfo_toplevel(),
            title="导出作图数据（Excel）",
            initialdir=self._default_dir("battery_output") or self._default_dir("battery_input"),
            initialfile=f"{kind_name}_作图数据.xlsx",
            defaultextension=".xlsx",
            filetypes=[("Excel 工作簿", "*.xlsx")],
        )
        if not target:
            return
        series = self._last_render_series or self.series
        opts = self._last_render_opts or self.collect_options()
        try:
            saved = plot_export.export_xlsx(target, self.last_result, series, opts)
        except (OSError, ValueError, RuntimeError) as exc:
            self.detail.set(f"导出数据失败：{exc}")
            messagebox.showerror("导出失败", str(exc), parent=self.winfo_toplevel())
            return
        self._remember_dir(battery_output=saved.parent)
        self.status.set(f"已导出作图数据：{saved.name}")
        self.detail.set(str(saved))
