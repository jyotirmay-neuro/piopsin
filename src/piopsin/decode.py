"""Received frames back to pixels."""

from __future__ import annotations

from collections import deque

import numpy as np

from piopsin import lossless
from piopsin.protocol import Codec, FrameMeta, PixelFormat, ProtocolError, bytes_per_pixel, significant_bits


def shape(meta: FrameMeta) -> tuple[int, ...]:
    return (meta.height, meta.width, 3) if meta.pixel_format is PixelFormat.BGR8 else (meta.height, meta.width)


class Decoder:
    """Decodes one stream, in order. `push` returns zero or more finished (metadata, pixels) pairs; `flush` returns
    what a video codec still held back."""

    def __init__(self) -> None:
        self._h264 = None

    def push(self, meta: FrameMeta, payload: memoryview) -> list[tuple[FrameMeta, np.ndarray]]:
        if meta.codec is Codec.H264:
            if self._h264 is None:
                self._h264 = _H264()
            return self._h264.push(meta, payload)
        if meta.codec is Codec.RAW:
            dtype = np.dtype("<u2") if significant_bits(meta.pixel_format) > 8 else np.dtype("u1")
            expected = meta.width * meta.height * bytes_per_pixel(meta.pixel_format)
            if len(payload) != expected:
                raise ProtocolError(f"frame holds {len(payload)} bytes, expected {expected}")
            return [(meta, np.frombuffer(payload, dtype=dtype).reshape(shape(meta)))]
        if meta.codec is Codec.LOSSLESS:
            rows = lossless.decompress(payload, meta.width, meta.height, meta.pixel_format)
            return [(meta, rows.reshape(shape(meta)))]
        return [(meta, _jpeg(meta, payload))]

    def flush(self) -> list[tuple[FrameMeta, np.ndarray]]:
        return self._h264.flush() if self._h264 is not None else []


def _jpeg(meta: FrameMeta, payload: memoryview) -> np.ndarray:
    try:
        import cv2
    except ImportError:
        raise ProtocolError("receiving MJPEG needs OpenCV: pip install 'piopsin[client]'") from None
    mode = cv2.IMREAD_COLOR if meta.pixel_format is PixelFormat.BGR8 else cv2.IMREAD_GRAYSCALE
    image = cv2.imdecode(np.frombuffer(payload, np.uint8), mode)
    if image is None or image.shape[:2] != (meta.height, meta.width):
        raise ProtocolError("damaged JPEG frame")
    return image


class _H264:
    def __init__(self) -> None:
        try:
            import av
        except ImportError:
            raise ProtocolError("receiving H.264 needs PyAV: pip install 'piopsin[client]'") from None
        self._av = av
        self._ctx = av.CodecContext.create("h264", "r")
        # Frame threading would hold back one frame per thread; one frame in, one frame out is wanted here.
        self._ctx.thread_type = "SLICE"
        self._ctx.flags |= av.codec.context.Flags.low_delay
        self._waiting: deque[FrameMeta] = deque()

    def push(self, meta: FrameMeta, payload: memoryview) -> list[tuple[FrameMeta, np.ndarray]]:
        packet = self._av.Packet(bytes(payload))
        packet.pts = meta.seq
        self._waiting.append(meta)
        return self._take(packet)

    def flush(self) -> list[tuple[FrameMeta, np.ndarray]]:
        return self._take(None)

    def _take(self, packet) -> list[tuple[FrameMeta, np.ndarray]]:
        try:
            images = self._ctx.decode(packet)
        except self._av.error.FFmpegError as exc:
            raise ProtocolError(f"damaged H.264 frame: {exc}") from None
        out = []
        for image in images:
            while self._waiting and image.pts is not None and self._waiting[0].seq < image.pts:
                self._waiting.popleft()
            if self._waiting:
                meta = self._waiting.popleft()
                out.append((meta, self._pixels(meta, image)))
        return out

    @staticmethod
    def _pixels(meta: FrameMeta, image) -> np.ndarray:
        if meta.pixel_format is PixelFormat.BGR8:
            return image.to_ndarray(format="bgr24")[:meta.height, :meta.width]
        # The luma plane as it is: a conversion to "gray" could rescale the values.
        plane = image.planes[0]
        rows = np.frombuffer(plane, np.uint8).reshape(-1, plane.line_size)
        return rows[:meta.height, :meta.width].copy()
