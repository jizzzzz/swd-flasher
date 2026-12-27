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

    def args(self, target="nrf54l", board=None, dry_run=True, yes=False, untested=False):
        return argparse.Namespace(target=target, board=board, dry_run=dry_run, yes=yes,
                                  untested=untested,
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

    def test_untested_flag_does_not_replace_yes(self):
        code, out = self.planned(target="nordic/nrf52", dry_run=False, untested=True)
        self.assertEqual(code, 2)
        self.assertIn("refusing to erase without --yes", out)

    def test_untested_families_are_refused_without_the_flag(self):
        for target, label in (("nordic/nrf52", "nRF52"), ("nordic/nrf5340-dk", "nRF53"),
                              ("nordic/nrf91", "nRF91")):
            code, out = self.planned(target=target, dry_run=False, yes=True)
            self.assertEqual(code, 2, target)
            self.assertIn(f"the {label} erase has not been tested on a real chip", out)

    def test_erase_runs_when_allowed(self):
        for target, untested in (("nrf54l", False), ("nordic/nrf52", True),
                                 ("nordic/nrf53", True), ("nordic/nrf91", True)):
            with patch.object(flasher, "base_command", return_value=["openocd"]), \
                    patch.object(flasher, "run_openocd", return_value=0) as run, \
                    contextlib.redirect_stdout(io.StringIO()):
                code = flasher.command_erase(
                    self.args(target=target, dry_run=False, yes=True, untested=untested))
            self.assertEqual(code, 0, target)
            run.assert_called_once()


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


class ReadBackupTests(unittest.TestCase):
    def test_ihex_records_preserve_address_and_have_valid_checksums(self):
        encoded = flasher.binary_to_ihex(bytes(range(20)), 0x1FFF8).splitlines()
        self.assertEqual(encoded[-1], ":00000001FF")
        records = encoded[:-1]
        for line in records:
            raw = bytes.fromhex(line[1:])
            self.assertEqual(sum(raw) & 0xFF, 0)
        data_records = [line for line in records if line[7:9] == "00"]
        self.assertTrue(any(line[7:9] == "04" for line in records))
        self.assertEqual(data_records[0][3:7], "FFF8")

    def test_read_requires_explicit_size_for_non_nrf54l(self):
        args = argparse.Namespace(output="backup.bin", address="0x0", size=None,
            board=None, target="stm32f4", dry_run=False)
        with contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(flasher.command_read(args), 3)
        self.assertIn("--size is required", output.getvalue())

    def test_read_rejects_invalid_output_and_range(self):
        base = dict(output="backup.elf", address="0x0", size=16, board=None,
                    target="nrf54l", dry_run=False)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(flasher.command_read(argparse.Namespace(**base)), 3)
        base.update(output="backup.bin", address="0xFFFFFFF0", size=32)
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(flasher.command_read(argparse.Namespace(**base)), 3)

    def test_read_dry_run_does_not_call_openocd(self):
        with tempfile.TemporaryDirectory() as directory:
            args = argparse.Namespace(output=str(pathlib.Path(directory) / "backup.bin"),
                address="0x0", size=32, board=None, target="nrf54l", dry_run=True,
                gpio_swd=False, interface="jlink", speed=1000, serial=None,
                timeout=10, log_dir=directory)
            with patch.object(flasher, "base_command", return_value=["openocd"]), \
                    patch.object(flasher, "run_openocd") as run, \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(flasher.command_read(args), 0)
            run.assert_not_called()


    def _read_args(self, directory, output):
        return argparse.Namespace(
            output=str(output), address="0x0", size=4, board=None, target="nrf54l",
            dry_run=False, gpio_swd=False, interface="jlink", speed=1000,
            serial=None, timeout=10, log_dir=str(directory),
        )

    @staticmethod
    def _mock_dump(data, log_text=""):
        def run(command, timeout, log, args):
            dump_command = next(part for part in command if part.startswith("dump_image "))
            temporary = pathlib.Path(dump_command.split("{", 1)[1].split("}", 1)[0])
            temporary.write_bytes(data)
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text(log_text, encoding="utf-8")
            return 0
        return run

    def test_read_publishes_complete_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            output = pathlib.Path(directory) / "backup.bin"
            args = self._read_args(directory, output)
            with (
                patch.object(flasher, "base_command", return_value=["openocd"]),
                patch.object(flasher, "run_openocd", side_effect=self._mock_dump(bytes([1, 2, 3, 4]))),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(flasher.command_read(args), 0)
            self.assertEqual(output.read_bytes(), bytes([1, 2, 3, 4]))

    def test_incomplete_read_does_not_replace_existing_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            output = pathlib.Path(directory) / "backup.bin"
            output.write_bytes(b"previous")
            args = self._read_args(directory, output)
            with (
                patch.object(flasher, "base_command", return_value=["openocd"]),
                patch.object(flasher, "run_openocd", side_effect=self._mock_dump(bytes([1, 2]))),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(flasher.command_read(args), 1)
            self.assertEqual(output.read_bytes(), b"previous")

    def test_publish_failure_preserves_existing_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            output = pathlib.Path(directory) / "backup.bin"
            output.write_bytes(b"previous")
            args = self._read_args(directory, output)
            with (
                patch.object(flasher, "base_command", return_value=["openocd"]),
                patch.object(flasher, "run_openocd", side_effect=self._mock_dump(bytes([1, 2, 3, 4]))),
                patch.object(flasher.os, "replace", side_effect=OSError("simulated replace failure")),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                with self.assertRaises(OSError):
                    flasher.command_read(args)
            self.assertEqual(output.read_bytes(), b"previous")
            self.assertEqual(list(pathlib.Path(directory).glob(".backup.bin.*.tmp")), [])

    def test_protected_read_does_not_replace_existing_backup(self):
        with tempfile.TemporaryDirectory() as directory:
            output = pathlib.Path(directory) / "backup.bin"
            output.write_bytes(b"previous")
            args = self._read_args(directory, output)
            with (
                patch.object(flasher, "base_command", return_value=["openocd"]),
                patch.object(flasher, "run_openocd", side_effect=self._mock_dump(bytes([1, 2, 3, 4]), "APPROTECT enabled")),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(flasher.command_read(args), 1)
            self.assertEqual(output.read_bytes(), b"previous")

    def test_protection_words_in_the_file_name_do_not_fail_a_good_read(self):
        # run_openocd writes the command, with the output path in it, as the log's first line
        real = "Info : [nrf54l.cpu] Cortex-M33 r1p0 processor detected\ndumped 4 bytes in 0.01s\n"
        for name in ("before-approtect.bin", "read protected.hex"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as directory:
                output = pathlib.Path(directory) / name
                args = self._read_args(directory, output)

                def run(command, timeout, log, args):
                    header = " ".join(command) + "\n\n"
                    return self._mock_dump(bytes([1, 2, 3, 4]), header + real)(command, timeout, log, args)

                with (
                    patch.object(flasher, "base_command", return_value=["openocd"]),
                    patch.object(flasher, "run_openocd", side_effect=run),
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    self.assertEqual(flasher.command_read(args), 0)
                self.assertTrue(output.is_file())

    def test_protection_message_after_the_command_line_still_fails(self):
        with tempfile.TemporaryDirectory() as directory:
            output = pathlib.Path(directory) / "backup.bin"
            args = self._read_args(directory, output)
            log = "openocd -c init\n\nError: APPROTECT enabled\n"
            with (
                patch.object(flasher, "base_command", return_value=["openocd"]),
                patch.object(flasher, "run_openocd", side_effect=self._mock_dump(bytes(4), log)),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                self.assertEqual(flasher.command_read(args), 1)
            self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
