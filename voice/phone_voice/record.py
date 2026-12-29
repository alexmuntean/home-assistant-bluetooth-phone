"""One private folder per call: recording.wav (left caller, right assistant; not with record_sound = false), transcript.txt, summary.md, call.json."""

import json
import os
import shutil
import time
import wave
from pathlib import Path

from . import audio

PAUSE_MS = 1000


class Recorder:
    def __init__(self, root: Path, source: str, sound: bool = True):
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        started = time.localtime()
        name = f"{time.strftime('%Y-%m-%d %H-%M-%S', started)} {source}"
        self.folder = next(folder for n in range(1, 1000)
                           if not (folder := root / (name if n == 1 else f"{name} {n}")).exists())
        self.folder.mkdir(mode=0o700)
        self.started, self.pending, self.frames = started, bytearray(), 0
        self.wav = wave.open(self._open("recording.wav"), "wb") if sound else None
        if self.wav:
            self.wav.setparams((2, 2, audio.RATE, 0, "NONE", ""))

    def _open(self, name: str):
        return os.fdopen(os.open(self.folder / name, os.O_CREAT | os.O_EXCL | os.O_RDWR, 0o600), "wb")

    def write(self, name: str, text: str) -> None:
        with self._open(name) as file:
            file.write(text.rstrip().encode() + b"\n")

    def add(self, caller: bytes, assistant: bytes) -> None:
        self.frames += 1
        if not self.wav:
            return
        self.pending += audio.stereo(caller, assistant)
        if self.frames % 50 == 0:
            self.flush()

    def flush(self) -> None:
        """Also updates the WAV header, so a crash loses at most one second."""
        self.wav.writeframes(bytes(self.pending))
        self.wav._file.flush()
        self.pending.clear()

    @property
    def seconds(self) -> float:
        return self.frames * audio.FRAME_SAMPLES / audio.RATE

    def discard(self) -> None:
        """For a call in which nobody could speak."""
        shutil.rmtree(self.folder)

    def close(self) -> None:
        if not self.wav:
            return
        self.flush()
        file = self.wav._file
        self.wav.close()
        file.close()

    def details(self, **values) -> None:
        self.write("call.json", json.dumps({"started": time.strftime("%Y-%m-%dT%H:%M:%S%z", self.started),
                                            "seconds": round(self.seconds, 1), **values}, ensure_ascii=False, indent=2))


def transcript(fragments: list[dict]) -> str:
    """Both sides can talk at once, so a speaker's words stay in one turn until that speaker pauses."""
    turns: list[dict] = []
    latest: dict[str, dict] = {}
    for part in sorted(fragments, key=lambda f: f["start_ms"]):
        turn = latest.get(part["role"])
        if turn and (turn is turns[-1] or part["start_ms"] - turn["end_ms"] <= PAUSE_MS):
            turn["text"] += part["text"]
            turn["end_ms"] = max(turn["end_ms"], part["end_ms"])
        elif part["text"].strip():
            latest[part["role"]] = dict(part)
            turns.append(latest[part["role"]])
    return "\n".join(f"[{int(t['start_ms'] // 60000):02}:{int(t['start_ms'] // 1000 % 60):02}] "
                     f"{t['role']}: {' '.join(t['text'].split())}" for t in turns)
