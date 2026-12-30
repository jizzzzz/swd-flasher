# SWD Flasher — Raspberry Pi GPIO

Program an nRF54L15 over SWD using only the Raspberry Pi's GPIO header. No
J-Link, no DK, no extra probe. This README covers wiring, the Python tool, the
required OpenOCD build, and troubleshooting.

There is a desktop app and a command line tool. Both do the same things: the app
runs the command line tool for every action, so its safety checks, GPIO cleanup and
logs are the same.

![SWD Flasher window](docs/gui.png)

Write-up: [Flash an nRF54L15 from a Raspberry Pi with three wires](https://jizzzzz.github.io/2026/12/15/flash-an-nrf54l15-from-a-raspberry-pi-with-three-wires.html)
(why each fix is there: GPIO chip numbering, pin cleanup, sleeping and locked chips).

## Install with pipx

The command-line tool can be installed in an isolated environment with
[pipx](https://pipx.pypa.io/):

```bash
sudo apt install pipx openocd
pipx ensurepath
pipx install git+https://github.com/jizzzzz/swd-flasher.git
```

This provides the `swd-flasher` command. Check the host setup with
`swd-flasher check`, then use `swd-flasher --help` for the available commands.

Debian's `openocd` package (0.12.0) has no nRF54 flash driver. To flash an nRF54L15,
build OpenOCD as described in [Why a locally built OpenOCD](#why-a-locally-built-openocd).

To install the desktop application and its Qt dependency:

```bash
pipx install 'git+https://github.com/jizzzzz/swd-flasher.git#egg=swd-flasher[gui]'
```

Launch it with `swd-flasher-gui`. The GUI requires a graphical desktop session.
On Raspberry Pi OS, the system-packaged PyQt5 workflow described below remains
available; pipx installs the supported PySide6 GUI extra.

Both entry points use the same OpenOCD command-line implementation. OpenOCD
must be installed separately and its scripts/configuration must be discoverable.
Logs default to `$XDG_STATE_HOME/swd-flasher/logs` (or
`~/.local/state/swd-flasher/logs`).

Uninstall with `pipx uninstall swd-flasher`.

## Desktop app

```bash
git clone https://github.com/jizzzzz/swd-flasher.git
cd swd-flasher
python3 swd_flasher_gui.py            # or: python3 swd_flasher_gui.py app.hex
./install-desktop.sh                  # optional: adds "SWD Flasher" to the menu
```

It needs PyQt5 (preinstalled on Raspberry Pi OS; elsewhere `sudo apt install
python3-pyqt5`) or PySide6, plus the OpenOCD build described below.

- **Firmware:** Browse, pick a recent file, or drop a file on the window. Size,
  SHA-256 and date are shown; a `.bin` asks for its load address.
- **Connection:** Raspberry Pi GPIO pins (SWCLK, SWDIO, optional nRESET) or a USB
  probe (J-Link, CMSIS-DAP, a DK's on-board debugger), with target and board lists
  read from the installed OpenOCD scripts.
- **Flash** shows each step (connecting, programming, verifying, resetting).
  **Identify target** only reads the core ID. **Show command** is a dry run.
  **Erase all** asks before a mass erase.
- **Keep retrying until the target wakes:** for boards that sleep in System OFF
  with the debug port off. It flashes in the first window the chip is awake and
  stops on the first verified flash, or as soon as the target answers but the
  flash still fails.
- **Stop** ends OpenOCD and releases the GPIO pins, the same as Ctrl+C on the
  command line.
- Settings are remembered in `~/.config/swd-flasher/swd-flasher.conf`. Logs go to
  `~/.local/state/swd-flasher/logs` (**Open log folder**, **Open last log**).
- **Settings…** sets the log folder, the OpenOCD timeout and how many run logs to keep
  (200 by default, or all). Older `probe_`/`flash_`/`erase_`/`reset_` logs are deleted after each run;
  other files in the folder are never touched. Attempts in "keep retrying" mode that the target never
  answered leave no log.

Tested: 2026-10-26 on Raspberry Pi (Debian 12, aarch64), target nRF54L15
(Cortex-M33, DPIDR `0x6ba02477`), OpenOCD `0.12.0+dev` built locally.

## Known-working setup

The maintainer has reported this working setup; other Pi models and targets
have not yet been confirmed ([test reports](https://github.com/jizzzzz/swd-flasher/issues/1)).

| Pi | OS and kernel | Target | Connection | Report |
|---|---|---|---|---|
| Raspberry Pi 5 | Raspberry Pi OS (Debian 12), kernel 6.12 | nRF54L15 | GPIO SWD | Working, reported by the maintainer |

## Wiring

| Pi physical pin | GPIO | Target signal | Required |
|---|---|---|---|
| 23 | GPIO11 | SWCLK | yes |
| 19 | GPIO10 | SWDIO | yes |
| 6 | GND | GND | yes |
| 22 | GPIO25 | nRESET | optional |

- Common ground is mandatory and must be connected first.
- Power the target from its **own** 3.3 V supply. Do not power it from the Pi.
- 1.8-3.6 V logic only. Never connect 5 V.
- Keep the three wires short (<10 cm). Bit-banged SWD is sensitive to long leads.
- GPIO10/11 are also SPI0 pins on the 40-pin header. If SPI is enabled in
  `/boot/firmware/config.txt` (`dtparam=spi=on`), disable it or choose other pins
  with `--swclk/--swdio`.

## Command line quick start

```bash
cd swd-flasher

# 1. environment: OpenOCD, configs, GPIO device, probe visibility
python3 swd_flasher.py check

# 2. installed Nordic targets/boards
python3 swd_flasher.py list

# 3. identify the target (read-only, halts the core)
python3 swd_flasher.py probe --gpio-swd

# 4. read a non-destructive nRF54L15 RRAM backup
python3 swd_flasher.py read backup.bin --gpio-swd

# 5. optional: mass erase/unlock the nRF54L (destructive)
python3 swd_flasher.py erase --gpio-swd --yes

# 6. flash (verify + reset are on by default)
python3 swd_flasher.py flash app.hex --gpio-swd --yes
```

Successful flash output:

```text
SWD DPIDR 0x6ba02477
Cortex-M33 r1p0 detected
** Programming Started **
** Programming Finished **
** Verify Started **
** Verified OK **
** Resetting Target **
OpenOCD exit code 0 after 1.1s (log: logs/flash_20261026_103157.log)
flash: OK
```

### First test image (no Zephyr toolchain needed)

To check the wiring before flashing your own firmware, download the prebuilt
Zephyr blinky for the nRF54L15 DK and flash it:

```bash
curl -LO https://github.com/jizzzzz/swd-flasher/releases/download/blinky-nrf54l15dk-zephyr-4.5.0/blinky_nrf54l15dk.hex
echo "02c9bd01154a1676ae4146dbe92789271afcb77d72fbd55ba3ffcb6ae4b9292b  blinky_nrf54l15dk.hex" | sha256sum -c
python3 swd_flasher.py flash blinky_nrf54l15dk.hex --gpio-swd --yes
```

After the reset, LED0 (the first green LED) on the DK toggles once a second.
The image is Zephyr's `samples/basic/blinky` (Apache-2.0), built unchanged from
Zephyr v4.5.0 with Zephyr SDK 1.0.1. To build it yourself, run
`tools/build-blinky.sh`; the same versions give the same SHA-256. A plain
`west build` can give a different one, because the boot banner then depends on
whether your Zephyr clone has tags.

Releases tagged `blinky-*` get this image automatically from the
`blinky-release` workflow. Run **Publish nRF54L15 DK blinky** by hand with a
release's tag to add it there; if that release already has the image, the run
only checks that the new build has the same SHA-256 and changes nothing.

## Command reference

```
swd_flasher.py check
swd_flasher.py list
swd_flasher.py probe  [options]
swd_flasher.py reset  [options]
swd_flasher.py read OUT.bin|OUT.hex [options]
swd_flasher.py erase  [options]
swd_flasher.py flash FILE [options]
```

| Option | Meaning |
|---|---|
| `--gpio-swd` | bit-bang SWD on Pi GPIO (default pins 11/10) |
| `--swclk N` | SWCLK GPIO number (default 11) |
| `--swdio N` | SWDIO GPIO number (default 10) |
| `--srst N` | nRESET GPIO number (optional, e.g. 25) |
| `--address ADDR` | load address for flashing `.bin`; start address for `read` (default `0x0`) |
| `--size BYTES` | read length; defaults to `0x17D000` for nRF54L |
| `--dry-run` | for `read`, print the command without accessing the target |
| `--verify` / `--no-verify` | verify after programming (default on) |
| `--reset` / `--no-reset` | reset and run after programming (default on) |
| `--yes` | required to actually flash |
| `--dry-run` | print the OpenOCD command, do not flash |
| `--timeout S` | OpenOCD timeout (default 180 s) |
| `--log-dir DIR` | where logs and the generated GPIO config go |
| `--interface`, `--target`, `--board`, `--serial` | J-Link/CMSIS-DAP mode |

`read` writes a raw `.bin` or address-preserving Intel HEX `.hex`. For nRF54L, omitted `--size` reads the 1,524 KiB RRAM range (`0x17D000` bytes). Other targets require an explicit `--size`. Reads never erase or unlock a device; APPROTECT or incomplete reads are errors and no backup is published. Existing output files are replaced only after a complete successful read.

Formats: `.hex` and `.elf` carry addresses; `.bin` needs `--address` when flashing.
`.uf2` is rejected.

`erase` performs a Nordic CTRL-AP ERASEALL. It picks the sequence from the
`--target` or `--board` name and refuses any other target. It requires
`--yes`; use `--dry-run` to inspect the OpenOCD command first. nRF52, nRF53
and nRF91 also need `--untested`, because those erases have not run on a real
chip yet; the desktop app refuses them.

| Family | `--target` / `--board` | CTRL-AP | What is erased |
| --- | --- | --- | --- |
| nRF54L | `nrf54l`, `nordic/nrf54l15-dk` | AP 2 | RRAM, UICR, SICR and RAM |
| nRF52 | `nordic/nrf52`, `nordic/nrf52-dk` | AP 1 | flash, UICR and RAM |
| nRF53 | `nordic/nrf53`, `nordic/nrf5340-dk` | AP 3 (network core), then AP 2 (application core) | flash, UICR and RAM of both cores |
| nRF91 | `nordic/nrf91`, `nordic/nrf9160-dk` | AP 4 | application flash, UICR and RAM (not the modem firmware) |

Every family removes access-port protection (APPROTECT). The nRF52, nRF53
and nRF91 register sequence is the one in OpenOCD's `nrf52_recover`,
`nrf53_recover` and `nrf91_recover`. Those procedures only print an error
and return, so OpenOCD would exit 0 after a failed erase; swd_flasher runs
its own copy that raises an error, so a failed erase exits non-zero.

On newer nRF52, nRF53 and nRF91 revisions APPROTECT comes back at the next
reset unless the firmware you flash keeps it open, so flash straight after
erasing. **Only the nRF54L erase has been tested on hardware.** The nRF52,
nRF53 and nRF91 sequences are checked against a simulated CTRL-AP in the
tests, not on a chip yet: report results in issue #3.

Examples:

```bash
# dry run
python3 swd_flasher.py flash app.hex --gpio-swd --dry-run

# raw binary at 0x0
python3 swd_flasher.py flash app.bin --address 0x0 --gpio-swd --yes

# with reset wired on GPIO25
python3 swd_flasher.py flash app.hex --gpio-swd --srst 25 --yes

# J-Link / DK onboard debugger instead of GPIO
python3 swd_flasher.py flash app.hex --board nrf54l15-dk --yes
```

## How it works

For GPIO mode the tool generates `logs/gpio-swd.cfg`:

```tcl
adapter driver linuxgpiod
adapter gpio swclk 11 -chip 0
adapter gpio swdio 10 -chip 0
transport select swd
```

and runs, for a flash:

```text
/usr/local/bin/openocd \
  -f logs/gpio-swd.cfg \
  -f /usr/local/share/openocd/scripts/target/nordic/nrf54l.cfg \
  -c "flash bank nrf54l.nvm nrf54 0x00000000 0 0 0 nrf54l.cpu" \
  -c "init" \
  -c "program {firmware.hex} verify reset exit"
```

The `flash bank` line is required: upstream `nrf54l.cfg` does not declare the
RRAM bank yet (OpenOCD Gerrit change 8819), so the tool adds it at runtime.

## Why a locally built OpenOCD

The Debian OpenOCD 0.12.0 has no `nrf54` flash driver ("flash driver 'nrf54'
not found"), and its `nrf54l.cfg` has no flash bank. A local build of OpenOCD
master provides both `linuxgpiod` and the nRF54 RRAM driver:

```bash
sudo apt-get install -y build-essential git autoconf automake libtool \
  pkg-config libusb-1.0-0-dev libgpiod-dev libjim-dev libjaylink-dev

git clone --depth 1 https://github.com/openocd-org/openocd.git ~/openocd-src
cd ~/openocd-src
./bootstrap
./configure --prefix=/usr/local --enable-linuxgpiod --disable-werror
make -j4
sudo make install
```

Result: `/usr/local/bin/openocd` and `/usr/local/share/openocd/scripts`.
`/usr/local/bin` precedes `/usr/bin`, so the new build is used automatically.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `Error connecting DP: cannot read IDR` | target unpowered, no common ground, SWDIO/SWCLK swapped or open |
| `flash driver 'nrf54' not found` | old OpenOCD in use; check `openocd --version` points to `/usr/local/bin` |
| `LIBUSB_ERROR_ACCESS` / permission denied | J-Link udev rules; for GPIO, ensure user is in `gpio` group |
| `Could not open /dev/gpiochip0` | user not in `gpio` group (`sudo usermod -aG gpio $USER`, re-login) |
| `adapter gpio ...` errors | pins busy (SPI0 on GPIO10/11) or wrong `-chip`; tool passes `-chip 0` |
| `target not examined` | APPROTECT enabled or target held in reset; check reset wiring |
| verify fails | unstable wiring; shorten leads, check ground, retry |
| timeout | probe/target hung; power-cycle the target and retry |

Logs: `logs/flash_*.log` and `logs/gpio-swd.cfg` next to the tool (`--log-dir`
changes it; the desktop app uses `~/.local/state/swd-flasher/logs`).

### GPIO cleanup on exit

With `--gpio-swd`, every actual probe, flash, erase or reset run finishes by
setting SWCLK, SWDIO and the optional `--srst` GPIO to inputs with internal
pulls disabled. This also runs after an OpenOCD error, timeout, Ctrl+C or
SIGTERM, after OpenOCD has stopped. The next run configures the pins again.
Dry runs do not touch the pins.

Cleanup uses `gpioget` from the `gpiod` package (v1 or v2) and needs GPIO
device permission. It reports an error if cleanup fails; a successful flash
with failed cleanup returns a nonzero exit code. It does not change the
target MCU's SWD configuration or disconnect its power. SIGKILL (`kill -9`)
and power loss cannot run cleanup. Input state after releasing the lines
depends on the GPIO driver; verify on your Pi after a run with:

```bash
pinctrl get 10,11
```

Expect `ip` (input) and `pn` (no pull). Include your reset GPIO if configured,
or substitute your custom SWD GPIO numbers. External board pulls can still
set the observed logic level.

## Safety

- Connect GND before SWDIO/SWCLK; disconnect in reverse.
- Never power the target from the Pi's 3.3 V rail unless its current is known.
- Never connect 5 V to SWD pins.
- `probe` halts the core; it does not erase or write.
- `flash` requires `--yes`; use `--dry-run` first when unsure.

## Known limitations

- Bit-banged SWD has a fixed clock (the driver ignores `--speed`). Flashing an
  87 KB image took about a second here; larger images take longer.
- SWO/ITM trace is not available through this path. Use RTT (J-Link) if trace
  logging is needed.
- `nrf54l.cfg` in this OpenOCD has no flash bank upstream; the tool adds it.
- APPROTECT-protected devices need a CTRL-AP erase before SWD works.
- `erase` for nRF52, nRF53 and nRF91 is not yet tested on hardware (only nRF54L is), so it needs `--untested`.

## Files

| Path | Purpose |
|---|---|
| `swd_flasher.py` | the command line tool |
| `swd_flasher_gui.py` | the desktop app (PyQt5 or PySide6) |
| `install-desktop.sh` | adds the app to the desktop menu (`--remove` takes it out) |
| `flash_when_awake.sh` | command line version of "keep retrying until the target wakes" |
| `swd_setup.py` | the original read-only probe checker |
| `tools/build-blinky.sh` | rebuilds the prebuilt nRF54L15 DK blinky test image into `dist/` |
| `test_*.py` | tests (`QT_QPA_PLATFORM=offscreen python3 -m pytest -q`) |
| `logs/` | generated GPIO config and OpenOCD logs (not in git) |
| `dist/` | build output (test image, Python packages; not in git) |
| `FLASHING.md` | short usage reference |
| `LICENSE` | MIT licence |

The original Phase-1 probe checker `swd_setup.py check` is still available and
non-destructive.

## Licence

MIT, see [LICENSE](LICENSE).
