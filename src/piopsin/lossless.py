"""The lossless stream format: difference to the left neighbour, then Huffman coding.

Camera noise has no repeating patterns, so dictionary compressors waste their time on it; what helps is that
neighbouring pixels are similar. zlib's Huffman-only mode uses exactly that, is in every Python, and releases the
interpreter lock, so several frames can be compressed at once on a multi-core board.

16-bit pixels are split into a low-byte and a high-byte plane. Colour and Bayer images take the difference to the
nearest pixel of the same colour.
"""

from __future__ import annotations

import zlib

import numpy as np

from piopsin.protocol import CHANNELS, PixelFormat, ProtocolError, bytes_per_pixel, significant_bits

_BAYER = (PixelFormat.BayerRG8, PixelFormat.BayerGR8, PixelFormat.BayerGB8, PixelFormat.BayerBG8)


def _layout(fmt: PixelFormat) -> tuple[np.dtype, int]:
    """(sample type, distance in samples to the left neighbour of the same colour)"""
    dtype = np.dtype("<u2") if significant_bits(fmt) > 8 else np.dtype("u1")
    return dtype, 2 if fmt in _BAYER else CHANNELS.get(fmt, 1)


def compress(data: bytes | memoryview | np.ndarray, width: int, height: int, fmt: PixelFormat) -> bytes:
    dtype, step = _layout(fmt)
    rows = np.frombuffer(data, dtype=dtype).reshape(height, -1)
    diff = rows.copy()
    diff[:, step:] -= rows[:, :-step]
    if dtype.itemsize == 2:
        # zigzag: small negative differences must not set all the high bits
        signed = diff.view("<i2")
        diff = ((signed << 1) ^ (signed >> 15)).view("<u2")
        diff = np.concatenate(((diff & 0xFF).astype(np.uint8).ravel(), (diff >> 8).astype(np.uint8).ravel()))
    packer = zlib.compressobj(1, zlib.DEFLATED, -15, 9, zlib.Z_HUFFMAN_ONLY)
    return packer.compress(diff) + packer.flush()


def decompress(data: bytes | memoryview, width: int, height: int, fmt: PixelFormat) -> np.ndarray:
    """The original samples as (height, samples per row)."""
    dtype, step = _layout(fmt)
    size = width * height * bytes_per_pixel(fmt)
    try:
        unpacker = zlib.decompressobj(-15)
        raw = unpacker.decompress(data, size + 1)
    except zlib.error as exc:
        raise ProtocolError(f"lossless frame is damaged: {exc}") from None
    if len(raw) != size:
        raise ProtocolError(f"lossless frame holds {len(raw)} bytes, expected {size}")
    if dtype.itemsize == 2:
        planes = np.frombuffer(raw, np.uint8).reshape(2, -1).astype("<u2")
        zig = planes[0] | (planes[1] << 8)
        diff = ((zig >> 1) ^ (0 - (zig & 1)).astype("<u2")).reshape(height, -1)
    else:
        diff = np.frombuffer(raw, np.uint8).reshape(height, -1)
    out = np.empty_like(diff)
    for c in range(step):
        np.cumsum(diff[:, c::step], axis=1, dtype=dtype, out=out[:, c::step])
    return out
