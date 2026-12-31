"""The frame buffer that makes a network stall harmless.

Every record stays here until the receiving computer has confirmed it. Records live in RAM; only when RAM is filling
are the oldest ones moved to storage, so a healthy link never touches the SD card. Storage therefore always holds the
oldest unconfirmed records and RAM the newest, and reading them back in order is simple.

On storage, records are appended unchanged to segment files. A segment is deleted once all of it is confirmed. After a
crash or a power cut `recover()` reads back every intact record; a half-written one at the end fails its checksum and
is ignored.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import time
from collections import OrderedDict
from collections.abc import Iterator
from dataclasses import asdict, dataclass
from pathlib import Path

from piopsin import protocol
from piopsin.durable import atomic_write, seal, unseal

log = logging.getLogger("piopsin.buffer")

MB = 1 << 20
MANIFEST = "stream.json"
SUFFIX = ".seg"
STREAM_FOLDER = re.compile(r"[0-9a-f]{12}")     # a stream ID


@dataclass(frozen=True)
class Limits:
    ram_bytes: int = 256 * MB
    spill_bytes: int = 0                # 0 = no storage
    reserve_bytes: int = 256 * MB       # free space always left on the storage
    segment_bytes: int = 32 * MB
    spill_above: float = 0.5            # start moving to storage at this share of RAM ...
    spill_until: float = 0.3            # ... and stop here


@dataclass
class BufferStats:
    ram_used: int = 0
    ram_limit: int = 0
    spill_used: int = 0
    spill_limit: int = 0
    pending: int = 0                    # records not confirmed yet
    spilled_total: int = 0              # records that ever went to storage
    rejected: int = 0                   # records refused because everything was full
    spill_error: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class _Segment:
    path: Path
    first: int
    last: int
    size: int = 0


class FrameStore:
    """Records by contiguous sequence number, from the last confirmed one to the newest."""

    def __init__(self, limits: Limits, folder: Path | str | None = None, manifest: dict | None = None):
        self.limits = limits
        self.folder = Path(folder) if folder is not None and limits.spill_bytes > 0 else None
        self._manifest = manifest or {}
        self._ram: OrderedDict[int, bytes] = OrderedDict()
        self._ram_used = 0
        self._index: dict[int, tuple[Path, int, int]] = {}
        self._segments: list[_Segment] = []
        self._current = None            # open file of the last segment
        self._spill_used = 0
        self._head = 0                  # newest sequence number stored
        self._acked = 0
        self._spilling = False
        self._persist = False
        self._closed = False
        self._stats = BufferStats(ram_limit=limits.ram_bytes, spill_limit=limits.spill_bytes if self.folder else 0)
        self._lock = threading.Lock()
        self._changed = threading.Condition(self._lock)
        self._thread: threading.Thread | None = None
        if self.folder is not None:
            try:
                self.folder.parent.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                self._stats.spill_error = str(exc)
            self._thread = threading.Thread(target=self._spill_loop, name="buffer-spill", daemon=True)
            self._thread.start()

    # ------------------------------------------------------------------ producer

    def put(self, seq: int, record: bytes, force: bool = False) -> bool:
        """Store the next record. False when there is no room: the caller must count the frame as dropped.
        `force` is for the tiny end-of-stream record, which must always fit."""
        with self._changed:
            if self._closed:
                return False
            if seq != self._head + 1:
                raise ValueError(f"record {seq} does not follow {self._head}")
            if not force and self._ram_used + len(record) > self.limits.ram_bytes:
                self._stats.rejected += 1
                self._changed.notify_all()
                return False
            self._ram[seq] = record
            self._ram_used += len(record)
            self._head = seq
            self._changed.notify_all()
            return True

    # ------------------------------------------------------------------ consumer

    def get(self, seq: int, timeout: float | None = None) -> bytes | None:
        """The record with this sequence number; None after `timeout` seconds, or when it is already confirmed."""
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._changed:
            while True:
                if seq <= self._acked:
                    return None
                record = self._ram.get(seq)
                if record is not None:
                    return record
                place = self._index.get(seq)
                if place is not None:
                    break
                remaining = None if deadline is None else deadline - time.monotonic()
                if self._closed or (remaining is not None and remaining <= 0):
                    return None
                self._changed.wait(remaining)
        path, offset, size = place
        with open(path, "rb") as fh:
            fh.seek(offset)
            data = fh.read(size)
        if len(data) != size:
            raise OSError(f"{path.name}: record {seq} is incomplete on storage")
        return data

    def next_after(self, seq: int) -> int:
        """The sequence number to ask for after record `seq` was sent."""
        return seq + 1

    def ack(self, seq: int) -> None:
        """Everything up to and including `seq` has arrived: forget it."""
        doomed: list[Path] = []
        with self._changed:
            seq = min(seq, self._head)
            if seq <= self._acked:
                return
            for s in range(self._acked + 1, seq + 1):
                record = self._ram.pop(s, None)
                if record is not None:
                    self._ram_used -= len(record)
                self._index.pop(s, None)
            self._acked = seq
            while self._segments and self._segments[0].last <= seq:
                segment = self._segments[0]
                if len(self._segments) == 1 and self._current is not None:
                    if self._spilling:      # the spill thread is still appending to it
                        break
                    self._current.close()
                    self._current = None
                self._segments.pop(0)
                self._spill_used -= segment.size
                doomed.append(segment.path)
            self._changed.notify_all()
        for path in doomed:
            path.unlink(missing_ok=True)

    # ------------------------------------------------------------------ state

    @property
    def head(self) -> int:
        with self._lock:
            return self._head

    @property
    def acked(self) -> int:
        with self._lock:
            return self._acked

    def stats(self) -> BufferStats:
        with self._lock:
            s = BufferStats(**asdict(self._stats))
            s.ram_used, s.spill_used, s.pending = self._ram_used, self._spill_used, self._head - self._acked
            return s

    def persist(self, timeout: float | None = None) -> bool:
        """Move everything to storage (the receiver is gone, or the camera is shutting down)."""
        if self.folder is None:
            return not self._ram
        deadline = None if timeout is None else time.monotonic() + timeout
        with self._changed:
            self._persist = True
            self._changed.notify_all()
            while self._ram and not self._stats.spill_error and not self._closed:
                remaining = None if deadline is None else deadline - time.monotonic()
                if remaining is not None and remaining <= 0:
                    break
                if len(next(iter(self._ram.values()))) > self._room():
                    break
                self._changed.wait(0.2 if remaining is None else min(0.2, remaining))
            return not self._ram

    def close(self, discard: bool = True) -> None:
        with self._changed:
            self._closed = True
            self._changed.notify_all()
        if self._thread is not None:
            self._thread.join(timeout=30)
        with self._changed:
            if self._current is not None:
                self._sync(self._current)
                self._current.close()
                self._current = None
            self._ram.clear()
            self._ram_used = 0
        if discard and self.folder is not None:
            shutil.rmtree(self.folder, ignore_errors=True)

    # ------------------------------------------------------------------ storage

    def _room(self) -> int:
        """Bytes that may still go to storage."""
        try:
            free = shutil.disk_usage(self.folder if self.folder.exists() else self.folder.parent).free
        except OSError:
            return 0
        return min(self.limits.spill_bytes - self._spill_used, free - self.limits.reserve_bytes)

    def _next_batch(self) -> list[tuple[int, bytes]] | None:
        """Under the lock: the oldest records to move now; [] to wait, None to finish."""
        if self._closed:
            return None
        if self._stats.spill_error or not self._ram:
            self._spilling = False
            return []
        share = self._ram_used / self.limits.ram_bytes
        if self._persist or share >= self.limits.spill_above:
            self._spilling = True
        elif share <= self.limits.spill_until:
            self._spilling = False
        if not self._spilling:
            return []
        batch, total, room = [], 0, self._room()
        for seq, record in self._ram.items():
            if total + len(record) > (min(room, 4 * MB) if batch else room):
                break
            batch.append((seq, record))
            total += len(record)
        if not batch:
            self._spilling = False      # storage is full
        return batch

    def _spill_loop(self) -> None:
        while True:
            with self._changed:
                batch = self._next_batch()
                while batch is not None and not batch:
                    self._changed.wait(0.5)
                    batch = self._next_batch()
                if batch is None:
                    return
                segment = self._segments[-1] if self._current is not None else None
            try:
                places = self._append(segment, batch)
            except OSError as exc:
                # The records are still in RAM, so nothing is lost yet; carry on without storage.
                log.error("storage failed, buffering in RAM only from now on: %s", exc)
                with self._changed:
                    self._stats.spill_error = str(exc)
                    self._spilling = False
                    self._changed.notify_all()
                continue
            with self._changed:
                for (seq, record), place in zip(batch, places, strict=True):
                    if seq > self._acked:
                        self._index[seq] = place
                    if self._ram.pop(seq, None) is not None:
                        self._ram_used -= len(record)
                self._stats.spilled_total += len(batch)
                self._changed.notify_all()

    def _append(self, segment: _Segment | None, batch: list[tuple[int, bytes]]) -> list[tuple[Path, int, int]]:
        """Write a batch at the end of the current segment (or of a new one) and wait until it is on storage."""
        size = sum(len(r) for _s, r in batch)
        if segment is None or segment.size + size > self.limits.segment_bytes:
            if not (self.folder / MANIFEST).exists():
                atomic_write(self.folder / MANIFEST, seal(self._manifest))
            path = self.folder / f"{batch[0][0]:016d}{SUFFIX}"
            fh = open(path, "wb")       # noqa: SIM115 - stays open for the next batches
            with self._changed:
                if self._current is not None:
                    self._current.close()
                self._current = fh
                segment = _Segment(path, batch[0][0], batch[0][0])
                self._segments.append(segment)
        places, offset = [], segment.size
        good = self._current.tell()
        try:
            for _seq, record in batch:
                self._current.write(record)
                places.append((segment.path, offset, len(record)))
                offset += len(record)
            self._current.flush()
            self._sync(self._current)
        except OSError:
            try:
                self._current.truncate(good)
            except OSError:
                pass
            raise
        with self._changed:
            self._spill_used += offset - segment.size
            segment.size = offset
            segment.last = batch[-1][0]
        return places

    @staticmethod
    def _sync(fh) -> None:
        """Data on storage, and out of the page cache: cached copies would eat the RAM this is meant to free."""
        fh.flush()
        fd = fh.fileno()
        getattr(os, "fdatasync", os.fsync)(fd)
        if hasattr(os, "posix_fadvise"):
            os.posix_fadvise(fd, 0, 0, os.POSIX_FADV_DONTNEED)


class LatestStore:
    """For a live view: holds only the newest record, so the picture is never behind. Skipped frames are not lost
    data, nobody asked to keep them."""

    folder = None

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._record: bytes | None = None
        self._head = 0
        self._given = 0
        self._closed = False

    def put(self, seq: int, record: bytes, force: bool = False) -> bool:
        with self._changed:
            self._record, self._head = record, seq
            self._changed.notify_all()
            return True

    def get(self, seq: int, timeout: float | None = None) -> bytes | None:
        with self._changed:
            self._changed.wait_for(lambda: self._closed or self._head >= seq, timeout)
            if self._head < seq:
                return None
            self._given = self._head
            return self._record

    def next_after(self, seq: int) -> int:
        with self._changed:
            return self._given + 1

    def ack(self, seq: int) -> None:
        pass

    @property
    def head(self) -> int:
        return self._head

    @property
    def acked(self) -> int:
        return self._given

    def stats(self) -> BufferStats:
        return BufferStats()

    def persist(self, timeout: float | None = None) -> bool:
        return True

    def close(self, discard: bool = True) -> None:
        with self._changed:
            self._closed = True
            self._changed.notify_all()


# ---------------------------------------------------------------------------- after a crash

VERIFY_TAIL = 64 * MB


def read_segment(path: Path, verify_tail: int = VERIFY_TAIL) -> Iterator[tuple[int, int, int]]:
    """(sequence number, offset, size) for each record from the start; stops at the first damaged one.

    Only the end of a segment can be damaged by a crash, so only the last `verify_tail` bytes are read in full and
    checked; before that, headers are enough. (Every record is checked again by whoever receives it.) This keeps
    start-up fast with gigabytes of retained frames."""
    total = path.stat().st_size
    with open(path, "rb") as fh:
        offset = 0
        while offset < total:
            fh.seek(offset)
            head = fh.read(protocol.HEADER_SIZE)
            try:
                if len(head) < protocol.HEADER_SIZE:
                    raise protocol.ProtocolError("truncated record")
                kind, meta_len, payload_len, _crc = protocol.parse_header(head)
                size = protocol.HEADER_SIZE + meta_len + payload_len
                if offset + size > total:
                    raise protocol.ProtocolError("truncated record")
                meta = fh.read(meta_len)
                if offset + size > total - verify_tail:
                    protocol.decode(head + meta + fh.read(payload_len))
                seq = _seq(kind, meta)
            except (protocol.ProtocolError, KeyError, ValueError):
                log.warning("%s: damaged record at byte %d ignored", path.name, offset)
                return
            yield seq, offset, size
            offset += size


def _seq(kind: protocol.Kind, meta: bytes) -> int:
    if kind is protocol.Kind.FRAME:
        return protocol.unpack_frame_meta(meta).seq
    return int(json.loads(meta)["seq"])


@dataclass
class Retained:
    """A stream left on storage because its receiver never confirmed all of it."""

    folder: Path
    manifest: dict
    index: dict[int, tuple[Path, int, int]]

    @property
    def stream_id(self) -> str:
        return self.folder.name

    @property
    def first(self) -> int:
        return min(self.index)

    @property
    def last(self) -> int:
        return max(self.index)

    @property
    def size(self) -> int:
        return sum(p[2] for p in self.index.values())

    def get(self, seq: int) -> bytes | None:
        place = self.index.get(seq)
        if place is None:
            return None
        path, offset, size = place
        with open(path, "rb") as fh:
            fh.seek(offset)
            return fh.read(size)

    def discard(self) -> None:
        shutil.rmtree(self.folder, ignore_errors=True)


def recover(spill_dir: Path | str) -> list[Retained]:
    """Every stream with intact records under `spill_dir`; stream folders with nothing usable are removed. Anything
    else there, such as the file system's own lost+found, is not ours to touch."""
    out: list[Retained] = []
    root = Path(spill_dir)
    if not root.is_dir():
        return out
    for folder in sorted(p for p in root.iterdir() if p.is_dir() and STREAM_FOLDER.fullmatch(p.name)):
        index: dict[int, tuple[Path, int, int]] = {}
        for path in sorted(folder.glob(f"*{SUFFIX}")):
            for seq, offset, size in read_segment(path):
                index[seq] = (path, offset, size)
        if not index:
            shutil.rmtree(folder, ignore_errors=True)
            continue
        try:
            manifest = unseal((folder / MANIFEST).read_bytes()) or {}
        except OSError:
            manifest = {}
        out.append(Retained(folder, manifest, index))
    return out
