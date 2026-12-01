"""1A 00 memory contents: bytes shaped like the replies the radios sent on
2026-11-30 (H7300-19, H9700-11), with made-up frequencies and names."""

import pytest

from radio_web_remote.protocols.civ import memory as mem
from radio_web_remote.protocols.civ.commands import ReplyError
from radio_web_remote.radios.icom import IC7300, IC9700

L7300 = IC7300.memory.layout
L9700 = IC9700.memory.layout
VHF = L9700.bank("144")


def _h(s: str) -> bytes:
    return bytes.fromhex(s.replace(" ", ""))


# IC-7300 channel 1: split ON, RX 29.620 FM FIL1, TONE 162.2 Hz, TX 29.520, name "TEST 10M".
R7300 = _h(
    "1a 00 00 01 11"
    " 00 00 62 29 00 05 01 01 00 16 22 00 08 85"
    " 00 00 52 29 00 05 01 01 00 16 22 00 08 85"
    " 54 45 53 54 20 31 30 4d 20 20"
)
# IC-9700 144 MHz channel 2: 146.940 FM FIL1, DUP- with TONE, offset 600 kHz, name "RPT TEST".
R9700 = _h(
    "1a 00 01 00 02 00"
    " 00 00 94 46 01 05 01 00 11 00 00 12 30 00 08 85 00 00 23 00 00 60 00"
    " 43 51 43 51 43 51 20 20" + " 20" * 16 + " 52 50 54 20 54 45 53 54" + " 20" * 8
)


def test_channel_numbers_are_written_as_digits():
    assert mem.encode_channel(99) == b"\x00\x99"
    assert mem.encode_channel(5) == b"\x00\x05"
    assert mem.select_channel(L7300, 99) == b"\x08\x00\x99"
    with pytest.raises(ValueError):
        mem.select_channel(L7300, 100)
    with pytest.raises(ValueError):
        mem.select_channel(L7300, 0)


def test_read_requests():
    assert mem.read_request(L7300, None, 1) == _h("1a 00 00 01")
    assert mem.read_request(L9700, VHF, 99) == _h("1a 00 01 00 99")
    assert mem.clear_request(L9700, VHF, 99) == _h("1a 00 01 00 99 ff")
    with pytest.raises(ValueError):
        mem.read_request(L9700, None, 1)  # the IC-9700 needs a bank
    with pytest.raises(ValueError):
        L7300.bank("144")


def test_ic7300_split_channel():
    m = mem.parse(L7300, None, 1, R7300)
    assert not m.empty
    assert (m.frequency_hz, m.mode_code, m.filter_code) == (29_620_000, 0x05, 0x01)
    assert (m.split, m.tx_frequency_hz, m.tone, m.data_mode) == (True, 29_520_000, "tone", False)
    assert m.tone_hz == 162.2
    assert m.name == "TEST 10M"
    assert m.duplex is None


def test_ic9700_duplex_channel():
    m = mem.parse(L9700, VHF, 2, R9700)
    assert (m.frequency_hz, m.mode_code, m.filter_code) == (146_940_000, 0x05, 0x01)
    assert (m.duplex, m.tone, m.duplex_offset_hz) == ("dup-", "tone", 600_000)
    assert m.tone_hz == 123.0 and m.dtcs_code is None
    assert m.tx_frequency_hz == 146_340_000
    assert m.name == "RPT TEST"
    assert m.split is None


def test_empty_channel():
    m = mem.parse(L9700, VHF, 99, _h("1a 00 01 00 99 ff"))
    assert m.empty and m.number == 99
    assert mem.parse(L7300, None, 99, _h("1a 00 00 99 ff")).empty


def test_reply_for_another_channel_or_length_is_refused():
    with pytest.raises(ReplyError):
        mem.parse(L7300, None, 2, R7300)
    with pytest.raises(ReplyError):
        mem.parse(L7300, None, 1, R7300[:-1])
    with pytest.raises(ReplyError):
        mem.parse(L9700, VHF, 99, _h("1a 00 01 00 99 ff 00"))


def test_rename_changes_only_the_name():
    out = mem.rename(L7300, None, 1, R7300, "NEW")
    assert out[:-10] == R7300[:-10]
    assert out[-10:] == b"NEW       "
    out = mem.rename(L9700, VHF, 2, R9700, "A" * 16)
    assert out[:-16] == R9700[:-16] and out[-16:] == b"A" * 16


def test_names_follow_the_character_table_and_length():
    with pytest.raises(ValueError):
        mem.rename(L7300, None, 1, R7300, "ELEVEN CHAR")  # 10 at most
    with pytest.raises(ValueError):
        mem.check_name(L9700, "café")
    assert mem.check_name(L9700, "W1AW/R ~ (2m)") == "W1AW/R ~ (2m)"
    with pytest.raises(ValueError):
        mem.rename(L7300, None, 99, _h("1a 00 00 99 ff"), "X")  # nothing to rename


def test_banks_follow_the_vfo_frequency():
    assert L9700.bank_for(147_040_000).name == "144"
    assert L9700.bank_for(446_000_000).name == "430"
    assert L9700.bank_for(1_296_100_000).name == "1200"
    assert L9700.bank_for(50_000_000) is None


def test_tone_frequency_and_dtcs_code_bytes():
    from radio_web_remote.protocols.civ.commands import decode_dtcs, decode_tone_hz

    assert decode_tone_hz(_h("00 08 85")) == 88.5  # read from both radios (H7300-19, H9700-11)
    assert decode_tone_hz(_h("00 16 22")) == 162.2
    assert decode_tone_hz(_h("00 25 41")) == 254.1
    assert decode_dtcs(_h("00 00 23")) == "023"
    assert decode_dtcs(_h("01 07 54")) == "754 NR"
    for bad in ("01 08 85", "00 0a 85", "00 08"):
        with pytest.raises(ReplyError):
            decode_tone_hz(_h(bad))
    with pytest.raises(ReplyError):
        decode_dtcs(_h("00 00 28"))  # DTCS digits are 0 to 7


def test_tsql_channel_reports_the_tsql_frequency():
    body = bytearray(R9700)
    body[6 + 8] = 0x02  # duplex off, TSQL
    m = mem.parse(L9700, VHF, 2, bytes(body))
    assert (m.tone, m.tone_hz, m.duplex, m.tx_frequency_hz) == ("tsql", 88.5, "off", None)


# -- new channels, written from scratch (7300-FM p. 19-11, 9700-CIV p. 14) ---


def test_tone_and_dtcs_encoders():
    from radio_web_remote.protocols.civ.commands import (
        CTCSS_TONES,
        decode_dtcs,
        decode_tone_hz,
        encode_dtcs,
        encode_tone_hz,
    )

    assert len(CTCSS_TONES) == 50 and len(set(CTCSS_TONES)) == 50
    assert encode_tone_hz(88.5) == _h("00 08 85")
    assert encode_tone_hz(254.1) == _h("00 25 41")
    assert all(decode_tone_hz(encode_tone_hz(t)) == t for t in CTCSS_TONES)
    with pytest.raises(ValueError):
        encode_tone_hz(88.0)  # not a standard tone
    assert encode_dtcs("023") == _h("00 00 23")
    assert encode_dtcs("754", "NR") == _h("01 07 54")
    assert decode_dtcs(encode_dtcs("754", "RN")) == "754 RN"
    for code, pol in (("028", "NN"), ("23", "NN"), ("023", "XX")):
        with pytest.raises(ValueError):
            encode_dtcs(code, pol)


def test_ic7300_new_simplex_channel_bytes():
    data = mem.ChannelData(29_600_000, 0x05, 0x01, name="SIMPLEX")
    block = "00 00 60 29 00 05 01 00 00 08 85 00 08 85"
    assert mem.write_request(L7300, None, 5, data) == _h(
        "1a 00 00 05 00 " + block + " " + block + " 53 49 4d 50 4c 45 58 20 20 20"
    )


def test_ic7300_new_split_channel_reads_back():
    data = mem.ChannelData(
        29_620_000, 0x05, 0x01, name="TEST 10M", tone="tone", tone_hz=162.2,
        tsql_hz=162.2, split_tx_hz=29_520_000,
    )  # fmt: skip
    write = mem.write_request(L7300, None, 1, data)
    assert write[4] == 0x10  # split ON, select memory OFF
    m = mem.parse(L7300, None, 1, write)
    assert (m.frequency_hz, m.split, m.tx_frequency_hz) == (29_620_000, True, 29_520_000)
    assert (m.tone, m.tone_hz, m.name, m.data_mode) == ("tone", 162.2, "TEST 10M", False)


def test_ic9700_new_repeater_channel_bytes():
    data = mem.ChannelData(
        146_940_000, 0x05, 0x01, name="RPT TEST", tone="tone", tone_hz=123.0,
        tsql_hz=123.0, duplex="dup-", duplex_offset_hz=600_000,
    )  # fmt: skip
    write = mem.write_request(L9700, VHF, 2, data)
    assert write == _h(
        "1a 00 01 00 02 00"
        " 00 00 94 46 01 05 01 00 11 00 00 12 30 00 12 30 00 00 23 00 00 60 00"
        " 43 51 43 51 43 51 20 20" + " 20" * 16 + " 52 50 54 20 54 45 53 54" + " 20" * 8
    )
    m = mem.parse(L9700, VHF, 2, write)
    assert (m.duplex, m.duplex_offset_hz, m.tx_frequency_hz) == ("dup-", 600_000, 146_340_000)


def test_ic9700_new_dtcs_channel():
    data = mem.ChannelData(
        446_100_000, 0x05, 0x01, tone="dtcs", dtcs=_h("00 07 54"), duplex="dup+",
        duplex_offset_hz=5_000_000,
    )  # fmt: skip
    m = mem.parse(L9700, L9700.bank("430"), 7, mem.write_request(L9700, L9700.bank("430"), 7, data))
    assert (m.tone, m.dtcs_code, m.tx_frequency_hz) == ("dtcs", "754", 451_100_000)


def test_new_channel_needs_what_the_layout_stores():
    with pytest.raises(ValueError):  # the IC-7300 stores a repeater as split, not duplex
        mem.write_request(L7300, None, 1, mem.ChannelData(29_620_000, 5, 1, duplex="dup-"))
    with pytest.raises(ValueError):  # the IC-9700 stores no second block
        mem.write_request(L9700, VHF, 1, mem.ChannelData(146_940_000, 5, 1, split_tx_hz=1))
    with pytest.raises(ValueError):  # no DTCS on the IC-7300
        mem.write_request(L7300, None, 1, mem.ChannelData(29_620_000, 5, 1, tone="dtcs"))
    with pytest.raises(ValueError):  # RPS is for DD
        mem.write_request(L9700, VHF, 1, mem.ChannelData(146_940_000, 5, 1, duplex="rps"))
    with pytest.raises(ValueError):  # offsets in 100 Hz steps
        mem.write_request(
            L9700, VHF, 1, mem.ChannelData(146_940_000, 5, 1, duplex="dup-", duplex_offset_hz=650)
        )
    with pytest.raises(ValueError):
        mem.write_request(L7300, None, 1, mem.ChannelData(29_620_000, 5, 1, name="café"))
