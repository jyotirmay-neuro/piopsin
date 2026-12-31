from __future__ import annotations

import time

import numpy as np

from piopsin.client import BadFrame, StreamEnded


def drain(cam, timeout: float = 30.0):
    """Every remaining frame up to the end of the stream: ([(meta, pixels)], end info)."""
    frames = []
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            f = cam.read(1.0)
        except StreamEnded as end:
            return frames, end.info
        if f is None:
            continue
        assert not isinstance(f, BadFrame), f
        frames.append((f.meta, np.array(f.pixels)))
        f.release()
    raise AssertionError(f"the stream did not end; {len(frames)} frames, {cam.flow()}")


def read_n(cam, n: int, timeout: float = 30.0):
    frames = []
    deadline = time.monotonic() + timeout
    while len(frames) < n:
        assert time.monotonic() < deadline, f"only {len(frames)} of {n} frames, {cam.flow()}"
        f = cam.read(1.0)
        if f is None:
            continue
        assert not isinstance(f, BadFrame), f
        frames.append((f.meta, np.array(f.pixels)))
        f.release()
    return frames


def assert_complete(frames, source, first: int = 0):
    """Every frame once, in order, byte for byte what the camera produced."""
    assert [m.frame_id for m, _ in frames] == list(range(first, first + len(frames)))
    for meta, pixels in frames:
        assert np.array_equal(pixels, source.pixels(meta.frame_id)), f"frame {meta.frame_id} differs"


def wait_for(condition, timeout: float = 10.0, what: str = "condition"):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        time.sleep(0.02)
    raise AssertionError(f"timed out waiting for {what}")
