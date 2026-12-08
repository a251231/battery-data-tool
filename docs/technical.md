# 技术说明与验证范围

[返回图片首页](../README.md)

## 蓝电统计口径

- **先充后放**：效率为放电/充电；没有内部参考值时，保持率与上一圈放电量相比。
- **先放后充**：效率为充电/放电；没有内部参考值时，保持率与上一圈充电量相比。
- 有已核验内部参考值时，按参考值生效位置计算；工步配置指定首圈充电参考时，以首圈充电量为基准。首尾单向循环保留。
- 百分比超过 999% 时按蓝电软件显示为 0，原始容量/能量保留。该显示边界由本机原厂读取库对临时副本的独立实验核验，程序无需原厂库运行。
- 能量可下降或为负数，按工步末值保留，不取最大值、归零或据此重排。下降次数和原始记录位置保存在批次记录及 JSON 中；容量、时间和循环顺序仍独立检查。
- 无活性质量时导出容量 **mAh**、能量 **mWh**；有质量时导出比容量 **mAh/g**、比能量 **Wh/kg**。新威能量单位为 **Wh**。

默认读取文件内已核验设置。如出现「需确认口径」，选中文件，使用「更多操作 → 蓝电循环口径」，选择与蓝电软件一致的口径后重试。修改口径后必须重新提取。

程序保留文件原始工步顺序，检查循环计数、时间、方向、遗漏和重复分配。未知布局、量程或边界冲突会明确报错。已核验的静置暂停/恢复允许一个计时单位的回退，要求相应状态事件存在且容量/能量不变；保留原始记录顺序。

## 从源码运行

需要 Windows 和 Python 3.12。在项目目录执行：

```powershell
py -3.12 -m venv .build-venv
.\.build-venv\Scripts\python.exe -m pip install -r requirements-build.txt
.\.build-venv\Scripts\python.exe neware_app.py
```

打包为独立 EXE：

```powershell
.\build_integrated.ps1
```

生成文件位于 `release_build/BatteryDataTool_<版本号>.exe`（如当前 0.6.1 为 `release_build/BatteryDataTool_061.exe`），PyInstaller 会收集 TkDnD 本地库、`PIL.ImageTk`、`matplotlib.backends.backend_agg` 及第三方许可证，并显式排除 `PySide6`/`PyQt5`/`PyQt6`/`scipy`/`pandas`/`IPython`/`pytest`/`matplotlib.tests`/`numpy.testing` 等无关重型模块以控制体积。

仓库同时配置了 GitHub Actions 工作流（`.github/workflows/build-exe.yml`）：推送到 `main`、发起 PR 或手动触发时会自动在 `windows-latest` 上运行单元测试、打包单文件 EXE 并上传构件；推送匹配代码版本的 `v*.*.*` 标签（或手动勾选发布开关）时会自动创建/更新 GitHub Release 并上传 `BatteryDataTool-<版本号>-Windows-x64.exe`、`.zip`、`SHA256.txt` 与供在线更新使用的 `update.json`。

## 测试与验证范围

不依赖实验数据的测试：

```powershell
.\.build-venv\Scripts\python.exe -m unittest discover -v
```

0.5.3 未修改提取核心。当前可用的 16 份原始文件共 **4,684 圈**，与已核验的 0.5.0 输出逐圈一致；默认和全字段工作簿共 **54,251 个数值单元格**逐项核对。另 4 份历史原始文件已不在原路径，因此没有计入本次重测。

0.5.0 独立 EXE 曾在本地回归 20 份电池文件，共 **5,566 圈**。其中 11 份的 **24,939 项用户参考指标**在参考显示精度下一致；另 9 份的 **18,110 项数值**与蓝电读取库在绝对或相对 2e-6 容差内一致。这 9 份未提供完整用户参考表，能量保持率未由该库接口独立核验。默认及全字段工作簿共 64,835 个数据单元格逐项核对。原始实验文件、参考答案、个人路径和提取结果不随仓库提供。

兼容已核验的暂停恢复回档及全零占位记录，严格匹配版本、设备、通道和连续状态事件；续测数据必须恢复至暂停前的时间和容量，否则明确报错。收尾电流异常需由后续静置及相同累计值核验。保留源记录顺序，不相加累计量、不取最大值替代末值。运行程序不依赖蓝电软件或读取库。

新增合成测试覆盖恢复序列损坏、截断续测、收尾方向、失败文件复制和目录按钮、勾选/键盘多选、文件去重、导航和窄窗口按钮换行。实际窗口目视检查由用户中止，最终版不声称完成全部页面及缩放比例的目视核验。

文件头统计标志的含义来自已核验 CEX 样本对照，尚无公开格式规范支撑，不能保证任意未来 CEX 文件都适用。旧计数布局也无法单靠结构检查证明原文件未丢失整圈；新版本和不同工步结构仍需官方导出表核验。

拖入测试覆盖 Windows TkDnD DLL 与 Tcl 回调，未模拟物理鼠标拖动。

## 项目结构

- `neware_app.py`：程序入口。
- `cell_model.py`：统一逐点电化学数据模型（`CellData` / `Step`，约定每步 `Q`/`E` 从 0 起步表示本步增量）。
- `battery_extract.py`、`neware_extract.py`、`land_extract.py`、`land_statistics.py`、`land_tail.py`：新威（v2 / v17）与蓝电（16B / v5.0 32B）原始数据读取、循环口径核对、尾圈兜底及统一逐点读取 (`read_cell`)。
- `neware_batch.py`、`neware_excel.py`、`replicate_summary.py`：批处理、数值列、工作表导出与平行样去极值均值汇总。
- `plot_textfmt.py`、`plot_analysis.py`、`plot_style.py`、`plot_figures.py`、`plot_export.py`：纯 Python（零 Qt/pyplot 依赖、线程安全）科研数据分析与作图引擎（4 类图表、dQ/dV、PNG/SVG/PDF/EPS/TIFF 原子保存、Origin 友好 Excel 导出及 Win32 `CF_DIB` 剪贴板复制）。
- `text_extract.py`、`text_batch.py`：文本读取、CV 分圈/找峰及 Excel 写入。
- `battery_view.py`、`plot_panel.py`、`plot_view.py`、`text_panel.py`、`text_view.py`、`help_guide.py`、`ui_common.py`、`ui_table.py`：界面、曲线作图工作区与图解说明。

第三方组件说明与许可证见 [THIRD_PARTY_NOTICES.md](../THIRD_PARTY_NOTICES.md) 和 `许可证/`。

## v0.6.0 新增格式、作图引擎与验证边界

### 蓝电 v5.0 (32B) 与恒压充电 (`0x05`)

- **格式与验证边界**：新增支持蓝电 v5.0 32 字节布局（文件头配置标识 `00000500`，`float32_v5`，已核验量程 `(0xe005, 0xc005)` / `(0xe005, 0xc014)`）以及 16B/32B 中的恒压充电工步码 `0x05`。上述二进制字段与换算规则已通过逐点数值积分（`∫|I|dt` 与 `dQ` 互校）、文件尾 `0xcc` 汇总块交叉比对（float32 精度一致）以及开源实现 `GalvaPlot` (MIT) / `battery_reader` (MIT) 交叉印证，但**尚未逐点对照蓝电官方 CSV 导出表**；重要实验数据仍建议与蓝电原厂软件导出表复核，程序在提取审计信息 `audit.verification_note` 中同步给出该提示。
- **恒压充与跨静置补放不重复计数**：同一 `0x44` 循环标记下的恒压充续接（如 `0x76` → `0x05`）与跨静置补放（如 `0x75` → `0x70` 静置 → `0x75`）在循环统计中按相同循环标记归组并取末段末值，绝不将各段累计量重复相加；在逐点作图接口 `read_land_cell()` 中，同一循环标记的续接子工步自动扣除段首继承的累计容量/能量偏移（`base_Q` / `base_E`），使每个 `Step` 内的 `Q`/`E` 严格从 0 起步表示本步增量，确保下游循环表汇总不翻倍、充放电曲线拼接连续。
- **起点与尾圈兜底**：当首工步静置与首充共用首个 `0x44` 循环标记时，允许首充 `native_cycle == 0` 起点并保持后续严格单调步进校验；32B v5.0 布局同样接入 `land_tail.py` 尾圈兜底逻辑（仅在可确认最后一圈边界且前缀完整通过校验时跳过异常尾圈）。

### 新威 BTS 8.x v17 `.ndax` 与逐点读取

- **双版本自动分流**：`neware_extract.py` 自动检查 `data.ndc` 类型与版本字节——v2/type 1 保持原有 BTSDA R3 严格核验逻辑不变；BTS 8.x v17（4096B 页 / 132B 页头，`data.ndc` + `data_runInfo.ndc` + `data_step.ndc`，适配自 MIT `GalvaPlot`）自动进入 v17 解析路径，覆盖 16 个已核验工步类型码，未知工步码、非整页截断及时间/累计量回退均显式报错。
- **逐点读取 (`read_neware_cell` / `battery_extract.read_cell`)**：同时支持新威 v2 与 v17 逐点读取（v2 94B 电压/电流偏移核对自 BSD-3-Clause `NewareNDA` 并经积分互校）；作图模式下允许文件未填写活性物质质量（`mass_mg=None`），自动以 `mAh` 为单位直接绘图。

### 新增依赖与科研作图引擎架构

- **构建与运行依赖**：`requirements-build.txt` 新增锁定兼容 Windows x64 / Python 3.12 的 `numpy==2.2.6`、`matplotlib==3.10.5`、`pillow==11.3.0`，相应官方许可证全文随程序分发在 `许可证/` 目录。
- **纯 Python 线程安全架构**：作图引擎（`plot_textfmt.py` / `plot_analysis.py` / `plot_style.py` / `plot_figures.py` / `plot_export.py`，适配自 MIT `GalvaPlot`）零 Qt / PySide6 / `pyplot` 依赖，全部通过 `matplotlib.figure.Figure` + `FigureCanvasAgg` 在样式锁保护下渲染，由后台线程解码与出图，主线程通过 `Pillow` (`PIL.ImageTk`) 缩放预览并在替换或关闭时调用 `FigureResult.close()` 释放内存。
- **原子导出与剪贴板复制**：图像保存（PNG / SVG / PDF / EPS / TIFF）与作图数据 Excel（各子图 X/Y 曲线列 + 循环指标表 + 文件信息表）均采用同目录临时文件 + `os.replace` 原子写入；Windows 一键复制通过 `Pillow` 生成去掉 14 字节 BMP 文件头的 `CF_DIB` 字节流，并以 64 位安全 `ctypes` 调用 Win32 剪贴板 API，可直接粘贴到 PPT / Word。

## v0.6.1 单工步主放电、3.2V 平台占比、平行样汇总与 JSON 再作图

- **主放电（不含补放）**：每圈除保留原有整圈总放电（含静置后低倍率补放）外，同时记录每圈首个放电工步的容量/比容量（`main_discharge_specific_capacity_mAh_g` / `main_discharge_capacity_mAh`）与对应主放电效率（`main_discharge_efficiency_percent`），覆盖蓝电（16B / 32B v5.0）与新威（v2 / v17）。
- **3.2V 平台占比**：在每圈放电工步逐点遍历时记录电压首次降至 3.2 V 以下的线性插值累计容量 `Q(V >= 3.2 V)`，按 `Q(V >= 3.2 V) / Q_discharge * 100%` 计算 `discharge_3p2v_ratio_percent`（范围限制在 `[0, 100]`；若全程 ≥ 3.2 V 则为 100%，首点即 < 3.2 V 则为 0%）。
- **平行样去极值汇总（`replicate_summary.py`）**：自动剥离蓝电通道后缀（`_\d{3}_\d+$`）与新威通道时间戳后缀（`_\d+[_-]\d+[_-]\d+[_-]\d{14}$`），对同组 `>= 2` 通道按首圈主放电容量排序；当 `N >= 3` 时剔除 1 个最低与 1 个最高通道并对中间 `N - 2` 个通道求首圈、第 2 圈及逐圈均值，写入 Excel 末尾的「平行样汇总」工作表与 `批次记录.json` 的 `replicate_summary` 字段（可通过「更多设置」或 CLI `--replicate-summary off|auto|all` 控制）。
- **导出 JSON 再导入作图（`cell_model.py`）**：`save_result()` 自动在 `.extracted.json` 中内嵌压缩至约 3,000 点以内的保极值 `plot_profile`（强制保留每步首尾、电压极值与 3.2 V 穿越点，并记录精确工步总容量/能量）。通过 `read_cell()` 或「曲线作图」导入 `.extracted.json` / `批次记录.json` 时遵循三层优先级：① 若原 `.cex`/`.ndax` 仍在原路径且 SHA-256 一致，直接全分辨率读取原文件；② 否则还原内嵌 `plot_profile` 离线绘制全部 4 类图表；③ 兼容旧版无 `plot_profile` 的 JSON，自动降级为 `summary_only` 并切换至「循环性能」图。

## v0.5.7 的验证与尾圈兜底

计数格式的充放电暂停恢复支持经完整事件核验的累计量回退，要求后续时间和容量追平。新增文件 90 圈、900 个容量、能量、效率及容量保持率指标值与本机原厂读取结果匹配；能量保持率未通过原厂接口独立核验。19 份既有样本的逐圈数值不变，67 项回归测试通过。

完整提取失败后，只尝试跳过一次可确认的最后一圈，前缀必须通过原有解析及循环顺序检查，且保留的末圈含双向记录。未知结构、循环计数异常、中间错误、尾部存在可能影响早期保持率的参考设置时，仍会报错。正常单向尾圈不会跳过。原文件未改，完整原文件哈希、被跳过的循环及错误位置保存在 JSON。

部分提取也计入有结果的文件数，并单独显示跳过尾圈的文件数；Excel 首列表头附说明并使用橙色工作表标签。该指标描述文件提取状态，不代表数据准确率。关闭「更多设置 → 尾圈异常时保留前面完整循环」可恢复整份报错。

联网更新仅替换程序 EXE，先检查大小及 SHA-256，再备份旧程序。实验文件、导出结果及保存位置保持不变。失败或尾圈异常的原文件只有在用户查看清单、勾选并点击「同意并发送」后才会经 FormSubmit 转发至 2315379890@qq.com。
