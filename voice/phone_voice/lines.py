"""Where a call's sound comes from and goes to. Reading a frame also sets the pace of the whole call."""

import asyncio
import time
import wave
from pathlib import Path

from .audio import FRAME, FRAME_SAMPLES, RATE


class LineError(Exception):
    pass


class Microphone:
    """The computer's own microphone and speakers."""

    PLAY_LIMIT = FRAME * 15

    async def __aenter__(self):
        import sounddevice
        self.loop, self.heard, self.to_play = asyncio.get_running_loop(), asyncio.Queue(), bytearray()
        try:
            self.stream = sounddevice.RawStream(samplerate=RATE, blocksize=FRAME_SAMPLES, channels=1, dtype="int16",
                                                callback=self._exchange)
            self.stream.start()
        except sounddevice.PortAudioError as exc:
            raise LineError(f"microphone or speakers: {exc}") from exc
        return self

    def _exchange(self, indata, outdata, _frames, _time, _status) -> None:
        self.loop.call_soon_threadsafe(self.heard.put_nowait, bytes(indata))
        sound = bytes(self.to_play[:FRAME])
        del self.to_play[:FRAME]
        outdata[:] = sound.ljust(FRAME, b"\0")

    async def read(self) -> bytes | None:
        return await self.heard.get()

    async def play(self, frame: bytes) -> None:
        if len(self.to_play) < self.PLAY_LIMIT:
            self.to_play += frame

    async def __aexit__(self, *_):
        self.stream.close()


def read_wav(path: Path) -> bytes:
    try:
        with wave.open(str(path)) as wav:
            if (wav.getframerate(), wav.getnchannels(), wav.getsampwidth()) != (RATE, 1, 2):
                raise LineError(f"{path} must be 8 kHz, mono, 16-bit")
            return wav.readframes(wav.getnframes())
    except (wave.Error, EOFError):
        raise LineError(f"{path} is not a WAV file") from None


class WavFile:
    """A recorded caller at real-time pace, with silence around it. For checks without a person."""

    def __init__(self, path: Path, before: float = 6, after: float = 12):
        padded = bytes(int(before * RATE) * 2) + read_wav(path) + bytes(int(after * RATE) * 2)
        self.frames = [padded[i:i + FRAME].ljust(FRAME, b"\0") for i in range(0, len(padded), FRAME)]

    async def __aenter__(self):
        self.position, self.start = 0, None
        return self

    async def read(self) -> bytes | None:
        if self.position == len(self.frames):
            return None
        self.start = self.start or time.monotonic()
        await asyncio.sleep(max(0.0, self.start + self.position * FRAME_SAMPLES / RATE - time.monotonic()))
        self.position += 1
        return self.frames[self.position - 1]

    async def play(self, frame: bytes) -> None:
        pass

    async def __aexit__(self, *_):
        pass


