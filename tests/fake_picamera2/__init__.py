"""Stand-ins for `picamera2` and `libcamera`, with the parts of their interface piopsin uses.

Written after the picamera2 source, so that piopsin's own logic can be tested without a Raspberry Pi. They say nothing
about how real hardware behaves."""

from __future__ import annotations

import json
import queue
import sys
import threading
import time
import types
from concurrent.futures import Future

import numpy as np

STRIDE_ALIGN = 64
SensorTimestamp = "SensorTimestamp-id"


class Sensor:
    """What is "plugged in"; tests change it."""

    model = "imx296"
    mono = True
    modes = [((1456, 1088), 10, 60.38, (0, 0, 1456, 1088))]
    exposure = (29, 15_534_385, None)
    gain = (1.0, 251.18, None)
    silent = False              # sends no frames
    skip: set[int] = set()      # sensor frame numbers the program never sees
    exposure_step = 14.8
    tunings = {"imx296_mono.json": {"version": 2.0, "algorithms": [
        {"rpi.black_level": {"black_level": 3840}}, {"rpi.contrast": {"ce_enable": 1, "gamma_curve": [0, 0, 9, 99]}},
        {"rpi.sharpen": {"strength": 1.0}}, {"rpi.alsc": {}}]}}
    instances: list = []


def content(sequence: int, width: int, height: int) -> np.ndarray:
    return ((np.arange(width)[None, :] + np.arange(height)[:, None] * 3 + sequence * 7) % 251).astype(np.uint8)


class _Enum:
    def __getattr__(self, name):
        return name


class ColorSpace:
    @staticmethod
    def Sycc():
        return "sYCC"


class RawFormat(str):
    pass


class Picamera2:
    def __init__(self, num=0, tuning=None):
        self.tuning = tuning
        self.post_callback = None
        self.started = False
        self.config = None
        self.set = {}
        self._jobs: queue.Queue = queue.Queue()
        self._thread = None
        self.closed = False
        Sensor.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.close()

    @staticmethod
    def global_camera_info():
        return [{"Model": Sensor.model, "Num": 0, "Id": "/base/soc/i2c0mux/i2c@1/x@1a"}] if Sensor.model else []

    @staticmethod
    def load_tuning_file(name, dir=None):
        if name not in Sensor.tunings:
            raise RuntimeError("Tuning file not found")
        return json.loads(json.dumps(Sensor.tunings[name]))

    @property
    def _prefix(self):
        return "R" if Sensor.mono else "SRGGB"

    @property
    def sensor_format(self):
        return f"{self._prefix}10_CSI2P"

    @property
    def sensor_modes(self):
        return [{"format": RawFormat(f"{self._prefix}{b}" + ("_CSI2P" if b > 8 else "")), "unpacked": f"{self._prefix}{b}",
                 "bit_depth": b, "size": size, "fps": fps, "crop_limits": crop, "exposure_limits": Sensor.exposure[:2]}
                for size, b, fps, crop in Sensor.modes]

    @property
    def camera_controls(self):
        c = {"ExposureTime": Sensor.exposure, "AnalogueGain": Sensor.gain, "ScalerCrop": ((0, 0, 64, 64), (), ()),
             "AeEnable": (False, True, True), "NoiseReductionMode": (0, 4, 0), "Sharpness": (0, 16, 1),
             "Contrast": (0, 32, 1), "Brightness": (-1, 1, 0), "FrameDurationLimits": (16561, 1e8, None)}
        if not Sensor.mono:
            c |= {"AwbEnable": 1, "ColourGains": 1, "Saturation": 1}
        return c

    def create_video_configuration(self, main, raw, sensor, colour_space, buffer_count, queue, display, encode, controls):
        assert colour_space == "sYCC"
        return {"main": dict(main), "raw": dict(raw), "sensor": sensor, "controls": controls, "queue": queue}

    def configure(self, config):
        if self.started:
            raise RuntimeError("Camera must be stopped before configuring")
        m = config["main"]
        bpp = 3 if m["format"] == "RGB888" else 1
        m["stride"] = -(-m["size"][0] * bpp // STRIDE_ALIGN) * STRIDE_ALIGN
        r = config["raw"]
        width = r["size"][0] * 5 // 4 if r["format"].endswith("_CSI2P") else r["size"][0] * 2
        r["stride"] = -(-width // 32) * 32
        self.config = config
        self.set = dict(config["controls"])

    def camera_configuration(self):
        return self.config

    def set_controls(self, controls):
        self.set.update(controls)

    def start(self, show_preview=None):
        assert show_preview is False
        self.started = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self):
        if self.started:
            self.started = False
            self._thread.join()

    def close(self):
        self.stop()
        self.closed = True

    def capture_metadata(self, wait=True):
        assert wait is False
        job = Future()
        self._jobs.put(job)
        return job

    def wait(self, job, timeout=None):
        return job.result(timeout)

    def _loop(self):
        period = self.set["FrameDurationLimits"][0] / 1e6
        t0, n = time.clock_gettime_ns(time.CLOCK_BOOTTIME), 0
        while self.started:
            time.sleep(max(0.0, t0 / 1e9 + n * period - time.clock_gettime(time.CLOCK_BOOTTIME)))
            if not Sensor.silent and n not in Sensor.skip:
                r = Request(self, n, t0 + round(n * period * 1e9))
                while not self._jobs.empty():
                    self._jobs.get().set_result(r.get_metadata())
                if self.post_callback:
                    self.post_callback(r)
            n += 1


class Request:
    def __init__(self, cam, sequence, timestamp):
        self.cam, self.sequence, self.config = cam, sequence, cam.config
        step = Sensor.exposure_step
        self._meta = {"SensorTimestamp": timestamp, "ExposureTime": int(cam.set["ExposureTime"] // step * step),
                      "AnalogueGain": round(cam.set["AnalogueGain"], 3), "DigitalGain": 1.0,
                      "FrameDuration": cam.set["FrameDurationLimits"][0]}
        buffer = types.SimpleNamespace(metadata=types.SimpleNamespace(sequence=sequence))
        self.stream_map = {"main": "main-stream", "raw": "raw-stream"}
        self.request = types.SimpleNamespace(buffers={"raw-stream": buffer}, metadata={SensorTimestamp: timestamp})

    def get_metadata(self):
        return dict(self._meta)

    def buffer(self, name):
        c = self.config[name]
        (w, h), stride = c["size"], c["stride"]
        if name == "main":
            channels = 3 if c["format"] == "RGB888" else 1
            out = np.full((h if channels == 3 else h * 3 // 2, stride), 128, np.uint8)
            out[:h, :w * channels] = content(self.sequence, w * channels, h)
            return out.reshape(-1)
        v = content(self.sequence, w, h).astype(np.uint16) * 4 + 1
        if c["format"].endswith("_CSI2P"):
            out = np.zeros((h, stride), np.uint8)
            g = v.reshape(h, -1, 4)
            packed = np.concatenate([(g >> 2), ((g & 3) << np.array([0, 2, 4, 6])).sum(2, keepdims=True)], 2)
            out[:, :w * 5 // 4] = packed.reshape(h, -1)
        else:
            out = np.zeros((h, stride // 2), "<u2")
            out[:, :w] = v
        return out.view(np.uint8).reshape(-1)


class MappedArray:
    def __init__(self, request, name, reshape=True):
        assert reshape is False
        self.array = request.buffer(name)

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.array = None


class Encoder:
    """Like picamera2's V4L2Encoder: encodes on its own thread and returns only data, a flag and the timestamp."""

    swallow: set[int] = set()
    created: list = []

    def __init__(self, **kw):
        self.options = kw
        self._requests = queue.Queue()
        self._force = True
        Encoder.created.append(self)

    def start(self, quality=None):
        self._n = 0
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def encode(self, stream, request):
        self._requests.put((self._timestamp(request), request))

    def _run(self):
        while (item := self._requests.get()) is not None:
            timestamp, request = item
            time.sleep(0.001)
            if request.sequence in Encoder.swallow:
                continue
            key, self._force = self._force or self._n % 30 == 0, False
            self._n += 1
            self.outputframe(memoryview(b"frame %d" % request.sequence), key, timestamp)

    def force_key_frame(self):
        self._force = True

    def stop(self):
        self._requests.put(None)
        self._thread.join()


class H264Encoder(Encoder):
    pass


class MJPEGEncoder(Encoder):
    pass


def install(monkeypatch) -> type[Sensor]:
    """Make `import picamera2` and `import libcamera` find these; returns the simulated sensor's switches."""
    for name, value in vars(Sensor).copy().items():
        if not name.startswith("_"):
            monkeypatch.setattr(Sensor, name, value.copy() if isinstance(value, (set, list, dict)) else value)
    monkeypatch.setattr(Encoder, "swallow", set())
    monkeypatch.setattr(Encoder, "created", [])
    picamera2 = types.ModuleType("picamera2")
    picamera2.Picamera2, picamera2.MappedArray = Picamera2, MappedArray
    encoders = types.ModuleType("picamera2.encoders")
    encoders.H264Encoder, encoders.MJPEGEncoder = H264Encoder, MJPEGEncoder
    picamera2.encoders = encoders
    libcamera = types.ModuleType("libcamera")
    libcamera.controls = types.SimpleNamespace(
        SensorTimestamp=SensorTimestamp, AfModeEnum=_Enum(),
        draft=types.SimpleNamespace(NoiseReductionModeEnum=_Enum()))
    libcamera.ColorSpace = ColorSpace
    for name, module in (("picamera2", picamera2), ("picamera2.encoders", encoders), ("libcamera", libcamera)):
        monkeypatch.setitem(sys.modules, name, module)
    return Sensor
