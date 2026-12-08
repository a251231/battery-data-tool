"""曲线作图工作区视图：极简蓝白双栏卡片，左预览与曲线管理、右设置与导出。"""
from __future__ import annotations

import tkinter as tk
from tkinter import ttk

from plot_figures import PLOT_KINDS, T_ZERO
from plot_style import LINESTYLE_LABELS, PALETTE_NAMES
from ui_common import (
    BLUE,
    FIELD,
    INK,
    MUTED,
    WHITE,
    SettingsPanel,
    card,
    icon,
    inner,
    wrap_label,
)

CAP_UNITS = ("mAh/g", "mAh", "%")
LANG_CHOICES = (("English", "en"), ("中文", "zh"))
CE_CHOICES = (("放/充", "dchg/chg"), ("充/放", "chg/dchg"))
PROFILE_ARRANGE_CHOICES = (("按圈分子图", "by_cycle"), ("同图叠加", "all"), ("按电池分子图", "by_cell"))
SHOW_CHOICES = (("充 + 放", "both"), ("仅充电", "charge"), ("仅放电", "discharge"))
VT_ARRANGE_CHOICES = (("同图叠加", "overlay"), ("按电池分子图", "by_cell"), ("按圈分子图", "by_cycle"))
TIME_UNITS = ("h", "min", "s", "d")
T_ZERO_CHOICES = tuple((label, key) for key, label in T_ZERO.items())
CYCLING_METRIC_ITEMS = (
    ("dchg_cap", "放电容量"),
    ("CE", "库仑效率"),
    ("chg_cap", "充电容量"),
    ("retention", "容量保持率"),
    ("EE", "能量效率"),
    ("dV", "电压差 ΔV"),
    ("Vavg_dchg", "平均放电电压"),
    ("Vavg_chg", "平均充电电压"),
)


def _configure_plot_styles(root: tk.Misc) -> None:
    style = ttk.Style(root)
    style.configure(
        "Plot.Treeview",
        background=WHITE,
        fieldbackground=WHITE,
        foreground=INK,
        rowheight=28,
        borderwidth=0,
        relief="flat",
        font=("Microsoft YaHei UI", 10),
    )
    style.map(
        "Plot.Treeview",
        background=[("selected", "#DFECFF")],
        foreground=[("selected", INK)],
    )
    style.configure(
        "Plot.Treeview.Heading",
        background=FIELD,
        foreground="#4E6180",
        relief="flat",
        borderwidth=0,
        padding=(8, 5),
        font=("Microsoft YaHei UI", 10),
    )
    style.map("Plot.Treeview.Heading", background=[("active", "#E7F0FF")])
    for name, bg, fg, bold, pad in (
        ("PlotSmall.TButton", FIELD, BLUE, False, (10, 6)),
        ("PlotTab.TButton", FIELD, "#4B6081", False, (8, 8)),
        ("PlotTabActive.TButton", BLUE, WHITE, True, (8, 8)),
    ):
        style.configure(
            name,
            background=bg,
            foreground=fg,
            bordercolor=bg,
            lightcolor=bg,
            darkcolor=bg,
            borderwidth=0,
            relief="flat",
            padding=pad,
            focusthickness=0,
            font=("Microsoft YaHei UI", 10, "bold" if bold else "normal"),
            anchor="center",
        )
        hover = "#0B60E8" if bg == BLUE else "#E7F0FF"
        style.map(
            name,
            background=[("disabled", "#F0F3F8"), ("active", hover)],
            foreground=[("disabled", "#A1ADBE")],
            bordercolor=[("active", hover), ("!active", bg)],
            relief=[("pressed", "flat"), ("!pressed", "flat")],
        )
    style.configure("PlotCheck.TCheckbutton", background=WHITE, padding=(0, 4), font=("Microsoft YaHei UI", 10))
    style.map("PlotCheck.TCheckbutton", background=[("active", WHITE)])
    style.configure(
        "PlotSmall.TEntry",
        padding=(6, 5),
        borderwidth=0,
        relief="flat",
        fieldbackground=WHITE,
        bordercolor=WHITE,
        lightcolor=WHITE,
        darkcolor=WHITE,
    )
    style.configure(
        "PlotSmall.TCombobox",
        padding=(6, 5),
        borderwidth=0,
        relief="flat",
        background=WHITE,
        fieldbackground=WHITE,
        bordercolor=WHITE,
        lightcolor=WHITE,
        darkcolor=WHITE,
        arrowsize=12,
    )
    style.map(
        "PlotSmall.TCombobox",
        fieldbackground=[("readonly", WHITE), ("disabled", "#F0F3F8")],
        foreground=[("readonly", INK), ("disabled", "#A1ADBE")],
    )


def _compact_separator(parent: ttk.Frame, row: int) -> None:
    tk.Frame(parent, background="#EAF0F8", height=1).grid(row=row, column=0, sticky="ew", pady=12)


def build_plot_view(panel) -> None:
    _configure_plot_styles(panel)
    panel.columnconfigure(0, weight=1)
    panel.rowconfigure(0, weight=1)

    # ------------------------------ 左侧主卡片 ------------------------------
    main = card(panel)
    main.grid(row=0, column=0, sticky="nsew", padx=(0, 12))
    main.columnconfigure(0, weight=1)
    main.rowconfigure(3, weight=1)

    # 顶栏：标题 + 计数 + 导入入口
    header = inner(main)
    header.grid(row=0, column=0, sticky="ew", pady=(0, 12))
    ttk.Label(header, text="曲线作图", style="Title.TLabel").pack(side="left")
    panel.count_text = tk.StringVar(value="0 / 10 个文件")
    ttk.Label(header, textvariable=panel.count_text, style="CardHint.TLabel").pack(side="left", padx=(12, 0), pady=(6, 0))

    panel.add_button = ttk.Button(
        header,
        text="添加文件",
        image=icon(panel, "add", WHITE, 18),
        compound="left",
        command=panel.choose_files,
        style="Primary.TButton",
    )
    panel.add_button.pack(side="right")
    panel.import_button = ttk.Button(
        header,
        text="从提取列表导入",
        command=panel.import_from_battery,
    )
    panel.import_button.pack(side="right", padx=(0, 8))

    # 紧凑曲线管理与拖放卡片
    drop = ttk.Frame(main, style="Soft.TFrame", padding=(12, 10))
    drop.grid(row=1, column=0, sticky="ew")
    drop.columnconfigure(0, weight=1)
    panel.drop_zone = drop

    list_bar = ttk.Frame(drop, style="Soft.TFrame")
    list_bar.grid(row=0, column=0, sticky="ew", pady=(0, 6))
    ttk.Label(list_bar, text="曲线列表", style="SoftTitle.TLabel", font=("Microsoft YaHei UI", 11, "bold")).pack(side="left")
    panel.clear_button = ttk.Button(list_bar, text="清空", style="PlotSmall.TButton", command=panel.clear, state="disabled")
    panel.clear_button.pack(side="right")
    panel.remove_button = ttk.Button(
        list_bar,
        text="移除",
        image=icon(panel, "trash", "#70839E", 16),
        compound="left",
        style="PlotSmall.TButton",
        command=panel.remove_selected,
        state="disabled",
    )
    panel.remove_button.pack(side="right", padx=(0, 6))
    panel.shorten_button = ttk.Button(
        list_bar,
        text="精简名称",
        style="PlotSmall.TButton",
        command=panel.shorten_names,
        state="disabled",
    )
    panel.shorten_button.pack(side="right", padx=(0, 6))

    list_wrap = inner(drop)
    list_wrap.grid(row=1, column=0, sticky="ew")
    list_wrap.columnconfigure(0, weight=1)
    panel.file_list = ttk.Treeview(
        list_wrap,
        columns=("name", "mass", "style"),
        show="headings",
        height=3,
        selectmode="extended",
        style="Plot.Treeview",
    )
    panel.file_list.heading("name", text="曲线名称", anchor="w")
    panel.file_list.heading("mass", text="质量 (mg)", anchor="center")
    panel.file_list.heading("style", text="颜色 / 线型", anchor="center")
    panel.file_list.column("name", width=260, minwidth=140, anchor="w", stretch=True)
    panel.file_list.column("mass", width=92, minwidth=72, anchor="center", stretch=False)
    panel.file_list.column("style", width=118, minwidth=96, anchor="center", stretch=False)
    panel.file_list.grid(row=0, column=0, sticky="ew")

    list_scroll = ttk.Scrollbar(list_wrap, orient="vertical", command=panel.file_list.yview)

    def _sync_list_scroll(first, last):
        list_scroll.set(first, last)
        if float(first) <= 0 and float(last) >= 1:
            list_scroll.grid_remove()
        else:
            list_scroll.grid(row=0, column=1, sticky="ns")

    panel.file_list.configure(yscrollcommand=_sync_list_scroll)
    panel.file_list.bind("<<TreeviewSelect>>", panel.on_select_series)
    panel.file_list.bind("<Delete>", lambda _: panel.remove_selected())

    panel.empty_hint = ttk.Label(
        list_wrap,
        text="拖入 .cex / .ndax / 导出 .json，或点击上方添加（最多 10 个）",
        style="CardHint.TLabel",
        justify="center",
    )
    panel.empty_hint.place(relx=0.5, rely=0.62, anchor="center")

    # 行内选中曲线编辑条
    edit_bar = ttk.Frame(drop, style="Soft.TFrame")
    edit_bar.grid(row=2, column=0, sticky="ew", pady=(8, 0))
    edit_bar.columnconfigure(1, weight=1)

    panel.edit_label_var = tk.StringVar(value="")
    panel.edit_mass_var = tk.StringVar(value="")
    panel.edit_color_var = tk.StringVar(value=PALETTE_NAMES[0])
    panel.edit_ls_var = tk.StringVar(value=LINESTYLE_LABELS["solid"])

    ttk.Label(edit_bar, text="图例", style="SoftHint.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 6))
    panel.label_entry = ttk.Entry(edit_bar, textvariable=panel.edit_label_var, style="PlotSmall.TEntry", state="disabled")
    panel.label_entry.grid(row=0, column=1, sticky="ew", padx=(0, 10))
    panel.label_entry.bind("<Return>", lambda _: panel.apply_selected_edits())
    panel.label_entry.bind("<FocusOut>", lambda _: panel.apply_selected_edits())
    panel.label_entry.bind("<KeyRelease>", lambda _: panel.schedule_edit_apply())

    ttk.Label(edit_bar, text="质量(mg)", style="SoftHint.TLabel").grid(row=0, column=2, sticky="w", padx=(0, 6))
    panel.mass_entry = ttk.Entry(edit_bar, textvariable=panel.edit_mass_var, width=8, style="PlotSmall.TEntry", state="disabled")
    panel.mass_entry.grid(row=0, column=3, sticky="w", padx=(0, 10))
    panel.mass_entry.bind("<Return>", lambda _: panel.apply_selected_edits())
    panel.mass_entry.bind("<FocusOut>", lambda _: panel.apply_selected_edits())
    panel.mass_entry.bind("<KeyRelease>", lambda _: panel.schedule_edit_apply())

    panel.color_swatch = tk.Label(edit_bar, width=2, background="#1a1a1a", relief="flat", borderwidth=0)
    panel.color_swatch.grid(row=0, column=4, sticky="w", padx=(0, 4))
    panel.color_box = ttk.Combobox(
        edit_bar,
        textvariable=panel.edit_color_var,
        values=tuple(PALETTE_NAMES),
        state="disabled",
        width=4,
        style="PlotSmall.TCombobox",
    )
    panel.color_box.grid(row=0, column=5, sticky="w", padx=(0, 8))
    panel.color_box.bind("<<ComboboxSelected>>", lambda _: panel.apply_selected_edits())

    panel.ls_box = ttk.Combobox(
        edit_bar,
        textvariable=panel.edit_ls_var,
        values=tuple(LINESTYLE_LABELS.values()),
        state="disabled",
        width=6,
        style="PlotSmall.TCombobox",
    )
    panel.ls_box.grid(row=0, column=6, sticky="w")
    panel.ls_box.bind("<<ComboboxSelected>>", lambda _: panel.apply_selected_edits())

    # 细进度条（空闲时隐藏）
    panel.progress = ttk.Progressbar(main, mode="indeterminate")
    panel.progress.grid(row=2, column=0, sticky="ew", pady=(8, 0))
    panel.progress.grid_remove()

    # 高清交互预览画布区（占主体面积）
    panel.preview_canvas = tk.Canvas(
        main,
        background=WHITE,
        highlightthickness=1,
        highlightbackground="#E3ECF8",
        borderwidth=0,
        height=320,
    )
    panel.preview_canvas.grid(row=3, column=0, sticky="nsew", pady=(10, 0))
    panel.preview_canvas.bind("<Configure>", panel.on_canvas_resize)

    # 告警/附注 + 底部状态条
    panel.detail = tk.StringVar(value="")
    wrap_label(main, panel.detail).grid(row=4, column=0, sticky="ew", pady=(6, 0))

    status_bar = ttk.Frame(main, style="Soft.TFrame", padding=(14, 10))
    status_bar.grid(row=5, column=0, sticky="ew", pady=(10, 0))
    status_bar.columnconfigure(0, weight=1)
    panel.status = tk.StringVar(value="就绪 · 添加或拖入 .cex / .ndax / 导出 .json 开始作图")
    status_label = ttk.Label(status_bar, textvariable=panel.status, style="Soft.TLabel", wraplength=520, justify="left")
    status_label.grid(row=0, column=0, sticky="w")
    status_bar.bind("<Configure>", lambda e: status_label.configure(wraplength=max(200, e.width - 28)), add="+")

    # ------------------------------ 右侧设置栏 ------------------------------
    settings = SettingsPanel(panel, "作图设置")
    settings.grid(row=0, column=1, sticky="nsew")
    panel.settings_panel = settings
    body = settings.content

    # 图表类型 2x2 分段按钮
    kind_grid = inner(body)
    kind_grid.grid(row=0, column=0, sticky="ew", pady=(0, 12))
    kind_grid.columnconfigure(0, weight=1, uniform="kind")
    kind_grid.columnconfigure(1, weight=1, uniform="kind")
    panel.kind_var = tk.StringVar(value="profiles")
    panel.kind_buttons = {}
    for idx, (kind_key, kind_label) in enumerate(PLOT_KINDS):
        r, c = divmod(idx, 2)
        btn = ttk.Button(
            kind_grid,
            text=kind_label,
            style="PlotTabActive.TButton" if kind_key == "profiles" else "PlotTab.TButton",
            command=lambda k=kind_key: panel.set_kind(k),
        )
        btn.grid(row=r, column=c, sticky="ew", padx=(0, 6) if c == 0 else (0, 0), pady=(0, 6) if r == 0 else (0, 0))
        panel.kind_buttons[kind_key] = btn

    # 通用设置
    common = inner(body)
    common.grid(row=1, column=0, sticky="ew")
    common.columnconfigure(1, weight=1)

    panel.cap_unit_var = tk.StringVar(value="mAh/g")
    panel.lang_var = tk.StringVar(value=LANG_CHOICES[0][0])
    panel.ce_mode_var = tk.StringVar(value=CE_CHOICES[0][0])

    ttk.Label(common, text="容量单位", style="CardHint.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 10), pady=4)
    panel.cap_unit_box = ttk.Combobox(common, textvariable=panel.cap_unit_var, values=CAP_UNITS, state="readonly", width=15)
    panel.cap_unit_box.grid(row=0, column=1, sticky="ew", pady=4)
    panel.cap_unit_box.bind("<<ComboboxSelected>>", panel.on_cap_unit_changed)

    ttk.Label(common, text="图注语言", style="CardHint.TLabel").grid(row=1, column=0, sticky="w", padx=(0, 10), pady=4)
    panel.lang_box = ttk.Combobox(
        common,
        textvariable=panel.lang_var,
        values=tuple(label for label, _ in LANG_CHOICES),
        state="readonly",
        width=15,
    )
    panel.lang_box.grid(row=1, column=1, sticky="ew", pady=4)
    panel.lang_box.bind("<<ComboboxSelected>>", lambda _: panel.request_render())

    ttk.Label(common, text="效率口径", style="CardHint.TLabel").grid(row=2, column=0, sticky="w", padx=(0, 10), pady=4)
    panel.ce_mode_box = ttk.Combobox(
        common,
        textvariable=panel.ce_mode_var,
        values=tuple(label for label, _ in CE_CHOICES),
        state="readonly",
        width=15,
    )
    panel.ce_mode_box.grid(row=2, column=1, sticky="ew", pady=4)
    panel.ce_mode_box.bind("<<ComboboxSelected>>", lambda _: panel.request_render())

    _compact_separator(body, 2)

    # 动态参数区（4 选 1 显隐）
    panel.param_frames = {}

    # 1) profiles 充放电曲线
    pf = inner(body)
    pf.columnconfigure(1, weight=1)
    panel.p_cycles_var = tk.StringVar(value="1, 2, 5")
    panel.p_arrange_var = tk.StringVar(value=PROFILE_ARRANGE_CHOICES[0][0])
    panel.p_show_var = tk.StringVar(value=SHOW_CHOICES[0][0])

    ttk.Label(pf, text="圈数", style="CardHint.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 10), pady=4)
    panel.p_cycles_entry = ttk.Entry(pf, textvariable=panel.p_cycles_var, width=16)
    panel.p_cycles_entry.grid(row=0, column=1, sticky="ew", pady=4)
    panel.p_cycles_entry.bind("<KeyRelease>", lambda _: panel.on_cycles_edited("profiles"))
    panel.p_cycles_entry.bind("<Return>", lambda _: panel.request_render())
    panel.p_cycles_entry.bind("<FocusOut>", lambda _: panel.request_render())

    ttk.Label(pf, text="曲线布局", style="CardHint.TLabel").grid(row=1, column=0, sticky="w", padx=(0, 10), pady=4)
    panel.p_arrange_box = ttk.Combobox(
        pf,
        textvariable=panel.p_arrange_var,
        values=tuple(label for label, _ in PROFILE_ARRANGE_CHOICES),
        state="readonly",
        width=15,
    )
    panel.p_arrange_box.grid(row=1, column=1, sticky="ew", pady=4)
    panel.p_arrange_box.bind("<<ComboboxSelected>>", lambda _: panel.request_render())

    ttk.Label(pf, text="显示方向", style="CardHint.TLabel").grid(row=2, column=0, sticky="w", padx=(0, 10), pady=4)
    panel.p_show_box = ttk.Combobox(
        pf,
        textvariable=panel.p_show_var,
        values=tuple(label for label, _ in SHOW_CHOICES),
        state="readonly",
        width=15,
    )
    panel.p_show_box.grid(row=2, column=1, sticky="ew", pady=4)
    panel.p_show_box.bind("<<ComboboxSelected>>", lambda _: panel.request_render())
    panel.param_frames["profiles"] = pf

    # 2) cycling 循环性能
    cf = inner(body)
    cf.columnconfigure(0, weight=1)
    cf.columnconfigure(1, weight=1)
    ttk.Label(cf, text="展示指标", style="CardHint.TLabel").grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 4))
    panel.metric_vars = {}
    panel.metric_buttons = {}
    for idx, (mkey, mlabel) in enumerate(CYCLING_METRIC_ITEMS):
        var = tk.BooleanVar(value=mkey in ("dchg_cap", "CE"))
        panel.metric_vars[mkey] = var
        r, c = divmod(idx, 2)
        chk = ttk.Checkbutton(
            cf,
            text=mlabel,
            variable=var,
            style="PlotCheck.TCheckbutton",
            command=panel.request_render,
        )
        chk.grid(row=r + 1, column=c, sticky="w", padx=(0, 6) if c == 0 else (0, 0), pady=1)
        panel.metric_buttons[mkey] = chk
    panel.include_last_var = tk.BooleanVar(value=True)
    panel.include_last_box = ttk.Checkbutton(
        cf,
        text="保留末圈（防止倍率测试误删）",
        variable=panel.include_last_var,
        style="PlotCheck.TCheckbutton",
        command=panel.request_render,
    )
    panel.include_last_box.grid(row=5, column=0, columnspan=2, sticky="w", pady=(8, 0))
    panel.param_frames["cycling"] = cf

    # 3) vt 电压–时间
    vf = inner(body)
    vf.columnconfigure(1, weight=1)
    panel.t_cycles_var = tk.StringVar(value="")
    panel.t_unit_var = tk.StringVar(value="h")
    panel.t_arrange_var = tk.StringVar(value=VT_ARRANGE_CHOICES[0][0])
    panel.t_zero_var = tk.StringVar(value=T_ZERO_CHOICES[0][0])

    ttk.Label(vf, text="圈数(空=全程)", style="CardHint.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 10), pady=4)
    panel.t_cycles_entry = ttk.Entry(vf, textvariable=panel.t_cycles_var, width=14)
    panel.t_cycles_entry.grid(row=0, column=1, sticky="ew", pady=4)
    panel.t_cycles_entry.bind("<KeyRelease>", lambda _: panel.schedule_render())
    panel.t_cycles_entry.bind("<Return>", lambda _: panel.request_render())
    panel.t_cycles_entry.bind("<FocusOut>", lambda _: panel.request_render())

    ttk.Label(vf, text="时间单位", style="CardHint.TLabel").grid(row=1, column=0, sticky="w", padx=(0, 10), pady=4)
    panel.t_unit_box = ttk.Combobox(vf, textvariable=panel.t_unit_var, values=TIME_UNITS, state="readonly", width=14)
    panel.t_unit_box.grid(row=1, column=1, sticky="ew", pady=4)
    panel.t_unit_box.bind("<<ComboboxSelected>>", lambda _: panel.request_render())

    ttk.Label(vf, text="曲线布局", style="CardHint.TLabel").grid(row=2, column=0, sticky="w", padx=(0, 10), pady=4)
    panel.t_arrange_box = ttk.Combobox(
        vf,
        textvariable=panel.t_arrange_var,
        values=tuple(label for label, _ in VT_ARRANGE_CHOICES),
        state="readonly",
        width=14,
    )
    panel.t_arrange_box.grid(row=2, column=1, sticky="ew", pady=4)
    panel.t_arrange_box.bind("<<ComboboxSelected>>", lambda _: panel.request_render())

    ttk.Label(vf, text="计时起点", style="CardHint.TLabel").grid(row=3, column=0, sticky="w", padx=(0, 10), pady=4)
    panel.t_zero_box = ttk.Combobox(
        vf,
        textvariable=panel.t_zero_var,
        values=tuple(label for label, _ in T_ZERO_CHOICES),
        state="readonly",
        width=14,
    )
    panel.t_zero_box.grid(row=3, column=1, sticky="ew", pady=4)
    panel.t_zero_box.bind("<<ComboboxSelected>>", lambda _: panel.request_render())
    panel.param_frames["vt"] = vf

    # 4) dqdv dQ/dV 曲线
    df = inner(body)
    df.columnconfigure(1, weight=1)
    panel.d_cycles_var = tk.StringVar(value="2")
    panel.d_show_var = tk.StringVar(value=SHOW_CHOICES[0][0])
    panel.d_arrange_var = tk.StringVar(value=PROFILE_ARRANGE_CHOICES[0][0])
    panel.d_dv_var = tk.StringVar(value="5")
    panel.d_smooth_var = tk.StringVar(value="5")

    ttk.Label(df, text="圈数", style="CardHint.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 10), pady=4)
    panel.d_cycles_entry = ttk.Entry(df, textvariable=panel.d_cycles_var, width=15)
    panel.d_cycles_entry.grid(row=0, column=1, sticky="ew", pady=4)
    panel.d_cycles_entry.bind("<KeyRelease>", lambda _: panel.on_cycles_edited("dqdv"))
    panel.d_cycles_entry.bind("<Return>", lambda _: panel.request_render())
    panel.d_cycles_entry.bind("<FocusOut>", lambda _: panel.request_render())

    ttk.Label(df, text="显示方向", style="CardHint.TLabel").grid(row=1, column=0, sticky="w", padx=(0, 10), pady=4)
    panel.d_show_box = ttk.Combobox(
        df,
        textvariable=panel.d_show_var,
        values=tuple(label for label, _ in SHOW_CHOICES),
        state="readonly",
        width=15,
    )
    panel.d_show_box.grid(row=1, column=1, sticky="ew", pady=4)
    panel.d_show_box.bind("<<ComboboxSelected>>", lambda _: panel.request_render())

    ttk.Label(df, text="曲线布局", style="CardHint.TLabel").grid(row=2, column=0, sticky="w", padx=(0, 10), pady=4)
    panel.d_arrange_box = ttk.Combobox(
        df,
        textvariable=panel.d_arrange_var,
        values=tuple(label for label, _ in PROFILE_ARRANGE_CHOICES),
        state="readonly",
        width=15,
    )
    panel.d_arrange_box.grid(row=2, column=1, sticky="ew", pady=4)
    panel.d_arrange_box.bind("<<ComboboxSelected>>", lambda _: panel.request_render())

    dv_row = inner(df)
    dv_row.grid(row=3, column=0, columnspan=2, sticky="ew", pady=(4, 0))
    dv_row.columnconfigure(1, weight=1)
    dv_row.columnconfigure(3, weight=1)
    ttk.Label(dv_row, text="dV (mV)", style="CardHint.TLabel").grid(row=0, column=0, sticky="w", padx=(0, 6))
    panel.d_dv_entry = ttk.Entry(dv_row, textvariable=panel.d_dv_var, width=6)
    panel.d_dv_entry.grid(row=0, column=1, sticky="ew", padx=(0, 10))
    panel.d_dv_entry.bind("<KeyRelease>", lambda _: panel.schedule_render())
    panel.d_dv_entry.bind("<Return>", lambda _: panel.request_render())
    panel.d_dv_entry.bind("<FocusOut>", lambda _: panel.request_render())

    ttk.Label(dv_row, text="平滑点数", style="CardHint.TLabel").grid(row=0, column=2, sticky="w", padx=(0, 6))
    panel.d_smooth_entry = ttk.Entry(dv_row, textvariable=panel.d_smooth_var, width=6)
    panel.d_smooth_entry.grid(row=0, column=3, sticky="ew")
    panel.d_smooth_entry.bind("<KeyRelease>", lambda _: panel.schedule_render())
    panel.d_smooth_entry.bind("<Return>", lambda _: panel.request_render())
    panel.d_smooth_entry.bind("<FocusOut>", lambda _: panel.request_render())
    panel.param_frames["dqdv"] = df

    # 默认显示充放电曲线参数
    pf.grid(row=3, column=0, sticky="ew")

    # 底部固定三大导出按钮
    panel.copy_button = ttk.Button(
        settings.actions,
        text="复制图片",
        command=panel.copy_image,
        style="Primary.TButton",
        state="disabled",
    )
    panel.copy_button.pack(fill="x")
    panel.save_button = ttk.Button(
        settings.actions,
        text="保存图片",
        command=panel.save_image,
        state="disabled",
    )
    panel.save_button.pack(fill="x", pady=(8, 0))
    panel.export_button = ttk.Button(
        settings.actions,
        text="导出作图数据",
        command=panel.export_data,
        state="disabled",
    )
    panel.export_button.pack(fill="x", pady=(8, 0))
