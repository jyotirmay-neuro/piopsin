"""Decisions about sensor modes, cropping and image processing: plain functions, without a camera."""

from __future__ import annotations

import copy
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np

MIN_SIZE = 64


def gain_to_db(gain: float) -> float:
    return 20.0 * math.log10(max(gain, 1e-6))


def db_to_gain(db: float) -> float:
    return 10.0 ** (db / 20.0)


@dataclass(frozen=True)
class Geometry:
    """Where the output image comes from on the sensor."""

    size: tuple[int, int]                       # output, in pixels
    crop: tuple[int, int, int, int]             # x, y, width, height in the sensor's own pixels
    roi: tuple[int, int, int, int]              # x, y, width, height in output pixels, as the user sees it


def geometry(base_size: Sequence[int], view: Sequence[int], roi: Sequence[int] | None, binning: int) -> Geometry:
    """`base_size` is the full image at binning 1; `view` the sensor area (x, y, w, h) it shows."""
    full_w, full_h = base_size[0] // binning // 2 * 2, base_size[1] // binning // 2 * 2
    x, y, w, h = roi or (0, 0, full_w, full_h)
    w, h = (min(max(MIN_SIZE, v // 2 * 2), full) for v, full in ((w, full_w), (h, full_h)))
    x, y = (min(v // 2 * 2, full - s) for v, full, s in ((x, full_w, w), (y, full_h, h)))
    sx, sy = view[2] / (base_size[0] / binning), view[3] / (base_size[1] / binning)
    crop = (round(view[0] + x * sx), round(view[1] + y * sy), round(w * sx), round(h * sy))
    return Geometry((w, h), crop, (x, y, w, h))


def choose_mode(modes: Sequence[Mapping[str, Any]], base_size: Sequence[int], binning: int, fps: float,
                bits: int = 8) -> Mapping[str, Any]:
    """The sensor mode to run: one that shows the whole view, has at least the requested resolution and bit depth and
    is fast enough. Among those, the smallest (least load), then the deepest. When nothing is fast enough, the fastest.

    Modes that show only part of the sensor are left out: a frame-rate setting must never change what is in view."""
    def view(m):
        c = m["crop_limits"]
        return c[2] * c[3]

    widest = max(view(m) for m in modes)
    whole = [m for m in modes if view(m) >= 0.97 * widest] or list(modes)
    need = (base_size[0] // binning, base_size[1] // binning)
    fine = [m for m in whole if m["size"][0] >= need[0] and m["size"][1] >= need[1]] or \
        [max(whole, key=lambda m: m["size"][0] * m["size"][1])]
    fine = [m for m in fine if m["bit_depth"] >= bits] or fine
    fast = [m for m in fine if m["fps"] >= fps * 0.999]
    if not fast:
        return max(fine, key=lambda m: m["fps"])
    return min(fast, key=lambda m: (m["size"][0] * m["size"][1], -m["bit_depth"]))


def neutral_tuning(tuning: Mapping[str, Any]) -> dict[str, Any]:
    """A camera tuning with everything taken out that changes brightness by content or position: gamma, contrast
    enhancement, lens shading correction, sharpening and defect-pixel replacement. Twice the light then gives twice
    the grey value (above black), everywhere in the image."""
    out = copy.deepcopy(dict(tuning))
    drop = ("rpi.sharpen", "rpi.alsc", "rpi.sdn", "rpi.cac")
    algorithms = []
    for entry in out.get("algorithms", []):
        (name, params), = entry.items()
        if name in drop:
            continue
        if name == "rpi.contrast":
            params = {"ce_enable": 0, "gamma_curve": [0, 0, 65535, 65535]}
        elif name == "rpi.dpc":
            params = {"strength": 0}
        algorithms.append({name: params})
    if not any("rpi.dpc" in a for a in algorithms):
        algorithms.append({"rpi.dpc": {"strength": 0}})
    out["algorithms"] = algorithms
    return out


class FrameCounter:
    """The camera's own frame number, counting frames that never reached the program.

    The receiver's sequence number counts every frame the sensor sent. As a second witness, a gap in the timestamps
    of a free-running camera counts too, in case the sequence number does not show it."""

    def __init__(self, period_ns: float | None):
        self.period_ns = period_ns
        self._id = -1
        self._seq: int | None = None
        self._ts: int | None = None

    def next(self, sequence: int | None, timestamp_ns: int) -> int:
        step = 1
        if self._ts is not None:
            if sequence is not None and self._seq is not None and sequence > self._seq:
                step = sequence - self._seq
            if self.period_ns:
                step = max(step, round((timestamp_ns - self._ts) / self.period_ns))
        self._id += step
        self._seq, self._ts = sequence, timestamp_ns
        return self._id


def crop_plane(buffer: np.ndarray, stride: int, width: int, height: int) -> np.ndarray:
    """The first plane of an image buffer without the padding at the end of its rows."""
    return buffer[:stride * height].reshape(height, stride)[:, :width]


def unpack_raw(buffer: np.ndarray, fmt: str, stride: int, x: int, y: int, width: int, height: int) -> np.ndarray:
    """A crop of a raw sensor image as 10-bit values in 16-bit pixels, from the layouts Raspberry Pi boards deliver."""
    if fmt.endswith("_CSI2P"):
        if "10" not in fmt:
            raise ValueError(f"raw format {fmt} is not supported")
        rows = buffer[:].reshape(-1, stride)[y:y + height].astype(np.uint16)
        first, last = x // 4, -(-(x + width) // 4)
        groups = rows[:, first * 5:last * 5].reshape(height, -1, 5)
        low = groups[:, :, 4:5]
        pixels = (groups[:, :, :4] << 2) | ((low >> np.array([0, 2, 4, 6], np.uint16)) & 3)
        return pixels.reshape(height, -1)[:, x - first * 4:x - first * 4 + width].astype("<u2")
    values = buffer.view("<u2").reshape(-1, stride // 2)[y:y + height, x:x + width]
    if fmt.endswith("10"):
        return values.copy()
    if fmt.endswith("16"):              # Pi 5: moved up to fill 16 bits
        return values >> 6
    raise ValueError(f"raw format {fmt} is not supported")


def jpeg_bitrate(width: int, height: int, fps: float, quality: int) -> int:
    """The hardware JPEG encoder is steered by bit rate, not quality: roughly the size JPEG needs at that quality."""
    bits_per_pixel = np.interp(quality, [50, 75, 90, 95, 100], [0.8, 1.2, 2.2, 3.2, 5.0])
    return int(width * height * fps * bits_per_pixel)
