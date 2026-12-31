"""Writing received frames to files, for streams fetched outside camrec."""

from __future__ import annotations

import csv
from pathlib import Path

import numpy as np

from piopsin.client import BadFrame, Camera, Frame, StreamEnded
from piopsin.protocol import FrameMeta, PixelFormat

COLUMNS = ("index", "frame_id", "timestamp_ns", "exposure_us", "gain_db", "line_status", "trigger_count")
_PIX_FMT = {PixelFormat.Mono8: "gray", PixelFormat.Mono10: "gray10le", PixelFormat.BGR8: "bgr0"}


class VideoWriter:
    """An exact (FFV1) video plus one CSV row per frame."""

    def __init__(self, path: Path, fps: float):
        try:
            import av
        except ImportError:
            raise RuntimeError("writing video needs PyAV: pip install 'piopsin[client]'") from None
        self._av = av
        self._path, self._fps = path, max(1, round(fps))
        self._container = None
        self._csv_file = open(path.with_suffix(".csv"), "w", newline="", encoding="utf-8")  # noqa: SIM115
        self._csv = csv.writer(self._csv_file)
        self._csv.writerow(COLUMNS)
        self.frames = 0

    def _open(self, meta: FrameMeta) -> None:
        self._container = self._av.open(str(self._path), "w")
        self._stream = self._container.add_stream("ffv1", rate=self._fps)
        codec = self._stream.codec_context
        codec.width, codec.height = meta.width, meta.height
        self._pix_fmt = codec.pix_fmt = _PIX_FMT.get(meta.pixel_format, "gray")

    def write(self, meta: FrameMeta, pixels: np.ndarray) -> None:
        if self._container is None:
            self._open(meta)
        if pixels.ndim == 3:
            image = self._av.VideoFrame.from_ndarray(np.ascontiguousarray(pixels), format="bgr24")
            image = image.reformat(format=self._pix_fmt)
        else:
            image = self._av.VideoFrame(meta.width, meta.height, self._pix_fmt)
            plane = image.planes[0]
            rows = np.frombuffer(plane, np.uint8).reshape(-1, plane.line_size)
            data = np.ascontiguousarray(pixels).view(np.uint8).reshape(meta.height, -1)
            rows[:meta.height, :data.shape[1]] = data
        image.pts = self.frames
        self._container.mux(self._stream.encode(image))
        self._csv.writerow([self.frames, meta.frame_id, meta.timestamp_ns, *("" if v is None else v for v in (
            meta.exposure_us, meta.gain_db, meta.line_status, meta.trigger_count))])
        self.frames += 1

    def close(self) -> None:
        if self._container is not None:
            self._container.mux(self._stream.encode(None))
            self._container.close()
        self._csv_file.close()


def fetch(camera: Camera, entry: dict, folder: Path, progress=lambda n, total: None) -> tuple[Path, int, int]:
    """Save one retained stream: (video path, frames written, frames that could not be decoded)."""
    settings = entry["manifest"].get("settings") or {}
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{camera.device['serial']}_{entry['id']}.mkv"
    writer = VideoWriter(path, float(settings.get("fps") or 30.0))
    bad = 0
    try:
        camera.fetch(entry["id"])
        while True:
            item: Frame | BadFrame | None = camera.read(30.0)
            if item is None:
                raise RuntimeError("the camera stopped answering")
            if isinstance(item, BadFrame):
                bad += 1
                continue
            writer.write(item.meta, item.pixels)
            item.release()
            progress(writer.frames, entry["records"])
    except StreamEnded:
        pass
    finally:
        writer.close()
    return path, writer.frames, bad
