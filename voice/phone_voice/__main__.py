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
from .server import identity, serve


def log(text: str) -> None:
    print(f"{time.strftime('%H:%M:%S')}  {text}", flush=True)


async def main() -> int:
    parser = argparse.ArgumentParser(prog="phone_voice", description="The phone assistant's voice.")
    parser.add_argument("--config", type=Path, default=settings.DEFAULT_PATH)
    source = parser.add_subparsers(dest="source", required=True)
    source.add_parser("mic", help="use this computer's microphone; Ctrl+C ends the call")
    source.add_parser("file", help="play a recorded caller").add_argument("wav", type=Path)
    source.add_parser("serve", help="wait for calls from the Bluetooth Phone app")
    source.add_parser("code", help="print the link code to paste in the app's configuration; keep it secret")
    arguments = parser.parse_args()
    stop = asyncio.Event()
    for name in (signal.SIGINT, signal.SIGTERM):
        asyncio.get_running_loop().add_signal_handler(name, stop.set)
    try:
        config = settings.load(arguments.config)
        if arguments.source == "code":
            print(identity(Path(config["server"]["folder"]).expanduser())[2])
            return 0
        key = settings.key(config)
        if arguments.source == "serve":
            await serve(arguments.config, stop, log)
            return 0
        line = Microphone() if arguments.source == "mic" else WavFile(arguments.wav)
        folder = await run_call(line, arguments.source, config, key, stop, log)
    except (settings.ConfigError, LineError, LiveError, OSError) as exc:
        log(f"error: {exc}")
        return 1
    log(f"saved in {folder}")
    return 0


sys.exit(asyncio.run(main()))
