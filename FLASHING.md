# SWD firmware flashing

`swd_flasher.py` programs `.hex`, `.elf` or raw `.bin` files through OpenOCD and
a SWD probe (J-Link, DK's onboard J-Link, or CMSIS-DAP).

## Commands

```bash
cd swd-flasher

python3 swd_flasher.py check          # host, tool, config, USB, permissions
python3 swd_flasher.py list           # available Nordic targets and boards
python3 swd_flasher.py probe          # identify the target, no writing
python3 swd_flasher.py read backup.bin --gpio-swd  # non-destructive nRF54L RRAM backup
python3 swd_flasher.py erase --gpio-swd --yes  # destructive nRF54L mass erase
python3 swd_flasher.py flash app.hex --yes
python3 swd_flasher.py flash app.bin --address 0x0 --yes
python3 swd_flasher.py reset
```

`read OUT.bin|OUT.hex` reads memory without programming or erasing. For nRF54L, the default range is 1,524 KiB (`0x17D000`) from address zero; other targets require `--size`. Use `--address` to change the start address. `.hex` output retains absolute addresses. A protected or incomplete read is rejected; the destination is only replaced after the complete read succeeds. `--dry-run` prints the OpenOCD command without connecting.

`flash` refuses to run without `--yes`. Use `--dry-run` to print the exact
OpenOCD command without touching the target.

`erase` also requires `--yes`. It uses the Nordic CTRL-AP ERASEALL sequence
for the target family: nRF54L (RRAM, UICR, SICR and RAM), nRF52, nRF53 (both
cores) or nRF91 (flash, UICR and RAM; nRF91 modem firmware is not touched).
Only the nRF54L erase is tested on hardware so far, so the others also need
`--untested`; see the README. It is intended for recovery or a clean
device state, not as a normal step before every flash.

## Raspberry Pi GPIO (no J-Link)

OpenOCD can bit-bang SWD directly from the Pi's GPIO header:

| Pi physical pin | GPIO | Signal |
|---|---|---|
| 23 | GPIO11 | SWCLK |
| 19 | GPIO10 | SWDIO |
| 6 | GND | GND |
| 22 | GPIO25 | nRESET (optional) |

Power the target from its own supply; do not power it from the Pi. Use 3.3 V
logic only, keep wires short, and never connect 5 V.

```bash
python3 swd_flasher.py probe --gpio-swd --speed 100
python3 swd_flasher.py flash app.hex \
  --gpio-swd --speed 100 --yes
```

`--gpio-swd` cannot be combined with `--board` (board configs select J-Link).
Override pins with `--swclk`, `--swdio`, `--srst`. Start at 100 kHz; bit-banged
SWD is slower than a J-Link and long wires cause errors.

## Target selection
| Hardware | Command |
|---|---|
| nRF54L15 DK (onboard J-Link) | `flash app.hex --board nrf54l15-dk --yes` |
| Custom nRF54L15 + J-Link | `flash app.hex --interface jlink --target nrf54l --yes` |
| Custom board + CMSIS-DAP | `flash app.hex --interface cmsis-dap --target nrf54l --yes` |

The DK board config already selects the J-Link interface, so `--board` is
enough there. `--speed` overrides the adapter clock (default 1000 kHz), and
`--serial` selects a specific J-Link when several are attached.

## What a successful run looks like

```text
app.hex: 184320 bytes, sha256 3f2c1a...
planned: openocd -f .../target/nordic/nrf54l.cfg -f .../interface/jlink.cfg \
  -c "adapter speed 1000" -c "init" -c "program {/home/pi/app.hex} verify reset exit"
...
** Programming Finished **
** Verify Started **
** Verified OK **
OpenOCD exit code 0 after 3.4s (log: logs/flash_20261026_102000.log)
flash: OK
```

Every run writes a full log under `logs/`.

## Safety rules

- Common ground between probe and target; target I/O at 1.8-3.6 V.
- Do not power the target from the Pi unless its current is known.
- `probe` only initialises the debug port and lists targets; it does not erase.
- `flash` always verifies by default (`--no-verify` to skip, not recommended)
  and resets afterwards (`--no-reset` to stay halted).

## Troubleshooting

The tool prints hints automatically. The common ones:

| Symptom | Cause |
|---|---|
| `LIBUSB_ERROR_ACCESS` / permission denied | udev rules missing; add them and re-plug, or `sudo usermod -aG plugdev $USER` |
| `No J-Link ... found` | probe not on USB; check the DEBUG port, cable, power |
| `expected-id ...` mismatch | wrong target/board config |
| `target not examined` | target unpowered or SWDIO/SWCLK/GND/VTref wrong |
| timeout | probe hung; unplug/replug and retry |
