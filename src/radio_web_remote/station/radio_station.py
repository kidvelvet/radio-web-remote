"""One radio: its link, driver, state cache, TX controller, and reconnect loop.

- On every (re)connect the driver sends TX off before anything else.
- State comes from the radio's own transceive frames plus a slow poll
  (ADR 0001 D4). Hardware showed one transceive frame can be missed
  (docs/hardware-test.md, H7300-2), so the poll is not optional.
- Losing the link (serial error, or several poll timeouts in a row) drops
  any TX holder, marks the radio disconnected, and retries with backoff.
- Controls are refused for listeners, and for anyone but the TX holder
  while someone is transmitting.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from typing import Any

from radio_web_remote.audio.backend import AudioBackend
from radio_web_remote.audio.router import AudioRouter
from radio_web_remote.config import PttConfig, RadioConfig
from radio_web_remote.devices.serial_ports import model_for_driver, resolve_port
from radio_web_remote.radios import registry
from radio_web_remote.radios.base import (
    Feature,
    Level,
    MemoryChannel,
    MemoryInUse,
    Meter,
    MeterReading,
    ModeSetting,
    NewChannel,
    RadioBadReply,
    RadioBlank,
    RadioDriver,
    RadioError,
    RadioRejected,
    RadioTimeout,
    ScopeLine,
    StateEvent,
    Unsupported,
)
from radio_web_remote.station.tx_controller import (
    AuditSink,
    Operator,
    Role,
    TxController,
    TxDenied,
    TxStatus,
)
from radio_web_remote.transport.base import ByteTransport
from radio_web_remote.transport.serial_port import SerialTransport

log = logging.getLogger(__name__)

TransportFactory = Callable[[], ByteTransport]
StateListener = Callable[["RadioState"], None]
ScopeListener = Callable[[ScopeLine], None]


class ControlDenied(PermissionError):
    pass


class RadioLost(ConnectionError):
    pass


class RadioOff(RadioLost):
    """The radio answers, but refuses even reading its frequency.

    Seen on an IC-7300 switched off with its USB cable in (2026-11-14): the USB
    interface stays powered and answers every command NG. The server reconnects
    by itself once the radio is switched on.
    """

    def __init__(self, model: str) -> None:
        super().__init__(
            f"{model} is not accepting commands: probably switched off. "
            "It reconnects by itself when switched on."
        )


STABLE_LINK_S = 10.0  # a link up this long resets the reconnect backoff
NG_BEFORE_SKIP = 3  # a slow item answered NG this many times in a row is skipped
SCOPE_RETRY_S = 5.0  # a scope on/off the radio refused is retried this often


@dataclass(frozen=True)
class RadioState:
    radio_id: str
    model: str | None = None
    connected: bool = False
    error: str | None = None
    frequency_hz: int | None = None
    mode: str | None = None
    filter: int | None = None
    features: tuple[str, ...] = ()
    modes: tuple[str, ...] = ()
    scope_modes: tuple[str, ...] = ()
    scope_edges: int = 0
    coverage_hz: tuple[tuple[int, int], ...] = ()  # for band shortcuts only
    band: str | None = None  # "main" / "sub" on dual-band radios
    satellite: bool | None = None  # satellite mode (TX on SUB), where the radio reports it
    dualwatch: bool | None = None  # SUB receiver on; SUB can only be selected while on
    split: str | None = None  # "off", "split", "dup-", "dup+", "rps", where the radio reports it
    tx_frequency_hz: int | None = None  # with split or duplex on: where the radio transmits
    tone: dict[str, Any] = field(default_factory=dict)  # FM only: mode, hz, code; {} otherwise
    # "vfo" or "memory" as a page last set it; None when not known (after a
    # reconnect or a band change). A change made at the radio is not seen.
    vfo_mode: str | None = None
    # The memory channel a page selected, while the radio is still on it
    # (number, bank, name, frequency_hz); {} when not known. Radios here
    # cannot report VFO or memory mode, so a front-panel change is not seen.
    memory: dict[str, Any] = field(default_factory=dict)
    memory_banks: tuple[str, ...] = ()  # separate sets of channels (IC-9700: per band)
    memory_bank: str | None = None  # the bank the frequency is in: the one selects and saves use
    memory_channels: int = 0
    memory_name_length: int = 0
    memory_options: dict[str, Any] = field(default_factory=dict)  # what a new channel may hold
    data_mode: bool | None = None
    levels: dict[str, int] = field(default_factory=dict)  # "af" -> 0..255
    meters: dict[str, dict[str, Any]] = field(default_factory=dict)
    scope: dict[str, Any] = field(default_factory=dict)  # mode, span, edge, hold, ref, speed
    audio: dict[str, Any] = field(default_factory=dict)  # available, error, host_mode
    tx: TxStatus = field(default_factory=lambda: TxStatus(False))

    def to_json(self) -> dict[str, Any]:
        d = asdict(self)
        d["tx"] = {
            "transmitting": self.tx.transmitting,
            "keyed": self.tx.keyed,
            "unconfirmed": self.tx.unkey_unconfirmed,
            "holder": self.tx.holder_callsign,
            "since": self.tx.since,
            "last_stop": self.tx.last_stop_reason.value if self.tx.last_stop_reason else None,
        }
        d["features"] = list(self.features)
        d["modes"] = list(self.modes)
        d["scope_modes"] = list(self.scope_modes)
        d["coverage_hz"] = [list(r) for r in self.coverage_hz]
        d["memory_banks"] = list(self.memory_banks)
        return d


class _PttProxy:
    """Lets the TX controller outlive driver instances across reconnects."""

    def __init__(self, station: RadioStation) -> None:
        self._station = station

    async def key(self) -> bool:
        driver = self._station._live_driver()
        return await driver.key()

    async def unkey(self, verify: bool = True) -> bool:
        driver = self._station._live_driver()
        return await driver.unkey(verify)


class RadioStation:
    def __init__(
        self,
        cfg: RadioConfig,
        ptt: PttConfig,
        transport_factory: TransportFactory | None = None,
        audit: AuditSink | None = None,
        poll_interval_s: float = 1.0,
        lost_after_timeouts: int = 3,
        backoff_s: tuple[float, float] = (0.5, 5.0),
        response_timeout_s: float = 0.5,
        tx_watchdog_s: float = 0.1,
        meter_interval_s: float = 0.25,
        radio_audio: AudioBackend | None = None,
        host_audio: AudioBackend | None = None,
    ) -> None:
        self.cfg = cfg
        self._factory = transport_factory or self._serial_factory
        self._poll_interval = poll_interval_s
        self._lost_after = lost_after_timeouts
        self._backoff = backoff_s
        self._response_timeout = response_timeout_s
        self._meter_interval = meter_interval_s
        self._driver: RadioDriver | None = None
        self._connected = False
        self._connected_once = False
        # Per-field write counters. A poll result is applied only if nothing
        # wrote that field while the poll was in flight; otherwise a stale
        # reading could overwrite a newer value (seen in browser tests).
        self._writes: dict[str, int] = {}
        self.state = RadioState(cfg.id)
        self._listeners: list[StateListener] = []
        self._scope_listeners: list[ScopeListener] = []
        self._scope_wanted = False
        self._scope_applied: bool | None = None  # last told successfully; None = unknown
        self._scope_failed = False
        self._scope_retry_at = 0.0
        self._task: asyncio.Task[None] | None = None
        self._ng_counts: dict[str, int] = {}
        self._recheck_hz: int | None = None
        self._recheck_task: asyncio.Task[None] | None = None
        self._connected_at = 0.0
        self._down_reason: str | None = None  # the last outage, logged once
        self._was_off = False  # the last outage was a radio switched off
        self._start_logged = False  # "starting up?" said for this outage
        self._connect_problem: str | None = None
        # Memory lists read from the radio, per bank (None: a radio with one set).
        self._memories: dict[str | None, list[MemoryChannel]] = {}
        self._memory_reads: dict[str | None, asyncio.Task[list[MemoryChannel]]] = {}
        self._last_channel: dict[str | None, int] = {}  # per bank, as selected from a page
        self.tx = TxController(
            cfg.id,
            _PttProxy(self),
            ptt,
            frequency=lambda: self.state.frequency_hz,
            tx_frequency=self._tx_frequency,
            power=lambda: self.state.levels.get(Level.RF_POWER.value),
            audit=audit,
            watchdog_interval_s=tx_watchdog_s,
        )
        self.tx.add_listener(self._on_tx_status)
        self.audio = AudioRouter(
            radio_audio,
            host_audio,
            holder=lambda: self.tx.status.holder_session if self.tx.status.transmitting else None,
        )
        self._audio_watch: asyncio.Task[None] | None = None

    # -- lifecycle -------------------------------------------------------
    def _serial_factory(self) -> ByteTransport:
        model = model_for_driver(self.cfg.driver)
        return SerialTransport(resolve_port(self.cfg.match, model=model), self.cfg.baud)

    def _on_tx_status(self, status: TxStatus) -> None:
        if not status.transmitting:
            self.audio.tx_ended()
        self._update(tx=status)

    async def _watch_audio(self) -> None:
        while True:
            self._update(
                audio={
                    "available": self.audio.running,
                    "error": self.audio.error,
                    "host_mode": self.audio.host_available,
                }
            )
            await asyncio.sleep(1.0)

    async def start(self) -> None:
        await self.tx.start()
        await self.audio.start()
        if self._audio_watch is None:
            self._audio_watch = asyncio.create_task(self._watch_audio())
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name=f"station-{self.cfg.id}")

    async def close(self) -> None:
        await self.tx.close()  # unkeys first
        if self._audio_watch is not None:
            self._audio_watch.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._audio_watch
            self._audio_watch = None
        await self.audio.close()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        if self._recheck_task is not None:
            self._recheck_task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._recheck_task
        await self._drop_driver()

    @property
    def connected(self) -> bool:
        return self._connected

    def _live_driver(self) -> RadioDriver:
        if self._driver is None or not self._connected:
            raise RadioError(f"{self.cfg.id} is not connected")
        return self._driver

    @staticmethod
    def _loop_time() -> float:
        return asyncio.get_running_loop().time()

    async def _run(self) -> None:
        delay = self._backoff[0]
        while True:
            try:
                await self._serve_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                reason = str(exc) or type(exc).__name__
                # Once per outage: a radio switched off is retried every few
                # seconds, and each retry fails the same way.
                if isinstance(exc, RadioOff):
                    self._was_off, self._start_logged = True, False
                if self._was_off and isinstance(exc, RadioTimeout):
                    # Switched on again: silent for a few seconds while it starts
                    # (IC-7300, 2026-11-14). Not an address problem; keep the page's text.
                    if not self._start_logged:
                        log.info("radio %s not answering yet (starting up?): %s", self.cfg.id, exc)
                        self._start_logged = True
                    reason = self._down_reason or reason
                elif reason != self._down_reason:
                    extra = ""
                    if self._connect_problem and not isinstance(exc, RadioOff):
                        extra = f" ({self._connect_problem})"
                    log.warning("radio %s link lost: %s%s", self.cfg.id, reason, extra)
                else:
                    log.debug("radio %s still down: %s", self.cfg.id, reason)
                self._down_reason = reason
                self._connected = False
                self._update(connected=False, error=reason)
                await self.tx.radio_lost()
                await self._drop_driver()
            if self._connected_once and self._loop_time() - self._connected_at >= STABLE_LINK_S:
                delay = self._backoff[0]  # it worked for a while: start backoff over
            await asyncio.sleep(delay)
            delay = min(delay * 2, self._backoff[1])

    async def _serve_once(self) -> None:
        self._connected_once = False
        self._ng_counts.clear()  # a new link (or a power-cycled radio): ask again
        self._memories.clear()  # it may have been edited at the radio meanwhile
        transport = self._factory()
        driver = registry.create(
            self.cfg.driver,
            transport,
            registry.DriverOptions(
                address=self.cfg.civ_address,
                controller_address=self.cfg.controller_address,
                response_timeout_s=self._response_timeout,
                auto_detect_address=self.cfg.auto_detect_address,
            ),
        )
        lost = asyncio.Event()
        transport.on_error = lambda exc: lost.set()
        self._driver = driver
        await driver.connect()  # TX off first
        self._connect_problem = driver.connect_problem
        driver.add_listener(self._on_radio_event)
        try:
            hz = await driver.get_frequency()
            mode = await driver.get_mode()
        except RadioRejected as exc:
            raise RadioOff(driver.model_name) from exc
        if self._connect_problem:
            log.warning("radio %s: %s", self.cfg.id, self._connect_problem)
        log.info("radio %s connected%s", self.cfg.id, " again" if self._down_reason else "")
        self._down_reason = None
        self._was_off = False
        self._connected = True
        self._connected_once = True
        self._connected_at = self._loop_time()
        self._update(
            model=driver.model_name,
            connected=True,
            error=None,
            frequency_hz=hz,
            mode=mode.mode.value,
            filter=mode.filter,
            features=tuple(sorted(f.value for f in driver.features)),
            modes=tuple(m.value for m in driver.modes),
            scope_modes=driver.scope_modes(),
            scope_edges=driver.scope_edges(),
            coverage_hz=driver.coverage_hz(),
            memory_banks=driver.memory_banks(),
            memory_channels=driver.memory_channels(),
            memory_name_length=driver.memory_name_length(),
            memory_options=driver.memory_options(),
            memory={},  # unknown after a reconnect
            vfo_mode=None,
        )
        # Unknown after a reconnect or restart (it may still be streaming): say it.
        self._scope_applied, self._scope_failed = None, False
        await self._apply_scope(driver)  # re-apply after a reconnect
        slow = self._slow_items(driver)
        timeouts = 0
        for item in slow:  # read everything once up front
            try:
                await self._poll_slow(driver, item)
                timeouts = 0
            except RadioTimeout as exc:  # one lost reply: the round robin reads it later
                timeouts += 1
                if timeouts >= self._lost_after:
                    raise RadioLost(f"no answer to {timeouts} reads in a row") from None
                log.info("radio %s: %s not read yet: %s", self.cfg.id, item, exc)
        meters = asyncio.create_task(self._meter_loop(driver), name=f"meters-{self.cfg.id}")
        try:
            timeouts = 0
            rejected = 0  # basic reads refused in a row: the radio was switched off
            odd = 0  # polls in a row with a refused or unexpected reply, logged once
            turn = 0
            while True:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(lost.wait(), self._poll_interval)
                if lost.is_set():
                    raise RadioLost("serial link error")
                if meters.done() and meters.exception() is not None:
                    raise RadioLost(f"meter polling failed: {meters.exception()}")
                try:
                    await self._poll_once(driver)
                    await self._apply_scope(driver)  # retried until the radio takes it
                    if slow:  # one slow item per tick, round robin
                        await self._poll_slow(driver, slow[turn % len(slow)])
                        turn += 1
                    timeouts = rejected = odd = 0
                except (RadioBadReply, RadioRejected) as exc:  # e.g. a late FA: not a lost link
                    rejected = rejected + 1 if isinstance(exc, RadioRejected) else 0
                    if rejected >= self._lost_after:
                        raise RadioOff(driver.model_name) from exc
                    # Once per streak: an empty memory channel selected at the radio
                    # answers 03 FF to every poll (H7300-19, H9700-11).
                    odd += 1
                    if odd == 1:
                        log.warning(
                            "radio %s: unexpected reply, poll skipped: %s", self.cfg.id, exc
                        )
                except RadioTimeout:
                    timeouts += 1
                    if timeouts >= self._lost_after:
                        raise RadioLost(f"no answer to {timeouts} polls in a row") from None
        finally:
            meters.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await meters

    @staticmethod
    def _slow_items(driver: RadioDriver) -> list[Level | str]:
        items: list[Level | str] = [
            lv for lv in Level if Feature(f"level_{lv.value}") in driver.features
        ]
        if Feature.DATA_MODE in driver.features:
            items.append("data_mode")
        if Feature.MAIN_SUB in driver.features:
            items += ["band", "dualwatch"]
        if Feature.SATELLITE in driver.features:
            items.append("satellite")
        if Feature.SCOPE in driver.features:
            items += [f"scope:{name}" for name in driver.scope_settings_supported()]
        return items

    def _bump(self, *fields: str) -> None:
        for f in fields:
            self._writes[f] = self._writes.get(f, 0) + 1

    def _unchanged_since(self, field: str, mark: int) -> bool:
        return self._writes.get(field, 0) == mark

    async def _poll_slow(self, driver: RadioDriver, item: Level | str) -> None:
        """One slow item. An NG (or 'unsupported') answer skips the item, not the link."""
        key = str(item)
        if self._ng_counts.get(key, 0) >= NG_BEFORE_SKIP:
            return
        try:
            await self._poll_slow_item(driver, item)
        except (RadioRejected, RadioBadReply, Unsupported) as exc:
            n = self._ng_counts[key] = self._ng_counts.get(key, 0) + 1
            if n == NG_BEFORE_SKIP:
                log.warning(
                    "radio %s: %s refused %d times, no longer polled: %s", self.cfg.id, key, n, exc
                )
        else:
            self._ng_counts.pop(key, None)

    async def _poll_slow_item(self, driver: RadioDriver, item: Level | str) -> None:
        if isinstance(item, str) and item.startswith("scope:"):
            name = item.split(":", 1)[1]
            mark = self._writes.get(item, 0)
            value = await driver.get_scope_setting(name)
            if self._unchanged_since(item, mark) and self.state.scope.get(name) != value:
                self._update(scope={**self.state.scope, name: value})
            return
        if item == "band":
            mark = self._writes.get("band", 0)
            band = await driver.get_band()
            if self._unchanged_since("band", mark) and band != self.state.band:
                self._update(band=band)  # changed at the radio; the next poll reads its frequency
            return
        if item == "dualwatch":
            mark = self._writes.get("dualwatch", 0)
            on = await driver.get_dualwatch()
            if self._unchanged_since("dualwatch", mark) and on != self.state.dualwatch:
                self._update(dualwatch=on)
            return
        if item == "satellite":
            sat = await driver.get_satellite()
            if sat != self.state.satellite:
                self._update(satellite=sat)
                await self.tx.recheck_frequency()  # the transmit band just changed
            return
        if item == "split":
            split = await driver.get_split()
            tx_hz = None
            if split != "off" and Feature.TX_FREQUENCY in driver.features:
                tx_hz = await driver.get_tx_frequency()
            self._update(split=split, tx_frequency_hz=tx_hz)
            return
        if item == "tone":
            t = await driver.get_tone()
            self._update(tone={"mode": t.mode, "hz": t.hz, "code": t.code})
            return
        if item == "data_mode":
            mark = self._writes.get("data_mode", 0)
            on = await driver.get_data_mode()
            if self._unchanged_since("data_mode", mark):
                self._update(data_mode=on)
            return
        assert isinstance(item, Level)
        key = f"level:{item.value}"
        mark = self._writes.get(key, 0)
        value = await driver.get_level(item)
        if not self._unchanged_since(key, mark):
            return
        if self.state.levels.get(item.value) != value:
            self._update(levels={**self.state.levels, item.value: value})
            if item is Level.RF_POWER:
                await self.tx.power_changed(value)

    async def _meter_loop(self, driver: RadioDriver) -> None:
        """S-meter on receive; Po, SWR, ALC while transmitting. Timeouts are not fatal here."""
        feats = driver.features
        rx = [Meter.S] if Feature.METER_S in feats else []
        tx = [m for m in (Meter.PO, Meter.SWR, Meter.ALC) if Feature(f"meter_{m.value}") in feats]
        while True:
            await asyncio.sleep(self._meter_interval)
            wanted = tx if self.tx.status.transmitting else rx
            readings: dict[str, dict[str, Any]] = {}
            for m in wanted:
                with contextlib.suppress(RadioTimeout, RadioRejected, RadioBadReply):
                    readings[m.value] = _reading_json(await driver.get_meter(m))
            if readings:
                self._update(meters=readings)

    async def _poll_once(self, driver: RadioDriver) -> None:
        f_mark, m_mark = self._writes.get("frequency", 0), self._writes.get("mode", 0)
        hz = await driver.get_frequency()
        mode = await driver.get_mode()
        if self._unchanged_since("frequency", f_mark) and hz != self.state.frequency_hz:
            self._update(frequency_hz=hz)
            await self.tx.frequency_changed(hz)
        elif self.tx.status.transmitting and Feature.TX_FREQUENCY in driver.features:
            # Split or the transmit band can change without the displayed frequency moving.
            await self.tx.recheck_frequency()
        if self._unchanged_since("mode", m_mark) and (mode.mode.value, mode.filter) != (
            self.state.mode,
            self.state.filter,
        ):
            self._update(mode=mode.mode.value, filter=mode.filter)
        if Feature.SPLIT in driver.features:  # every tick: a repeater shift shows at once
            await self._poll_slow(driver, "split")
        if Feature.TONE in driver.features:
            if self.state.mode == "FM":  # tones are an FM setting
                await self._poll_slow(driver, "tone")
            elif self.state.tone:
                self._update(tone={})

    async def _tx_frequency(self) -> int | None:
        """For the TX limit check: the radio's transmit frequency where it can report it."""
        driver = self._driver
        if driver is not None and self._connected and Feature.TX_FREQUENCY in driver.features:
            return await driver.get_tx_frequency()
        return self.state.frequency_hz

    async def _drop_driver(self) -> None:
        driver, self._driver = self._driver, None
        self._connected = False
        if driver is not None:
            with contextlib.suppress(Exception):
                await driver.close()

    # -- radio events ------------------------------------------------------
    def _on_radio_event(self, ev: StateEvent) -> None:
        if ev.kind == "frequency" and isinstance(ev.value, int):
            self._bump("frequency")
            self._update(frequency_hz=ev.value)
            if self.tx.status.transmitting:
                self._request_recheck(ev.value)
        elif ev.kind == "scope" and isinstance(ev.value, ScopeLine):
            for listener in list(self._scope_listeners):
                try:
                    listener(ev.value)
                except Exception:
                    log.exception("scope listener failed")
        elif ev.kind == "mode" and isinstance(ev.value, ModeSetting):
            self._bump("mode")
            self._update(mode=ev.value.mode.value, filter=ev.value.filter)

    def _request_recheck(self, hz: int) -> None:
        """Re-check TX limits after a front-panel retune; coalesce a fast VFO spin."""
        self._recheck_hz = hz
        if self._recheck_task is None or self._recheck_task.done():
            self._recheck_task = asyncio.ensure_future(self._recheck_loop())

    async def _recheck_loop(self) -> None:
        while self._recheck_hz is not None:
            hz, self._recheck_hz = self._recheck_hz, None
            try:
                await self.tx.frequency_changed(hz)
            except Exception:
                log.exception("TX limit recheck failed on %s", self.cfg.id)

    # -- state fan-out -----------------------------------------------------
    def add_listener(self, listener: StateListener) -> None:
        self._listeners.append(listener)

    def remove_listener(self, listener: StateListener) -> None:
        with contextlib.suppress(ValueError):
            self._listeners.remove(listener)

    def _update(self, **changes: Any) -> None:
        memory = changes.get("memory", self.state.memory)
        hz = changes.get("frequency_hz", self.state.frequency_hz)
        if memory and memory.get("frequency_hz") != hz:
            changes["memory"] = {}  # tuned away (or changed at the radio): no longer that channel
        if self._driver is not None and hz is not None:
            changes["memory_bank"] = self._driver.memory_bank_for(hz)
        new = replace(self.state, **changes)
        if new == self.state:
            return
        self.state = new
        for listener in list(self._listeners):
            try:
                listener(new)
            except Exception:
                log.exception("state listener failed")

    # -- scope ---------------------------------------------------------------
    def add_scope_listener(self, listener: ScopeListener) -> None:
        self._scope_listeners.append(listener)

    def remove_scope_listener(self, listener: ScopeListener) -> None:
        with contextlib.suppress(ValueError):
            self._scope_listeners.remove(listener)

    async def set_scope_demand(self, wanted: bool) -> None:
        """Hub calls this as viewers come and go: scope data only flows while someone watches.

        Scope data shares the CI-V link with control traffic, so it is off when no
        one is looking at it.
        """
        if wanted == self._scope_wanted:
            return
        self._scope_wanted = wanted
        driver = self._driver
        if driver is not None and self._connected:
            await self._apply_scope(driver)

    async def _apply_scope(self, driver: RadioDriver) -> None:
        if self._scope_wanted == self._scope_applied or Feature.SCOPE not in driver.features:
            return
        if self._scope_failed and self._loop_time() < self._scope_retry_at:
            return  # a radio that keeps refusing is not asked on every poll
        wanted = self._scope_wanted
        try:
            await driver.set_scope_output(wanted)
        except RadioError as exc:
            if not self._scope_failed:  # retried every poll; said once
                log.warning(
                    "scope %s failed on %s: %s", "on" if wanted else "off", self.cfg.id, exc
                )
            self._scope_failed = True
            self._scope_retry_at = self._loop_time() + SCOPE_RETRY_S
            return
        self._scope_applied, self._scope_failed = wanted, False

    # -- controls ----------------------------------------------------------
    def _require_control(self, op: Operator) -> RadioDriver:
        if op.role is Role.LISTENER:
            raise ControlDenied("listeners cannot change radio settings")
        tx = self.tx.status
        if tx.transmitting and tx.holder_session != op.session_id:
            raise ControlDenied(f"TX held by {tx.holder_callsign}")
        return self._live_driver()

    async def set_frequency(self, op: Operator, hz: int) -> None:
        driver = self._require_control(op)
        # Refused before sending (retuning a keyed radio out of band would transmit
        # there until the after-the-fact check stopped it), and held against a PTT
        # press overtaking this retune at higher bus priority.
        try:
            async with self.tx.retune_guard(op, hz):
                self._bump("frequency")
                await driver.set_frequency(hz)
        except TxDenied as exc:
            raise ControlDenied(str(exc)) from None
        self._bump("frequency")
        self._update(frequency_hz=hz)
        await self.tx.frequency_changed(hz)

    async def set_level(self, op: Operator, level: Level, value: int) -> None:
        driver = self._require_control(op)
        if not 0 <= value <= 255:
            raise ValueError("level must be 0..255")
        if level is Level.RF_POWER and not op.limits.allows_power(value):
            raise ControlDenied("RF power above your limit")
        self._bump(f"level:{level.value}")
        await driver.set_level(level, value)
        self._bump(f"level:{level.value}")
        self._update(levels={**self.state.levels, level.value: value})
        if level is Level.RF_POWER:
            await self.tx.power_changed(value)

    async def set_scope_setting(self, op: Operator, name: str, value: Any) -> None:
        driver = self._require_control(op)
        if name not in driver.scope_settings_supported():
            raise ControlDenied(f"{driver.model_name} has no scope setting {name!r}")
        key = f"scope:{name}"
        self._bump(key)
        await driver.set_scope_setting(name, value)
        self._bump(key)
        self._update(scope={**self.state.scope, name: value})

    def _require_band_change(self, op: Operator) -> RadioDriver:
        driver = self._require_control(op)
        if Feature.MAIN_SUB not in driver.features:
            raise ControlDenied(f"{driver.model_name} has no MAIN/SUB bands")
        if self.tx.status.transmitting:
            raise ControlDenied("not while transmitting")
        return driver

    async def _reread_band(self, driver: RadioDriver) -> None:
        """After a band change: what the controls now act on."""
        self._bump("band", "frequency", "mode")
        band = await driver.get_band()
        hz = await driver.get_frequency()
        mode = await driver.get_mode()
        self._bump("band", "frequency", "mode")
        self._update(
            band=band,
            frequency_hz=hz,
            mode=mode.mode.value,
            filter=mode.filter,
            memory={},
            vfo_mode=None,  # memory mode is per band
        )

    async def set_band(self, op: Operator, band: str) -> None:
        driver = self._require_band_change(op)
        await driver.set_band(band)
        await self._reread_band(driver)

    async def set_dualwatch(self, op: Operator, on: bool) -> None:
        driver = self._require_band_change(op)
        self._bump("dualwatch")
        await driver.set_dualwatch(on)
        self._bump("dualwatch")
        self._update(dualwatch=on)
        await self._reread_band(driver)  # turning SUB off can move the selection to MAIN

    async def swap_bands(self, op: Operator) -> None:
        driver = self._require_band_change(op)
        await driver.swap_bands()
        await self._reread_band(driver)

    async def set_data_mode(self, op: Operator, on: bool) -> None:
        driver = self._require_control(op)
        self._bump("data_mode")
        await driver.set_data_mode(on, self.state.filter if on else None)
        self._bump("data_mode")
        self._update(data_mode=on)

    async def set_mode(self, op: Operator, setting: ModeSetting) -> None:
        driver = self._require_control(op)
        self._bump("mode")
        await driver.set_mode(setting)
        self._bump("mode")
        # Filter omitted means "the mode's default" (p. 19-8); the next poll fills it in.
        self._update(mode=setting.mode.value, filter=setting.filter)

    # -- memory channels -----------------------------------------------------
    def _memory_driver(self) -> RadioDriver:
        driver = self._live_driver()
        if Feature.MEMORY not in driver.features:
            raise ControlDenied(f"{driver.model_name}: memory channels are not supported here")
        return driver

    def _check_bank(self, driver: RadioDriver, bank: str | None) -> None:
        banks = driver.memory_banks()
        if banks and bank not in banks:
            raise ValueError(f"memory bank must be one of {', '.join(banks)}")
        if not banks and bank is not None:
            raise ValueError(f"{driver.model_name} has one set of memory channels")

    async def memories(self, bank: str | None, reload: bool = False) -> list[MemoryChannel]:
        """Every channel of a bank, read from the radio once and then cached.

        Reads are allowed for every role. About 25 ms per channel (H9700-11)."""
        driver = self._memory_driver()
        self._check_bank(driver, bank)
        if not reload and bank in self._memories:
            return self._memories[bank]
        task = self._memory_reads.get(bank)
        if task is None or task.done():
            task = asyncio.ensure_future(self._read_bank(driver, bank))
            self._memory_reads[bank] = task
        return await asyncio.shield(task)

    async def _read_bank(self, driver: RadioDriver, bank: str | None) -> list[MemoryChannel]:
        channels = [
            await driver.read_memory(bank, n) for n in range(1, driver.memory_channels() + 1)
        ]
        if driver is self._driver:  # not a list from a link that has since been replaced
            self._memories[bank] = channels
        return channels

    def _require_memory_control(self, op: Operator) -> RadioDriver:
        driver = self._require_control(op)
        self._memory_driver()
        if self.tx.status.transmitting:
            raise ControlDenied("not while transmitting")
        return driver

    async def _reread_operating(
        self, driver: RadioDriver, memory: dict[str, Any], vfo_mode: str
    ) -> int:
        """After a VFO/memory change: what the radio is now on."""
        self._bump("frequency", "mode")
        hz = await driver.get_frequency()
        mode = await driver.get_mode()
        self._bump("frequency", "mode")
        if memory:
            memory = {**memory, "frequency_hz": hz}
        self._update(
            frequency_hz=hz,
            mode=mode.mode.value,
            filter=mode.filter,
            memory=memory,
            vfo_mode=vfo_mode,
        )
        return hz

    async def select_vfo(self, op: Operator) -> None:
        driver = self._require_memory_control(op)
        try:
            # The key lock, so a PTT press cannot key while the frequency jumps.
            async with self.tx.retune_guard(op, self.state.frequency_hz or 0):
                await driver.select_vfo()
                hz = await self._reread_operating(driver, {}, "vfo")
        except TxDenied as exc:
            raise ControlDenied(str(exc)) from None
        await self.tx.frequency_changed(hz)

    async def select_memory(self, op: Operator, bank: str | None, number: int) -> None:
        driver = self._require_memory_control(op)
        self._check_bank(driver, bank)
        here = driver.memory_bank_for(self.state.frequency_hz or 0)
        if bank != here:
            raise ControlDenied(f"tune to the {bank} MHz band first: memories are per band")
        cached = self._memories.get(bank)
        channel = (
            cached[number - 1]
            if cached and 1 <= number <= len(cached)
            else await driver.read_memory(bank, number)
        )
        if channel.empty:
            raise ControlDenied(f"memory {number} is empty")
        target = channel.tx_frequency_hz or channel.frequency_hz or 0
        try:
            async with self.tx.retune_guard(op, target):
                await driver.select_memory(number)
                memory = {"number": number, "bank": bank, "name": channel.name}
                hz = await self._reread_operating(driver, memory, "memory")
        except TxDenied as exc:
            raise ControlDenied(str(exc)) from None
        self._last_channel[bank] = number
        await self.tx.frequency_changed(hz)

    async def select_memory_mode(self, op: Operator) -> None:
        """The radio's MEMO: the channel last picked here, else the radio's own channel."""
        driver = self._require_memory_control(op)
        bank = driver.memory_bank_for(self.state.frequency_hz or 0)
        last = self._last_channel.get(bank)
        if last is not None:
            await self.select_memory(op, bank, last)
            return
        try:
            async with self.tx.retune_guard(op, self.state.frequency_hz or 0):
                await driver.select_memory_mode()
                try:
                    hz = await self._reread_operating(driver, {}, "memory")
                except RadioBlank:
                    await driver.select_vfo()  # nothing to listen to: back where it was
                    await self._reread_operating(driver, {}, "vfo")
                    raise ControlDenied(
                        "the radio's memory channel is empty: pick one from the list"
                    ) from None
        except TxDenied as exc:
            raise ControlDenied(str(exc)) from None
        # Which channel that is: the radio cannot say. Name it if one listed channel matches.
        matches = [
            c
            for c in self._memories.get(bank) or []
            if not c.empty and c.frequency_hz == hz and c.mode == self.state.mode
        ]
        if len(matches) == 1:
            c = matches[0]
            self._update(
                memory={"number": c.number, "bank": bank, "name": c.name, "frequency_hz": hz}
            )
        await self.tx.frequency_changed(hz)

    async def save_memory(self, op: Operator, number: int, name: str | None) -> MemoryChannel:
        """The VFO (switching to VFO mode first) into a channel, named if a name is given."""
        driver = self._require_memory_control(op)
        try:
            async with self.tx.retune_guard(op, self.state.frequency_hz or 0):
                saved = await driver.save_vfo_to_memory(number, name)
                hz = await self._reread_operating(driver, {}, "vfo")
        except TxDenied as exc:
            raise ControlDenied(str(exc)) from None
        cached = self._memories.get(saved.bank)
        if cached and 1 <= number <= len(cached):
            cached[number - 1] = saved
        await self.tx.frequency_changed(hz)
        return saved

    async def create_memory(
        self, op: Operator, bank: str | None, number: int, channel: NewChannel
    ) -> MemoryChannel:
        """A new channel (repeater, split or simplex) written into an empty one.

        Only into an empty channel: the driver reads it first and refuses
        otherwise, so nothing stored is replaced. Nothing is retuned and
        nothing transmits; the TX limits apply when the channel is used."""
        driver = self._require_memory_control(op)
        self._check_bank(driver, bank)
        try:
            saved = await driver.create_memory(bank, number, channel)
        except MemoryInUse as exc:
            raise ControlDenied(str(exc)) from None
        cached = self._memories.get(saved.bank)
        if cached and 1 <= number <= len(cached):
            cached[number - 1] = saved
        log.info(
            "%s created memory %s%d (%s) on %s",
            op.callsign or op.username,
            f"{bank} " if bank else "",
            number,
            channel.shift,
            self.cfg.id,
        )
        return saved


def _reading_json(r: MeterReading) -> dict[str, Any]:
    return {"raw": r.raw, "value": r.value, "unit": r.unit, "db_over_s9": r.db_over_s9}
