"""The `piopsin` command, for the camera itself and for the computers that use it."""

from __future__ import annotations

import argparse
import ipaddress
import json
import logging
import os
import signal
import sys
import threading
from pathlib import Path

from piopsin import __version__, protocol
from piopsin.client import Camera, CameraError, discover


def _say(text: str = "") -> None:
    print(text, flush=True)


# ---------------------------------------------------------------------------- finding a camera

def resolve(target: str | None) -> tuple[str, int]:
    """Address and port of a camera given as address, serial number or name; None is the one on this computer."""
    if target is None:
        return "127.0.0.1", protocol.DEFAULT_PORT
    host, _, port = target.partition(":")
    number = int(port) if port.isdigit() else protocol.DEFAULT_PORT
    try:
        ipaddress.ip_address(host)
        return host, number
    except ValueError:
        pass
    if "." in host or host == "localhost":
        return host, number
    matches = [f for f in discover(1.5) if target.lower() in (f.serial.lower(), f.name.lower())]
    if len(matches) > 1:
        raise CameraError(f"{len(matches)} cameras are called {target!r}; use the serial number")
    if not matches:
        raise CameraError(f"no camera with the serial number or name {target!r} was found ('piopsin find' lists them)")
    return matches[0].host, matches[0].port


def _camera(args) -> Camera:
    host, port = resolve(args.camera)
    key = args.key or os.environ.get("PIOPSIN_KEY", "")
    if not key and host.startswith("127."):
        key = _local_settings().get("access_key", "")
    return Camera(host, port, key=key, name="piopsin command line")


def _local_settings() -> dict:
    from piopsin.server.system import SettingsFile

    try:
        return SettingsFile().load()
    except OSError:
        return {}


# ---------------------------------------------------------------------------- commands for any computer

def cmd_find(args) -> int:
    found = discover(args.timeout)
    if args.json:
        _say(json.dumps([vars(f) for f in found]))
    elif not found:
        _say("No PiOpsin camera answered. Is it switched on, its light steady, and on the same network?")
    else:
        for f in found:
            _say(f"{f.serial}  {f.model:<18} {f.host}:{f.port}  {f.name}")
    return 0 if found else 1


def cmd_status(args) -> int:
    with _camera(args) as cam:
        d, s = cam.device, cam.status()
    if args.json:
        _say(json.dumps({"device": d, "status": s}, indent=1))
        return 0
    _say(f"{d['model']}  serial {d['serial']}" + (f"  \"{d['name']}\"" if d.get("name") else "") + f"  version {d['version']}")
    _say(f"  State: {s['state']}" + (f", controlled by {s['controller']}" if s["controller"] else ""))
    stream = s["stream"]
    if stream:
        b = stream["buffer"]
        _say(f"  Frames: {stream['captured']} taken, {stream['head'] - stream['acked']} waiting, "
             f"{sum(stream['dropped'].values())} dropped")
        _say(f"  Buffer: {b['ram_used'] / 1e6:.0f} of {b['ram_limit'] / 1e6:.0f} MB RAM, "
             f"{b['spill_used'] / 1e6:.0f} of {b['spill_limit'] / 1e6:.0f} MB storage")
    if (t := s["health"].get("temperature_c")) is not None:
        _say(f"  Temperature: {t:.0f} °C")
    for name, high in s["line_levels"].items():
        _say(f"  {name}: {'active' if high else 'inactive'}")
    for r in s["retained"]:
        _say(f"  Kept: stream {r['id']}, {r['records']} records, {r['bytes'] / 1e6:.0f} MB, never fully received "
             "(get it with 'piopsin fetch')")
    for w in s["warnings"]:
        _say(f"  WARNING: {w}")
    return 1 if s["warnings"] else 0


def cmd_fetch(args) -> int:
    from piopsin.export import fetch

    with _camera(args) as cam:
        entries = cam.retained()
        if not entries:
            _say("The camera holds no unreceived frames.")
            return 0
        for e in entries:
            _say(f"Stream {e['id']}: {e['records']} records, {e['bytes'] / 1e6:.0f} MB")

            def progress(n, total):
                if n % 200 == 0:
                    print(f"\r  {n} of about {total}", end="", file=sys.stderr, flush=True)

            path, frames, bad = fetch(cam, e, Path(args.output), progress)
            print("\r", end="", file=sys.stderr)
            _say(f"  {frames} frames written to {path}" + (f"; {bad} could not be decoded" if bad else ""))
            if args.keep:
                _say("  Kept on the camera as well (--keep).")
            else:
                cam.discard(e["id"])
    return 0


def cmd_lines(args) -> int:
    with _camera(args) as cam:
        lines = [dict(line) for line in cam.device.get("line_config") or []]
        if args.what:
            gpio = args.gpio
            lines = [line for line in lines if line["gpio"] != gpio]
            if args.what == "set":
                if gpio is None or not args.action:
                    raise CameraError("say which GPIO and what it does, for example: piopsin lines set 17 trigger")
                lines.append({"gpio": gpio, "action": args.action, "active": args.active, "pull": args.pull,
                              "debounce_us": args.debounce_us})
            cam.open()
            lines = cam.set_lines([{k: v for k, v in line.items() if k not in ("name", "direction")} for line in lines])
    if not lines:
        _say("No line is in use. Example: piopsin lines set 17 start-stop-level")
    for line in lines:
        extra = [f"active {line['active']}"] + ([f"pull {line['pull']}"] if line["pull"] != "off" else []) + \
            ([f"debounce {line['debounce_us']} us"] if line["debounce_us"] else [])
        _say(f"{line['name']:<7} {line['direction']:<4} {line['action']:<17} {', '.join(extra)}")
    if args.what == "set":
        _say("\nThese pins take 3.3 V at most. A 5 V TTL signal needs a level shifter or an optocoupler: docs/WIRING.md")
    return 0


def cmd_name(args) -> int:
    with _camera(args) as cam:
        cam.open()
        cam.set_name(args.name)
    _say(f"The camera is now called {args.name!r}.")
    return 0


def cmd_bench(args) -> int:
    from piopsin import bench

    if args.camera is not None:
        with _camera(args) as cam:
            speed = cam.measure_link(3.0)
        if speed is None:
            raise CameraError("the camera is recording; try again later")
        _say(f"Network to {cam.device['serial']}: {speed / 1e6:.0f} MB/s ({speed * 8e-6:.0f} Mbit/s)")
        _say(f"On the camera, run: piopsin bench --network {speed / 1e6:.0f}")
        return 0
    from piopsin.server.system import SPILL_DIR, buffer_limits

    limits = buffer_limits({**_defaults(), **_local_settings()}, SPILL_DIR)
    return bench.run(_say, args.network * 1e6 if args.network else None, SPILL_DIR, limits.ram_bytes)


def _defaults() -> dict:
    from piopsin.server.system import DEFAULTS

    return dict(DEFAULTS)


# ---------------------------------------------------------------------------- commands for the camera itself

def cmd_serve(args) -> int:
    from piopsin.appliance import Trial, boot_problems
    from piopsin.server import system
    from piopsin.server.retry import RetryingSource
    from piopsin.server.service import CameraService, Config

    settings_file = system.SettingsFile(Path(args.state) if args.state else system.STATE_DIR)
    settings = settings_file.load()
    spill = Path(args.buffer) if args.buffer else system.SPILL_DIR
    light = system.StatusLight()
    light.show("starting")
    if args.sim:
        from piopsin.sim import SimSource

        source, pins = SimSource(), None
    else:
        def make():
            from piopsin.server.camera import PiCamera

            return PiCamera()

        def pins():
            from piopsin.server.lines import GpiodPins

            return GpiodPins()

        source = RetryingSource(make)
    config = Config(
        name=settings["name"], port=args.port, access_key=settings["access_key"],
        limits=system.buffer_limits(settings, spill), spill_dir=spill if spill.is_dir() else None,
        orphan_s=settings["orphan_s"], lines=tuple(settings["lines"]),
        encoder_threads=settings["encoder_threads"] or max(1, (os.cpu_count() or 2) - 1))
    service = CameraService(source, config, health=system.Health(), pins=pins,
                            save=lambda changes: settings_file.update(**changes))
    service.warnings += boot_problems()
    service.start()
    trial = Trial()
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    system.notify("READY=1\nSTATUS=ready")
    try:
        while not stop.wait(1.0):
            system.notify("WATCHDOG=1")
            trial.tick()
            stream = service.stream
            if getattr(source, "problem", "") or (stream is not None and stream.error):
                light.show("fault")
            elif stream is not None and not stream.ended:
                light.show("recording")
            else:
                light.show("ready")
    finally:
        system.notify("STOPPING=1")
        service.close()
    return 0


def cmd_config(args) -> int:
    from piopsin.server import system

    file = system.SettingsFile()
    if args.setting is None:
        for k, v in file.load().items():
            if k != "lines":
                _say(f"{k} = {'(set)' if k == 'access_key' and v else v}")
        return 0
    if args.value is None:
        raise ValueError(f"say what to set {args.setting} to")
    file.update(**{args.setting: system.parse_setting(args.setting, args.value)})
    _say(f"{args.setting} saved. It takes effect when the camera service restarts: sudo systemctl restart piopsin")
    return 0


def cmd_setup(args) -> int:
    from piopsin.server import board, system

    path = system.boot_config()
    if path is None:
        raise ValueError("config.txt was not found: this command runs on the camera itself")
    text = path.read_text()
    now = system.read_boot_settings(text)
    sensor = now["sensor"] if args.sensor is None else None if args.sensor == "auto" else args.sensor
    trigger = args.trigger or now["trigger"]
    kernel = args.kernel or now["kernel"]
    if trigger != "off" and sensor is None:
        with Camera("127.0.0.1", key=_local_settings().get("access_key", "")) as cam:
            sensor = cam.device.get("sensor") or None
        if sensor is None:
            raise ValueError("the sensor could not be detected; name it with --sensor (for example ov9281)")
    if kernel == "rt" and not (path.parent / system.KERNEL_RT).exists():
        raise ValueError("the real-time kernel is not installed: sudo apt install linux-image-rpi-v8-rt")
    new = system.edit_boot_config(text, sensor, trigger, kernel, board.board())
    if new == text:
        _say("Nothing to change.")
        return 0
    if args.dry_run:
        _say(new)
        return 0
    _say("Writing the start-up configuration. Do NOT cut the power until this says so.")
    system.write_boot_config(path, new)
    _say(f"Done, power may be cut again. Sensor: {sensor or 'detected automatically'}, trigger: {trigger}, kernel: "
         f"{kernel}. This takes effect after a restart: sudo reboot")
    return 0


def cmd_update(args) -> int:
    from piopsin.appliance import Versions

    version = Versions().install(Path(args.file))
    _say(f"Version {version} is installed and runs after a restart: sudo systemctl restart piopsin")
    _say("If it does not work, the camera goes back to the present version by itself.")
    return 0


def cmd_doctor(_args) -> int:
    from piopsin.server import board, system

    problems = 0

    def check(ok: bool | None, text: str, fix: str = "") -> None:
        nonlocal problems
        problems += ok is False
        _say(f"[{'ok' if ok else '--' if ok is None else 'PROBLEM'}] {text}")
        if fix and not ok:
            _say(f"        {fix}")

    facts = system.os_facts()
    check(board.board() != "Linux", f"Board: {board.board()}, serial {board.serial()}",
          "This is not a Raspberry Pi. On the computer that records, use 'piopsin find' and 'piopsin status CAMERA'.")
    check(facts["machine"] == "aarch64" or None, f"System: {facts['os']}, {facts['machine']}",
          "Only 64-bit systems are supported.")
    check(facts["realtime"] or None, f"Kernel: {facts['kernel']}" + (" (real-time)" if facts["realtime"] else ""),
          "Not the real-time kernel. It works, with less steady TTL outputs: piopsin setup --kernel rt")
    check(facts["protected"] or None, "System protected against power cuts" if facts["protected"] else
          "The system partition is writable", "Do not cut the power without shutting down. See docs/INSTALL.md")
    try:
        with Camera("127.0.0.1", key=_local_settings().get("access_key", "")) as cam:
            device, status = cam.device, cam.status()
        check(True, f"Camera service: running, version {device['version']}")
        check(not device.get("problem"), f"Camera module: {device.get('problem') or device['model']}",
              "Third-party modules often need their driver named: sudo piopsin setup --sensor ov9281")
        for w in status["warnings"]:
            if w != device.get("problem"):
                check(False, w)
    except CameraError as exc:
        check(False, f"Camera service: {exc}", "See why: journalctl -u piopsin -n 50")
    has_buffer = system.SPILL_DIR.is_dir() and os.access(system.SPILL_DIR, os.W_OK)
    check(has_buffer or None, f"Buffer storage: {system.SPILL_DIR}" if has_buffer else "No buffer storage",
          "Network outages are bridged from RAM only.")
    return 1 if problems else 0


# ---------------------------------------------------------------------------- parser

def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="piopsin", description="A small computer with a camera module as a network camera.")
    p.add_argument("--version", action="version", version=__version__)
    subs = p.add_subparsers(dest="command", required=True, metavar="COMMAND")

    def add(name, fn, help, camera: str | None = None):
        s = subs.add_parser(name, help=help, description=help)
        s.set_defaults(fn=fn)
        if camera:
            s.add_argument(*(["camera"] if camera == "first" else ["--camera"]), **(
                {"nargs": "?"} if camera == "first" else {}), help="address, serial number or name; default: this computer")
            s.add_argument("--key", default="", help="access key, if the camera has one (or set PIOPSIN_KEY)")
        return s

    s = add("find", cmd_find, "list the cameras on the network")
    s.add_argument("--timeout", type=float, default=1.5)
    s.add_argument("--json", action="store_true")
    s = add("status", cmd_status, "show what a camera is doing", "first")
    s.add_argument("--json", action="store_true")
    s = add("fetch", cmd_fetch, "get frames a camera kept because they were never received", "first")
    s.add_argument("-o", "--output", default=".", help="folder for the video and its table of frame times")
    s.add_argument("--keep", action="store_true", help="do not delete them from the camera afterwards")
    s = add("bench", cmd_bench, "measure the network to a camera, or, on the camera, its processor and storage", "first")
    s.add_argument("--network", type=float, metavar="MB/S", help="network speed to assume")
    s = add("name", cmd_name, "give a camera a name", "option")
    s.add_argument("name")

    from piopsin.server.lines import ACTIONS

    s = add("lines", cmd_lines, "show or change what the TTL lines do", "option")
    s.add_argument("what", nargs="?", choices=("set", "remove"))
    s.add_argument("gpio", nargs="?", type=int)
    s.add_argument("action", nargs="?", choices=ACTIONS)
    s.add_argument("--active", choices=("high", "low"), default="high")
    s.add_argument("--pull", choices=("off", "up", "down"), default="off")
    s.add_argument("--debounce-us", type=int, default=0, metavar="US", help="ignore pulses shorter than this")

    s = add("serve", cmd_serve, "run the camera (started automatically at boot)")
    s.add_argument("--port", type=int, default=protocol.DEFAULT_PORT)
    s.add_argument("--sim", action="store_true", help="a simulated camera, for trying things out")
    s.add_argument("--state", help="folder for settings")
    s.add_argument("--buffer", help="folder for the frame buffer")
    s = add("config", cmd_config, "show or change this camera's settings")
    s.add_argument("setting", nargs="?")
    s.add_argument("value", nargs="?")
    s = add("setup", cmd_setup, "change what is decided at boot: sensor driver, trigger mode, kernel")
    s.add_argument("--sensor", help="driver to load, for example ov9281, or 'auto'")
    s.add_argument("--trigger", choices=("off", "external", "internal"))
    s.add_argument("--kernel", choices=("rt", "standard"))
    s.add_argument("--dry-run", action="store_true", help="only show the new config.txt")
    s = add("update", cmd_update, "install a new version from a file")
    s.add_argument("file")
    add("doctor", cmd_doctor, "check this camera and say how to fix what is wrong")
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.command == "serve" else logging.ERROR,
                        format="%(levelname)s %(name)s: %(message)s")
    try:
        return args.fn(args)
    except (CameraError, ValueError, RuntimeError) as exc:
        print(f"piopsin: {exc}", file=sys.stderr)
        return 2
    except PermissionError as exc:
        print(f"piopsin: {exc}. Try again with sudo.", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
