"""Exercise process shutdown and GPIO cleanup without accessing hardware."""
import argparse
import contextlib
import io
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import swd_flasher as flasher


class CleanupTests(unittest.TestCase):
    def exercise(self, child, expected, timeout=3, cleanup_error=False, gpio=True):
        args = argparse.Namespace(gpio_swd=gpio, swclk=11, swdio=10, srst=25)
        calls = []
        with tempfile.TemporaryDirectory() as directory:
            pidfile = pathlib.Path(directory) / "pid"
            script = f"import os, signal, time; open({str(pidfile)!r}, 'w').write(str(os.getpid())); " + child

            def gpio_run(command, **kwargs):
                if "--help" in command:
                    return subprocess.CompletedProcess(command, 0, "--chip", "")
                # Cleanup must happen only after the child has been reaped.
                with self.assertRaises(ProcessLookupError):
                    os.kill(int(pidfile.read_text()), 0)
                calls.append(command)
                return subprocess.CompletedProcess(command, int(cleanup_error), "0 0 1", "busy" if cleanup_error else "")

            with patch.object(flasher, "find_program", return_value="gpioget"), \
                    patch.object(flasher.subprocess, "run", side_effect=gpio_run), \
                    contextlib.redirect_stdout(io.StringIO()):
                result = flasher.run_openocd(
                    [sys.executable, "-c", script], timeout,
                    pathlib.Path(directory) / "test.log", args,
                )
            self.assertEqual(result, expected)
            self.assertEqual(calls, [["gpioget", "--bias=disable", "--chip", "0", "11", "10", "25"]] if gpio else [])

    def test_success(self):
        self.exercise("print('done')", 0)

    def test_failure(self):
        self.exercise("raise SystemExit(7)", 7)

    def test_silent_timeout_and_kill(self):
        self.exercise("signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(30)", 124, timeout=0.3)

    def test_ctrl_c(self):
        self.exercise("os.kill(os.getppid(), signal.SIGINT); time.sleep(30)", 130)

    def test_sigterm(self):
        self.exercise("os.kill(os.getppid(), signal.SIGTERM); time.sleep(30)", 143)

    def test_cleanup_failure_is_reported(self):
        self.exercise("pass", 1, cleanup_error=True)

    def test_usb_does_not_touch_gpio(self):
        self.exercise("pass", 0, gpio=False)

    def test_installed_v1_command(self):
        args = argparse.Namespace(gpio_swd=True, swclk=8, swdio=9, srst=None)
        result = subprocess.CompletedProcess([], 0, "Usage: gpioget [OPTIONS] <chip> <offset>", "")
        with patch.object(flasher, "find_program", return_value="gpioget"), \
                patch.object(flasher.subprocess, "run", return_value=result):
            self.assertEqual(flasher.gpio_cleanup_command(args),
                             ["gpioget", "--bias=disable", "0", "8", "9"])


class EraseTests(unittest.TestCase):
    """Each Nordic family gets its own CTRL-AP sequence; other targets are refused."""

    def args(self, target="nrf54l", board=None, dry_run=True, yes=False):
        return argparse.Namespace(target=target, board=board, dry_run=dry_run, yes=yes,
                                  gpio_swd=False, log_dir=tempfile.gettempdir(), timeout=60)

    def planned(self, **kwargs):
        out = io.StringIO()
        with patch.object(flasher, "base_command", return_value=["openocd"]), \
                patch.object(flasher, "run_openocd") as run, contextlib.redirect_stdout(out):
            code = flasher.command_erase(self.args(**kwargs))
        run.assert_not_called()
        return code, out.getvalue()

    def calls(self, command):
        return [command[i + 1] for i, part in enumerate(command[:-1])
                if part == "-c" and not command[i + 1].startswith("proc ")]

    def test_family_from_target_and_board_names(self):
        cases = {"nrf54l": "nrf54l", "nordic/nrf54l15-dk": "nrf54l", "nordic/nrf52": "nrf52",
                 "nordic/nrf52-dk": "nrf52", "nordic/nrf53": "nrf53", "nordic/nrf5340-dk": "nrf53",
                 "nordic/nrf91": "nrf91", "nordic/nrf9160-dk": "nrf91", "nordic/nrf51": None,
                 "stm32f4x": None, None: None}
        for name, family in cases.items():
            self.assertEqual(flasher.erase_family(name), family, name)

    def test_commands_per_family(self):
        expected = {
            "nrf54l": ["init", "swd_flasher_nrf54l_erase"],
            "nrf52": ["init", "swd_flasher_ctrl_ap_erase 1 0x02880000 {nRF52}"],
            "nrf53": ["init", "swd_flasher_ctrl_ap_erase 3 0x12880000 {nRF53 network core}",
                      "swd_flasher_ctrl_ap_erase 2 0x12880000 {nRF53 application core}"],
            "nrf91": ["init", "swd_flasher_ctrl_ap_erase 4 0x12880000 {nRF91}"],
        }
        for family, calls in expected.items():
            self.assertEqual(self.calls(flasher.erase_commands(family)), calls, family)

    def test_dry_run_prints_plan_for_each_family(self):
        for target, call in (("nordic/nrf52", "1 0x02880000"), ("nordic/nrf91", "4 0x12880000")):
            code, out = self.planned(target=target)
            self.assertEqual(code, 0)
            self.assertIn(f"swd_flasher_ctrl_ap_erase {call}", out)
            self.assertIn("dry-run: not erasing", out)
        code, out = self.planned(target="nrf54l", board="nordic/nrf5340-dk")
        self.assertIn("swd_flasher_ctrl_ap_erase 3 0x12880000", out)

    def test_unknown_target_is_refused(self):
        code, out = self.planned(target="nordic/nrf51")
        self.assertEqual(code, 2)
        self.assertIn("erase supports nRF54L, nRF52, nRF53 and nRF91", out)

    def test_needs_yes(self):
        code, out = self.planned(target="nordic/nrf53", dry_run=False, yes=False)
        self.assertEqual(code, 2)
        self.assertIn("refusing to erase without --yes", out)


FAKE_CTRL_AP = """
set ::writes {}
set ::reads 0
proc target {args} {return fake}
proc fake {args} {return fakedap}
proc poll {args} {}
proc sleep {args} {}
proc fakedap {cmd ap reg {val ""}} {
  if {$val ne ""} {lappend ::writes "$ap:$reg=$val"; return}
  if {$reg == 0xfc} {return $::idr}
  if {$reg == 8} {incr ::reads; if {$::reads >= $::busy_reads} {return 0} {return 1}}
  return 0
}
"""


@unittest.skipUnless(flasher.find_program("openocd"), "needs openocd for its Tcl interpreter")
class CtrlApScriptTests(unittest.TestCase):
    """Run the generated proc in OpenOCD's Tcl against a simulated CTRL-AP (no hardware)."""

    def run_proc(self, idr, busy_reads):
        with tempfile.TemporaryDirectory() as directory:
            fake = pathlib.Path(directory) / "fake.tcl"
            fake.write_text(FAKE_CTRL_AP, encoding="ascii")
            result = subprocess.run(
                ["openocd", "-f", str(fake), "-c", f"set ::idr {idr}; set ::busy_reads {busy_reads}",
                 "-c", flasher.ctrl_ap_erase_script(),
                 "-c", "swd_flasher_ctrl_ap_erase 4 0x12880000 {nRF91}",
                 "-c", "puts \"writes: $::writes\"", "-c", "shutdown"],
                capture_output=True, text=True, timeout=30, check=False)
        return result.returncode, result.stdout + result.stderr

    def test_erase_sequence(self):
        code, out = self.run_proc("0x12880000", 3)
        self.assertEqual(code, 0, out)
        self.assertIn("nRF91 ERASEALL completed", out)
        self.assertIn("writes: 4:4=0 4:4=1 4:0=1 4:0=0 4:4=0", out)

    def test_wrong_ap_fails(self):
        code, out = self.run_proc("0x02880000", 3)
        self.assertNotEqual(code, 0)
        self.assertIn("CTRL-AP not found at AP 4", out)

    def test_stuck_erase_times_out(self):
        code, out = self.run_proc("0x12880000", 10**6)
        self.assertNotEqual(code, 0)
        self.assertIn("timeout waiting for nRF91 erase", out)


if __name__ == "__main__":
    unittest.main()
