# Changelog

## 0.1.6 (2026-12-08)

### Changed

- `init` writes `config.yaml` when there is none, with the radios it finds
  on USB, matched by serial number, and prints where the file is. Run it
  again after connecting another radio to add that one; the file as it was
  is kept as `config.yaml.bak`. A file it cannot add to safely is left alone
  and the entries are printed instead. `init --no-radios` skips this.
  Before, `init` wrote no config file and `doctor` said to add radios to
  `config.yaml` without saying where it was (on macOS it is in a folder
  Finder hides).
- README: an Upgrading section (run the install line again, then restart
  the server, for each way of running it).
- `doctor` names the config file in its fixes, and says to run `init` when
  there is no file or a radio is not configured yet.

### Fixed

- `init`, `serve` and `doctor` wait at most 3 s for the computer's own name
  to resolve when listing its addresses for the certificate. A name that
  did not resolve took over a minute on GitHub's macOS runners; the network
  interfaces already give the addresses phones use.

## 0.1.5 (2026-12-01)

### Added

- New memory channel wizard (IC-7300, IC-9700): empty channels show in the
  memory list, one row per run of them; tap one to make a repeater (shift
  down or up and the offset, suggested from the US band plans), a split
  with its own TX frequency, or a simplex channel, with mode and filter,
  tone (TONE or TSQL with the frequency, or DTCS with code and polarity on
  the IC-9700) and a name. The last step shows everything before it is
  saved. The channel is written whole with `1A 00`, so the VFO is not
  touched, and only into an empty channel. The IC-7300 stores a repeater as
  split, and the IC-9700 a separate TX frequency as a repeater shift (9.9999
  MHz at most on 144 and 430 MHz); the wizard says so. Checked on both
  radios (H7300-21, H9700-13).

### Fixed

- A radio matched by `usb_location` is found again after the location
  changes. macOS renumbered a USB bus after a reboot (the IC-9700 moved from
  34-3.2 to 33-3.2), and the server then could not find the radio. Now, when
  nothing of that model is at the configured location (or another radio, or
  the IC-9700's port B, is there), it finds the one connected radio of the
  model, logs a warning with the new location, and `doctor` says what to put
  in the config. `usb_serial` matches are unchanged, since serial numbers
  do not move.

## 0.1.4 (2026-11-30)

- A new app icon, for the home screen, the browser tab and installed apps.
  `tools/make_icons.py` makes the sizes from `tools/icon-master.png`.
- README: install commands for Windows, the service command, and how to
  move the server to a new computer with its accounts and certificates.
- iPhone loudspeaker: Bluetooth and AirPlay speakers checked (IOS-6).

## 0.1.3 (2026-11-30)

### Added

- Memory channels (IC-7300, IC-9700): a Memory panel lists the radio's
  channels with names, frequency, mode, split or repeater shift and tone;
  tap one to use it, VFO to go back, and save the VFO to a channel with a
  name (asking before replacing one). Saving copies everything the VFO
  holds, tones and repeater shift included. On the IC-9700 the list is the
  one for the band the frequency is in. Radios cannot report VFO or memory
  mode, so the page shows the channel it selected while the radio stays on it.
- Split and repeater shift: SPLIT, DUP+ or DUP- under the frequency with
  the transmit frequency (and the offset), on all three radios.
- Tones (IC-7300, IC-9700): in FM the page shows T or TSQL with its
  frequency, or DTCS with its code, under the frequency and on each memory
  channel.
- VFO and MEMO buttons show the mode set from the page. MEMO goes back to
  the channel last picked (or the radio's own); List shows the channels.
- iPhone and iPad: a Loudspeaker setting, on by default there, opens the
  microphone only while transmitting, so receive audio plays from the
  loudspeaker, or a Bluetooth or AirPlay speaker picked in Control Center,
  instead of the earpiece.

### Changed

- The IC-7300's transmit limit check reads the radio's transmit frequency
  (`1C 03`, now in its table from Icom's own manual), so split cannot
  transmit outside a user's bands; before, it checked the displayed frequency.
- A radio left on an empty memory channel answers every frequency read
  with a blank; the log says so once, not every second.

## 0.1.2 (2026-11-14)

Found while testing two radios (IC-7300 and IC-9700) on one Mac.

- Several radios on one computer (macOS, Linux): `auto` audio picks the codec
  on the same USB hub as the radio's serial port. All Icom codecs have the
  same name, and device numbers change when other devices come and go (an
  iPhone offered as a microphone, for one). doctor says which hub it matched.
- A radio switched off with its USB cable in refuses every command. The page
  and the log now say it is probably switched off, once, instead of blaming
  the CI-V address every few seconds; the log says when it is back. doctor
  says to switch it on.
- An audio device written as a quoted number (`input_device: "3"`) is an
  index. It was read as part of a name, so "3" could pick "CalDigit
  Thunderbolt 3 Audio", and doctor reported it as fine.
- Docs: set the radio's USB AF SQL to ON so FM receive audio goes quiet when
  squelched (radio-setup.md, troubleshooting.md).

## 0.1.1 (2026-11-14)

Fixes from a six-round code review made before the repository went public
(184 fixes, each listed in [docs/review-changelog.md](docs/review-changelog.md)),
and a radio menu.

### Added

- With more than one radio, a menu at the top of the page switches between
  them in place: audio and the scope keep running, and PTT is released before
  the switch. The page, and the home-screen app, open on the radio used last.
- Scripts and style sheets are checked with the server on every load, so a
  browser never runs a cached script against a newer page after an upgrade.

### Fixed

- Transmit safety: each PTT press carries an id, so a late refusal of an
  earlier press never drops a newer one, and a press can be cancelled until
  it keys. A release sent while the server was still reading the transmit
  frequency (IC-705, IC-9700) no longer arrives after the key.
- A stop by another operator, or a second tab on the same account, no longer
  leaves a page showing PTT released while the radio still transmits.
- TX off is resent after 0.15 s when the radio does not confirm it, and is
  confirmed in time even when another command is stuck on the radio's bus.
- `doctor` now fails a damaged user database or a broken local CA, the same
  problems the server refuses to start with.
- The Docker build no longer copies private keys kept in subfolders.
- Install scripts: an upgrade restarts a running Linux service, no longer
  deletes the program under a running server, and finds PortAudio on Debian;
  on Windows the scheduled task is stopped before an upgrade and started
  again afterwards, also when the upgrade fails, and the user PATH keeps its
  variables.

## 0.1.0 (2026-11-14)

First release. Browser remote for Icom transceivers over USB, for the LAN or
a VPN.

### Radios

- IC-7300, IC-705 and IC-9700 over USB, each from its own Icom documents and
  checked on hardware (IC-705 firmware 1.32, IC-9700 firmware 1.50;
  [docs/hardware-test.md](docs/hardware-test.md)).
- Frequency, mode, filter, DATA mode, AF and RF gain, squelch, RF power;
  S, Po, SWR and ALC meters.
- Spectrum scope and waterfall with tap to tune, all scope modes the model
  documents.
- Finds a radio whose CI-V address was changed (broadcast read ID; on by
  default, `auto_detect_address`).
- IC-9700: MAIN and SUB selection, swap, Dualwatch, satellite mode
  indicator; the scope follows the selected band.

### Transmit safety (enforced on the server)

- Unkey on PTT release, closed connection, missed heartbeats (2 s), hidden
  page, TX timeout (180 s at most, can only be lowered), logout, radio error;
  TX off is the first command after every connect.
- One transmitter at a time; per-user band and power limits checked against
  the frequency the radio reports it will transmit on (split, IC-9700 band,
  satellite uplink, repeater shift).

### Audio

- Receive and transmit audio in the browser over the same HTTPS port (16 kHz
  PCM, adaptive jitter buffer), or on the radio computer's own mic and
  speaker; iPhone and iPad in Safari and as a home-screen app, with one-tap
  Resume audio.

### Security

- HTTPS always, with a local CA (name-constrained) and a /setup page;
  Argon2id accounts with admin, operator and listener roles; login rate
  limits and lockout; CSRF protection, strict CSP, origin checks; audit log.

### Setup

- One-line install scripts for Linux, macOS and Windows, with a service
  option (systemd user service, a Terminal login item on macOS, Task
  Scheduler); `radio-web-remote doctor`;
  udev and Docker examples.
