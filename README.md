# 电池数据处理工具

新威 **NDAX**（v2 / BTS 8.x v17）、蓝电 **CEX**（16B / v5.0 32B，支持恒压充 CV）批量提取循环数据与**科研曲线作图**；**TXT / CSV / TSV** 整理成 Excel。Windows 64 位本地运行，无需安装 Python。

**[下载 v0.6.1 程序＋离线图解](https://github.com/a251231/battery-data-tool/releases/download/v0.6.1/BatteryDataTool-0.6.1-Windows-x64.zip)** · [只下载 EXE](https://github.com/a251231/battery-data-tool/releases/download/v0.6.1/BatteryDataTool-0.6.1-Windows-x64.exe) · [完整操作图解](docs/guide.md) · [校验值](https://github.com/a251231/battery-data-tool/releases/download/v0.6.1/SHA256.txt)

解压后双击 **电池数据处理工具.exe**，只保留这个程序也能运行。不会操作时，打开包内 **使用图解.html**，跟着图片逐步操作。左下角可检查更新，发现新版后点击「更新并重启」；旧程序有备份，设置和结果保留。

## 新威、蓝电：提取什么，怎样操作

支持新威 **NDAX**（v2 / BTS 8.x v17）与蓝电 **CEX**（16B 计数/浮点及 **v5.0 32B**，支持**恒压充 CV** 与跨静置补放）。

- **单工步主放电与 3.2V 平台占比**：在「更多指标」中可勾选导出**主放电比容量（不含补放）**、**主放电效率（%）**及**3.2V 平台占比（%）**（按首次跌破 3.2 V 线性插值计算）。
- **平行样去极值汇总**：同一批次检测到同组多通道平行样时，默认按首圈主放电容量剔除 1 个最高与 1 个最低通道，在 Excel 末尾自动追加「平行样汇总」表（含首圈、第 2 圈及逐圈均值），也可在「更多设置」关闭。

![电池文件提取：添加文件夹、选择指标和保存位置、开始提取；输出循环号、充放电比容量和效率](docs/images/battery-overview.png)

[查看电池提取 6 步图解 →](docs/guide.md#battery)

## 曲线作图

无需先转 Excel，直接拖入或从「电池文件提取」列表一键导入（最多 10 份 `.ndax` / `.cex` 或导出的 `.extracted.json` / `批次记录.json` 对比），本地即时生成可发表级电化学图表：

- **导出 JSON 离线再作图**：导出的 `.extracted.json` 内嵌紧凑保极值曲线数据；原文件仍在时自动按原文件全分辨率绘制，单独拷贝 JSON 文件也能直接绘制全部 4 类图（历史旧版 JSON 自动降级为循环性能图）。

- **4 种科研图表**：充放电曲线（同图叠加 / 按圈或按电池分子图）、循环性能（充/放电容量、库仑效率、能量效率、容量保持率、平均电压、ΔV）、电压–时间曲线、**dQ/dV** 微分容量曲线（可调 `dV` 步长与平滑点数）。
- **灵活标注与单位**：支持中英文图注、化学式上下标、`mAh` / `mAh/g` / `mAh/cm²` / `%` 单位切换，以及逐条曲线的图例名、活性物质质量、颜色与线型调整。
- **一键导出**：支持**一键复制高清图片**直接粘贴到 **PPT / Word**，或保存为 **PNG / SVG / PDF**，以及导出适配 Origin 的作图数据 **Excel**。

## TXT 转 Excel

**目前主要用辰华工作站（CHI）的数据验证。其他厂商的数据不保证转换成功，可将文件发至 [2315379890@qq.com](mailto:2315379890@qq.com)，我会继续完善兼容性。**

![TXT 操作总览：选择类型和合并方式，再选择保存位置并开始转换](docs/images/text-overview.png)

### EIS：转换前后

![辰华 EIS 原始文本与完整列、绘图两列的 Excel 输出对照](docs/images/text-03.png)

### CV：转换前后

![辰华 CV 连续电压电流记录，转换为各圈横向并排的 Excel 列](docs/images/text-04.png)

<details>
<summary>普通 TXT / CSV / TSV：看分列示例</summary>

![普通文本按分隔符整理成 Excel 单元格，保留编号前导零](docs/images/text-05.png)

</details>

[查看 TXT 转换 10 步图解 →](docs/guide.md#text)

## 如果有文件提取失败

可选择集中复制，方便统一手动处理；原文件保留。也可点击「反馈失败文件」，查看清单并勾选后点击「同意并发送」，经 FormSubmit 转发给作者；每次发送前都会说明上传内容。也可以把文件发到 **[2315379890@qq.com](mailto:2315379890@qq.com)**。我会根据文件排查问题，修复后把能正确处理这类文件的程序发回给你。

<details>
<summary>查看失败文件整理图解</summary>

![如果有文件提取失败，可确认后集中复制，并打开失败文件夹统一处理](docs/images/battery-06.png)

</details>

蓝电尾圈异常时，仅在边界可确认、前面循环通过检查后保留前面的数据。界面标明「部分提取 · 跳过尾圈」，Excel 橙色标签及首列表头附说明；正常单向尾圈保留，中间错误仍报错。「更多设置」可关闭尾圈兜底。

格式兼容还在完善，建议先与原软件导出表核对。文件提取成功率不代表数值准确率；其中跳过尾圈的文件数会单独显示。

---

程序版本 **0.6.1** · 新增单工步主放电（不含补放）与主放电效率导出、3.2V 平台占比自动线性插值计算、平行样去极值均值汇总表，以及导出的 `.extracted.json` / `批次记录.json` 重新导入曲线作图（支持离线保极值渲染）。

[本次更新与验证范围](https://github.com/a251231/battery-data-tool/releases/tag/v0.6.1) · [全部发布版本](https://github.com/a251231/battery-data-tool/releases) · [历史下载](https://github.com/a251231/battery-data-tool/tree/main/downloads)

[统计口径、源码运行与验证范围](docs/technical.md) · [详细参数说明](docs/parameters.txt) · [第三方组件与许可证](THIRD_PARTY_NOTICES.md)
