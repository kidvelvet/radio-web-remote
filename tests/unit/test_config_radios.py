"""init writes config.yaml with the radios it finds, and adds radios connected later."""

import io
import ipaddress

import pytest

from radio_web_remote import cli
from radio_web_remote.config import Config, load_config
from radio_web_remote.config_radios import (
    CannotEdit,
    FoundRadio,
    add_to_config_text,
    radio_ids,
    starter_config,
    unconfigured_radios,
)
from radio_web_remote.devices.serial_ports import PortInfo

# Port shapes as observed on hardware (docs/hardware-test.md), serials made up.
SEVEN = PortInfo("/dev/cu.usbserial-1", "CP2102", "IC-7300 11111111", "0-1.1", 0x10C4, 0xEA60)
NINE_A = PortInfo("/dev/cu.usbserial-2", "CP2102N", "IC-9700 33333333 A", "0-2.2", 0x10C4, 0xEA60)
NINE_B = PortInfo("/dev/cu.usbserial-3", "CP2102N", "IC-9700 33333333 B", "0-2.3", 0x10C4, 0xEA60)
OTHER = PortInfo("/dev/cu.Bluetooth-Incoming-Port", "n/a", None, None, None, None)
PORTS = [NINE_B, SEVEN, OTHER, NINE_A]
R7300 = FoundRadio("IC-7300", "icom.ic7300", "IC-7300 11111111", SEVEN.device)
R9700 = FoundRadio("IC-9700", "icom.ic9700", "IC-9700 33333333 A", NINE_A.device)


def _load(tmp_path, text):
    f = tmp_path / "check.yaml"
    f.write_text(text)
    return load_config(f)


def test_finds_each_unconfigured_radio_once_on_its_ci_v_port():
    assert unconfigured_radios(Config(), PORTS) == [R7300, R9700]
    cfg = Config.model_validate(
        {"radios": [{"id": "x", "driver": "icom.ic9700", "match": {"usb_location": "0-2.2"}}]}
    )
    assert unconfigured_radios(cfg, PORTS) == [R7300]


def test_ids_do_not_clash():
    second = FoundRadio("IC-7300", "icom.ic7300", "IC-7300 2", "/dev/x")
    assert radio_ids([R7300, second, R9700], {"ic9700"}) == ["ic7300", "ic7300-2", "ic9700-2"]


def test_starter_config_loads_with_the_radios(tmp_path):
    cfg = _load(tmp_path, starter_config([R7300, R9700]))
    assert [(r.id, r.driver, r.match.usb_serial) for r in cfg.radios] == [
        ("ic7300", "icom.ic7300", "IC-7300 11111111"),
        ("ic9700", "icom.ic9700", "IC-9700 33333333 A"),
    ]
    empty = starter_config([])
    assert "radios:" not in empty and _load(tmp_path, empty).radios == []


@pytest.mark.parametrize(
    "text",
    [
        "server:\n  https_port: 8475\n",
        "server:\n  https_port: 8475",  # no newline at the end
        "radios: []\nserver:\n  https_port: 8475\n",
        "radios:\nserver:\n  https_port: 8475\n",
        "radios:   # mine\n  - id: old\n    driver: icom.ic705\n\n# end\n"
        "server:\n  https_port: 8475\n",
        "radios:\n- id: old\n  driver: icom.ic705\nserver:\n  https_port: 8475\n",
    ],
)
def test_adds_to_existing_files_keeping_the_rest(tmp_path, text):
    taken = {"old"} if "id: old" in text else set()  # a bare `radios:` does not load yet
    new = add_to_config_text(text, [R9700], taken)
    cfg = _load(tmp_path, new)
    assert cfg.server.https_port == 8475
    assert cfg.radios[-1].id == "ic9700" and cfg.radios[-1].match.usb_serial == R9700.usb_serial
    if "old" in taken:
        assert cfg.radios[0].id == "old"  # the first radio stays first
    assert "# mine" in new or "# mine" not in text


def test_layouts_it_cannot_edit_safely():
    with pytest.raises(CannotEdit):
        add_to_config_text("radios: [{id: a, driver: icom.ic705}]\n", [R7300], {"a"})
    with pytest.raises(CannotEdit):
        add_to_config_text("- just\n- a list\n", [R7300], set())


def _init(tmp_path, monkeypatch, ports, *extra):
    monkeypatch.setattr("sys.stdin", io.StringIO("a-good-password-123\n"))
    monkeypatch.setattr("radio_web_remote.devices.serial_ports.list_serial_ports", lambda: ports)
    monkeypatch.chdir(tmp_path)  # no ./config.yaml from the checkout
    monkeypatch.setattr(  # the certificate's addresses: no lookups (slow on CI macOS)
        "radio_web_remote.security.tls.local_addresses",
        lambda: {ipaddress.ip_address("127.0.0.1")},
    )
    monkeypatch.delenv("RADIO_WEB_REMOTE_CONFIG", raising=False)
    argv = ["init", "--data-dir", str(tmp_path / "data"), "--username", "admin"]
    return cli.main([*argv, "--password-stdin", *extra])


def test_init_writes_config_with_the_radios_found(tmp_path, monkeypatch, capsys):
    assert _init(tmp_path, monkeypatch, PORTS) == 0
    out = capsys.readouterr().out
    path = tmp_path / "data" / "config.yaml"
    assert f"Config: wrote {path}" in out and "added IC-9700 as 'ic9700'" in out
    assert [r.id for r in load_config(path).radios] == ["ic7300", "ic9700"]


def test_init_again_adds_a_radio_connected_later(tmp_path, monkeypatch, capsys):
    assert _init(tmp_path, monkeypatch, []) == 0
    path = tmp_path / "data" / "config.yaml"
    out = capsys.readouterr().out
    assert f"Config: wrote {path}" in out and "No radio found on USB" in out
    assert load_config(path).radios == []
    assert _init(tmp_path, monkeypatch, [SEVEN]) == 0
    assert "added IC-7300" in capsys.readouterr().out
    assert _init(tmp_path, monkeypatch, [SEVEN, NINE_A, NINE_B]) == 0
    out = capsys.readouterr().out
    assert "added IC-9700" in out and "IC-7300" not in out
    assert [r.id for r in load_config(path).radios] == ["ic7300", "ic9700"]
    assert (tmp_path / "data" / "config.yaml.bak").exists()
    assert _init(tmp_path, monkeypatch, PORTS) == 0  # nothing new: the file is left alone
    assert capsys.readouterr().out.count("Config: ") == 1


def test_init_no_radios_leaves_the_config_alone(tmp_path, monkeypatch, capsys):
    assert _init(tmp_path, monkeypatch, PORTS, "--no-radios") == 0
    assert not (tmp_path / "data" / "config.yaml").exists()


def test_init_prints_the_entries_when_it_cannot_edit(tmp_path, monkeypatch, capsys):
    (tmp_path / "data").mkdir()
    path = tmp_path / "data" / "config.yaml"
    text = "radios: [{id: a, driver: icom.ic705}]\n"
    path.write_text(text)
    assert _init(tmp_path, monkeypatch, [SEVEN]) == 0
    out = capsys.readouterr().out
    assert "Could not add the radios found" in out and 'usb_serial: "IC-7300 11111111"' in out
    assert path.read_text() == text
