"""Dispatch by file type, without passing text data through a model."""
from pathlib import Path
from neware_extract import extract as extract_neware, read_neware_cell, ExtractionError
from land_extract import extract as extract_land

EXTENSIONS = {'.ndax', '.cex'}


def extract(path, *, cycle_mode='auto', allow_tail_skip=True):
    path = Path(path)
    if path.suffix.lower() == '.ndax':
        result = extract_neware(path, cycle_mode=cycle_mode)
        result['format'] = 'neware_ndax'
        return result
    if path.suffix.lower() == '.cex':
        return extract_land(path, cycle_mode=cycle_mode, allow_tail_skip=allow_tail_skip)
    raise ExtractionError('请选择新威 .ndax 或蓝电 .cex 文件。')


def read_cell(path, *, cycle_mode='auto', allow_tail_skip=True):
    path = Path(path)
    suffix = path.suffix.lower()
    if suffix == '.ndax':
        return read_neware_cell(path, cycle_mode=cycle_mode)
    if suffix == '.cex':
        from land_extract import read_land_cell
        return read_land_cell(path, cycle_mode=cycle_mode, allow_tail_skip=allow_tail_skip)
    if suffix == '.json':
        from cell_model import load_extracted_json
        return load_extracted_json(path)
    raise ExtractionError('请选择新威 .ndax、蓝电 .cex 或导出的 .json 文件。')
