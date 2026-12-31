"""Stream encoders that run on the processor, for formats the camera pipeline does not produce itself.

An encoder turns one `Captured` frame into one encoded `Captured` frame. Encoders without memory between frames
(`parallel = True`) may be called from several threads at once.
"""

from __future__ import annotations

from dataclasses import replace

import numpy as np

from piopsin import lossless
from piopsin.protocol import Codec, FrameFlag, PixelFormat
from piopsin.server.source import Captured, SourceError

STREAM_FORMATS = ("raw", "lossless", "mjpeg", "h264")
CODEC_OF = {"raw": Codec.RAW, "lossless": Codec.LOSSLESS, "mjpeg": Codec.MJPEG, "h264": Codec.H264}
DEFAULT_QUALITY = {"raw": 0, "lossless": 0, "mjpeg": 90, "h264": 23}     # JPEG quality; H.264 quantiser


def quality_of(stream_format: str, quality: int) -> int:
    return quality or DEFAULT_QUALITY[stream_format]


class RawEncoder:
    parallel = True

    def encode(self, frame: Captured) -> Captured:
        return frame

    def close(self) -> None:
        pass


class LosslessEncoder(RawEncoder):
    def encode(self, frame: Captured) -> Captured:
        return replace(frame, codec=Codec.LOSSLESS,
                       data=lossless.compress(frame.data, frame.width, frame.height, frame.pixel_format))


class JpegEncoder(RawEncoder):
    def __init__(self, quality: int):
        self._quality = quality_of("mjpeg", quality)
        self._simple = self._cv2 = None
        try:
            import simplejpeg  # comes with picamera2 and is the faster one
            self._simple = simplejpeg
        except ImportError:
            try:
                import cv2
                self._cv2 = cv2
            except ImportError:
                raise SourceError("MJPEG on the processor needs simplejpeg or OpenCV (python3-simplejpeg)") from None

    def encode(self, frame: Captured) -> Captured:
        if frame.pixel_format not in (PixelFormat.Mono8, PixelFormat.BGR8):
            raise SourceError(f"MJPEG needs Mono8 or BGR8, not {frame.pixel_format.name}")
        color = frame.pixel_format is PixelFormat.BGR8
        if self._simple is not None:
            image = np.frombuffer(frame.data, np.uint8).reshape(frame.height, frame.width, 3 if color else 1)
            return replace(frame, codec=Codec.MJPEG, data=self._simple.encode_jpeg(
                np.ascontiguousarray(image), quality=self._quality, colorspace="BGR" if color else "GRAY"))
        shape = (frame.height, frame.width, 3) if color else (frame.height, frame.width)
        ok, data = self._cv2.imencode(".jpg", np.frombuffer(frame.data, np.uint8).reshape(shape),
                                      [self._cv2.IMWRITE_JPEG_QUALITY, self._quality])
        if not ok:
            raise SourceError("JPEG encoding failed")
        return replace(frame, codec=Codec.MJPEG, data=data.tobytes())


class H264Encoder(RawEncoder):
    """libx264 through PyAV, for boards without a hardware encoder. One packet per frame, no reordering."""

    parallel = False

    def __init__(self, width: int, height: int, fps: float, quality: int, preset: str = "ultrafast"):
        try:
            import av
        except ImportError:
            raise SourceError("H.264 on the processor needs PyAV (python3-av)") from None
        if width % 2 or height % 2:
            raise SourceError("H.264 needs an even width and height")
        self._av = av
        self._force_key = False
        self._n = 0
        ctx = self._ctx = av.CodecContext.create("libx264", "w")
        ctx.width, ctx.height, ctx.pix_fmt = width, height, "yuv420p"
        ctx.framerate = max(1, round(fps))
        ctx.gop_size = max(1, round(fps))
        ctx.max_b_frames = 0
        ctx.options = {"preset": preset, "tune": "zerolatency", "qp": str(quality_of("h264", quality)),
                       "x264-params": "fullrange=on:repeat-headers=1"}

    def request_keyframe(self) -> None:
        self._force_key = True

    def encode(self, frame: Captured) -> Captured:
        if frame.pixel_format is PixelFormat.Mono8:
            image = self._av.VideoFrame(frame.width, frame.height, "yuv420p")
            luma = np.frombuffer(frame.data, np.uint8).reshape(frame.height, frame.width)
            plane = image.planes[0]
            np.frombuffer(plane, np.uint8).reshape(-1, plane.line_size)[:frame.height, :frame.width] = luma
            for p in image.planes[1:]:
                np.frombuffer(p, np.uint8)[:] = 128
        elif frame.pixel_format is PixelFormat.BGR8:
            image = self._av.VideoFrame.from_ndarray(
                np.frombuffer(frame.data, np.uint8).reshape(frame.height, frame.width, 3), format="bgr24"
            ).reformat(format="yuv420p", dst_color_range="JPEG")
        else:
            raise SourceError(f"H.264 needs Mono8 or BGR8, not {frame.pixel_format.name}")
        image.pts = self._n
        self._n += 1
        if self._force_key:
            image.pict_type = self._av.video.frame.PictureType.I
            self._force_key = False
        packets = self._ctx.encode(image)
        if len(packets) != 1:
            raise SourceError(f"the H.264 encoder returned {len(packets)} packets for one frame")
        flags = FrameFlag.KEYFRAME if packets[0].is_keyframe else FrameFlag.NONE
        return replace(frame, codec=Codec.H264, data=bytes(packets[0]), flags=flags)


def make_encoder(stream_format: str, quality: int, width: int, height: int, fps: float):
    if stream_format == "raw":
        return RawEncoder()
    if stream_format == "lossless":
        return LosslessEncoder()
    if stream_format == "mjpeg":
        return JpegEncoder(quality)
    if stream_format == "h264":
        return H264Encoder(width, height, fps, quality)
    raise SourceError(f"unknown stream format {stream_format!r} (use {', '.join(STREAM_FORMATS)})")
