"""The camera module's logic over a stand-in for picamera2. How real sensors behave is checked on hardware
(docs/HARDWARE_VALIDATION.md)."""

import time

import fake_picamera2
import numpy as np
import pytest
from helpers import drain, read_n, wait_for

from piopsin.client import StreamEnded
from piopsin.protocol import FrameFlag
from piopsin.server.camera import PiCamera
from piopsin.server.source import Settings, SourceError


@pytest.fixture
def sensor(monkeypatch):
    return fake_picamera2.install(monkeypatch)


@pytest.fixture
def make(sensor, tmp_path, monkeypatch):
    monkeypatch.delenv("LIBCAMERA_RPI_CONFIG_FILE", raising=False)
    made = []

    def _make(board="Raspberry Pi 3 Model B Plus Rev 1.3", video=True, trigger_module="imx296", overlay=None, **kw):
        tree = tmp_path / "dt"
        tree.mkdir(exist_ok=True)
        (tree / "model").write_bytes(board.encode() + b"\0")
        (tree / "serial-number").write_bytes(b"000000004f2a9c1b\0")
        if overlay is not None:
            (tree / "cam").mkdir(exist_ok=True)
            (tree / "cam" / "trigger-mode").write_bytes(bytes([0, 0, 0, overlay]))
        parameter = tmp_path / "module" / trigger_module / "parameters" / "trigger_mode"
        parameter.parent.mkdir(parents=True, exist_ok=True)
        parameter.write_text("0\n")
        device = tmp_path / "video11"
        if video:
            device.touch()
        cam = PiCamera(runtime_dir=tmp_path / "run", modules=tmp_path / "module", device_tree=tree, video_device=device,
                       **kw)
        cam.trigger_parameter = parameter
        made.append(cam)
        return cam

    yield _make
    for c in made:
        c.close()


def grab(cam, n, timeout=10):
    frames, errors = [], []
    cam.start(frames.append, errors.append)
    wait_for(lambda: len(frames) >= n or errors, timeout, f"{n} frames")
    cam.stop()
    assert not errors, errors
    return frames


def test_description(make):
    d = make().describe()
    assert (d["model"], d["serial"], d["color"], d["shutter"]) == ("IMX296-M/Pi3B+", "4F2A9C1B", "mono", "global")
    assert (d["width_max"], d["height_max"], d["fps_max"]) == (1456, 1088, 60.38)
    assert d["native_stream_formats"] == ["raw", "h264", "mjpeg"] and d["trigger"] == ["external"]
    assert d["gain_db"][1] == pytest.approx(48, abs=0.1)


def test_pi5_has_no_video_hardware(make):
    d = make(board="Raspberry Pi 5 Model B Rev 1.0").describe()
    assert d["model"] == "IMX296-M/Pi5" and d["native_stream_formats"] == ["raw"]


def test_brightness_is_not_processed(make):
    cam = make()
    names = [next(iter(a)) for a in cam._cam.tuning["algorithms"]]
    assert "rpi.sharpen" not in names and "rpi.alsc" not in names
    cam.apply(Settings(fps=100))
    c = cam._cam.set
    assert (c["AeEnable"], c["Sharpness"], c["NoiseReductionMode"]) == (False, 0.0, "Off")


def test_values_are_read_back_from_the_camera(make):
    a = make().apply(Settings(exposure_us=5000, gain_db=6.0, fps=50))
    assert a.values["exposure_us"] == int(5000 // 14.8 * 14.8), "what the sensor holds, not what was asked for"
    assert a.values["gain_db"] == pytest.approx(6.0, abs=0.01)
    assert a.values["fps"] == 50 and a.warnings == []


def test_limits_are_explained(make):
    a = make().apply(Settings(exposure_us=50_000, gain_db=99, fps=500))
    assert a.values["fps"] == pytest.approx(60.38, abs=0.01)
    assert a.values["exposure_us"] <= 2000
    assert len(a.warnings) == 3 and "fps 500" in " ".join(a.warnings)


def test_mono8_pixels_have_no_padding(make):
    cam = make()
    cam.apply(Settings(fps=60, roi=(100, 50, 200, 100)))
    assert cam._cam.set["ScalerCrop"] == (100, 50, 200, 100)
    for f in grab(cam, 5)[:5]:
        want = fake_picamera2.content(f.frame_id, 200, 100)
        assert np.array_equal(np.frombuffer(f.data, np.uint8).reshape(100, 200), want)
        assert (f.width, f.height, f.offset_x, f.offset_y) == (200, 100, 100, 50)


def test_mono10_comes_from_the_sensor(make):
    cam = make()
    a = cam.apply(Settings(fps=60, pixel_format="Mono10", roi=(100, 50, 200, 100)))
    assert a.values["pixel_format"] == "Mono10"
    f = grab(cam, 3)[1]
    want = fake_picamera2.content(f.frame_id, 1456, 1088)[50:150, 100:300].astype(np.uint16) * 4 + 1
    assert np.array_equal(np.frombuffer(f.data, "<u2").reshape(100, 200), want)


def test_colour_sensor(make, sensor):
    sensor.model, sensor.mono = "imx219", False
    sensor.modes = [((640, 480), 10, 200.0, (1000, 752, 1280, 960)), ((1640, 1232), 10, 41.85, (0, 0, 3280, 2464))]
    cam = make()
    d = cam.describe()
    assert d["model"] == "IMX219-C/Pi3B+" and d["pixel_formats"] == ["Mono8", "BGR8"] and d["trigger"] == []
    cam.apply(Settings(fps=40))
    assert cam._cam.set["Saturation"] == 0.0 and cam._cam.set["ScalerCrop"] == (0, 0, 3280, 2464)
    cam.apply(Settings(fps=40, pixel_format="BGR8", roi=(0, 0, 100, 80)))
    f = grab(cam, 2)[0]
    assert len(f.data) == 100 * 80 * 3
    with pytest.raises(SourceError, match="no trigger input"):
        cam.apply(Settings(trigger="external"))


def test_frames_lost_in_the_camera_leave_a_gap(make, sensor):
    cam = make()
    cam.apply(Settings(fps=60))
    sensor.skip = {5, 6, 12}
    ids = [f.frame_id for f in grab(cam, 15)]
    assert ids[:12] == [0, 1, 2, 3, 4, 7, 8, 9, 10, 11, 13, 14]


@pytest.mark.parametrize("fmt", ["h264", "mjpeg"])
def test_hardware_encoder_keeps_frame_and_metadata_together(make, fmt):
    cam = make()
    cam.apply(Settings(fps=60, stream_format=fmt, exposure_us=2000, roi=(0, 0, 640, 480)))
    fake_picamera2.Encoder.swallow = {7, 8}
    frames = grab(cam, 20)
    assert [f.frame_id for f in frames][:9] == [0, 1, 2, 3, 4, 5, 6, 9, 10]
    for f in frames:
        assert bytes(f.data) == b"frame %d" % f.frame_id
        assert f.exposure_us == int(2000 // 14.8 * 14.8)
    if fmt == "h264":
        assert frames[0].flags == FrameFlag.KEYFRAME and frames[1].flags == FrameFlag.NONE
        assert fake_picamera2.Encoder.created[0].options["qp"] == 23
    else:
        assert all(f.flags == FrameFlag.KEYFRAME for f in frames)


def test_too_much_for_the_encoder_is_refused(make):
    cam = make()
    cam.apply(Settings(fps=60, stream_format="h264"))
    with pytest.raises(SourceError, match="at most about 39 fps"):
        cam.start(lambda f: None, print)


def test_trigger_by_kernel_module(make):
    cam = make(pulses=lambda ts: (42, 1000.0))
    a = cam.apply(Settings(trigger="external", fps=30))
    assert cam.trigger_parameter.read_text() == "1"
    assert a.values["exposure_us"] is None, "each pulse sets it"
    f = grab(cam, 2)[0]
    assert (f.trigger_count, f.exposure_us) == (42, pytest.approx(1014.26))
    cam.apply(Settings(trigger="off"))
    assert cam.trigger_parameter.read_text() == "0"


def test_trigger_by_overlay_needs_a_restart(make, sensor):
    sensor.model = "ov9281"
    sensor.modes = [((1280, 800), 8, 144.0, (0, 0, 1280, 800))]
    cam = make(overlay=0)
    assert cam.describe()["model"] == "OV9281-M/Pi3B+" and cam.describe()["trigger"] == []
    with pytest.raises(SourceError, match="setup --trigger external"):
        cam.apply(Settings(trigger="external"))
    cam = make(overlay=1)
    assert cam.describe()["trigger"] == ["external"]
    assert cam.apply(Settings(trigger="external", exposure_us=3000)).values["exposure_us"] == 3000
    with pytest.raises(SourceError, match="started in trigger mode"):
        cam.apply(Settings(trigger="off"))


def test_waiting_for_a_trigger_is_not_a_failure(make, sensor, monkeypatch):
    monkeypatch.setattr("piopsin.server.camera.STALL_S", 0.3)
    cam = make()
    cam.apply(Settings(trigger="external"))
    sensor.silent = True
    errors = []
    cam.start(lambda f: None, errors.append)
    time.sleep(1.0)
    assert errors == []


def test_a_dead_camera_is_noticed(make, sensor, monkeypatch):
    monkeypatch.setattr("piopsin.server.camera.STALL_S", 0.3)
    cam = make()
    cam.apply(Settings(fps=60))
    sensor.silent = True
    errors = []
    cam.start(lambda f: None, errors.append)
    wait_for(lambda: errors, 5, "the failure")
    assert "check its cable" in errors[0]


def test_no_camera(make, sensor):
    sensor.model = None
    with pytest.raises(SourceError, match="flat cable"):
        make()


def test_libcamera_waits_for_slow_triggers(make, tmp_path):
    import json
    import os

    make()
    d = json.loads(open(os.environ["LIBCAMERA_RPI_CONFIG_FILE"]).read())
    assert d["target"] == "bcm2835" and d["pipeline_handler"]["camera_timeout_value_ms"] > 86_400_000


def test_whole_way_through_service_and_network(rig, make, sensor):
    """Camera -> encoder threads -> buffer -> network -> client, with a camera failure at the end."""
    cam = make()
    s = rig.service(cam)
    c = rig.camera(s)
    c.open()
    applied = c.apply(fps=60, stream_format="lossless", roi=[0, 0, 320, 240])
    assert applied.values["sensor_mode"] == "1456x1088 10 bit"
    c.start()
    frames = read_n(c, 30)
    c.finish()
    rest, info = drain(c)
    for meta, pixels in frames + rest:
        assert np.array_equal(pixels, fake_picamera2.content(meta.frame_id, 320, 240))
    assert info["dropped"] == {"encoder": 0, "buffer": 0}
    with pytest.raises(StreamEnded):
        c.read(0)
