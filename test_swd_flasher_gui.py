"""GUI tests: pure logic, plus the window driving a fake CLI (no OpenOCD, no target).

Run with QT_QPA_PLATFORM=offscreen python3 -m pytest -q
"""
import os
import pathlib
import sys
import textwrap
import time

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import swd_flasher
import swd_flasher_gui as gui
from swd_flasher_gui import QtCore, QtWidgets, RunState, Settings, build_args


# ---- argument building: every GUI action must parse with the real CLI parser
def parse(args):
    """Parse with swd_flasher's own argparse setup (without running anything)."""
    import argparse
    captured = {}

    def fake_parse(self, argv=None, namespace=None):
        ns = argparse.ArgumentParser.parse_known_args(self, argv, namespace)[0]
        captured["ns"] = ns
        raise SystemExit(0)

    original = argparse.ArgumentParser.parse_args
    argparse.ArgumentParser.parse_args = fake_parse
    try:
        with pytest.raises(SystemExit):
            swd_flasher.main(args)
    finally:
        argparse.ArgumentParser.parse_args = original
    return captured["ns"]


def test_flash_gpio_args_parse_with_the_cli():
    s = Settings(firmware="/tmp/app.hex", use_srst=True, srst=25, log_dir="/tmp/logs")
    args = build_args("flash", s)
    ns = parse(args)
    assert ns.command == "flash" and ns.firmware == "/tmp/app.hex"
    assert ns.gpio_swd and (ns.swclk, ns.swdio, ns.srst) == (11, 10, 25)
    assert ns.yes and not ns.dry_run and ns.verify and ns.reset
    assert ns.log_dir == "/tmp/logs"


def test_read_backup_args_parse_with_cli():
    s = Settings(backup_path="/tmp/target-backup.hex", log_dir="/tmp/logs")
    args = build_args("read", s)
    ns = parse(args)
    assert ns.command == "read" and ns.output == "/tmp/target-backup.hex"
    assert ns.gpio_swd and ns.address == "0x0" and ns.size is None
    assert ns.log_dir == "/tmp/logs"


def test_dry_run_never_passes_yes():
    for action in ("flash", "erase"):
        args = build_args(action, Settings(firmware="a.hex"), dry_run=True)
        assert "--dry-run" in args and "--yes" not in args


def test_probe_mode_with_board_skips_interface_and_target():
    s = Settings(mode="probe", board="nrf54l15-dk", speed=4000, serial=" 123 ")
    ns = parse(build_args("probe", s))
    assert ns.board == "nrf54l15-dk" and not ns.gpio_swd
    assert ns.speed == 4000 and ns.serial == "123"
    assert "--interface" not in build_args("probe", s)


def test_bin_address_and_no_verify_no_reset():
    s = Settings(firmware="a.bin", address=" 0x1000 ", verify=False, reset_after=False)
    ns = parse(build_args("flash", s))
    assert ns.address == "0x1000" and not ns.verify and not ns.reset


def test_leftover_bin_address_is_not_used_for_hex_or_elf():
    for name in ("app.hex", "APP.HEX", "app.elf"):
        assert "--address" not in build_args("flash", Settings(firmware=name, address="0x10000"))
    assert parse(build_args("flash", Settings(firmware="APP.BIN", address="0x10000"))).address == "0x10000"


def test_srst_left_out_unless_wired():
    assert "--srst" not in build_args("reset", Settings(use_srst=False))


# ---- firmware checks
def test_check_firmware(tmp_path):
    hexf = tmp_path / "a.hex"
    hexf.write_text(":00000001FF\n")
    binf = tmp_path / "a.bin"
    binf.write_bytes(b"\0" * 16)
    uf2 = tmp_path / "a.uf2"
    uf2.write_bytes(b"x")
    assert gui.check_firmware(str(hexf), "") is None
    assert "Choose" in gui.check_firmware("", "")
    assert "not found" in gui.check_firmware(str(tmp_path / "missing.hex"), "")
    assert "UF2" in gui.check_firmware(str(uf2), "")
    assert "load address" in gui.check_firmware(str(binf), "")
    assert "not a number" in gui.check_firmware(str(binf), "zero")
    assert gui.check_firmware(str(binf), "0x0") is None


# ---- output parsing
FLASH_OK = """SWD DPIDR 0x6ba02477
Cortex-M33 r1p0 detected
** Programming Started **
** Programming Finished **
** Verify Started **
** Verified OK **
** Resetting Target **

OpenOCD exit code 0 after 1.1s (log: logs/flash_20261026_103157.log)
flash: OK
"""


def test_runstate_follows_phases_across_split_chunks():
    st = RunState()
    for i in range(0, len(FLASH_OK), 7):           # arbitrary chunk boundaries
        st.feed(FLASH_OK[i:i + 7])
    st.finish()
    assert st.target_seen and st.verified and st.phase == "reset"
    assert st.log_path == "logs/flash_20261026_103157.log"


def test_wake_retry_rules():
    asleep, awake = RunState(), RunState()
    awake.feed("SWD DPIDR 0x6ba02477\n")
    assert gui.should_retry_wake(asleep, 1, 0, 10, 300)
    assert not gui.should_retry_wake(asleep, 1, 0, 301, 300)      # out of time
    assert not gui.should_retry_wake(awake, 1, 0, 10, 300)        # answered, real failure
    assert not gui.should_retry_wake(asleep, 0, 0, 10, 300)       # success


def test_failure_hints():
    assert "did not answer" in gui.first_failure_hint(["Error connecting DP: cannot read IDR"])
    assert "nRF54 flash driver" in gui.first_failure_hint(["flash driver 'nrf54' not found"])
    assert gui.first_failure_hint(["something else"]) == ""


# ---- the window, driving a fake CLI
FAKE_CLI = r'''
import os, signal, sys, time
args = sys.argv[1:]
open(os.environ["FAKE_ARGS"], "a").write(" ".join(args) + "\n")
mode = os.environ.get("FAKE_MODE", "ok")
if mode == "ok":
    print("SWD DPIDR 0x6ba02477")
    print("** Programming Started **"); print("** Programming Finished **")
    print("** Verify Started **"); print("** Verified OK **"); print("** Resetting Target **")
    print("OpenOCD exit code 0 after 0.1s (log: logs/flash_x.log)")
    sys.exit(0)
if mode == "asleep":
    print("Error connecting DP: cannot read IDR"); sys.exit(1)
if mode == "wake_on_3":
    n = sum(1 for _ in open(os.environ["FAKE_ARGS"]))
    if n < 3:
        print("Error connecting DP: cannot read IDR"); sys.exit(1)
    print("SWD DPIDR 0x6ba02477"); print("** Verified OK **"); sys.exit(0)
if mode == "awake_fail":
    print("SWD DPIDR 0x6ba02477"); print("Error: verify failed"); sys.exit(1)
if mode == "wake_on_3_logs":
    log_dir = args[args.index("--log-dir") + 1]
    n = sum(1 for _ in open(os.environ["FAKE_ARGS"]))
    log = os.path.join(log_dir, "flash_20261215_1200%02d.log" % n)
    open(log, "w").write("attempt %d\n" % n)
    if n < 3:
        print("Error connecting DP: cannot read IDR")
        print("OpenOCD exit code 1 after 0.1s (log: %s)" % log); sys.exit(1)
    print("SWD DPIDR 0x6ba02477"); print("** Verified OK **")
    print("OpenOCD exit code 0 after 0.1s (log: %s)" % log); sys.exit(0)
if mode == "hang":
    def term(*_):
        print("Termination requested; stopping OpenOCD")
        print("GPIO cleanup: SWD pins set to inputs"); sys.stdout.flush(); sys.exit(143)
    signal.signal(signal.SIGTERM, term)
    print("SWD DPIDR 0x6ba02477"); sys.stdout.flush()
    time.sleep(30)
'''


@pytest.fixture(scope="module")
def app():
    return QtWidgets.QApplication.instance() or QtWidgets.QApplication(["test"])


@pytest.fixture
def window(app, tmp_path, monkeypatch):
    cli = tmp_path / "swd_flasher.py"
    cli.write_text(textwrap.dedent(FAKE_CLI))
    monkeypatch.setenv("FAKE_ARGS", str(tmp_path / "args.txt"))
    qs = QtCore.QSettings(str(tmp_path / "settings.ini"), QtCore.QSettings.IniFormat)
    qs.setValue("log_dir", str(tmp_path / "logs"))
    w = gui.MainWindow(cli=cli, settings=qs)
    fw = tmp_path / "app.hex"
    fw.write_text(":00000001FF\n")
    w.set_firmware(str(fw))
    yield w
    if w.proc is not None:
        w.proc.kill()
        w.proc.waitForFinished(2000)
    w.close()


def run_until_done(app, window, action, timeout=20.0, **kw):
    done = {}
    window.runFinished.connect(lambda a, c: done.setdefault("code", c))
    assert window.start(action, **kw)
    end = time.monotonic() + timeout
    while "code" not in done and time.monotonic() < end:
        app.processEvents(QtCore.QEventLoop.AllEvents, 50)
        time.sleep(0.01)
    assert "code" in done, "run did not finish"
    return done["code"]


def calls(tmp_path):
    p = tmp_path / "args.txt"
    return p.read_text().splitlines() if p.exists() else []


def test_flash_ok(app, window, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "ok")
    assert run_until_done(app, window, "flash") == 0
    assert window.banner.kind == "ok" and window.banner.title.text() == "Flashed"
    assert "verified" in window.banner.detail.text()
    assert "--yes" in calls(tmp_path)[0] and "--gpio-swd" in calls(tmp_path)[0]
    assert window.flash_btn.isEnabled() and not window.stop_btn.isEnabled()
    assert window.last_log_btn.isEnabled()


def test_flash_refused_without_firmware(app, window, tmp_path):
    window.fw_combo.setCurrentText("")
    assert not window.start("flash")
    assert window.banner.kind == "warn" and not calls(tmp_path)


def test_failure_shows_hint(app, window, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "asleep")
    assert run_until_done(app, window, "probe") == 1
    assert window.banner.kind == "fail" and "did not answer" in window.banner.detail.text()


def test_wait_for_wake_retries_until_target_answers(app, window, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "wake_on_3")
    window.wait_for_wake.setChecked(True)
    assert run_until_done(app, window, "flash") == 0
    assert len(calls(tmp_path)) == 3
    assert "3 attempts" in window.banner.detail.text()


def test_wait_for_wake_stops_on_a_real_failure(app, window, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "awake_fail")
    window.wait_for_wake.setChecked(True)
    assert run_until_done(app, window, "flash") == 1
    assert len(calls(tmp_path)) == 1                   # answered: no retry
    assert window.banner.kind == "fail"


def test_stop_sends_sigterm_and_cli_cleans_up(app, window, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "hang")
    done = {}
    window.runFinished.connect(lambda a, c: done.setdefault("code", c))
    window.start("probe")
    end = time.monotonic() + 10
    while "DPIDR" not in window.log_view.toPlainText() and time.monotonic() < end:
        app.processEvents(QtCore.QEventLoop.AllEvents, 50)
    window.stop()
    end = time.monotonic() + 10
    while "code" not in done and time.monotonic() < end:
        app.processEvents(QtCore.QEventLoop.AllEvents, 50)
    assert done.get("code") == 143
    assert "GPIO cleanup" in window.log_view.toPlainText()
    assert window.banner.title.text() == "Stopped"


def test_settings_survive_a_restart(app, window, tmp_path):
    window.mode_probe.setChecked(True)
    window.speed.setValue(2500)
    window.wait_for_wake.setChecked(True)
    window.save_settings()
    again = gui.MainWindow(cli=window.cli, settings=window.qsettings)
    assert again.mode_probe.isChecked() and again.speed.value() == 2500
    assert again.wait_for_wake.isChecked()
    assert again.fw_combo.currentText().endswith("app.hex")
    again.close()


# ---- log cleanup and settings (log folder, timeout, logs to keep)
def make_logs(folder, names):
    folder.mkdir(parents=True, exist_ok=True)
    for i, name in enumerate(names):
        p = folder / name
        p.write_text(name)
        os.utime(p, (1000 + i, 1000 + i))           # later in the list = newer


def test_prune_keeps_newest_run_logs_and_nothing_else(tmp_path):
    names = ["probe_20261201_100000.log", "flash_20261202_100000.log", "erase_20261203_100000.log",
             "reset_20261204_100000.log", "flash_20261205_100000.log"]
    make_logs(tmp_path, names)
    (tmp_path / "gpio-swd.cfg").write_text("adapter driver linuxgpiod\n")
    (tmp_path / "notes.log").write_text("mine")
    removed = gui.prune_logs(tmp_path, 2)
    assert sorted(p.name for p in removed) == sorted(names[:3])
    left = sorted(p.name for p in tmp_path.iterdir())
    assert left == sorted(names[3:] + ["gpio-swd.cfg", "notes.log"])


def test_prune_zero_keeps_all_and_missing_folder_is_fine(tmp_path):
    make_logs(tmp_path, ["flash_20261201_100000.log", "flash_20261202_100000.log"])
    assert gui.prune_logs(tmp_path, 0) == []
    assert len(list(tmp_path.iterdir())) == 2
    assert gui.prune_logs(tmp_path / "missing", 5) == []


def test_check_log_dir(tmp_path):
    assert gui.check_log_dir(str(tmp_path / "new" / "logs")) is None
    assert (tmp_path / "new" / "logs").is_dir()
    afile = tmp_path / "file"
    afile.write_text("x")
    assert "Can't create" in gui.check_log_dir(str(afile))
    assert "Choose" in gui.check_log_dir("  ")


def test_settings_dialog_validates_and_restores_defaults(app, tmp_path):
    afile = tmp_path / "file"
    afile.write_text("x")
    d = gui.SettingsDialog(None, str(afile), 60, 5)
    d.accept()
    assert d.result() != QtWidgets.QDialog.Accepted and not d.error.isHidden()
    d.restore_defaults()
    assert d.values() == (str(gui.DEFAULT_LOG_DIR), 180, 200)
    d.log_dir.setText(str(tmp_path / "logs"))
    d.accept()
    assert d.result() == QtWidgets.QDialog.Accepted
    d.close()


def test_new_settings_reach_the_cli_and_survive_a_restart(app, window, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "ok")
    logs = tmp_path / "other-logs"
    window.apply_settings(str(logs), 42, 3)
    assert str(logs) in window.statusBar().currentMessage()
    assert run_until_done(app, window, "probe") == 0
    args = calls(tmp_path)[0].split()
    assert args[args.index("--timeout") + 1] == "42"
    assert args[args.index("--log-dir") + 1] == str(logs)
    again = gui.MainWindow(cli=window.cli, settings=window.qsettings)
    assert (again.current().log_dir, again.current().timeout_s, again.current().keep_logs) == (str(logs), 42, 3)
    again.close()


def test_logs_are_pruned_after_a_run(app, window, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "ok")
    logs = tmp_path / "logs2"
    make_logs(logs, ["flash_20261201_10000%d.log" % i for i in range(6)])
    window.apply_settings(str(logs), 180, 4)         # applying prunes once already
    assert len(list(logs.glob("*.log"))) == 4
    make_logs(logs, ["flash_20261202_10000%d.log" % i for i in range(3)])
    assert run_until_done(app, window, "flash") == 0
    assert len(list(logs.glob("*.log"))) == 4


def test_wake_retry_keeps_only_the_log_of_the_answered_attempt(app, window, tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "wake_on_3_logs")
    logs = tmp_path / "wake-logs"
    window.apply_settings(str(logs), 180, 200)
    window.wait_for_wake.setChecked(True)
    assert run_until_done(app, window, "flash") == 0
    assert [p.name for p in logs.glob("*.log")] == ["flash_20261215_120003.log"]
    assert window.last_log.endswith("flash_20261215_120003.log") and window.last_log_btn.isEnabled()


# ---- erase: families never tested on a real chip are refused in the app
@pytest.mark.parametrize("mode, target, board, blocked", [
    ("gpio", "nrf54l", "", False),
    ("gpio", "nordic/nrf52", "", True),
    ("gpio", "nrf54l", "nordic/nrf5340-dk", False),   # GPIO mode ignores the board
    ("probe", "nrf54l", "nordic/nrf5340-dk", True),
    ("probe", "nordic/nrf91", "", True),
])
def test_untested_erase_is_refused(window, tmp_path, monkeypatch, mode, target, board, blocked):
    launched = []
    monkeypatch.setattr(window, "current", lambda: Settings(
        mode=mode, target=target, board=board, log_dir=str(tmp_path)))
    monkeypatch.setattr(window, "save_settings", lambda: None)
    monkeypatch.setattr(window, "_launch", lambda: launched.append(window.run_args))
    assert window.start("erase") is not blocked
    assert bool(launched) is not blocked
