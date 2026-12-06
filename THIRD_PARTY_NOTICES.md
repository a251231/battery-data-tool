# Third-Party Notices & Attributions

This software incorporates or adapts ideas, format definitions, and open-source
libraries from the following third-party projects. Full license texts are
distributed in the `许可证/` directory beside the executable and in this
repository.

## Format & Plotting Engine References

### GalvaPlot (MIT License)

The LAND v5.0 (32-byte `00000500`) CEX layout, Neware BTS 8.x v17 NDAX
page/record layout, shared point-level cell model (`cell_model.py`), and
pure-Python scientific plotting engine (`plot_textfmt.py`, `plot_analysis.py`,
`plot_style.py`, `plot_figures.py`, `plot_export.py`) were adapted from
GalvaPlot.

- License text: `许可证/galvaplot-LICENSE.txt`
- Project: https://github.com/690463389xkc-collab/galvaplot

### battery_reader (MIT License)

The LAND CEX constant-voltage charging (`0x05`) step-mode interpretation rule
was referenced from `battery_reader`.

- License text: `许可证/battery_reader-LICENSE.txt`
- Project: https://github.com/jerry328-sudo/battery_reader

## Packaged Runtime Dependencies

- **NumPy 2.2.6** (BSD-3-Clause & bundled notices): numerical arrays and
  vectorized electrochemical data processing.
  - License text: `许可证/numpy-LICENSE.txt`
  - Project: https://numpy.org/
- **Matplotlib 3.10.5** (Matplotlib License / PSF-based): scientific figure
  layout and Agg / vector rendering (together with its standard permissive
  dependencies `contourpy`, `cycler`, `fonttools`, `kiwisolver`, `packaging`,
  `pyparsing`, and `python-dateutil`).
  - License text: `许可证/matplotlib-LICENSE.txt`
  - Project: https://matplotlib.org/
- **Pillow 11.3.0** (MIT-CMU License & bundled notices): PNG/DIB clipboard
  conversion and Tkinter image preview scaling.
  - License text: `许可证/pillow-LICENSE.txt`
  - Project: https://python-pillow.org/
- **openpyxl 3.1.5** (MIT License) and **et_xmlfile 2.0.0** (MIT / Python
  Software Foundation License): Excel workbook export.
  - License texts: `许可证/openpyxl-LICENCE.rst`, `许可证/et_xmlfile-LICENCE.rst`,
    `许可证/et_xmlfile-LICENCE.python`
  - Projects: https://openpyxl.readthedocs.io/ and https://et-xmlfile.readthedocs.io/
- **tkinterdnd2 0.6.3** (MIT License) and bundled **TkDnD 2.10.2** runtime:
  native Windows file drag-and-drop.
  - License texts: `许可证/tkinterdnd2-LICENSE.txt` and `许可证/tkdnd-LICENSE.txt`
  - Projects: https://github.com/Eliav2/tkinterdnd2 and https://github.com/petasis/tkdnd

## NewareNDA Attribution (BSD-3-Clause)

The v2 NDC record offsets (including point-level voltage/current offsets),
range conversion factors, and binary field interpretation in `neware_extract.py`
were informed by NewareNDA 2026.6.11, especially `NewareNDA/NewareNDAx.py` and
`NewareNDA/dicts.py`.

Author: Daniel Cogswell. Project: https://github.com/d-cogswell/NewareNDA

Copyright (c) 2022-2024 SES AI Corporation, All rights reserved.

Redistribution and use in source and binary forms, with or without modification, are permitted provided that the following conditions are met:

1. Redistributions of source code must retain the above copyright notice, this list of conditions and the following disclaimer.
2. Redistributions in binary form must reproduce the above copyright notice, this list of conditions and the following disclaimer in the documentation and/or other materials provided with the distribution.
3. Neither the name of the copyright holder nor the names of its contributors may be used to endorse or promote products derived from this software without specific prior written permission.

THIS SOFTWARE IS PROVIDED BY THE COPYRIGHT HOLDERS AND CONTRIBUTORS "AS IS" AND ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE ARE DISCLAIMED. IN NO EVENT SHALL THE COPYRIGHT HOLDER OR CONTRIBUTORS BE LIABLE FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION) HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF SUCH DAMAGE.
