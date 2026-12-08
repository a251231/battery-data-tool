"""Metric meanings stay attached to their source format."""
from neware_extract import HEADERS, PRECISION, VALUE_KEYS, format_value

FIELD_LABELS = ['循环号', '充电比容量(mAh/g)', '放电比容量(mAh/g)', '充放电效率(%)',
                '充电能量 / 比能量', '放电能量 / 比能量', '容量保持率(%)', '能量保持率（蓝电）',
                '主放电比容量(不含补放)', '主放电效率(%)', '3.2V平台占比(%)']
PREVIEW_KEYS = tuple(f'metric{i}' for i in range(len(FIELD_LABELS)))
NEWARE = {'name': '新威',
          'headers': list(HEADERS) + [None, '主放电比容量(不含补放)(mAh/g)', '主放电效率(%)', '3.2V平台占比(%)'],
          'precision': list(PRECISION) + [None, 2, 2, 2],
          'keys': list(VALUE_KEYS) + [None, 'main_discharge_specific_capacity_mAh_g',
                                      'main_discharge_efficiency_percent', 'discharge_3p2v_ratio_percent'],
          'retention_note': '容量保持率：本圈放电容量 / 首圈放电容量 × 100%。能量单位 Wh。'}
LAND = {'name': '蓝电',
        'headers': ['循环序号', '充电比容量/mAh/g', '放电比容量/mAh/g', '效率/%',
                    '充电比能量/Wh/kg', '放电比能量/Wh/kg', '容量保持率/%', '能量保持率/%',
                    '主放电比容量(不含补放)/mAh/g', '主放电效率/%', '3.2V平台占比/%'],
        'precision': [0, 1, 1, 2, 1, 1, 2, 2, 2, 2, 2],
        'keys': list(VALUE_KEYS[:4]) + ['charge_specific_energy_Wh_kg', 'discharge_specific_energy_Wh_kg',
                                        'capacity_retention_percent', 'energy_retention_percent',
                                        'main_discharge_specific_capacity_mAh_g', 'main_discharge_efficiency_percent',
                                        'discharge_3p2v_ratio_percent'],
        'retention_note': '保持率：有文件参考值时按其生效位置计算；无参考值时与上一圈充电量相比。比能量单位 Wh/kg。'}
LAND_ABSOLUTE = {**LAND,
        'headers': ['循环序号', '充电容量/mAh', '放电容量/mAh', '效率/%',
                    '充电能量/mWh', '放电能量/mWh', '容量保持率/%', '能量保持率/%',
                    '主放电容量(不含补放)/mAh', '主放电效率/%', '3.2V平台占比/%'],
        'precision': [0, 4, 4, 2, 3, 3, 2, 2, 4, 2, 2],
        'keys': ['cycle', 'charge_capacity_mAh', 'discharge_capacity_mAh', 'efficiency_percent',
                 'charge_energy_mWh', 'discharge_energy_mWh', 'capacity_retention_percent', 'energy_retention_percent',
                 'main_discharge_capacity_mAh', 'main_discharge_efficiency_percent', 'discharge_3p2v_ratio_percent']}


def profile(result):
    if result.get('format') == 'land_cex':
        schema = dict(LAND_ABSOLUTE if result.get('capacity_basis') == 'absolute' else LAND)
        direction = result.get('audit', {}).get('statistics_policy', {}).get('retention_direction', 'charge')
        label = '放电' if direction == 'discharge' else '充电'
        if result.get('audit', {}).get('capacity_retention_mode') == 'first_charge':
            schema['retention_note'] = '保持率：按文件工步配置，与首圈充电容量/能量相比。'
        else:
            schema['retention_note'] = f'保持率按{label}量统计：有文件参考值时按生效位置计算；无参考值时与上一圈{label}量相比。'
        schema['retention_note'] += '蓝电百分比超过 999% 时按软件显示为 0；原始容量和能量保留。'
        return schema
    return NEWARE


def display_values(row, schema):
    return ['' if key is None else format_value(row.get(key), precision)
            for key, precision in zip(schema['keys'], schema['precision'])]


def available_columns(columns, schema):
    return tuple(i for i in columns if i < len(schema['keys']) and schema['keys'][i] is not None)
