"""A simulated camera, so everything except the camera module itself can be run and tested on any computer.

Frame content depends only on the frame number and geometry (`frame_pixels`), so a receiver can check every byte.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from typing import Any

import numpy as np

from piopsin.protocol import Codec, PixelFormat
from piopsin.server.source import Applied, Captured, Settings

FORMATS = ("Mono8", "Mono10")


def frame_pixels(frame_id: int, width: int, height: int, pixel_format: str = "Mono8") -> np.ndarray:
    """The exact pixels of simulated frame `frame_id`: a drifting gradient, sensor-like noise and a moving spot."""
    peak = 1023 if pixel_format == "Mono10" else 255
    dtype = np.dtype("<u2") if pixel_format == "Mono10" else np.uint8
    y, x = np.ogrid[:height, :width]
    image = (x * peak // max(1, 2 * width) + y * peak // max(1, 4 * height) + frame_id) % (peak * 3 // 4)
    noise = np.random.Generator(np.random.PCG64(frame_id)).integers(0, max(2, peak // 32), (height, width))
    image = image + noise
    r = max(2, min(width, height) // 10)
    cx, cy = (frame_id * 3) % width, (frame_id * 2) % height
    image[(x - cx) ** 2 + (y - cy) ** 2 <= r * r] = peak
    return image.astype(dtype)


class SimSource:
    """`pregenerate` frames are computed up front and reused in a loop when full speed matters more than unique
    content; frame `n` then holds the pixels of `n % pregenerate`."""

    def __init__(self, serial: str = "51AABB01", model: str = "SIM-M/Sim", width: int = 640, height: int = 480,
                 fps_max: float = 500.0, pregenerate: int = 0, encoder: Callable | None = None):
        self.serial, self.model = serial, model
        self.width_max, self.height_max, self.fps_max = width, height, fps_max
        self.pregenerate = pregenerate
        self.settings = Settings(exposure_us=5000.0, gain_db=0.0, fps=30.0, roi=(0, 0, width, height))
        self.next_frame_id = 0
        self.fail_after: int | None = None
        self._encoder_factory = encoder
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def describe(self) -> dict[str, Any]:
        return {
            "model": self.model, "serial": self.serial, "sensor": "simulated", "color": "mono", "shutter": "global",
            "board": "simulator", "width_max": self.width_max, "height_max": self.height_max,
            "pixel_formats": list(FORMATS), "stream_formats": ["raw", "lossless", "mjpeg", "h264"],
            "binning": [1, 2], "roi_increments": [2, 2, 1, 1], "fps_max": self.fps_max,
            "exposure_us": [10.0, 1e6], "gain_db": [0.0, 24.0], "trigger": [], "tick_hz": 1e9,
        }

    def apply(self, settings: Settings) -> Applied:
        warnings: list[str] = []

        def clamp(name: str, value: float | None, lo: float, hi: float, default: float) -> float:
            value = default if value is None else float(value)
            held = min(max(value, lo), hi)
            if held != value:
                warnings.append(f"{name} {value:g} is outside {lo:g}..{hi:g}; the camera uses {held:g}")
            return held

        b = settings.binning if settings.binning in (1, 2) else 1
        if b != settings.binning:
            warnings.append(f"binning {settings.binning} is not available; the camera uses {b}")
        full_w, full_h = self.width_max // b, self.height_max // b
        x, y, w, h = settings.roi or (0, 0, full_w, full_h)
        w, h = max(2, min(w, full_w) // 2 * 2), max(2, min(h, full_h) // 2 * 2)
        x, y = min(x, full_w - w), min(y, full_h - h)
        fmt = settings.pixel_format if settings.pixel_format in FORMATS else "Mono8"
        if fmt != settings.pixel_format:
            warnings.append(f"pixel format {settings.pixel_format} is not available; the camera uses {fmt}")
        fps = clamp("fps", settings.fps, 0.1, self.fps_max, 30.0)
        self.settings = Settings(
            exposure_us=clamp("exposure_us", settings.exposure_us, 10.0, 1e6, 5000.0),
            gain_db=clamp("gain_db", settings.gain_db, 0.0, 24.0, 0.0), fps=fps, roi=(x, y, w, h), binning=b,
            pixel_format=fmt, stream_format=settings.stream_format, quality=settings.quality)
        s = self.settings
        return Applied({"exposure_us": s.exposure_us, "gain_db": s.gain_db, "fps": s.fps, "roi": list(s.roi),
                        "binning": s.binning, "pixel_format": s.pixel_format, "stream_format": s.stream_format,
                        "quality": s.quality, "trigger": "off"}, warnings)

    def pixels(self, frame_id: int) -> np.ndarray:
        _x, _y, w, h = self.settings.roi
        return frame_pixels(frame_id % self.pregenerate if self.pregenerate else frame_id, w, h,
                            self.settings.pixel_format)

    def start(self, on_frame: Callable[[Captured], None], on_error: Callable[[str], None]) -> None:
        self._stop.clear()
        self.next_frame_id = 0
        self._thread = threading.Thread(target=self._run, args=(on_frame, on_error), name="sim-camera", daemon=True)
        self._thread.start()

    def _run(self, on_frame, on_error) -> None:
        s = self.settings
        x, y, w, h = s.roi
        fmt = PixelFormat[s.pixel_format]
        ready = [self.pixels(i).tobytes() for i in range(self.pregenerate)]
        period = 1.0 / s.fps
        start = time.monotonic()
        t0 = self.clock_ns()
        n = 0
        while not self._stop.is_set():
            delay = start + n * period - time.monotonic()
            if delay > 0 and self._stop.wait(delay):
                return
            if self.fail_after is not None and n >= self.fail_after:
                on_error("simulated camera failure")
                return
            data = ready[n % self.pregenerate] if ready else self.pixels(n).tobytes()
            on_frame(Captured(frame_id=n, timestamp_ns=t0 + round(n * period * 1e9), data=data, codec=Codec.RAW,
                              pixel_format=fmt, width=w, height=h, offset_x=x, offset_y=y,
                              exposure_us=s.exposure_us, gain_db=s.gain_db))
            n += 1
            self.next_frame_id = n

    def request_keyframe(self) -> None:
        pass

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=5)
        self._thread = None

    def clock_ns(self) -> int:
        return time.perf_counter_ns()

    def close(self) -> None:
        self.stop()
