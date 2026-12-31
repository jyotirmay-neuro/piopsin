import numpy as np
import pytest

from piopsin import lossless, protocol
from piopsin.protocol import Codec, FrameMeta, Kind, PixelFormat, ProtocolError


def test_frame_round_trip():
    meta = FrameMeta(seq=7, frame_id=2**40, timestamp_ns=123, width=4, height=2, codec=Codec.LOSSLESS,
                     pixel_format=PixelFormat.Mono10, exposure_us=1.5, gain_db=None, line_status=0, trigger_count=None)
    record = protocol.decode(protocol.encode_frame(meta, b"abcd"))
    assert record.kind is Kind.FRAME
    assert record.frame() == meta
    assert bytes(record.payload) == b"abcd"


def test_every_single_byte_error_is_detected():
    data = protocol.encode_frame(FrameMeta(1, 1, 1, 4, 2), b"12345678")
    for i in range(len(data)):
        bad = bytearray(data)
        bad[i] ^= 0x10
        with pytest.raises(ProtocolError):
            protocol.decode(bad)


def test_truncated_and_oversized_records():
    data = protocol.encode_json(Kind.REQUEST, {"op": "x"})
    with pytest.raises(ProtocolError):
        protocol.decode(data[:-1])
    with pytest.raises(ProtocolError):
        protocol.decode(data + b"\0")
    with pytest.raises(ProtocolError, match="size"):
        protocol.parse_header(protocol._HEADER.pack(b"PiOp", 1, 1, 0, 0xFFFFFFFF, 0) + b"\0\0\0\0")


@pytest.mark.parametrize("fmt", list(PixelFormat))
@pytest.mark.parametrize("content", ["noise", "smooth", "extremes"])
def test_lossless_is_lossless(fmt, content):
    w, h = 62, 40
    channels = protocol.CHANNELS.get(fmt, 1)
    bits = protocol.significant_bits(fmt)
    dtype = np.dtype("<u2") if bits > 8 else np.uint8
    peak = (1 << bits) - 1
    rng = np.random.default_rng(0)
    data = {"noise": lambda: rng.integers(0, peak + 1, (h, w * channels)),
            "smooth": lambda: np.add.outer(np.arange(h), np.arange(w * channels)) % (peak + 1),
            "extremes": lambda: rng.integers(0, 2, (h, w * channels)) * peak}[content]().astype(dtype)
    packed = lossless.compress(data.tobytes(), w, h, fmt)
    assert np.array_equal(lossless.decompress(packed, w, h, fmt), data)


def test_lossless_rejects_damage():
    packed = lossless.compress(bytes(100), 10, 10, PixelFormat.Mono8)
    with pytest.raises(ProtocolError):
        lossless.decompress(packed, 10, 11, PixelFormat.Mono8)
    with pytest.raises(ProtocolError):
        lossless.decompress(b"\xff" * 20, 10, 10, PixelFormat.Mono8)


def test_access_key_proof():
    assert protocol.verify("secret", "abc", protocol.sign("secret", "abc"))
    assert not protocol.verify("secret", "abc", protocol.sign("other", "abc"))
    assert not protocol.verify("secret", "abc", None)
