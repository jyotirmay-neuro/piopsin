"""The camera module, through Raspberry Pi's camera system (libcamera and picamera2).

Three paths lead from the sensor to the stream:

- Mono8 and BGR8 come from the image processor, with gamma, sharpening, denoising and all other content-dependent
  steps switched off (`imaging.neutral_tuning`);
- Mono10 comes straight from the sensor;
- H.264 and MJPEG are encoded by the video hardware where the board has it, without the pixels passing through Python.

Exposure, gain and frame rate are always fixed. What the camera really holds is read back from its own frames.
"""

from __future__ import annotations

import json
import logging
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import numpy as np

from piopsin import sensors
from piopsin.protocol import Codec, FrameFlag, PixelFormat
from piopsin.server import board, imaging
from piopsin.server.encode import quality_of
from piopsin.server.lines import PwmTrigger
from piopsin.server.source import Applied, Captured, Settings, SourceError

log = logging.getLogger("piopsin.camera")

STALL_S = 4.0
SETTLE_FRAMES = 6
H264_MAX_SIDE = 1920
H264_MAX_PIXEL_RATE = 1920 * 1080 * 30
MJPEG_MAX_BITRATE = 25_000_000
NEVER_MS = 7 * 24 * 3600 * 1000


def quiet_timeout_config(target: str, folder: Path) -> Path:
    """libcamera takes a sensor for dead when no frame comes for a second or so. One that waits for a trigger is not,
    so that timeout is moved out of the way; `PiCamera` watches free-running sensors itself."""
    path = folder / "libcamera.yaml"
    folder.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"version": 1.0, "target": target,
                                "pipeline_handler": {"camera_timeout_value_ms": NEVER_MS}}))
    return path


class PiCamera:
    """A `Source`."""

    def __init__(self, camera_num: int = 0, runtime_dir: Path = Path("/run/piopsin"),
                 modules: Path = Path("/sys/module"), device_tree: Path = board.DEVICE_TREE,
                 video_device: Path = Path("/dev/video11"),
                 pulses: Callable[[int], tuple[int | None, float | None]] | None = None,
                 pwm: PwmTrigger | None = None):
        self._board = board.board(device_tree)
        self._serial = board.serial(device_tree)
        self._modules = modules
        self._video_device = video_device
        self.pulses = pulses                    # timestamp -> (trigger count, pulse width in us), from the I/O lines
        self._pwm = pwm or PwmTrigger()
        target = "pisp" if self._board in ("Pi5", "Pi500", "CM5") else "bcm2835"
        try:
            os.environ.setdefault("LIBCAMERA_RPI_CONFIG_FILE", str(quiet_timeout_config(target, runtime_dir)))
        except OSError as exc:
            log.warning("cannot write the camera configuration (%s); slow triggers may time out", exc)
        try:
            import libcamera
            import picamera2
        except ImportError as exc:
            raise SourceError(f"the camera software is not installed ({exc}): sudo apt install python3-picamera2") \
                from None
        self._libcamera, self._pc2 = libcamera, picamera2
        found = [c for c in picamera2.Picamera2.global_camera_info() if "/usb" not in str(c.get("Id", ""))]
        if not found:
            raise SourceError("no camera module found: check that the flat cable is seated the right way round at both "
                              "ends. Modules that are not detected by themselves need a line in config.txt; see "
                              "'piopsin doctor'")
        if camera_num >= len(found):
            raise SourceError(f"there is no camera {camera_num}; {len(found)} found")
        self._camera_num = found[camera_num]["Num"]
        self._sensor_id = str(found[camera_num]["Model"])
        self.profile = sensors.find(self._sensor_id)
        self._booted_triggered = self.profile.trigger.get("method") == "overlay" and any(
            p.is_file() and p.read_bytes()[-1:] == b"\x01" for p in device_tree.glob("**/trigger-mode"))
        self._cam = picamera2.Picamera2(self._camera_num, tuning=self._tuning())
        self._modes = [m for m in self._cam.sensor_modes if "crop_limits" in m]
        if not self._modes:
            raise SourceError(f"{self._sensor_id}: the camera reports no usable image modes")
        self._mono = not any(str(m["format"]).startswith("S") for m in self._modes)     # SRGGB10 and the like
        self._view = max((tuple(m["crop_limits"]) for m in self._modes), key=lambda c: c[2] * c[3])
        largest = max((m["size"] for m in self._modes), key=lambda s: s[0] * s[1])
        self._base = self.profile.base_size or tuple(largest)
        controls = self._cam.camera_controls
        self._gain_limits = tuple(imaging.gain_to_db(g) for g in controls["AnalogueGain"][:2])
        self._exposure_limits = tuple(float(v) for v in controls["ExposureTime"][:2])
        self._applied: dict[str, Any] = {}
        self._geometry: imaging.Geometry | None = None
        self._hardware = None
        self._counter = imaging.FrameCounter(None)
        self._on_frame: Callable[[Captured], None] | None = None
        self._last_frame_at = 0.0
        self._running = threading.Event()
        self._watch: threading.Thread | None = None
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ description

    def _tuning(self) -> dict[str, Any] | None:
        """The stock tuning for this sensor without the steps that would falsify brightness."""
        load = self._pc2.Picamera2.load_tuning_file
        names = [f"{self._sensor_id}_mono.json", f"{self._sensor_id}.json"]
        if self._sensor_id == "imx296" and not self._is_mono_imx296():
            names.reverse()
        for name in names:
            try:
                return imaging.neutral_tuning(load(name))
            except (RuntimeError, OSError):
                continue
        log.warning("%s: no tuning file found; the camera system's default image processing applies", self._sensor_id)
        return None

    def _is_mono_imx296(self) -> bool:
        """The same sensor name covers a mono and a colour version; only the raw format tells them apart."""
        with self._pc2.Picamera2(self._camera_num) as probe:
            return not str(probe.sensor_format).startswith("S")

    @property
    def _has_video_hardware(self) -> bool:
        return self._video_device.exists() and self._board not in ("Pi5", "Pi500", "CM5")

    @property
    def model(self) -> str:
        return f"{self.profile.model}-{'M' if self._mono else 'C'}/{self._board}"

    def triggers(self) -> list[str]:
        """Trigger modes possible right now."""
        t = self.profile.trigger
        possible = (t.get("method") == "module"
                    and (self._modules / t["module"] / "parameters" / "trigger_mode").exists()) \
            or (t.get("method") == "overlay" and self.boot_trigger())
        if not possible:
            return []
        return ["external", "internal"] if self._pwm.available else ["external"]

    def boot_trigger(self) -> bool:
        """Was the system started with this sensor in trigger mode (sensors that can only change at boot)?"""
        return self._booted_triggered

    def describe(self) -> dict[str, Any]:
        fastest = max(m["fps"] for m in self._modes)
        hardware = ["h264", "mjpeg"] if self._has_video_hardware else []
        formats = ["Mono8", "Mono10"] if self._mono else ["Mono8", "BGR8"]
        return {
            "model": self.model, "serial": self._serial, "sensor": self._sensor_id, "sensor_title": self.profile.title,
            "color": "mono" if self._mono else "color", "shutter": self.profile.shutter, "board": self._board,
            "width_max": self._base[0], "height_max": self._base[1], "pixel_formats": formats,
            "stream_formats": ["raw", "lossless", "mjpeg", "h264"], "native_stream_formats": ["raw", *hardware],
            "binning": [1, 2], "roi_increments": [2, 2, 2, 2], "fps_max": fastest,
            "exposure_us": list(self._exposure_limits), "gain_db": list(self._gain_limits),
            "trigger": self.triggers(), "tick_hz": 1e9}

    # ------------------------------------------------------------------ settings

    def apply(self, settings: Settings) -> Applied:
        with self._lock:
            if self._running.is_set():
                raise SourceError("the camera is running")
            warnings: list[str] = []
            s = self._checked(settings, warnings)
            g = imaging.geometry(self._base, self._view, s.roi, s.binning)
            bits = 10 if s.pixel_format == "Mono10" else 8
            mode = imaging.choose_mode(self._modes, self._base, 1 if bits == 10 else s.binning, s.fps, bits)
            if s.trigger == "off" and mode["fps"] < s.fps * 0.999:
                warnings.append(f"fps {s.fps:g} is more than this sensor does at this size; it uses {mode['fps']:g}")
                s = replace(s, fps=float(mode["fps"]))
            self._set_trigger(s.trigger)
            self._configure(s, g, mode)
            self._geometry = g
            held = {"exposure_us": s.exposure_us, "gain_db": s.gain_db, "fps": s.fps, "roi": list(g.roi),
                    "binning": s.binning, "pixel_format": s.pixel_format, "stream_format": s.stream_format,
                    "quality": s.quality, "trigger": s.trigger,
                    "sensor_mode": f"{mode['size'][0]}x{mode['size'][1]} {mode['bit_depth']} bit"}
            if s.trigger == "off":
                self._read_back(held, s, warnings)
            elif s.trigger == "internal":
                held["fps"], held["exposure_us"] = self._pulse_train(s, mode)[2:]
            elif self.profile.trigger.get("exposure") == "pulse":
                held["exposure_us"] = None          # each trigger pulse sets it
            self._applied = held
            return Applied(dict(held), warnings)

    def _checked(self, s: Settings, warnings: list[str]) -> Settings:
        def clamp(name, value, limits, default):
            value = float(default if value is None else value)
            held = min(max(value, limits[0]), limits[1])
            if abs(held - value) > 1e-6 * max(1.0, abs(value)):
                warnings.append(f"{name} {value:g} is outside {limits[0]:g}..{limits[1]:g}; the camera uses {held:g}")
            return held

        if s.binning not in (1, 2):
            warnings.append(f"binning {s.binning} is not available; the camera uses 1")
            s = replace(s, binning=1)
        formats = self.describe()["pixel_formats"]
        if s.pixel_format not in formats:
            raise SourceError(f"pixel format {s.pixel_format} is not available (this camera has {', '.join(formats)})")
        if s.trigger not in ("off", *self.triggers()):
            raise SourceError(self._why_no_trigger())
        if s.pixel_format == "Mono10":
            if s.stream_format in ("mjpeg", "h264"):
                raise SourceError(f"{s.stream_format} carries 8 bits per pixel; use raw or lossless with Mono10")
            if s.binning != 1:
                raise SourceError("Mono10 comes straight from the sensor and cannot be binned")
        fps = clamp("fps", s.fps, (0.1, 1000.0), 30.0)
        limits = self._exposure_limits if s.trigger != "off" else \
            (self._exposure_limits[0], min(self._exposure_limits[1], 1e6 / fps))
        return replace(s, fps=fps, exposure_us=clamp("exposure_us", s.exposure_us, limits, min(5000.0, limits[1])),
                       gain_db=clamp("gain_db", s.gain_db, self._gain_limits, 0.0))

    def _pulse_train(self, s: Settings, mode: dict[str, Any]) -> tuple[float, str, float, float]:
        """(pulse length in us, active level, fps, exposure in us) for pulses this camera makes itself."""
        t = self.profile.trigger
        if s.fps > mode["fps"]:
            raise SourceError(f"this sensor takes at most {mode['fps']:g} triggered frames per second at this size")
        fps = 1e9 / round(1e9 / s.fps)
        if t["exposure"] == "pulse":
            offset = t.get("exposure_offset_us", 0.0)
            pulse = max(1.0, round(s.exposure_us - offset, 3))
            return pulse, t["active"], fps, pulse + offset
        return min(1000.0, 5e5 / s.fps), t["active"], fps, s.exposure_us

    def _why_no_trigger(self) -> str:
        t = self.profile.trigger
        if not t:
            return (f"the {self.profile.title} sensor has no trigger input: a TTL signal can start and stop it, but not "
                    "take single frames")
        if t["method"] == "overlay":
            return ("this sensor changes to trigger mode only at start-up: run 'piopsin setup --trigger external' and "
                    "restart the camera")
        return f"the kernel driver of the {self.profile.title} sensor offers no trigger mode"

    def _set_trigger(self, trigger: str) -> None:
        t = self.profile.trigger
        if t.get("method") == "module":
            path = self._modules / t["module"] / "parameters" / "trigger_mode"
            if not path.exists():
                return
            value = str(0 if trigger == "off" else t["on"])
            if path.read_text().strip() != value:
                try:
                    path.write_text(value)
                except OSError as exc:
                    raise SourceError(f"cannot change the trigger mode: {exc}") from None
        elif t.get("method") == "overlay" and trigger == "off" and self.boot_trigger():
            raise SourceError("this sensor was started in trigger mode and sends no frames by itself: use an external "
                              "trigger, or run 'piopsin setup --trigger off' and restart the camera")

    def _configure(self, s: Settings, g: imaging.Geometry, mode: dict[str, Any]) -> None:
        lc, cam = self._libcamera, self._cam
        frame_us = round(1e6 / s.fps)
        controls: dict[str, Any] = {
            "AeEnable": False, "ExposureTime": round(s.exposure_us), "AnalogueGain": imaging.db_to_gain(s.gain_db),
            "ScalerCrop": g.crop, "NoiseReductionMode": lc.controls.draft.NoiseReductionModeEnum.Off,
            "Sharpness": 0.0, "Contrast": 1.0, "Brightness": 0.0}
        if s.trigger == "off":
            controls["FrameDurationLimits"] = (frame_us, frame_us)
        else:
            # The pulse decides when a frame is taken; this only must not be in its way.
            shortest = round(1e6 / mode["fps"])
            controls["FrameDurationLimits"] = (shortest, shortest)
        if not self._mono:
            controls |= {"AwbEnable": False, "ColourGains": (2.0, 1.7),
                         "Saturation": 0.0 if s.pixel_format == "Mono8" else 1.0}
        if "AfMode" in cam.camera_controls:
            controls["AfMode"] = lc.controls.AfModeEnum.Manual      # a moving lens would change the image scale
        controls = {k: v for k, v in controls.items() if k in cam.camera_controls or k == "FrameDurationLimits"}
        config = cam.create_video_configuration(
            main={"format": "RGB888" if s.pixel_format == "BGR8" else "YUV420", "size": g.size, "preserve_ar": False},
            raw={"format": str(mode["unpacked"] if s.pixel_format == "Mono10" else mode["format"]), "size": mode["size"]},
            sensor={"output_size": mode["size"], "bit_depth": mode["bit_depth"]},
            colour_space=lc.ColorSpace.Sycc(), buffer_count=8, queue=False, display=None, encode=None, controls=controls)
        try:
            cam.configure(config)
        except RuntimeError as exc:
            raise SourceError(f"the camera refused these settings: {exc}") from None
        got = cam.camera_configuration()["main"]["size"]
        if tuple(got) != g.size:
            raise SourceError(f"the camera would deliver {got[0]}x{got[1]} instead of {g.size[0]}x{g.size[1]}")
        self._start_controls = controls

    def _read_back(self, held: dict[str, Any], s: Settings, warnings: list[str]) -> None:
        """Run the camera briefly and take exposure, gain and frame time from its own frames."""
        cam = self._cam
        cam.start(show_preview=False)
        try:
            meta: dict[str, Any] = {}
            for _ in range(SETTLE_FRAMES):
                job = cam.capture_metadata(wait=False)
                meta = cam.wait(job, timeout=max(3.0, 5.0 / s.fps))
        except TimeoutError:
            raise SourceError("the camera module sends no frames: check its cable") from None
        finally:
            cam.stop()
        exposure, gain = _exposure(meta), _gain(meta)
        if exposure is not None:
            held["exposure_us"] = exposure
            if abs(exposure - s.exposure_us) > max(30.0, 0.02 * s.exposure_us):
                warnings.append(f"exposure {s.exposure_us:g} us was asked for; the camera holds {exposure:g} us")
        if gain is not None:
            held["gain_db"] = gain
            if abs(gain - s.gain_db) > 0.5:
                warnings.append(f"gain {s.gain_db:g} dB was asked for; the camera holds {gain:.2f} dB")
        if meta.get("FrameDuration"):
            held["fps"] = 1e6 / meta["FrameDuration"]
            if abs(held["fps"] - s.fps) > 0.01 * s.fps:
                warnings.append(f"fps {s.fps:g} was asked for; the camera runs at {held['fps']:.3f}")

    # ------------------------------------------------------------------ running

    def start(self, on_frame: Callable[[Captured], None], on_error: Callable[[str], None]) -> None:
        with self._lock:
            if not self._applied:
                raise SourceError("the camera has no settings yet")
            a = self._applied
            triggered = a["trigger"] != "off"
            self._counter = imaging.FrameCounter(None if triggered else 1e9 / a["fps"])
            self._on_frame = on_frame
            self._hardware = self._make_hardware(a, on_frame) if a["stream_format"] in ("h264", "mjpeg") \
                and self._has_video_hardware else None
            if a["trigger"] == "internal":
                self._pulse = self._pulse_train(Settings(fps=a["fps"], exposure_us=a["exposure_us"]), {"fps": 1e9})
            self._cam.set_controls(self._start_controls)
            self._cam.post_callback = self._completed
            self._last_frame_at = time.monotonic()
            self._running.set()
            try:
                self._cam.start(show_preview=False)
            except Exception as exc:
                self._running.clear()
                raise SourceError(f"the camera did not start: {exc}") from None
            if a["trigger"] == "internal":
                pulse = self._pulse
                self._pwm.start(pulse[2], pulse[0], pulse[1])
            if a["trigger"] != "external":
                self._watch = threading.Thread(target=self._watch_loop, args=(on_error, 5.0 / a["fps"]),
                                               name="camera-watch", daemon=True)
                self._watch.start()

    def _completed(self, request) -> None:
        """Called by picamera2 for every frame, on its thread; the next frame waits until this returns."""
        if not self._running.is_set():
            return
        self._last_frame_at = time.monotonic()
        a, g = self._applied, self._geometry
        meta = request.get_metadata()
        timestamp = int(meta["SensorTimestamp"])
        count, pulse_us = self.pulses(timestamp) if self.pulses is not None else (None, None)
        exposure = _exposure(meta)
        if a["trigger"] == "internal":
            exposure = a["exposure_us"]
        elif a["trigger"] == "external" and self.profile.trigger.get("exposure") == "pulse":
            exposure = None if pulse_us is None else pulse_us + self.profile.trigger.get("exposure_offset_us", 0.0)
        frame = Captured(
            frame_id=self._counter.next(self._sequence(request), timestamp), timestamp_ns=timestamp, data=b"",
            pixel_format=PixelFormat[a["pixel_format"]], width=g.size[0], height=g.size[1], offset_x=g.roi[0],
            offset_y=g.roi[1], exposure_us=exposure, gain_db=_gain(meta), trigger_count=count)
        if self._hardware is not None:
            self._hardware.submit(request, frame)
        else:
            self._on_frame(replace(frame, data=self._pixels(request, a["pixel_format"], g)))

    def _sequence(self, request) -> int | None:
        """The receiver's own count of frames sent by the sensor."""
        try:
            return int(request.request.buffers[request.stream_map["raw"]].metadata.sequence)
        except (KeyError, AttributeError, TypeError):
            return None

    def _pixels(self, request, pixel_format: str, g: imaging.Geometry) -> bytes:
        name = "raw" if pixel_format == "Mono10" else "main"
        config = request.config[name]
        w, h = g.size
        with self._pc2.MappedArray(request, name, reshape=False) as mapped:
            buffer = np.asarray(mapped.array).reshape(-1)
            if pixel_format == "Mono10":
                sx, sy = config["size"][0] / self._base[0], config["size"][1] / self._base[1]
                return imaging.unpack_raw(buffer, str(config["format"]), config["stride"], round(g.roi[0] * sx),
                                          round(g.roi[1] * sy), w, h).tobytes()
            return imaging.crop_plane(buffer, config["stride"], w * (3 if pixel_format == "BGR8" else 1), h).tobytes()

    def _watch_loop(self, on_error: Callable[[str], None], patience_s: float) -> None:
        limit = max(STALL_S, patience_s)
        while self._running.is_set():
            time.sleep(0.25)
            if self._running.is_set() and time.monotonic() - self._last_frame_at > limit:
                on_error(f"the camera module has sent no frame for {limit:.0f} s: check its cable")
                return

    def request_keyframe(self) -> None:
        if self._hardware is not None:
            self._hardware.request_keyframe()

    def stop(self) -> None:
        with self._lock:
            if not self._running.is_set():
                return
            if self._applied.get("trigger") == "internal":
                self._pwm.stop()
            self._running.clear()
            self._cam.stop()
            self._cam.post_callback = None
            if self._hardware is not None:
                self._hardware.stop()
                self._hardware = None

    def clock_ns(self) -> int:
        return time.clock_gettime_ns(time.CLOCK_BOOTTIME)

    def close(self) -> None:
        self.stop()
        self._cam.close()

    # ------------------------------------------------------------------ video hardware

    def _make_hardware(self, a: dict[str, Any], on_frame: Callable[[Captured], None]) -> HardwareEncoder:
        from picamera2 import encoders

        (w, h), fps = self._geometry.size, a["fps"]
        quality = quality_of(a["stream_format"], int(a["quality"] or 0))
        if a["stream_format"] == "h264":
            if max(w, h) > H264_MAX_SIDE:
                raise SourceError(f"the H.264 hardware takes at most {H264_MAX_SIDE} pixels per side, not {w}x{h}: use a "
                                  "crop or binning")
            if w * h * fps > 1.25 * H264_MAX_PIXEL_RATE:
                raise SourceError(f"{w}x{h} at {fps:g} fps is more than the H.264 hardware encodes: at most about "
                                  f"{H264_MAX_PIXEL_RATE / (w * h):.0f} fps at this size")
            make = lambda base: base(qp=quality, repeat=True, iperiod=max(1, round(fps)), framerate=fps,  # noqa: E731
                                     profile="high")
            return HardwareEncoder(encoders.H264Encoder, make, Codec.H264, self._cam, on_frame)
        bitrate = min(MJPEG_MAX_BITRATE, imaging.jpeg_bitrate(w, h, fps, quality))
        return HardwareEncoder(encoders.MJPEGEncoder, lambda base: base(bitrate=bitrate), Codec.MJPEG, self._cam, on_frame)


class HardwareEncoder:
    """picamera2's hardware encoder, handing each encoded frame back together with what is known about it.

    The encoder returns only a timestamp with its output, so that is what finds the frame it belongs to. A frame the
    encoder swallows leaves a gap in the frame numbers like any other loss."""

    def __init__(self, base: type, make: Callable[[type], Any], codec: Codec, cam: Any,
                 on_frame: Callable[[Captured], None]):
        self._codec, self._on_frame = codec, on_frame
        self._waiting: OrderedDict[int, Captured] = OrderedDict()
        self._lock = threading.Lock()
        outer = self

        class Tagged(base):
            def _timestamp(self, request):
                return request.request.metadata[_sensor_timestamp()] // 1000

            def outputframe(self, frame, keyframe=True, timestamp=None, *_args, **_kwargs):
                outer._encoded(bytes(frame), keyframe, timestamp)

        def _sensor_timestamp():
            import libcamera

            return libcamera.controls.SensorTimestamp

        encoder = self._encoder = make(Tagged)
        config = cam.camera_configuration()["main"]
        encoder.name = "main"
        encoder.width, encoder.height = config["size"]
        encoder.format, encoder.stride = config["format"], config["stride"]
        encoder.start()

    def submit(self, request, frame: Captured) -> None:
        with self._lock:
            self._waiting[frame.timestamp_ns // 1000] = frame
        self._encoder.encode("main", request)

    def _encoded(self, data: bytes, keyframe: bool, timestamp: int) -> None:
        with self._lock:
            if timestamp not in self._waiting:
                log.error("the encoder returned a frame nobody gave it (timestamp %s)", timestamp)
                return
            while True:
                t, frame = self._waiting.popitem(last=False)
                if t == timestamp:
                    break
        key = keyframe or self._codec is Codec.MJPEG
        self._on_frame(replace(frame, data=data, codec=self._codec, flags=FrameFlag.KEYFRAME if key else FrameFlag.NONE))

    def request_keyframe(self) -> None:
        force = getattr(self._encoder, "force_key_frame", None)
        if force is not None:
            force()             # otherwise the next regular one comes within a second

    def stop(self) -> None:
        self._encoder.stop()


def _exposure(meta: dict[str, Any]) -> float | None:
    value = meta.get("ExposureTime")
    return float(value) if value else None


def _gain(meta: dict[str, Any]) -> float | None:
    value = meta.get("AnalogueGain")
    return round(imaging.gain_to_db(value * meta.get("DigitalGain", 1.0)), 3) if value else None
