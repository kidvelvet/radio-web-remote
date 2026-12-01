"""Resolve a radio's serial port from config, preferring identifiers that survive re-cabling.

Order: usb_serial, then usb_location, then a literal port name. COM numbers
and /dev/tty* names change when the cable moves, so they are the last resort
(requirement in the brief, "Facts already verified").

Observed on macOS, 2026-11-13: an IC-7300 shows USB VID:PID 10C4:EA60
(Silicon Labs CP2102) with a serial number string "IC-7300 <serial>"
(docs/hardware-test.md).

An IC-705 is one USB device with two serial ports (VID:PID 0C26:0036, both
with serial number "IC-705 <serial>" and the same location; H705-1). Only
"Serial Port A" carries CI-V; port B may stream GPS sentences (IC-705 CI-V
guide p. 2). So a serial number or location can match two ports, and the
CI-V one has to be chosen, see _pick.
"""

from __future__ import annotations

import logging
import re
import sys
from dataclasses import dataclass

from serial.tools import list_ports

from radio_web_remote.config import SerialMatch


@dataclass(frozen=True, slots=True)
class PortInfo:
    device: str
    description: str
    serial_number: str | None
    location: str | None
    vid: int | None
    pid: int | None


class PortNotFound(LookupError):
    pass


# Recognising radios on the USB bus. Observed on hardware, 2026-11-13
# (docs/hardware-test.md): IC-7300 serial "IC-7300 <serial>" on a CP2102;
# IC-9700 "IC-9700 <serial> A"/"... B" on two CP2102N; IC-705 VID:PID 0C26:0036,
# two ports with the same serial "IC-705 <serial>".
_MODEL_IN_SERIAL = re.compile(r"\b(IC-\d{3,4})\b", re.IGNORECASE)
DRIVER_FOR = {"IC-7300": "icom.ic7300", "IC-705": "icom.ic705", "IC-9700": "icom.ic9700"}
_USB_IDS = {(0x0C26, 0x0036): "IC-705"}


def model_of(port: PortInfo) -> str | None:
    """Radio model a serial port belongs to, from its USB serial string or IDs."""
    m = _MODEL_IN_SERIAL.search(port.serial_number or "") or _MODEL_IN_SERIAL.search(
        port.description
    )
    if m:
        return m.group(1).upper()
    if port.vid is not None and port.pid is not None:
        return _USB_IDS.get((port.vid, port.pid))
    return None


def radio_key(p: PortInfo) -> str:
    """One radio's identity across its ports (the IC-9700's serials end in " A"/" B")."""
    serial = p.serial_number or p.location or p.device
    if model_of(p) == "IC-9700":
        return serial.removesuffix(" A").removesuffix(" B")
    return serial


def model_for_driver(driver: str) -> str | None:
    """'icom.ic9700' -> 'IC-9700', the name model_of() gives that radio's ports."""
    for model, name in DRIVER_FOR.items():
        if name == driver:
            return model
    return None


log = logging.getLogger(__name__)
_CIV_PORT = re.compile(r"\(CI-V\)|Serial Port A\b", re.IGNORECASE)


def _pick(hits: list[PortInfo], match: SerialMatch, what: str) -> str:
    """One radio, several serial ports: choose the CI-V port."""
    if len(hits) == 1:
        return hits[0].device
    if match.port and any(p.device == match.port for p in hits):
        return match.port  # explicit choice among the radio's ports
    named = [p for p in hits if _CIV_PORT.search(p.description)]
    if len(named) == 1:
        return named[0].device
    # macOS names both IC-705 ports "IC-705"; port A sorted first there
    # (cu.usbmodem...01 vs ...03, H705-1). TODO(verify) on Linux and Windows.
    chosen = sorted(p.device for p in hits)[0]
    log.info(  # expected for an IC-705 on macOS; not worth a warning on every start
        "%s matches %d serial ports (%s); using %s. Set match.port to choose another.",
        what,
        len(hits),
        ", ".join(sorted(p.device for p in hits)),
        chosen,
    )
    return chosen


def list_serial_ports() -> list[PortInfo]:
    ports = [
        PortInfo(
            device=p.device,
            description=p.description or "",
            serial_number=p.serial_number,
            location=p.location,
            vid=p.vid,
            pid=p.pid,
        )
        for p in list_ports.comports()
    ]
    if sys.platform == "darwin":
        # macOS lists both /dev/tty.* and /dev/cu.*; the cu device does not
        # wait for carrier detect, so it is the one to open.
        ports = [p for p in ports if not p.device.startswith("/dev/tty.")] or ports
    return ports


def resolve_port(
    match: SerialMatch, ports: list[PortInfo] | None = None, model: str | None = None
) -> str:
    """The radio's CI-V port. With nothing in `match`, the one connected radio of
    `model` (e.g. "IC-7300")."""
    ports = list_serial_ports() if ports is None else ports
    if match.usb_serial:
        hits = [p for p in ports if p.serial_number == match.usb_serial]
        if hits:
            return _pick(hits, match, f"USB serial number {match.usb_serial!r}")
        raise PortNotFound(f"no serial port with USB serial number {match.usb_serial!r}")
    if match.usb_location:
        hits = [p for p in ports if p.location == match.usb_location]
        if model and hits and all(_not_this_civ_port(p, model) for p in hits):
            hits = []  # another radio, or the radio's other port: the location is stale
        if hits:
            return _pick(hits, match, f"USB location {match.usb_location!r}")
        if not model:
            raise PortNotFound(f"no serial port at USB location {match.usb_location!r}")
        # USB locations are not stable: macOS renumbered a bus after a reboot
        # (34-3.2 became 33-3.2, 2026-12-01). Find the radio by its model instead.
        try:
            device = _by_model(ports, match, model)
        except PortNotFound as exc:
            raise PortNotFound(
                f"no {model} at USB location {match.usb_location!r}, and {exc}"
            ) from None
        now = next((p.location for p in ports if p.device == device), None)
        log.warning(
            "%s is not at USB location %r any more; found it at %r (%s). "
            "Update match.usb_location in the config, or remove it.",
            model,
            match.usb_location,
            now,
            device,
        )
        return device
    if match.port:
        return match.port
    if model:
        return _by_model(ports, match, model)
    raise PortNotFound("radio has no usb_serial, usb_location or port configured")


def _not_this_civ_port(p: PortInfo, model: str) -> bool:
    """A port that is surely not `model`'s CI-V port (an unnamed adapter may be)."""
    found = model_of(p)
    if found is None:
        return False
    if found != model:
        return True
    return model == "IC-9700" and (p.serial_number or "").endswith(" B")


def _by_model(ports: list[PortInfo], match: SerialMatch, model: str) -> str:
    """The CI-V port of the one connected radio of `model`."""
    hits = [p for p in ports if model_of(p) == model]
    radios = {radio_key(p) for p in hits}
    if len(radios) == 1:  # one radio (an IC-705 or IC-9700 has two ports)
        if model == "IC-9700":
            hits = [p for p in hits if (p.serial_number or "").endswith(" A")] or hits
        return _pick(hits, match, model)
    if hits:
        raise PortNotFound(
            f"{len(radios)} {model} radios connected; set match.usb_serial "
            "(radio-web-remote doctor lists them)"
        )
    raise PortNotFound(f"no {model} found on USB; check the cable and that it is on")
