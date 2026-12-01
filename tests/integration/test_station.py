"""RadioStation: state cache, controls, transceive, link loss and reconnect."""

import asyncio

import pytest

from radio_web_remote.config import PttConfig, RadioConfig
from radio_web_remote.radios.base import Mode, ModeSetting, RadioRejected
from radio_web_remote.radios.icom import IC7300
from radio_web_remote.sim.icom import IcomSimulator, attach_loopback, push_unsolicited
from radio_web_remote.station.radio_station import ControlDenied, RadioStation
from radio_web_remote.station.tx_controller import Operator, Role, TxLimits
from radio_web_remote.transport.loopback import loopback_pair

ALICE = Operator("sess-alice-0001", "alice", "N0CALL", Role.OPERATOR)
BOB = Operator("sess-bob-00002", "bob", "N1CALL", Role.OPERATOR)
LEE = Operator("sess-lee-00003", "lee", "", Role.LISTENER)
CAROL = Operator(
    "sess-carol-004",
    "carol",
    "N3CALL",
    Role.OPERATOR,
    TxLimits(bands_hz=((14_000_000, 14_350_000),)),
)


class Bench:
    """A simulator that survives reconnects; each connect gets a fresh loopback link."""

    def __init__(self, model=IC7300) -> None:
        self.sim = IcomSimulator(model)
        self.links: list[tuple] = []

    def factory(self):
        host, radio_end = loopback_pair()
        attach_loopback(self.sim, radio_end)
        radio_end._open = True  # the radio side is "always on"
        self.links.append((host, radio_end))
        self.mark = len(self.sim.received)
        return host

    @property
    def radio_end(self):
        return self.links[-1][1]

    @property
    def host(self):
        return self.links[-1][0]


async def wait_for(cond, timeout=2.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while not cond():
        assert loop.time() < end, "condition not met in time"
        await asyncio.sleep(0.01)


@pytest.fixture
async def bench():
    b = Bench()
    st = RadioStation(
        RadioConfig(id="ic7300"),
        PttConfig(heartbeat_interval_s=0.1, heartbeat_timeout_s=0.5),
        transport_factory=b.factory,
        poll_interval_s=0.05,
        lost_after_timeouts=2,
        backoff_s=(0.05, 0.2),
        response_timeout_s=0.1,
        tx_watchdog_s=0.02,
    )
    seen = []
    st.add_listener(seen.append)
    await st.start()
    await wait_for(lambda: st.connected)
    b.station, b.seen = st, seen
    yield b
    await st.close()


async def test_connect_reads_state_and_notifies(bench):
    s = bench.station.state
    assert s.connected and s.model == "IC-7300"
    assert (s.frequency_hz, s.mode, s.filter) == (14_074_000, "USB", 1)
    assert "ptt" in s.features and "LSB" in s.modes
    assert bench.seen and bench.seen[-1].connected
    assert bench.sim.received[0].payload == b"\x1c\x00\x00"
    assert s.to_json()["tx"]["transmitting"] is False


async def test_front_panel_changes_reach_state(bench):
    push_unsolicited(bench.radio_end, bench.sim.front_panel_tune(7_030_000))
    await wait_for(lambda: bench.station.state.frequency_hz == 7_030_000)
    bench.sim.state.mode_code = 0x03  # changed without a transceive frame: the poll catches it
    await wait_for(lambda: bench.station.state.mode == "CW")


async def test_operator_controls(bench):
    await bench.station.set_frequency(ALICE, 10_136_000)
    assert bench.sim.state.frequency_hz == 10_136_000
    await bench.station.set_mode(ALICE, ModeSetting(Mode.CW, 2))
    assert (bench.sim.state.mode_code, bench.sim.state.filter_code) == (0x03, 0x02)


async def test_listener_cannot_control(bench):
    with pytest.raises(ControlDenied):
        await bench.station.set_frequency(LEE, 7_000_000)


async def test_only_tx_holder_controls_while_transmitting(bench):
    await bench.station.tx.ptt_down(ALICE)
    with pytest.raises(ControlDenied, match="N0CALL"):
        await bench.station.set_frequency(BOB, 7_000_000)
    await bench.station.set_frequency(ALICE, 14_100_000)
    await bench.station.tx.ptt_up(ALICE)
    await bench.station.set_frequency(BOB, 7_000_000)


async def test_tx_state_is_in_station_state(bench):
    await bench.station.tx.ptt_down(ALICE)
    assert bench.station.state.tx.holder_callsign == "N0CALL"
    await bench.station.tx.ptt_up(ALICE)
    assert not bench.station.state.tx.transmitting


async def test_front_panel_retune_out_of_band_unkeys(bench):
    await bench.station.tx.ptt_down(CAROL)
    assert bench.sim.state.transmitting
    push_unsolicited(bench.radio_end, bench.sim.front_panel_tune(7_100_000))
    await wait_for(lambda: not bench.sim.reported_tx())
    assert bench.station.state.tx.last_stop_reason.value == "out_of_limits"


async def test_serial_error_drops_tx_and_reconnects_with_tx_off_first(bench):
    await bench.station.tx.ptt_down(ALICE)
    old_host = bench.host
    old_host.on_error(OSError("cable unplugged"))
    await wait_for(lambda: not bench.station.state.tx.transmitting)
    assert bench.station.state.tx.last_stop_reason.value == "radio_error"
    await wait_for(lambda: len(bench.links) >= 2 and bench.station.connected)
    first_on_new_link = bench.sim.received[bench.mark]
    assert first_on_new_link.payload == b"\x1c\x00\x00"
    await wait_for(lambda: not bench.sim.reported_tx())


async def test_silent_radio_marks_disconnected_then_recovers(bench):
    bench.sim.silent = True
    await wait_for(lambda: not bench.station.state.connected)
    assert bench.station.state.error
    bench.sim.silent = False
    await wait_for(lambda: bench.station.state.connected, timeout=3.0)
    assert bench.station.state.error is None


async def test_radio_switched_off_says_so_and_logs_once(bench, caplog):
    """IC-7300 switched off, USB in (2026-11-14): every command answered NG.
    The server blamed the CI-V address and logged three warnings every 5 s."""
    caplog.set_level("DEBUG", logger="radio_web_remote")
    bench.sim.powered_off = True
    await wait_for(lambda: not bench.station.state.connected)
    assert "probably switched off" in bench.station.state.error
    tries = len(bench.links)
    await wait_for(lambda: len(bench.links) >= tries + 4, timeout=5.0)  # it keeps retrying
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert sum("link lost" in w for w in warnings) == 1, warnings
    assert not any("CI-V address" in w or "auto-detect" in w for w in warnings), warnings
    assert sum("poll skipped" in w for w in warnings) <= 1, warnings
    # Switched on: silent for a few seconds while it starts, then answers.
    bench.sim.powered_off, bench.sim.silent = False, True
    tries = len(bench.links)
    await wait_for(lambda: len(bench.links) >= tries + 3, timeout=5.0)
    assert "probably switched off" in bench.station.state.error  # the page keeps saying so
    bench.sim.silent = False
    await wait_for(lambda: bench.station.state.connected, timeout=3.0)
    assert bench.station.state.error is None
    messages = [r.getMessage() for r in caplog.records]
    assert any("ic7300 connected again" in m for m in messages)
    assert sum("starting up?" in m for m in messages) == 1, messages
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert not any("CI-V address" in w for w in warnings), warnings
    assert sum("link lost" in w for w in warnings) == 1, warnings


async def test_silent_radio_names_the_address_once(bench, caplog):
    """A radio that does not answer at all: the CI-V address hint, once."""
    caplog.set_level("WARNING", logger="radio_web_remote")
    bench.sim.silent = True
    await wait_for(lambda: not bench.station.state.connected)
    tries = len(bench.links)
    await wait_for(lambda: len(bench.links) >= tries + 3, timeout=5.0)
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    hints = [w for w in warnings if "check its CI-V address" in w]
    assert len(hints) == 1, warnings
    assert "cannot be found by auto-detect" in hints[0]  # the IC-7300 has no 19 00


async def test_controls_refused_while_disconnected(bench):
    bench.sim.silent = True
    await wait_for(lambda: not bench.station.state.connected)
    with pytest.raises(Exception, match="not connected"):
        await bench.station.set_frequency(ALICE, 7_000_000)


POWER_CAPPED = Operator(
    "sess-dave-0006", "dave", "N4CALL", Role.OPERATOR, TxLimits(max_power_pct=50.0)
)


async def test_state_has_levels_data_mode_and_meters(bench):
    await wait_for(lambda: "s" in bench.station.state.meters)
    st = bench.station.state
    assert st.levels == {"af": 128, "rf_gain": 255, "squelch": 0, "rf_power": 128}
    assert st.data_mode is False
    assert st.meters["s"]["raw"] == 60
    await bench.station.tx.ptt_down(ALICE)
    await wait_for(lambda: "swr" in bench.station.state.meters)
    assert bench.station.state.meters["po"]["raw"] == 150
    await bench.station.tx.ptt_up(ALICE)


async def test_level_and_data_controls(bench):
    from radio_web_remote.radios.base import Level

    await bench.station.set_level(ALICE, Level.AF, 200)
    assert bench.sim.state.levels[0x01] == 200 and bench.station.state.levels["af"] == 200
    await bench.station.set_data_mode(ALICE, True)
    assert bench.sim.state.data_mode and bench.station.state.data_mode
    with pytest.raises(ControlDenied):
        await bench.station.set_level(LEE, Level.AF, 10)


async def test_power_limit(bench):
    from radio_web_remote.radios.base import Level
    from radio_web_remote.station.tx_controller import TxDenied

    # Knob at 128/255 = 50.2% is above a 50% cap: keying is refused.
    with pytest.raises(TxDenied):
        await bench.station.tx.ptt_down(POWER_CAPPED)
    with pytest.raises(ControlDenied):
        await bench.station.set_level(POWER_CAPPED, Level.RF_POWER, 200)
    await bench.station.set_level(POWER_CAPPED, Level.RF_POWER, 100)
    await bench.station.tx.ptt_down(POWER_CAPPED)
    assert bench.sim.state.transmitting
    # Someone turns the RF power knob up on the front panel while keyed: the poll sees it.
    bench.sim.state.levels[0x0A] = 230
    await wait_for(lambda: not bench.sim.reported_tx(), timeout=3.0)
    assert bench.station.state.tx.last_stop_reason.value == "out_of_limits"


async def test_stale_poll_does_not_overwrite_newer_write(bench):
    # Regression (browser tests, 2026-11-13): a poll read the old frequency,
    # a tune landed, then the poll wrote its stale value back over it.
    st = bench.station
    driver = st._live_driver()
    bench.sim.reply_delay_s = 0.03  # widen the window
    poll = asyncio.create_task(st._poll_once(driver))
    await asyncio.sleep(0.005)  # the poll's frequency read is in flight
    await st.set_frequency(ALICE, 21_074_000)
    await poll
    bench.sim.reply_delay_s = 0.003
    assert st.state.frequency_hz == 21_074_000


async def test_idle_radio_loss_does_not_claim_tx_unconfirmed(bench):
    # Found 2026-11-13: with the radio off and nobody transmitting, every client
    # was shown "TX off not confirmed: the radio may still be transmitting".
    bench.sim.silent = True
    await wait_for(lambda: not bench.station.state.connected)
    await asyncio.sleep(0.3)
    assert not bench.station.state.tx.unkey_unconfirmed


async def test_radio_loss_while_keyed_still_warns(bench):
    await bench.station.tx.ptt_down(ALICE)
    bench.sim.silent = True
    await wait_for(lambda: bench.station.state.tx.unkey_unconfirmed, timeout=3.0)


@pytest.fixture
async def bench9700():
    from radio_web_remote.radios.icom import IC9700

    b = Bench(IC9700)
    st = RadioStation(
        RadioConfig(id="ic9700", driver="icom.ic9700"),
        PttConfig(heartbeat_interval_s=0.1, heartbeat_timeout_s=0.5),
        transport_factory=b.factory,
        poll_interval_s=0.05,
        lost_after_timeouts=2,
        backoff_s=(0.05, 0.2),
        response_timeout_s=0.1,
        tx_watchdog_s=0.02,
    )
    await st.start()
    await wait_for(lambda: st.connected)
    b.station = st
    yield b
    await st.close()


async def test_band_state_and_controls(bench9700):
    st, sim = bench9700.station, bench9700.sim
    await wait_for(lambda: st.state.band == "main" and st.state.satellite is False)
    assert st.state.coverage_hz[0] == (144_000_000, 148_000_000)
    await st.set_band(ALICE, "sub")
    assert (st.state.band, st.state.frequency_hz) == ("sub", 432_100_000)
    await st.swap_bands(ALICE)
    assert (st.state.band, st.state.frequency_hz) == ("sub", 144_200_000)
    with pytest.raises(ControlDenied):
        await st.set_band(LEE, "main")  # listeners cannot
    sim.state.selected_band = 0  # changed at the radio: a slow poll notices
    sim._swap_band_values()
    await wait_for(lambda: st.state.band == "main", timeout=3.0)


async def test_dualwatch_control(bench9700):
    st = bench9700.station
    await wait_for(lambda: st.state.dualwatch is True)
    await st.set_band(ALICE, "sub")
    await st.set_dualwatch(ALICE, False)
    assert st.state.dualwatch is False and st.state.band == "main"
    with pytest.raises(RadioRejected):  # the radio refuses SUB
        await st.set_band(ALICE, "sub")
    await st.set_dualwatch(ALICE, True)
    await st.set_band(ALICE, "sub")
    assert st.state.band == "sub"


async def test_band_change_refused_while_transmitting(bench9700):
    st = bench9700.station
    await st.tx.ptt_down(ALICE)
    try:
        with pytest.raises(ControlDenied):
            await st.set_band(ALICE, "sub")  # not even the TX holder
        with pytest.raises(ControlDenied):
            await st.swap_bands(ALICE)
    finally:
        await st.tx.ptt_up(ALICE)


async def test_default_config_finds_a_radio_at_a_changed_address():
    """auto_detect_address is on by default: an IC-705 set to 94 (H705-1) still connects."""
    from radio_web_remote.radios.icom import IC705

    b = Bench(IC705)
    b.sim.address = 0x94
    st = RadioStation(
        RadioConfig(id="ic705", driver="icom.ic705"),
        PttConfig(heartbeat_interval_s=0.1, heartbeat_timeout_s=0.5),
        transport_factory=b.factory,
        poll_interval_s=0.05,
        lost_after_timeouts=2,
        backoff_s=(0.05, 0.2),
        response_timeout_s=0.1,
        tx_watchdog_s=0.02,
    )
    await st.start()
    try:
        await wait_for(lambda: st.connected, timeout=5.0)
        assert st.state.frequency_hz == b.sim.state.frequency_hz
    finally:
        await st.close()


async def test_keyed_holder_cannot_retune_out_of_band(bench):
    """Review B2: refused before the radio is retuned, not stopped after."""
    st, sim = bench.station, bench.sim
    await st.set_frequency(CAROL, 14_200_000)
    await st.tx.ptt_down(CAROL)
    try:
        with pytest.raises(ControlDenied):
            await st.set_frequency(CAROL, 7_100_000)
        assert sim.state.frequency_hz == 14_200_000 and sim.state.transmitting
    finally:
        await st.tx.ptt_up(CAROL)


async def test_an_ng_to_a_slow_item_does_not_drop_the_link(bench):
    """Review B3: the radio refusing one item (NG) is not a lost link."""
    st, sim = bench.station, bench.sim
    original = sim._handle

    def ng_squelch(frame, now):
        if frame.payload == b"\x14\x03":
            return bytes([0xFA])
        return original(frame, now)

    sim._handle = ng_squelch
    await st.tx.ptt_down(ALICE)
    try:
        for _ in range(10):  # many poll ticks, the squelch read among them
            st.tx.heartbeat(ALICE)
            await asyncio.sleep(0.1)
        assert st.connected and st.tx.status.keyed
        assert not st.state.tx.unkey_unconfirmed
    finally:
        await st.tx.ptt_up(ALICE)


async def test_scope_output_turned_off_after_reconnect_with_no_viewers(bench):
    """Review B5-2: the radio may still be streaming after a link loss."""
    await bench.station.set_scope_demand(True)
    assert bench.sim.state.scope_output
    links = len(bench.links)
    bench.host.on_error(OSError("cable glitch"))
    await wait_for(lambda: not bench.station.state.connected)
    await bench.station.set_scope_demand(False)  # the last viewer left meanwhile
    await wait_for(lambda: bench.station.state.connected and len(bench.links) > links)
    await wait_for(lambda: not bench.sim.state.scope_output)


# -- split / duplex and memory channels (H7300-19, H9700-11) ---------------


async def test_split_shows_with_the_tx_frequency(bench):
    st, sim = bench.station, bench.sim
    await wait_for(lambda: st.state.split == "off")
    assert st.state.tx_frequency_hz is None
    sim.state.split_code, sim.state.split_tx_hz = 0x01, 14_210_000
    await wait_for(lambda: st.state.split == "split" and st.state.tx_frequency_hz == 14_210_000)
    sim.state.split_code, sim.state.split_tx_hz = 0x00, None
    await wait_for(lambda: st.state.split == "off" and st.state.tx_frequency_hz is None)


async def test_ic7300_split_outside_limits_cannot_key(bench):
    # The IC-7300 table now has 1C 03, so the TX check reads where split transmits.
    from radio_web_remote.station.tx_controller import TxDenied

    bench.sim.state.split_code, bench.sim.state.split_tx_hz = 0x01, 21_200_000
    with pytest.raises(TxDenied):
        await bench.station.tx.ptt_down(CAROL)  # displayed 14.074 is inside her band
    assert not bench.sim.state.transmitting


async def test_duplex_shows_on_the_ic9700(bench9700):
    st, sim = bench9700.station, bench9700.sim
    sim.state.split_code, sim.state.split_tx_hz = 0x12, 144_800_000
    await wait_for(lambda: st.state.split == "dup+" and st.state.tx_frequency_hz == 144_800_000)


async def test_memory_list_select_and_vfo(bench):
    st, sim = bench.station, bench.sim
    sim.state.memories[(None, 3)] = sim.memory_body(7_200_000, 0x00, 0x02, "NET 40M")
    sim.state.memories[(None, 4)] = sim.memory_body(
        29_620_000, 0x05, 0x01, "RPT", split_tx_hz=29_520_000, tone=1
    )
    assert st.state.memory_channels == 99 and st.state.memory_name_length == 10
    channels = await st.memories(None)
    assert len(channels) == 99 and channels[0].empty
    three, four = channels[2], channels[3]
    assert (three.frequency_hz, three.mode, three.filter, three.name) == (
        7_200_000,
        "LSB",
        2,
        "NET 40M",
    )
    assert (four.split, four.tx_frequency_hz, four.tone, four.mode) == (
        True,
        29_520_000,
        "tone",
        "FM",
    )
    reads = len(sim.received)
    assert await st.memories(None) is channels  # cached: no second read
    assert len(sim.received) - reads < 10  # only polls meanwhile

    await st.select_memory(ALICE, None, 3)
    assert sim.state.memory_mode and sim.state.memory_channel == 3
    assert st.state.frequency_hz == 7_200_000 and st.state.mode == "LSB"
    assert st.state.memory == {
        "number": 3,
        "bank": None,
        "name": "NET 40M",
        "frequency_hz": 7_200_000,
    }
    with pytest.raises(ControlDenied, match="empty"):
        await st.select_memory(ALICE, None, 5)
    with pytest.raises(ControlDenied):
        await st.select_memory(LEE, None, 3)  # listeners can read the list, not select
    assert len(await st.memories(None)) == 99

    await st.select_vfo(ALICE)
    assert not sim.state.memory_mode
    assert st.state.frequency_hz == 14_074_000 and st.state.memory == {}


async def test_memory_label_clears_when_tuned_away(bench):
    st, sim = bench.station, bench.sim
    sim.state.memories[(None, 3)] = sim.memory_body(7_200_000, 0x00, 0x01, "NET")
    await st.select_memory(ALICE, None, 3)
    assert st.state.memory["number"] == 3
    push_unsolicited(bench.radio_end, sim.front_panel_tune(7_201_000))
    await wait_for(lambda: st.state.memory == {})


async def test_save_vfo_to_memory_with_a_name(bench):
    st, sim = bench.station, bench.sim
    sim.state.memories[(None, 3)] = sim.memory_body(7_200_000, 0x00, 0x01, "NET")
    await st.memories(None)
    await st.select_memory(ALICE, None, 3)  # in memory mode: saving goes back to the VFO first
    mark = len(sim.received)
    saved = await st.save_memory(ALICE, 99, "MY CALL")
    # Polls interleave; the writes go in this order.
    writes = [
        f.payload
        for f in sim.received[mark:]
        if f.payload in (b"\x07", b"\x08\x00\x99", b"\x09") or f.payload[:2] == b"\x1a\x00"
    ]
    assert writes[:4] == [b"\x07", b"\x08\x00\x99", b"\x09", b"\x1a\x00\x00\x99"]
    assert (saved.number, saved.frequency_hz, saved.mode, saved.name) == (
        99,
        14_074_000,
        "USB",
        "MY CALL",
    )
    assert sim.state.memories[(None, 99)][-10:] == b"MY CALL   "
    assert not sim.state.memory_mode
    assert (await st.memories(None))[98] == saved  # the cached list follows

    with pytest.raises(ValueError):
        await st.save_memory(ALICE, 98, "MUCH TOO LONG")  # before anything is written
    assert (None, 98) not in sim.state.memories
    with pytest.raises(ValueError):
        await st.save_memory(ALICE, 100, None)


async def test_memory_controls_refused_while_transmitting(bench):
    st, sim = bench.station, bench.sim
    sim.state.memories[(None, 3)] = sim.memory_body(7_200_000, 0x00, 0x01, "NET")
    await st.tx.ptt_down(ALICE)
    try:
        for call in (
            st.select_memory(ALICE, None, 3),
            st.select_vfo(ALICE),
            st.save_memory(ALICE, 99, None),
        ):
            with pytest.raises(ControlDenied):
                await call
    finally:
        await st.tx.ptt_up(ALICE)
    assert not sim.state.memory_mode and (None, 99) not in sim.state.memories


async def test_ic9700_memories_are_per_band(bench9700):
    st, sim = bench9700.station, bench9700.sim
    assert st.state.memory_banks == ("144", "430", "1200")
    sim.state.memories[(0x01, 2)] = sim.memory_body(
        146_940_000, 0x05, 0x01, "RPT TEST", duplex=1, tone=1, offset_hz=600_000
    )
    sim.state.memories[(0x02, 1)] = sim.memory_body(446_000_000, 0x05, 0x01, "SIMPLEX")
    vhf = await st.memories("144")
    assert (vhf[1].duplex, vhf[1].tx_frequency_hz, vhf[1].name) == ("dup-", 146_340_000, "RPT TEST")
    assert (await st.memories("430"))[0].name == "SIMPLEX"
    with pytest.raises(ValueError):
        await st.memories(None)
    with pytest.raises(ControlDenied, match="430"):
        await st.select_memory(ALICE, "430", 1)  # on 144.200: memories are per band
    await st.select_memory(ALICE, "144", 2)
    assert st.state.frequency_hz == 146_940_000 and st.state.memory["bank"] == "144"
    await st.select_vfo(ALICE)
    saved = await st.save_memory(ALICE, 99, None)
    assert (saved.bank, saved.frequency_hz, saved.name) == ("144", 144_200_000, "")
    assert (0x01, 99) in sim.state.memories


async def test_empty_memory_selected_at_the_radio_warns_once(bench, caplog):
    bench.sim.state.memory_mode = bench.sim.state.blank = True  # 03 answers 03 FF
    await asyncio.sleep(0.4)  # several polls
    bench.sim.state.memory_mode = bench.sim.state.blank = False
    warnings = [r.getMessage() for r in caplog.records if "poll skipped" in r.getMessage()]
    assert len(warnings) == 1, warnings
    assert bench.station.connected


async def test_memory_bank_follows_the_frequency(bench9700):
    st = bench9700.station
    assert st.state.memory_bank == "144"
    await st.set_frequency(ALICE, 446_000_000)
    assert st.state.memory_bank == "430"


async def test_tone_shows_in_fm_only(bench):
    st, sim = bench.station, bench.sim
    await st.set_mode(ALICE, ModeSetting(Mode.FM))
    sim.state.tone_flags[0x42] = 1
    sim.state.tone_data[0x00] = b"\x00\x10\x00"
    await wait_for(lambda: st.state.tone == {"mode": "tone", "hz": 100.0, "code": None})
    sim.state.tone_flags[0x43] = 1  # TSQL wins over TONE (the radio has one at a time)
    await wait_for(lambda: st.state.tone == {"mode": "tsql", "hz": 88.5, "code": None})
    await st.set_mode(ALICE, ModeSetting(Mode.USB))
    await wait_for(lambda: st.state.tone == {})


async def test_memory_brings_its_tone(bench9700):
    st, sim = bench9700.station, bench9700.sim
    sim.state.memories[(0x01, 2)] = sim.memory_body(
        146_940_000, 0x05, 0x01, "RPT", duplex=1, tone=1, offset_hz=600_000, tone_hz=123.0
    )
    await st.select_memory(ALICE, "144", 2)
    await wait_for(lambda: st.state.tone.get("hz") == 123.0 and st.state.split == "dup-")
    assert (await st.memories("144"))[1].tone_hz == 123.0


async def test_vfo_mode_follows_the_page_and_memo_returns_to_the_last_channel(bench):
    st, sim = bench.station, bench.sim
    sim.state.memories[(None, 3)] = sim.memory_body(7_200_000, 0x00, 0x01, "NET")
    sim.state.memories[(None, 4)] = sim.memory_body(7_210_000, 0x00, 0x01, "OTHER")
    assert st.state.vfo_mode is None  # not known until the page sets it
    await st.select_memory(ALICE, None, 4)
    assert st.state.vfo_mode == "memory"
    await st.set_frequency(ALICE, 7_211_000)  # tuning in memory mode: still memory mode
    assert st.state.vfo_mode == "memory" and st.state.memory == {}
    await st.select_vfo(ALICE)
    assert st.state.vfo_mode == "vfo"
    await st.select_memory_mode(ALICE)  # MEMO: back to channel 4
    assert st.state.vfo_mode == "memory" and st.state.memory["number"] == 4
    await st.save_memory(ALICE, 99, None)
    assert st.state.vfo_mode == "vfo"


async def test_memo_uses_the_radios_channel_and_refuses_an_empty_one(bench):
    st, sim = bench.station, bench.sim
    sim.state.memories[(None, 3)] = sim.memory_body(7_200_000, 0x00, 0x01, "NET")
    await st.memories(None)
    sim.state.memory_channel = 3  # set at the radio; nothing picked on the page yet
    await st.select_memory_mode(ALICE)
    assert st.state.frequency_hz == 7_200_000 and st.state.memory["name"] == "NET"
    await st.select_vfo(ALICE)
    st._last_channel.clear()
    sim.state.memory_channel = 50  # empty
    with pytest.raises(ControlDenied, match="empty"):
        await st.select_memory_mode(ALICE)
    assert not sim.state.memory_mode and st.state.vfo_mode == "vfo"
    assert st.state.frequency_hz == 14_074_000


async def test_new_repeater_channel_on_the_ic7300_is_stored_as_split(bench):
    from radio_web_remote.radios.base import NewChannel

    st, sim = bench.station, bench.sim
    await st.memories(None)
    before = (sim.state.frequency_hz, sim.state.mode_code, sim.state.memory_mode)
    mark = len(sim.received)
    saved = await st.create_memory(
        ALICE,
        None,
        4,
        NewChannel(29_620_000, Mode.FM, shift="dup-", offset_hz=100_000, tone="tone",
                   tone_hz=162.2, name="RPT 10M"),
    )  # fmt: skip
    assert (saved.split, saved.tx_frequency_hz, saved.tone, saved.tone_hz) == (
        True, 29_520_000, "tone", 162.2,
    )  # fmt: skip
    assert saved.name == "RPT 10M" and (await st.memories(None))[3] == saved
    # No retune, mode change, VFO/memory select or VFO write; one 1A 00 write.
    sent = [f.payload for f in sim.received[mark:]]
    assert not [p for p in sent if p[:1] in (b"\x05", b"\x06", b"\x07", b"\x08", b"\x09")]
    assert len([p for p in sent if p[:4] == b"\x1a\x00\x00\x04" and len(p) > 4]) == 1
    assert (sim.state.frequency_hz, sim.state.mode_code, sim.state.memory_mode) == before


async def test_new_channel_only_into_an_empty_one(bench):
    from radio_web_remote.radios.base import NewChannel

    st, sim = bench.station, bench.sim
    sim.state.memories[(None, 3)] = stored = sim.memory_body(7_200_000, 0x00, 0x01, "NET")
    new = NewChannel(14_200_000, Mode.USB, shift="split", tx_frequency_hz=14_210_000)
    with pytest.raises(ControlDenied, match="not empty"):
        await st.create_memory(ALICE, None, 3, new)
    assert sim.state.memories[(None, 3)] == stored
    with pytest.raises(ControlDenied):
        await st.create_memory(LEE, None, 5, new)  # listeners change nothing
    with pytest.raises(ValueError, match="FM"):
        await st.create_memory(
            ALICE, None, 5, NewChannel(14_200_000, Mode.USB, tone="tone", tone_hz=88.5)
        )
    with pytest.raises(ValueError, match="standard tones"):
        await st.create_memory(
            ALICE, None, 5, NewChannel(29_620_000, Mode.FM, tone="tone", tone_hz=88.0)
        )
    with pytest.raises(ValueError, match=r"DTCS|tone must be"):
        await st.create_memory(ALICE, None, 5, NewChannel(29_620_000, Mode.FM, tone="dtcs"))
    assert (None, 5) not in sim.state.memories
    saved = await st.create_memory(ALICE, None, 5, new)
    assert (saved.mode, saved.split, saved.tx_frequency_hz) == ("USB", True, 14_210_000)


async def test_new_split_channel_on_the_ic9700_is_stored_as_duplex(bench9700):
    from radio_web_remote.radios.base import NewChannel

    st, sim = bench9700.station, bench9700.sim
    opts = st.state.memory_options
    assert opts["stores"] == "duplex" and "dtcs" in opts["tones"] and "DV" not in opts["modes"]
    assert opts["banks"]["144"]["max_offset_hz"] == 9_999_900
    saved = await st.create_memory(
        ALICE, "430", 9,
        NewChannel(442_100_000, Mode.FM, shift="split", tx_frequency_hz=447_100_000,
                   tone="dtcs", dtcs_code="754", dtcs_polarity="NR", name="UHF SPLIT"),
    )  # fmt: skip
    assert (saved.bank, saved.duplex, saved.tx_frequency_hz) == ("430", "dup+", 447_100_000)
    assert (saved.tone, saved.dtcs_code, saved.name) == ("dtcs", "754 NR", "UHF SPLIT")
    assert (0x02, 9) in sim.state.memories
    for bad in (
        NewChannel(146_940_000, Mode.FM, shift="dup-", offset_hz=10_000_000),  # 9.9999 MHz at most
        NewChannel(147_900_000, Mode.FM, shift="dup+", offset_hz=600_000),  # TX above 148 MHz
        NewChannel(146_940_000, Mode.FM, shift="dup-", offset_hz=600_050),  # 100 Hz steps
        NewChannel(146_940_000, Mode.DV),  # D-STAR needs call signs
        NewChannel(446_000_000, Mode.FM),  # not the 144 bank
    ):
        with pytest.raises(ValueError):
            await st.create_memory(ALICE, "144", 10, bad)
    assert (0x01, 10) not in sim.state.memories
