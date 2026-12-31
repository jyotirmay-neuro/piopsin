"""A camera that may be missing: the service runs without it, says what is wrong, and picks it up when it appears."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from typing import Any

from piopsin.server import board
from piopsin.server.source import Applied, Settings, Source, SourceError

log = logging.getLogger("piopsin.camera")

RETRY_S = 5.0


class RetryingSource:
    """Opens the real camera when it can. After a failure the camera is closed and opened anew for the next use."""

    def __init__(self, make: Callable[[], Source]):
        self._make = make
        self._source: Source | None = None
        self._error = ""
        self._tried = float("-inf")
        self._broken = False
        self._lock = threading.RLock()
        self.pulses = None
        self._open()

    @property
    def problem(self) -> str:
        return "" if self._source is not None else self._error

    def _open(self, now: bool = False) -> Source | None:
        with self._lock:
            if self._broken and self._source is not None:
                source, self._source = self._source, None
                self._broken = False
                try:
                    source.close()
                except Exception as exc:  # noqa: BLE001 - it is being replaced because it does not work
                    log.warning("closing the failed camera: %s", exc)
            if self._source is None and (now or time.monotonic() - self._tried > RETRY_S):
                self._tried = time.monotonic()
                try:
                    self._source = self._make()
                    self._error = ""
                    log.info("camera ready: %s", self._source.describe()["model"])
                except SourceError as exc:
                    if str(exc) != self._error:
                        log.error("%s", exc)
                    self._error = str(exc)
                except Exception as exc:  # noqa: BLE001 - whatever the camera software raises
                    log.exception("the camera could not be opened")
                    self._error = f"the camera could not be opened: {exc}"
            if self._source is not None and hasattr(self._source, "pulses"):
                self._source.pulses = self.pulses
            return self._source

    def _need(self) -> Source:
        source = self._open(now=True)
        if source is None:
            raise SourceError(self._error)
        return source

    def describe(self) -> dict[str, Any]:
        source = self._open()
        if source is not None:
            return source.describe()
        return {"model": f"NO-CAMERA/{board.board()}", "serial": board.serial(), "sensor": "", "board": board.board(),
                "color": "mono", "shutter": "unknown", "width_max": 64, "height_max": 64, "pixel_formats": ["Mono8"],
                "stream_formats": ["raw"], "binning": [1], "fps_max": None, "trigger": [], "tick_hz": 1e9,
                "problem": self._error}

    def apply(self, settings: Settings) -> Applied:
        source = self._need()
        try:
            return source.apply(settings)
        except SourceError as exc:
            self._broken = "no frames" in str(exc)
            raise
        except Exception as exc:
            self._broken = True
            raise SourceError(f"the camera failed: {exc}") from exc

    def start(self, on_frame, on_error) -> None:
        def failed(message: str) -> None:
            self._broken = True
            on_error(message)

        self._need().start(on_frame, failed)

    def request_keyframe(self) -> None:
        if self._source is not None:
            self._source.request_keyframe()

    def stop(self) -> None:
        if self._source is not None:
            self._source.stop()

    def clock_ns(self) -> int:
        return self._source.clock_ns() if self._source is not None else time.clock_gettime_ns(time.CLOCK_BOOTTIME)

    def close(self) -> None:
        with self._lock:
            if self._source is not None:
                self._source.close()
                self._source = None
