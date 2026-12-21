# AGENTS.md

Guidance for AI coding agents (Codex, Claude Code, Copilot, Cursor and others) and for people working on
SWD Flasher. Read this before changing code.

## What this is

A command line tool and desktop app that flash and probe SWD targets (nRF54L15 first) through OpenOCD,
either from a Raspberry Pi's GPIO pins (bit-banged SWD, three wires) or through a J-Link / CMSIS-DAP probe.
Pure Python 3.10+, no runtime dependencies for the CLI; the GUI needs PySide6 or PyQt5.

## Setup and tests

```sh
python3 -m venv .venv
.venv/bin/pip install pytest PySide6          # or PyQt5 instead of PySide6
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
```

- The tests need no Pi, no probe and no OpenOCD; they check the generated OpenOCD commands, argument
  handling and the GUI wiring. A few tests run generated Tcl in a real `openocd` and skip when it is
  not installed.
- CI (`.github/workflows/tests.yml`) runs the same command on Python 3.11 and 3.12 with PySide6 and
  PyQt5; `package.yml` checks that `python -m build` and `twine check` pass.
- Try the CLI without hardware: `python3 swd_flasher.py check` and
  `python3 swd_flasher.py flash app.hex --gpio-swd --dry-run` (prints the planned OpenOCD command).

## Layout

| Path | What |
| --- | --- |
| `swd_flasher.py` | the CLI: argument parsing, OpenOCD command building, `check`, `list`, `probe`, `reset`, `erase`, `flash` |
| `swd_flasher_gui.py` | the desktop app; it calls the CLI functions, it does not build OpenOCD commands itself |
| `test_swd_flasher.py`, `test_swd_flasher_gui.py` | tests |
| `swd_setup.py` | the original read-only probe checker |
| `tools/build-blinky.sh` | rebuilds the prebuilt nRF54L15 DK test image into `dist/` (needs a Zephyr workspace) |
| `README.md`, `FLASHING.md` | user docs; update them when behaviour or options change |

## Rules

- **Never add firmware images (`.hex`, `.elf`, `.bin`) or logs to git.** `.gitignore` blocks them; test
  images are published as release assets instead.
- **Anything destructive needs `--yes`** and must support `--dry-run`. `probe` must never erase or write.
- **Hardware behaviour you could not test on a real target must be marked untested** in the PR and, if
  user-visible, in the README. Do not claim a target or Pi model works without a test report.
- A failed OpenOCD step must make the tool exit non-zero (OpenOCD's own recover procedures print "Error"
  and still exit 0; see how `erase` handles that).
- Keep the CLI dependency-free (standard library only).

## Picking an issue

Open issues labelled [`good first issue`](https://github.com/jizzzzz/swd-flasher/issues?q=is%3Aissue+is%3Aopen+label%3A%22good+first+issue%22)
are small and fully described (files to touch, done when, test command).
[`help wanted`](https://github.com/jizzzzz/swd-flasher/issues?q=is%3Aissue+is%3Aopen+label%3A%22help+wanted%22)
issues are larger or need hardware; some already have a pull request that needs a hardware test report.
Comment on the issue before starting so work isn't duplicated.

## Pull requests

- One focused change per PR, with tests for any change to command building or argument handling.
- Say how you tested it: which tests, and which Pi model / probe / target if you ran it on hardware.
- AI-assisted pull requests are welcome when a person has reviewed and run the change; say so in the PR.
- By contributing you agree to release your work under the MIT licence.
