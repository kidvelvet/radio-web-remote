# radio-web-remote

Self-hosted browser remote control for amateur radio transceivers over USB.
A small server runs on the computer cabled to the radio; any browser on the
LAN or a VPN gets the controls, spectrum scope, receive audio and transmit.
No app to install on the phone, tablet or laptop.

<p>
  <img src="docs/screenshots/phone.png" alt="IC-7300 on a phone: frequency, scope and waterfall, PTT" width="260">
  <img src="docs/screenshots/ic9700-phone.png" alt="IC-9700 on a phone with MAIN, SUB, Swap and Dualwatch" width="260">
</p>

Status: **0.1.6.** Built for a club's members, tested on real
radios ([docs/hardware-test.md](docs/hardware-test.md)).

## Supported radios

| Radio | Over USB | Checked on hardware |
|-------|----------|---------------------|
| Icom IC-7300 | control, memory channels, split, scope, audio, PTT | yes |
| Icom IC-705 | control, split/duplex indicator, scope, audio, PTT | yes (firmware 1.32; split indicator not yet) |
| Icom IC-9700 | control, memory channels, duplex, MAIN/SUB, satellite indicator, scope, audio, PTT | yes (firmware 1.50) |

The core is vendor-neutral; other makers can be added
([CONTRIBUTING.md](CONTRIBUTING.md)).

## What it does

- Frequency (type it, step it, drag it, or tap the scope), mode, filter,
  DATA mode, AF and RF gain, squelch, RF power, and S, Po, SWR and ALC meters.
- Spectrum scope and waterfall in every scope mode the radio documents.
- VFO or memory: the radio's memory channels by name, tap one to use it,
  and save the VFO to a channel with a name (IC-7300, IC-9700). Tap an
  empty channel for a wizard that makes a repeater (shift up or down and
  the offset), a split or a simplex channel, with its tone (T, TSQL, or
  DTCS on the IC-9700) and name, without changing the VFO. Split and
  repeater shift (DUP+, DUP-) show under the frequency with the transmit
  frequency, and in FM the tone (T, TSQL or DTCS) with its frequency.
- Several radios on one computer: a menu at the top of the page switches
  between them, and the page opens on the radio used last. On macOS and
  Linux each radio finds its own audio by USB hub, with no device numbers.
- Audio both ways in the browser, or on the radio computer's own mic and
  speaker. Works on iPhone and iPad in Safari and as a home-screen app; there
  receive audio plays from the loudspeaker (or a Bluetooth or AirPlay
  speaker), with the mic opened only while transmitting.
- **Transmit safety enforced on the server:** unkey on release, closed
  connection, missed heartbeats (2 s), hidden page, and a TX timeout of at
  most 3 minutes; one transmitter at a time; per-user band and power limits
  checked against the frequency the radio says it will transmit on. See
  [docs/regulatory.md](docs/regulatory.md).
- HTTPS with a local certificate authority, accounts with roles (admin,
  operator, listener) and an audit log ([docs/security.md](docs/security.md)).

## Quick start

1. Set up the radio's menus: [docs/radio-setup.md](docs/radio-setup.md).
2. Install on the computer cabled to the radio. It needs Python 3.11 or
   newer; Windows also needs Icom's USB driver, and Linux two packages and
   two groups. The guides say what and where:
   [Linux and Raspberry Pi](docs/install-linux.md),
   [macOS](docs/install-macos.md), [Windows](docs/install-windows.md).
   No admin rights needed. On Linux and macOS:

   ```bash
   curl -fsSL https://raw.githubusercontent.com/kidvelvet/radio-web-remote/main/packaging/install.sh | sh
   ```

   On Windows, in PowerShell (then open a new terminal):

   ```powershell
   irm https://raw.githubusercontent.com/kidvelvet/radio-web-remote/main/packaging/install.ps1 | iex
   ```

   To upgrade later, see [Upgrading](#upgrading).

3. Connect each radio by USB and switch it on. Then the first run, which
   makes the admin account and writes `config.yaml` with the radios it
   finds, and `doctor`, which checks each one and says what to fix:

   ```bash
   radio-web-remote init
   ```

   ```bash
   radio-web-remote doctor
   ```

   `init` prints where `config.yaml` is (on macOS in
   `~/Library/Application Support/radio-web-remote`, a folder Finder
   hides). Connect another radio later and run `init` again to add it.

4. Add members:

   ```bash
   radio-web-remote user add alice --role operator --callsign N0CALL
   ```

5. Start it:

   ```bash
   radio-web-remote serve
   ```

   Or have it start at login and restart if it stops (Linux and macOS; on
   Windows download `install.ps1` and run `.\install.ps1 -Service`):

   ```bash
   curl -fsSL https://raw.githubusercontent.com/kidvelvet/radio-web-remote/main/packaging/install.sh | sh -s -- --service
   ```

6. On each phone, tablet or laptop, open `https://<radio computer>:8473/setup`
   once to install the certificate ([docs/ios.md](docs/ios.md) for iPhone and
   iPad), then sign in at `https://<radio computer>:8473/`.

Moving to a new computer: stop the old server, install on the new one
(step 2), and in place of `init` copy the data folder across before the
first start: `~/.local/share/radio-web-remote` on Linux,
`~/Library/Application Support/radio-web-remote` on macOS,
`%LOCALAPPDATA%\radio-web-remote` on Windows. It holds the settings, the
accounts and the certificates, so phones keep working without installing
the certificate again; the server issues itself a new certificate for the
new computer's `.local` name and local addresses. Then run
`radio-web-remote doctor`: radio ports and audio devices usually differ on
another computer.

Away from home: [docs/vpn.md](docs/vpn.md). Problems:
[docs/troubleshooting.md](docs/troubleshooting.md).

## Upgrading

Run the same install line again: the `curl` line on Linux and macOS, the
`irm` line on Windows. It installs the latest release over the old one.
Your settings, accounts and certificates are in the data folder, which the
installer never touches, so phones keep working.

A server that is running keeps the old version until it restarts:

- **Linux, started at login (`--service`):** the installer restarts it.
- **Windows, started at logon (`-Service`):** the installer stops it before
  upgrading and starts it again afterwards.
- **macOS, started at login (`--service`):** close the server's Terminal
  window, then open it again from Login Items, or double-click
  `~/.local/opt/radio-web-remote/radio-web-remote.command`.
- **Started by hand with `radio-web-remote serve`:** stop it with Ctrl+C and
  start it again. On Windows, stop it before upgrading: Windows does not let
  the installer replace a program that is running.

Then run `radio-web-remote --version` to check the new version, and
[CHANGELOG.md](CHANGELOG.md) says what changed. If a release says to run
`init` or `doctor` again, do that before you start the server.

## Try it without a radio

```bash
radio-web-remote serve --simulate
```

The simulator speaks CI-V like the real radios, scope included.

## Before you transmit

Every operator must hold a license with privileges for the band and mode in
use, is the control operator while transmitting, and must follow the rules
of the country the radio is in. [docs/regulatory.md](docs/regulatory.md).

## Developing

No admin rights needed: `./scripts/bootstrap.sh` (or `scripts\bootstrap.ps1`)
puts `uv` in `.tools/` and the environment in `.venv/`. Then
`.tools/bin/uv run pytest`. Design: [docs/adr/](docs/adr/); plan and status:
[docs/plan.md](docs/plan.md); radio commands and their sources:
[docs/civ-reference.md](docs/civ-reference.md). See
[CONTRIBUTING.md](CONTRIBUTING.md).

## License

MIT. See [LICENSE](LICENSE) and [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
Report security problems privately: [SECURITY.md](SECURITY.md).
