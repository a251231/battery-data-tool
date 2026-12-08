"""Local CEX reader for validated 16-byte and v5.0 32-byte LAND layouts.

No reference answers, filename-dependent numbers, network or vendor application.
Unknown layouts are rejected rather than interpreted as plausible measurements.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import math
from pathlib import Path
import struct

from neware_extract import EXTRACTOR_VERSION, ExtractionError
from land_statistics import select_statistics, assign_cycles, CHARGE, DISCHARGE

MAGIC = b'\x10\x11\x09\x88'
PROFILES = {b'\x02\x01\x01\x00': 'counter16', b'\x07\x00\x04\x00': 'float16',
            b'\x01\x00\x04\x00': 'float16', b'\x00\x00\x05\x00': 'float32_v5'}
VERIFIED_RANGES = {b'\x02\x01\x01\x00': {(5, 5)},
                   b'\x07\x00\x04\x00': {(0xe005, 0xc005), (0xe005, 0xc014)},
                   b'\x01\x00\x04\x00': {(5, 5)},
                   b'\x00\x00\x05\x00': {(0xe005, 0xc005), (0xe005, 0xc014)}}
V5_VERIFICATION_NOTE = '蓝电 v5.0 (32B) 格式已通过数值积分与文件尾 0xcc 汇总块印证，建议重要数据与蓝电软件导出表复核。'


class CexRecordError(ExtractionError):
    """A located measurement error, distinct from unverified format/settings."""
    def __init__(self, message, offset, kind):
        super().__init__(message)
        self.offset, self.kind = offset, kind


FLOAT32_MAX = struct.unpack('<f', b'\xff\xff\x7f\x7f')[0]
PLATEAU_VOLTAGE_V = 3.2


def _track_plateau_3p2v(step, voltage_V, capacity_Ah, previous=None):
    if step['mode'] != 0x75 or 'plateau_3p2v_Ah' in step:
        return
    if voltage_V < PLATEAU_VOLTAGE_V:
        if previous is not None and previous['voltage_V'] > voltage_V:
            frac = (previous['voltage_V'] - PLATEAU_VOLTAGE_V) / (previous['voltage_V'] - voltage_V)
            step['plateau_3p2v_Ah'] = previous['capacity_Ah'] + frac * (capacity_Ah - previous['capacity_Ah'])
        else:
            step['plateau_3p2v_Ah'] = capacity_Ah


def percentage(numerator, denominator):
    if not denominator or not math.isfinite(numerator) or not math.isfinite(denominator):
        return None
    value = numerator / denominator * 100
    if not math.isfinite(value):
        return 0.0 if value > 0 else None
    if value > FLOAT32_MAX:
        return 0.0
    if value < -FLOAT32_MAX:
        return None
    value = struct.unpack('<f', struct.pack('<f', value))[0]
    # LAND's own local reader applies this display limit; verified with
    # independent values on both sides of 999%, not a sample/cycle exception.
    return value if value <= 999 else 0.0


def note_energy_decrease(metadata, previous, point, *, step_offset, boundary=False):
    """Energy is a signed measured integral, not a sequence/integrity counter."""
    if point['energy_Wh'] >= previous['energy_Wh']:
        return
    metadata['energy_decrease_count'] += 1
    # Keep bounded examples; endpoints always retain their original values.
    if len(metadata['energy_decrease_examples']) < 32:
        metadata['energy_decrease_examples'].append({'step_offset': step_offset,
            'segment_boundary': boundary, 'previous': dict(previous), 'current': dict(point)})


def verified_float_resume(blob, events, before_offset, after_offset):
    """A contiguous, header-bound pause/resume handshake in float profile 7."""
    if blob[4:8] != b'\x07\x00\x04\x00' or len(events) != 5:
        return False
    channel_code = (blob[8] << 24) | (blob[9] << 16) | 0x100e
    return (after_offset == before_offset + 96
        and [e['offset'] for e in events] == list(range(before_offset+16, after_offset, 16))
        and [e['code'] for e in events] == [0x803, 0x203, 0x1008, 0x11012, channel_code]
        and events[1]['value'] >= events[0]['value']
        and events[2]['value'] == struct.unpack_from('<I', blob, 4)[0]
        and events[3]['value'] == struct.unpack_from('<I', blob, 40)[0]
        and events[4]['value'] == events[1]['value'])


def verified_counter_resume(blob, events, before_offset, after_offset):
    """Counter firmware resumes through a contiguous suffix of channel masks.

    The number of handshake records varies with the channels being resumed.
    This identifies the handshake only. Rest/active endpoint checks below
    determine whether a timer rewind or restored cumulative checkpoint is valid.
    """
    masks = [0x03028001, 0x07048001, 0x0f088001, 0x1f108001,
             0x3f208001, 0x7f408001, 0xff808001]
    if blob[4:8] != b'\x02\x01\x01\x00' or not 5 <= len(events) <= 10:
        return False
    codes = [event['code'] for event in events]
    return (codes[:3] == [0x803, 0x203, 0x1008]
        and codes[3:] == masks[-(len(events)-3):]
        and [event['offset'] for event in events] == list(range(before_offset+16, after_offset, 16))
        and events[2]['value'] == struct.unpack_from('<I', blob, 4)[0]
        and events[1]['value'] >= events[0]['value']
        and all(b['value'] >= a['value'] for a, b in zip([events[1]]+events[3:], events[3:])))


def is_resume_placeholder(blob, offset, step):
    """Only skip one zero slot immediately before a verified resume handshake."""
    if not step or step['mode'] not in (0x75, 0x76) or not step['records']:
        return False
    if blob[offset:offset+16] != bytes(16) or offset+112 > len(blob):
        return False
    events = []
    for pos in range(offset+16, offset+96, 16):
        sig, kind, code, value = struct.unpack_from('<4I', blob, pos)
        if sig != 0xffffcccc or kind != 0x33: return False
        events.append({'offset': pos, 'code': code, 'value': value})
    if not verified_float_resume(blob, events, offset, offset+96): return False
    time, _, current, capacity, energy = struct.unpack_from('<Ihhff', blob, offset+96)
    previous = step['last']
    return (time >> 16 != 0xffff and time >= previous['time_raw']
            and math.isfinite(capacity) and capacity >= previous['capacity_Ah'] > 0
            and math.isfinite(energy) and (current < 0 if step['mode'] == 0x75 else current > 0))


def _validate_steps_common(steps, metadata):
    if not steps:
        raise ExtractionError('CEX 文件无数据或包含空工步，请等待文件写入完成。')
    for active in steps:
        if not active['records']:
            raise CexRecordError('CEX 文件包含空工步，请等待文件写入完成。', active['offset'], 'empty_step')
    for index, active in enumerate(steps):
        if active.get('_rest_resume_pending'):
            bad_offset = active['_rest_resume_pending']['offset']
            raise CexRecordError(f'CEX 暂停恢复后的静置数据不足，无法确认时间连续性，偏移 {bad_offset}。', bad_offset, 'incomplete_rest_resume')
        if active.get('_resume_pending'):
            bad_offset = active['_resume_pending']['offset']
            raise CexRecordError(f'CEX 暂停恢复后的续测数据不足，无法确认工步末值，偏移 {bad_offset}。请提供续测完成后的文件或用蓝电软件导出。', bad_offset, 'incomplete_resume')
        point = active.get('terminal_current_mismatch')
        if point is None:
            continue
        rest = steps[index + 1] if index + 1 < len(steps) else None
        marker = active['cycle_marker']
        # Verified terminal outlier: earlier active records have the correct
        # sign, and a following zero-current rest holds the exact same Q/E.
        # Never reinterpret direction from a single instantaneous current.
        coherent_end = (active['records'] >= 2 and marker is not None
            and marker['direction_flag'] == int(active['mode'] == 0x75)
            and rest is not None and rest['mode'] == 0x70 and rest['steady_rest']
            and rest['cycle_marker'] == marker and rest['timestamp'] >= active['timestamp']
            and rest['first']['time_raw'] >= point['time_raw']
            and all(rest['first'][k] == point[k] for k in ('capacity_Ah', 'energy_Wh')))
        if not coherent_end:
            raise CexRecordError(f'CEX 充放电方向与记录电流不一致，且未通过收尾静置核验，偏移 {point["offset"]}。', point['offset'], 'current_direction')
        metadata['terminal_current_anomaly_count'] += 1
        if len(metadata['terminal_current_anomalies']) < 32:
            metadata['terminal_current_anomalies'].append({'step_offset': active['offset'],
                'mode': active['mode'], 'cycle_marker': marker, 'record': dict(point),
                'following_rest_offset': rest['offset'], 'transition_signature': rest['header_signature'],
                'reason': 'terminal_record_followed_by_zero_current_rest_holding_same_capacity_and_energy'})


def _read_cex_v5(blob, metadata, *, collect_runs=False):
    if len(blob) < 96:
        raise ExtractionError('CEX 文件头无法识别或数据被截断。')
    if (len(blob) - 64) % 32:
        raise CexRecordError('CEX 末条记录被截断，请等待文件写入完成。',
                             64 + (len(blob) - 64) // 32 * 32, 'truncated_record')
    offset, records, blocks = 64, 0, 0
    steps, references = [], []
    step, cycle_marker = None, None
    saw_cycle_marker, used_synthetic_marker = False, False
    while offset < len(blob):
        if offset + 32 > len(blob):
            raise CexRecordError('CEX 末条记录被截断，请等待文件写入完成。', offset, 'truncated_record')
        raw = blob[offset:offset + 32]
        signature, word1, word2, word3 = struct.unpack_from('<4I', raw)
        if signature == 0xffffaaaa:
            kind = word1 & 0xffff
            payload_len = (word1 >> 16) * 16 if kind == 0x15 else (word1 >> 16)
            end = offset + 32 + payload_len
            if (end % 16 or end + 32 > len(blob)
                    or blob[end:end + 4] != b'\xbb\xbb\xff\xff'
                    or blob[end + 4:end + 32] != raw[4:32]):
                raise ExtractionError(f'CEX 配置数据块不完整：偏移 {offset}。')
            if kind == 0x15:
                plan = blob[offset + 32:end]
                if (len(plan) < 64 or plan[:4] != b'\x22\x11\x09\x88'
                        or struct.unpack_from('<H', plan, 4)[0] != 0x50):
                    raise ExtractionError('CEX 工步配置版本尚未核验。')
                flags = struct.unpack_from('<H', plan, 46)[0]
                if flags not in (0, 0x8200):
                    raise ExtractionError(f'CEX 保持率参考设置尚未核验：{flags:#x}。')
                metadata['retention_settings'].append({'offset': offset, 'flags': flags})
            elif kind == 0xcc and payload_len >= 64:
                raw_name = blob[offset + 48:offset + 96].split(b'\x00', 1)[0]
                if raw_name:
                    name = raw_name.decode('gbk', errors='ignore').strip()
                    if name and all(ch.isprintable() for ch in name):
                        metadata['trailer_cell_name'] = name
            blocks += 1
            offset = end + 32
            continue
        if signature == 0xffffccc1:
            kind = word1 & 0xffff
            if kind == 0x44:
                if used_synthetic_marker:
                    raise ExtractionError(f'CEX 循环标记不连续，偏移 {offset}。')
                saw_cycle_marker = True
                cycle_marker = {'offset': offset, 'direction_flag': word2,
                                'native_cycle': word3 & 0xffff, 'step_code': word3 >> 16}
            elif kind in (0xb1, 0xb2):
                value = struct.unpack_from('<f', raw, 8)[0]
                if not math.isfinite(value) or value <= 0:
                    raise ExtractionError(f'无效的 CEX 保持率参考值，偏移 {offset}。')
                references.append({'offset': offset, 'kind': kind, 'value': value, 'flags': word3})
            elif kind not in (0x33, 0x55, 0x88):
                raise ExtractionError(f'未核验的 CEX 控制记录 {kind:#x}，偏移 {offset}。')
        elif signature == 0xffffccc2:
            kind = word1 & 0xffff
            if kind not in (0x22, 0x25):
                raise ExtractionError(f'未核验的 CEX 工步控制记录 {kind:#x}，偏移 {offset}。')
            if step is not None:
                steps.append(step)
            timestamp = struct.unpack_from('<Q', raw, 8)[0]
            mode_byte, source_mode_byte = raw[16], raw[17]
            mode = {0x02: 0x75, 0x03: 0x76, 0x05: 0x76}.get(mode_byte, mode_byte)
            if mode not in (0x70, 0x75, 0x76):
                raise ExtractionError(f'未核验的 CEX 工步类型 {mode_byte:#x}，偏移 {offset}。')
            source_mode = 0x05 if (mode_byte == 0x05 or source_mode_byte == 0x05) else mode_byte
            step_native_cycle, step_code = struct.unpack_from('<HH', raw, 20)
            if saw_cycle_marker:
                if cycle_marker is not None and cycle_marker['native_cycle'] != step_native_cycle:
                    raise ExtractionError(f'CEX 工步循环号与循环标记不一致，偏移 {offset}。')
            elif mode != 0x70:
                flag = int(mode == 0x75)
                if (cycle_marker is None or cycle_marker['direction_flag'] != flag
                        or cycle_marker['native_cycle'] != step_native_cycle):
                    cycle_marker = {'offset': offset, 'direction_flag': flag,
                                    'native_cycle': step_native_cycle, 'step_code': step_code,
                                    'synthetic': True}
                    used_synthetic_marker = True
            step = {'offset': offset, 'mode': mode, 'source_mode': source_mode, 'sub_mode': source_mode_byte,
                    'header_kind': kind, 'cycle_marker': cycle_marker, 'records': 0, 'step_code': step_code,
                    'step_native_cycle': step_native_cycle, 'timestamp': timestamp,
                    'header_signature': signature, 'steady_rest': mode == 0x70}
            if collect_runs:
                step['data_runs'] = []
        elif signature in (0xffffccc3, 0xffffccc4):
            if step is None:
                raise ExtractionError(f'CEX 记录结构无法识别，偏移 {offset}。')
            if word1 != 0:
                metadata['nonzero_data_pad_count'] = metadata.get('nonzero_data_pad_count', 0) + 1
                examples = metadata.setdefault('nonzero_data_pad_examples', [])
                if len(examples) < 32:
                    examples.append({'offset': offset, 'pad': word1})
            time_ms = struct.unpack_from('<Q', raw, 8)[0]
            voltage_V, current_A, capacity_Ah, energy_Wh = struct.unpack_from('<ffff', raw, 16)
            if (not (math.isfinite(voltage_V) and math.isfinite(current_A)
                     and math.isfinite(capacity_Ah) and math.isfinite(energy_Wh))
                    or capacity_Ah < 0):
                raise CexRecordError(f'CEX 累计容量/能量无效，偏移 {offset}。', offset, 'invalid_measurement')
            if energy_Wh < 0:
                metadata['negative_energy_record_count'] += 1
            if step.get('terminal_current_mismatch'):
                bad_offset = step['terminal_current_mismatch']['offset']
                raise CexRecordError(f'CEX 充放电方向与记录电流不一致，偏移 {bad_offset}。', bad_offset, 'current_direction')
            point = {'offset': offset, 'time_raw': time_ms, 'capacity_Ah': capacity_Ah, 'energy_Wh': energy_Wh,
                     'raw_capacity': capacity_Ah, 'raw_energy': energy_Wh,
                     'voltage_V': voltage_V, 'current_A': current_A}
            if (step['mode'] == 0x75 and current_A >= 0) or (step['mode'] == 0x76 and current_A <= 0):
                step['terminal_current_mismatch'] = point
            if step['mode'] == 0x70:
                if current_A != 0:
                    raise CexRecordError(f'CEX 静置工步电流非零，偏移 {offset}。', offset, 'current_direction')
                step['steady_rest'] = (step['steady_rest'] and current_A == 0 and
                    (not step['records'] or all(point[k] == step['first'][k] for k in ('capacity_Ah', 'energy_Wh'))))
            if step['records']:
                previous = step['last']
                if capacity_Ah < previous['capacity_Ah'] or time_ms < previous['time_raw']:
                    raise CexRecordError(f'CEX 工步内累计容量回退或时间倒退，偏移 {offset}。', offset, 'measurement_rewind')
                note_energy_decrease(metadata, previous, point, step_offset=step['offset'])
                _track_plateau_3p2v(step, voltage_V, capacity_Ah, previous)
            else:
                step['first'] = point
                _track_plateau_3p2v(step, voltage_V, capacity_Ah, None)
            step['last'] = point
            step['records'] += 1
            records += 1
            if collect_runs:
                runs = step['data_runs']
                if runs and runs[-1][1] == offset:
                    runs[-1][1] = offset + 32
                else:
                    runs.append([offset, offset + 32])
        else:
            raise ExtractionError(f'CEX 记录结构无法识别，偏移 {offset}。')
        offset += 32
    if step is not None:
        steps.append(step)
    _validate_steps_common(steps, metadata)
    return steps, references, records, blocks


def read_cex(blob, *, metadata=None, collect_runs=False):
    metadata = metadata if metadata is not None else {}
    metadata.update(empty_start_rest_steps=[], rest_resume_time_adjustments=[], retention_settings=[],
                    energy_decrease_count=0, energy_decrease_examples=[], negative_energy_record_count=0,
                    terminal_current_anomaly_count=0, terminal_current_anomalies=[],
                    resume_checkpoint_count=0, resume_checkpoints=[],
                    resume_placeholder_count=0, resume_placeholders=[])
    if len(blob) < 80 or blob[:4] != MAGIC:
        raise ExtractionError('CEX 文件头无法识别或数据被截断。')
    layout = PROFILES.get(blob[4:8])
    if layout is None:
        raise ExtractionError('此 CEX 版本尚未核验，请提供该文件及官方导出数据。')
    ranges = struct.unpack_from('<HH', blob, 24)
    if ranges not in VERIFIED_RANGES[blob[4:8]]:
        raise ExtractionError(f'此 CEX 量程/存储标志尚未核验：{ranges}。')
    mass_g = struct.unpack_from('<f', blob, 28)[0]
    if not math.isfinite(mass_g) or mass_g < 0:
        raise ExtractionError('CEX 文件内的活性物质质量无效。')
    if layout == 'float32_v5':
        steps, references, records, blocks = _read_cex_v5(blob, metadata, collect_runs=collect_runs)
        return layout, mass_g, steps, references, records, blocks
    if len(blob) % 16:
        raise CexRecordError('CEX 末条记录被截断，请等待文件写入完成。', len(blob)//16*16, 'truncated_record')
    voltage_scale = current_scale_mA = 5 / 16128
    v_range_hdr = ranges[0]
    voltage_scale_read = (5 / 16128 if layout == 'counter16'
                          else ((v_range_hdr & 0x0fff) or 5) / (32256.0 if (v_range_hdr & 0xe000) == 0xe000 else 16128.0))
    offset, records, blocks = 64, 0, 0
    steps, references = [], []
    step, cycle_marker = None, None
    pending_status = []
    while offset < len(blob):
        raw = blob[offset:offset + 16]
        signature, word1, word2, word3 = struct.unpack('<4I', raw)
        if signature == 0xffffaaaa:
            end = offset + 16 + (word1 >> 16)
            if end % 16 or end + 16 > len(blob) or blob[end:end+4] != b'\xbb\xbb\xff\xff' or blob[end+4:end+16] != raw[4:]:
                raise ExtractionError(f'CEX 配置数据块不完整：偏移 {offset}。')
            if word1 & 65535 == 0x13:
                plan = blob[offset+16:end]
                if len(plan) < 64 or plan[:4] != b'\x22\x11\x09\x88' or struct.unpack_from('<H', plan, 4)[0] not in (0x32, 0x37):
                    raise ExtractionError('CEX 工步配置版本尚未核验。')
                flags = struct.unpack_from('<H', plan, 46)[0]
                if flags not in (0, 0x8200):
                    raise ExtractionError(f'CEX 保持率参考设置尚未核验：{flags:#x}。')
                metadata['retention_settings'].append({'offset': offset, 'flags': flags})
            blocks += 1
            offset = end + 16
            continue
        if signature in (0xffffcccc, 0xffffcccd):
            kind = word1 & 65535
            if kind == 0x44:
                cycle_marker = {'offset': offset, 'direction_flag': word2, 'native_cycle': word3 >> 16}
            elif kind == 0x22:
                if step is not None:
                    steps.append(step)
                source_mode = word2 & 255
                # The float layout also stores discharge/charge as 02/03; both
                # 16B layouts store constant-voltage charge as 05. Keep the
                # original code for audit; direction comes from this code and
                # its cycle marker, with current as an integrity check.
                mode = ({0x02: 0x75, 0x03: 0x76, 0x05: 0x76}.get(source_mode, source_mode)
                        if layout == 'float16'
                        else {0x05: 0x76}.get(source_mode, source_mode))
                if mode not in (0x70, 0x75, 0x76):
                    raise ExtractionError(f'未核验的 CEX 工步类型 {mode:#x}，偏移 {offset}。')
                step = {'offset': offset, 'mode': mode, 'source_mode': source_mode, 'cycle_marker': cycle_marker,
                        'records': 0, 'step_code': word1 >> 16, 'timestamp': word3,
                        'header_signature': signature, 'steady_rest': mode == 0x70,
                        'range_code': (word2 >> 8) & 0x0f}
                if collect_runs:
                    step['data_runs'] = []
                pending_status = []
            elif kind == 0x33:
                pending_status.append({'offset': offset, 'code': word2, 'value': word3})
            elif kind in (0xb1, 0xb2):
                value = struct.unpack_from('<f', raw, 8)[0]
                if not math.isfinite(value) or value <= 0:
                    raise ExtractionError(f'无效的 CEX 保持率参考值，偏移 {offset}。')
                references.append({'offset': offset, 'kind': kind, 'value': value, 'flags': word3})
            elif kind not in ({0x33, 0x88, 0x91, 0x92} if layout == 'counter16' else {0x33, 0x88, 0x23}):
                raise ExtractionError(f'未核验的 CEX 控制记录 {kind:#x}，偏移 {offset}。')
        else:
            if step is None or signature >> 16 == 0xffff:
                raise ExtractionError(f'CEX 记录结构无法识别，偏移 {offset}。')
            if raw == bytes(16) and is_resume_placeholder(blob, offset, step):
                metadata['resume_placeholder_count'] += 1
                if len(metadata['resume_placeholders']) < 32:
                    metadata['resume_placeholders'].append({'offset': offset, 'step_offset': step['offset'],
                        'previous_offset': step['last']['offset'], 'next_data_offset': offset+96,
                        'reason': 'zero_slot_before_verified_pause_resume_handshake'})
                offset += 16
                continue
            time_raw, voltage, current = struct.unpack_from('<Ihh', raw)
            if layout == 'counter16':
                raw_capacity, raw_energy = struct.unpack_from('<If', raw, 8)
                capacity = raw_capacity * current_scale_mA / 3600 / 1000
                energy = raw_energy * current_scale_mA * voltage_scale / 3600 / 1000
            else:
                capacity, energy = struct.unpack_from('<ff', raw, 8)
                raw_capacity, raw_energy = capacity, energy
            if not math.isfinite(capacity) or capacity < 0 or not math.isfinite(energy):
                raise CexRecordError(f'CEX 累计容量/能量无效，偏移 {offset}。', offset, 'invalid_measurement')
            if energy < 0:
                metadata['negative_energy_record_count'] += 1
            if step.get('terminal_current_mismatch'):
                # An interior mismatch is never a terminal switching sample.
                bad_offset = step['terminal_current_mismatch']['offset']
                raise CexRecordError(f'CEX 充放电方向与记录电流不一致，偏移 {bad_offset}。', bad_offset, 'current_direction')
            point = {'offset': offset, 'time_raw': time_raw, 'capacity_Ah': capacity, 'energy_Wh': energy,
                     'raw_capacity': raw_capacity, 'raw_energy': raw_energy,
                     'voltage_raw': voltage, 'current_raw': current,
                     'voltage_V': voltage * voltage_scale_read}
            if (step['mode'] == 0x75 and current >= 0) or (step['mode'] == 0x76 and current <= 0):
                step['terminal_current_mismatch'] = point
            if step['mode'] == 0x70:
                step['steady_rest'] = (step['steady_rest'] and current == 0 and
                    (not step['records'] or all(point[k] == step['first'][k] for k in ('capacity_Ah', 'energy_Wh'))))
            if step['records']:
                previous = step['last']
                decreasing_capacity = capacity < previous['capacity_Ah']
                decreasing_time = point['time_raw'] < previous['time_raw']
                # A verified pause/resume may restore an earlier rest timer.
                # Require a steady zero-current rest with unchanged Q/E and a
                # complete handshake, then require the rest timer to catch up.
                resume_tick = (layout == 'counter16' and step['mode'] == 0x70 and current == 0
                    and step['steady_rest'] and decreasing_time
                    and time_raw >= step['first']['time_raw']
                    and all(point[k] == previous[k] for k in ('capacity_Ah', 'energy_Wh'))
                    and verified_counter_resume(blob, pending_status, previous['offset'], offset))
                checkpoint = (step['mode'] in (0x75, 0x76) and decreasing_time and decreasing_capacity
                    and (verified_float_resume(blob, pending_status, previous['offset'], offset)
                         or verified_counter_resume(blob, pending_status, previous['offset'], offset))
                    and time_raw >= step['first']['time_raw'] and capacity >= step['first']['capacity_Ah'])
                if (decreasing_capacity or (decreasing_time and not resume_tick)) and not checkpoint:
                    raise CexRecordError(f'CEX 工步内累计容量回退或时间倒退，偏移 {offset}。', offset, 'measurement_rewind')
                if checkpoint:
                    if 'plateau_3p2v_Ah' in step and point['voltage_V'] >= PLATEAU_VOLTAGE_V and capacity < step['plateau_3p2v_Ah']:
                        step.pop('plateau_3p2v_Ah', None)
                    # A file cut during recovery has ambiguous native endpoint
                    # behavior. Require later data in this step to reach the
                    # pre-pause time AND capacity before accepting the step.
                    pending = step.get('_resume_pending', previous)
                    step['_resume_pending'] = {
                        'time_raw': max(pending['time_raw'], previous['time_raw']),
                        'capacity_Ah': max(pending['capacity_Ah'], previous['capacity_Ah']),
                        'offset': offset}
                    metadata['resume_checkpoint_count'] += 1
                    if len(metadata['resume_checkpoints']) < 32:
                        metadata['resume_checkpoints'].append({'step_offset': step['offset'],
                            'previous': dict(previous), 'restored': dict(point),
                            'status_events': list(pending_status), 'layout': layout,
                            'reason': 'verified_pause_resume_checkpoint'})
                # Native LAND also retains decreasing/negative energy. Near
                # zero voltage it need not increase with charge throughput.
                note_energy_decrease(metadata, previous, point, step_offset=step['offset'])
                if resume_tick:
                    prior = step.get('_rest_resume_pending', previous)
                    step['_rest_resume_pending'] = {'time_raw': max(prior['time_raw'], previous['time_raw']), 'offset': offset}
                    metadata['rest_resume_time_adjustments'].append({'offset': offset,
                        'previous_offset': previous['offset'], 'previous_time_raw': previous['time_raw'],
                        'time_raw': time_raw, 'status_events': list(pending_status)})
                _track_plateau_3p2v(step, point['voltage_V'], capacity, previous)
            else:
                step['first'] = point
                _track_plateau_3p2v(step, point['voltage_V'], capacity, None)
            recovery = step.get('_resume_pending')
            if recovery and time_raw >= recovery['time_raw'] and capacity >= recovery['capacity_Ah']:
                step.pop('_resume_pending')
                for event in metadata['resume_checkpoints']:
                    if event['step_offset'] == step['offset'] and 'recovered_at_offset' not in event:
                        event['recovered_at_offset'] = offset
            rest_recovery = step.get('_rest_resume_pending')
            if rest_recovery and time_raw >= rest_recovery['time_raw']:
                step.pop('_rest_resume_pending')
                for event in metadata['rest_resume_time_adjustments']:
                    if 'recovered_at_offset' not in event:
                        event['recovered_at_offset'] = offset
            step['last'] = point
            step['records'] += 1
            records += 1
            if collect_runs:
                runs = step['data_runs']
                if runs and runs[-1][1] == offset:
                    runs[-1][1] = offset + 16
                else:
                    runs.append([offset, offset + 16])
            pending_status = []
        offset += 16
    if step is not None:
        steps.append(step)
    # Some counter-format files start with an empty rest before the actual rest.
    # It contains no measurement and does not represent a charge/discharge cycle.
    if (len(steps) >= 2 and not steps[0]['records'] and layout == 'counter16'
            and steps[0]['mode'] == steps[1]['mode'] == 0x70 and steps[1]['records']
            and steps[0]['cycle_marker'] == steps[1]['cycle_marker']
            and steps[0]['timestamp'] <= steps[1]['timestamp']):
        metadata['empty_start_rest_steps'].append(steps[0]['offset'])
        steps = steps[1:]
    _validate_steps_common(steps, metadata)
    return layout, mass_g, steps, references, records, blocks


def extract(path: Path, *, cycle_mode='auto', allow_tail_skip=True):
    path = Path(path)
    blob = path.read_bytes()
    result, _, _ = _extract_with_context(blob, path, cycle_mode=cycle_mode,
                                         allow_tail_skip=allow_tail_skip, collect_runs=False)
    return result


def _extract_with_context(blob, path, *, cycle_mode='auto', allow_tail_skip=True, collect_runs=False):
    try:
        result, ctx = _extract_blob_with_context(blob, path, cycle_mode=cycle_mode, collect_runs=collect_runs)
        return result, blob, ctx
    except CexRecordError as original:
        if not allow_tail_skip:
            raise
        from land_tail import last_cycle_boundary
        boundary = last_cycle_boundary(blob, cycle_mode, original.offset)
        if boundary is None:
            raise
        try:
            prefix = blob[:boundary]
            result, ctx = _extract_blob_with_context(prefix, path, cycle_mode=cycle_mode, collect_runs=collect_runs)
        except ExtractionError:
            raise original
        if not result['cycles'] or not result['cycles'][-1]['has_both_directions']:
            raise original
        omitted = {'cycle': len(result['cycles'])+1, 'start_offset': boundary,
                   'byte_count': len(blob)-boundary, 'error_offset': original.offset,
                   'error_kind': original.kind, 'error': str(original)}
        result['audit'].update(tail_cycle_omitted=True, omitted_tail=omitted)
        result['source_sha256'] = hashlib.sha256(blob).hexdigest()
        result['warnings'].append(f"部分提取：第 {omitted['cycle']} 圈异常，已跳过尾圈，仅导出前 {len(result['cycles'])} 圈。原文件未修改。")
        return result, prefix, ctx


def _extract_blob(blob, path, *, cycle_mode):
    result, _ = _extract_blob_with_context(blob, path, cycle_mode=cycle_mode, collect_runs=False)
    return result


def _extract_blob_with_context(blob, path, *, cycle_mode, collect_runs=False):
    metadata = {}
    layout, mass_g, steps, references, record_count, blocks = read_cex(
        blob, metadata=metadata, collect_runs=collect_runs)
    groups = []
    for step in steps:
        if step['mode'] == 0x70:
            continue
        marker = step['cycle_marker']
        if marker is None or marker['direction_flag'] != (1 if step['mode'] == 0x75 else 0):
            raise ExtractionError(f'CEX 缺少匹配的循环标记，偏移 {step["offset"]}。')
        if groups and groups[-1][0]['cycle_marker']['offset'] == marker['offset']:
            previous = groups[-1][-1]
            if (step['timestamp'] < previous['timestamp'] or step['mode'] != previous['mode']
                    or any(step['first'][k] < previous['last'][k] for k in ('time_raw', 'capacity_Ah'))):
                raise ExtractionError('CEX 工步恢复时累计量不连续，无法安全合并。')
            note_energy_decrease(metadata, previous['last'], step['first'], step_offset=step['offset'], boundary=True)
            groups[-1].append(step)
        else:
            if step['first']['capacity_Ah'] or step['first']['energy_Wh']:
                raise ExtractionError('CEX 首条充放电记录累计量非零，可能缺少前段数据。')
            groups.append([step])
    if not groups:
        raise ExtractionError('CEX 中没有充放电数据。')
    policy = select_statistics(blob, cycle_mode)
    first_mode = policy['first_mode']
    settings = {setting['flags'] for setting in metadata['retention_settings']}
    if len(settings) > 1:
        raise ExtractionError('测试中修改了保持率参考设置，此组合尚未核验。')
    first_charge_reference = settings == {0x8200}
    if first_charge_reference and (first_mode != DISCHARGE or references):
        raise ExtractionError('首圈充电参考与所选循环口径/参考事件组合尚未核验。')
    cycles, assignment = assign_cycles(groups, layout, first_mode)
    # Stored B1/B2 baselines work with either verified statistics direction.
    if any(r['flags'] != 0x8200 for r in references):
        raise ExtractionError('此蓝电参考值的标志尚未核验，无法确认保持率。')
    rows, previous_capacity, previous_energy = [], None, None
    first_capacity, first_energy = None, None
    reference_index, qref, eref = 0, None, None
    has_qref = any(r['kind'] == 0xb1 for r in references)
    has_eref = any(r['kind'] == 0xb2 for r in references)
    for index, cycle in enumerate(cycles, 1):
        charge = [g for g in cycle if g[0]['mode'] == 0x76]
        discharge = [g for g in cycle if g[0]['mode'] == 0x75]
        qch = sum(g[-1]['last']['capacity_Ah'] for g in charge)
        qdis = sum(g[-1]['last']['capacity_Ah'] for g in discharge)
        ech = sum(g[-1]['last']['energy_Wh'] for g in charge)
        edis = sum(g[-1]['last']['energy_Wh'] for g in discharge)
        retained = discharge if first_mode == CHARGE else charge
        qret, eret = (qdis, edis) if first_mode == CHARGE else (qch, ech)
        # A reference set during the following rest belongs to this cycle.
        # Use the next cycle's marker as the boundary, not the active endpoint.
        end = cycles[index][0][0]['cycle_marker']['offset'] - 1 if index < len(cycles) else len(blob) - 1
        while reference_index < len(references) and references[reference_index]['offset'] <= end:
            reference = references[reference_index]
            if reference['kind'] == 0xb1: qref = reference
            else: eref = reference
            reference_index += 1
        if retained and first_capacity is None:
            first_capacity, first_energy = qret, eret
        capacity_base = first_capacity if first_charge_reference else previous_capacity
        energy_base = first_energy if first_charge_reference else previous_energy
        retention = (percentage(qret, qref['value']) if qref else 100.0) if has_qref else (percentage(qret, capacity_base) if capacity_base else 100.0)
        energy_retention = (percentage(eret, eref['value']) if eref else 100.0) if has_eref else (percentage(eret, energy_base) if energy_base else 100.0)
        if not retained:
            retention = energy_retention = 0.0
        efficiency = percentage(qdis, qch) if first_mode == CHARGE else percentage(qch, qdis)
        if not (charge and discharge): efficiency = 0.0
        qdis_main = discharge[0][0]['last']['capacity_Ah'] if discharge else 0.0
        main_efficiency = percentage(qdis_main, qch) if first_mode == CHARGE else percentage(qch, qdis_main)
        if not (charge and discharge): main_efficiency = 0.0
        q_3p2v_Ah, ratio_3p2v = None, None
        if discharge and qdis > 0:
            q_offset = 0.0
            for g in discharge:
                for seg in g:
                    if 'plateau_3p2v_Ah' in seg:
                        q_3p2v_Ah = q_offset + seg['plateau_3p2v_Ah']
                        break
                if q_3p2v_Ah is not None:
                    break
                q_offset += g[-1]['last']['capacity_Ah']
            if q_3p2v_Ah is None:
                q_3p2v_Ah = qdis
            ratio_3p2v = max(0.0, min(100.0, q_3p2v_Ah / qdis * 100.0))
        rows.append({'cycle': index, 'charge_specific_capacity_mAh_g': qch * 1000 / mass_g if mass_g else None,
                     'discharge_specific_capacity_mAh_g': qdis * 1000 / mass_g if mass_g else None,
                     'charge_capacity_mAh': qch * 1000, 'discharge_capacity_mAh': qdis * 1000,
                     'efficiency_percent': efficiency,
                     'charge_specific_energy_Wh_kg': ech * 1000 / mass_g if mass_g else None,
                     'discharge_specific_energy_Wh_kg': edis * 1000 / mass_g if mass_g else None,
                     'capacity_retention_percent': retention, 'energy_retention_percent': energy_retention,
                     'main_discharge_specific_capacity_mAh_g': qdis_main * 1000 / mass_g if mass_g else None,
                     'main_discharge_capacity_mAh': qdis_main * 1000,
                     'main_discharge_efficiency_percent': main_efficiency,
                     'discharge_3p2v_ratio_percent': ratio_3p2v,
                     'charge_energy_Wh': ech, 'discharge_energy_Wh': edis,
                     'charge_energy_mWh': ech * 1000, 'discharge_energy_mWh': edis * 1000,
                     'has_both_directions': bool(charge and discharge),
                     'capacity_reference': qref, 'energy_reference': eref,
                     'source_step_endpoints': [{'mode': g[0]['mode'], 'native_cycle': g[0]['cycle_marker']['native_cycle'],
                                                'cycle_marker_offset': g[0]['cycle_marker']['offset'], 'source_modes': [s['source_mode'] for s in g], 'segments': [s['offset'] for s in g],
                                                'last': g[-1]['last']} for g in cycle]})
        previous_capacity, previous_energy = qret, eret
    audit = {'layout': layout, 'record_count': record_count, 'step_count': len(steps), **metadata,
             'statistics_policy': policy, 'cycle_assignment': assignment,
             'storage_flags': list(struct.unpack_from('<HH', blob, 24)),
             'source_step_modes': sorted({s['source_mode'] for s in steps}),
             'cycle_count': len(rows), 'cycle_first_direction': 'charge' if first_mode == 0x76 else 'discharge',
             'embedded_blocks_skipped': blocks, 'reference_events': references,
             'percentage_display_limit': 999.0,
             'continued_steps': sum(len(g) > 1 for g in groups),
             'capacity_retention_mode': 'first_charge' if first_charge_reference else 'file_reference' if has_qref else 'previous_' + policy['retention_direction'],
             'energy_retention_mode': 'first_charge' if first_charge_reference else 'file_reference' if has_eref else 'previous_' + policy['retention_direction']}
    if layout == 'float32_v5':
        audit['verification_note'] = V5_VERIFICATION_NOTE
    result = {'extractor_version': EXTRACTOR_VERSION, 'format': 'land_cex', 'source_file': str(path.resolve()),
              'source_sha256': hashlib.sha256(blob).hexdigest(),
              'sample_name': {'value': path.stem, 'source': 'input_filename_stem'},
              'mass_mg': mass_g * 1000 if mass_g else None, 'mass_source': 'CEX offset 28: float32 grams',
              'capacity_basis': 'specific' if mass_g else 'absolute',
              'warnings': [] if mass_g else ['文件未填写活性质量，导出容量（mAh）和能量（mWh）。'],
              'audit': audit,
              'cycles': rows}
    return result, (layout, mass_g, steps, groups, cycles, policy)


_STANDARD_MA_FULL_SCALES = (0.05, 0.1, 0.2, 0.5, 1.0, 2.0, 5.0, 10.0, 20.0,
                            50.0, 100.0, 200.0, 500.0, 1000.0, 2000.0, 5000.0)
_FLOAT16_C005_RANGE_MA = {4: 5.0, 5: 1.0}


def _detect_16b_time_hz(blob, layout, steps):
    if blob[4:8] == b'\x07\x00\x04\x00':
        return 100.0
    ratios = []
    for cur, nxt in zip(steps, steps[1:]):
        d_ts = nxt['timestamp'] - cur['timestamp']
        dt_raw = cur['last']['time_raw'] - cur['first']['time_raw']
        if d_ts >= 10 and dt_raw > 0:
            ratios.append(dt_raw / d_ts)
    if ratios:
        ratios.sort()
        med = ratios[len(ratios) // 2]
        for hz in (1.0, 100.0, 1000.0):
            if abs(med - hz) / hz <= 0.10:
                return hz
    if layout == 'counter16':
        q_ratios = []
        for s in steps:
            if s['mode'] == 0x70:
                continue
            dt_raw = s['last']['time_raw'] - s['first']['time_raw']
            dq_raw = s['last']['raw_capacity'] - s['first']['raw_capacity']
            mid_i = 0.5 * (abs(s['first']['current_raw']) + abs(s['last']['current_raw']))
            if dt_raw > 0 and dq_raw > 0 and mid_i > 0:
                q_ratios.append(mid_i * dt_raw / dq_raw)
        if q_ratios:
            q_ratios.sort()
            med = q_ratios[len(q_ratios) // 2]
            for hz in (1.0, 100.0, 1000.0):
                if abs(med - hz) / hz <= 0.10:
                    return hz
    return 1.0 if layout == 'counter16' else 100.0


def _float16_current_scale_mA(ranges, step, t_step, i_raw, q_Ah, np):
    if ranges == (5, 5):
        return 5.0 / 16128.0
    i_range = ranges[1]
    fallback = ((i_range & 0x0fff) or 5) / 32256.0
    if step['mode'] == 0x70:
        return fallback
    known_fs = _FLOAT16_C005_RANGE_MA.get(step.get('range_code')) if ranges == (0xe005, 0xc005) else None
    known = known_fs / 32256.0 if known_fs is not None else None
    dt = np.diff(t_step)
    pos = dt > 0
    int_iraw_h = float(np.sum(0.5 * (np.abs(i_raw[1:][pos]) + np.abs(i_raw[:-1][pos])) * (dt[pos] / 3600.0))) if len(dt) else 0.0
    dq_mAh = (float(q_Ah[-1]) - float(q_Ah[0])) * 1000.0
    if int_iraw_h > 0 and dq_mAh > 0:
        est = dq_mAh / int_iraw_h
        if known is not None and abs(est - known) / known <= 0.05:
            return known
        est_fs = est * 32256.0
        for std_fs in _STANDARD_MA_FULL_SCALES:
            if abs(est_fs - std_fs) / std_fs <= 0.02:
                return std_fs / 32256.0
        return est
    return known if known is not None else fallback


def read_land_cell(path, *, cycle_mode='auto', allow_tail_skip=True):
    """Read a LAND .cex file (counter16 / float16 / float32_v5) into a point-level CellData.

    Continued sub-steps under the same cycle marker (such as CV charge 0x05
    following CC charge 0x76/0x03 or split discharge across a rest) subtract
    the preceding segment's final capacity/energy so every Step reports its own
    incremental Q/E starting from 0 and cycle totals never double-count.
    """
    import numpy as np
    from cell_model import assemble

    path = Path(path)
    blob = path.read_bytes()
    result, used_blob, ctx = _extract_with_context(
        blob, path, cycle_mode=cycle_mode, allow_tail_skip=allow_tail_skip, collect_runs=True)
    layout, mass_g, steps, groups, cycles, policy = ctx

    step_cycle = {}
    step_base = {}
    for cycle_idx, cycle_groups in enumerate(cycles, 1):
        for group in cycle_groups:
            for seg_idx, seg in enumerate(group):
                step_cycle[seg['offset']] = cycle_idx
                if seg_idx == 0:
                    step_base[seg['offset']] = (0.0, 0.0)
                else:
                    prev_last = group[seg_idx - 1]['last']
                    step_base[seg['offset']] = (prev_last['capacity_Ah'], prev_last['energy_Wh'])

    if layout == 'float32_v5':
        rec_dtype = np.dtype([
            ('magic', '<u4'), ('pad', '<u4'), ('t_ms', '<u8'),
            ('V', '<f4'), ('I', '<f4'), ('Q', '<f4'), ('E', '<f4'),
        ])
        rec_size = 32
    elif layout == 'float16':
        rec_dtype = np.dtype([('t', '<u4'), ('v', '<i2'), ('i', '<i2'), ('q', '<f4'), ('e', '<f4')])
        rec_size = 16
    else:
        rec_dtype = np.dtype([('t', '<u4'), ('v', '<i2'), ('i', '<i2'), ('q', '<u4'), ('e', '<f4')])
        rec_size = 16

    ranges = struct.unpack_from('<HH', used_blob, 24)
    if layout == 'counter16':
        v_scale = i_scale_c16 = 5.0 / 16128.0
        time_hz = _detect_16b_time_hz(used_blob, layout, steps)
    elif layout == 'float16':
        v_range = ranges[0]
        v_scale = ((v_range & 0x0fff) or 5) / (32256.0 if (v_range & 0xe000) == 0xe000 else 16128.0)
        time_hz = _detect_16b_time_hz(used_blob, layout, steps)

    t_parts, v_parts, i_parts, q_parts, e_parts, run_parts = [], [], [], [], [], []
    cycle_of_run, mode_of_run = {}, {}
    first_active_cycle = 1
    last_active_cycle = None
    t_bias = 0.0
    prev_t_end = None

    for run_idx, s in enumerate(steps):
        runs = s.get('data_runs', ())
        if not runs:
            continue
        if len(runs) == 1:
            a, b = runs[0]
            rec = np.frombuffer(used_blob, dtype=rec_dtype, count=(b - a) // rec_size, offset=a)
        else:
            rec = np.concatenate([
                np.frombuffer(used_blob, dtype=rec_dtype, count=(b - a) // rec_size, offset=a)
                for a, b in runs
            ])
        n_pts = len(rec)
        if n_pts == 0:
            continue

        if layout == 'float32_v5':
            t_step = rec['t_ms'].astype(np.float64) / 1000.0
            v_step = rec['V'].astype(np.float64)
            i_step = rec['I'].astype(np.float64) * 1000.0
            q_Ah = rec['Q'].astype(np.float64)
            e_Wh = rec['E'].astype(np.float64)
        elif layout == 'float16':
            t_step = rec['t'].astype(np.float64) / time_hz
            v_step = rec['v'].astype(np.float64) * v_scale
            i_raw = rec['i'].astype(np.float64)
            q_Ah = rec['q'].astype(np.float64)
            e_Wh = rec['e'].astype(np.float64)
            i_scale = _float16_current_scale_mA(ranges, s, t_step, i_raw, q_Ah, np)
            i_step = i_raw * i_scale
        else:
            t_step = rec['t'].astype(np.float64) / time_hz
            v_step = rec['v'].astype(np.float64) * v_scale
            i_step = rec['i'].astype(np.float64) * i_scale_c16
            q_Ah = rec['q'].astype(np.float64) * i_scale_c16 / 3600.0 / 1000.0
            e_Wh = rec['e'].astype(np.float64) * i_scale_c16 * v_scale / 3600.0 / 1000.0

        if prev_t_end is not None and (float(t_step[0]) + t_bias) < prev_t_end:
            t_bias = prev_t_end - float(t_step[0])
        if t_bias:
            t_step = t_step + t_bias
        prev_t_end = float(t_step[-1])

        if s['mode'] == 0x70:
            cyc = last_active_cycle if last_active_cycle is not None else first_active_cycle
            q_step = np.zeros(n_pts, dtype=np.float64)
            e_step = np.zeros(n_pts, dtype=np.float64)
            mode_label = 'Rest'
        else:
            cyc = step_cycle[s['offset']]
            last_active_cycle = cyc
            base_q, base_e = step_base[s['offset']]
            q_step = np.maximum(0.0, (q_Ah - base_q) * 1000.0)
            e_step = (e_Wh - base_e) * 1000.0
            mode_label = 'CV_Chg' if s['source_mode'] == 0x05 else ('CC_Chg' if s['mode'] == CHARGE else 'CC_DChg')

        cycle_of_run[run_idx] = cyc
        mode_of_run[run_idx] = mode_label
        t_parts.append(t_step)
        v_parts.append(v_step)
        i_parts.append(i_step)
        q_parts.append(q_step)
        e_parts.append(e_step)
        run_parts.append(np.full(n_pts, run_idx, dtype=np.int64))

    t_all = np.concatenate(t_parts)
    t_all = t_all - t_all[0]
    v_all = np.concatenate(v_parts)
    i_all = np.concatenate(i_parts)
    q_all = np.concatenate(q_parts)
    e_all = np.concatenate(e_parts)
    run_all = np.concatenate(run_parts)

    start_time = None
    first_ts = steps[0]['timestamp'] if steps else 0
    if first_ts >= 86400:
        try:
            start_time = _dt.datetime.fromtimestamp(first_ts)
        except (OverflowError, OSError, ValueError):
            start_time = None

    source_label = {'float32_v5': 'LAND .cex (v5)', 'float16': 'LAND .cex (float16)',
                    'counter16': 'LAND .cex (counter16)'}[layout]
    info = {
        'format': 'land_cex',
        'layout': layout,
        'mass_g': mass_g if mass_g > 0 else None,
        'mass_mg': mass_g * 1000.0 if mass_g > 0 else None,
        'statistics_policy': policy,
        'cycle_count': len(result['cycles']),
        'storage_flags': list(ranges),
        'tail_cycle_omitted': bool(result['audit'].get('tail_cycle_omitted', False)),
        'cell_name': result['audit'].get('trailer_cell_name', path.stem),
    }
    if layout == 'float32_v5':
        info['verification_note'] = V5_VERIFICATION_NOTE

    return assemble(
        path=path,
        source=source_label,
        t=t_all,
        V=v_all,
        I=i_all,
        Q=q_all,
        E=e_all,
        run_id=run_all,
        cycle_of_run=cycle_of_run,
        mode_of_run=mode_of_run,
        start_time=start_time,
        warnings=list(result['warnings']),
        info=info,
    )
