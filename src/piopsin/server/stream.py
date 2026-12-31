"""One recording's worth of frames: capture callback -> encoder threads -> buffer.

Every frame the camera delivers is either stored in the buffer or counted in `dropped`; there is no third outcome.
A dropped frame leaves a jump in `frame_id` that the receiver can see, while `seq` stays contiguous.
"""

from __future__ import annotations

import logging
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
from typing import Any

from piopsin.protocol import Codec, FrameFlag, FrameMeta, Kind, encode_frame, encode_json
from piopsin.server.buffer import FrameStore, LatestStore
from piopsin.server.encode import RawEncoder
from piopsin.server.lines import Window
from piopsin.server.source import Captured, Source

log = logging.getLogger("piopsin.stream")

QUEUE_BYTES = 48 << 20
HELD_BYTES = 64 << 20       # frames held while waiting for a start signal
LATE_NS = 500_000_000       # a start signal is acted on at most this long after it happened


@dataclass
class Gate:
    """A recording that a TTL line starts and stops. `window` is filled in when that happens."""

    window: Window
    pre_ns: int = 0             # also keep this much from before the start


class Stream:
    def __init__(self, source: Source, store: FrameStore | LatestStore, encoder: RawEncoder, applied: dict[str, Any],
                 workers: int = 3, stream_id: str | None = None, queue_bytes: int = QUEUE_BYTES,
                 fps_limit: float | None = None, gate: Gate | None = None,
                 annotate: Callable[[Captured], Captured] | None = None):
        self.id = stream_id or uuid.uuid4().hex[:12]
        self.source, self.store, self.encoder, self.applied = source, store, encoder, applied
        self.captured = 0
        self.dropped = {"encoder": 0, "buffer": 0}
        self.ended = False
        self.end_reason = ""
        self.error = ""
        self.last_frame_id: int | None = None
        self.last_timestamp_ns: int | None = None
        self.last_stored_frame_id: int | None = None
        self._min_interval_ns = 0.95e9 / fps_limit if fps_limit else 0.0    # live view only
        self._annotate = annotate
        self._gate = gate
        self._held: deque[Captured] = deque()
        self._held_bytes = 0
        self._gate_closing = False
        self._queue_limit = queue_bytes
        self._queued = 0
        self._need_key = False
        self._stopping = False
        self._pool = ThreadPoolExecutor(workers if encoder.parallel else 1, thread_name_prefix="encode")
        self._pending: deque[tuple[Future, int]] = deque()
        self._cond = threading.Condition(threading.RLock())
        self._finish_lock = threading.Lock()
        self._writer = threading.Thread(target=self._write_loop, name="stream-writer", daemon=True)

    def start(self) -> None:
        self._writer.start()
        try:
            self.source.start(self._on_frame, self._on_error)
        except BaseException:
            with self._cond:
                self._stopping = True
                self._cond.notify_all()
            raise

    # ------------------------------------------------------------------ capture thread

    def _on_frame(self, frame: Captured) -> None:
        with self._cond:
            if self._stopping:
                return
            if self._min_interval_ns and self.last_timestamp_ns is not None \
                    and frame.timestamp_ns - self.last_timestamp_ns < self._min_interval_ns:
                return
            if self._gate is not None:
                self._gated(frame)
            else:
                self._take(frame)

    def _take(self, frame: Captured) -> None:
        """Queue a frame for the stream, or count it as dropped."""
        size = len(frame.data)
        with self._cond:
            self.captured += 1
            self.last_frame_id, self.last_timestamp_ns = frame.frame_id, frame.timestamp_ns
            if self._queued and self._queued + size > self._queue_limit:
                self._drop("encoder", frame)
                return
            if self._annotate is not None:
                frame = self._annotate(frame)
            frame = replace(frame, data=bytes(frame.data))
            work = self.encoder.encode if frame.codec is Codec.RAW else _same
            self._pending.append((self._pool.submit(work, frame), size))
            self._queued += size
            self._cond.notify_all()

    # ------------------------------------------------------------------ start and stop by a line

    @property
    def waiting(self) -> bool:
        """For the start signal."""
        return self._gate is not None and self._gate.window.start_ns is None and not self.ended

    def _gated(self, frame: Captured) -> None:
        gate, w = self._gate, self._gate.window
        if w.start_ns is None:
            # The signal may already have happened without having been noticed yet, so recent frames are held back.
            self._held.append(replace(frame, data=bytes(frame.data)))
            self._held_bytes += len(frame.data)
            self._trim_held(frame.timestamp_ns - gate.pre_ns - LATE_NS)
            return
        self._release_held()
        if frame.timestamp_ns < w.start_ns - gate.pre_ns:
            return
        if w.stop_ns is not None and frame.timestamp_ns >= w.stop_ns:
            self._close_gate(0.0)
            return
        self._take(frame)

    def _trim_held(self, before_ns: int) -> None:
        """Forget held frames older than `before_ns`, but never one that a younger one needs to be decoded."""
        while len(self._held) > 1:
            following = next((i for i, f in enumerate(self._held) if i and f.flags & FrameFlag.KEYFRAME), None)
            if following is None or (self._held[following].timestamp_ns > before_ns and self._held_bytes <= HELD_BYTES):
                return
            for _ in range(following):
                self._held_bytes -= len(self._held.popleft().data)

    def _release_held(self) -> None:
        gate, w = self._gate, self._gate.window
        if not self._held:
            return
        self._trim_held(w.start_ns - gate.pre_ns)
        held, self._held, self._held_bytes = self._held, deque(), 0
        first = w.start_ns - gate.pre_ns
        needs_first = held[0].codec is Codec.H264
        for f in held:
            if (f.timestamp_ns >= first or needs_first) and (w.stop_ns is None or f.timestamp_ns < w.stop_ns):
                self._take(f)

    def gate_changed(self, _window: Window) -> None:
        """The start-stop line did something."""
        with self._cond:
            if self._gate is None or self._stopping:
                return
            if self._gate.window.start_ns is not None:
                self._release_held()
            if self._gate.window.stop_ns is not None:
                self._close_gate(max(0.5, 3.0 / float(self.applied.get("fps") or 30.0)))

    def _close_gate(self, delay_s: float) -> None:
        """End the stream; after a delay when frames from before the stop signal may still be on their way."""
        if delay_s == 0.0 or not self._gate_closing:
            self._gate_closing = True
            timer = threading.Timer(delay_s, self.finish, args=("ttl",))
            timer.daemon = True
            timer.start()

    def _on_error(self, message: str) -> None:
        self.error = message
        log.error("camera failed: %s", message)
        threading.Thread(target=self.finish, args=(f"camera failed: {message}",), daemon=True).start()

    def _drop(self, where: str, frame: Captured) -> None:
        self.dropped[where] += 1
        if self.dropped[where] in (1, 10, 100) or self.dropped[where] % 1000 == 0:
            log.error("frame %d dropped: %s (%d so far)", frame.frame_id,
                      "the processor is too slow for these settings" if where == "encoder" else "the buffer is full",
                      self.dropped[where])
        if frame.codec is Codec.H264:       # already encoded: later frames cannot be decoded without it
            self._need_key = True
            self.source.request_keyframe()
            getattr(self.encoder, "request_keyframe", _nothing)()

    # ------------------------------------------------------------------ writer thread

    def _write_loop(self) -> None:
        while True:
            with self._cond:
                while not self._pending and not self._stopping:
                    self._cond.wait()
                if not self._pending:
                    return
                future, size = self._pending[0]
            try:
                frame = future.result()
            except Exception as exc:  # noqa: BLE001 - whatever an encoder raises ends the stream visibly
                if not self.error:
                    self._on_error(f"encoding failed: {exc}")
                frame = None
            with self._cond:
                self._pending.popleft()
                self._queued -= size
                self._cond.notify_all()
            if frame is None:
                self.dropped["encoder"] += 1
                continue
            if self._need_key:
                if not frame.flags & FrameFlag.KEYFRAME:
                    self.dropped["buffer"] += 1         # undecodable without the frame lost before it
                    continue
                self._need_key = False
            seq = self.store.head + 1
            meta = FrameMeta(seq=seq, frame_id=frame.frame_id, timestamp_ns=frame.timestamp_ns, width=frame.width,
                             height=frame.height, codec=frame.codec, pixel_format=frame.pixel_format,
                             offset_x=frame.offset_x, offset_y=frame.offset_y, exposure_us=frame.exposure_us,
                             gain_db=frame.gain_db, line_status=frame.line_status,
                             trigger_count=frame.trigger_count, flags=frame.flags)
            if not self.store.put(seq, encode_frame(meta, frame.data)):
                self._drop("buffer", frame)
                continue
            self.last_stored_frame_id = frame.frame_id

    # ------------------------------------------------------------------ the end

    def finish(self, reason: str = "stopped") -> None:
        """Stop capturing. Everything captured so far stays in the buffer, followed by an END record."""
        with self._finish_lock:
            if self.ended:
                return
            self.source.stop()
            with self._cond:
                self._stopping = True
                self._cond.notify_all()
            if self._writer.is_alive():
                self._writer.join()
            self._pool.shutdown()
            self.encoder.close()
            seq = self.store.head + 1
            self.store.put(seq, encode_json(Kind.END, {
                "seq": seq, "reason": reason, "error": self.error, "captured": self.captured, "dropped": self.dropped,
                "last_frame_id": self.last_frame_id, "last_stored_frame_id": self.last_stored_frame_id,
                "last_timestamp_ns": self.last_timestamp_ns}), force=True)
            self.end_reason = reason
            self.ended = True
            log.info("stream %s finished (%s): %d captured, %d dropped, %d waiting to be received", self.id, reason,
                     self.captured, sum(self.dropped.values()), max(0, self.store.stats().pending - 1))

    def status(self) -> dict[str, Any]:
        stats = self.store.stats()
        return {"id": self.id, "waiting": self.waiting, "ended": self.ended, "end_reason": self.end_reason, "error": self.error,
                "head": self.store.head, "acked": self.store.acked, "captured": self.captured,
                "dropped": dict(self.dropped), "last_timestamp_ns": self.last_timestamp_ns,
                "buffer": stats.to_dict(), "monotonic": time.monotonic()}


def _same(frame: Captured) -> Captured:
    return frame


def _nothing() -> None:
    pass
