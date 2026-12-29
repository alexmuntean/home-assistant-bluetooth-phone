"""Call audio is 8 kHz s16le mono in 20 ms frames, as on the Bluetooth link. GPT-Live gets it as G.711 mu-law."""

import array
import math
import sys

RATE = 8000
FRAME_SAMPLES = 160
FRAME = FRAME_SAMPLES * 2
SILENCE = bytes(FRAME)
AUDIBLE = 200


def _expand(code: int) -> int:
    code = ~code & 0xFF
    sample = ((((code & 15) << 3) + 132) << (code >> 4 & 7)) - 132
    return -sample if code & 128 else sample


def _compress(sample: int) -> int:
    sign, size = (128 if sample < 0 else 0), min(32635, abs(sample)) + 132
    exponent = size.bit_length() - 8
    return ~(sign | exponent << 4 | size >> (exponent + 3) & 15) & 0xFF


_DECODE = [_expand(code) for code in range(256)]
_ENCODE = bytes(_compress(i - 65536 if i > 32767 else i) for i in range(65536))


def samples(pcm: bytes) -> array.array:
    values = array.array("h", pcm)
    if sys.byteorder == "big":
        values.byteswap()
    return values


def to_bytes(values: array.array) -> bytes:
    if sys.byteorder == "big":
        values = values[:]
        values.byteswap()
    return values.tobytes()


def decode(mulaw: bytes) -> bytes:
    return to_bytes(array.array("h", (_DECODE[code] for code in mulaw)))


def encode(pcm: bytes) -> bytes:
    return bytes(_ENCODE[value & 0xFFFF] for value in samples(pcm))


def audible(pcm: bytes) -> bool:
    return any(abs(value) > AUDIBLE for value in samples(pcm))


def level(pcm: bytes) -> float:
    values = samples(pcm)
    return math.sqrt(sum(value * value for value in values) / max(1, len(values)))


def stereo(left: bytes, right: bytes) -> bytes:
    mixed = array.array("h", bytes(len(left) * 2))
    mixed[0::2], mixed[1::2] = samples(left), samples(right)
    return to_bytes(mixed)
