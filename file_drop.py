"""Native file drops add inputs only; dropping never moves or starts a file."""
from pathlib import Path
import tkinter as tk

from neware_batch import collect_files
from text_batch import collect_text_files


def _is_busy(app):
    plot_panel = getattr(app, 'plot_panel', None)
    return bool(app.busy or app.text_panel.busy or (plot_panel and plot_panel.busy))


def receive_drop(app, data):
    # Tcl list parsing preserves spaces, Chinese, braces and multi-file drops.
    plot_panel = getattr(app, 'plot_panel', None)
    if _is_busy(app):
        app.status.set('正在处理，请完成后再拖入文件。')
        app.text_panel.status.set('正在处理，请完成后再拖入文件。')
        if plot_panel is not None:
            plot_panel.status.set('正在处理，请完成后再拖入文件。')
        return 'refuse_drop'
    try:
        paths = [Path(p) for p in app.root.tk.splitlist(data)]
        battery = collect_files(paths, app.recursive.get())
        text = collect_text_files(paths, app.text_panel.recursive.get())
        current = app.notebook.index('current')
        if not battery and not text:
            panel = app.text_panel if current == 2 else (plot_panel if current == 1 and plot_panel is not None else app)
            panel.detail.set('没有可添加的文件：支持 NDAX、CEX、TXT、CSV、TSV。')
            return 'refuse_drop'
        if current == 1 and plot_panel is not None and battery:
            plot_panel.add_paths(battery)
            if text:
                app.text_panel.add_paths(text)
            app.notebook.select(1)
            message = f'已向曲线作图添加 {len(battery)} 个电池文件' + (f'，向 TXT 转 Excel 添加 {len(text)} 个文本文件' if text else '') + '。'
            app.status.set(message)
            app.text_panel.status.set(message)
            return 'copy'
        if battery: app.add_paths(battery)
        if text: app.text_panel.add_paths(text)
        app.notebook.select(0 if battery else 2)
        message = f'已添加电池文件 {len(battery)} 个、文本文件 {len(text)} 个；重复文件自动忽略。'
        app.status.set(message); app.text_panel.status.set(message)
        return 'copy'
    except (OSError, ValueError, tk.TclError) as exc:
        app.detail.set(f'无法添加拖入的文件：{exc}')
        app.text_panel.detail.set(f'无法添加拖入的文件：{exc}')
        if plot_panel is not None:
            plot_panel.detail.set(f'无法添加拖入的文件：{exc}')
        return 'refuse_drop'


def register_drop(app):
    if not hasattr(app.root, 'drop_target_register'): return False
    from tkinterdnd2 import DND_FILES
    # Explicitly cover the lists and their empty-state labels as well as the
    # window, so dropping on a child control follows the same route.
    widgets = [app.root, app.tree, app.empty_hint, app.text_panel.tree, app.text_panel.empty_hint]
    plot_panel = getattr(app, 'plot_panel', None)
    if plot_panel is not None:
        widgets.extend([plot_panel, plot_panel.preview_canvas, plot_panel.file_list, plot_panel.empty_hint])
    def add_zone(widget):
        widgets.append(widget)
        for child in widget.winfo_children(): add_zone(child)
    zones = [app.drop_zone, app.text_panel.drop_zone]
    if plot_panel is not None:
        zones.append(plot_panel.drop_zone)
    for zone in zones: add_zone(zone)
    seen = set()
    for widget in widgets:
        if widget in seen: continue
        seen.add(widget)
        widget.drop_target_register(DND_FILES)
        widget.dnd_bind('<<Drop>>', lambda event: receive_drop(app, event.data))
        widget.dnd_bind('<<DropPosition>>', lambda event: 'refuse_drop' if _is_busy(app) else 'copy')
    return True
