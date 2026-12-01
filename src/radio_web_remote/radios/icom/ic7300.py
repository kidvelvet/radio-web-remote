"""IC-7300 capability table.

Source for every entry: Icom IC-7300 Full Manual, section 19 Control
Command. Page numbers are the manual's own. See docs/civ-reference.md.
"""

from __future__ import annotations

from radio_web_remote.protocols.civ.commands import CivCommand
from radio_web_remote.protocols.civ.memory import MemoryLayout
from radio_web_remote.radios.base import Meter, Mode
from radio_web_remote.radios.icom.model import (
    IcomModel,
    MemorySpec,
    MeterCal,
    ScopeSpec,
    Sourced,
)
from radio_web_remote.sources import IC7300_FULL_MANUAL, IC7300_FULL_PDF, Source


def _src(page: str, note: str = "") -> Source:
    return Source(IC7300_FULL_MANUAL, page, note)


def _pdf(page: str, note: str = "") -> Source:
    """Read in Icom's own PDF (the entries above were read in reproductions)."""
    return Source(IC7300_FULL_PDF, page, note, verified_primary=True)


_MODE_SRC = _src("19-8", "Operating mode data")

IC7300 = IcomModel(
    name="IC-7300",
    driver_name="icom.ic7300",
    # p. 19-2 frame diagrams use 94h as the transceiver address. TODO(verify):
    # the menu default (SET > Connectors > CI-V > CI-V Address) in the Icom PDF.
    default_address=Sourced(0x94, _src("19-2", "frame example address")),
    commands={
        CivCommand.TRANSCEIVE_FREQUENCY: _src("19-3", "00 Send frequency data (transceive)"),
        CivCommand.TRANSCEIVE_MODE: _src("19-3", "01 Send mode data (transceive)"),
        CivCommand.READ_FREQUENCY: _src("19-3", "03 Read operating frequency"),
        CivCommand.READ_MODE: _src("19-3", "04 Read operating mode"),
        CivCommand.SET_FREQUENCY: _src("19-3", "05 Set operating frequency"),
        CivCommand.SET_MODE: _src("19-3", "06 Operating mode selection"),
        CivCommand.TX_STATE: _src("19-7", "1C 00 Send/read transceiver's status, 00=RX 01=TX"),
        CivCommand.READ_TX_FREQUENCY: _pdf("19-7, 19-9", "1C 03 Read transmit frequency"),
        CivCommand.SPLIT: _pdf("19-3", "0F read split setting, 00=OFF 01=ON"),
        CivCommand.REPEATER_TONE: _pdf("19-3", "16 42 Repeater tone, 00=OFF 01=ON"),
        CivCommand.TONE_SQUELCH: _pdf("19-3", "16 43 Tone squelch, 00=OFF 01=ON"),
        CivCommand.TONE_FREQUENCY: _pdf("19-7, 19-13", "1B 00 repeater tone frequency"),
        CivCommand.TSQL_FREQUENCY: _pdf("19-7, 19-13", "1B 01 TSQL tone frequency"),
        CivCommand.VFO_MODE: _pdf("19-3", "07 Select the VFO mode"),
        CivCommand.MEMORY_MODE: _pdf("19-3", "08 Select the Memory mode; + 00 01 to 00 99 channel"),
        CivCommand.MEMORY_WRITE: _pdf("19-3", "09 Memory write"),
        CivCommand.MEMORY_CONTENTS: _pdf("19-4, 19-11", "1A 00 Send/read memory contents"),
        CivCommand.AF_LEVEL: _src("19-3", "14 01 AF level, 0000=min to 0255=max"),
        CivCommand.RF_GAIN: _src("19-3", "14 02 RF level, 0000=min to 0255=max"),
        CivCommand.SQUELCH: _src("19-3", "14 03 SQL level, 0000=min to 0255=max"),
        CivCommand.RF_POWER: _src("19-3", "14 0A [RF PWR] position, 0000=max CCW to 0255=max CW"),
        CivCommand.S_METER: _src("19-3", "15 02 S-meter level, read"),
        CivCommand.PO_METER: _src("19-3", "15 11 Po meter level, read"),
        CivCommand.SWR_METER: _src("19-3", "15 12 SWR meter level, read"),
        CivCommand.ALC_METER: _src("19-3", "15 13 ALC meter level, read"),
        CivCommand.DATA_MODE: _src("19-6, 19-9", "1A 06 DATA mode: 00/01 then filter 01-03"),
        CivCommand.SCOPE_DATA: _src("19-7, 19-12", "27 00 waveform data, 11 divisions over USB"),
        CivCommand.SCOPE_ON: _src("19-7", "27 10 scope ON/OFF, 00/01"),
        CivCommand.SCOPE_OUTPUT: _src(
            "19-7", "27 11 scope data output, 00/01 (needs Unlink, 115200)"
        ),
        CivCommand.SCOPE_MODE: _src("19-7, 19-12", "27 14 00 + 00 Center / 01 Fixed"),
        CivCommand.SCOPE_SPAN: _src("19-7, 19-12", "27 15 00 + 5-byte BCD span, 2.5k to 500k"),
        CivCommand.SCOPE_EDGE: _src("19-7, 19-12", "27 16 00 + edge 01-03"),
        CivCommand.SCOPE_HOLD: _src("19-7, 19-12", "27 17 00 + 00 OFF / 01 ON"),
        CivCommand.SCOPE_REF: _src("19-7, 19-12", "27 19 00 + level, -20 to +20 dB, 0.5 dB steps"),
        CivCommand.SCOPE_SPEED: _src("19-7, 19-13", "27 1A 00 + 00 FAST / 01 MID / 02 SLOW"),
    },
    modes={
        Mode.LSB: Sourced(0x00, _MODE_SRC),
        Mode.USB: Sourced(0x01, _MODE_SRC),
        Mode.AM: Sourced(0x02, _MODE_SRC),
        Mode.CW: Sourced(0x03, _MODE_SRC),
        Mode.RTTY: Sourced(0x04, _MODE_SRC),
        Mode.FM: Sourced(0x05, _MODE_SRC),
        Mode.CW_R: Sourced(0x07, _MODE_SRC),
        Mode.RTTY_R: Sourced(0x08, _MODE_SRC),
    },
    filters={
        1: Sourced(0x01, _src("19-8", "Filter setting FIL1")),
        2: Sourced(0x02, _src("19-8", "Filter setting FIL2")),
        3: Sourced(0x03, _src("19-8", "Filter setting FIL3")),
    },
    meters={
        Meter.S: MeterCal(
            ((0, 0.0), (120, 9.0)),
            "S",
            _src("19-3", "0000=S0, 0120=S9, 0241=S9+60dB"),
            over_s9_points=((120, 0.0), (241, 60.0)),
        ),
        Meter.PO: MeterCal(
            ((0, 0.0), (143, 50.0), (213, 100.0)), "%", _src("19-3", "0000=0%, 0143=50%, 0213=100%")
        ),
        Meter.SWR: MeterCal(
            ((0, 1.0), (48, 1.5), (80, 2.0), (120, 3.0)),
            "SWR",
            _src("19-3", "0000=1.0, 0048=1.5, 0080=2.0, 0120=3.0"),
        ),
        Meter.ALC: MeterCal(((0, 0.0), (120, 100.0)), "%", _src("19-3", "0000=Min. to 0120=Max.")),
    },
    scope=ScopeSpec(
        points=475,
        max_value=160,
        source=_src("19-12", "data range 0~160, length 475"),
        modes=("center", "fixed"),
        modes_source=_src("19-7, 19-12", "27 14 00 + 00 Center / 01 Fixed"),
        edges=3,
        edges_source=_src("19-7, 19-12", "27 16 00 + edge 01-03"),
    ),
    split_codes={0x00: "off", 0x01: "split"},
    # p. 19-11. Two blocks of operating data (the second one is used for TX
    # when the channel's split is ON), then a 10-character name. Hardware
    # (H7300-19): 41 bytes after 1A 00 for a stored channel, FF for an empty one.
    memory=MemorySpec(
        MemoryLayout(
            channels=99,
            name_length=10,
            block_length=14,
            blocks=2,
            data_tone_byte=7,
            tone_freq_byte=8,
            split_in_select=True,
            tone_types=("off", "tone", "tsql"),
        ),
        _pdf("19-11", "Memory content: channel, split/select, 2 x 14 bytes, name"),
    ),
    # p. 19-8: the 100 MHz and 1000 MHz digits are fixed at 0 on the IC-7300.
    max_encodable_hz=99_999_999,
)
