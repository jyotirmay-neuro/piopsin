import time

import pytest
from helpers import assert_complete, drain, read_n, wait_for

from piopsin.client import CameraError, StreamEnded
from piopsin.server import lines as L
from piopsin.server.lines import LineSet, PwmTrigger, parse
from piopsin.server.source import Settings, SourceError


class FakePins:
    """GPIO pins a test can drive. `level` is electrical."""

    def __init__(self, **initial):
        self.initial = {int(k[1:]): v for k, v in initial.items()}
        self.written = []
        self.closed = False

    def open(self, lines, on_edge):
        self.on_edge = on_edge
        self.inputs = [line.gpio for line in lines if line.is_input]
        return {g: self.initial.get(g, False) for g in self.inputs}

    def drive(self, gpio, high, t=None):
        self.on_edge(gpio, high, time.perf_counter_ns() if t is None else t)

    def write(self, gpio, high):
        self.written.append((gpio, high))

    def close(self):
        self.closed = True


def line_set(*entries, **initial):
    pins = FakePins(**initial)
    return LineSet(pins, parse(list(entries))), pins


# ---------------------------------------------------------------- configuration

@pytest.mark.parametrize("entries, message", [
    ([{"gpio": 2, "action": "event"}], "GPIO 2"), ([{"gpio": 40, "action": "event"}], "4-13"),
    ([{"gpio": True, "action": "event"}], "cannot be used"), ([{"gpio": 5, "action": "dance"}], "dance"),
    ([{"gpio": 5, "action": "event"}, {"gpio": 5, "action": "user"}], "only once"),
    ([{"gpio": 5, "action": "trigger"}, {"gpio": 6, "action": "trigger"}], "only one line"),
    ([{"gpio": 5, "action": "start-stop-level"}, {"gpio": 6, "action": "start-stop-edge"}], "start and stop"),
    ([{"gpio": 5, "action": "exposure"}], "GPIO 18"), ([{"gpio": 5, "action": "event", "active": "on"}], "active"),
    ([{"gpio": 5, "action": "event", "debounce_us": -1}], "debounce"), ([{"gpio": 5, "action": "event", "x": 1}], "x"),
    ("nonsense", "list"), ([3], "object")])
def test_bad_configuration_is_explained(entries, message):
    with pytest.raises(SourceError, match=message):
        parse(entries)


def test_configuration_round_trip():
    lines = parse([{"gpio": 17, "action": "trigger", "active": "low", "pull": "up"}, {"gpio": 5, "action": "recording"}])
    assert [line.name for line in lines] == ["GPIO5", "GPIO17"]
    assert parse([line.to_dict() for line in lines]) == lines


# ---------------------------------------------------------------- inputs

def test_state_and_pulses_at_a_moment():
    s, pins = line_set({"gpio": 17, "action": "trigger"}, {"gpio": 5, "action": "event", "active": "low"}, g5=True)
    for i in range(5):
        pins.drive(17, True, 1000 + i * 100_000)
        pins.drive(17, False, 1000 + i * 100_000 + 20_000)
    pins.drive(5, False, 250_000)
    assert s.pulses_at(500) == (0, None)
    assert s.pulses_at(1000) == (1, None), "the pulse has begun but not ended"
    assert s.pulses_at(250_000) == (3, 20.0)
    assert s.status_at(10_000) == 0b10 and s.status_at(249_999) == 0 and s.status_at(250_000) == 0b01
    s.reset_counts(150_000)
    assert s.pulses_at(10**9)[0] == 3


def test_repeated_levels_count_once():
    s, pins = line_set({"gpio": 17, "action": "trigger"})
    for t, high in ((1, True), (2, True), (3, False), (4, False), (5, True)):
        pins.drive(17, high, t)
    assert s.pulses_at(10)[0] == 2


def test_history_is_bounded_and_counts_stay_right(monkeypatch):
    monkeypatch.setattr(L, "HISTORY", 100)
    s, pins = line_set({"gpio": 17, "action": "trigger"})
    for i in range(1000):
        pins.drive(17, True, i * 10)
        pins.drive(17, False, i * 10 + 5)
    assert s.pulses_at(10**9) == (1000, 0.005)
    assert s.pulses_at(9950)[0] == 996
    assert len(s._history[17].times) <= 100


# ---------------------------------------------------------------- recordings started and stopped by a line

def gated(rig, action="start-stop-level", pre=0.0, fps=100, **settings):
    pins = FakePins()
    s = rig.service(pins=lambda: pins, lines=({"gpio": 17, "action": action}, {"gpio": 5, "action": "recording"}))
    cam = rig.camera(s)
    cam.open()
    cam.apply(fps=fps, **settings)
    cam.start(gate=True, pre_trigger_s=pre)
    return s, cam, pins


@pytest.mark.parametrize("fmt", ["raw", "h264"])
def test_level_starts_and_stops_exactly(rig, fmt):
    s, cam, pins = gated(rig, stream_format=fmt)
    time.sleep(0.7)
    assert cam.read(0) is None
    wait_for(lambda: cam.flow().state == "waiting", what="waiting")
    assert (5, True) not in pins.written
    start = time.perf_counter_ns()
    pins.drive(17, True, start)
    wait_for(lambda: (5, True) in pins.written, what="the recording output")
    time.sleep(0.6)
    stop = time.perf_counter_ns()
    pins.drive(17, False, stop)
    frames, info = drain(cam)
    assert info["reason"] == "ttl"
    stamps = [m.timestamp_ns for m, _ in frames]
    assert start <= stamps[0] < start + 11_000_000, "the first frame after the edge"
    assert stop - 11_000_000 <= stamps[-1] < stop, "the last frame before the edge"
    ids = [m.frame_id for m, _ in frames]
    assert ids == list(range(ids[0], ids[0] + len(ids)))
    if fmt == "raw":
        assert_complete(frames, s.source, ids[0])
    wait_for(lambda: pins.written[-1] == (5, False), what="the recording output to go off")
    with pytest.raises(StreamEnded):
        cam.read(0)


def test_a_start_noticed_late_loses_nothing(rig):
    s, cam, pins = gated(rig)
    time.sleep(0.8)
    start = time.perf_counter_ns() - 300_000_000
    pins.drive(17, True, start)
    first = read_n(cam, 1)[0][0].timestamp_ns
    assert start <= first < start + 11_000_000


def test_pre_trigger_frames(rig):
    s, cam, pins = gated(rig, pre=0.5)
    time.sleep(1.2)
    start = time.perf_counter_ns()
    pins.drive(17, True, start)
    first = read_n(cam, 60)[0][0].timestamp_ns
    assert start - 500_000_000 <= first < start - 488_000_000


def test_edge_mode_and_level_already_active(rig):
    s, cam, pins = gated(rig, action="start-stop-edge")
    time.sleep(0.2)
    for _ in range(2):
        t = time.perf_counter_ns()
        pins.drive(17, True, t)
        pins.drive(17, False, t + 1_000_000)
        time.sleep(0.3)
    frames, info = drain(cam)
    assert info["reason"] == "ttl" and 25 <= len(frames) <= 35


def test_level_already_active_starts_at_once(rig):
    pins = FakePins(g17=True)
    s = rig.service(pins=lambda: pins, lines=({"gpio": 17, "action": "start-stop-level"},))
    cam = rig.camera(s)
    cam.open()
    cam.start(gate=True)
    frames = read_n(cam, 5)
    assert_complete(frames, s.source, frames[0][0].frame_id)


def test_gate_without_a_line_is_refused(rig):
    cam = rig.camera(rig.service())
    cam.open()
    with pytest.raises(CameraError, match="no line is set"):
        cam.start(gate=True)


def test_frames_carry_line_state_and_trigger_count(rig):
    pins = FakePins()
    s = rig.service(pins=lambda: pins, lines=({"gpio": 17, "action": "trigger"}, {"gpio": 27, "action": "event"}))
    cam = rig.camera(s)
    assert cam.device["lines"] == ["GPIO17", "GPIO27"]
    cam.open()
    cam.apply(fps=50)
    cam.start()
    read_n(cam, 5)
    t = time.perf_counter_ns()
    pins.drive(27, True, t)
    pins.drive(17, True, t)
    pins.drive(17, False, t + 1000)
    frames = read_n(cam, 20)
    before = [m for m, _ in frames if m.timestamp_ns < t]
    after = [m for m, _ in frames if m.timestamp_ns >= t + 1000]
    assert after and {(m.line_status, m.trigger_count) for m in after} == {(0b10, 1)}
    assert {(m.line_status, m.trigger_count) for m in before} <= {(0, 0)}
    wait_for(lambda: cam.status()["line_levels"] == {"GPIO17": False, "GPIO27": True}, what="levels")


# ---------------------------------------------------------------- outputs and changes at run time

def test_lines_are_set_by_a_client_and_saved(rig):
    saved, made = [], []

    def pins():
        made.append(FakePins())
        return made[-1]

    s = rig.service(pins=pins, save=saved.append)
    cam = rig.camera(s)
    cam.open()
    got = cam.set_lines([{"gpio": 6, "action": "user", "active": "low"}])
    assert got[0]["name"] == "GPIO6" and got[0]["direction"] == "out"
    cam.set_output(6, True)
    assert made[-1].written == [(6, False)], "active low"
    with pytest.raises(CameraError, match="not a user output"):
        cam.set_output(7, True)
    with pytest.raises(CameraError, match="4-13"):
        cam.set_lines([{"gpio": 1, "action": "user"}])
    assert [line.gpio for line in s.lines.lines] == [6], "a refused change leaves the lines as they were"
    cam.set_name("cage-3")
    assert saved[-1] == {"name": "cage-3", "lines": [{"gpio": 6, "action": "user", "active": "low"}]}


def test_warning_output(rig):
    pins = FakePins()
    s = rig.service(ram=1 << 20, pins=lambda: pins, lines=({"gpio": 13, "action": "warning"},))
    cam = rig.camera(s)
    cam.open()
    cam.apply(fps=100)
    cam.start()
    wait_for(lambda: (13, True) in pins.written, what="the warning")     # nobody reads, the buffer fills
    cam.stop()
    wait_for(lambda: pins.written[-1] == (13, False), what="the warning to go off")


def test_missing_gpio_does_not_stop_the_camera(rig):
    s = rig.service(lines=({"gpio": 17, "action": "trigger"},))
    assert "no GPIO header" in s.warnings[0]
    cam = rig.camera(s)
    cam.open()
    cam.start()
    read_n(cam, 3)


# ---------------------------------------------------------------- pulses made by the camera

@pytest.fixture
def pwm_root(tmp_path):
    chip = tmp_path / "pwm" / "pwmchip0"
    (chip / "pwm0").mkdir(parents=True)
    (chip / "npwm").write_text("2\n")
    for f in ("enable", "period", "duty_cycle", "polarity"):
        (chip / "pwm0" / f).write_text("0")
    return tmp_path / "pwm"


def test_pwm_pulses(pwm_root):
    p = PwmTrigger(pwm_root)
    assert p.available and not PwmTrigger(pwm_root / "none").available
    assert p.start(50, 4985.74, "low") == (50.0, 4985.74)
    d = pwm_root / "pwmchip0" / "pwm0"
    assert {f: (d / f).read_text() for f in ("enable", "period", "duty_cycle", "polarity")} == \
        {"enable": "1", "period": "20000000", "duty_cycle": "4985740", "polarity": "inversed"}
    p.stop()
    assert (d / "enable").read_text() == "0"
    with pytest.raises(SourceError, match="does not fit"):
        p.start(1000, 1000, "high")


def test_internal_trigger_sets_the_exposure_by_pulse_length(monkeypatch, tmp_path, pwm_root):
    import fake_picamera2

    from piopsin.server.camera import PiCamera

    fake_picamera2.install(monkeypatch)
    tree, module = tmp_path / "dt", tmp_path / "module" / "imx296" / "parameters"
    tree.mkdir()
    (tree / "model").write_text("Raspberry Pi 4 Model B Rev 1.5")
    module.mkdir(parents=True)
    (module / "trigger_mode").write_text("0")
    cam = PiCamera(runtime_dir=tmp_path / "run", modules=tmp_path / "module", device_tree=tree, pwm=PwmTrigger(pwm_root))
    try:
        assert cam.describe()["trigger"] == ["external", "internal"]
        held = cam.apply(Settings(trigger="internal", fps=40, exposure_us=2000)).values
        assert held["exposure_us"] == pytest.approx(2000) and held["fps"] == 40
        got = []
        cam.start(got.append, print)
        d = pwm_root / "pwmchip0" / "pwm0"
        assert (d / "duty_cycle").read_text() == "1985740", "the sensor adds 14.26 us"
        assert (d / "polarity").read_text() == "inversed" and (d / "enable").read_text() == "1"
        wait_for(lambda: got, what="a frame")
        assert got[0].exposure_us == pytest.approx(2000)
        cam.stop()
        assert (d / "enable").read_text() == "0"
        with pytest.raises(SourceError, match="at most 60.38"):
            cam.apply(Settings(trigger="internal", fps=100))
    finally:
        cam.close()
