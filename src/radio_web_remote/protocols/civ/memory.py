"""Memory channel contents (1A 00): request bytes, reply parsing, renaming.

The byte layout differs per model; each model's table (radios/icom/*.py)
holds its MemoryLayout and the page it comes from. These functions only
assemble and take apart bytes, with mode codes left as codes.

Checked on hardware on 2026-11-30 (docs/hardware-test.md, H7300-19 and
H9700-11): a read sends 1A 00 + [bank] + channel and the reply repeats them,
then a select byte and the data; an empty channel answers with the select
byte FF and nothing after it. Writing the same bytes back with another name
renames the channel; writing the select byte FF clears it.
"""

from __future__ import annotations

from dataclasses import dataclass

from radio_web_remote.protocols.civ.bcd import (
    FREQ_BYTES,
    decode_bcd_le,
    decode_frequency,
    encode_bcd_le,
    encode_frequency,
)
from radio_web_remote.protocols.civ.commands import (
    CivCommand,
    ReplyError,
    decode_dtcs,
    decode_tone_hz,
    encode_tone_hz,
)

EMPTY = 0xFF  # select byte of an empty channel (read) or to clear one (write)
# Codes for character entries (7300-FM p. 19-10, 9700-CIV p. 15): ASCII
# letters, digits, the listed symbols and space, which is 20 to 7E.
NAME_CHARS = frozenset(chr(c) for c in range(0x20, 0x7F))


@dataclass(frozen=True)
class Bank:
    """A separate set of channels (IC-9700: one per frequency band)."""

    code: int
    name: str  # shown to users, e.g. "144"
    low_hz: int
    high_hz: int
    max_offset_hz: int = 0  # largest duplex offset a channel here can hold (0: no duplex)


@dataclass(frozen=True)
class MemoryLayout:
    channels: int  # numbered 1..channels
    name_length: int
    block_length: int  # one block of operating data, frequency first
    blocks: int  # blocks before the name (IC-7300: 2, the second one used for TX in split)
    banks: tuple[Bank, ...] = ()  # () = no bank byte
    data_tone_byte: int | None = None  # in a block: high nibble DATA, low nibble tone type
    data_byte: int | None = None  # in a block: DATA 00/01
    duplex_tone_byte: int | None = None  # in a block: high nibble duplex, low nibble tone
    duplex_offset_byte: int | None = None  # in a block: 3-byte offset, 100 Hz units
    tone_freq_byte: int | None = None  # in a block: 3-byte repeater tone, then the TSQL tone
    dtcs_byte: int | None = None  # in a block: 3-byte DTCS code and polarity
    split_in_select: bool = False  # select byte high nibble: 0 split OFF, 1 ON
    call_signs_byte: int | None = None  # in a block: UR, R1, R2 call signs, 8 characters each
    tone_types: tuple[str, ...] = ("off", "tone", "tsql")
    duplex_types: tuple[str, ...] = ("off", "dup-", "dup+", "rps")

    @property
    def stores_split(self) -> bool:
        """A separate TX frequency in a second block (IC-7300)."""
        return self.split_in_select and self.blocks > 1

    @property
    def stores_duplex(self) -> bool:
        """DUP- / DUP+ with an offset (IC-9700)."""
        return self.duplex_tone_byte is not None and self.duplex_offset_byte is not None

    def bank(self, name: str | None) -> Bank | None:
        if not self.banks:
            if name is not None:
                raise ValueError("this radio has one set of memory channels")
            return None
        for b in self.banks:
            if b.name == name:
                return b
        raise ValueError(f"memory bank must be one of {', '.join(b.name for b in self.banks)}")

    def bank_for(self, hz: int) -> Bank | None:
        return next((b for b in self.banks if b.low_hz <= hz <= b.high_hz), None)


@dataclass(frozen=True)
class RawMemory:
    number: int
    empty: bool
    frequency_hz: int | None = None
    mode_code: int | None = None
    filter_code: int | None = None
    data_mode: bool | None = None
    tone: str | None = None  # "off", "tone", "tsql", "dtcs"
    tone_hz: float | None = None  # the frequency the tone type uses (TONE or TSQL)
    dtcs_code: str | None = None
    duplex: str | None = None  # "off", "dup-", "dup+", "rps" (models with duplex in memory)
    duplex_offset_hz: int | None = None
    split: bool | None = None  # models with split in memory
    tx_frequency_hz: int | None = None  # the second block's frequency, when split is on
    name: str = ""


def encode_channel(number: int) -> bytes:
    """Channel numbers are 2 bytes, written as digits: 99 is 00 99."""
    if not 0 <= number <= 9999:
        raise ValueError(f"channel {number} out of range")
    return encode_bcd_le(number, 2)[::-1]


def _check_channel(layout: MemoryLayout, number: int) -> None:
    if isinstance(number, bool) or not 1 <= number <= layout.channels:
        raise ValueError(f"memory channel must be 1 to {layout.channels}")


def address(layout: MemoryLayout, bank: Bank | None, number: int) -> bytes:
    """[bank code] + channel, as both the read request and the reply start."""
    _check_channel(layout, number)
    if (bank is None) != (not layout.banks):
        raise ValueError("a memory bank is needed" if layout.banks else "no memory banks")
    return (bytes([bank.code]) if bank else b"") + encode_channel(number)


def read_request(layout: MemoryLayout, bank: Bank | None, number: int) -> bytes:
    return CivCommand.MEMORY_CONTENTS.prefix + address(layout, bank, number)


def clear_request(layout: MemoryLayout, bank: Bank | None, number: int) -> bytes:
    return read_request(layout, bank, number) + bytes([EMPTY])


def select_channel(layout: MemoryLayout, number: int) -> bytes:
    """08 + channel: sets the channel; in VFO mode the radio stays in VFO mode."""
    _check_channel(layout, number)
    return CivCommand.MEMORY_MODE.prefix + encode_channel(number)


def _body(layout: MemoryLayout, bank: Bank | None, number: int, payload: bytes) -> bytes:
    """The reply after the address: select byte, then the data (or nothing if empty)."""
    start = read_request(layout, bank, number)
    if not payload.startswith(start) or len(payload) <= len(start):
        raise ReplyError(f"not the reply for channel {number}: {payload.hex(' ')}")
    body = payload[len(start) :]
    if body[0] == EMPTY:
        if len(body) != 1:
            raise ReplyError(f"empty channel {number} with data after it")
        return body
    want = 1 + layout.blocks * layout.block_length + layout.name_length
    if len(body) != want:
        raise ReplyError(f"channel {number}: {len(body)} bytes of contents, expected {want}")
    return body


def parse(layout: MemoryLayout, bank: Bank | None, number: int, payload: bytes) -> RawMemory:
    body = _body(layout, bank, number, payload)
    if body[0] == EMPTY:
        return RawMemory(number, empty=True)
    select = body[0]
    block = body[1 : 1 + layout.block_length]
    hz = decode_frequency(block[:FREQ_BYTES])
    mode_code, filter_code = block[FREQ_BYTES], block[FREQ_BYTES + 1]
    data_mode = tone = duplex = None
    offset = split = tx_hz = None
    if layout.data_tone_byte is not None:
        b = block[layout.data_tone_byte]
        data_mode, tone = (b >> 4) == 1, _name(layout.tone_types, b & 0x0F, "tone")
    if layout.data_byte is not None:
        data_mode = block[layout.data_byte] == 1
    if layout.duplex_tone_byte is not None:
        b = block[layout.duplex_tone_byte]
        duplex, tone = (
            _name(layout.duplex_types, b >> 4, "duplex"),
            _name(layout.tone_types, b & 0x0F, "tone"),
        )
    tone_hz = dtcs = None
    if layout.tone_freq_byte is not None and tone in ("tone", "tsql"):
        o = layout.tone_freq_byte + (3 if tone == "tsql" else 0)
        tone_hz = decode_tone_hz(block[o : o + 3])
    if layout.dtcs_byte is not None and tone == "dtcs":
        dtcs = decode_dtcs(block[layout.dtcs_byte : layout.dtcs_byte + 3])
    if layout.duplex_offset_byte is not None:
        o = layout.duplex_offset_byte
        offset = decode_bcd_le(block[o : o + 3]) * 100
    if layout.split_in_select:
        split = (select >> 4) == 1
        if split and layout.blocks > 1:
            second = body[1 + layout.block_length :]
            tx_hz = decode_frequency(second[:FREQ_BYTES])
    if duplex in ("dup-", "dup+") and offset:
        tx_hz = hz + offset if duplex == "dup+" else hz - offset
    raw_name = body[-layout.name_length :]
    return RawMemory(
        number,
        empty=False,
        frequency_hz=hz,
        mode_code=mode_code,
        filter_code=filter_code,
        data_mode=data_mode,
        tone=tone,
        tone_hz=tone_hz,
        dtcs_code=dtcs,
        duplex=duplex,
        duplex_offset_hz=offset,
        split=split,
        tx_frequency_hz=tx_hz,
        name=raw_name.decode("ascii", "replace").rstrip(" "),
    )


def _name(names: tuple[str, ...], code: int, what: str) -> str:
    if code >= len(names):
        raise ReplyError(f"{what} code {code} is not in the manual")
    return names[code]


def check_name(layout: MemoryLayout, name: str) -> str:
    if len(name) > layout.name_length:
        raise ValueError(f"memory names are at most {layout.name_length} characters")
    bad = sorted(set(name) - NAME_CHARS)
    if bad:
        raise ValueError(f"not allowed in a memory name: {''.join(bad)!r}")
    return name


def rename(
    layout: MemoryLayout, bank: Bank | None, number: int, payload: bytes, name: str
) -> bytes:
    """A write of the contents just read, with only the name replaced."""
    body = _body(layout, bank, number, payload)
    if body[0] == EMPTY:
        raise ValueError(f"channel {number} is empty")
    padded = check_name(layout, name).ljust(layout.name_length).encode("ascii")
    return read_request(layout, bank, number) + body[: -layout.name_length] + padded


# A new channel's UR call sign on models that store D-STAR call signs; R1 and
# R2 are left blank. CQCQCQ is what the radios show for a channel not set up
# for D-STAR (H9700-11).
DEFAULT_UR = "CQCQCQ"


@dataclass(frozen=True)
class ChannelData:
    """What a new channel holds, in the layout's own terms (codes, not names)."""

    frequency_hz: int
    mode_code: int
    filter_code: int
    name: str = ""
    tone: str = "off"  # one of layout.tone_types
    tone_hz: float = 88.5  # repeater tone (TONE)
    tsql_hz: float = 88.5  # tone squelch (TSQL)
    dtcs: bytes = b"\x00\x00\x23"  # code 023, both polarities normal
    duplex: str = "off"  # one of layout.duplex_types (layouts that store duplex)
    duplex_offset_hz: int = 0
    split_tx_hz: int | None = None  # layouts that store split: the TX frequency


def write_request(layout: MemoryLayout, bank: Bank | None, number: int, data: ChannelData) -> bytes:
    """1A 00 + address + contents for a whole channel, written from scratch.

    The byte positions are the ones parse() reads (7300-FM p. 19-11, 9700-CIV
    p. 14). Data mode is off, the IC-9700's digital squelch and DV code
    squelch are off, and on the IC-7300 the second block repeats the first
    with the TX frequency, as the manual recommends even with split off.
    """
    check_name(layout, data.name)
    if data.tone not in layout.tone_types:
        raise ValueError(f"tone must be one of {', '.join(layout.tone_types)}")
    if data.duplex != "off" and not layout.stores_duplex:
        raise ValueError("this radio's memories do not store a repeater shift")
    if data.duplex not in layout.duplex_types[:3]:  # RPS is for DD mode only
        raise ValueError("duplex must be off, dup- or dup+")
    if data.split_tx_hz is not None and not layout.stores_split:
        raise ValueError("this radio's memories do not store split")
    tone_code = layout.tone_types.index(data.tone)
    duplex_code = layout.duplex_types.index(data.duplex)

    def block(hz: int) -> bytes:
        b = bytearray(layout.block_length)
        b[0:FREQ_BYTES] = encode_frequency(hz)
        b[FREQ_BYTES], b[FREQ_BYTES + 1] = data.mode_code, data.filter_code
        if layout.data_tone_byte is not None:
            b[layout.data_tone_byte] = tone_code  # data mode (high nibble) off
        if layout.duplex_tone_byte is not None:
            b[layout.duplex_tone_byte] = (duplex_code << 4) | tone_code
        if layout.tone_freq_byte is not None:
            o = layout.tone_freq_byte
            b[o : o + 6] = encode_tone_hz(data.tone_hz) + encode_tone_hz(data.tsql_hz)
        if layout.dtcs_byte is not None:
            b[layout.dtcs_byte : layout.dtcs_byte + 3] = data.dtcs
        if layout.duplex_offset_byte is not None:
            o = layout.duplex_offset_byte
            if data.duplex_offset_hz % 100:
                raise ValueError("the repeater offset is stored in steps of 100 Hz")
            b[o : o + 3] = encode_bcd_le(data.duplex_offset_hz // 100, 3)
        if layout.call_signs_byte is not None:
            o = layout.call_signs_byte
            b[o : o + 24] = (DEFAULT_UR.ljust(8) + " " * 16).encode("ascii")
        return bytes(b)

    split = data.split_tx_hz is not None
    select = (0x10 if split else 0x00) if layout.split_in_select else 0x00
    blocks = block(data.frequency_hz)
    for _ in range(layout.blocks - 1):
        blocks += block(data.split_tx_hz if data.split_tx_hz is not None else data.frequency_hz)
    name = data.name.ljust(layout.name_length).encode("ascii")
    return read_request(layout, bank, number) + bytes([select]) + blocks + name
