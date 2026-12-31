"""What the service needs from a camera, whatever is behind it (camera module or simulator)."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

from piopsin.protocol import Codec, FrameFlag, PixelFormat


class SourceError(Exception):
    """The camera refused or failed; the message is shown to the user."""


@dataclass
class Settings:
    """The state a camera is asked to be in. None means "leave it to the camera's default"."""

    exposure_us: float | None = None
    gain_db: float | None = None
    fps: float | None = None
    roi: tuple[int, int, int, int] | None = None        # x, y, width, height at the chosen binning
    binning: int = 1
    pixel_format: str = "Mono8"
    stream_format: str = "raw"                          # raw | lossless | mjpeg | h264
    quality: int = 0                                    # 0 = the format's default; see server/encode.py
    trigger: str = "off"                                # off | external | internal


@dataclass
class Applied:
    """What the camera really holds after `apply`: read back, never echoed."""

    values: dict[str, Any]
    warnings: list[str] = field(default_factory=list)


@dataclass
class Captured:
    """One frame as it leaves the camera, before it has a place in the stream."""

    frame_id: int
    timestamp_ns: int
    data: Any                           # bytes-like; only valid during the callback
    codec: Codec = Codec.RAW
    pixel_format: PixelFormat = PixelFormat.Mono8
    width: int = 0
    height: int = 0
    offset_x: int = 0
    offset_y: int = 0
    exposure_us: float | None = None
    gain_db: float | None = None
    line_status: int | None = None
    trigger_count: int | None = None
    flags: FrameFlag = FrameFlag.KEYFRAME


class Source(Protocol):
    def describe(self) -> dict[str, Any]:
        """model, serial, sensor, board and the capabilities read from the device."""

    def apply(self, settings: Settings) -> Applied: ...

    def start(self, on_frame: Callable[[Captured], None], on_error: Callable[[str], None]) -> None: ...

    def request_keyframe(self) -> None:
        """Make the next frame decodable on its own (after a dropped frame in a compressed stream)."""

    def stop(self) -> None: ...

    def clock_ns(self) -> int:
        """Now, on the clock that stamps the frames."""

    def close(self) -> None: ...
