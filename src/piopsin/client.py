"""Receiving side: find cameras, control one, and read its frames without losing any.

    with Camera("192.168.1.42") as cam:
        cam.open()
        cam.apply(fps=30, exposure_us=5000)
        cam.start()
        for _ in range(100):
            frame = cam.read(timeout=5)
            ...                             # frame.pixels, frame.meta
            frame.release()                 # confirms it: the camera may forget it now
        cam.finish()                        # stop capturing ...
        while (frame := cam.read(5)): ...   # ... and read what is still on the way, until StreamEnded

The connection may break and come back at any time. `read` then simply returns None (no frame yet) until frames
arrive again, exactly where they left off; `flow()` says what is going on. Only `StreamLost` means that frames cannot
be recovered over this connection, for instance because the camera was switched off.
"""

from __future__ import annotations

import contextlib
import hashlib
import logging
import os
import socket
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from piopsin import protocol
from piopsin.decode import Decoder
from piopsin.protocol import Codec, FrameFlag, FrameMeta, Kind

log = logging.getLogger("piopsin.client")

SILENCE_S = 3.0             # reconnect after this; the camera sends something at least every second ...
QUIET_S = 1.6               # ... so already this long without a sign means the link is down
RETRY_S = 0.5
QUEUE_BYTES = 128 << 20
BAD_RECORD_RETRIES = 5


class CameraError(Exception):
    """The camera refused a request; `code` is machine-readable."""

    def __init__(self, message: str, code: str = "error"):
        super().__init__(message)
        self.code = code


class LinkDown(CameraError):
    """The camera cannot be reached right now."""

    def __init__(self, message: str):
        super().__init__(message, "link_down")


class StreamLost(CameraError):
    """The stream cannot be resumed: the camera restarted, or was unreachable for too long."""

    def __init__(self, message: str):
        super().__init__(message, "lost")


class StreamEnded(Exception):
    """Every frame of the stream has been read. `info` holds the camera's own final counts (`captured` is None when
    the stream was finished during an outage, before the camera could report them). `trailing_dropped` counts frames the
    camera dropped after the last one it could deliver, which no gap in the frame numbers shows."""

    def __init__(self, info: dict[str, Any]):
        super().__init__(info.get("reason", "ended"))
        self.info = info


@dataclass
class Applied:
    values: dict[str, Any]
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class Flow:
    """`state`: idle | live | waiting (for a start or trigger signal) | catching_up | link_down | ended | lost"""

    state: str
    pending: int = 0                # frames captured but not read yet, as far as known
    link_down_s: float = 0.0
    reconnects: int = 0
    buffer_fill: float = 0.0        # share of the camera's whole buffer in use
    dropped: int = 0                # frames the camera itself had to drop


class Frame:
    def __init__(self, meta: FrameMeta, pixels: np.ndarray, camera: Camera | None = None):
        self.meta = meta
        self.pixels = pixels
        self._camera = camera

    def release(self) -> None:
        """Confirm the frame (and all before it). Until then the camera keeps it."""
        camera, self._camera = self._camera, None
        if camera is not None:
            camera._consumed(self.meta.seq)


@dataclass
class BadFrame:
    """A record that arrived damaged every time it was requested. Its frame is lost."""

    seq: int
    reason: str


def client_id() -> str:
    """The same for every program this user runs on this computer, and meaningless to anyone else."""
    who = f"{uuid.getnode()}:{socket.gethostname()}:{os.environ.get('USERNAME') or os.environ.get('USER') or ''}"
    return hashlib.sha256(who.encode()).hexdigest()[:16]


def _connect(host: str, port: int, key: str, timeout: float) -> tuple[socket.socket, dict[str, Any]]:
    """A connection that has said hello, and the camera's description."""
    try:
        s = socket.create_connection((host, port), timeout=timeout)
    except OSError as exc:
        raise LinkDown(f"cannot reach the camera at {host}:{port}: {exc}") from None
    try:
        protocol.tune(s)
        s.sendall(protocol.encode_json(Kind.REQUEST, {"op": "hello"}))
        reply = protocol.recv(s).json()
        if reply.get("challenge"):
            s.sendall(protocol.encode_json(Kind.REQUEST, {"op": "auth", "proof": protocol.sign(key, reply["challenge"])}))
            reply = protocol.recv(s).json()
            if not reply.get("ok"):
                raise CameraError(str(reply.get("error")), str(reply.get("code")))
        return s, reply["device"]
    except (OSError, protocol.ConnectionClosed) as exc:
        s.close()
        raise LinkDown(f"the camera at {host}:{port} did not answer: {exc}") from None
    except protocol.ProtocolError as exc:
        s.close()
        raise CameraError(f"{host}:{port} is not a compatible PiOpsin camera: {exc}", "protocol") from None
    except BaseException:
        s.close()
        raise


class Camera:
    def __init__(self, host: str, port: int = protocol.DEFAULT_PORT, key: str = "", name: str = "",
                 timeout: float = 5.0, max_outage_s: float = 1800.0):
        self.host, self.port, self._key, self._timeout = host, port, key, timeout
        self.max_outage_s = max_outage_s
        self._name = name or socket.gethostname()
        self._control: socket.socket | None = None
        self._control_lock = threading.Lock()
        self._token: str | None = None
        self._offsets: deque[tuple[int, int]] = deque(maxlen=32)    # (round trip, camera clock - ours)
        self._closed = threading.Event()
        self._beat: threading.Thread | None = None
        self._last_status: dict[str, Any] = {}
        self._applied: dict[str, Any] = {}
        self._reset_stream()
        self._control, self.device = _connect(host, port, key, timeout)

    def __enter__(self) -> Camera:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    # ------------------------------------------------------------------ control

    def request(self, op: str, timeout: float | None = None, **fields: Any) -> dict[str, Any]:
        with self._control_lock:
            return self._request(op, timeout, fields)

    def _request(self, op: str, timeout: float | None, fields: dict[str, Any]) -> dict[str, Any]:
        message = protocol.encode_json(Kind.REQUEST, {"op": op, "token": self._token, **fields})
        for attempt in (1, 2):
            fresh = self._control is None
            if fresh:
                self._control, self.device = _connect(self.host, self.port, self._key, self._timeout)
            try:
                self._control.settimeout(timeout or self._timeout)
                self._control.sendall(message)
                reply = protocol.recv(self._control).json()
                break
            except (OSError, protocol.ConnectionClosed, protocol.ProtocolError) as exc:
                self._control.close()
                self._control = None
                # An idle connection may have died unnoticed; a request that timed out may still be running.
                if fresh or attempt == 2 or isinstance(exc, TimeoutError):
                    raise LinkDown(f"the camera did not answer {op!r}: {exc}") from None
        if not reply.get("ok"):
            raise CameraError(str(reply.get("error")), str(reply.get("code")))
        return reply

    def open(self, force: bool = False) -> None:
        """Take control of the camera. CameraError with code "busy" when another client has it."""
        reply = self.request("open", 150, client_id=client_id(), client_name=self._name, force=force)
        self._token, self.device = reply["token"], reply["device"]
        self._sync_clock()
        if self._beat is None:
            self._beat = threading.Thread(target=self._beat_loop, name="piopsin-heartbeat", daemon=True)
            self._beat.start()

    def apply(self, **settings: Any) -> Applied:
        reply = self.request("apply", 30, settings=settings)
        self._applied = reply["values"]
        return Applied(reply["values"], reply["warnings"])

    def set_lines(self, lines: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Say what each GPIO line does (see `piopsin.server.lines`); kept by the camera for good."""
        return self.request("set_lines", 30, lines=lines)["line_config"]

    def set_output(self, gpio: int, active: bool) -> None:
        self.request("set_output", gpio=gpio, active=active)

    def set_name(self, name: str) -> None:
        self.request("set_name", name=name)

    def status(self) -> dict[str, Any]:
        self._last_status = self.request("status")
        return self._last_status

    def close(self) -> None:
        """Give up control. A running stream is discarded; call `finish` and read to its end first to keep it."""
        self._stop_data()
        if self._token is not None and not self._closed.is_set():
            with contextlib.suppress(CameraError):
                self.request("close", 30)
        self._closed.set()
        self._token = None
        with self._control_lock:
            if self._control is not None:
                self._control.close()
                self._control = None

    def abandon(self) -> None:
        """Drop the connections without telling the camera, as a crash would."""
        self._closed.set()
        self._stop_data()
        if self._control is not None:
            self._control.close()

    # ------------------------------------------------------------------ clocks

    def _sync_clock(self, rounds: int = 8) -> None:
        for _ in range(rounds):
            t0 = time.perf_counter_ns()
            clock = self.request("ping")["clock_ns"]
            t1 = time.perf_counter_ns()
            self._offsets.append((t1 - t0, clock - (t0 + t1) // 2))

    def clock_offset_ns(self) -> int | None:
        """Camera clock minus this computer's `time.perf_counter_ns()`, from the quickest recent round trip."""
        return min(self._offsets)[1] if self._offsets else None

    def to_host_ns(self, timestamp_ns: int) -> int | None:
        """A frame's timestamp on this computer's `time.perf_counter_ns()` clock, good to a few milliseconds."""
        offset = self.clock_offset_ns()
        return None if offset is None else timestamp_ns - offset

    def _beat_loop(self) -> None:
        while not self._closed.wait(1.0):
            self._send_ack()
            if not self._control_lock.acquire(blocking=False):
                continue                # a request is running: that is a sign of life too
            try:
                t0 = time.perf_counter_ns()
                status = self._request("status", None, {})
                t1 = time.perf_counter_ns()
                self._offsets.append((t1 - t0, status["clock_ns"] - (t0 + t1) // 2))
                self._last_status = status
                if self._finish_wanted is not None and self._stream_id is not None:
                    self._request("finish", 30, {"reason": self._finish_wanted})
                    self._finish_wanted = None
            except CameraError as exc:
                log.debug("heartbeat: %s", exc)
            finally:
                self._control_lock.release()

    # ------------------------------------------------------------------ stream

    def _reset_stream(self) -> None:
        self._stream_id: str | None = None
        self._cond = threading.Condition()
        self._queue: deque[Any] = deque()
        self._queued = 0
        self._received = 0          # last sequence number taken from the network
        self._read = 0              # ... released by the reader
        self._acked = 0             # ... confirmed to the camera
        self._data: socket.socket | None = None
        self._send_lock = threading.Lock()
        self._ack_at = 0.0
        self._down_since: float | None = None
        self._heard_at = time.monotonic()
        self._reconnects = 0
        self._cutoff_ns: int | None = None
        self._finish_wanted: str | None = None
        self._trimmed = False
        self._ended: dict[str, Any] | None = None
        self._lost: str | None = None
        self._need_key = True
        self._preview = False
        self._gated = False
        self._reader: threading.Thread | None = None
        self._halt = threading.Event()

    def start(self, note: str = "", preview: bool = False, gate: bool = False, pre_trigger_s: float = 0.0) -> str:
        """Start streaming. With `preview`, only the newest frame is ever delivered, at a reduced rate: for looking
        at, not for recording. With `gate`, the camera's start-stop line decides when the recording begins and ends;
        `pre_trigger_s` adds frames from just before the start signal."""
        self._stop_data()
        self._reset_stream()
        reply = self.request("start", 150, note=note, preview=preview, gate=gate, pre_trigger_s=pre_trigger_s)
        self._gated = gate
        self._preview = preview
        self._stream_id = reply["stream"]
        self._last_status = {}
        self._down_since = time.monotonic()
        self._launch({"stream": self._stream_id})
        return self._stream_id

    def _launch(self, target: dict[str, Any]) -> None:
        self._reader = threading.Thread(target=self._receive_loop, args=(target, self._halt), name="piopsin-data",
                                        daemon=True)
        self._reader.start()

    def finish(self, reason: str = "stopped") -> None:
        """Stop capturing now; frames captured until now can still be read. Works during an outage too: the camera is
        told as soon as it is back, and frames from after this moment are left out."""
        offset = self.clock_offset_ns()
        if offset is not None and self._cutoff_ns is None:
            self._cutoff_ns = time.perf_counter_ns() + offset
        self._finish_wanted = reason
        try:
            self.request("finish", 30, reason=reason)
            self._finish_wanted = None
        except LinkDown:
            log.warning("the camera is unreachable; it will be stopped when it is back")

    def stop(self) -> None:
        """Stop and discard whatever has not been read."""
        self._stop_data()
        self._stream_id = None
        with contextlib.suppress(LinkDown):
            self.request("stop", 30)

    def read(self, timeout: float | None = None) -> Frame | BadFrame | None:
        """The next frame, or None after `timeout` seconds without one. Raises StreamEnded after the last frame and
        StreamLost when the stream cannot continue."""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._cond:
            while True:
                if self._queue:
                    item, size = self._queue.popleft()
                    self._queued -= size
                    self._cond.notify_all()
                    if isinstance(item, dict):
                        last, stored = item.get("last_frame_id"), item.get("last_stored_frame_id")
                        trailing = 0 if self._trimmed or last is None else last - (-1 if stored is None else stored)
                        self._ended = {**item, "trailing_dropped": trailing}
                    elif isinstance(item, Frame) and self._cutoff_ns is not None \
                            and item.meta.timestamp_ns > self._cutoff_ns:
                        # Taken after `finish` was called. If the camera has stopped, its END record with the final
                        # counts is right behind; if it cannot be reached, it may still be recording: end here.
                        self._trimmed = True
                        if self._finish_wanted is None:
                            self._read = max(self._read, item.meta.seq)
                            continue
                        self._ended = {"reason": self._finish_wanted, "captured": None, "dropped": {}}
                    else:
                        return item
                if self._ended is not None:
                    raise StreamEnded(self._ended)
                if self._lost is not None:
                    raise StreamLost(self._lost)
                if self._halt.is_set() or self._reader is None:
                    raise CameraError("the camera is not streaming", "idle")
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    return None
                self._cond.wait(remaining)

    def flow(self) -> Flow:
        stream = self._last_status.get("stream") or {}
        buf = stream.get("buffer") or {}
        capacity = buf.get("ram_limit", 0) + buf.get("spill_limit", 0)
        fill = (buf.get("ram_used", 0) + buf.get("spill_used", 0)) / capacity if capacity else 0.0
        with self._cond:
            pending = max(int(stream.get("head") or 0), self._received) - self._read
            now = time.monotonic()
            quiet = 0.0 if self._queue else now - self._heard_at
            down = now - self._down_since if self._down_since is not None else quiet if quiet > QUIET_S else 0.0
            if self._ended is not None:
                state, pending = "ended", 0
            elif self._lost is not None:
                state = "lost"
            elif self._reader is None:
                state, pending = "idle", 0
            elif down > 1.0:
                state = "link_down"
            else:
                state = "catching_up" if pending > max(8.0, self._fps()) else "live"
                triggered = self._applied.get("trigger", "off") == "external"
                if pending <= 0 and (triggered or (self._gated and stream.get("waiting", True))):
                    state = "waiting"
            return Flow(state, max(0, pending), down, self._reconnects, fill,
                        sum((stream.get("dropped") or {}).values()))

    def _fps(self) -> float:
        return float(self._applied.get("fps") or 30.0)

    # ------------------------------------------------------------------ receiving

    def _receive_loop(self, target: dict[str, Any], halt: threading.Event) -> None:
        decoder = Decoder()
        failures, failed_seq = 0, 0
        while not halt.is_set():
            try:
                if self._receive(target, decoder, halt):
                    return
            except StreamLost as exc:
                self._give_up(str(exc))
                return
            except protocol.ProtocolError as exc:
                failures = failures + 1 if failed_seq == self._received + 1 else 1
                failed_seq = self._received + 1
                log.warning("damaged data from the camera, asking again (%d): %s", failures, exc)
                if failures >= BAD_RECORD_RETRIES:
                    self._received += 1
                    self._need_key = True
                    self._enqueue(BadFrame(failed_seq, str(exc)), 0, halt)
                    failures = 0
            except (OSError, protocol.ConnectionClosed, LinkDown) as exc:
                log.debug("data connection: %s", exc)
            except CameraError as exc:
                self._give_up(str(exc))
                return
            finally:
                self._close_data()
            if halt.is_set():
                return
            with self._cond:
                if self._down_since is None:
                    self._down_since = self._heard_at
                    log.warning("lost the connection to the camera; it keeps recording into its buffer")
                down = time.monotonic() - self._down_since
            if down > self.max_outage_s:
                self._give_up(f"the camera has been unreachable for {down:.0f} s")
                return
            halt.wait(RETRY_S)

    def _receive(self, target: dict[str, Any], decoder: Decoder, halt: threading.Event) -> bool:
        """Receive until something breaks. True when the stream is complete."""
        s, device = _connect(self.host, self.port, self._key, SILENCE_S)
        with self._cond:
            if halt.is_set():
                s.close()
                return True
            self._data = s
        if target.get("stream") and device.get("boot_id") != self.device.get("boot_id"):
            raise StreamLost("the camera restarted")
        s.settimeout(SILENCE_S)
        s.sendall(protocol.encode_json(Kind.ATTACH, {**target, "token": self._token, "after": self._received,
                                                     "acked": self._read}))
        reply = protocol.recv(s).json()
        if not reply.get("ok"):
            raise StreamLost(str(reply.get("error")))
        with self._cond:
            if self._down_since is not None and self._received:
                self._reconnects += 1
                log.info("connected again after %.1f s", time.monotonic() - self._down_since)
            self._down_since = None
            self._heard_at = time.monotonic()
        while not halt.is_set():
            record = protocol.recv(s)
            self._heard_at = time.monotonic()
            if record.kind is Kind.KEEPALIVE:
                if target.get("retained"):
                    self._enqueue({"reason": "retained stream read to its end", "dropped": {}}, 0, halt)
                    return True
                continue
            if record.kind is Kind.END:
                info = record.json()
                for meta, pixels in decoder.flush():
                    self._enqueue(Frame(meta, pixels, self), pixels.nbytes, halt)
                self._received = int(info["seq"])
                self._enqueue(info, 0, halt)
                return True
            if record.kind is not Kind.FRAME:
                raise protocol.ProtocolError(f"unexpected {record.kind.name} record")
            meta = record.frame()
            if meta.seq <= self._received:
                continue
            if meta.seq != self._received + 1 and not target.get("retained") and not self._preview:
                raise protocol.ProtocolError(f"record {meta.seq} after {self._received}")
            if meta.codec is Codec.H264:
                if self._need_key and not meta.flags & FrameFlag.KEYFRAME:
                    self._received = meta.seq
                    self._enqueue(BadFrame(meta.seq, "needs an earlier frame that is gone"), 0, halt)
                    continue
                self._need_key = False
            finished = decoder.push(meta, record.payload)
            self._received = meta.seq
            for m, pixels in finished:
                self._enqueue(Frame(m, pixels, self), pixels.nbytes, halt)
        return True

    def _enqueue(self, item: Any, size: int, halt: threading.Event) -> None:
        with self._cond:
            while not self._preview and self._queued and self._queued + size > QUEUE_BYTES and not halt.is_set():
                self._cond.wait(0.5)    # the reader is slow: let the camera's buffer take it
            if self._preview:
                self._queue.clear()
                self._queued = 0
            self._queue.append((item, size))
            self._queued += size
            self._cond.notify_all()

    def _give_up(self, why: str) -> None:
        log.error("stream lost: %s", why)
        with self._cond:
            self._lost = why
            self._cond.notify_all()

    def _consumed(self, seq: int) -> None:
        self._read = max(self._read, seq)
        if time.monotonic() - self._ack_at > 0.2:
            self._send_ack()

    def _send_ack(self) -> None:
        with self._send_lock:
            s, seq = self._data, self._read
            if s is None or seq <= self._acked:
                return
            try:
                s.sendall(protocol.encode_json(Kind.ACK, {"seq": seq}))
                self._acked, self._ack_at = seq, time.monotonic()
            except OSError:
                pass        # the receive loop notices and reconnects

    def _close_data(self) -> None:
        with self._cond:
            s, self._data = self._data, None
        if s is not None:
            self._acked = 0     # say it again on the next connection
            with contextlib.suppress(OSError):
                s.shutdown(socket.SHUT_RDWR)
            s.close()

    def _stop_data(self) -> None:
        self._halt.set()
        with self._cond:
            self._cond.notify_all()
        self._close_data()
        if self._reader is not None and self._reader is not threading.current_thread():
            self._reader.join(timeout=10)
        self._reader = None

    def measure_link(self, seconds: float = 1.0) -> float | None:
        """Bytes per second this connection carries; None while the camera is streaming."""
        s, _device = _connect(self.host, self.port, self._key, self._timeout)
        total, start = 0, None
        try:
            s.sendall(protocol.encode_json(Kind.ATTACH, {"speed_test": seconds}))
            while True:
                record = protocol.recv(s)
                now = time.perf_counter()
                if start is None:
                    start = now             # the first record only starts the clock
                else:
                    total += len(record.payload)
        except (OSError, protocol.ConnectionClosed, protocol.ProtocolError):
            pass
        finally:
            s.close()
        return total / (now - start) if total else None

    # ------------------------------------------------------------------ retained streams

    def retained(self) -> list[dict[str, Any]]:
        """Streams the camera kept because nobody finished receiving them."""
        return self.status()["retained"]

    def fetch(self, stream_id: str) -> None:
        """Read a retained stream with `read`, like a live one. It stays on the camera until `discard`."""
        self._stop_data()
        self._reset_stream()
        self._stream_id = None
        self._down_since = time.monotonic()
        self._launch({"retained": stream_id})

    def discard(self, stream_id: str) -> None:
        self.request("discard_retained", 60, retained=stream_id)


# ---------------------------------------------------------------------------- discovery

@dataclass(frozen=True)
class Found:
    host: str
    port: int
    model: str
    serial: str
    name: str = ""
    version: str = ""


def _broadcast_addresses() -> list[tuple[str, str]]:
    """(own address, broadcast address) per network interface."""
    try:
        import psutil
    except ImportError:
        return [("", "255.255.255.255")]
    out = []
    for addresses in psutil.net_if_addrs().values():
        for a in addresses:
            if a.family == socket.AF_INET:
                out.append((a.address, "127.0.0.1" if a.address.startswith("127.") else a.broadcast
                            or "255.255.255.255"))
    return out or [("", "255.255.255.255")]


def discover(timeout: float = 1.0, port: int = protocol.DISCOVERY_PORT) -> list[Found]:
    """Every PiOpsin camera that answers a broadcast on any of this computer's networks."""
    sockets = []
    for own, target in _broadcast_addresses():
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            s.bind((own, 0))
            s.sendto(protocol.DISCOVERY_QUERY, (target, port))
            sockets.append(s)
        except OSError:
            continue
    found: dict[str, Found] = {}
    deadline = time.monotonic() + timeout
    import select

    while sockets and (left := deadline - time.monotonic()) > 0:
        ready, _, _ = select.select(sockets, [], [], left)
        for s in ready:
            try:
                data, (host, _port) = s.recvfrom(4096)
                d = protocol.decode(data).json()
                found.setdefault(d["serial"], Found(host, int(d["port"]), str(d["model"]), str(d["serial"]),
                                                    str(d.get("name") or ""), str(d.get("version") or "")))
            except (OSError, protocol.ProtocolError, KeyError, TypeError, ValueError):
                continue
    for s in sockets:
        s.close()
    return sorted(found.values(), key=lambda f: f.serial)
