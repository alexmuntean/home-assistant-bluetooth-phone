import argparse
import asyncio
import signal
import sys
import time
from pathlib import Path

from . import config as settings
from .call import run_call
from .lines import LineError, Microphone, WavFile
from .live import LiveError


def log(text: str) -> None:
    print(f"{time.strftime('%H:%M:%S')}  {text}", flush=True)


async def main() -> int:
    parser = argparse.ArgumentParser(prog="phone_voice", description="Talk to the phone assistant without a phone.")
    parser.add_argument("--config", type=Path, default=settings.DEFAULT_PATH)
    source = parser.add_subparsers(dest="source", required=True)
    source.add_parser("mic", help="use this computer's microphone; Ctrl+C ends the call")
    source.add_parser("file", help="play a recorded caller").add_argument("wav", type=Path)
    arguments = parser.parse_args()
    stop = asyncio.Event()
    for name in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(name, stop.set)
    try:
        config = settings.load(arguments.config)
        key = settings.key(config)
        line = Microphone() if arguments.source == "mic" else WavFile(arguments.wav)
        folder = await run_call(line, arguments.source, config, key, stop, log)
    except (settings.ConfigError, LineError, LiveError) as exc:
        log(f"error: {exc}")
        return 1
    log(f"saved in {folder}")
    return 0


sys.exit(asyncio.run(main()))
