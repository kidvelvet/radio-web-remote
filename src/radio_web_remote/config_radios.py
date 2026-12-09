"""Find connected radios the config does not have yet, and add them to config.yaml.

`init` writes a starter config.yaml when there is none, with the radios it
finds, and on a later run adds radios connected since. `doctor` names the
file and suggests the same entries. A user who could not find the file (it
lives in a hidden folder on macOS) only has to run `init` again.

Entries match by USB serial number, which does not change when the cable
moves or the OS renumbers the USB bus (see devices/serial_ports.py).
"""

from __future__ import annotations

import contextlib
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path

import yaml

from radio_web_remote.config import Config, ConfigError, load_config
from radio_web_remote.devices.serial_ports import (
    DRIVER_FOR,
    PortInfo,
    PortNotFound,
    model_for_driver,
    model_of,
    radio_key,
    resolve_port,
)


@dataclass(frozen=True, slots=True)
class FoundRadio:
    model: str  # "IC-7300"
    driver: str  # "icom.ic7300"
    usb_serial: str
    device: str  # its CI-V port, for messages


def unconfigured_radios(cfg: Config, ports: list[PortInfo]) -> list[FoundRadio]:
    """Connected radios that no radio entry matches, one each, on its CI-V port."""
    by_device = {p.device: p for p in ports}
    configured: set[str] = set()
    for rc in cfg.radios:
        with contextlib.suppress(PortNotFound):
            device = resolve_port(rc.match, ports, model_for_driver(rc.driver))
            if device in by_device:
                configured.add(radio_key(by_device[device]))
    found: list[FoundRadio] = []
    seen: set[str] = set()
    for p in sorted(ports, key=lambda p: p.device):
        model = model_of(p)
        if not model or not p.serial_number or model not in DRIVER_FOR:
            continue
        key = radio_key(p)
        if key in configured or key in seen:
            continue  # configured already, or the radio's second port
        if model == "IC-9700" and not p.serial_number.endswith(" A"):
            continue  # IC-9700: port A carries CI-V (Basic Manual 8-16); wait for it
        seen.add(key)
        found.append(FoundRadio(model, DRIVER_FOR[model], p.serial_number, p.device))
    return found


def radio_ids(radios: list[FoundRadio], taken: set[str]) -> list[str]:
    """ic7300, ic9700; a second radio of a model gets ic7300-2."""
    ids: list[str] = []
    used = set(taken)
    for r in radios:
        base = r.model.lower().replace("-", "")
        rid, n = base, 1
        while rid in used:
            n += 1
            rid = f"{base}-{n}"
        used.add(rid)
        ids.append(rid)
    return ids


def entries_yaml(radios: list[FoundRadio], ids: list[str], indent: str = "  ") -> str:
    """The radios as items of the `radios:` list."""
    lines: list[str] = []
    for r, rid in zip(radios, ids, strict=True):
        lines += [
            f"{indent}- id: {rid}",
            f"{indent}  driver: {r.driver}",
            f"{indent}  match:",
            f"{indent}    usb_serial: {_quote(r.usb_serial)}",
        ]
    return "\n".join(lines) + "\n"


def _quote(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


STARTER_HEADER = """\
# radio-web-remote settings. Written by `radio-web-remote init`; edit freely.
# After a change, run `radio-web-remote config check`, then restart the server.
#
# Radios: connect each radio by USB and switch it on, then run
# `radio-web-remote init` again to add it here. `radio-web-remote doctor`
# checks each one. Other settings (server port, audio devices, PTT limits)
# keep their defaults until you set them; see the README.
"""


def starter_config(radios: list[FoundRadio]) -> str:
    text = STARTER_HEADER
    if radios:
        ids = radio_ids(radios, set())
        text += "\nradios:\n" + entries_yaml(radios, ids)
    return text


class CannotEdit(Exception):
    """The file's layout is not one we can add to safely; the user adds by hand."""


_RADIOS_LINE = re.compile(r"^radios:[ \t]*(\[\])?[ \t]*(#.*)?$")
_ITEM = re.compile(r"^([ \t]*)- ")


def add_to_config_text(text: str, radios: list[FoundRadio], taken: set[str]) -> str:
    """`text` with `radios` added to its radios list. Raises CannotEdit."""
    ids = radio_ids(radios, taken)
    try:
        raw = yaml.safe_load(text) if text.strip() else {}
    except yaml.YAMLError as exc:
        raise CannotEdit(f"not valid YAML: {exc}") from None
    raw = raw or {}
    if not isinstance(raw, dict):
        raise CannotEdit("the file is not a YAML mapping")
    lines = text.splitlines(keepends=True)
    if "radios" not in raw:
        sep = "" if not text or text.endswith("\n") else "\n"
        return text + sep + "\nradios:\n" + entries_yaml(radios, ids)
    at = [i for i, line in enumerate(lines) if _RADIOS_LINE.match(line.rstrip("\r\n"))]
    if len(at) != 1:
        raise CannotEdit("cannot find a single `radios:` line to add to")
    i = at[0]
    indent = "  "
    for line in lines[i + 1 :]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m = _ITEM.match(line)
        if m:
            indent = m.group(1)  # match the existing items, "- " or "  - "
        break
    head = lines[i].rstrip("\r\n")
    lines[i] = re.sub(r"\[\]", "", head, count=1).rstrip() + "\n"
    last = i  # the list's last line: new radios go after the ones there (the first is the default)
    for j in range(i + 1, len(lines)):
        line = lines[j]
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if line[0] in " \t" or line.startswith("-"):
            last = j
            continue
        break
    if not lines[last].endswith("\n"):
        lines[last] += "\n"
    lines.insert(last + 1, entries_yaml(radios, ids, indent))
    return "".join(lines)


def add_radios_to_file(path: Path, radios: list[FoundRadio], cfg: Config) -> list[str]:
    """Add `radios` to the config file (written if missing); returns their ids.

    The result must load as a config with the new radios, or the file is left
    as it was and CannotEdit is raised. The old file is kept as config.yaml.bak.
    """
    old = path.read_text(encoding="utf-8") if path.exists() else None
    taken = {rc.id for rc in cfg.radios}
    new = starter_config(radios) if old is None else add_to_config_text(old, radios, taken)
    ids = radio_ids(radios, set() if old is None else taken)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".config-", suffix=".yaml", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(new)
        try:
            check = load_config(tmp)
        except (ConfigError, ValueError) as exc:
            raise CannotEdit(f"the result would not load: {exc}") from None
        if not set(ids) <= {rc.id for rc in check.radios}:
            raise CannotEdit("the result does not have the new radios")
        if old is not None:
            (path.parent / (path.name + ".bak")).write_text(old, encoding="utf-8")
        os.replace(tmp, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
    return ids


__all__ = [
    "CannotEdit",
    "FoundRadio",
    "add_radios_to_file",
    "add_to_config_text",
    "entries_yaml",
    "radio_ids",
    "starter_config",
    "unconfigured_radios",
]
