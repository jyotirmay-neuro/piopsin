"""TTL lines on the GPIO header: what each one does, and when it changed.

Each configured line has one action:

  inputs   trigger      each pulse takes one frame (it is wired to the sensor as well; here pulses are counted)
           start-stop   level: record while active; edge: one pulse starts, the next stops
           event        recorded as the line's state with every frame, and as an edge log
  outputs  exposure     the trigger pulses this camera makes itself (hardware PWM, fixed pin)
           recording    active while frames are being recorded
           warning      active when the buffer is filling up or frames were dropped
           user         switched by a client

Edges are timestamped by the kernel when they happen, on the clock that also stamps the frames.
"""

from __future__ import annotations

import bisect
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Protocol

from piopsin.server.source import SourceError

log = logging.getLogger("piopsin.lines")

INPUT_ACTIONS = ("trigger", "start-stop-level", "start-stop-edge", "event")
OUTPUT_ACTIONS = ("exposure", "recording", "warning", "user")
ACTIONS = INPUT_ACTIONS + OUTPUT_ACTIONS
SINGLE = ("trigger", "start-stop-level", "start-stop-edge", "exposure")
# Not offered: 0/1 identify add-on boards, 2/3 have fixed pull-ups (I2C), 14/15 are the serial console.
USABLE_GPIO = tuple(range(4, 14)) + tuple(range(16, 28))
PWM_GPIO = 18
HISTORY = 100_000


@dataclass(frozen=True)
class Line:
    gpio: int
    action: str
    active: str = "high"            # high | low
    pull: str = "off"               # off | up | down (inputs)
    debounce_us: int = 0            # inputs: pulses shorter than this are ignored

    @property
    def name(self) -> str:
        return f"GPIO{self.gpio}"

    @property
    def is_input(self) -> bool:
        return self.action in INPUT_ACTIONS

    def to_dict(self) -> dict[str, Any]:
        return {**asdict(self), "name": self.name, "direction": "in" if self.is_input else "out"}


def parse(entries: Any) -> list[Line]:
    """Validated lines from configuration data. SourceError explains what is wrong in terms the user can act on."""
    if not isinstance(entries, list):
        raise SourceError("lines must be a list")
    out: list[Line] = []
    for e in entries:
        if not isinstance(e, dict):
            raise SourceError("each line must be an object with gpio and action")
        e = {k: v for k, v in e.items() if k not in ("name", "direction")}
        unknown = set(e) - {"gpio", "action", "active", "pull", "debounce_us"}
        if unknown:
            raise SourceError(f"unknown line option(s): {', '.join(sorted(unknown))}")
        gpio, action = e.get("gpio"), e.get("action")
        if isinstance(gpio, bool) or not isinstance(gpio, int) or gpio not in USABLE_GPIO:
            raise SourceError(f"GPIO {gpio} cannot be used; choose one of 4-13 or 16-27")
        if action not in ACTIONS:
            raise SourceError(f"GPIO {gpio}: {action!r} is not one of {', '.join(ACTIONS)}")
        line = Line(gpio, action, e.get("active", "high"), e.get("pull", "off"), e.get("debounce_us", 0))
        if line.active not in ("high", "low") or line.pull not in ("off", "up", "down"):
            raise SourceError(f"GPIO {gpio}: active must be high or low, pull must be off, up or down")
        if isinstance(line.debounce_us, bool) or not isinstance(line.debounce_us, int) \
                or not 0 <= line.debounce_us <= 1_000_000:
            raise SourceError(f"GPIO {gpio}: debounce_us must be between 0 and 1000000")
        if action == "exposure" and gpio != PWM_GPIO:
            raise SourceError(f"the exposure output is made by the PWM hardware and only exists on GPIO {PWM_GPIO}")
        out.append(line)
    if len({line.gpio for line in out}) != len(out):
        raise SourceError("a GPIO may be used only once")
    for action in SINGLE:
        if sum(line.action == action for line in out) > 1:
            raise SourceError(f"only one line can be {action!r}")
    if sum(line.action.startswith("start-stop") for line in out) > 1:
        raise SourceError("only one line can start and stop the recording")
    return sorted(out, key=lambda line: line.gpio)


class Gpio(Protocol):
    """The pins. `on_edge(gpio, level, timestamp_ns)` is called for every change of an input, in order."""

    def open(self, lines: list[Line], on_edge: Callable[[int, bool, int], None]) -> dict[int, bool]:
        """Claim the lines; returns the present electrical level of the inputs."""

    def write(self, gpio: int, high: bool) -> None: ...

    def close(self) -> None: ...


class GpiodPins:
    """The real pins, through the kernel's GPIO character device (libgpiod 2)."""

    def __init__(self) -> None:
        self._request = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    @staticmethod
    def _chip(gpiod) -> str:
        for path in sorted(Path("/dev").glob("gpiochip*")):
            try:
                with gpiod.Chip(str(path)) as chip:
                    if chip.get_info().label.startswith(("pinctrl-bcm", "pinctrl-rp1")):
                        return str(path)
            except OSError:
                continue
        raise SourceError("no GPIO header found on this board")

    def open(self, lines, on_edge):
        try:
            import gpiod
            from gpiod.line import Bias, Clock, Direction, Edge, Value
        except ImportError as exc:
            raise SourceError(f"TTL lines need libgpiod 2 (python3-libgpiod): {exc}") from None
        from datetime import timedelta

        bias = {"off": Bias.DISABLED, "up": Bias.PULL_UP, "down": Bias.PULL_DOWN}
        config = {}
        for line in lines:
            if line.action == "exposure":
                continue                # driven by the PWM hardware
            if line.is_input:
                config[line.gpio] = gpiod.LineSettings(
                    direction=Direction.INPUT, edge_detection=Edge.BOTH, bias=bias[line.pull],
                    debounce_period=timedelta(microseconds=line.debounce_us), event_clock=Clock.MONOTONIC)
            else:
                idle_high = line.active == "low"
                config[line.gpio] = gpiod.LineSettings(
                    direction=Direction.OUTPUT, output_value=Value.ACTIVE if idle_high else Value.INACTIVE)
        if not config:
            return {}
        try:
            self._request = gpiod.request_lines(self._chip(gpiod), consumer="piopsin", config=config,
                                                event_buffer_size=1024)
        except OSError as exc:
            raise SourceError(f"the GPIO lines cannot be used (does another program use them?): {exc}") from None
        inputs = [line.gpio for line in lines if line.is_input]
        levels = {g: self._request.get_value(g) is Value.ACTIVE for g in inputs}
        if inputs:
            rising = gpiod.EdgeEvent.Type.RISING_EDGE
            # Frames are stamped with CLOCK_BOOTTIME; it differs from CLOCK_MONOTONIC only by time spent suspended.
            shift = time.clock_gettime_ns(time.CLOCK_BOOTTIME) - time.clock_gettime_ns(time.CLOCK_MONOTONIC)
            self._stop.clear()
            self._thread = threading.Thread(target=self._read, args=(on_edge, rising, shift), name="gpio", daemon=True)
            self._thread.start()
        return levels

    def _read(self, on_edge, rising, shift) -> None:
        while not self._stop.is_set():
            if self._request.wait_edge_events(0.2):
                for e in self._request.read_edge_events():
                    on_edge(e.line_offset, e.event_type is rising, e.timestamp_ns + shift)

    def write(self, gpio, high):
        from gpiod.line import Value

        self._request.set_value(gpio, Value.ACTIVE if high else Value.INACTIVE)

    def close(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
        if self._request is not None:
            self._request.release()
            self._request = None


class _History:
    """The changes of one input: (time, active?), oldest first."""

    def __init__(self, active: bool):
        self.times: list[int] = []
        self.states: list[bool] = []
        self.counts: list[int] = [] # activations up to and including this change
        self.initial = active
        self.pulses_before = 0      # activations already forgotten

    def add(self, t: int, active: bool) -> None:
        if active == (self.states[-1] if self.states else self.initial):
            return                  # an edge too short to be seen from both sides
        self.times.append(t)
        self.states.append(active)
        self.counts.append((self.counts[-1] if self.counts else self.pulses_before) + active)
        if len(self.times) > HISTORY:
            cut = HISTORY // 2
            self.pulses_before = self.counts[cut - 1]
            self.initial = self.states[cut - 1]
            del self.times[:cut], self.states[:cut], self.counts[:cut]

    def at(self, t: int) -> bool:
        i = bisect.bisect_right(self.times, t)
        return self.states[i - 1] if i else self.initial

    def pulses_until(self, t: int) -> int:
        i = bisect.bisect_right(self.times, t)
        return self.counts[i - 1] if i else self.pulses_before

    def last_pulse_us(self, t: int) -> float | None:
        """Length of the last pulse that had ended by `t`."""
        i = bisect.bisect_right(self.times, t)
        while i > 1:
            if not self.states[i - 1] and self.states[i - 2]:
                return (self.times[i - 1] - self.times[i - 2]) / 1000.0
            i -= 1
        return None


@dataclass
class Window:
    """What a start-stop line says about the recording: frames from `start_ns` up to `stop_ns` belong to it."""

    start_ns: int | None = None
    stop_ns: int | None = None


class LineSet:
    """The configured lines, live."""

    def __init__(self, pins: Gpio, lines: list[Line]):
        self._pins = pins
        self.lines = lines
        self._by_gpio = {line.gpio: line for line in lines}
        self._lock = threading.Lock()
        self._history: dict[int, _History] = {}
        self._count_from: dict[int, int] = {}
        self._window: Window | None = None
        self._on_window: Callable[[Window], None] | None = None
        self._outputs: dict[int, bool] = {}
        early: list[tuple[int, bool, int]] = []
        self._ready = False
        self._early = early
        levels = pins.open(lines, self._edge)
        with self._lock:
            for line in lines:
                if line.is_input:
                    self._history[line.gpio] = _History(self._is_active(line, levels.get(line.gpio, False)))
            self._ready = True
        for e in early:
            self._edge(*e)

    @staticmethod
    def _is_active(line: Line, high: bool) -> bool:
        return high == (line.active == "high")

    def _find(self, *actions: str) -> Line | None:
        return next((line for line in self.lines if line.action in actions), None)

    def has(self, *actions: str) -> bool:
        return self._find(*actions) is not None

    # ------------------------------------------------------------------ inputs

    def _edge(self, gpio: int, high: bool, t: int) -> None:
        call = None
        with self._lock:
            if not self._ready:
                self._early.append((gpio, high, t))
                return
            line = self._by_gpio[gpio]
            active = self._is_active(line, high)
            history = self._history[gpio]
            before = len(history.times)
            history.add(t, active)
            changed = len(history.times) != before
            w = self._window
            if changed and w is not None and line.action.startswith("start-stop"):
                if line.action == "start-stop-level":
                    if active and w.start_ns is None:
                        w.start_ns = t
                    elif not active and w.start_ns is not None and w.stop_ns is None:
                        w.stop_ns = t
                elif active:
                    if w.start_ns is None:
                        w.start_ns = t
                    elif w.stop_ns is None:
                        w.stop_ns = t
                call = self._on_window
        if call is not None:
            call(w)

    def arm(self, on_window: Callable[[Window], None], now_ns: int) -> Window:
        """Watch the start-stop line for one recording. A level that is already active starts it at once."""
        line = self._find("start-stop-level", "start-stop-edge")
        if line is None:
            raise SourceError("no line is set to start and stop the recording: set one with 'piopsin lines'")
        with self._lock:
            w = self._window = Window()
            self._on_window = on_window
            if line.action == "start-stop-level" and self._history[line.gpio].at(now_ns):
                w.start_ns = now_ns
            return w

    def disarm(self) -> None:
        with self._lock:
            self._window = self._on_window = None

    def reset_counts(self, now_ns: int) -> None:
        """Trigger pulses are counted from here."""
        with self._lock:
            for gpio, history in self._history.items():
                self._count_from[gpio] = history.pulses_until(now_ns)

    def status_at(self, t: int) -> int | None:
        """One bit per input line, in the order of `inputs()`, at time `t`."""
        with self._lock:
            if not self._history:
                return None
            return sum(1 << i for i, gpio in enumerate(sorted(self._history)) if self._history[gpio].at(t))

    def pulses_at(self, t: int) -> tuple[int | None, float | None]:
        """(trigger pulses since `reset_counts`, length of the last one in us) for a frame stamped `t`."""
        line = self._find("trigger")
        if line is None:
            return None, None
        with self._lock:
            h = self._history[line.gpio]
            return h.pulses_until(t) - self._count_from.get(line.gpio, 0), h.last_pulse_us(t)

    def inputs(self) -> list[str]:
        return [f"GPIO{g}" for g in sorted(self._history)]

    def levels(self) -> dict[str, bool]:
        with self._lock:
            return {f"GPIO{g}": h.states[-1] if h.states else h.initial for g, h in sorted(self._history.items())}

    # ------------------------------------------------------------------ outputs

    def set(self, action: str, active: bool) -> None:
        for line in self.lines:
            if line.action == action:
                self._write(line, active)

    def set_user(self, gpio: int, active: bool) -> None:
        line = self._by_gpio.get(gpio)
        if line is None or line.action != "user":
            raise SourceError(f"GPIO {gpio} is not a user output")
        self._write(line, active)

    def _write(self, line: Line, active: bool) -> None:
        if self._outputs.get(line.gpio) is active:
            return
        self._pins.write(line.gpio, active == (line.active == "high"))
        self._outputs[line.gpio] = active

    def close(self) -> None:
        for line in self.lines:
            if not line.is_input and line.action != "exposure":
                try:
                    self._write(line, False)
                except Exception as exc:  # noqa: BLE001 - keep releasing the others
                    log.warning("%s could not be switched off: %s", line.name, exc)
        self._pins.close()


class PwmTrigger:
    """Trigger pulses made by the board's PWM hardware on GPIO 18, for sensors with a trigger input.

    The timing comes from a hardware timer, not from the operating system. The pin has to be handed to the PWM at boot
    ('piopsin setup --trigger internal')."""

    def __init__(self, root: Path = Path("/sys/class/pwm"), channel: int | None = None):
        self._root, self._channel = root, channel

    @property
    def available(self) -> bool:
        return any(self._root.glob("pwmchip*"))

    def _device(self) -> Path:
        chips = sorted(self._root.glob("pwmchip*"))
        if not chips:
            raise SourceError("the PWM output is not switched on: run 'piopsin setup --trigger internal' and restart")
        # GPIO 18 is channel 0 on boards up to Pi 4, channel 2 on Pi 5, whose chip has four
        chip = chips[0]
        count = int((chip / "npwm").read_text())
        channel = self._channel if self._channel is not None else (2 if count >= 4 else 0)
        device = chip / f"pwm{channel}"
        if not device.exists():
            (chip / "export").write_text(str(channel))
            deadline = time.monotonic() + 1.0
            while not device.exists():
                if time.monotonic() > deadline:
                    raise SourceError("the PWM output did not become available")
                time.sleep(0.01)
        return device

    def start(self, fps: float, pulse_us: float, active: str) -> tuple[float, float]:
        """Run at `fps` pulses per second of `pulse_us`; returns the (fps, pulse) that were set."""
        period = round(1e9 / fps)
        duty = round(pulse_us * 1000)
        if not 0 < duty < period:
            raise SourceError(f"a pulse of {pulse_us:g} us does not fit into {fps:g} per second")
        d = self._device()
        try:
            (d / "enable").write_text("0")
            # the kernel refuses a duty cycle longer than the period, whichever is written first
            (d / "duty_cycle").write_text("0")
            (d / "period").write_text(str(period))
            (d / "polarity").write_text("inversed" if active == "low" else "normal")
            (d / "duty_cycle").write_text(str(duty))
            (d / "enable").write_text("1")
        except OSError as exc:
            raise SourceError(f"the PWM output refused {fps:g} Hz with {pulse_us:g} us pulses: {exc}") from None
        return 1e9 / period, duty / 1000.0

    def stop(self) -> None:
        for chip in self._root.glob("pwmchip*"):
            for enable in chip.glob("pwm*/enable"):
                try:
                    enable.write_text("0")
                except OSError as exc:
                    log.warning("the PWM output could not be switched off: %s", exc)
