#!/usr/bin/env python3
"""Flash firmware to an nRF54L15 (or other SWD target) with OpenOCD.

Commands:
    swd_flasher.py check
    swd_flasher.py list
    swd_flasher.py probe
    swd_flasher.py erase --yes
    swd_flasher.py flash firmware.hex --yes
    swd_flasher.py flash app.bin --address 0x0 --yes
    swd_flasher.py reset
    swd_flasher.py read backup.bin --gpio-swd

The tool is deliberately conservative: `flash` refuses to run without --yes,
probe only halts/identifies the core, and every failure prints a hint.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import os
import pathlib
import platform
import re
import selectors
import shutil
import signal
import subprocess
import sys
import tempfile
import time

__version__ = "0.2.0"

DEFAULT_INTERFACE = "jlink"
DEFAULT_TARGET = "nrf54l"
DEFAULT_SPEED_KHZ = 1000
DEFAULT_TIMEOUT_S = 180.0
DEFAULT_LOG_DIR = pathlib.Path(os.environ.get("XDG_STATE_HOME", pathlib.Path.home() / ".local" / "state")) / "swd-flasher" / "logs"

PROBE_VIDS = {
    "1366": "SEGGER J-Link",
    "1915": "Nordic Semiconductor",
    "0d28": "CMSIS-DAP / DAPLink",
    "03eb": "Atmel CMSIS-DAP",
    "1209": "generic CMSIS-DAP",
}

FIRMWARE_SUFFIXES = {".hex", ".elf", ".bin"}


def find_program(name: str) -> str | None:
    return shutil.which(name)


def openocd_binary() -> str | None:
    for candidate in ("openocd", "/usr/bin/openocd", "/usr/local/bin/openocd"):
        path = shutil.which(candidate) if "/" not in candidate else candidate
        if path and pathlib.Path(path).exists():
            return path
    return None


def scripts_root() -> pathlib.Path | None:
    candidates = [
        pathlib.Path("/usr/local/share/openocd/scripts"),
        pathlib.Path("/usr/share/openocd/scripts"),
        pathlib.Path("/opt/openocd/share/openocd/scripts"),
    ]
    for candidate in candidates:
        if (candidate / "target").is_dir() and (candidate / "interface").is_dir():
            return candidate
    return None


def resolve_config(root: pathlib.Path, kind: str, value: str) -> pathlib.Path:
    path = pathlib.Path(value).expanduser()
    if path.is_file():
        return path

    name = value if value.endswith(".cfg") else f"{value}.cfg"
    for candidate in (root / kind / name, root / kind / "nordic" / name):
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        f"no {kind} config named {value!r} under {root / kind}"
    )


def usb_devices() -> list[str]:
    lsusb = find_program("lsusb")
    if not lsusb:
        return []
    try:
        output = subprocess.run(
            [lsusb], capture_output=True, text=True, timeout=10, check=False
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [line.strip() for line in output.splitlines() if line.strip()]


def probes() -> list[str]:
    found = []
    for line in usb_devices():
        for vid, label in PROBE_VIDS.items():
            if f"ID {vid}:" in line.lower():
                found.append(f"{label}: {line}")
                break
    return found


def udev_rules() -> list[str]:
    hits: list[str] = []
    for directory in ("/etc/udev/rules.d", "/usr/lib/udev/rules.d"):
        base = pathlib.Path(directory)
        if not base.is_dir():
            continue
        for pattern in ("*jlink*", "*openocd*", "*segger*", "*nordic*"):
            hits.extend(str(path) for path in sorted(base.glob(pattern)))
    return sorted(set(hits))


def openocd_version(binary: str) -> str:
    try:
        result = subprocess.run(
            [binary, "--version"], capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.SubprocessError) as error:
        return f"error: {error}"
    output = (result.stdout or "") + (result.stderr or "")
    return output.splitlines()[0].strip() if output.strip() else "unknown"


def header_gpiochip() -> str:
    """Number of the gpiochip that drives the 40-pin header (Pi 5: "pinctrl-rp1").

    Kernels renumber gpiochips (it was 0, it is 15 on 6.12.115), so look it up by label
    instead of assuming 0. Falls back to 0 when it cannot be identified.
    """
    try:
        out = subprocess.run(["gpiodetect"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        out = ""
    for line in out.splitlines():
        if "[pinctrl-rp1]" in line or "[pinctrl-bcm2835]" in line or "[pinctrl-bcm2711]" in line:
            return line.split()[0].replace("gpiochip", "")
    return "0"


def write_gpio_config(args: argparse.Namespace) -> pathlib.Path:
    chip = header_gpiochip()
    lines = [
        "adapter driver linuxgpiod",
        f"adapter gpio swclk {args.swclk} -chip {chip}",
        f"adapter gpio swdio {args.swdio} -chip {chip}",
    ]
    if args.srst is not None:
        lines.append(f"adapter gpio srst {args.srst} -chip {chip}")
    lines.append("transport select swd")
    path = pathlib.Path(args.log_dir) / "gpio-swd.cfg"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="ascii")
    return path


def base_command(args: argparse.Namespace) -> list[str]:
    binary = openocd_binary()
    if not binary:
        raise SystemExit("openocd is not installed (apt install openocd)")
    root = scripts_root()
    if not root:
        raise SystemExit("OpenOCD scripts directory not found")

    command = [binary]
    if args.gpio_swd:
        if args.board:
            raise SystemExit("--gpio-swd cannot be combined with --board")
        command += ["-f", str(write_gpio_config(args))]
        command += ["-f", str(resolve_config(root, "target", args.target))]
    elif args.board:
        command += ["-f", str(resolve_config(root, "board", args.board))]
    else:
        command += ["-f", str(resolve_config(root, "interface", args.interface))]
        command += ["-f", str(resolve_config(root, "target", args.target))]

    if "nrf54l" in str(args.board or args.target):
        command += [
            "-c",
            "flash bank nrf54l.nvm nrf54 0x00000000 0 0 0 nrf54l.cpu",
        ]
    if getattr(args, "serial", None):
        command += ["-c", f"adapter serial {args.serial}"]
    if not args.gpio_swd:
        command += ["-c", f"adapter speed {args.speed}"]
    return command


def gpio_cleanup_command(args: argparse.Namespace | None) -> list[str] | None:
    if args is None or not args.gpio_swd:
        return None
    binary = find_program("gpioget")
    if not binary:
        raise OSError("GPIO cleanup requires gpioget (install the gpiod package)")
    help_result = subprocess.run(
        [binary, "--help"], capture_output=True, text=True, timeout=5, check=True
    )
    pins = [str(args.swclk), str(args.swdio)]
    if args.srst is not None:
        pins.append(str(args.srst))
    # gpioget requests inputs; v2 uses an explicit chip option.
    number = header_gpiochip()
    chip = ["--chip", number] if "--chip" in help_result.stdout else [number]
    return [binary, "--bias=disable", *chip, *pins]


def run_openocd(
    command: list[str], timeout: float, log_path: pathlib.Path,
    args: argparse.Namespace | None = None,
) -> int:
    try:
        cleanup = gpio_cleanup_command(args)
    except (OSError, subprocess.SubprocessError) as error:
        print(f"ERROR: cannot prepare GPIO cleanup: {error}")
        return 126
    log_path.parent.mkdir(parents=True, exist_ok=True)
    print("running:", " ".join(command))
    started = time.monotonic()
    process = None
    code = 126

    class TerminationRequested(Exception):
        pass

    def terminated(signum, frame):
        # selectors retries InterruptedError, so use a distinct exception.
        raise TerminationRequested()

    previous_term = signal.signal(signal.SIGTERM, terminated)
    try:
        with log_path.open("w", encoding="utf-8") as log:
            log.write(" ".join(command) + "\n\n")
            log.flush()
            process = subprocess.Popen(
                command,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                assert process.stdout is not None
                # Bound the whole run, including a silent or stalled child.
                with selectors.DefaultSelector() as selector:
                    selector.register(process.stdout, selectors.EVENT_READ)
                    while selector.get_map():
                        remaining = timeout - (time.monotonic() - started)
                        if remaining <= 0:
                            raise subprocess.TimeoutExpired(command, timeout)
                        for key, _ in selector.select(remaining):
                            chunk = os.read(key.fd, 4096)
                            if not chunk:
                                selector.unregister(key.fileobj)
                                break
                            output = chunk.decode("utf-8", errors="replace")
                            sys.stdout.write(output)
                            log.write(output)
                code = process.wait(timeout=max(0, timeout - (time.monotonic() - started)))
            except subprocess.TimeoutExpired:
                print(f"\nERROR: OpenOCD timed out after {timeout:.0f}s")
                log.write(f"\nTIMEOUT after {timeout:.0f}s\n")
                code = 124
    except KeyboardInterrupt:
        print("\nInterrupted; stopping OpenOCD")
        code = 130
    except TerminationRequested:
        print("\nTermination requested; stopping OpenOCD")
        code = 143
    except OSError as error:
        print(f"ERROR: could not run OpenOCD: {error}")
        code = 126
    finally:
        # Finish stopping the child before touching any of its GPIO lines.
        previous_int = signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        try:
            if process is not None:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                if process.stdout is not None:
                    process.stdout.close()
                if cleanup:
                    try:
                        result = subprocess.run(
                            cleanup, capture_output=True, text=True, timeout=5, check=False
                        )
                        if result.returncode:
                            raise OSError(result.stderr.strip() or "gpioget failed")
                        print("GPIO cleanup: SWD pins (and configured reset) set to inputs, pulls disabled")
                    except (OSError, subprocess.SubprocessError) as error:
                        print(f"ERROR: GPIO cleanup failed: {error}")
                        if code == 0:
                            code = 1
        finally:
            signal.signal(signal.SIGINT, previous_int)
            signal.signal(signal.SIGTERM, previous_term)

    elapsed = time.monotonic() - started
    print(f"\nOpenOCD exit code {code} after {elapsed:.1f}s (log: {log_path})")
    return code


def hint_for_failure(output_path: pathlib.Path) -> None:
    try:
        text = output_path.read_text(encoding="utf-8", errors="replace").lower()
    except OSError:
        return
    print("\nHints:")
    if "permission denied" in text or "libusb" in text and "access" in text:
        print("  - USB permission problem: add udev rules and re-plug the probe,")
        print("    or run: sudo usermod -aG plugdev $USER  (then log out/in)")
    if "no j-link" in text or "cannot find" in text or "no device" in text:
        print("  - probe not detected: check DEBUG USB port, cable, and power")
    if "unable to find a matching" in text or "expected-id" in text:
        print("  - wrong target config: use --board nrf54l15-dk or --target nrf54l")
    if "target not examined" in text or "not halted" in text:
        print("  - target not responding: check SWDIO/SWCLK/GND/VTref and target power")


def file_summary(path: pathlib.Path) -> str:
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    return f"{path.name}: {path.stat().st_size} bytes, sha256 {digest[:16]}..."


def command_check(args: argparse.Namespace) -> int:
    print(f"swd-flasher {__version__}")
    print("=== host ===")
    print(f"  os:   {platform.system()} {platform.release()}")
    print(f"  arch: {platform.machine()}")
    print(f"  python: {platform.python_version()}")

    print("=== tools ===")
    binary = openocd_binary()
    print(f"  openocd: {binary or 'not installed'}")
    if binary:
        print(f"           {openocd_version(binary)}")
    for tool in ("pyocd", "JLinkExe", "nrfutil", "st-flash"):
        print(f"  {tool}: {find_program(tool) or 'not installed'}")

    print("=== configs ===")
    root = scripts_root()
    print(f"  scripts: {root or 'not found'}")
    if root:
        for kind, name in (("target", "nordic/nrf54l"), ("board", "nordic/nrf54l15-dk")):
            candidate = root / kind / f"{name}.cfg"
            print(f"  {kind}/{name}.cfg: {'yes' if candidate.is_file() else 'no'}")

    print("=== usb ===")
    devices = usb_devices()
    if not devices:
        print("  lsusb not available")
    for line in devices:
        print(f"  {line}")
    found = probes()
    print(f"  probes: {len(found)}")
    for line in found:
        print(f"    {line}")

    print("=== permissions ===")
    rules = udev_rules()
    print(f"  udev rules: {', '.join(rules) if rules else 'none found'}")
    print(f"  /dev/bus/usb: {'present' if pathlib.Path('/dev/bus/usb').exists() else 'missing'}")
    print(f"  user: {platform.node()}")
    return 0 if binary and root else 1


def command_list(args: argparse.Namespace) -> int:
    root = scripts_root()
    if not root:
        print("OpenOCD scripts directory not found")
        return 1
    print("targets (nordic):")
    for path in sorted((root / "target" / "nordic").glob("*.cfg")):
        print(f"  {path.stem}")
    print("boards (nordic):")
    for path in sorted((root / "board" / "nordic").glob("*.cfg")):
        print(f"  {path.stem}")
    return 0


def command_probe(args: argparse.Namespace) -> int:
    command = base_command(args) + [
        "-c",
        "init",
        "-c",
        "targets",
        "-c",
        "shutdown",
    ]
    log = pathlib.Path(args.log_dir) / f"probe_{dt.datetime.now():%Y%m%d_%H%M%S}.log"
    code = run_openocd(command, args.timeout, log, args)
    if code != 0:
        hint_for_failure(log)
    return code


def command_reset(args: argparse.Namespace) -> int:
    command = base_command(args) + ["-c", "init", "-c", "reset run", "-c", "shutdown"]
    log = pathlib.Path(args.log_dir) / f"reset_{dt.datetime.now():%Y%m%d_%H%M%S}.log"
    code = run_openocd(command, args.timeout, log, args)
    if code != 0:
        hint_for_failure(log)
    return code


def nrf54l_erase_script() -> str:
    """Return the nRF54L CTRL-AP ERASEALL procedure."""
    return (
        "proc swd_flasher_nrf54l_erase {} {"
        " set target [target current];"
        " set dap [$target cget -dap];"
        " set idr [$dap apreg 2 0xfc];"
        " if {$idr != 0x32880000} {error \"nRF54L CTRL-AP not found (IDR: $idr)\"};"
        " poll off;"
        " $dap apreg 2 4 0; $dap apreg 2 4 1;"
        " set busy 0;"
        " for {set i 0} {$i < 400} {incr i} {"
        "   set status [$dap apreg 2 8];"
        "   if {$status == 2} {set busy 1; break};"
        "   if {$status == 3} {error \"nRF54L erase failed\"};"
        "   sleep 100"
        " };"
        " if {!$busy} {error \"timeout waiting for nRF54L erase to start\"};"
        " set ready 0;"
        " for {set i 0} {$i < 400} {incr i} {"
        "   set status [$dap apreg 2 8];"
        "   if {$status == 1} {set ready 1; break};"
        "   if {$status == 3} {error \"nRF54L erase failed\"};"
        "   sleep 100"
        " };"
        " if {!$ready} {error \"timeout waiting for nRF54L erase completion\"};"
        " $dap apreg 2 0 2; sleep 10; $dap apreg 2 0 0;"
        " $dap apreg 2 4 0; echo \"nRF54L ERASEALL completed\""
        "}"
    )


# CTRL-AP mass erase for the older Nordic families: (AP index, expected IDR, label).
# The register sequence matches OpenOCD's nrf52_recover/nrf53_recover/nrf91_recover,
# but those only echo "Error" and return, so OpenOCD exits 0 even when the erase
# failed. These procs raise instead, so a failed erase gives a non-zero exit code.
CTRL_AP_ERASE = {
    "nrf52": [(1, 0x02880000, "nRF52")],
    # Network core first, then the application core (both CTRL-APs).
    "nrf53": [(3, 0x12880000, "nRF53 network core"), (2, 0x12880000, "nRF53 application core")],
    "nrf91": [(4, 0x12880000, "nRF91")],
}

# Families whose erase has never run on a real chip: these need --untested as well as --yes.
# Remove a family here (and in the README) once a hardware test has been reported.
UNTESTED_ERASE = {"nrf52": "nRF52", "nrf53": "nRF53", "nrf91": "nRF91"}

ERASE_RESULT = {
    "nrf54l": "RRAM, UICR and SICR erased",
    "nrf52": "flash, UICR and RAM erased",
    "nrf53": "application and network core flash, UICR and RAM erased",
    "nrf91": "application flash, UICR and RAM erased (modem firmware is not touched)",
}


def erase_family(name: str | None) -> str | None:
    """Return the erase family for a target or board config name, or None."""
    match = re.search(r"nrf(54l|52|53|91)", str(name or "").lower())
    return f"nrf{match.group(1)}" if match else None


def ctrl_ap_erase_script() -> str:
    """Return a CTRL-AP ERASEALL proc for nRF52, nRF53 and nRF91 (ERASEALLSTATUS 0 = done)."""
    return (
        "proc swd_flasher_ctrl_ap_erase {ap expected label} {"
        " set target [target current];"
        " set dap [$target cget -dap];"
        " set idr [$dap apreg $ap 0xfc];"
        " if {$idr != $expected} {error \"$label CTRL-AP not found at AP $ap (IDR: $idr)\"};"
        " poll off;"
        " $dap apreg $ap 4 0; $dap apreg $ap 4 1;"
        " set done 0;"
        " for {set i 0} {$i < 300} {incr i} {"
        "   sleep 100;"
        "   if {[$dap apreg $ap 8] == 0} {set done 1; break}"
        " };"
        " if {!$done} {error \"timeout waiting for $label erase\"};"
        " $dap apreg $ap 0 1; sleep 10; $dap apreg $ap 0 0;"
        " $dap apreg $ap 4 0; echo \"$label ERASEALL completed\""
        "}"
    )


def erase_commands(family: str) -> list[str]:
    """Return the OpenOCD -c arguments that erase one family."""
    if family == "nrf54l":
        return ["-c", nrf54l_erase_script(), "-c", "init", "-c", "swd_flasher_nrf54l_erase"]
    command = ["-c", ctrl_ap_erase_script(), "-c", "init"]
    for ap, idr, label in CTRL_AP_ERASE[family]:
        command += ["-c", f"swd_flasher_ctrl_ap_erase {ap} {idr:#010x} {{{label}}}"]
    return command


def command_erase(args: argparse.Namespace) -> int:
    family = erase_family(args.board or args.target)
    if family is None:
        print("ERROR: erase supports nRF54L, nRF52, nRF53 and nRF91 targets only")
        return 2

    command = base_command(args) + erase_commands(family) + ["-c", "shutdown"]
    print("planned:", " ".join(command))
    if args.dry_run:
        print("dry-run: not erasing")
        return 0
    if not args.yes:
        print("ERROR: refusing to erase without --yes")
        return 2
    if family in UNTESTED_ERASE and not args.untested:
        print(f"ERROR: the {UNTESTED_ERASE[family]} erase has not been tested on a real chip yet; "
              "add --untested to run it anyway")
        return 2

    log = pathlib.Path(args.log_dir) / f"erase_{dt.datetime.now():%Y%m%d_%H%M%S}.log"
    code = run_openocd(command, args.timeout, log, args)
    if code != 0:
        hint_for_failure(log)
    else:
        print(f"erase: OK ({ERASE_RESULT[family]})")
    return code


def command_flash(args: argparse.Namespace) -> int:
    firmware = pathlib.Path(args.firmware).expanduser()
    if not firmware.is_file():
        print(f"ERROR: firmware not found: {firmware}")
        return 3
    suffix = firmware.suffix.lower()
    if suffix not in FIRMWARE_SUFFIXES:
        print(f"ERROR: unsupported file type {suffix!r}; use .hex, .elf or .bin")
        if suffix == ".uf2":
            print("       UF2 must be converted to .hex/.bin first")
        return 3
    if suffix == ".bin" and not args.address:
        print("ERROR: a raw .bin needs --address (e.g. --address 0x0)")
        return 3

    print(file_summary(firmware))
    program = f"program {{{firmware.resolve()}}}"
    if args.address:
        program += f" {args.address}"
    if args.verify:
        program += " verify"
    if args.reset:
        program += " reset"
    program += " exit"

    command = base_command(args) + ["-c", "init", "-c", program]
    print("planned:", " ".join(command))
    if args.dry_run:
        print("dry-run: not flashing")
        return 0
    if not args.yes:
        print("ERROR: refusing to flash without --yes")
        return 2

    log = pathlib.Path(args.log_dir) / f"flash_{dt.datetime.now():%Y%m%d_%H%M%S}.log"
    code = run_openocd(command, args.timeout, log, args)
    if code != 0:
        hint_for_failure(log)
    else:
        print("flash: OK")
    return code


def binary_to_ihex(data: bytes, address: int) -> str:
    """Encode a contiguous memory dump as Intel HEX with 32-bit addresses."""
    lines = []
    upper = None
    for offset in range(0, len(data), 16):
        absolute = address + offset
        new_upper = (absolute >> 16) & 0xFFFF
        if new_upper != upper:
            payload = new_upper.to_bytes(2, "big")
            record = bytes((2, 0, 0, 4)) + payload
            checksum = (-sum(record)) & 0xFF
            lines.append(":" + (record + bytes((checksum,))).hex().upper())
            upper = new_upper
        chunk = data[offset:offset + 16]
        low = absolute & 0xFFFF
        record = bytes((len(chunk), (low >> 8) & 0xFF, low & 0xFF, 0)) + chunk
        checksum = (-sum(record)) & 0xFF
        lines.append(":" + (record + bytes((checksum,))).hex().upper())
    lines.append(":00000001FF")
    return "\n".join(lines) + "\n"


def command_read(args: argparse.Namespace) -> int:
    """Read target memory without erasing, unlocking or programming the target."""
    output = pathlib.Path(args.output).expanduser()
    suffix = output.suffix.lower()
    if suffix not in {".bin", ".hex"}:
        print("ERROR: backup output must end in .bin or .hex")
        return 3
    try:
        address = int(args.address, 0)
    except (TypeError, ValueError):
        print(f"ERROR: invalid read address: {args.address!r}")
        return 3
    if address < 0 or address > 0xFFFFFFFF:
        print("ERROR: read address must be between 0 and 0xFFFFFFFF")
        return 3

    size = args.size
    if size is None:
        if "nrf54l" not in str(args.board or args.target).lower():
            print("ERROR: --size is required unless the selected target is nRF54L")
            return 3
        size = 0x17D000
    if size <= 0:
        print("ERROR: read size must be greater than zero")
        return 3
    if address + size > 0x100000000:
        print("ERROR: read range exceeds the 32-bit address space")
        return 3
    if any(char in str(output.resolve()) for char in "{}\r\n"):
        print("ERROR: output path cannot contain braces or newline characters")
        return 3
    if not output.parent.is_dir():
        print(f"ERROR: output directory does not exist: {output.parent}")
        return 3

    temporary = None
    if args.dry_run:
        temporary = output.with_name(output.name + ".read-tmp.bin")
    else:
        fd, name = tempfile.mkstemp(prefix=f".{output.name}.", suffix=".bin",
                                    dir=str(output.parent))
        os.close(fd)
        os.unlink(name)
        temporary = pathlib.Path(name)

    dump = f"dump_image {{{temporary.resolve()}}} 0x{address:X} 0x{size:X}"
    command = base_command(args) + ["-c", "init", "-c", "halt", "-c", dump, "-c", "shutdown"]
    print(f"planned: read 0x{address:X}..0x{address + size - 1:X} ({size} bytes)")
    print("planned:", " ".join(command))
    if args.dry_run:
        print("dry-run: target was not accessed")
        return 0

    log = pathlib.Path(args.log_dir) / f"read_{dt.datetime.now():%Y%m%d_%H%M%S}.log"
    publish_temporary = None
    try:
        code = run_openocd(command, args.timeout, log, args)
        if code != 0:
            hint_for_failure(log)
            return code
        try:
            data = temporary.read_bytes()
        except OSError as error:
            print(f"ERROR: OpenOCD did not produce a readable backup: {error}")
            return 1
        if len(data) != size:
            print(f"ERROR: incomplete read: expected {size} bytes, got {len(data)}; backup discarded")
            return 1
        try:
            log_text = log.read_text(encoding="utf-8", errors="replace").lower()
        except OSError:
            log_text = ""
        # The log opens with the command itself: a backup named "before-approtect.bin" is not an error.
        log_text = log_text.replace(" ".join(command).lower(), "", 1)
        protected_markers = (
            "approtect", "access port protection", "read protected",
            "cannot read memory", "failed to read memory", "error reading memory",
        )
        if any(marker in log_text for marker in protected_markers):
            print("ERROR: target memory is protected or unreadable (APPROTECT may be enabled); no backup saved")
            return 1
        # Publish from a same-directory staging file so a write failure or
        # interrupted process cannot truncate an existing backup.
        fd, publish_name = tempfile.mkstemp(
            prefix=f".{output.name}.", suffix=".tmp", dir=str(output.parent)
        )
        publish_temporary = pathlib.Path(publish_name)
        payload = binary_to_ihex(data, address).encode("ascii") if suffix == ".hex" else data
        with os.fdopen(fd, "wb") as staged:
            staged.write(payload)
            staged.flush()
            os.fsync(staged.fileno())
        os.replace(publish_temporary, output)
        publish_temporary = None
        print(file_summary(output))
        print(f"read: OK ({size} bytes from 0x{address:X})")
        return 0
    finally:
        for path in (temporary, publish_temporary):
            if path is None:
                continue
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass


def add_common(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--board", help="OpenOCD board config (e.g. nrf54l15-dk)")
    parser.add_argument(
        "--interface",
        default=DEFAULT_INTERFACE,
        help=f"OpenOCD interface config (default {DEFAULT_INTERFACE})",
    )
    parser.add_argument(
        "--target",
        default=DEFAULT_TARGET,
        help=f"OpenOCD target config (default {DEFAULT_TARGET})",
    )
    parser.add_argument(
        "--gpio-swd",
        action="store_true",
        help="bit-bang SWD on Raspberry Pi GPIO (no J-Link)",
    )
    parser.add_argument("--swclk", type=int, default=11, help="Pi GPIO for SWCLK")
    parser.add_argument("--swdio", type=int, default=10, help="Pi GPIO for SWDIO")
    parser.add_argument("--srst", type=int, default=None, help="Pi GPIO for nRESET")
    parser.add_argument("--serial", help="J-Link serial number if several are attached")
    parser.add_argument(
        "--speed", type=int, default=DEFAULT_SPEED_KHZ, help="adapter speed in kHz"
    )
    parser.add_argument(
        "--timeout", type=float, default=DEFAULT_TIMEOUT_S, help="seconds"
    )
    parser.add_argument("--log-dir", default=str(DEFAULT_LOG_DIR), help="where to write OpenOCD logs")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Flash nRF54L15 / SWD firmware with OpenOCD"
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"swd-flasher {__version__}",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    subparsers.add_parser("check", help="host, tool, config, USB and permission report")
    subparsers.add_parser("list", help="list installed Nordic target/board configs")

    probe_parser = subparsers.add_parser("probe", help="identify the target (no flashing)")
    add_common(probe_parser)
    probe_parser.set_defaults(func=command_probe)

    reset_parser = subparsers.add_parser("reset", help="reset-and-run the target")
    add_common(reset_parser)
    reset_parser.set_defaults(func=command_reset)

    erase_parser = subparsers.add_parser(
        "erase", help="mass erase and unlock an nRF54L, nRF52, nRF53 or nRF91"
    )
    erase_parser.add_argument("--yes", action="store_true", help="confirm erase")
    erase_parser.add_argument("--dry-run", action="store_true", help="print command only")
    erase_parser.add_argument("--untested", action="store_true",
                              help="allow the nRF52, nRF53 and nRF91 erase, not yet tested on a real chip")
    add_common(erase_parser)
    erase_parser.set_defaults(func=command_erase)

    read_parser = subparsers.add_parser("read", help="read target memory to a .bin or address-preserving .hex backup")
    read_parser.add_argument("output", help="backup path ending in .bin or .hex")
    read_parser.add_argument("--address", default="0x0", help="start address (default 0x0)")
    read_parser.add_argument("--size", type=lambda value: int(value, 0),
                             help="number of bytes to read; defaults to 0x17D000 for nRF54L")
    read_parser.add_argument("--dry-run", action="store_true", help="print command only; do not access target")
    add_common(read_parser)
    read_parser.set_defaults(func=command_read)

    flash_parser = subparsers.add_parser("flash", help="program a .hex/.elf/.bin")
    flash_parser.add_argument("firmware")
    flash_parser.add_argument("--address", help="load address for a raw .bin")
    flash_parser.add_argument("--verify", dest="verify", action="store_true", default=True)
    flash_parser.add_argument("--no-verify", dest="verify", action="store_false")
    flash_parser.add_argument("--reset", dest="reset", action="store_true", default=True)
    flash_parser.add_argument("--no-reset", dest="reset", action="store_false")
    flash_parser.add_argument("--yes", action="store_true", help="confirm flashing")
    flash_parser.add_argument("--dry-run", action="store_true", help="print command only")
    add_common(flash_parser)
    flash_parser.set_defaults(func=command_flash)

    args = parser.parse_args(argv)
    if args.command in ("check", "list"):
        handler = command_check if args.command == "check" else command_list
        return handler(args)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
