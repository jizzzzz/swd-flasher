# Contributing to SWD Flasher

Thanks for helping. The most useful contributions are hardware test reports (which Pi models, probes and
targets work), fixes, and support for more SWD targets.

- **Test report or bug:** open an issue with your Pi model and OS, OpenOCD version (`swd-flasher check`
  prints it), the target, the wiring or probe, and the log from `logs/`.
- **Code:** pick an issue labelled `good first issue` or `help wanted`, comment that you are starting,
  then open a pull request.

Setup, test commands, layout and the project rules (no firmware images in git, `--yes` for anything
destructive, mark untested hardware behaviour) are in [AGENTS.md](AGENTS.md); they apply to people and
AI agents alike.

```sh
python3 -m venv .venv && .venv/bin/pip install pytest PySide6
QT_QPA_PLATFORM=offscreen .venv/bin/python -m pytest -q
```

By contributing you agree that your contribution is released under the MIT licence of this project.
