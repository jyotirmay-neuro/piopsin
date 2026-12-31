"""The camera service: one camera, one controller at a time, any number of observers.

Who may do what:

- anyone (with the access key, if one is set) can ask for `info` and `status`;
- `open` gives one client the *lease*; only its holder can change settings or start a stream;
- a lease holder that goes silent keeps its stream: capture continues into the buffer for `orphan_s` seconds, so a
  network outage or a rebooting switch costs nothing. After that the stream is finished and what was not received is
  kept on storage ("retained") until somebody fetches or discards it.
"""

from __future__ import annotations

import contextlib
import logging
import secrets
import shutil
import socket
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, fields, replace
from pathlib import Path
from typing import Any

from piopsin import __version__, protocol
from piopsin.protocol import Kind
from piopsin.server.buffer import FrameStore, LatestStore, Limits, Retained, recover
from piopsin.server.encode import make_encoder
from piopsin.server.lines import Gpio, LineSet, parse
from piopsin.server.source import Captured, Settings, Source, SourceError
from piopsin.server.stream import Gate, Stream

log = logging.getLogger("piopsin.service")

SILENT_S = 10.0             # a lease holder silent for this long may be replaced
PREVIEW_FPS = 15.0
SEND_TIMEOUT_MS = 15_000    # unacknowledged TCP data for this long means the link is dead


@dataclass
class Config:
    name: str = ""                      # nickname shown to the user
    host: str = ""                      # address to listen on; "" = all
    port: int = protocol.DEFAULT_PORT
    access_key: str = ""
    limits: Limits = Limits()
    spill_dir: Path | None = None
    orphan_s: float = 600.0
    encoder_threads: int = 3
    discovery: bool = True
    lines: tuple[dict[str, Any], ...] = ()


class RequestError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass
class _Lease:
    token: str
    client_id: str
    client_name: str
    seen: float


class CameraService:
    def __init__(self, source: Source, config: Config | None = None,
                 health: Callable[[], dict[str, Any]] | None = None, pins: Callable[[], Gpio] | None = None,
                 save: Callable[[dict[str, Any]], None] | None = None):
        """`pins` makes the access to the GPIO header; `save` stores changed settings (name, lines) for good."""
        self.source = source
        self.config = config or Config()
        self.boot_id = secrets.token_hex(6)
        self.stream: Stream | None = None
        self.retained: dict[str, Retained] = {}
        self.warnings: list[str] = []
        self.applied: dict[str, Any] = {}
        self._health = health or dict
        self._pins = pins
        self._save = save
        self.lines: LineSet | None = None
        self._lease: _Lease | None = None
        self._lock = threading.RLock()
        self._retire_lock = threading.RLock()       # held while a stream moves to storage; taken before _lock
        self._data_sockets: dict[str, socket.socket] = {}
        self._stop = threading.Event()
        self._listener: socket.socket | None = None
        self._discovery: socket.socket | None = None
        self._connections: set[socket.socket] = set()
        self.port = self.config.port

    # ------------------------------------------------------------------ life cycle

    def start(self) -> None:
        if self.config.spill_dir is not None:
            for r in recover(self.config.spill_dir):
                self.retained[r.stream_id] = r
                log.warning("stream %s was never fully received: %d records kept", r.stream_id, len(r.index))
        try:
            self._set_lines(list(self.config.lines))
        except SourceError as exc:
            log.error("TTL lines are off: %s", exc)
            self.warnings.append(f"TTL lines are off: {exc}")
        s = socket.create_server((self.config.host, self.config.port), backlog=16, reuse_port=False)
        self.port = s.getsockname()[1]
        self._listener = s
        threading.Thread(target=self._accept_loop, name="accept", daemon=True).start()
        threading.Thread(target=self._watch_loop, name="watch", daemon=True).start()
        if self.config.discovery:
            self._start_discovery()
        log.info("PiOpsin %s serving %s on port %d", __version__, self.describe()["serial"], self.port)

    def close(self) -> None:
        """Orderly shutdown: finish the stream and put what is still in RAM on storage."""
        self._stop.set()
        for s in (self._listener, self._discovery):
            if s is not None:
                _shut(s)
        with self._lock:
            stream, self.stream = self.stream, None
            if stream is not None:
                self._retire(stream, "the camera was shut down")
        for s in list(self._connections):
            _shut(s)
        self.source.close()
        if self.lines is not None:
            self.lines.close()

    def kill(self) -> None:
        """Test helper: vanish as in a power cut. Nothing is finished or saved."""
        self._stop.set()
        for s in (self._listener, self._discovery, *self._connections):
            if s is not None:
                _shut(s)
        self.source.stop()

    def describe(self) -> dict[str, Any]:
        return {**self.source.describe(), "name": self.config.name, "version": __version__, "boot_id": self.boot_id,
                "lines": self.lines.inputs() if self.lines else [],
                "line_config": [line.to_dict() for line in self.lines.lines] if self.lines else []}

    # ------------------------------------------------------------------ TTL lines

    def _set_lines(self, entries: list[dict[str, Any]]) -> None:
        lines = parse(entries)
        old, self.lines = self.lines, None
        if old is not None:
            old.close()
        if lines:
            if self._pins is None:
                raise SourceError("this camera has no GPIO header")
            self.lines = LineSet(self._pins(), lines)
        if hasattr(self.source, "pulses"):
            self.source.pulses = self.lines.pulses_at if self.lines is not None else None

    def _annotate(self, frame: Captured) -> Captured:
        """What the lines were doing when the frame was taken."""
        if self.lines is None:
            return frame
        count, _length = self.lines.pulses_at(frame.timestamp_ns)
        return replace(frame, line_status=self.lines.status_at(frame.timestamp_ns), trigger_count=count)

    def _update_outputs(self) -> None:
        lines, stream = self.lines, self.stream
        if lines is None:
            return
        running = stream is not None and not stream.ended and isinstance(stream.store, FrameStore)
        lines.set("recording", running and not stream.waiting)
        warning = False
        if stream is not None:
            b = stream.store.stats()
            limit = b.ram_limit + b.spill_limit
            warning = any(stream.dropped.values()) or bool(limit and (b.ram_used + b.spill_used) / limit > 0.7)
        lines.set("warning", warning)

    def op_set_lines(self, request: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._need_lease(request)
            if self.stream is not None and not self.stream.ended:
                raise RequestError("streaming", "lines cannot change while the camera is streaming")
            before = [line.to_dict() for line in self.lines.lines] if self.lines else []
            try:
                self._set_lines(request.get("lines"))
            except SourceError:
                self._set_lines(before)
                raise
            self.config = replace(self.config, lines=tuple(request["lines"]))
            self._store()
            return {"line_config": [line.to_dict() for line in self.lines.lines] if self.lines else []}

    def op_set_output(self, request: dict[str, Any]) -> None:
        with self._lock:
            self._need_lease(request)
            if self.lines is None:
                raise RequestError("camera", "no lines are configured")
            self.lines.set_user(int(request.get("gpio", -1)), bool(request.get("active")))

    def op_set_name(self, request: dict[str, Any]) -> None:
        name = request.get("name")
        if not isinstance(name, str) or len(name) > 60 or not name.isprintable():
            raise RequestError("bad_request", "a name is up to 60 printable characters")
        with self._lock:
            self._need_lease(request)
            self.config = replace(self.config, name=name.strip())
            self._store()

    def _store(self) -> None:
        if self._save is not None:
            self._save({"name": self.config.name, "lines": list(self.config.lines)})

    # ------------------------------------------------------------------ discovery

    def _start_discovery(self) -> None:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((self.config.host, protocol.DISCOVERY_PORT))
        except OSError as exc:
            self.warnings.append(f"network discovery is off: {exc}")
            return
        self._discovery = s
        threading.Thread(target=self._discovery_loop, args=(s,), name="discovery", daemon=True).start()

    def _discovery_loop(self, s: socket.socket) -> None:
        while not self._stop.is_set():
            try:
                data, peer = s.recvfrom(256)
            except OSError:
                return
            if data.strip() != protocol.DISCOVERY_QUERY:
                continue
            d = self.describe()
            reply = {k: d.get(k) for k in ("model", "serial", "name", "version")} | {"port": self.port}
            with contextlib.suppress(OSError):
                s.sendto(protocol.encode_json(Kind.REPLY, reply), peer)

    # ------------------------------------------------------------------ connections

    def _accept_loop(self) -> None:
        while not self._stop.is_set():
            try:
                conn, peer = self._listener.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(conn, peer), name=f"client-{peer[0]}", daemon=True).start()

    def _serve(self, conn: socket.socket, peer) -> None:
        self._connections.add(conn)
        try:
            protocol.tune(conn)
            conn.settimeout(60)
            if hasattr(socket, "TCP_USER_TIMEOUT"):
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, SEND_TIMEOUT_MS)
            self._handshake(conn)
            while not self._stop.is_set():
                record = protocol.recv(conn)
                if record.kind is Kind.ATTACH:
                    self._serve_data(conn, record.json())
                    return
                if record.kind is not Kind.REQUEST:
                    raise protocol.ProtocolError(f"unexpected {record.kind.name} record")
                conn.sendall(protocol.encode_json(Kind.REPLY, self._answer(record.json())))
        except (OSError, protocol.ConnectionClosed):
            pass
        except protocol.ProtocolError as exc:
            log.warning("%s: %s", peer[0], exc)
        finally:
            self._connections.discard(conn)
            _shut(conn)

    def _handshake(self, conn: socket.socket) -> None:
        hello = protocol.recv(conn).json()
        if hello.get("op") != "hello":
            raise protocol.ProtocolError("expected hello")
        challenge = secrets.token_hex(16) if self.config.access_key else None
        conn.sendall(protocol.encode_json(Kind.REPLY, {
            "ok": True, "protocol": protocol.VERSION, "challenge": challenge,
            "device": self.describe() if challenge is None else None}))
        if challenge is None:
            return
        proof = protocol.recv(conn).json().get("proof")
        if not protocol.verify(self.config.access_key, challenge, proof):
            time.sleep(1.0)     # makes guessing slow
            conn.sendall(protocol.encode_json(Kind.REPLY, {
                "ok": False, "code": "access_key", "error": "the camera needs its access key"}))
            raise protocol.ProtocolError("wrong access key")
        conn.sendall(protocol.encode_json(Kind.REPLY, {"ok": True, "device": self.describe()}))

    def _answer(self, request: dict[str, Any]) -> dict[str, Any]:
        op = str(request.get("op"))
        handler = getattr(self, f"op_{op}", None)
        try:
            if handler is None:
                raise RequestError("unknown_op", f"this camera does not know the request {op!r}")
            return {"ok": True, **(handler(request) or {})}
        except RequestError as exc:
            return {"ok": False, "code": exc.code, "error": str(exc)}
        except SourceError as exc:
            return {"ok": False, "code": "camera", "error": str(exc)}
        except Exception as exc:  # noqa: BLE001 - a bad request must not take the camera down
            log.exception("request %s failed", op)
            return {"ok": False, "code": "internal", "error": f"{type(exc).__name__}: {exc}"}

    # ------------------------------------------------------------------ data connection

    def _records(self, attach: dict[str, Any]) -> tuple[str, FrameStore | Retained]:
        if attach.get("retained"):
            r = self.retained.get(str(attach["retained"]))
            if r is None:
                raise RequestError("no_stream", "no such retained stream")
            return r.stream_id, r
        with self._lock:
            self._need_lease(attach)
            if self.stream is None or self.stream.id != attach.get("stream"):
                raise RequestError("no_stream", "the stream no longer exists on the camera")
            return self.stream.id, self.stream.store

    def _speed_test(self, conn: socket.socket, seconds: float) -> None:
        """Send incompressible data as fast as the link takes it; the client measures."""
        chunk = protocol.encode(Kind.KEEPALIVE, payload=secrets.token_bytes(256 << 10))
        until = time.monotonic() + min(max(seconds, 0.1), 5.0)
        while time.monotonic() < until and not self._stop.is_set():
            conn.sendall(chunk)

    def _serve_data(self, conn: socket.socket, attach: dict[str, Any]) -> None:
        if attach.get("speed_test"):
            if self.stream is None:
                self._speed_test(conn, float(attach["speed_test"]))
            return
        try:
            key, store = self._records(attach)
        except RequestError as exc:
            conn.sendall(protocol.encode_json(Kind.ATTACHED, {"ok": False, "code": exc.code, "error": str(exc)}))
            return
        after = int(attach.get("after", 0))
        if isinstance(store, Retained):
            conn.sendall(protocol.encode_json(Kind.ATTACHED, {"ok": True, "first": store.first, "last": store.last}))
            conn.settimeout(None)
            for seq in sorted(s for s in store.index if s > after):
                conn.sendall(store.get(seq))
            conn.sendall(protocol.encode(Kind.KEEPALIVE))
            with contextlib.suppress(protocol.ConnectionClosed, OSError):
                conn.settimeout(60)
                protocol.recv(conn)     # wait until the client has read everything and closes
            return
        with self._lock:
            old, self._data_sockets[key] = self._data_sockets.get(key), conn
        if old is not None:
            _shut(old)                  # the client reconnected; the old connection is dead
        store.ack(int(attach.get("acked", 0)))
        conn.sendall(protocol.encode_json(Kind.ATTACHED, {"ok": True, "head": store.head, "acked": store.acked}))
        conn.settimeout(None)
        token = attach.get("token")
        threading.Thread(target=self._ack_loop, args=(conn, store, token), name="acks", daemon=True).start()
        seq = after + 1
        keepalive = protocol.encode(Kind.KEEPALIVE)
        try:
            while not self._stop.is_set() and self._data_sockets.get(key) is conn:
                record = store.get(seq, timeout=1.0)
                if record is None:
                    seq = max(seq, store.acked + 1)
                    conn.sendall(keepalive)
                    continue
                conn.sendall(record)
                seq = store.next_after(seq)
        finally:
            with self._lock:
                if self._data_sockets.get(key) is conn:
                    del self._data_sockets[key]

    def _ack_loop(self, conn: socket.socket, store: FrameStore, token: Any) -> None:
        try:
            while True:
                record = protocol.recv(conn)
                if record.kind is Kind.ACK:
                    store.ack(int(record.json()["seq"]))
                    self._touch(token)
        except (OSError, protocol.ConnectionClosed, protocol.ProtocolError, KeyError, ValueError):
            _shut(conn)

    # ------------------------------------------------------------------ lease

    def _touch(self, token: Any) -> None:
        lease = self._lease
        if lease is not None and lease.token == token:
            lease.seen = time.monotonic()

    def _need_lease(self, request: dict[str, Any]) -> _Lease:
        lease = self._lease
        if lease is None or lease.token != request.get("token"):
            raise RequestError("no_lease", "this client does not control the camera (any more)")
        lease.seen = time.monotonic()
        return lease

    def op_open(self, request: dict[str, Any]) -> dict[str, Any]:
        client_id = str(request.get("client_id") or "")
        client_name = str(request.get("client_name") or "another computer")
        with self._retire_lock, self._lock:
            lease = self._lease
            if lease is not None:
                silent = time.monotonic() - lease.seen
                streaming = self.stream is not None
                same = bool(client_id) and lease.client_id == client_id
                renewed = lease.token == request.get("token")
                if renewed:
                    pass
                elif silent < SILENT_S or (streaming and not same and not request.get("force")):
                    state = "recording" if streaming else "open"
                    raise RequestError("busy", f"the camera is {state} on {lease.client_name}"
                                       + (f" (not heard from for {silent:.0f} s)" if silent >= SILENT_S else ""))
                if self.stream is not None:
                    stream, self.stream = self.stream, None
                    self._retire(stream, "taken over by another client")
            self._lease = _Lease(secrets.token_hex(8), client_id, client_name, time.monotonic())
            return {"token": self._lease.token, "device": self.describe()}

    def op_close(self, request: dict[str, Any]) -> None:
        with self._lock:
            self._need_lease(request)
            self._drop_stream()
            self._lease = None

    # ------------------------------------------------------------------ requests

    def op_info(self, _request: dict[str, Any]) -> dict[str, Any]:
        return {"device": self.describe()}

    def op_ping(self, request: dict[str, Any]) -> dict[str, Any]:
        self._touch(request.get("token"))
        return {"clock_ns": self.source.clock_ns()}

    def problems(self, health: dict[str, Any]) -> list[str]:
        """Everything a user should know about, in plain words."""
        missing = getattr(self.source, "problem", "")
        return [*([missing] if missing else []), *self.warnings, *health.get("problems", [])]

    def op_status(self, request: dict[str, Any]) -> dict[str, Any]:
        self._touch(request.get("token"))
        health = self._health()
        with self._lock:
            lease, stream = self._lease, self.stream
            return {
                "clock_ns": self.source.clock_ns(), "boot_id": self.boot_id,
                "state": "idle" if stream is None else "ended" if stream.ended else "streaming",
                "controller": lease.client_name if lease else None,
                "stream": stream.status() if stream else None, "health": health,
                "retained": self._retained_list(), "warnings": self.problems(health),
                "line_levels": self.lines.levels() if self.lines else {}}

    def op_apply(self, request: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._need_lease(request)
            if self.stream is not None and not self.stream.ended:
                raise RequestError("streaming", "settings cannot change while the camera is streaming")
            applied = self.source.apply(parse_settings(request.get("settings")))
            self.applied = applied.values
            return {"values": applied.values, "warnings": applied.warnings}

    def op_start(self, request: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._need_lease(request)
            self._drop_stream()
            if not self.applied:
                self.applied = self.source.apply(Settings()).values
            a = self.applied
            _x, _y, w, h = a["roi"]
            native = a["stream_format"] in self.source.describe().get("native_stream_formats", ["raw"])
            encoder = make_encoder("raw" if native else a["stream_format"], int(a.get("quality") or 0), w, h, a["fps"])
            stream_id = secrets.token_hex(6)
            preview = bool(request.get("preview"))
            gate = None
            if request.get("gate") and not preview:
                if self.lines is None:
                    raise SourceError("no line is set to start and stop the recording: set one with 'piopsin lines'")
                pre_s = min(max(float(request.get("pre_trigger_s") or 0.0), 0.0), 10.0)
                box: list[Stream] = []
                window = self.lines.arm(lambda w: self._gate_event(box, w), self.source.clock_ns())
                gate = Gate(window, round(pre_s * 1e9))
            if self.lines is not None:
                self.lines.reset_counts(self.source.clock_ns())
            stream = Stream(self.source, LatestStore() if preview else self._new_store(stream_id, request), encoder, a,
                            workers=self.config.encoder_threads, stream_id=stream_id,
                            fps_limit=PREVIEW_FPS if preview else None, gate=gate, annotate=self._annotate)
            if gate is not None:
                box.append(stream)
            try:
                stream.start()
            except BaseException:
                stream.store.close()
                raise
            self.stream = stream
            self._update_outputs()
            log.info("stream %s started for %s: %s", stream_id, self._lease.client_name, a)
            return {"stream": stream_id, "boot_id": self.boot_id, "clock_ns": self.source.clock_ns()}

    def _gate_event(self, box: list[Stream], window) -> None:
        if box:
            box[0].gate_changed(window)
            self._update_outputs()

    def _new_store(self, stream_id: str, request: dict[str, Any]) -> FrameStore:
        folder = self.config.spill_dir / stream_id if self.config.spill_dir is not None else None
        manifest = {"device": self.describe(), "settings": self.applied, "stream": stream_id,
                    "started_unix": time.time(), "client": self._lease.client_name,
                    "note": str(request.get("note") or "")}
        used = sum(r.size for r in self.retained.values())
        limits = replace(self.config.limits, spill_bytes=max(0, self.config.limits.spill_bytes - used))
        return FrameStore(limits, folder, manifest)

    def op_finish(self, request: dict[str, Any]) -> dict[str, Any]:
        """Stop capturing but keep delivering what was captured."""
        with self._lock:
            self._need_lease(request)
            stream = self.stream
        if stream is None:
            raise RequestError("no_stream", "the camera is not streaming")
        stream.finish(str(request.get("reason") or "stopped"))
        self._update_outputs()
        return {"head": stream.store.head}

    def op_stop(self, request: dict[str, Any]) -> None:
        """Stop and forget the stream, received or not."""
        with self._lock:
            self._need_lease(request)
            self._drop_stream()

    def op_discard_retained(self, request: dict[str, Any]) -> None:
        with self._lock:
            r = self.retained.pop(str(request.get("retained")), None)
        if r is None:
            raise RequestError("no_stream", "no such retained stream")
        r.discard()

    # ------------------------------------------------------------------ streams nobody is receiving

    def _retained_list(self) -> list[dict[str, Any]]:
        return [{"id": r.stream_id, "records": len(r.index), "bytes": r.size, "manifest": r.manifest}
                for r in self.retained.values()]

    def _drop_stream(self) -> None:
        stream, self.stream = self.stream, None
        if stream is not None:
            stream.finish("discarded")
            stream.store.close(discard=True)
        if self.lines is not None:
            self.lines.disarm()
            self._update_outputs()

    def _retire(self, stream: Stream, reason: str) -> None:
        stream.finish(reason)
        if isinstance(stream.store, LatestStore):
            return
        pending = stream.store.stats().pending
        complete = stream.store.persist(timeout=120)
        if not complete:
            log.error("stream %s: not everything fitted on storage; the newest frames are lost", stream.id)
        stream.store.close(discard=False)
        folder = stream.store.folder
        if pending <= 1:            # only the END record: every frame had arrived
            if folder is not None:
                shutil.rmtree(folder, ignore_errors=True)
            return
        for r in recover(self.config.spill_dir) if self.config.spill_dir is not None else []:
            if r.stream_id == stream.id:
                self.retained[r.stream_id] = r

    def _watch_loop(self) -> None:
        while not self._stop.wait(0.25):
            try:
                self._update_outputs()
            except Exception as exc:  # noqa: BLE001 - an output pin must not end the watch
                log.warning("output lines: %s", exc)
            with self._retire_lock:
                with self._lock:
                    lease, stream = self._lease, self.stream
                    if lease is None or time.monotonic() - lease.seen < self.config.orphan_s:
                        continue
                    self._lease = self.stream = None
                if stream is not None:
                    log.error("%s has not been heard from for %.0f s; ending stream %s", lease.client_name,
                              self.config.orphan_s, stream.id)
                    self._retire(stream, "the receiving computer disappeared")


def parse_settings(values: Any) -> Settings:
    if not isinstance(values, dict):
        raise RequestError("bad_request", "settings must be an object")
    known = {f.name for f in fields(Settings)}
    unknown = set(values) - known
    if unknown:
        raise RequestError("bad_request", f"unknown setting(s): {', '.join(sorted(unknown))}")
    values = dict(values)
    roi = values.get("roi")
    if roi is not None:
        if not (isinstance(roi, (list, tuple)) and len(roi) == 4 and all(isinstance(v, int) and v >= 0 for v in roi)):
            raise RequestError("bad_request", "roi must be [x, y, width, height]")
        values["roi"] = tuple(roi)
    return Settings(**{k: v for k, v in values.items() if v is not None})


def _shut(s: socket.socket) -> None:
    with contextlib.suppress(OSError):
        s.shutdown(socket.SHUT_RDWR)
    with contextlib.suppress(OSError):
        s.close()
