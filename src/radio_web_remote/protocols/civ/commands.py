"""CI-V command builders and reply parsers.

These assemble bytes only. Whether a radio model supports a command, and the
document that says so, lives in that model's capability table
(radios/icom/*.py). A driver refuses to send a command its model's table
does not list.

Command numbers below are from the Icom IC-7300 Full Manual, p. 19-3
(Command table), p. 19-7 (1C 00) and p. 19-8 (Data content description).
Other models cite their own documents in their tables.
"""

from __future__ import annotations

from enum import Enum

from radio_web_remote.protocols.civ.bcd import FREQ_BYTES, decode_frequency, encode_frequency


class CivCommand(Enum):
    """Command identities, as (command byte, sub command bytes)."""

    TRANSCEIVE_FREQUENCY = (0x00, b"")  # radio -> controller, unsolicited
    TRANSCEIVE_MODE = (0x01, b"")  # radio -> controller, unsolicited
    READ_FREQUENCY = (0x03, b"")
    READ_MODE = (0x04, b"")
    SET_FREQUENCY = (0x05, b"")
    SET_MODE = (0x06, b"")
    TX_STATE = (0x1C, b"\x00")  # read with no data, set with 00 (RX) / 01 (TX)
    READ_TX_FREQUENCY = (0x1C, b"\x03")  # read only; same 5-byte format as 03
    READ_ID = (0x19, b"\x00")  # read the transceiver ID; reply 19 00 + ID
    # VFO and memory. 07 alone selects VFO mode; 08 + 2-byte BCD channel sets
    # the memory channel (staying in VFO mode) and 08 alone selects memory mode;
    # 09 writes the VFO into the set channel (hardware, 2026-11-30: H7300-19, H9700-11).
    VFO_MODE = (0x07, b"")
    MEMORY_MODE = (0x08, b"")
    MEMORY_WRITE = (0x09, b"")
    MEMORY_CONTENTS = (0x1A, b"\x00")  # read/write one channel; layout per model
    # Tones (FM): on/off flags, and the frequencies / DTCS code they use.
    REPEATER_TONE = (0x16, b"\x42")  # 00 OFF / 01 ON
    TONE_SQUELCH = (0x16, b"\x43")  # 00 OFF / 01 ON
    DTCS = (0x16, b"\x4b")  # 00 OFF / 01 ON
    TONE_FREQUENCY = (0x1B, b"\x00")  # 3 bytes: 00, 100 Hz|10 Hz, 1 Hz|0.1 Hz
    TSQL_FREQUENCY = (0x1B, b"\x01")
    DTCS_CODE = (0x1B, b"\x02")  # 3 bytes: TX|RX polarity, 0|digit 1, digit 2|digit 3
    SPLIT = (0x0F, b"")  # read: + 00 OFF / 01 ON, and on some models 11 DUP- / 12 DUP+ / 13 RPS
    # Dual-band radios (IC-9700). MAIN/SUB are bands, not VFO A/B.
    BAND_EXCHANGE = (0x07, b"\xb0")  # swap MAIN and SUB
    BAND_MAIN = (0x07, b"\xd0")  # select MAIN
    BAND_SUB = (0x07, b"\xd1")  # select SUB
    BAND_SELECTION = (0x07, b"\xd2")  # read: + 00 MAIN / 01 SUB selected
    DUALWATCH = (0x16, b"\x59")  # SUB receiver 00 OFF / 01 ON
    SATELLITE = (0x16, b"\x5a")  # satellite mode 00 OFF / 01 ON
    SCOPE_BAND = (0x27, b"\x12")  # scope shows 00 MAIN / 01 SUB; also the 27 1x selector
    AF_LEVEL = (0x14, b"\x01")
    RF_GAIN = (0x14, b"\x02")
    SQUELCH = (0x14, b"\x03")
    RF_POWER = (0x14, b"\x0a")
    S_METER = (0x15, b"\x02")
    PO_METER = (0x15, b"\x11")
    SWR_METER = (0x15, b"\x12")
    ALC_METER = (0x15, b"\x13")
    DATA_MODE = (0x1A, b"\x06")  # data: on/off, then filter (p. 19-9)
    SCOPE_DATA = (0x27, b"\x00")  # radio -> controller, unsolicited while output is on
    SCOPE_ON = (0x27, b"\x10")
    SCOPE_OUTPUT = (0x27, b"\x11")
    SCOPE_MODE = (0x27, b"\x14")  # these four and below take a 00 selector byte first
    SCOPE_SPAN = (0x27, b"\x15")
    SCOPE_EDGE = (0x27, b"\x16")
    SCOPE_HOLD = (0x27, b"\x17")
    SCOPE_REF = (0x27, b"\x19")
    SCOPE_SPEED = (0x27, b"\x1a")

    @property
    def prefix(self) -> bytes:
        cmd, sub = self.value
        return bytes([cmd]) + sub


class ReplyError(ValueError):
    pass


# Level and meter data are printed as four digits, "0000 to 0255" (p. 19-3),
# and data is BCD (p. 19-2), so two BCD bytes, most-significant pair first.
# The manual does not say the byte order in words; confirmed on an IC-7300 on
# 2026-11-13 (docs/hardware-test.md, H7300-8): RF gain at maximum read 02 55,
# and RF power read 00 39 (15%) with the radio set to about 15 W.
LEVEL_MAX = 255


def encode_level(value: int) -> bytes:
    if not 0 <= value <= LEVEL_MAX:
        raise ValueError(f"level {value} outside 0..{LEVEL_MAX}")
    hi, lo = divmod(value, 100)
    return bytes([((hi // 10) << 4) | (hi % 10), ((lo // 10) << 4) | (lo % 10)])


def decode_level(data: bytes) -> int:
    if len(data) != 2:
        raise ReplyError(f"level data must be 2 bytes, got {len(data)}")
    digits = []
    for b in data:
        hi, lo = b >> 4, b & 0x0F
        if hi > 9 or lo > 9:
            raise ReplyError(f"level byte {b:02X} is not BCD")
        digits += [hi, lo]
    value = digits[0] * 1000 + digits[1] * 100 + digits[2] * 10 + digits[3]
    if value > LEVEL_MAX:
        raise ReplyError(f"level {value} above {LEVEL_MAX}: byte order assumption may be wrong")
    return value


def decode_frequency_reply(command: CivCommand, payload: bytes) -> int:
    """Frequency after a command prefix, e.g. 1C 03 + 5 bytes."""
    prefix = command.prefix
    if not payload.startswith(prefix) or len(payload) != len(prefix) + FREQ_BYTES:
        raise ReplyError(f"bad {command.name} reply: {payload.hex(' ')}")
    return decode_frequency(payload[len(prefix) :])


def read_value(command: CivCommand) -> bytes:
    return command.prefix


def set_level(command: CivCommand, value: int) -> bytes:
    return command.prefix + encode_level(value)


def parse_level(command: CivCommand, payload: bytes) -> int:
    if not payload.startswith(command.prefix):
        raise ReplyError(f"not a {command.name} reply: {payload.hex(' ')}")
    return decode_level(payload[len(command.prefix) :])


def set_data_mode(on: bool, filter_code: int | None) -> bytes:
    """1A 06: on/off, then filter. Off must send 00 as the filter too (p. 19-9 note)."""
    if not on:
        return CivCommand.DATA_MODE.prefix + b"\x00\x00"
    return CivCommand.DATA_MODE.prefix + bytes([0x01, filter_code or 0x01])


def parse_data_mode(payload: bytes) -> tuple[bool, int | None]:
    prefix = CivCommand.DATA_MODE.prefix
    if not payload.startswith(prefix):
        raise ReplyError(f"not a DATA mode reply: {payload.hex(' ')}")
    data = payload[len(prefix) :]
    if len(data) not in (1, 2) or data[0] not in (0, 1):
        raise ReplyError(f"bad DATA mode data {data.hex(' ')}")
    return data[0] == 1, (data[1] if len(data) == 2 and data[1] else None)


def read_frequency() -> bytes:
    return CivCommand.READ_FREQUENCY.prefix


def set_frequency(hz: int) -> bytes:
    return CivCommand.SET_FREQUENCY.prefix + encode_frequency(hz)


def read_mode() -> bytes:
    return CivCommand.READ_MODE.prefix


def set_mode(mode_code: int, filter_code: int | None = None) -> bytes:
    """Mode byte, then optional filter byte (p. 19-8: if omitted, the mode's default filter)."""
    data = bytes([mode_code]) if filter_code is None else bytes([mode_code, filter_code])
    return CivCommand.SET_MODE.prefix + data


def read_tx_state() -> bytes:
    return CivCommand.TX_STATE.prefix


def set_tx_state(transmit: bool) -> bytes:
    """1C 00 with data 01 = TX, 00 = RX (p. 19-7)."""
    return CivCommand.TX_STATE.prefix + (b"\x01" if transmit else b"\x00")


def parse_frequency(payload: bytes) -> int:
    """Parse a 00 (transceive) or 03 (read) reply payload into Hz."""
    if payload[:1] not in (b"\x00", b"\x03"):
        raise ReplyError(f"not a frequency reply: {payload.hex(' ')}")
    data = payload[1:]
    if len(data) != FREQ_BYTES:
        raise ReplyError(f"frequency reply has {len(data)} data bytes, expected {FREQ_BYTES}")
    return decode_frequency(data)


def parse_mode(payload: bytes) -> tuple[int, int | None]:
    """Parse a 01 (transceive) or 04 (read) reply into (mode code, filter code or None)."""
    if payload[:1] not in (b"\x01", b"\x04"):
        raise ReplyError(f"not a mode reply: {payload.hex(' ')}")
    data = payload[1:]
    if len(data) == 1:
        return data[0], None
    if len(data) == 2:
        return data[0], data[1]
    raise ReplyError(f"mode reply has {len(data)} data bytes")


def parse_split(payload: bytes) -> int:
    """0F read reply: the one state byte (meaning per model table)."""
    prefix = CivCommand.SPLIT.prefix
    if not payload.startswith(prefix) or len(payload) != len(prefix) + 1:
        raise ReplyError(f"not a split reply: {payload.hex(' ')}")
    return payload[-1]


def decode_tone_hz(data: bytes) -> float:
    """Tone frequency, 3 bytes written as digits: 00 08 85 is 88.5 Hz (7300-FM p. 19-13)."""
    if len(data) != 3 or data[0] != 0:
        raise ReplyError(f"bad tone frequency {data.hex(' ')}")
    digits = data.hex()
    if not digits.isdigit():
        raise ReplyError(f"tone frequency {data.hex(' ')} is not BCD")
    return int(digits) / 10


# The 50 standard CTCSS tones, the ones the radios' TONE FREQUENCY screens
# offer. The CI-V pages give the byte format only (100 Hz digit 0 to 2).
CTCSS_TONES = (
    67.0, 69.3, 71.9, 74.4, 77.0, 79.7, 82.5, 85.4, 88.5, 91.5,
    94.8, 97.4, 100.0, 103.5, 107.2, 110.9, 114.8, 118.8, 123.0, 127.3,
    131.8, 136.5, 141.3, 146.2, 151.4, 156.7, 159.8, 162.2, 165.5, 167.9,
    171.3, 173.8, 177.3, 179.9, 183.5, 186.2, 189.9, 192.8, 196.6, 199.5,
    203.5, 206.5, 210.7, 218.1, 225.7, 229.1, 233.6, 241.8, 250.3, 254.1,
)  # fmt: skip
DTCS_POLARITIES = ("NN", "NR", "RN", "RR")  # TX then RX: N normal, R reversed


def encode_tone_hz(hz: float) -> bytes:
    """88.5 Hz as 00 08 85 (7300-FM p. 19-13, 9700-CIV p. 20)."""
    if hz not in CTCSS_TONES:
        raise ValueError(f"{hz} Hz is not one of the {len(CTCSS_TONES)} standard tones")
    return bytes.fromhex(f"{round(hz * 10):06d}")


def encode_dtcs(code: str, polarity: str = "NN") -> bytes:
    """DTCS code "023" and polarity "NN" as 00 00 23 (9700-CIV p. 20)."""
    if len(code) != 3 or any(c not in "01234567" for c in code):
        raise ValueError("a DTCS code is three digits 0 to 7, such as 023")
    if polarity not in DTCS_POLARITIES:
        raise ValueError(f"DTCS polarity must be one of {', '.join(DTCS_POLARITIES)}")
    tx, rx = ("NR".index(p) for p in polarity)
    return bytes([(tx << 4) | rx, int(code[0]), (int(code[1]) << 4) | int(code[2])])


def decode_dtcs(data: bytes) -> str:
    """DTCS code and polarities (9700-CIV p. 20): "023", or "023 NR" if a polarity is reversed."""
    if len(data) != 3 or data[1] >> 4 != 0:
        raise ReplyError(f"bad DTCS code {data.hex(' ')}")
    tx, rx = data[0] >> 4, data[0] & 0x0F
    digits = (data[1] & 0x0F, data[2] >> 4, data[2] & 0x0F)
    if tx > 1 or rx > 1 or any(d > 7 for d in digits):
        raise ReplyError(f"bad DTCS code {data.hex(' ')}")
    code = "".join(str(d) for d in digits)
    return code if not (tx or rx) else f"{code} {'NR'[tx]}{'NR'[rx]}"


def parse_tx_state(payload: bytes) -> bool:
    prefix = CivCommand.TX_STATE.prefix
    if not payload.startswith(prefix) or len(payload) != len(prefix) + 1:
        raise ReplyError(f"not a TX state reply: {payload.hex(' ')}")
    value = payload[-1]
    if value not in (0, 1):
        raise ReplyError(f"TX state data {value:02X} is not 00 or 01")
    return value == 1
