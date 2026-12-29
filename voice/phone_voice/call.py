import asyncio
from pathlib import Path

import aiohttp

from . import questions
from .lines import read_wav
from .live import Live, LiveError, summarize
from .record import Recorder, transcript


def announcement(config: dict, language: str = "") -> bytes:
    """With {language} in its path there is one file per language, and a language without a file has no announcement."""
    path = config["persona"]["announcement"]
    if "{language}" in path:
        file = Path(path.replace("{language}", language)).expanduser()
        return read_wav(file) if language and file.exists() else b""
    return read_wav(Path(path).expanduser()) if path else b""


async def run_call(line, source: str, config: dict, key: str, stop: asyncio.Event, log, about: dict | None = None,
                   ended=None, task: str = "", reference: str = "", language: str = "", **urls) -> Path:
    """Connects a line to GPT-Live until either side ends, then stores what was said. Returns the call's folder.

    `about` goes into call.json; `ended` is awaited as soon as the conversation is over, before the summary.
    `task` tells the assistant why it calls; with a `reference`, it can put questions to people through the user's program.
    """
    recorded = announcement(config, language)
    async with aiohttp.ClientSession() as http:
        responses = {"url": urls["summary"]} if "summary" in urls else {}

        async def ask(fragments: list[dict], asked: list[str]):
            question = await questions.compose(http, key, config["questions"]["model"], transcript(fragments), asked, **responses)
            return question, lambda: questions.run(config["questions"]["command"], config["questions"]["wait_seconds"],
                                                   {"question": question, "reference": reference}, log)

        live = Live(http, key, config, log, task=task, language=language, ask=ask if reference and config["questions"]["command"] else None,
                    announcement=recorded,
                    **({"url": urls["live"]} if "live" in urls else {}))
        log("started")
        async with live:
            recorder = Recorder(Path(config["records"]).expanduser(), source, config["record_sound"])
            try:
                async with line:
                    ended_by = await converse(line, live, recorder, stop, config["max_minutes"] * 60)
            finally:
                recorder.close()
                if ended:
                    await ended()
            if live.error:
                recorder.discard()
                raise live.error
        text, problems = transcript(live.fragments), []
        recorder.write("transcript.txt", text or "(nothing was said)")
        if text and config["summary"]["model"]:
            try:
                recorder.write("summary.md", await summarize(
                    http, key, config, text, **responses))
            except LiveError as exc:
                problems.append(str(exc))
                log(str(exc))
        recorder.details(source=source, **(about or {}), ended_by=ended_by, model=config["voice"]["model"], voice=config["voice"]["voice"],
                         billed_seconds=live.usage_seconds, longest_queue_seconds=round(live.longest_queue, 2),
                         interruptions=live.interruptions, questions=live.questions, events=live.events, problems=problems)
        return recorder.folder


async def converse(line, live: Live, recorder: Recorder, stop: asyncio.Event, limit: float) -> str:
    stopping = [asyncio.create_task(stop.wait()), asyncio.create_task(live.ended.wait())]
    try:
        while recorder.seconds < limit:
            reading = asyncio.create_task(line.read())
            await asyncio.wait([reading, *stopping], return_when=asyncio.FIRST_COMPLETED)
            if not reading.done():
                reading.cancel()
                return "stopped" if stop.is_set() else live.reason
            caller = reading.result()
            if caller is None:
                return "line"
            if live.ended.is_set():
                return live.reason
            assistant = await live.exchange(caller)
            await line.play(assistant)
            recorder.add(caller, assistant)
            if reason := await live.over():
                return reason
            if stop.is_set():
                return "stopped"
        return "time_limit"
    finally:
        for task in stopping:
            task.cancel()
