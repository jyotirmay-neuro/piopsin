"""The promise: every captured frame arrives once, in order, unchanged, whatever the network does."""

import threading
import time

import numpy as np
import pytest
from helpers import assert_complete, drain, read_n, wait_for

from piopsin import protocol
from piopsin.client import BadFrame, CameraError, StreamEnded, StreamLost, discover
from piopsin.server.buffer import MB
from piopsin.sim import SimSource


def begin(cam, **settings):
    cam.open()
    applied = cam.apply(**{"fps": 100, **settings})
    cam.start()
    return applied


def assert_stopped_promptly(info, received):
    """Frames taken between pressing stop and the camera hearing of it are left out on purpose; there are few."""
    assert 0 <= info["captured"] - received <= 5


def test_simple_recording(rig):
    s = rig.service()
    cam = rig.camera(s)
    applied = begin(cam, exposure_us=1234)
    assert applied.values["exposure_us"] == 1234 and applied.warnings == []
    frames = read_n(cam, 50)
    cam.finish()
    rest, info = drain(cam)
    assert_complete(frames + rest, s.source)
    assert info["dropped"] == {"encoder": 0, "buffer": 0}
    m = frames[0][0]
    assert (m.width, m.height, m.exposure_us, m.gain_db) == (320, 240, 1234, 0)
    assert frames[1][0].timestamp_ns - m.timestamp_ns == 10_000_000
    with pytest.raises(StreamEnded):
        cam.read(0)


@pytest.mark.parametrize("fmt", ["raw", "lossless"])
@pytest.mark.parametrize("pixel_format", ["Mono8", "Mono10"])
def test_exact_formats(rig, fmt, pixel_format):
    s = rig.service()
    cam = rig.camera(s)
    begin(cam, stream_format=fmt, pixel_format=pixel_format, roi=[10, 20, 200, 100])
    frames = read_n(cam, 20)
    assert_complete(frames, s.source)
    assert frames[0][1].shape == (100, 200)
    assert (frames[0][0].offset_x, frames[0][0].offset_y) == (10, 20)


@pytest.mark.parametrize("fmt", ["mjpeg", "h264"])
def test_lossy_formats_keep_every_frame_and_its_metadata(rig, fmt):
    s = rig.service()
    cam = rig.camera(s)
    begin(cam, stream_format=fmt, fps=60)
    frames = read_n(cam, 80)
    cam.finish()
    rest, _ = drain(cam)
    frames += rest
    assert [m.frame_id for m, _ in frames] == list(range(len(frames)))
    for meta, pixels in frames:
        diff = pixels.astype(int) - s.source.pixels(meta.frame_id)
        assert np.sqrt((diff ** 2).mean()) < 6, f"frame {meta.frame_id} is not the right image"
        assert abs(diff.mean()) < 1.0, "brightness must not shift"


# ---------------------------------------------------------------- network faults

def test_repeated_disconnects(rig):
    s = rig.service()
    p = rig.proxy(s)
    cam = rig.camera(p)
    begin(cam)
    frames = []
    for i in range(1, 7):
        frames += read_n(cam, 20)
        p.cut()
        wait_for(lambda n=i: cam.flow().reconnects >= n, what="the reconnect")
    cam.finish()
    rest, info = drain(cam)
    assert_complete(frames + rest, s.source)
    assert_stopped_promptly(info, len(frames) + len(rest))


@pytest.mark.parametrize("fmt", ["raw", "h264"])
def test_unplugged_cable(rig, fmt):
    """Nothing gets through, and nobody is told: the case TCP alone does not notice."""
    s = rig.service()
    p = rig.proxy(s)
    cam = rig.camera(p, timeout=1.0)
    begin(cam, fps=50, stream_format=fmt)
    frames = read_n(cam, 20)
    p.stall()
    began = time.monotonic()
    while cam.flow().state != "link_down":
        assert time.monotonic() - began < 10
        f = cam.read(0.1)
        if f is not None:
            frames.append((f.meta, np.array(f.pixels)))
            f.release()
    assert time.monotonic() - began < 2.5, "well before anybody could take the camera for dead"
    time.sleep(3)
    p.cut()
    p.restore()
    wait_for(lambda: cam.flow().state in ("catching_up", "live"), 10, "the link to return")
    frames += read_n(cam, 200)
    cam.finish()
    rest, info = drain(cam)
    frames += rest
    assert [m.frame_id for m, _ in frames] == list(range(info["captured"]))[:len(frames)]
    assert sum(info["dropped"].values()) == 0
    if fmt == "raw":
        assert_complete(frames, s.source)


def test_damaged_data_is_requested_again(rig):
    s = rig.service()
    p = rig.proxy(s)
    cam = rig.camera(p)
    begin(cam)
    frames = []
    for i in range(1, 6):
        frames += read_n(cam, 10)
        p.corrupt()
        wait_for(lambda n=i: p.corrupted >= n, what="the damage")
    cam.finish()
    rest, _ = drain(cam)
    assert_complete(frames + rest, s.source)


def test_slow_network_catches_up_after_the_end(rig):
    """Data comes faster than the network takes it: the backlog is delivered after capture has stopped."""
    s = rig.service()
    p = rig.proxy(s, rate=2e6)
    cam = rig.camera(p)
    begin(cam, fps=60)                              # 4.6 MB/s
    frames = read_n(cam, 40)
    wait_for(lambda: cam.flow().state == "catching_up", 10, "catching_up")
    cam.finish()
    p.rate = None
    rest, info = drain(cam)
    assert_complete(frames + rest, s.source)
    assert_stopped_promptly(info, len(frames + rest))


def test_long_outage_goes_through_storage(rig):
    s = rig.service(spill=200 * MB, spill_from=2 * MB)
    p = rig.proxy(s)
    cam = rig.camera(p, timeout=1.0)
    begin(cam)                                      # 7.7 MB/s, and storage is used from 2 MB on
    frames = read_n(cam, 20)
    p.cut(refuse=True)
    time.sleep(3)
    wait_for(lambda: s.stream.store.stats().spilled_total > 100, 20, "frames on storage")
    p.restore()
    frames += read_n(cam, 350)
    cam.finish()
    rest, info = drain(cam)
    assert sum(info["dropped"].values()) == 0
    assert_complete(frames + rest, s.source)


def test_stop_during_an_outage(rig):
    """Stop pressed while the network is down: frames up to that moment arrive later, and none after it."""
    s = rig.service()
    p = rig.proxy(s)
    cam = rig.camera(p, timeout=1.0)
    begin(cam)
    frames = read_n(cam, 30)
    p.cut(refuse=True)
    time.sleep(1.0)
    before = s.source.next_frame_id
    cam.finish()
    stopped_ns = s.source.clock_ns()
    time.sleep(1.0)
    p.restore()
    rest, _ = drain(cam)
    frames += rest
    assert_complete(frames, s.source)
    assert len(frames) >= before - 3
    assert frames[-1][0].timestamp_ns <= stopped_ns + 10_000_000, "one frame, for the error of the clock comparison"
    wait_for(lambda: s.stream is None or s.stream.ended, 10, "the camera to stop")


# ---------------------------------------------------------------- when there really is no room

def test_overflow_is_counted_exactly(rig):
    s = rig.service(ram=2 * MB)
    p = rig.proxy(s)
    cam = rig.camera(p, timeout=1.0)
    begin(cam)
    frames = read_n(cam, 10)
    p.cut(refuse=True)
    time.sleep(2)
    p.restore()
    frames += read_n(cam, 60)
    cam.finish()
    rest, info = drain(cam)
    frames += rest
    ids = [m.frame_id for m, _ in frames]
    assert ids == sorted(set(ids))
    assert [m.seq for m, _ in frames] == list(range(1, len(frames) + 1)), "no gap in what was sent"
    missing = ids[-1] + 1 - len(ids)
    assert missing > 50
    assert missing == info["dropped"]["buffer"], "every missing frame is accounted for"
    for meta, pixels in frames:
        assert np.array_equal(pixels, s.source.pixels(meta.frame_id))


def test_h264_overflow_resumes_with_a_decodable_frame(rig):
    s = rig.service(ram=1 * MB)
    p = rig.proxy(s)
    cam = rig.camera(p, timeout=1.0)
    begin(cam, stream_format="h264", quality=10, fps=100)
    frames = read_n(cam, 10)
    p.cut(refuse=True)
    wait_for(lambda: s.stream.dropped["buffer"] > 30, 20, "drops")
    p.restore()
    frames += read_n(cam, 150)
    ids = [m.frame_id for m, _ in frames]
    assert ids[-1] + 1 > len(ids)
    for meta, pixels in frames:
        assert np.abs(pixels.astype(int) - s.source.pixels(meta.frame_id)).mean() < 4, meta.frame_id


# ---------------------------------------------------------------- crashes

def test_receiver_crash_keeps_frames_for_fetch(rig):
    s = rig.service(spill=200 * MB, spill_from=2 * MB, orphan_s=2.0)
    cam = rig.camera(s)
    begin(cam)
    seen = read_n(cam, 20)
    cam.abandon()
    wait_for(lambda: s.retained, 15, "the stream to be kept")
    captured = s.source.next_frame_id
    other = rig.camera(s)
    [entry] = other.retained()
    assert entry["manifest"]["settings"]["fps"] == 100
    other.fetch(entry["id"])
    frames, _ = drain(other)
    first = frames[0][0].frame_id
    assert first <= len(seen)
    assert first + len(frames) == captured
    assert_complete(frames, s.source, first)
    other.discard(entry["id"])
    assert other.retained() == []
    other.open()                                    # and the camera is free again


def test_power_cut_then_fetch(rig):
    s = rig.service(spill=200 * MB, spill_from=1 * MB)
    cam = rig.camera(s, timeout=1.0)
    begin(cam)
    time.sleep(2)                                   # nothing is read, so it goes to storage
    wait_for(lambda: s.stream.store.stats().spilled_total > 50, 20, "frames on storage")
    stored = s.stream.store.stats().spilled_total
    s.kill()
    again = rig.service(spill=200 * MB, spill_from=1 * MB)
    with pytest.raises((StreamLost, CameraError)):
        cam.port = again.port
        while True:
            f = cam.read(5)
            if f is not None:
                f.release()
    new = rig.camera(again)
    [entry] = new.retained()
    new.fetch(entry["id"])
    frames, _ = drain(new)
    assert len(frames) >= stored - 20
    assert_complete(frames, s.source, frames[0][0].frame_id)


def test_orderly_shutdown_saves_ram(rig):
    s = rig.service(ram=64 * MB, spill=200 * MB)
    cam = rig.camera(s)
    begin(cam)
    time.sleep(1)
    cam.abandon()
    s.close()
    assert s.retained
    [r] = s.retained.values()
    assert r.last - r.first + 1 >= 90


def test_camera_failure_ends_the_stream_visibly(rig):
    source = SimSource(width=320, height=240)
    source.fail_after = 30
    s = rig.service(source)
    cam = rig.camera(s)
    begin(cam)
    frames, info = drain(cam)
    assert len(frames) == 30
    assert "simulated camera failure" in info["error"]


# ---------------------------------------------------------------- control

def test_one_controller_at_a_time(rig):
    s = rig.service()
    a, b = rig.camera(s, name="rig-1"), rig.camera(s)
    a.open()
    with pytest.raises(CameraError, match="rig-1") as e:
        b.open()
    assert e.value.code == "busy"
    with pytest.raises(CameraError) as e:
        b.apply(fps=10)
    assert e.value.code == "no_lease"
    assert b.status()["controller"] == "rig-1", "anyone may look"
    a.close()
    b.open()


def test_settings_cannot_change_while_streaming(rig):
    cam = rig.camera(rig.service())
    begin(cam)
    with pytest.raises(CameraError) as e:
        cam.apply(fps=10)
    assert e.value.code == "streaming"


def test_bad_settings_are_named(rig):
    cam = rig.camera(rig.service())
    cam.open()
    with pytest.raises(CameraError, match="shutter"):
        cam.apply(shutter=1)
    with pytest.raises(CameraError, match="roi"):
        cam.apply(roi=[1, 2])
    applied = cam.apply(exposure_us=1e9)
    assert applied.values["exposure_us"] == 1e6
    assert "exposure_us" in applied.warnings[0]


def test_access_key(rig):
    s = rig.service(access_key="open sesame")
    with pytest.raises(CameraError) as e:
        rig.camera(s)
    assert e.value.code == "access_key"
    cam = rig.camera(s, key="open sesame")
    begin(cam)
    assert_complete(read_n(cam, 5), s.source)


def test_garbage_on_the_port_is_survived(rig):
    import socket

    s = rig.service()
    for junk in (b"GET / HTTP/1.1\r\n\r\n", b"PiOp" + b"\xff" * 100, b""):
        with socket.create_connection(("127.0.0.1", s.port)) as c:
            c.sendall(junk)
    cam = rig.camera(s)
    begin(cam)
    assert_complete(read_n(cam, 5), s.source)


def test_record_damaged_at_the_source_is_skipped_and_reported(rig):
    """Bad in the camera's memory, so asking again never helps: report one bad frame and go on."""
    s = rig.service()
    cam = rig.camera(s)
    store_get = {}

    begin(cam, fps=30)
    original = s.stream.store.get

    def bad_get(seq, timeout=None):
        data = original(seq, timeout)
        if seq == 10 and data is not None:
            data = bytearray(data)
            data[-1] ^= 1
            store_get["hit"] = store_get.get("hit", 0) + 1
            return bytes(data)
        return data

    s.stream.store.get = bad_get
    got, bad = [], []
    deadline = time.monotonic() + 30
    while len(got) < 30 and time.monotonic() < deadline:
        f = cam.read(1)
        if isinstance(f, BadFrame):
            bad.append(f.seq)
        elif f is not None:
            got.append(f.meta.seq)
            f.release()
    assert bad == [10]
    assert got == [q for q in range(1, 32) if q != 10][:len(got)]


def test_restarting_streams(rig):
    s = rig.service()
    cam = rig.camera(s)
    cam.open()
    for _ in range(4):
        cam.apply(fps=200)
        cam.start()
        assert_complete(read_n(cam, 10), s.source)
        cam.stop()
    assert s.stream is None


def test_discovery(rig):
    s = rig.service(discovery=True, name="cage-3")
    if s.warnings:
        pytest.skip(s.warnings[0])
    found = {f.serial: f for f in discover(1.0)}
    assert found["51AABB01"].name == "cage-3"
    assert found["51AABB01"].port == s.port


def test_clock_offset_is_small_on_one_computer(rig):
    cam = rig.camera(rig.service())
    cam.open()
    assert abs(cam.clock_offset_ns()) < 5_000_000


def test_no_threads_left_behind(rig):
    before = threading.active_count()
    s = rig.service()
    cam = rig.camera(s)
    begin(cam)
    read_n(cam, 5)
    cam.close()
    s.close()
    wait_for(lambda: threading.active_count() <= before, 15, "threads to end")


def test_protocol_version_is_checked(rig, monkeypatch):
    s = rig.service()
    monkeypatch.setattr(protocol, "VERSION", 2)
    data = protocol.encode_json(protocol.Kind.REQUEST, {"op": "hello"})
    monkeypatch.undo()
    with pytest.raises(protocol.ProtocolError, match="version 2"):
        protocol.decode(data)
    s.close()


def test_preview_is_never_behind(rig):
    """The viewer is slow and so is the network: what it shows is still the present."""
    s = rig.service()
    p = rig.proxy(s, rate=3e6)
    cam = rig.camera(p)
    cam.open()
    cam.apply(fps=100, stream_format="raw")
    cam.start(preview=True)
    ids = []
    for _ in range(8):
        time.sleep(0.25)
        f = cam.read(2)
        ids.append(f.meta.frame_id)
        age_ms = (s.source.clock_ns() - f.meta.timestamp_ns) / 1e6
        assert age_ms < 1000, ids                   # a viewer that gets every frame would be 1.7 s behind by the end
        f.release()
    assert ids == sorted(set(ids))
    cam.stop()
    cam.start()                                     # recording afterwards is complete again
    assert_complete(read_n(cam, 30), s.source)


def test_measure_link(rig):
    s = rig.service()
    cam = rig.camera(rig.proxy(s, rate=4e6))        # slow enough for any computer to keep up with
    assert 1e6 < cam.measure_link(0.5) < 5e6
    cam.open()
    cam.start()
    assert cam.measure_link(0.2) is None


def test_reopen_with_the_same_client_keeps_what_was_unread(rig):
    s = rig.service(ram=64 * MB, spill=200 * MB)
    cam = rig.camera(s)
    begin(cam)
    read_n(cam, 10)
    time.sleep(0.5)
    cam.open()
    assert len(s.retained) == 1
    cam.start()
    assert_complete(read_n(cam, 10), s.source)


def test_frames_dropped_at_the_very_end_are_reported(rig):
    s = rig.service(ram=1 * MB)
    p = rig.proxy(s)
    cam = rig.camera(p, timeout=1.0)
    begin(cam)
    p.cut(refuse=True)
    wait_for(lambda: s.stream.dropped["buffer"] > 20, what="drops")
    s.stream.finish("test")
    p.restore()
    frames, info = drain(cam)
    assert info["trailing_dropped"] == info["dropped"]["buffer"] == info["captured"] - len(frames)
