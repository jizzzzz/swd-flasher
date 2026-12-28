#!/usr/bin/env python3
"""Desktop GUI for swd_flasher.py.

The GUI never talks to OpenOCD itself: every action runs `swd_flasher.py` as a
child process (unbuffered) and shows its output, so the CLI's safety rules,
GPIO cleanup and logs apply unchanged. Stop sends SIGTERM, which the CLI
turns into "stop OpenOCD, then release the GPIO pins".

Qt binding: PySide6 if installed, otherwise PyQt5 (preinstalled on Raspberry
Pi OS as python3-pyqt5).
"""
from __future__ import annotations

import hashlib
import os
import pathlib
import re
import sys
import time
from dataclasses import dataclass, field

import swd_flasher

try:                                    # pragma: no cover - depends on the host
    from PySide6 import QtCore, QtGui, QtWidgets
    from PySide6.QtCore import Signal
    QT_API = "PySide6"
except ImportError:                     # pragma: no cover
    from PyQt5 import QtCore, QtGui, QtWidgets
    from PyQt5.QtCore import pyqtSignal as Signal
    QT_API = "PyQt5"

APP_NAME = "SWD Flasher"
HERE = pathlib.Path(__file__).resolve().parent
CLI = HERE / "swd_flasher.py"
FIRMWARE_FILTER = "Firmware (*.hex *.elf *.bin);;All files (*)"
DEFAULT_LOG_DIR = pathlib.Path(
    os.environ.get("XDG_STATE_HOME", pathlib.Path.home() / ".local" / "state")
) / "swd-flasher" / "logs"


# ---------------------------------------------------------------- pure logic
@dataclass
class Settings:
    """Everything the window lets the user choose (also what QSettings stores)."""
    mode: str = "gpio"                  # gpio | probe
    swclk: int = 11
    swdio: int = 10
    use_srst: bool = False
    srst: int = 25
    interface: str = "jlink"
    target: str = "nrf54l"
    board: str = ""                     # "" = none (interface + target)
    speed: int = 1000
    serial: str = ""
    firmware: str = ""
    address: str = ""
    backup_path: str = ""
    verify: bool = True
    reset_after: bool = True
    wait_for_wake: bool = False
    wake_timeout_s: int = 300
    timeout_s: int = 180
    log_dir: str = str(DEFAULT_LOG_DIR)
    keep_logs: int = 200                # newest run logs kept; 0 = keep all
    recent: list = field(default_factory=list)


def connection_args(s: Settings) -> list[str]:
    if s.mode == "gpio":
        args = ["--gpio-swd", "--swclk", str(s.swclk), "--swdio", str(s.swdio),
                "--target", s.target or "nrf54l"]
        if s.use_srst:
            args += ["--srst", str(s.srst)]
        return args
    args = []
    if s.board:
        args += ["--board", s.board]
    else:
        args += ["--interface", s.interface, "--target", s.target or "nrf54l"]
    args += ["--speed", str(s.speed)]
    if s.serial.strip():
        args += ["--serial", s.serial.strip()]
    return args


def build_args(action: str, s: Settings, dry_run: bool = False) -> list[str]:
    """Arguments for swd_flasher.py (after the script path) for one action."""
    if action in ("check", "list"):
        return [action]
    common = connection_args(s) + ["--timeout", str(s.timeout_s), "--log-dir", s.log_dir]
    if action in ("probe", "reset"):
        return [action] + common
    if action == "erase":
        return ["erase"] + common + (["--dry-run"] if dry_run else ["--yes"])
    if action == "read":
        return ["read", s.backup_path] + common
    if action == "flash":
        args = ["flash", s.firmware] + common
        # The address box is hidden but keeps its text for .hex and .elf, which carry their own
        # addresses: OpenOCD would add it to them and program (and verify) the wrong place.
        if s.address.strip() and s.firmware.lower().endswith(".bin"):
            args += ["--address", s.address.strip()]
        args.append("--verify" if s.verify else "--no-verify")
        args.append("--reset" if s.reset_after else "--no-reset")
        args.append("--dry-run" if dry_run else "--yes")
        return args
    raise ValueError(f"unknown action {action!r}")


def check_firmware(path: str, address: str) -> str | None:
    """Return an error message, or None when the file can be flashed."""
    if not path:
        return "Choose a firmware file first."
    p = pathlib.Path(path).expanduser()
    if not p.is_file():
        return f"Firmware not found:\n{p}"
    suffix = p.suffix.lower()
    if suffix == ".uf2":
        return "UF2 files can't be flashed over SWD. Convert to .hex or .bin first."
    if suffix not in (".hex", ".elf", ".bin"):
        return f"Unsupported file type {suffix or '(none)'}; use .hex, .elf or .bin."
    if suffix == ".bin":
        if not address.strip():
            return "A raw .bin has no addresses: enter a load address (for example 0x0)."
        if not re.fullmatch(r"(0x[0-9a-fA-F]+|[0-9]+)", address.strip()):
            return f"Load address {address!r} is not a number (use 0x... or decimal)."
    return None


def firmware_summary(path: str) -> str:
    p = pathlib.Path(path).expanduser()
    try:
        data = p.read_bytes()
    except OSError as error:
        return f"cannot read: {error.strerror or error}"
    digest = hashlib.sha256(data).hexdigest()[:16]
    stamp = time.strftime("%d %b %Y %H:%M", time.localtime(p.stat().st_mtime))
    return f"{len(data):,} bytes   sha256 {digest}…   modified {stamp}"


RUN_LOG = re.compile(r"^(probe|reset|erase|flash)_\d{8}_\d{6}\.log$")


def prune_logs(log_dir: str | os.PathLike, keep: int) -> list[pathlib.Path]:
    """Delete all but the newest `keep` run logs in log_dir; returns what was removed.

    Only files the CLI names `<action>_YYYYMMDD_HHMMSS.log` are touched (never
    gpio-swd.cfg or anything else in the folder). keep <= 0 keeps everything."""
    if keep <= 0:
        return []
    folder = pathlib.Path(log_dir).expanduser()
    try:
        logs = [p for p in folder.iterdir() if p.is_file() and RUN_LOG.match(p.name)]
    except OSError:
        return []

    def age_key(p: pathlib.Path):
        try:
            return (p.stat().st_mtime, p.name)
        except OSError:
            return (0.0, p.name)

    logs.sort(key=age_key, reverse=True)            # newest first
    removed = []
    for p in logs[keep:]:
        try:
            p.unlink()
            removed.append(p)
        except OSError:
            pass
    return removed


def check_log_dir(path: str) -> str | None:
    """Return an error message, or None when the folder exists or can be created and written."""
    if not path.strip():
        return "Choose a log folder."
    folder = pathlib.Path(path).expanduser()
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        return f"Can't create {folder}: {error.strerror or error}"
    if not os.access(folder, os.W_OK):
        return f"Can't write to {folder}."
    return None


# Progress through an OpenOCD run, read from its output lines.
PHASES = [
    ("connect", "Connecting", re.compile(r"\bDPIDR\b|SWD DPIDR")),
    ("program", "Programming", re.compile(r"Programming Started")),
    ("programmed", "Programmed", re.compile(r"Programming Finished")),
    ("verify", "Verifying", re.compile(r"Verify Started")),
    ("verified", "Verified", re.compile(r"Verified OK")),
    ("reset", "Resetting", re.compile(r"Resetting Target")),
    ("erase", "Erase complete", re.compile(r"ERASEALL completed")),
]
LOG_PATH = re.compile(r"\(log: (?P<path>[^)]+)\)")


class RunState:
    """Follows one CLI run's output: phase, target seen, log file, result."""

    def __init__(self):
        self.phase = ""
        self.phase_label = ""
        self.target_seen = False
        self.verified = False
        self.log_path = ""
        self._partial = ""

    def feed(self, text: str) -> list[str]:
        """Feed raw output; returns the complete lines consumed."""
        text = self._partial + text
        *lines, self._partial = text.split("\n")
        for line in lines:
            self._line(line)
        return lines

    def finish(self) -> None:
        if self._partial:
            self._line(self._partial)
            self._partial = ""

    def _line(self, line: str) -> None:
        for key, label, pattern in PHASES:
            if pattern.search(line):
                self.phase, self.phase_label = key, label
                if key == "connect":
                    self.target_seen = True
                if key == "verified":
                    self.verified = True
        m = LOG_PATH.search(line)
        if m:
            self.log_path = m.group("path")


def should_retry_wake(state: RunState, exit_code: int, started: float, now: float,
                      limit_s: float) -> bool:
    """Flash-when-awake: retry only while the target never answered at all.
    A target that answered and still failed is a real error, not sleep."""
    if exit_code == 0 or state.target_seen:
        return False
    return (now - started) < limit_s


def first_failure_hint(lines: list[str]) -> str:
    text = "\n".join(lines).lower()
    if "cannot read idr" in text or "error connecting dp" in text:
        return ("The target did not answer. Check ground, SWDIO/SWCLK wiring and target power, "
                "or the chip is asleep (try 'Keep retrying until the target wakes').")
    if "flash driver 'nrf54' not found" in text:
        return "This OpenOCD has no nRF54 flash driver: install a recent OpenOCD build (see README)."
    if "permission denied" in text or "could not open /dev/gpiochip" in text:
        return "No permission for the GPIO or USB device: add your user to the 'gpio' (or 'plugdev') group and log in again."
    if "target not examined" in text:
        return "The debug port answered but the core didn't: APPROTECT may be on (Erase unlocks it) or reset is held."
    if "timed out" in text:
        return "OpenOCD timed out: power-cycle the target and try again."
    if "verify failed" in text or "checksum mismatch" in text:
        return "Verify failed: shorten the wires, check ground and try again."
    return ""


# ---------------------------------------------------------------- widgets
class StatusBanner(QtWidgets.QFrame):
    STYLES = {
        "idle": ("#e9ecef", "#343a40"),
        "busy": ("#dbe9ff", "#0b3d91"),
        "ok": ("#d3f4dc", "#0f5c2e"),
        "fail": ("#fde0e0", "#8a1414"),
        "warn": ("#fff1cc", "#6b4e00"),
    }

    def __init__(self):
        super().__init__()
        self.setObjectName("banner")
        layout = QtWidgets.QHBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 10)
        text = QtWidgets.QVBoxLayout()
        self.title = QtWidgets.QLabel()
        font = self.title.font()
        font.setPointSizeF(font.pointSizeF() * 1.35)
        font.setBold(True)
        self.title.setFont(font)
        self.detail = QtWidgets.QLabel()
        self.detail.setWordWrap(True)
        text.addWidget(self.title)
        text.addWidget(self.detail)
        layout.addLayout(text, 1)
        self.progress = QtWidgets.QProgressBar()
        self.progress.setFixedWidth(180)
        self.progress.setTextVisible(False)
        layout.addWidget(self.progress)
        self.set("idle", "Ready", "Choose a firmware file and press Flash.")

    def set(self, kind: str, title: str, detail: str = "", busy: bool | None = None,
            value: int | None = None):
        bg, fg = self.STYLES[kind]
        self.kind = kind
        self.setStyleSheet(f"#banner {{ background: {bg}; border-radius: 8px; }}"
                           f"#banner QLabel {{ color: {fg}; background: transparent; }}")
        self.title.setText(title)
        self.detail.setText(detail)
        busy = kind == "busy" if busy is None else busy
        self.progress.setVisible(busy or value is not None)
        if busy and value is None:
            self.progress.setRange(0, 0)
        else:
            self.progress.setRange(0, 100)
            self.progress.setValue(value or 0)


WIRING_HTML = """
<h3>Raspberry Pi GPIO wiring</h3>
<table cellspacing="0" cellpadding="4" border="1">
<tr><th>Pi pin</th><th>GPIO</th><th>Target</th><th></th></tr>
<tr><td>6</td><td>GND</td><td>GND</td><td>connect first</td></tr>
<tr><td>23</td><td>GPIO11</td><td>SWCLK</td><td>required</td></tr>
<tr><td>19</td><td>GPIO10</td><td>SWDIO</td><td>required</td></tr>
<tr><td>22</td><td>GPIO25</td><td>nRESET</td><td>optional</td></tr>
</table>
<ul>
<li>Power the target from its <b>own</b> supply; 1.8-3.6 V logic, <b>never 5 V</b>.</li>
<li>Keep the wires short (under 10 cm).</li>
<li>GPIO10/11 are also SPI0: turn SPI off (<code>dtparam=spi=on</code>) or pick other pins.</li>
<li>Your user needs to be in the <code>gpio</code> group.</li>
</ul>
"""


class SettingsDialog(QtWidgets.QDialog):
    """Log folder, OpenOCD timeout and how many run logs to keep."""

    def __init__(self, parent, log_dir: str, timeout_s: int, keep_logs: int):
        super().__init__(parent)
        self.setWindowTitle("Settings")
        form = QtWidgets.QFormLayout(self)
        row = QtWidgets.QHBoxLayout()
        self.log_dir = QtWidgets.QLineEdit(log_dir)
        browse = QtWidgets.QPushButton("Browse…")
        browse.clicked.connect(self._browse)
        row.addWidget(self.log_dir, 1)
        row.addWidget(browse)
        form.addRow("Log folder", row)
        self.timeout = QtWidgets.QSpinBox()
        self.timeout.setRange(10, 3600)
        self.timeout.setSuffix(" s")
        self.timeout.setValue(timeout_s)
        self.timeout.setToolTip("How long one OpenOCD run may take before it is stopped.")
        form.addRow("OpenOCD timeout", self.timeout)
        self.keep = QtWidgets.QSpinBox()
        self.keep.setRange(0, 100000)
        self.keep.setSpecialValueText("keep all")
        self.keep.setValue(keep_logs)
        self.keep.setToolTip("Older run logs (probe_, flash_, erase_, reset_ *.log) are deleted after "
                             "each run. Other files in the folder are never touched.")
        form.addRow("Run logs to keep", self.keep)
        self.error = QtWidgets.QLabel()
        self.error.setStyleSheet("color: #b42318;")
        self.error.setWordWrap(True)
        self.error.hide()
        form.addRow(self.error)
        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.Ok | QtWidgets.QDialogButtonBox.Cancel
            | QtWidgets.QDialogButtonBox.RestoreDefaults)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        buttons.button(QtWidgets.QDialogButtonBox.RestoreDefaults).clicked.connect(self.restore_defaults)
        form.addRow(buttons)
        self.resize(560, self.sizeHint().height())

    def _browse(self):
        path = QtWidgets.QFileDialog.getExistingDirectory(self, "Log folder", self.log_dir.text())
        if path:
            self.log_dir.setText(path)

    def restore_defaults(self):
        d = Settings()
        self.log_dir.setText(d.log_dir)
        self.timeout.setValue(d.timeout_s)
        self.keep.setValue(d.keep_logs)

    def accept(self):
        error = check_log_dir(self.log_dir.text())
        if error:
            self.error.setText(error)
            self.error.show()
            return
        super().accept()

    def values(self) -> tuple[str, int, int]:
        return (str(pathlib.Path(self.log_dir.text().strip()).expanduser()),
                self.timeout.value(), self.keep.value())


class MainWindow(QtWidgets.QMainWindow):
    runFinished = Signal(str, int)      # action, exit code (for tests)

    def __init__(self, cli: pathlib.Path = CLI, settings: QtCore.QSettings | None = None):
        super().__init__()
        self.cli = pathlib.Path(cli)
        self.qsettings = settings or QtCore.QSettings("swd-flasher", "swd-flasher")
        self.proc: QtCore.QProcess | None = None
        self.action = ""
        self.state = RunState()
        self.output: list[str] = []
        self.stop_requested = False
        self.wake_started = 0.0
        self.wake_attempts = 0
        self.setWindowTitle(APP_NAME)
        self.resize(980, 720)
        self._build()
        self.load_settings()
        self._update_mode()
        self._update_firmware_info()
        self._set_running(False)
        self.refresh_targets()

    # ---- layout
    def _build(self):
        central = QtWidgets.QWidget()
        self.setCentralWidget(central)
        root = QtWidgets.QVBoxLayout(central)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

        self.banner = StatusBanner()
        root.addWidget(self.banner)

        split = QtWidgets.QSplitter(QtCore.Qt.Horizontal)
        root.addWidget(split, 1)

        left = QtWidgets.QWidget()
        lv = QtWidgets.QVBoxLayout(left)
        lv.setContentsMargins(0, 0, 0, 0)
        lv.addWidget(self._firmware_box())
        lv.addWidget(self._connection_box())
        lv.addWidget(self._options_box())
        lv.addStretch(1)
        lv.addLayout(self._buttons())
        split.addWidget(left)

        tabs = QtWidgets.QTabWidget()
        self.log_view = QtWidgets.QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMaximumBlockCount(5000)
        mono = QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.FixedFont)
        if not QtGui.QFontInfo(mono).fixedPitch():
            mono = QtGui.QFont("monospace")
            mono.setStyleHint(QtGui.QFont.TypeWriter)
        self.log_view.setFont(mono)
        logw = QtWidgets.QWidget()
        lw = QtWidgets.QVBoxLayout(logw)
        lw.setContentsMargins(0, 0, 0, 0)
        lw.addWidget(self.log_view, 1)
        row = QtWidgets.QHBoxLayout()
        self.clear_btn = QtWidgets.QPushButton("Clear")
        self.clear_btn.clicked.connect(self.log_view.clear)
        self.logs_btn = QtWidgets.QPushButton("Open log folder")
        self.logs_btn.clicked.connect(self.open_log_folder)
        self.last_log_btn = QtWidgets.QPushButton("Open last log")
        self.last_log_btn.clicked.connect(self.open_last_log)
        self.last_log_btn.setEnabled(False)
        self.settings_btn = QtWidgets.QPushButton("Settings…")
        self.settings_btn.clicked.connect(self.edit_settings)
        for b in (self.clear_btn, self.logs_btn, self.last_log_btn):
            row.addWidget(b)
        row.addStretch(1)
        row.addWidget(self.settings_btn)
        lw.addLayout(row)
        tabs.addTab(logw, "Output")
        wiring = QtWidgets.QTextBrowser()
        wiring.setHtml(WIRING_HTML)
        tabs.addTab(wiring, "Wiring")
        split.addWidget(tabs)
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)
        split.setSizes([430, 550])

        self._show_log_dir()

    def _firmware_box(self):
        box = QtWidgets.QGroupBox("Firmware")
        g = QtWidgets.QGridLayout(box)
        self.fw_combo = QtWidgets.QComboBox()
        self.fw_combo.setEditable(True)
        self.fw_combo.setInsertPolicy(QtWidgets.QComboBox.NoInsert)
        self.fw_combo.lineEdit().setPlaceholderText("Choose a .hex, .elf or .bin file")
        self.fw_combo.currentTextChanged.connect(self._update_firmware_info)
        browse = QtWidgets.QPushButton("Browse…")
        browse.clicked.connect(self.browse_firmware)
        self.fw_info = QtWidgets.QLabel()
        self.fw_info.setWordWrap(True)
        self.fw_info.setStyleSheet("color: palette(mid);")
        self.address_label = QtWidgets.QLabel("Load address")
        self.address_edit = QtWidgets.QLineEdit()
        self.address_edit.setPlaceholderText("0x0 (only for .bin)")
        g.addWidget(self.fw_combo, 0, 0)
        g.addWidget(browse, 0, 1)
        g.addWidget(self.fw_info, 1, 0, 1, 2)
        g.addWidget(self.address_label, 2, 0)
        g.addWidget(self.address_edit, 3, 0, 1, 2)
        self.setAcceptDrops(True)
        return box

    def _connection_box(self):
        box = QtWidgets.QGroupBox("Connection")
        v = QtWidgets.QVBoxLayout(box)
        self.mode_gpio = QtWidgets.QRadioButton("Raspberry Pi GPIO (no probe)")
        self.mode_probe = QtWidgets.QRadioButton("USB probe (J-Link, CMSIS-DAP, DK)")
        self.mode_gpio.toggled.connect(self._update_mode)
        v.addWidget(self.mode_gpio)

        self.gpio_panel = QtWidgets.QWidget()
        gg = QtWidgets.QFormLayout(self.gpio_panel)
        gg.setContentsMargins(22, 0, 0, 0)
        self.swclk = self._gpio_spin()
        self.swdio = self._gpio_spin()
        srst_row = QtWidgets.QHBoxLayout()
        self.use_srst = QtWidgets.QCheckBox("wired")
        self.srst = self._gpio_spin()
        self.use_srst.toggled.connect(self.srst.setEnabled)
        srst_row.addWidget(self.srst)
        srst_row.addWidget(self.use_srst)
        srst_row.addStretch(1)
        gg.addRow("SWCLK GPIO", self.swclk)
        gg.addRow("SWDIO GPIO", self.swdio)
        gg.addRow("nRESET GPIO", srst_row)
        v.addWidget(self.gpio_panel)

        v.addWidget(self.mode_probe)
        self.probe_panel = QtWidgets.QWidget()
        pg = QtWidgets.QFormLayout(self.probe_panel)
        pg.setContentsMargins(22, 0, 0, 0)
        self.board = QtWidgets.QComboBox()
        self.board.setEditable(True)
        self.board.currentTextChanged.connect(self._update_mode)
        self.interface = QtWidgets.QComboBox()
        self.interface.setEditable(True)
        self.interface.addItems(["jlink", "cmsis-dap"])
        self.speed = QtWidgets.QSpinBox()
        self.speed.setRange(1, 50000)
        self.speed.setSuffix(" kHz")
        self.serial = QtWidgets.QLineEdit()
        self.serial.setPlaceholderText("only if several probes are attached")
        pg.addRow("Board", self.board)
        pg.addRow("Interface", self.interface)
        pg.addRow("Speed", self.speed)
        pg.addRow("Serial", self.serial)
        v.addWidget(self.probe_panel)

        tf = QtWidgets.QFormLayout()
        self.target = QtWidgets.QComboBox()
        self.target.setEditable(True)
        tf.addRow("Target", self.target)
        v.addLayout(tf)
        return box

    def _options_box(self):
        box = QtWidgets.QGroupBox("Options")
        v = QtWidgets.QVBoxLayout(box)
        self.verify = QtWidgets.QCheckBox("Verify after programming")
        self.reset_after = QtWidgets.QCheckBox("Reset and run after programming")
        wake = QtWidgets.QHBoxLayout()
        self.wait_for_wake = QtWidgets.QCheckBox("Keep retrying until the target wakes, up to")
        self.wait_for_wake.setToolTip(
            "For targets that sleep in System OFF (debug port off): retry back to back and "
            "flash in the first window the chip is awake. Stops on the first verified flash, "
            "or when the target answers but the flash still fails.")
        self.wake_timeout = QtWidgets.QSpinBox()
        self.wake_timeout.setRange(10, 3600)
        self.wake_timeout.setSuffix(" s")
        wake.addWidget(self.wait_for_wake)
        wake.addWidget(self.wake_timeout)
        wake.addStretch(1)
        v.addWidget(self.verify)
        v.addWidget(self.reset_after)
        v.addLayout(wake)
        return box

    def _buttons(self):
        grid = QtWidgets.QGridLayout()
        self.flash_btn = QtWidgets.QPushButton("Flash")
        self.flash_btn.setMinimumHeight(44)
        f = self.flash_btn.font()
        f.setBold(True)
        f.setPointSizeF(f.pointSizeF() * 1.2)
        self.flash_btn.setFont(f)
        self.flash_btn.setStyleSheet(
            "QPushButton { background: #1f6feb; color: white; border-radius: 6px; }"
            "QPushButton:disabled { background: #9db8e6; }")
        self.flash_btn.clicked.connect(lambda: self.start("flash"))
        self.read_btn = QtWidgets.QPushButton("Read to file…")
        self.read_btn.setToolTip("Read target memory without erasing or programming it.")
        self.read_btn.clicked.connect(self.choose_backup)
        self.stop_btn = QtWidgets.QPushButton("Stop")
        self.stop_btn.setMinimumHeight(44)
        self.stop_btn.clicked.connect(self.stop)
        self.check_btn = QtWidgets.QPushButton("Check setup")
        self.check_btn.clicked.connect(lambda: self.start("check"))
        self.probe_btn = QtWidgets.QPushButton("Identify target")
        self.probe_btn.setToolTip("Connect and read the core ID; nothing is written.")
        self.probe_btn.clicked.connect(lambda: self.start("probe"))
        self.reset_btn = QtWidgets.QPushButton("Reset target")
        self.reset_btn.clicked.connect(lambda: self.start("reset"))
        self.preview_btn = QtWidgets.QPushButton("Show command")
        self.preview_btn.setToolTip("Dry run: print the OpenOCD command without touching the target.")
        self.preview_btn.clicked.connect(lambda: self.start("flash", dry_run=True))
        self.erase_btn = QtWidgets.QPushButton("Erase all…")
        self.erase_btn.setStyleSheet("QPushButton { color: #b42318; }")
        self.erase_btn.setToolTip("nRF54L mass erase through the Nordic CTRL-AP: "
                                  "erases everything and removes APPROTECT.")
        self.erase_btn.clicked.connect(self.confirm_erase)
        grid.addWidget(self.flash_btn, 0, 0, 1, 2)
        grid.addWidget(self.read_btn, 1, 0, 1, 2)
        grid.addWidget(self.stop_btn, 0, 2)
        grid.addWidget(self.check_btn, 2, 0)
        grid.addWidget(self.probe_btn, 2, 1)
        grid.addWidget(self.reset_btn, 2, 2)
        grid.addWidget(self.preview_btn, 3, 0)
        grid.addWidget(self.erase_btn, 3, 2)
        return grid

    @staticmethod
    def _gpio_spin():
        s = QtWidgets.QSpinBox()
        s.setRange(0, 27)
        return s

    # ---- settings
    def current(self) -> Settings:
        s = Settings()
        s.mode = "gpio" if self.mode_gpio.isChecked() else "probe"
        s.swclk, s.swdio = self.swclk.value(), self.swdio.value()
        s.use_srst, s.srst = self.use_srst.isChecked(), self.srst.value()
        s.interface = self.interface.currentText().strip() or "jlink"
        s.target = self.target.currentText().strip() or "nrf54l"
        board = self.board.currentText().strip()
        s.board = "" if board in ("", "(none)") else board
        s.speed = self.speed.value()
        s.serial = self.serial.text()
        s.firmware = self.fw_combo.currentText().strip()
        s.address = self.address_edit.text()
        s.verify, s.reset_after = self.verify.isChecked(), self.reset_after.isChecked()
        s.wait_for_wake, s.wake_timeout_s = self.wait_for_wake.isChecked(), self.wake_timeout.value()
        s.log_dir = str(self.qsettings.value("log_dir", str(DEFAULT_LOG_DIR)))
        s.timeout_s = self._int_setting("timeout_s", 180)
        s.keep_logs = self._int_setting("keep_logs", 200)
        s.recent = [self.fw_combo.itemText(i) for i in range(self.fw_combo.count())]
        return s

    def load_settings(self):
        d, q = Settings(), self.qsettings

        def get(key, default):
            value = q.value(key, default)
            if isinstance(default, bool):
                return value in (True, "true", "1", 1)
            if isinstance(default, int):
                try:
                    return int(value)
                except (TypeError, ValueError):
                    return default
            return value if value is not None else default

        (self.mode_gpio if get("mode", d.mode) == "gpio" else self.mode_probe).setChecked(True)
        self.swclk.setValue(get("swclk", d.swclk))
        self.swdio.setValue(get("swdio", d.swdio))
        self.srst.setValue(get("srst", d.srst))
        self.use_srst.setChecked(get("use_srst", d.use_srst))
        self.srst.setEnabled(self.use_srst.isChecked())
        self.interface.setCurrentText(get("interface", d.interface))
        self.target.setCurrentText(get("target", d.target))
        self.board.setCurrentText(get("board", d.board) or "(none)")
        self.speed.setValue(get("speed", d.speed))
        self.serial.setText(get("serial", d.serial))
        recent = q.value("recent", []) or []
        if isinstance(recent, str):
            recent = [recent]
        self.fw_combo.addItems([r for r in recent if r])
        self.fw_combo.setCurrentText(get("firmware", d.firmware))
        self.address_edit.setText(get("address", d.address))
        self.verify.setChecked(get("verify", d.verify))
        self.reset_after.setChecked(get("reset_after", d.reset_after))
        self.wait_for_wake.setChecked(get("wait_for_wake", d.wait_for_wake))
        self.wake_timeout.setValue(get("wake_timeout_s", d.wake_timeout_s))

    def _int_setting(self, key: str, default: int) -> int:
        try:
            return int(self.qsettings.value(key, default))
        except (TypeError, ValueError):
            return default

    def _show_log_dir(self):
        self.statusBar().showMessage(f"Logs: {self.current().log_dir}")

    def edit_settings(self) -> bool:
        s = self.current()
        dialog = SettingsDialog(self, s.log_dir, s.timeout_s, s.keep_logs)
        ok = dialog.exec() if hasattr(dialog, "exec") else dialog.exec_()
        if not ok:
            return False
        self.apply_settings(*dialog.values())
        return True

    def apply_settings(self, log_dir: str, timeout_s: int, keep_logs: int):
        self.qsettings.setValue("log_dir", log_dir)
        self.qsettings.setValue("timeout_s", int(timeout_s))
        self.qsettings.setValue("keep_logs", int(keep_logs))
        self.qsettings.sync()
        self._show_log_dir()
        prune_logs(log_dir, int(keep_logs))

    def save_settings(self):
        s, q = self.current(), self.qsettings
        for key in ("mode", "swclk", "swdio", "use_srst", "srst", "interface", "target", "board",
                    "speed", "serial", "firmware", "address", "verify", "reset_after",
                    "wait_for_wake", "wake_timeout_s"):
            q.setValue(key, getattr(s, key))
        q.setValue("recent", s.recent[:10])
        q.sync()

    def closeEvent(self, event):
        if self.proc is not None:
            answer = QtWidgets.QMessageBox.question(
                self, APP_NAME, "An operation is still running. Stop it and quit?")
            if answer != QtWidgets.QMessageBox.Yes:
                event.ignore()
                return
            self.stop()
            self.proc.waitForFinished(5000)
        self.save_settings()
        event.accept()

    # ---- firmware
    def browse_firmware(self):
        start = self.fw_combo.currentText() or str(pathlib.Path.home())
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Choose firmware", start,
                                                        FIRMWARE_FILTER)
        if path:
            self.set_firmware(path)

    def set_firmware(self, path: str):
        i = self.fw_combo.findText(path)
        if i >= 0:
            self.fw_combo.removeItem(i)
        self.fw_combo.insertItem(0, path)
        while self.fw_combo.count() > 10:
            self.fw_combo.removeItem(self.fw_combo.count() - 1)
        self.fw_combo.setCurrentIndex(0)

    def dragEnterEvent(self, event):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event):
        urls = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        if urls:
            self.set_firmware(urls[0])

    def _update_firmware_info(self, *_):
        path = self.fw_combo.currentText().strip()
        is_bin = path.lower().endswith(".bin")
        self.address_label.setVisible(is_bin)
        self.address_edit.setVisible(is_bin)
        if not path:
            self.fw_info.setText("No file chosen. You can also drop a file on the window.")
        elif pathlib.Path(path).expanduser().is_file():
            self.fw_info.setText(firmware_summary(path))
        else:
            self.fw_info.setText("File not found.")

    def _update_mode(self, *_):
        gpio = self.mode_gpio.isChecked()
        self.gpio_panel.setEnabled(gpio)
        self.probe_panel.setEnabled(not gpio)
        board = self.board.currentText().strip()
        uses_board = not gpio and board not in ("", "(none)")
        self.interface.setEnabled(not uses_board)
        self.target.setEnabled(not uses_board)

    def refresh_targets(self):
        """Fill the target/board lists from the installed OpenOCD scripts."""
        try:
            sys.path.insert(0, str(self.cli.parent))
            import swd_flasher  # noqa: WPS433 - the CLI module next to this file
            root = swd_flasher.scripts_root()
        except Exception:
            root = None
        finally:
            if sys.path and sys.path[0] == str(self.cli.parent):
                sys.path.pop(0)
        targets, boards = ["nrf54l"], []
        if root:
            targets = sorted(p.stem for p in (root / "target" / "nordic").glob("*.cfg")) or targets
            boards = sorted(p.stem for p in (root / "board" / "nordic").glob("*.cfg"))
        for combo, items in ((self.target, targets), (self.board, ["(none)"] + boards)):
            keep = combo.currentText()
            combo.blockSignals(True)
            combo.clear()
            combo.addItems(items)
            combo.setCurrentText(keep or items[0])
            combo.blockSignals(False)

    # ---- running
    def erase_blocked(self) -> bool:
        """Refuse families whose erase is untested on hardware; the CLI has --untested for them."""
        s = self.current()
        name = s.target if s.mode == "gpio" else s.board or s.target
        label = swd_flasher.UNTESTED_ERASE.get(swd_flasher.erase_family(name))
        if label:
            self.banner.set("warn", f"{label} erase is not available here",
                            "It has not been tested on a real chip yet. To try it, use the command "
                            "line: swd_flasher.py erase --untested (see the README).")
        return bool(label)

    def confirm_erase(self):
        if self.erase_blocked():
            return
        box = QtWidgets.QMessageBox(self)
        box.setIcon(QtWidgets.QMessageBox.Warning)
        box.setWindowTitle("Erase everything?")
        box.setText("Mass erase the target?")
        box.setInformativeText(
            "This erases all of the chip's flash or RRAM and UICR (application, settings, bonds, "
            "keys) and removes APPROTECT. It cannot be undone.")
        erase = box.addButton("Erase everything", QtWidgets.QMessageBox.DestructiveRole)
        box.addButton(QtWidgets.QMessageBox.Cancel)
        box.setDefaultButton(QtWidgets.QMessageBox.Cancel)
        box.exec() if hasattr(box, "exec") else box.exec_()
        if box.clickedButton() is erase:
            self.start("erase")

    def choose_backup(self):
        path, selected = QtWidgets.QFileDialog.getSaveFileName(
            self, "Read target to file", str(pathlib.Path.home() / "target-backup.bin"),
            "Binary backup (*.bin);;Intel HEX (*.hex)")
        if not path:
            return
        if not pathlib.Path(path).suffix:
            path += ".bin" if "Binary" in selected else ".hex"
        self.start("read", output=path)

    def start(self, action: str, dry_run: bool = False, output: str | None = None) -> bool:
        if self.proc is not None:
            return False
        if action == "erase" and not dry_run and self.erase_blocked():
            return False
        s = self.current()
        self.read_size = None
        if action == "read":
            if not output:
                return False
            s.backup_path = output
            if "nrf54l" not in (s.board or s.target).lower():
                size, ok = QtWidgets.QInputDialog.getText(
                    self, "Read size", "Number of bytes to read (decimal or 0x hex):")
                if not ok:
                    return False
                try:
                    self.read_size = int(size.strip(), 0)
                    if self.read_size <= 0:
                        raise ValueError
                except ValueError:
                    self.banner.set("warn", "Invalid read size",
                                    "Enter a positive byte count, for example 0x10000.")
                    return False
        if action == "flash":
            error = check_firmware(s.firmware, s.address)
            if error:
                self.banner.set("warn", "Can't flash yet", error)
                return False
            self.set_firmware(s.firmware)
        self.save_settings()
        pathlib.Path(s.log_dir).mkdir(parents=True, exist_ok=True)
        self.action = action
        self.dry_run = dry_run
        self.stop_requested = False
        self.wake = action == "flash" and s.wait_for_wake and not dry_run
        self.wake_limit = s.wake_timeout_s
        self.wake_started = time.monotonic()
        self.wake_attempts = 0
        self.run_args = build_args(action, s, dry_run)
        if action == "read" and self.read_size is not None:
            self.run_args += ["--size", hex(self.read_size)]
        self.log_view.appendPlainText(f"\n$ swd_flasher.py {' '.join(self.run_args)}")
        self._launch()
        return True

    def _launch(self):
        self.state = RunState()
        self.output = []
        self.wake_attempts += 1
        self.proc = QtCore.QProcess(self)
        self.proc.setProcessChannelMode(QtCore.QProcess.MergedChannels)
        self.proc.setWorkingDirectory(str(self.cli.parent))
        self.proc.readyReadStandardOutput.connect(self._read)
        self.proc.finished.connect(self._finished)
        self.proc.errorOccurred.connect(self._error)
        self._set_running(True)
        self._show_progress()
        self.proc.start(sys.executable, ["-u", str(self.cli)] + self.run_args)

    def _show_progress(self):
        names = {"flash": "Flashing", "read": "Reading target memory", "erase": "Erasing", "probe": "Identifying target",
                 "reset": "Resetting target", "check": "Checking setup", "list": "Listing"}
        title = "Preparing command" if self.dry_run else names.get(self.action, self.action)
        detail = self.state.phase_label or "Starting OpenOCD…"
        if self.wake:
            left = max(0, self.wake_limit - (time.monotonic() - self.wake_started))
            detail = (f"Waiting for the target to wake: attempt {self.wake_attempts}, "
                      f"{left:.0f} s left." if not self.state.target_seen else detail)
        order = ["connect", "program", "programmed", "verify", "verified", "reset"]
        value = None
        if self.action == "flash" and self.state.phase in order:
            value = int(100 * (order.index(self.state.phase) + 1) / len(order))
        self.banner.set("busy", title, detail, busy=value is None, value=value)

    def _read(self):
        if self.proc is None:
            return
        data = bytes(self.proc.readAllStandardOutput()).decode("utf-8", errors="replace")
        lines = self.state.feed(data)
        self.output.extend(lines)
        quiet = self.wake and not self.state.target_seen
        for line in lines:
            if not quiet or "DPIDR" in line:
                self.log_view.appendPlainText(line)
        self._show_progress()

    def _error(self, err):
        if err == QtCore.QProcess.FailedToStart:
            self.log_view.appendPlainText(f"could not start {sys.executable}: {self.proc.errorString()}")
            self.proc = None
            self._set_running(False)
            self.banner.set("fail", "Could not start", "Python could not run swd_flasher.py.")
            self.runFinished.emit(self.action, 126)

    def _finished(self, code, _status=None):
        for line in self.state.feed("\n"):           # last line without a newline
            if line:
                self.output.append(line)
                self.log_view.appendPlainText(line)
        proc, self.proc = self.proc, None
        if proc is not None:
            proc.deleteLater()
        if self.state.log_path:
            self.last_log = self.state.log_path
            self.last_log_btn.setEnabled(True)
        if (self.wake and not self.stop_requested and
                should_retry_wake(self.state, code, self.wake_started, time.monotonic(),
                                  self.wake_limit)):
            self._drop_attempt_log()                # target never answered: nothing to keep
            QtCore.QTimer.singleShot(200, self._launch)
            return
        self._set_running(False)
        self._report(code)
        s = self.current()
        prune_logs(s.log_dir, s.keep_logs)
        self.runFinished.emit(self.action, code)

    def _drop_attempt_log(self):
        """Like flash_when_awake.sh: a wake-retry attempt the target never answered leaves no log."""
        if not self.state.log_path:
            return
        p = pathlib.Path(self.state.log_path)
        if not p.is_absolute():
            p = self.cli.parent / p
        if RUN_LOG.match(p.name):
            try:
                p.unlink()
            except OSError:
                pass
        if getattr(self, "last_log", "") == self.state.log_path:
            self.last_log = ""
            self.last_log_btn.setEnabled(False)

    def _report(self, code: int):
        a = self.action
        if self.stop_requested:
            self.banner.set("warn", "Stopped", "OpenOCD was stopped and the GPIO pins released.")
        elif code == 0 and self.dry_run:
            self.banner.set("ok", "Command shown", "Dry run only: the target was not touched.")
        elif code == 0:
            done = {"flash": ("Flashed", "Programmed" + (", verified" if self.state.verified else "")
                              + (" and reset." if self.reset_after.isChecked() else ".")),
                    "read": ("Backup saved", "Target memory read successfully. Verify the output file and keep it safe."),
                    "erase": ("Erased", "Flash/RRAM and UICR erased; APPROTECT removed."),
                    "probe": ("Target found", self._target_line() or "The target answered."),
                    "reset": ("Target reset", "The target is running."),
                    "check": ("Setup checked", "See the output for details."),
                    "list": ("Done", "")}.get(a, ("Done", ""))
            if a == "flash" and self.wake and self.wake_attempts > 1:
                done = (done[0], done[1] + f" Target woke after {self.wake_attempts} attempts.")
            self.banner.set("ok", *done, busy=False, value=100 if a == "flash" else None)
        elif self.wake and not self.state.target_seen:
            self.banner.set("fail", "Target never woke",
                            f"No answer in {self.wake_limit} s ({self.wake_attempts} attempts).")
        else:
            hint = first_failure_hint(self.output) or "See the output and the log for details."
            self.banner.set("fail", f"{a.capitalize()} failed (exit {code})", hint)

    def _target_line(self) -> str:
        for line in self.output:
            if "DPIDR" in line or "Cortex" in line:
                return line.strip()
        return ""

    def stop(self):
        if self.proc is None:
            return
        self.stop_requested = True
        self.banner.set("busy", "Stopping", "Stopping OpenOCD and releasing the GPIO pins…")
        self.proc.terminate()           # SIGTERM: the CLI stops OpenOCD, then cleans up

    def _set_running(self, running: bool):
        for w in (self.flash_btn, self.read_btn, self.check_btn, self.probe_btn, self.reset_btn,
                  self.preview_btn, self.erase_btn):
            w.setEnabled(not running)
        self.stop_btn.setEnabled(running)

    # ---- files
    def open_log_folder(self):
        folder = pathlib.Path(self.current().log_dir)
        folder.mkdir(parents=True, exist_ok=True)
        QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(folder)))

    def open_last_log(self):
        path = getattr(self, "last_log", "")
        if path:
            p = pathlib.Path(path)
            if not p.is_absolute():
                p = self.cli.parent / p
            QtGui.QDesktopServices.openUrl(QtCore.QUrl.fromLocalFile(str(p)))


def main(argv: list[str] | None = None) -> int:
    app = QtWidgets.QApplication(sys.argv if argv is None else argv)
    app.setApplicationName(APP_NAME)
    app.setDesktopFileName("swd-flasher")
    window = MainWindow()
    if len(app.arguments()) > 1 and pathlib.Path(app.arguments()[1]).is_file():
        window.set_firmware(str(pathlib.Path(app.arguments()[1]).resolve()))
    window.show()
    return app.exec() if hasattr(app, "exec") else app.exec_()


if __name__ == "__main__":
    raise SystemExit(main())
