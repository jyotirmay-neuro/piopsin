"""What this board, its storage and its network can sustain, and the camera settings that follow from it."""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from piopsin import lossless
from piopsin.protocol import PixelFormat
from piopsin.sim import frame_pixels

SIZES = ((1456, 1088), (1280, 800), (728, 544), (640, 480))
SHARE = 0.8             # of the network: the rest is needed to catch up after an interruption


def lossless_speed(threads: int, seconds: float = 3.0, width: int = 1280, height: int = 800) -> tuple[float, float]:
    """(bytes of pixels per second, compression factor) with this many threads."""
    frames = [frame_pixels(i, width, height).tobytes() for i in range(4)]
    packed = lossless.compress(frames[0], width, height, PixelFormat.Mono8)
    until = time.perf_counter() + seconds

    def work(i: int) -> int:
        n = 0
        while time.perf_counter() < until:
            lossless.compress(frames[(i + n) % 4], width, height, PixelFormat.Mono8)
            n += 1
        return n

    start = time.perf_counter()
    with ThreadPoolExecutor(threads) as pool:
        done = sum(pool.map(work, range(threads)))
    return done * width * height / (time.perf_counter() - start), width * height / len(packed)


def storage_speed(folder: Path, seconds: float = 5.0) -> float:
    """Sustained write speed in bytes per second, waiting for the data to really be there."""
    block = np.random.default_rng(0).integers(0, 256, 4 << 20, dtype=np.uint8).tobytes()
    path = folder / ".piopsin-speed-test"
    written, start = 0, time.perf_counter()
    try:
        with open(path, "wb", buffering=0) as fh:
            while time.perf_counter() - start < seconds:
                fh.write(block)
                os.fsync(fh.fileno())
                written += len(block)
        return written / (time.perf_counter() - start)
    finally:
        path.unlink(missing_ok=True)


def table(network: float, compress: float, factor: float, ram: float, storage: float) -> list[str]:
    """Highest frame rates and how long a network outage may last, as text. Speeds in bytes per second."""
    usable = network * SHARE
    out = [f"{'Image':>11}  {'raw':>8}  {'lossless':>8}   frames per second that leave room to catch up"]
    for w, h in SIZES:
        size = w * h
        out.append(f"{w:>6}x{h:<4}  {usable / size:8.0f}  {min(usable * factor, compress) / size:8.0f}")
    out += ["", "At those rates an outage is bridged for about"]
    for name, rate in (("raw", usable), ("lossless", min(usable, compress / factor))):
        alone = ram / rate
        both = f"{ram / (rate - storage):.0f} s" if rate > storage else "as long as the storage has room"
        out.append(f"  {name:<9} {alone:.0f} s from RAM" + (f", with storage: {both}" if storage else ""))
    return out


def run(say: Callable[[str], None], network: float | None, spill_dir: Path | None, ram_bytes: int,
        seconds: float = 3.0) -> int:
    cores = os.cpu_count() or 1
    threads = max(1, cores - 1)
    compress, factor = lossless_speed(threads, seconds)
    say(f"Lossless compression: {compress / 1e6:.0f} MB/s with {threads} of {cores} cores, "
        f"{factor:.1f} times smaller (on a noisy test image)")
    storage = 0.0
    if spill_dir is not None and spill_dir.is_dir() and os.access(spill_dir, os.W_OK):
        storage = storage_speed(spill_dir, seconds)
        say(f"Buffer storage: {storage / 1e6:.0f} MB/s ({spill_dir})")
    else:
        say("Buffer storage: none; outages are bridged from RAM only")
    say(f"Buffer in RAM: {ram_bytes / 1e6:.0f} MB")
    if network is None:
        say("Network: not measured. Run 'piopsin bench CAMERA' on the computer that records.")
        network = 25e6
        say("The table assumes 25 MB/s, as on a Pi 3B+ by cable.")
    say("")
    for line in table(network, compress, factor, ram_bytes, storage):
        say(line)
    return 0
