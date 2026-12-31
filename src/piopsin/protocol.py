"""The wire format shared by the camera and its client.

Everything travels as *records* over TCP:

    header   magic, version, kind, meta length, payload length, CRC-32
    meta     JSON for control messages, a fixed struct for frames
    payload  pixels (empty for everything but frames)

A frame record is built once, when the frame is captured. The same bytes are kept in RAM, spilled to storage and
sent over the network, so its CRC covers the frame from the sensor callback to the receiving computer.

A client uses two connections to the same port. The control connection carries JSON requests and replies. The data
connection carries frames one way and acknowledgements the other, so a backlog of frames never delays a command.
"""

from __future__ import annotations

import enum
import hashlib
import hmac
import json
import math
import socket
import struct
import zlib
from dataclasses import dataclass
from typing import Any

MAGIC = b"PiOp"
VERSION = 1
DEFAULT_PORT = 17960
DISCOVERY_PORT = 17961
DISCOVERY_QUERY = b"PiOpsin discover 1"

MAX_META = 1 << 20
MAX_PAYLOAD = 256 << 20

_HEADER = struct.Struct("<4sBBHII")
_CRC = struct.Struct("<I")
HEADER_SIZE = _HEADER.size + _CRC.size


class ProtocolError(Exception):
    """The peer sent something that is not a valid record. The connection cannot be trusted any more."""


class ConnectionClosed(Exception):
    """The peer closed the connection."""


class Kind(enum.IntEnum):
    REQUEST = 1
    REPLY = 2
    FRAME = 10
    END = 11            # the stream is complete; carries a sequence number like a frame
    KEEPALIVE = 12
    ACK = 13
    ATTACH = 14
    ATTACHED = 15


class Codec(enum.IntEnum):
    RAW = 0             # rows without padding, little-endian; packed formats as named by PixelFormat
    LOSSLESS = 1
    MJPEG = 2
    H264 = 3


class PixelFormat(enum.IntEnum):
    Mono8 = 0
    Mono10 = 1          # 16-bit container
    Mono12 = 2          # 16-bit container
    BGR8 = 3
    BayerRG8 = 4
    BayerGR8 = 5
    BayerGB8 = 6
    BayerBG8 = 7


BITS = {PixelFormat.Mono10: 10, PixelFormat.Mono12: 12}
CHANNELS = {PixelFormat.BGR8: 3}


def significant_bits(fmt: PixelFormat) -> int:
    return BITS.get(fmt, 8)


def bytes_per_pixel(fmt: PixelFormat) -> int:
    return CHANNELS.get(fmt, 1) * (2 if significant_bits(fmt) > 8 else 1)


class FrameFlag(enum.IntFlag):
    NONE = 0
    KEYFRAME = 1        # decodable without earlier frames


@dataclass
class FrameMeta:
    seq: int                            # position in the stream: contiguous, one per delivered record
    frame_id: int                       # the camera's own count: jumps when frames were dropped on the camera
    timestamp_ns: int                   # start of the frame as the sensor interface reports it, the camera's clock
    width: int
    height: int
    codec: Codec = Codec.RAW
    pixel_format: PixelFormat = PixelFormat.Mono8
    offset_x: int = 0
    offset_y: int = 0
    exposure_us: float | None = None
    gain_db: float | None = None
    line_status: int | None = None      # one bit per configured line, at the start of exposure
    trigger_count: int | None = None    # trigger pulses seen since the stream started
    flags: FrameFlag = FrameFlag.KEYFRAME


_FRAME = struct.Struct("<QQQddqqIIIIIBBH")


def _opt_float(value: float | None) -> float:
    return math.nan if value is None else float(value)


def _opt_int(value: int | None) -> int:
    return -1 if value is None else int(value)


def pack_frame_meta(m: FrameMeta) -> bytes:
    return _FRAME.pack(m.seq, m.frame_id, m.timestamp_ns, _opt_float(m.exposure_us), _opt_float(m.gain_db),
                       _opt_int(m.line_status), _opt_int(m.trigger_count), m.width, m.height, m.offset_x, m.offset_y,
                       int(m.flags), int(m.codec), int(m.pixel_format), 0)


def unpack_frame_meta(data: bytes | memoryview) -> FrameMeta:
    if len(data) != _FRAME.size:
        raise ProtocolError(f"frame metadata is {len(data)} bytes, expected {_FRAME.size}")
    seq, fid, ts, exp, gain, line, trig, w, h, ox, oy, flags, codec, fmt, _ = _FRAME.unpack(data)
    try:
        return FrameMeta(seq=seq, frame_id=fid, timestamp_ns=ts, width=w, height=h, codec=Codec(codec),
                         pixel_format=PixelFormat(fmt), offset_x=ox, offset_y=oy,
                         exposure_us=None if math.isnan(exp) else exp, gain_db=None if math.isnan(gain) else gain,
                         line_status=None if line < 0 else line, trigger_count=None if trig < 0 else trig,
                         flags=FrameFlag(flags))
    except ValueError as exc:
        raise ProtocolError(str(exc)) from None


# ---------------------------------------------------------------------------- records

@dataclass
class Record:
    kind: Kind
    meta: memoryview
    payload: memoryview

    def json(self) -> dict[str, Any]:
        try:
            value = json.loads(bytes(self.meta))
        except ValueError as exc:
            raise ProtocolError(f"invalid JSON in a {self.kind.name} record: {exc}") from None
        if not isinstance(value, dict):
            raise ProtocolError(f"a {self.kind.name} record must hold an object")
        return value

    def frame(self) -> FrameMeta:
        return unpack_frame_meta(self.meta)


def encode(kind: Kind, meta: bytes = b"", payload: bytes | memoryview = b"") -> bytes:
    """One complete record as bytes."""
    payload = memoryview(payload).cast("B")
    if len(meta) > MAX_META or len(payload) > MAX_PAYLOAD:
        raise ProtocolError("record too large")
    head = _HEADER.pack(MAGIC, VERSION, int(kind), 0, len(meta), len(payload))
    crc = zlib.crc32(payload, zlib.crc32(meta, zlib.crc32(head)))
    return b"".join((head, _CRC.pack(crc), meta, payload))


def encode_json(kind: Kind, value: dict[str, Any]) -> bytes:
    return encode(kind, json.dumps(value, separators=(",", ":")).encode())


def encode_frame(meta: FrameMeta, payload: bytes | memoryview) -> bytes:
    return encode(Kind.FRAME, pack_frame_meta(meta), payload)


def parse_header(head: bytes | memoryview) -> tuple[Kind, int, int, int]:
    """(kind, meta length, payload length, crc) from the first HEADER_SIZE bytes of a record."""
    magic, version, kind, _, meta_len, payload_len = _HEADER.unpack_from(head)
    if magic != MAGIC:
        raise ProtocolError("not a PiOpsin record")
    if version != VERSION:
        raise ProtocolError(f"protocol version {version} is not supported (this side speaks {VERSION})")
    if meta_len > MAX_META or payload_len > MAX_PAYLOAD:
        raise ProtocolError(f"implausible record size ({meta_len} + {payload_len} bytes)")
    try:
        kind = Kind(kind)
    except ValueError:
        raise ProtocolError(f"unknown record kind {kind}") from None
    return kind, meta_len, payload_len, _CRC.unpack_from(head, _HEADER.size)[0]


def decode(data: bytes | bytearray | memoryview) -> Record:
    """Parse and verify one complete record."""
    view = memoryview(data).cast("B")
    if len(view) < HEADER_SIZE:
        raise ProtocolError("truncated record")
    kind, meta_len, payload_len, crc = parse_header(view)
    if len(view) != HEADER_SIZE + meta_len + payload_len:
        raise ProtocolError(f"record is {len(view)} bytes, expected {HEADER_SIZE + meta_len + payload_len}")
    if zlib.crc32(view[HEADER_SIZE:], zlib.crc32(view[:_HEADER.size])) != crc:
        raise ProtocolError("checksum mismatch")
    meta = view[HEADER_SIZE:HEADER_SIZE + meta_len]
    return Record(kind, meta, view[HEADER_SIZE + meta_len:])


# ---------------------------------------------------------------------------- sockets

def _recv_exactly(sock: socket.socket, view: memoryview) -> None:
    while view:
        n = sock.recv_into(view)
        if n == 0:
            raise ConnectionClosed("the connection was closed")
        view = view[n:]


def recv(sock: socket.socket) -> Record:
    """Read and verify one record. The socket's timeout applies to each read, not to the whole record, so a slow
    link is fine and a dead one is noticed."""
    head = bytearray(HEADER_SIZE)
    _recv_exactly(sock, memoryview(head))
    _kind, meta_len, payload_len, _crc = parse_header(head)
    buf = bytearray(HEADER_SIZE + meta_len + payload_len)
    buf[:HEADER_SIZE] = head
    _recv_exactly(sock, memoryview(buf)[HEADER_SIZE:])
    return decode(buf)


def tune(sock: socket.socket) -> None:
    """Options every connection needs."""
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)


# ---------------------------------------------------------------------------- access key

def sign(key: str, challenge: str) -> str:
    """Proof of knowing the access key without sending it."""
    return hmac.new(key.encode(), challenge.encode(), hashlib.sha256).hexdigest()


def verify(key: str, challenge: str, proof: Any) -> bool:
    return isinstance(proof, str) and hmac.compare_digest(sign(key, challenge), proof)
