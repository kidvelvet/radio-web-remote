"""Fake Icom radio that speaks CI-V, for tests and for running without hardware.

The core (IcomSimulator.handle_bytes) is pure: bytes in, bytes out. Two
runners attach it to something a driver can open:

- attach_loopback(): in-process, any OS (used by CI on Windows).
- PtyRunner: a POSIX pseudo-terminal, so the real SerialTransport and
  pyserial code paths run end to end (Linux and macOS).

The simulator only answers commands that the model's capability table
lists, using the same codes, so it can never "support" something the
documents do not.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import sys
import threading
import time
from dataclasses import dataclass, field

from radio_web_remote.protocols.civ import commands as cmd
from radio_web_remote.protocols.civ import memory as mem
from radio_web_remote.protocols.civ import scope as scope_civ
from radio_web_remote.protocols.civ.bcd import (
    BcdError,
    decode_frequency,
    encode_bcd_le,
    encode_frequency,
)
from radio_web_remote.protocols.civ.commands import CivCommand
from radio_web_remote.protocols.civ.frame import NG, OK, Frame, FrameParser, encode_frame
from radio_web_remote.radios.base import Mode, ScopeLine
from radio_web_remote.radios.icom.model import LEVEL_COMMANDS, METER_COMMANDS, IcomModel
from radio_web_remote.transport.loopback import LoopbackEnd

TRANSCEIVE_TO = 0x00  # observed on IC-7300 hardware; see civ_driver.BROADCAST


@dataclass
class SimState:
    frequency_hz: int = 14_074_000
    split_tx_hz: int | None = None  # test hook: TX elsewhere, as with split
    # Dual-band radios: frequency_hz/mode_code/filter_code above belong to the
    # selected band; the other band's values are kept here.
    selected_band: int = 0  # 0 MAIN, 1 SUB
    other_band: tuple[int, int, int] = (432_100_000, 0x01, 0x01)  # freq, mode, filter
    satellite: bool = False  # TX on SUB (uplink)
    dualwatch: bool = True
    scope_band: int = 0  # 27 12
    mode_code: int = 0x01  # USB on the IC-7300 table
    filter_code: int = 0x01
    transmitting: bool = False
    data_mode: bool = False
    levels: dict[int, int] = field(
        default_factory=lambda: {0x01: 128, 0x02: 255, 0x03: 0, 0x0A: 128}  # AF RF SQL PWR
    )
    s_meter: int = 60
    scope_on: bool = True  # the radio's own scope display
    scope_output: bool = False  # 27 11
    scope_mode: int = 0x00
    scope_span: int = 50_000
    scope_edge: int = 1
    scope_hold: bool = False
    scope_ref: bytes = b"\x00\x00\x00"
    scope_speed: int = 0
    fixed_edges: tuple[int, int] = (14_000_000, 14_350_000)
    tx_meters: dict[int, int] = field(
        default_factory=lambda: {0x11: 150, 0x12: 30, 0x13: 40}  # Po SWR ALC while keyed
    )
    split_code: int = 0x00  # 0F: 00 off, 01 split, 11 DUP-, 12 DUP+ (codes of the model table)
    # Memory channels, as the bytes 1A 00 answers after the address (select
    # byte, data, name); missing = empty. Keyed by (bank code or None, channel).
    memories: dict[tuple[int | None, int], bytes] = field(default_factory=dict)
    memory_mode: bool = False
    memory_channel: int = 1  # set by 08 + channel, in either mode
    # The VFO (freq, mode, filter, split code, split TX) while in memory mode.
    vfo: dict[str, object] | None = None
    # 16 42 repeater tone, 16 43 TSQL, 16 4B DTCS (00/01); 1B 00 / 01 / 02 data.
    tone_flags: dict[int, int] = field(default_factory=lambda: {0x42: 0, 0x43: 0, 0x4B: 0})
    tone_data: dict[int, bytes] = field(
        default_factory=lambda: {
            0x00: b"\x00\x08\x85",
            0x01: b"\x00\x08\x85",
            0x02: b"\x00\x00\x23",
        }
    )
    blank: bool = False  # memory mode on an empty channel: 03 answers 03 FF (hardware)


@dataclass
class IcomSimulator:
    model: IcomModel
    address: int | None = None
    echo_back: bool = False
    transceive: bool = True
    silent: bool = False  # answer nothing (timeout tests)
    # Switched off with USB in: the radio's USB interface stays powered and
    # answers every command NG (IC-7300, seen 2026-11-14).
    powered_off: bool = False
    # Observed on an IC-7300 over USB (2026-11-13): the reply comes a few ms
    # after the command, and a command arriving before that reply is sent
    # goes unanswered. Runners deliver replies after reply_delay_s.
    reply_delay_s: float = 0.003
    drop_while_busy: bool = True
    scope_interval_s: float = 0.25  # hardware: about 4 sweeps per second (H7300-14)
    # Also observed (H7300-4): after TX off is acknowledged the radio keeps
    # reporting TX for roughly 15 to 65 ms.
    tx_release_s: float = 0.04
    state: SimState = field(default_factory=SimState)
    dropped: list[Frame] = field(default_factory=list)
    received: list[Frame] = field(default_factory=list)
    tx_history: list[bool] = field(default_factory=list)
    parser: FrameParser = field(default_factory=FrameParser)

    def __post_init__(self) -> None:
        if self.address is None:
            self.address = self.model.default_address.value
        start = _START_HZ.get(self.model.driver_name)
        if start is not None and self.state.frequency_hz == SimState.frequency_hz:
            self.state.frequency_hz = start
        self._busy_until = 0.0
        self._rx_at: float | None = None  # when a pending TX -> RX switch completes

    @property
    def addr(self) -> int:
        assert self.address is not None
        return self.address

    # -- I/O ------------------------------------------------------------
    def handle_bytes(self, data: bytes, now: float | None = None) -> bytes:
        """Process incoming bytes at time `now` (monotonic seconds); return the reply bytes."""
        now = time.monotonic() if now is None else now
        out = bytearray()
        for frame in self.parser.feed(data):
            if self.echo_back:
                out += frame.encode()
            broadcast_id = frame.to_addr == 0x00 and frame.payload == CivCommand.READ_ID.prefix
            if frame.to_addr != self.addr and not broadcast_id:
                continue
            if self.drop_while_busy and now < self._busy_until:
                self.dropped.append(frame)
                continue
            self.received.append(frame)
            if self.silent:
                continue
            reply = bytes([NG]) if self.powered_off else self._handle(frame, now)
            if reply is not None:
                out += encode_frame(frame.from_addr, self.addr, reply)
                self._busy_until = now + self.reply_delay_s
        return bytes(out)

    # -- front panel (test hooks) ----------------------------------------
    def front_panel_tune(self, hz: int) -> bytes:
        """Simulate turning the VFO knob. Returns the transceive frame, if any."""
        self.state.frequency_hz = hz
        if not self.transceive or not self.model.supports(CivCommand.TRANSCEIVE_FREQUENCY):
            return b""
        return encode_frame(TRANSCEIVE_TO, self.addr, b"\x00" + encode_frequency(hz))

    def front_panel_mode(self, mode: Mode) -> bytes:
        self.state.mode_code = self.model.modes[mode].value
        if not self.transceive or not self.model.supports(CivCommand.TRANSCEIVE_MODE):
            return b""
        return encode_frame(
            TRANSCEIVE_TO, self.addr, bytes([0x01, self.state.mode_code, self.state.filter_code])
        )

    # -- command handling --------------------------------------------------
    def reply_sent(self) -> None:
        """Runners call this once a reply is on the wire: the radio is free again.

        Busy ends here rather than by the clock, because event-loop timers can
        fire early on Windows (about 15 ms clock granularity), which would make
        the simulator drop a command the real radio would answer.
        """
        self._busy_until = 0.0

    def _handle_scope(self, p: bytes) -> bytes:
        """27 xx. Settings need the 00 selector; a bare read gets NG, as on hardware."""
        st = self.state
        ok, ng = bytes([OK]), bytes([NG])
        sub, data = p[1:2], p[2:]
        if sub in (b"\x10", b"\x11"):
            attr = "scope_on" if sub == b"\x10" else "scope_output"
            if not data:
                return p + (b"\x01" if getattr(st, attr) else b"\x00")
            if data in (b"\x00", b"\x01"):
                setattr(st, attr, data == b"\x01")
                if attr == "scope_output" and st.scope_output:
                    st.scope_on = True
                return ok
            return ng
        dual = self.model.supports(CivCommand.SCOPE_BAND)
        if sub == b"\x12" and dual:
            if not data:
                return p + bytes([st.scope_band])
            if data in (b"\x00", b"\x01"):
                st.scope_band = data[0]
                return ok
            return ng
        if not data or data[0] not in ((0x00, 0x01) if dual else (0x00,)):
            return ng
        arg = data[1:]
        simple = {b"\x14": "scope_mode", b"\x16": "scope_edge", b"\x1a": "scope_speed"}
        if sub in simple:
            if not arg:
                return p + bytes([getattr(st, simple[sub])])
            spec = self.model.scope
            assert spec is not None
            limits = {b"\x14": range(len(spec.modes)), b"\x16": range(1, spec.edges + 1)}
            if sub in limits and arg[0] not in limits[sub]:
                return ng  # code the model's document doesn't list
            setattr(st, simple[sub], arg[0])
            return ok
        if sub == b"\x17":
            if not arg:
                return p + (b"\x01" if st.scope_hold else b"\x00")
            st.scope_hold = arg[0] == 1
            return ok
        if sub == b"\x15":
            if not arg:
                return p + scope_civ.encode_span(st.scope_span)
            try:
                span = scope_civ.decode_span(arg)
            except ValueError:  # BcdError, or ReplyError for a wrong length
                return ng
            if span not in scope_civ.SPANS_HZ:
                return ng  # refused: the radio keeps its span
            st.scope_span = span
            return ok
        if sub == b"\x19":
            if not arg:
                return p + st.scope_ref
            st.scope_ref = bytes(arg)
            return ok
        return ng

    def tx_frequency_hz(self) -> int:
        """1C 03: the frequency a key-up would use.

        IC-9700 hardware (H9700-5): the selected band transmits, MAIN or SUB;
        in satellite mode the SUB (uplink) band does (Basic Manual 7-1).
        """
        st = self.state
        if st.split_tx_hz is not None:
            return st.split_tx_hz
        if not self.model.supports(CivCommand.BAND_MAIN) or not st.satellite:
            return st.frequency_hz
        return st.frequency_hz if st.selected_band == 1 else st.other_band[0]

    def _swap_band_values(self) -> None:
        st = self.state
        current = (st.frequency_hz, st.mode_code, st.filter_code)
        st.frequency_hz, st.mode_code, st.filter_code = st.other_band
        st.other_band = current

    def _handle_bands(self, p: bytes) -> bytes | None:
        """07 B0/D0/D1/D2 and 16 59/5A on dual-band models; None if not one of these."""
        st, ok, ng = self.state, bytes([OK]), bytes([NG])
        if p in (CivCommand.BAND_MAIN.prefix, CivCommand.BAND_SUB.prefix):
            want = 0 if p == CivCommand.BAND_MAIN.prefix else 1
            if want == 1 and not st.dualwatch:
                return ng  # hardware: 07 D1 is refused while the SUB receiver is off
            if want != st.selected_band:
                self._swap_band_values()
                st.selected_band = want
            return ok
        if p == CivCommand.BAND_SELECTION.prefix:
            return p + bytes([st.selected_band])
        if p == CivCommand.BAND_EXCHANGE.prefix:
            self._swap_band_values()  # contents swap; the selection stays put
            return ok
        for command, attr in (
            (CivCommand.SATELLITE, "satellite"),
            (CivCommand.DUALWATCH, "dualwatch"),
        ):
            if p.startswith(command.prefix):
                data = p[len(command.prefix) :]
                if not data:
                    return p + (b"\x01" if getattr(st, attr) else b"\x00")
                if data in (b"\x00", b"\x01"):
                    setattr(st, attr, data == b"\x01")
                    if attr == "dualwatch" and not st.dualwatch and st.selected_band == 1:
                        self._swap_band_values()  # SUB off: back to MAIN (TODO(verify))
                        st.selected_band = 0
                    return ok
                return ng
        return None

    # -- memory channels (seen on IC-7300 and IC-9700 hardware, 2026-11-30) ---
    def memory_body(
        self,
        hz: int,
        mode_code: int,
        filter_code: int,
        name: str = "",
        split_tx_hz: int | None = None,
        duplex: int = 0,
        tone: int = 0,
        offset_hz: int = 0,
        tone_hz: float = 88.5,
        tsql_hz: float = 88.5,
    ) -> bytes:
        """Contents as the model's layout stores them (test hook and 09)."""
        spec = self.model.memory
        assert spec is not None
        lay = spec.layout

        def block(freq: int) -> bytearray:
            b = bytearray(lay.block_length)
            b[0:7] = encode_frequency(freq) + bytes([mode_code, filter_code])
            if lay.data_tone_byte is not None:
                b[lay.data_tone_byte] = tone
            if lay.duplex_tone_byte is not None:
                b[lay.duplex_tone_byte] = (duplex << 4) | tone
            if lay.duplex_offset_byte is not None:
                o = lay.duplex_offset_byte
                b[o : o + 3] = encode_bcd_le(offset_hz // 100, 3)
            if lay.tone_freq_byte is not None:
                o = lay.tone_freq_byte
                b[o : o + 6] = _tone_bytes(tone_hz) + _tone_bytes(tsql_hz)
            if lay.dtcs_byte is not None:
                b[lay.dtcs_byte : lay.dtcs_byte + 3] = b"\x00\x00\x23"
            return b

        select = 0x10 if split_tx_hz is not None and lay.split_in_select else 0x00
        blocks = block(hz) + b"".join(
            block(split_tx_hz if split_tx_hz is not None else hz) for _ in range(lay.blocks - 1)
        )
        return bytes([select]) + bytes(blocks) + name.ljust(lay.name_length).encode("ascii")

    def _bank_code(self) -> int | None:
        spec = self.model.memory
        if spec is None or not spec.layout.banks:
            return None
        vfo_hz = self.state.vfo.get("frequency_hz") if self.state.vfo else None
        hz = vfo_hz if isinstance(vfo_hz, int) else self.state.frequency_hz
        bank = spec.layout.bank_for(hz)
        return bank.code if bank else spec.layout.banks[0].code

    def _load_channel(self) -> None:
        st = self.state
        body = st.memories.get((self._bank_code(), st.memory_channel))
        st.blank = body is None
        if body is None:
            return
        lay = self.model.memory.layout if self.model.memory else None
        assert lay is not None
        st.frequency_hz = decode_frequency(body[1:6])
        st.mode_code, st.filter_code = body[6], body[7]
        # On the radio, 0F and 1C 03 then report the channel's split or shift
        # (H7300-19: split ON and TX 29.580 on a 10 m repeater channel).
        st.split_code, st.split_tx_hz = 0x00, None
        block = body[1 : 1 + lay.block_length]
        if lay.split_in_select and body[0] >> 4 == 1:
            st.split_code = 0x01
            st.split_tx_hz = decode_frequency(body[1 + lay.block_length : 6 + lay.block_length])
        tone = None
        if lay.data_tone_byte is not None:
            tone = block[lay.data_tone_byte] & 0x0F
        if lay.duplex_tone_byte is not None:
            tone = block[lay.duplex_tone_byte] & 0x0F
        if tone is not None:  # the channel's tone setting becomes the radio's
            st.tone_flags = {0x42: int(tone == 1), 0x43: int(tone == 2), 0x4B: int(tone == 3)}
        if lay.tone_freq_byte is not None:
            o = lay.tone_freq_byte
            st.tone_data = {**st.tone_data, 0x00: block[o : o + 3], 0x01: block[o + 3 : o + 6]}
        if lay.duplex_tone_byte is not None and lay.duplex_offset_byte is not None:
            duplex = block[lay.duplex_tone_byte] >> 4
            o = lay.duplex_offset_byte
            offset = int(block[o : o + 3][::-1].hex()) * 100
            if duplex in (1, 2):
                st.split_code = 0x10 + duplex
                st.split_tx_hz = st.frequency_hz + (offset if duplex == 2 else -offset)

    def _handle_memory(self, p: bytes) -> bytes | None:
        """07, 08, 09 and 1A 00; None if not one of these."""
        st, ok, ng = self.state, bytes([OK]), bytes([NG])
        spec = self.model.memory
        if spec is None:
            return None
        lay = spec.layout
        if p == CivCommand.VFO_MODE.prefix:
            if st.memory_mode and st.vfo is not None:
                for name, value in st.vfo.items():
                    setattr(st, name, value)
            st.memory_mode, st.vfo, st.blank = False, None, False
            return ok
        if p == CivCommand.MEMORY_MODE.prefix:
            if not st.memory_mode:
                st.vfo = {name: getattr(st, name) for name in _VFO_FIELDS}
            st.memory_mode = True
            self._load_channel()
            return ok
        if p[:1] == b"\x08" and len(p) == 3:
            try:
                number = int(p[1:].hex())
            except ValueError:
                return ng
            if not 1 <= number <= lay.channels:
                return ng
            st.memory_channel = number
            if st.memory_mode:
                self._load_channel()
            return ok  # in VFO mode the radio stays in VFO mode (hardware)
        if p == CivCommand.MEMORY_WRITE.prefix:
            f = st.tone_flags
            tone = 3 if f.get(0x4B) else 2 if f.get(0x43) else 1 if f.get(0x42) else 0
            st.memories[(self._bank_code(), st.memory_channel)] = self.memory_body(
                st.frequency_hz,
                st.mode_code,
                st.filter_code,
                tone=tone,
                tone_hz=int(st.tone_data[0x00].hex()) / 10,
                tsql_hz=int(st.tone_data[0x01].hex()) / 10,
            )
            return ok
        if p.startswith(CivCommand.MEMORY_CONTENTS.prefix):
            head = 2 + (1 if lay.banks else 0)
            if len(p) < head + 2:
                return ng
            bank = p[2] if lay.banks else None
            if lay.banks and bank not in {b.code for b in lay.banks}:
                return ng
            try:
                number = int(p[head : head + 2].hex())
            except ValueError:
                return ng
            if not 1 <= number <= lay.channels:
                return ng
            data = p[head + 2 :]
            if not data:
                body = st.memories.get((bank, number))
                return p + (body if body is not None else bytes([mem.EMPTY]))
            if data == bytes([mem.EMPTY]):
                st.memories.pop((bank, number), None)
                return ok
            if len(data) != 1 + lay.blocks * lay.block_length + lay.name_length:
                return ng
            # What the radio would not store: bad BCD, codes not in the manual,
            # a frequency outside the bank, a name with other characters.
            bank_obj = next((b for b in lay.banks if b.code == bank), None)
            try:
                raw = mem.parse(lay, bank_obj, number, p)
                mem.check_name(lay, raw.name)
            except ValueError:
                return ng
            for hz in (raw.frequency_hz, raw.tx_frequency_hz):
                if hz is not None and bank_obj and not bank_obj.low_hz <= hz <= bank_obj.high_hz:
                    return ng
            st.memories[(bank, number)] = bytes(data)
            return ok
        return None

    def reported_tx(self, now: float | None = None) -> bool:
        """TX state as the radio would report it: still TX until the release delay passes."""
        if self.state.transmitting:
            return True
        now = time.monotonic() if now is None else now
        return self._rx_at is not None and now < self._rx_at

    def _handle(self, frame: Frame, now: float) -> bytes | None:
        p = frame.payload
        m = self.model
        ok, ng = bytes([OK]), bytes([NG])

        if p[:1] == b"\x27" and m.scope is not None:
            return self._handle_scope(p)
        if m.supports(CivCommand.BAND_MAIN):
            band_reply = self._handle_bands(p)
            if band_reply is not None:
                return band_reply
        if m.supports(CivCommand.MEMORY_CONTENTS):
            memory_reply = self._handle_memory(p)
            if memory_reply is not None:
                return memory_reply
        if p[:1] == b"\x16" and p[1:2] in (b"\x42", b"\x43", b"\x4b"):
            command = {0x42: CivCommand.REPEATER_TONE, 0x43: CivCommand.TONE_SQUELCH}.get(
                p[1], CivCommand.DTCS
            )
            if not m.supports(command):
                return ng
            if len(p) == 2:
                return p + bytes([self.state.tone_flags[p[1]]])
            if len(p) == 3 and p[2] in (0, 1):
                self.state.tone_flags[p[1]] = p[2]
                return ok
            return ng
        if p[:1] == b"\x1b" and p[1:2] in (b"\x00", b"\x01", b"\x02"):
            command = (
                CivCommand.TONE_FREQUENCY,
                CivCommand.TSQL_FREQUENCY,
                CivCommand.DTCS_CODE,
            )[p[1]]
            if not m.supports(command):
                return ng
            if len(p) == 2:
                return p + self.state.tone_data[p[1]]
            if len(p) == 5:
                self.state.tone_data[p[1]] = bytes(p[2:])
                return ok
            return ng
        if p[:1] == b"\x0f" and m.supports(CivCommand.SPLIT):
            if len(p) == 1:
                return p + bytes([self.state.split_code])
            if len(p) == 2 and p[1] in (0x00, 0x01):
                self.state.split_code = p[1]
                return ok
            return ng

        level_cmds = {c.prefix: c for c in LEVEL_COMMANDS.values() if m.supports(c)}
        meter_cmds = {c.prefix: c for c in METER_COMMANDS.values() if m.supports(c)}
        if p[:2] in level_cmds:
            sub = p[1]
            if len(p) == 2:
                return p + cmd.encode_level(self.state.levels.get(sub, 0))
            try:
                self.state.levels[sub] = cmd.decode_level(p[2:])
            except cmd.ReplyError:
                return ng
            return ok
        if p[:2] in meter_cmds and len(p) == 2:
            sub = p[1]
            if sub == 0x02:
                value = self.state.s_meter
            else:
                value = self.state.tx_meters.get(sub, 0) if self.reported_tx(now) else 0
            return p + cmd.encode_level(value)
        if p[:2] == CivCommand.DATA_MODE.prefix and m.supports(CivCommand.DATA_MODE):
            data = p[2:]
            if not data:
                flt = self.state.filter_code if self.state.data_mode else 0
                return p + bytes([int(self.state.data_mode), flt])
            if len(data) == 2 and data[0] in (0, 1):
                self.state.data_mode = data[0] == 1
                if data[0] == 1 and data[1]:
                    self.state.filter_code = data[1]
                return ok
            return ng

        if p == cmd.read_frequency() and m.supports(CivCommand.READ_FREQUENCY):
            if self.state.blank:
                return b"\x03\xff"  # an empty memory channel (hardware, both radios)
            return b"\x03" + encode_frequency(self.state.frequency_hz)
        if p[:1] == b"\x05" and m.supports(CivCommand.SET_FREQUENCY):
            try:
                hz = decode_frequency(p[1:])
            except BcdError:
                return ng
            if not 0 < hz <= m.max_encodable_hz:
                return ng
            self.state.frequency_hz = hz
            return ok
        if p == cmd.read_mode() and m.supports(CivCommand.READ_MODE):
            return bytes([0x04, self.state.mode_code, self.state.filter_code])
        if p[:1] == b"\x06" and m.supports(CivCommand.SET_MODE):
            data = p[1:]
            codes = {e.value for e in m.modes.values()}
            filters = {e.value for e in m.filters.values()}
            if len(data) not in (1, 2) or data[0] not in codes:
                return ng
            if len(data) == 2 and data[1] not in filters:
                return ng
            self.state.mode_code = data[0]
            if len(data) == 2:
                self.state.filter_code = data[1]
            return ok
        if p == CivCommand.READ_ID.prefix and m.supports(CivCommand.READ_ID):
            # An IC-705 answered with its default address as the ID (H705-1).
            return p + bytes([m.default_address.value])
        if p == CivCommand.READ_TX_FREQUENCY.prefix and m.supports(CivCommand.READ_TX_FREQUENCY):
            return p + encode_frequency(self.tx_frequency_hz())
        if p.startswith(CivCommand.TX_STATE.prefix) and m.supports(CivCommand.TX_STATE):
            data = p[len(CivCommand.TX_STATE.prefix) :]
            if not data:
                return CivCommand.TX_STATE.prefix + (b"\x01" if self.reported_tx(now) else b"\x00")
            if data in (b"\x00", b"\x01"):
                want_tx = data == b"\x01"
                if want_tx:
                    self._rx_at = None
                elif self.state.transmitting and self._rx_at is None:
                    self._rx_at = now + self.tx_release_s
                self.state.transmitting = want_tx
                self.tx_history.append(want_tx)
                return ok
            return ng
        return ng


def add_demo_memories(sim: IcomSimulator) -> None:
    """A few made-up channels, so `serve --simulate` has a memory list to show."""
    spec = sim.model.memory
    if spec is None:
        return
    st = sim.state
    if not spec.layout.banks:  # IC-7300: HF, plus a 10 m repeater (split, as the radio stores it)
        st.memories[(None, 1)] = sim.memory_body(7_200_000, 0x00, 0x02, "SIM NET")
        st.memories[(None, 2)] = sim.memory_body(
            29_620_000, 0x05, 0x01, "SIM RPT", split_tx_hz=29_520_000, tone=1, tone_hz=162.2
        )
        st.memories[(None, 3)] = sim.memory_body(14_074_000, 0x01, 0x01, "FT8 20M")
        return
    vhf, uhf = spec.layout.banks[0].code, spec.layout.banks[1].code
    st.memories[(vhf, 1)] = sim.memory_body(
        146_940_000, 0x05, 0x01, "SIM RPT", duplex=1, tone=1, offset_hz=600_000, tone_hz=100.0
    )
    st.memories[(vhf, 2)] = sim.memory_body(146_520_000, 0x05, 0x01, "SIM SIMPLEX")
    st.memories[(uhf, 1)] = sim.memory_body(
        442_100_000, 0x05, 0x01, "SIM UHF RPT", duplex=2, tone=2, offset_hz=5_000_000, tsql_hz=127.3
    )


# What memory mode leaves behind and VFO mode restores.
_VFO_FIELDS = (
    "frequency_hz",
    "mode_code",
    "filter_code",
    "split_code",
    "split_tx_hz",
    "tone_flags",
    "tone_data",
)


def _tone_bytes(hz: float) -> bytes:
    """88.5 Hz as 00 08 85."""
    return bytes.fromhex(f"{round(hz * 10):06d}")


# Where a model's simulator starts, when SimState's HF default makes no sense.
_START_HZ = {"icom.ic9700": 144_200_000}

_SIGNALS_HZ = (
    1_840_000,
    3_573_000,
    7_074_000,
    7_200_000,
    10_136_000,
    14_074_000,
    14_230_000,
    14_285_000,
    18_100_000,
    21_074_000,
    24_915_000,
    28_074_000,
    50_313_000,
    144_174_000,
    144_300_000,
    145_500_000,
    432_174_000,
    432_200_000,
)  # fixed test carriers so the waterfall has something to show


def _scope_line(sim: IcomSimulator, now: float) -> ScopeLine:
    st, spec = sim.state, sim.model.scope
    assert spec is not None
    if st.scope_mode == scope_civ.MODE_CENTER:
        low, high = st.frequency_hz - st.scope_span, st.frequency_hz + st.scope_span
    else:
        low, high = st.fixed_edges
    n = spec.points
    step = (high - low) / (n - 1)
    seed = int(now * 4) * 7919
    pts = bytearray()
    for i in range(n):
        f = low + i * step
        seed = (seed * 1103515245 + 12345) & 0x7FFFFFFF
        v = 12 + (seed >> 16) % 14
        for s in _SIGNALS_HZ:
            d = abs(f - s)
            if d < 1500:
                v = max(v, int(110 - d / 20))
        if sim.reported_tx(now) and abs(f - st.frequency_hz) < 1200:
            v = 155
        pts.append(min(v, spec.max_value))
    return ScopeLine(int(low), int(high), bytes(pts), spec.max_value, st.scope_mode != 0)


def scope_sweep_bytes(sim: IcomSimulator, now: float | None = None) -> bytes:
    """One sweep as the radio sends it: 11 frames addressed to the controller."""
    now = time.monotonic() if now is None else now
    st = sim.state
    line = _scope_line(sim, now)
    payloads = scope_civ.sweep_frames(
        line, st.scope_mode, st.frequency_hz, st.scope_span, band=st.scope_band
    )
    return b"".join(encode_frame(0xE0, sim.addr, p) for p in payloads)


def attach_loopback(sim: IcomSimulator, end: LoopbackEnd) -> None:
    """Make the simulator answer on one end of a loopback pair (end must be opened)."""

    def deliver(reply: bytes) -> None:
        # Write directly, not through the queue, like a real UART would.
        peer = end.peer
        sim.reply_sent()
        if end.is_open and peer is not None and peer.is_open:
            peer._deliver(reply)

    ticking = False

    def tick() -> None:
        nonlocal ticking
        peer = end.peer
        if not (sim.state.scope_output and end.is_open and peer is not None and peer.is_open):
            ticking = False
            return
        peer._deliver(scope_sweep_bytes(sim))
        asyncio.get_running_loop().call_later(sim.scope_interval_s, tick)

    def on_data(data: bytes) -> None:
        nonlocal ticking
        reply = sim.handle_bytes(data, time.monotonic())
        if reply:
            asyncio.get_running_loop().call_later(sim.reply_delay_s, deliver, reply)
        if sim.state.scope_output and not ticking:
            ticking = True
            asyncio.get_running_loop().call_later(sim.scope_interval_s, tick)

    end.on_data = on_data


def loopback_transport(sim: IcomSimulator) -> LoopbackEnd:
    """A fresh driver-side transport wired to this simulator (for RadioStation factories)."""
    from radio_web_remote.transport.loopback import loopback_pair

    host, radio_end = loopback_pair()
    attach_loopback(sim, radio_end)
    radio_end._open = True  # the radio side never writes through its queue; it is just "on"
    return host


def push_unsolicited(end: LoopbackEnd, data: bytes) -> None:
    """Deliver radio-originated bytes (transceive, junk) to the driver side."""
    peer = end.peer
    if data and peer is not None and peer.is_open:
        peer._deliver(data)


class PtyRunner:
    """Serve the simulator on a POSIX pseudo-terminal. `path` is what a driver opens."""

    # Declared here because on Windows mypy treats the body of __init__ after
    # the platform check as unreachable and would otherwise not type these.
    sim: IcomSimulator
    path: str
    _master: int
    _slave: int
    _stop: threading.Event
    _lock: threading.Lock
    _thread: threading.Thread

    def __init__(self, sim: IcomSimulator) -> None:
        if sys.platform == "win32":
            raise OSError("pseudo-terminals are not available on Windows; use attach_loopback")
        import tty

        self.sim = sim
        self._master, self._slave = os.openpty()
        tty.setraw(self._master)
        tty.setraw(self._slave)
        self.path = os.ttyname(self._slave)
        self._stop = threading.Event()
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, name="icom-sim-pty", daemon=True)

    def start(self) -> PtyRunner:
        self._thread.start()
        return self

    def inject(self, data: bytes) -> None:
        """Write radio-originated bytes (transceive frames, junk) to the line."""
        with self._lock:
            os.write(self._master, data)

    def _run(self) -> None:
        import select

        next_sweep = time.monotonic()
        while not self._stop.is_set():
            if self.sim.state.scope_output and time.monotonic() >= next_sweep:
                with self._lock:
                    sweep = scope_sweep_bytes(self.sim)
                self.inject(sweep)
                next_sweep = time.monotonic() + self.sim.scope_interval_s
            ready, _, _ = select.select([self._master], [], [], 0.05)
            if not ready:
                continue
            try:
                data = os.read(self._master, 4096)
            except OSError:
                return
            if data:
                with self._lock:
                    reply = self.sim.handle_bytes(data, time.monotonic())
                if reply:
                    time.sleep(self.sim.reply_delay_s)
                    self.inject(reply)
                    with self._lock:
                        self.sim.reply_sent()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(1.0)
        for fd in (self._master, self._slave):
            with contextlib.suppress(OSError):
                os.close(fd)

    def __enter__(self) -> PtyRunner:
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()
