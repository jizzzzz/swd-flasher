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


class VersionTests(unittest.TestCase):
    def test_version_flag_prints_version_and_exits_zero(self):
        stdout = io.StringIO()
        with contextlib.redirect_stdout(stdout), self.assertRaises(SystemExit) as ctx:
            flasher.main(["--version"])
        self.assertEqual(ctx.exception.code, 0)
        self.assertEqual(stdout.getvalue().strip(), f"swd-flasher {flasher.__version__}")

    def test_check_prints_version_first(self):
        stdout = io.StringIO()
        with patch.object(flasher, "openocd_binary", return_value=None), \
                patch.object(flasher, "scripts_root", return_value=None), \
                patch.object(flasher, "usb_devices", return_value=[]), \
                patch.object(flasher, "udev_rules", return_value=[]), \
                contextlib.redirect_stdout(stdout):
            flasher.command_check(argparse.Namespace())
        first_line = stdout.getvalue().splitlines()[0]
        self.assertEqual(first_line, f"swd-flasher {flasher.__version__}")


if __name__ == "__main__":
    unittest.main()
