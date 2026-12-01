"""Vendor-neutral radio model. Nothing in this module knows about CI-V.

The web layer, TX controller and UI talk only to RadioDriver and these
types. A Yaesu or Kenwood driver implements the same interface.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Any


class Mode(Enum):
    LSB = "LSB"
    USB = "USB"
    AM = "AM"
    CW = "CW"
    CW_R = "CW-R"
    RTTY = "RTTY"
    RTTY_R = "RTTY-R"
    FM = "FM"
    WFM = "WFM"
    DV = "DV"  # D-STAR digital voice
    DD = "DD"  # D-STAR digital data


class Feature(Enum):
    """Things a UI can offer. A driver lists only what its documents support."""

    FREQUENCY = "frequency"
    MODE = "mode"
    FILTER = "filter"
    PTT = "ptt"
    TRANSCEIVE = "transceive"  # radio pushes front-panel changes unprompted
    DATA_MODE = "data_mode"
    LEVEL_AF = "level_af"
    LEVEL_RF_GAIN = "level_rf_gain"
    LEVEL_SQUELCH = "level_squelch"
    LEVEL_RF_POWER = "level_rf_power"
    METER_S = "meter_s"
    METER_PO = "meter_po"
    METER_SWR = "meter_swr"
    METER_ALC = "meter_alc"
    SCOPE = "scope"
    TX_FREQUENCY = "tx_frequency"  # can read the frequency it will transmit on
    MAIN_SUB = "main_sub"  # two receive bands; controls act on the selected one
    SATELLITE = "satellite"  # can report satellite mode (TX on SUB)
    SPLIT = "split"  # can report split / duplex (repeater shift)
    MEMORY = "memory"  # VFO/memory select, memory list with names, save the VFO to memory
    TONE = "tone"  # can report the FM tone setting (TONE / TSQL / DTCS and its frequency)


class Level(Enum):
    """Knob-style controls, as 0..255 of the radio's own range."""

    AF = "af"
    RF_GAIN = "rf_gain"
    SQUELCH = "squelch"
    RF_POWER = "rf_power"  # position of the RF power control, not watts


class Meter(Enum):
    S = "s"
    PO = "po"
    SWR = "swr"
    ALC = "alc"


@dataclass(frozen=True, slots=True)
class MeterReading:
    meter: Meter
    raw: int  # 0..255 as the radio reports it
    value: float | None  # in `unit`, from the documented calibration points
    unit: str  # "S" (S units; above S9 see db_over_s9), "%", "SWR"
    db_over_s9: float | None = None


@dataclass(frozen=True, slots=True)
class ModeSetting:
    mode: Mode
    filter: int | None = None  # 1, 2, 3 for FIL1..FIL3; None = radio default


@dataclass(frozen=True, slots=True)
class StateEvent:
    """A change reported by the radio itself (front panel, transceive, scope)."""

    kind: str  # "frequency" | "mode" | "ptt" | "scope"
    value: object


@dataclass(frozen=True, slots=True)
class ScopeLine:
    """One complete sweep of the radio's spectrum scope, vendor-neutral.

    points[i] is the level at low_hz + i * (high_hz - low_hz) / (len(points) - 1),
    from 0 up to max_value (the radio's own scale, e.g. 0..160 on the IC-7300).
    """

    low_hz: int
    high_hz: int
    points: bytes
    max_value: int
    fixed_mode: bool = False  # False: centered on the operating frequency
    out_of_range: bool = False


@dataclass(frozen=True, slots=True)
class MemoryChannel:
    """One memory channel as the radio holds it."""

    number: int
    bank: str | None  # radios with one set of channels per band (IC-9700): "144", ...
    empty: bool
    frequency_hz: int | None = None
    mode: str | None = None  # Mode value; None if the code is not in the model's table
    filter: int | None = None
    data_mode: bool | None = None
    name: str = ""
    tone: str | None = None  # "off", "tone", "tsql", "dtcs"
    tone_hz: float | None = None  # the frequency the tone setting uses (TONE or TSQL)
    dtcs_code: str | None = None  # with tone "dtcs"
    duplex: str | None = None  # "off", "dup-", "dup+", "rps"
    split: bool | None = None
    tx_frequency_hz: int | None = None  # split or duplex: where it transmits


StateListener = Callable[[StateEvent], None]


class RadioError(Exception):
    pass


class RadioTimeout(RadioError):
    pass


class RadioRejected(RadioError):
    """The radio answered NG (or the vendor equivalent)."""


class RadioBadReply(RadioError):
    """The radio answered, but not in the form the documents describe."""


class RadioBlank(RadioBadReply):
    """The radio shows no frequency: memory mode on an empty channel."""


class MemoryInUse(RadioError):
    """A new channel was asked for on a channel that holds one already."""


SHIFTS = ("simplex", "dup-", "dup+", "split")


@dataclass(frozen=True)
class NewChannel:
    """A memory channel to create, in radio-neutral terms.

    shift: "simplex"; "dup-" / "dup+" with offset_hz (a repeater); or
    "split" with tx_frequency_hz. A driver stores it the way its radio can
    (the IC-7300 stores a repeater as split, the IC-9700 a split as duplex)."""

    frequency_hz: int
    mode: Mode
    filter: int = 1
    shift: str = "simplex"
    offset_hz: int = 0
    tx_frequency_hz: int | None = None
    tone: str = "off"  # "off", "tone", "tsql", "dtcs"
    tone_hz: float | None = None
    dtcs_code: str | None = None
    dtcs_polarity: str = "NN"
    name: str = ""


@dataclass(frozen=True, slots=True)
class ToneSetting:
    mode: str  # "off", "tone", "tsql", "dtcs"
    hz: float | None = None  # TONE: the repeater tone; TSQL: the tone squelch frequency
    code: str | None = None  # DTCS code, e.g. "023"


class Unsupported(RadioError):
    """The driver's capability table does not document this feature."""


class RadioDriver(ABC):
    def __init__(self) -> None:
        self._listeners: list[StateListener] = []
        # Set by connect() for a problem it noticed but did not fail on (TX off
        # not confirmed). The caller logs it: once per outage, not every retry.
        self.connect_problem: str | None = None

    @property
    @abstractmethod
    def model_name(self) -> str: ...

    @property
    @abstractmethod
    def features(self) -> frozenset[Feature]: ...

    @property
    @abstractmethod
    def modes(self) -> tuple[Mode, ...]: ...

    @abstractmethod
    async def connect(self) -> None:
        """Open the link. Implementations must unkey before anything else."""

    @abstractmethod
    async def close(self) -> None: ...

    @abstractmethod
    async def get_frequency(self) -> int: ...

    @abstractmethod
    async def set_frequency(self, hz: int) -> None: ...

    @abstractmethod
    async def get_mode(self) -> ModeSetting: ...

    @abstractmethod
    async def set_mode(self, setting: ModeSetting) -> None: ...

    @abstractmethod
    async def get_ptt(self) -> bool: ...

    @abstractmethod
    async def key(self) -> bool:
        """Request transmit. Returns False if an unkey overtook the request."""

    @abstractmethod
    async def unkey(self, verify: bool = True) -> bool:
        """Stop transmitting, ahead of all queued traffic; with verify, confirm RX or raise.

        Returns False only if a newer key took over before RX was confirmed (a
        newer unkey wants the same thing, so it keeps confirming)."""

    # Optional controls: drivers override what their documents support.
    async def get_level(self, level: Level) -> int:
        raise Unsupported(f"{self.model_name} has no documented {level.value} level")

    async def set_level(self, level: Level, value: int) -> None:
        raise Unsupported(f"{self.model_name} has no documented {level.value} level")

    async def get_meter(self, meter: Meter) -> MeterReading:
        raise Unsupported(f"{self.model_name} has no documented {meter.value} meter")

    async def get_data_mode(self) -> bool:
        raise Unsupported(f"{self.model_name} has no documented DATA mode")

    async def get_tx_frequency(self) -> int:
        """The frequency the radio would transmit on (split, sub band, satellite uplink)."""
        raise Unsupported(f"{self.model_name} has no documented TX frequency read")

    def scope_modes(self) -> tuple[str, ...]:
        return ()

    async def get_band(self) -> str:
        """Selected band, "main" or "sub" (dual-band radios)."""
        raise Unsupported(f"{self.model_name} has no MAIN/SUB bands")

    async def set_band(self, band: str) -> None:
        raise Unsupported(f"{self.model_name} has no MAIN/SUB bands")

    async def swap_bands(self) -> None:
        raise Unsupported(f"{self.model_name} has no MAIN/SUB bands")

    async def get_dualwatch(self) -> bool:
        """SUB receiver on (IC-9700 "Dualwatch"); SUB cannot be selected while it is off."""
        raise Unsupported(f"{self.model_name} has no MAIN/SUB bands")

    async def set_dualwatch(self, on: bool) -> None:
        raise Unsupported(f"{self.model_name} has no MAIN/SUB bands")

    async def get_satellite(self) -> bool:
        raise Unsupported(f"{self.model_name} has no documented satellite mode")

    def scope_edges(self) -> int:
        return 0

    async def get_split(self) -> str:
        """ "off", "split", "dup-", "dup+" or "rps" (DD repeater simplex)."""
        raise Unsupported(f"{self.model_name} has no documented split read")

    # Memory channels. Radios here cannot report whether they are in VFO or
    # memory mode, or which channel is selected: callers track what they set.
    def memory_banks(self) -> tuple[str, ...]:
        """Separate sets of channels ("144", "430", ...); () if the radio has one set."""
        return ()

    def memory_bank_for(self, hz: int) -> str | None:
        """The bank a VFO frequency's memories are in; None for a radio with one set."""
        return None

    def memory_channels(self) -> int:
        return 0

    def memory_name_length(self) -> int:
        return 0

    def memory_options(self) -> dict[str, Any]:
        """What a new channel may hold, for the page's wizard; {} if none can be made."""
        return {}

    async def create_memory(
        self, bank: str | None, number: int, channel: NewChannel
    ) -> MemoryChannel:
        """Write a new channel into an empty one; MemoryInUse if it is not empty.

        Returns the channel as the radio now holds it. The VFO is not touched."""
        raise Unsupported(f"{self.model_name} has no documented memory write")

    async def read_memory(self, bank: str | None, number: int) -> MemoryChannel:
        raise Unsupported(f"{self.model_name} has no documented memory read")

    async def select_vfo(self) -> None:
        raise Unsupported(f"{self.model_name} has no documented VFO select")

    async def select_memory(self, number: int) -> None:
        """Memory mode on this channel (of the bank the radio is on)."""
        raise Unsupported(f"{self.model_name} has no documented memory select")

    async def select_memory_mode(self) -> None:
        """Memory mode on the radio's own current channel."""
        raise Unsupported(f"{self.model_name} has no documented memory select")

    async def get_tone(self) -> ToneSetting:
        raise Unsupported(f"{self.model_name} has no documented tone read")

    async def save_vfo_to_memory(self, number: int, name: str | None) -> MemoryChannel:
        """Switch to VFO mode, write the VFO into the channel, then name it if asked.

        Returns the channel as the radio now holds it."""
        raise Unsupported(f"{self.model_name} has no documented memory write")

    def coverage_hz(self) -> tuple[tuple[int, int], ...]:
        """Documented receive coverage (one version), for UI shortcuts only; () if unknown."""
        return ()

    async def set_scope_output(self, on: bool) -> None:
        """Turn the scope and its data output on or off; lines arrive as StateEvent("scope")."""
        raise Unsupported(f"{self.model_name} has no documented scope output")

    def scope_settings_supported(self) -> list[str]:
        return []

    async def get_scope_setting(self, name: str) -> object:
        raise Unsupported(f"{self.model_name} has no documented scope setting {name}")

    async def set_scope_setting(self, name: str, value: object) -> None:
        raise Unsupported(f"{self.model_name} has no documented scope setting {name}")

    async def set_data_mode(self, on: bool, filter: int | None = None) -> None:
        raise Unsupported(f"{self.model_name} has no documented DATA mode")

    def add_listener(self, listener: StateListener) -> None:
        self._listeners.append(listener)

    def remove_listener(self, listener: StateListener) -> None:
        self._listeners.remove(listener)

    def _emit(self, event: StateEvent) -> None:
        for listener in list(self._listeners):
            listener(event)
