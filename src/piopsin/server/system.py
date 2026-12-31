"""The operating system around the camera: settings on disk, health, the status light, start-up configuration."""

from __future__ import annotations

import contextlib
import logging
import os
import platform
import re
import socket
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from piopsin.durable import TwoCopyStore, atomic_write

log = logging.getLogger("piopsin.system")

STATE_DIR = Path(os.environ.get("PIOPSIN_STATE", "/var/lib/piopsin"))
SPILL_DIR = Path(os.environ.get("PIOPSIN_BUFFER", "/var/lib/piopsin-buffer"))
MB = 1 << 20


# ---------------------------------------------------------------------------- mounts

def mount_options(path: Path, mounts: Path = Path("/proc/self/mounts")) -> tuple[str, set[str]] | None:
    """(mount point, options) of the file system `path` is on."""
    best = None
    target = str(path.resolve() if path.exists() else path)
    try:
        text = mounts.read_text()
    except OSError:
        return None
    for entry in text.splitlines():
        parts = entry.split()
        if len(parts) < 4:
            continue
        point = parts[1].replace("\\040", " ")
        if (target == point or target.startswith(point.rstrip("/") + "/")) and (best is None or len(point) >= len(best[0])):
            best = (point, set(parts[3].split(",")))
    return best


_remount_lock = threading.Lock()


@contextlib.contextmanager
def writable(path: Path, run: Callable[..., Any] = subprocess.run) -> Iterator[None]:
    """Make the file system holding `path` writable for the duration of a change, if it is normally read-only.

    That keeps the time in which a power cut could disturb it down to the moment of the change."""
    with _remount_lock:
        found = mount_options(path)
        if found is None or "ro" not in found[1]:
            yield
            return
        run(["mount", "-o", "remount,rw", found[0]], check=True)
        try:
            yield
        finally:
            os.sync()
            run(["mount", "-o", "remount,ro", found[0]], check=False)


# ---------------------------------------------------------------------------- settings

DEFAULTS: dict[str, Any] = {
    "name": "", "access_key": "", "lines": [], "orphan_s": 600.0,
    "ram_mb": 0,            # 0 = 40 % of the memory
    "buffer_mb": -1,        # storage for the buffer; -1 = as much as there is, 0 = none
    "encoder_threads": 0,   # 0 = one less than there are cores
}


class SettingsFile:
    def __init__(self, folder: Path = STATE_DIR):
        self._store = TwoCopyStore(folder, "settings", lambda: writable(folder))
        self._lock = threading.Lock()

    def load(self) -> dict[str, Any]:
        stored = self._store.load() or {}
        return {**DEFAULTS, **{k: v for k, v in stored.items() if k in DEFAULTS}}

    def update(self, **changes: Any) -> dict[str, Any]:
        with self._lock:
            new = {**self.load(), **changes}
            self._store.save(new)
            return new


def parse_setting(name: str, text: str) -> Any:
    """A setting from the command line, checked."""
    if name not in DEFAULTS or name == "lines":
        raise ValueError(f"unknown setting {name!r} (known: {', '.join(k for k in DEFAULTS if k != 'lines')})")
    default = DEFAULTS[name]
    if isinstance(default, str):
        return text
    value = float(text) if isinstance(default, float) else int(text)
    if value < (-1 if name == "buffer_mb" else 0):
        raise ValueError(f"{name} cannot be {value}")
    return value


def memory_bytes() -> int:
    return os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES")


def buffer_limits(settings: dict[str, Any], spill_dir: Path | None, memory: int | None = None):
    """How much RAM and storage the frame buffer may use on this computer."""
    import shutil

    from piopsin.server.buffer import Limits

    ram = settings["ram_mb"] * MB or int((memory or memory_bytes()) * 0.4)
    spill = 0
    if spill_dir is not None and settings["buffer_mb"] != 0 and spill_dir.is_dir():
        usage = shutil.disk_usage(spill_dir)
        spill = usage.total if settings["buffer_mb"] < 0 else settings["buffer_mb"] * MB
        spill = max(0, min(spill, usage.total - 256 * MB))
    return Limits(ram_bytes=ram, spill_bytes=spill)


# ---------------------------------------------------------------------------- health

_THROTTLE = {0: "the power supply is too weak right now (under-voltage)", 1: "the processor is slowed down",
             2: "the processor is throttled", 3: "the processor is at its temperature limit",
             16: "the power supply was too weak since the start (under-voltage)"}


class Health:
    def __init__(self, thermal: Path = Path("/sys/class/thermal/thermal_zone0/temp"),
                 run: Callable[..., Any] = subprocess.run):
        self._thermal, self._run = thermal, run
        self._throttled: int | None = None
        self._checked = float("-inf")

    def _throttle_bits(self) -> int | None:
        if time.monotonic() - self._checked > 10.0:
            self._checked = time.monotonic()
            try:
                out = self._run(["vcgencmd", "get_throttled"], capture_output=True, text=True, timeout=2).stdout
                self._throttled = int(out.strip().split("=")[1], 16)
            except (OSError, ValueError, IndexError, subprocess.SubprocessError):
                self._throttled = None
        return self._throttled

    def __call__(self) -> dict[str, Any]:
        try:
            temperature = int(self._thermal.read_text()) / 1000.0
        except (OSError, ValueError):
            temperature = None
        bits = self._throttle_bits()
        problems = [text for bit, text in _THROTTLE.items() if bits and bits & (1 << bit)]
        return {"temperature_c": temperature, "throttled": bits, "problems": problems,
                "load": os.getloadavg()[0] if hasattr(os, "getloadavg") else None}


# ---------------------------------------------------------------------------- status light

class StatusLight:
    """The board's activity LED: heartbeat = starting, steady = ready, slow blinking = recording, fast = fault."""

    PATTERNS = {"starting": ("heartbeat", None), "ready": ("none", 1), "recording": ("timer", (900, 900)),
                "fault": ("timer", (120, 120))}

    def __init__(self, leds: Path = Path("/sys/class/leds")):
        self._led = next((leds / n for n in ("ACT", "led0") if (leds / n).exists()), None)
        self._state: str | None = None

    def show(self, state: str) -> None:
        if state == self._state or self._led is None:
            return
        trigger, value = self.PATTERNS[state]
        try:
            (self._led / "trigger").write_text(trigger)
            if trigger == "timer":
                (self._led / "delay_on").write_text(str(value[0]))
                (self._led / "delay_off").write_text(str(value[1]))
            elif value is not None:
                (self._led / "brightness").write_text(str(value))
            self._state = state
        except OSError as exc:
            log.debug("status light: %s", exc)


# ---------------------------------------------------------------------------- systemd

def notify(message: str) -> None:
    """Tell systemd something (READY=1, WATCHDOG=1, STATUS=...). Does nothing when not started by it."""
    address = os.environ.get("NOTIFY_SOCKET")
    if not address:
        return
    with contextlib.suppress(OSError), socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
        s.connect("\0" + address[1:] if address.startswith("@") else address)
        s.sendall(message.encode())


# ---------------------------------------------------------------------------- config.txt

BEGIN, END = "# --- PiOpsin: changed by 'piopsin setup' ---", "# --- end of PiOpsin ---"
KERNEL_RT = "kernel8_rt.img"


def boot_config(folders: tuple[Path, ...] = (Path("/boot/firmware"), Path("/boot"))) -> Path | None:
    return next((f / "config.txt" for f in folders if (f / "config.txt").exists()), None)


def read_boot_settings(text: str) -> dict[str, Any]:
    """The choices made with `piopsin setup`, from config.txt."""
    block = re.search(re.escape(BEGIN) + r"\n(.*?)" + re.escape(END), text, re.S)
    lines = block.group(1).splitlines() if block else []
    sensor = next((line.split("=", 1)[1] for line in lines if line.startswith("dtoverlay=")
                   and not line.startswith("dtoverlay=pwm")), None)
    pwm = any(line.startswith("dtoverlay=pwm") for line in lines)
    return {"sensor": sensor.split(",")[0] if sensor else None,
            "trigger": "internal" if pwm else "external" if sensor and "trigger-mode=1" in sensor else "off",
            "kernel": "rt" if any(line == f"kernel={KERNEL_RT}" for line in lines) else "standard"}


def edit_boot_config(text: str, sensor: str | None, trigger: str, kernel: str, board: str = "") -> str:
    """config.txt with PiOpsin's block replaced. Everything else in the file stays as it is.

    `sensor`: None lets the system detect the module; a name loads that driver (many third-party modules need it).
    `trigger`: off | external | internal (this camera makes the pulses, on GPIO 18)."""
    from piopsin import sensors

    if trigger not in ("off", "external", "internal"):
        raise ValueError(f"trigger must be off, external or internal, not {trigger!r}")
    if kernel not in ("rt", "standard"):
        raise ValueError(f"kernel must be rt or standard, not {kernel!r}")
    lines = []
    if kernel == "rt":
        lines.append(f"kernel={KERNEL_RT}")
    profile = sensors.find(sensor) if sensor else None
    if trigger != "off" and profile is not None and not profile.trigger:
        raise ValueError(f"the {profile.title} sensor has no trigger input")
    if sensor:
        if not re.fullmatch(r"[a-z0-9_]+", sensor):
            raise ValueError(f"{sensor!r} is not a sensor name")
        overlay = profile.trigger.get("overlay", sensor)
        parameter = ""
        if trigger != "off" and profile.trigger.get("method") == "overlay":
            parameter = "," + profile.trigger["parameter"]
        if sensor == "imx296" and trigger != "off":
            parameter = ",always-on"        # otherwise the unpowered sensor pulls the trigger line down
        lines += ["camera_auto_detect=0", f"dtoverlay={overlay}{parameter}"]
    if trigger == "internal":
        # GPIO 18 as PWM. The analogue audio output of older boards uses the same hardware.
        lines += ["dtparam=audio=off", "dtoverlay=pwm,pin=18,func=" + ("a3" if board in ("Pi5", "Pi500", "CM5") else "2")]
    pattern = r"\n*(\[all\]\n)?" + re.escape(BEGIN) + r"\n.*?" + re.escape(END) + r"\n?"
    rest = re.sub(pattern, "\n", text, flags=re.S).rstrip("\n") + "\n"
    if not lines:
        return rest
    return rest + "\n[all]\n" + "\n".join([BEGIN, *lines, END]) + "\n"


def write_boot_config(path: Path, text: str) -> None:
    """The boot partition is FAT, which cannot promise that a power cut at this moment leaves the file intact."""
    with writable(path):
        backup = path.with_name("config.txt.piopsin-backup")
        if not backup.exists():
            atomic_write(backup, path.read_bytes())
        atomic_write(path, text.encode())


# ---------------------------------------------------------------------------- facts for doctor

def os_facts(release: Path = Path("/etc/os-release"), realtime: Path = Path("/sys/kernel/realtime")) -> dict[str, Any]:
    values = {}
    with contextlib.suppress(OSError):
        for line in release.read_text().splitlines():
            key, _, value = line.partition("=")
            values[key] = value.strip().strip('"')
    try:
        rt = realtime.read_text().strip() == "1"
    except OSError:
        rt = "PREEMPT_RT" in platform.version()
    root = mount_options(Path("/"))
    overlay = root is not None and "lowerdir" in ",".join(root[1])
    return {"os": values.get("PRETTY_NAME", "unknown"), "codename": values.get("VERSION_CODENAME", ""),
            "kernel": platform.release(), "realtime": rt, "machine": platform.machine(), "protected": overlay}
