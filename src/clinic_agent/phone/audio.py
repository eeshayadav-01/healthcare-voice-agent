"""Phone audio (8 kHz mu-law, G.711) -> what the listener expects (16 kHz 16-bit mono).

Only the caller's side is converted. Deepgram speaks mu-law itself, so the agent's
voice goes to the phone as it comes.
"""

from __future__ import annotations

import math
import sys
from array import array

RATE = 8000  # samples, and so bytes, per second


def _decode(byte: int) -> int:
    byte = ~byte & 0xFF
    size = (((byte & 0x0F) << 3) + 0x84 << (byte >> 4 & 0x07)) - 0x84
    return -size if byte & 0x80 else size


_SAMPLES = [_decode(b) for b in range(256)]


def loudness(mulaw: bytes) -> float:
    """Root mean square, on the 16-bit scale."""
    return math.sqrt(sum(_SAMPLES[b] ** 2 for b in mulaw) / len(mulaw)) if mulaw else 0.0


class Upsampler:
    """Doubles the sample rate, placing the average of its neighbors between two samples."""

    def __init__(self) -> None:
        self._last = 0

    def convert(self, mulaw: bytes) -> bytes:
        out = array("h")
        last = self._last
        for byte in mulaw:
            sample = _SAMPLES[byte]
            out.append((last + sample) // 2)
            out.append(sample)
            last = sample
        self._last = last
        if sys.byteorder == "big":
            out.byteswap()
        return out.tobytes()
