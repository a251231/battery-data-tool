"""Conservative one-cycle fallback; boundaries never come from numeric values."""
import struct

from land_statistics import select_statistics, DISCHARGE
from neware_extract import ExtractionError


def _last_cycle_boundary_v5(blob, first_flag, error_offset):
    if len(blob) < 96:
        return None
    allowed = {0x33, 0x55, 0x88}
    markers, sensitive = [], []
    offset, previous_time, active_for_marker = 64, None, False
    marker, mode = None, None
    saw_cycle_marker, used_synthetic_marker = False, False
    end = 64 + (len(blob) - 64) // 32 * 32
    while offset < end:
        if offset + 32 > end:
            return None
        signature, word1, word2, word3 = struct.unpack_from('<4I', blob, offset)
        if signature == 0xffffaaaa:
            kind = word1 & 0xffff
            payload_len = (word1 >> 16) * 16 if kind == 0x15 else (word1 >> 16)
            trailer = offset + 32 + payload_len
            if (trailer % 16 or trailer + 32 > end
                    or blob[trailer:trailer + 4] != b'\xbb\xbb\xff\xff'
                    or blob[trailer + 4:trailer + 32] != blob[offset + 4:offset + 32]):
                return None
            if kind == 0x15:
                sensitive.append(offset)
            offset = trailer + 32
            continue
        if signature == 0xffffccc1:
            kind = word1 & 0xffff
            if kind == 0x44:
                if used_synthetic_marker:
                    return None
                saw_cycle_marker = True
                flag, native = word2, word3 & 0xffff
                if flag not in (0, 1):
                    return None
                marker = (offset, flag, native)
                active_for_marker = False
            elif kind in (0xb1, 0xb2):
                sensitive.append(offset)
            elif kind not in allowed:
                return None
        elif signature == 0xffffccc2:
            kind = word1 & 0xffff
            if kind not in (0x22, 0x25):
                return None
            ts = struct.unpack_from('<Q', blob, offset + 8)[0]
            mode_byte = blob[offset + 16]
            mode = {0x02: 0x75, 0x03: 0x76, 0x05: 0x76}.get(mode_byte, mode_byte)
            if mode not in (0x70, 0x75, 0x76):
                return None
            if previous_time is not None and ts < previous_time:
                return None
            previous_time = ts
            step_native = struct.unpack_from('<H', blob, offset + 20)[0]
            if saw_cycle_marker:
                if marker is not None and marker[2] != step_native:
                    return None
            elif mode != 0x70:
                flag = int(mode == DISCHARGE)
                if marker is None or marker[1] != flag or marker[2] != step_native:
                    marker = (offset, flag, step_native)
                    used_synthetic_marker = True
                    active_for_marker = False
            if mode != 0x70:
                if not marker or marker[1] != int(mode == DISCHARGE):
                    return None
                if not markers or marker[0] != markers[-1][0]:
                    _, flag, native = marker
                    if markers:
                        if flag == markers[-1][1]:
                            return None
                        if native != markers[-1][2] + int(flag == 0):
                            return None
                    elif native not in ((0, 1) if flag == 0 else (0,)):
                        return None
                    markers.append(marker)
                active_for_marker = True
        elif signature in (0xffffccc3, 0xffffccc4):
            if mode is None:
                return None
        else:
            return None
        offset += 32
    if not active_for_marker:
        return None
    # A partial control or block record cannot certify the final cycle boundary;
    # only a truncated data record (0xffffccc3/0xffffccc4) may be discarded.
    if len(blob) != end and (len(blob) - end < 4
            or struct.unpack_from('<I', blob, end)[0] not in (0xffffccc3, 0xffffccc4)):
        return None
    candidates = [m[0] for m in markers if m[1] == first_flag]
    if not candidates:
        return None
    boundary = candidates[-1]
    if error_offset < boundary or any(pos >= boundary for pos in sensitive):
        return None
    return boundary


def last_cycle_boundary(blob, cycle_mode, error_offset):
    """Return one certified final boundary, or None; never repeatedly trim.

    Scan the whole structural stream so a later cycle prevents discarding an
    interior error. References or retention configuration in the discarded
    suffix could affect earlier rows, so those combinations remain strict.
    The retained prefix is independently decoded and assigned by the caller.
    """
    if len(blob) < 80 or blob[:4] != b'\x10\x11\x09\x88':
        return None
    try:
        policy = select_statistics(blob, cycle_mode)
    except ExtractionError:
        return None
    first_flag = int(policy['first_mode'] == DISCHARGE)
    version = blob[4:8]
    if version == b'\x00\x00\x05\x00':
        return _last_cycle_boundary_v5(blob, first_flag, error_offset)
    if version not in (b'\x02\x01\x01\x00', b'\x07\x00\x04\x00', b'\x01\x00\x04\x00'):
        return None
    counter = version == b'\x02\x01\x01\x00'
    allowed = {0x33, 0x88, 0x91, 0x92} if counter else {0x33, 0x88, 0x23}
    markers, sensitive = [], []
    offset, previous_time, active_for_marker = 64, None, False
    marker, mode = None, None
    end = len(blob)//16*16
    while offset < end:
        signature, word1, word2, word3 = struct.unpack_from('<4I', blob, offset)
        if signature == 0xffffaaaa:
            trailer = offset+16+(word1 >> 16)
            if (trailer % 16 or trailer+16 > end
                    or blob[trailer:trailer+4] != b'\xbb\xbb\xff\xff'
                    or blob[trailer+4:trailer+16] != blob[offset+4:offset+16]):
                return None
            if word1 & 65535 == 0x13:
                sensitive.append(offset)
            offset = trailer+16
            continue
        if signature in (0xffffcccc, 0xffffcccd):
            kind = word1 & 65535
            if kind == 0x44:
                flag, native = word2, word3 >> 16
                if flag not in (0, 1):
                    return None
                marker = (offset, flag, native)
                active_for_marker = False
            elif kind == 0x22:
                source_mode = word2 & 255
                mode = ({5: 0x76}.get(source_mode, source_mode) if counter
                        else {2: 0x75, 3: 0x76, 5: 0x76}.get(source_mode, source_mode))
                if mode not in (0x70, 0x75, 0x76): return None
                if previous_time is not None and word3 < previous_time: return None
                previous_time = word3
                if mode != 0x70:
                    if not marker or marker[1] != int(mode == DISCHARGE): return None
                    # Startup rest may have its own unused cycle marker. Only
                    # active groups define cycles, as in the strict assignment.
                    if not markers or marker[0] != markers[-1][0]:
                        _, flag, native = marker
                        if markers:
                            if flag == markers[-1][1]: return None
                            if not counter and native != markers[-1][2]+int(flag == 0): return None
                        elif not counter and native not in ((0, 1) if flag == 0 else (0,)):
                            return None
                        if counter and native != 0: return None
                        markers.append(marker)
                    active_for_marker = True
            elif kind in (0xb1, 0xb2):
                sensitive.append(offset)
            elif kind not in allowed:
                return None
        elif signature >> 16 == 0xffff or mode is None:
            return None
        offset += 16
    if not active_for_marker: return None
    # A partial control marker cannot certify the final cycle boundary.
    if len(blob) != end and (len(blob)-end < 4 or struct.unpack_from('<I', blob, end)[0] >> 16 == 0xffff):
        return None
    candidates = [m[0] for m in markers if m[1] == first_flag]
    if not candidates: return None
    boundary = candidates[-1]
    if error_offset < boundary or any(pos >= boundary for pos in sensitive):
        return None
    return boundary
