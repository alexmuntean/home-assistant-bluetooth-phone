"""One GPT-Live session over WebSocket."""

import asyncio
import base64
import collections
import json
import re
import time

import aiohttp

from . import audio

URL = "wss://api.openai.com/v1/live/sessions"
START_SECONDS = 10
CLOSE_SECONDS = 5
GREETING_SECONDS = 5
# With wait_for_answer: how long somebody may stay silent after the announcement before the assistant goes on.
REPLY_SECONDS = 4
# Time to bring the phone to the ear before a recorded announcement starts.
PICK_UP_SILENCE = bytes(audio.RATE)
# The greeting is asked for this long before the end of the announcement and waits behind it. Until then the session
# gets no sound: during silence she starts talking by herself, and then introduces herself twice.
GREETING_LEAD = audio.RATE * 2 * 2
# The request for help can come before the last words of the caller's text.
SETTLE_SECONDS = 0.7
GOODBYE_SECONDS = 3
# Longer when the caller spoke after the goodbye, so that she can still answer.
LAST_WORD_SECONDS = 6
# The model streams silence too. Behind this much queued speech it would only add delay.
BACKLOG = audio.RATE * 2
QUEUE_LIMIT = audio.RATE * 2 * 60
# GPT-Live decides itself when to stop talking and often does not. Somebody who speaks into her words for interrupt_ms, louder than
# LOUD, is interrupting: a short "yes" or a click is not. She falls silent on the line at once and is told to stop.
LOUD, WINDOW = 300, 25
# Her old sentence is over when the model sends this much silence; if it never does, she is heard again after MUTE_SECONDS.
HUSH = audio.RATE * 2 * 2 // 5
MUTE_SECONDS = 4
TURNS = ("Take turns as people do on the phone. Say at most two short sentences and ask one question, then stop and listen; only the summary at the end may be longer. "
         "When the other person interrupts you, stop at once, even in the middle of a sentence, and listen until they finish. Then answer what they said last, "
         "and do not go back to your old sentence unless they ask. A cough, noise, or a short yes while you speak is not an interruption.")


class LiveError(Exception):
    pass


def session_config(config: dict, task: str = "", can_ask: bool = False, language: str = "") -> dict:
    voice, goodbye = config["voice"], config["ending"]["goodbye"]
    instructions = f"{config['persona']['instructions'].strip()}\n{TURNS}"
    if goodbye:
        words = f'"{goodbye[0]}"'
        if len(goodbye) > 1:
            words = (f"the goodbye of this list that belongs to the language you are speaking: {', '.join(json.dumps(w, ensure_ascii=False) for w in goodbye)}. "
                     f"If that language is not there, add {words}")
        instructions += (f"\nWhen the conversation is over, or the caller says goodbye or asks you to hang up, end your last sentence with "
                         f"{words}. The call then ends by itself. Never use those words before the end.")
    if language:
        instructions += f"\nStart the call in the language with the ISO code {language}. Change to another one as soon as the other person speaks it."
    if task:
        instructions += f"\nYou are the one who called. Why you are calling: {task}"
    if can_ask:
        instructions += (f"\nYour colleagues can answer questions during the call. {config['questions']['about'].strip()}\n"
                         "Delegate to the backend when the other person wants to know something that you do not know and a colleague could "
                         "answer. Never guess instead. Do not delegate for small talk, for what was already answered, or to pass on a message. "
                         "While you wait, say so once and go on with the conversation.")
    session = {
        "model": voice["model"],
        "store": False,
        "instructions": instructions,
        "audio": {"format": {"type": "audio/pcmu", "rate": audio.RATE}, "output": {"voice": voice["voice"]}},
        "delegation": {"type": "client"},
    }
    if voice["speech_eagerness"]:
        session["speech_eagerness"] = voice["speech_eagerness"]
    return session


class Live:
    def __init__(self, http: aiohttp.ClientSession, key: str, config: dict, log, url: str = URL, task: str = "", ask=None,
                 announcement: bytes = b"", language: str = ""):
        """`ask` gets the text of the call and the questions asked before, and returns a question and a way to wait for its answer."""
        self.http, self.key, self.config, self.log, self.url, self.task, self.ask = http, key, config, log, url, task, ask
        self.questions: list[dict] = []
        self.waiting = 0
        self.announcement = bytearray(PICK_UP_SILENCE + announcement if announcement else b"")
        self.announced = asyncio.Event()
        self.language = language
        self.recent = collections.deque(maxlen=WINDOW)
        self.loud_at = self.muted_at = 0.0
        self.hushed = self.interruptions = 0
        # A question in the announcement: nothing may be said before its end, and then the other person is next.
        self.wait_for_answer = bool(announcement) and config["persona"]["wait_for_answer"]
        self.lead = 0 if self.wait_for_answer else GREETING_LEAD
        self.silent_ms = 0
        self.ready, self.error, self.ws = False, None, None
        self.tasks: list[asyncio.Task] = []
        if not announcement:
            self.announced.set()
        self.queue = bytearray()
        self.fragments: list[dict] = []
        self.events: dict[str, int] = {}
        self.usage_seconds = 0.0
        self.longest_queue = 0.0
        self.ended = asyncio.Event()
        self.reason = ""
        self.spoke = False
        self.said = ""
        self.said_until_ms = 0
        self.asked = False
        self.assistant_at = self.caller_at = self.after_goodbye_at = time.monotonic()

    async def __aenter__(self):
        """An announcement can start at once: the session is opened while it plays."""
        self.starting = asyncio.create_task(self.connect())
        if self.announcement:
            self.starting.add_done_callback(self.connected)
        else:
            await self.starting
        return self

    def connected(self, starting: asyncio.Task) -> None:
        if not starting.cancelled() and (error := starting.exception()):
            self.error, self.reason = error, str(error)
            self.ended.set()

    async def connect(self) -> None:
        try:
            self.ws = await self.http.ws_connect(self.url, headers={"Authorization": f"Bearer {self.key}"},
                                                 max_msg_size=4 * 1024 * 1024, heartbeat=20)
        except aiohttp.WSServerHandshakeError as exc:
            raise LiveError(f"OpenAI refused the connection: HTTP {exc.status}") from None
        except aiohttp.ClientError as exc:
            raise LiveError(f"cannot reach OpenAI: {type(exc).__name__}") from None
        try:
            await self.send("session.start", session=session_config(self.config, self.task, bool(self.ask), self.language))
            async with asyncio.timeout(START_SECONDS):
                while (event := await self.receive())["type"] != "session.started":
                    if event["type"] == "error":
                        raise LiveError(describe(event))
        except TimeoutError:
            await self.ws.close()
            raise LiveError("OpenAI did not start the session in time") from None
        except LiveError:
            await self.ws.close()
            raise
        self.ready = True
        self.tasks += [asyncio.create_task(self.listen()), asyncio.create_task(self.greet())]

    async def send(self, type_: str, **fields) -> None:
        if not self.ws.closed:
            await self.ws.send_str(json.dumps({"type": type_, **fields}))

    async def receive(self) -> dict:
        message = await self.ws.receive()
        if message.type != aiohttp.WSMsgType.TEXT:
            raise LiveError("OpenAI closed the connection")
        event = json.loads(message.data)
        self.events[event["type"]] = self.events.get(event["type"], 0) + 1
        return event

    async def greet(self) -> None:
        persona = self.config["persona"]
        greeting = (self.task and persona["outgoing_greeting"].strip()) or persona["greeting"].strip()
        then = "say in one short sentence why you are calling, then pause and listen" if self.task else "then pause and listen"
        if not greeting:
            return
        await self.announced.wait()
        if self.wait_for_answer:
            await self.send("session.instructions.append", delegation_id=None,
                            content="The call has just been answered and a recording of your voice has said hello and asked whether they can hear you. Stay silent "
                                    f"until they answer. Then say this, {then}: {greeting}\nDo not say hello again and do not ask again whether they can hear you.")
            start = time.monotonic()
            while not self.spoke and time.monotonic() - max(start, self.loud_at) < (GREETING_SECONDS if self.loud_at > start else REPLY_SECONDS):
                await asyncio.sleep(0.05)
            if not self.spoke:
                await self.send("session.commentary.append", delegation_id=None, content=greeting)
            return
        await self.send("session.instructions.append", delegation_id=None,
                        content=f"The call has just been answered. Say this now, {then}: {greeting}\n"
                                "People need a few seconds to answer. After this greeting stay silent until they speak; you will be told if "
                                "it takes too long. Do not ask whether they can hear you.")
        await asyncio.sleep(GREETING_SECONDS)
        if not self.spoke:
            self.log("no greeting yet, asking again")
            await self.send("session.commentary.append", delegation_id=None, content=greeting)

    async def listen(self) -> None:
        try:
            while True:
                await self.handle(await self.receive())
                if self.reason:
                    break
        except (LiveError, aiohttp.ClientError, ConnectionError) as exc:
            self.reason = self.reason or f"connection_lost: {exc}"
        finally:
            self.ended.set()

    async def handle(self, event: dict) -> None:
        kind = event["type"]
        if kind == "session.output_audio.delta":
            self.enqueue(audio.decode(base64.b64decode(event["delta"])))
        elif kind in ("session.input_transcript.delta", "session.output_transcript.delta"):
            self.fragments.append({"role": "caller" if "input" in kind else "assistant", "text": event["delta"],
                                   "start_ms": event["start_ms"] + self.silent_ms, "end_ms": event["end_ms"] + self.silent_ms})
            self.notice("input" in kind, event)
        elif kind == "session.delegation.created":
            self.tasks.append(asyncio.create_task(self.consult(event["delegation"]["id"])))
        elif kind in ("session.usage.updated", "session.closed"):
            self.usage_seconds = (event.get("usage") or {}).get("seconds", self.usage_seconds)
            if kind == "session.closed":
                self.reason = event.get("reason") or "closed"
        elif kind == "error":
            self.log(describe(event))

    async def consult(self, delegation_id: str) -> None:
        async def tell(content: str) -> None:
            await self.send("session.commentary.append", delegation_id=delegation_id, content=content)

        if not self.ask or len(self.questions) >= self.config["questions"]["limit"]:
            await tell(self.config["persona"]["unavailable"].strip())
            return
        await asyncio.sleep(SETTLE_SECONDS)
        entry = {"question": "", "answer": "", "seconds": 0}
        try:
            entry["question"], answer = await self.ask(self.fragments, [q["question"] for q in self.questions])
            if not entry["question"]:
                await self.send("session.thinking.append", delegation_id=delegation_id,
                                content="There is no new question for your colleagues. Use what you know; an open question is still being answered.")
                return
            self.questions.append(entry)
            self.waiting += 1
            start = time.monotonic()
            try:
                await tell("Your colleagues have been asked. Say briefly that you are finding out and that it can take a moment.")
                entry["answer"] = await answer()
            finally:
                self.waiting -= 1
                self.caller_at = time.monotonic()
                entry["seconds"] = round(time.monotonic() - start, 1)
        except (LiveError, OSError) as exc:
            self.log(f"question: {exc}")
        if entry["answer"]:
            await tell(f"Your colleagues' answer to \"{entry['question']}\" is: \"{entry['answer']}\". Pass it on in your own words and add nothing.")
        else:
            await tell("Your colleagues did not answer. Say so briefly and offer to take a message, so that somebody calls back.")

    def notice(self, caller: bool, event: dict) -> None:
        if not event["delta"].strip():
            return
        now = time.monotonic()
        if caller:
            self.caller_at, self.asked = now, False
            if event["start_ms"] >= self.said_until_ms:
                self.after_goodbye_at = now
        else:
            self.assistant_at = now
            self.said, self.said_until_ms = (self.said + event["delta"])[-200:], event["end_ms"]

    def said_goodbye(self) -> bool:
        words = " " + " ".join(re.findall(r"\w+", self.said.casefold()))
        return any(words.endswith(" " + " ".join(re.findall(r"\w+", phrase.casefold())))
                   for phrase in self.config["ending"]["goodbye"] if phrase.strip())

    async def over(self) -> str:
        """Why the assistant should hang up now, or nothing."""
        now = time.monotonic()
        if self.said_goodbye() and now - self.assistant_at > GOODBYE_SECONDS and now - self.after_goodbye_at > LAST_WORD_SECONDS:
            return "goodbye"
        limit, quiet = self.config["ending"]["silence_seconds"], now - max(self.caller_at, self.assistant_at)
        if not limit or quiet < limit:
            return ""
        if self.waiting:
            self.assistant_at = now
            await self.send("session.instructions.append", delegation_id=None,
                            content="Your colleagues have not answered yet. Say in a few words that you are still waiting.")
            return ""
        if self.asked:
            return "silence"
        self.asked, self.assistant_at = True, now
        await self.send("session.instructions.append", delegation_id=None,
                        content="Nobody has spoken for a while. Ask once, briefly, whether the caller is still there.")
        return ""

    def enqueue(self, pcm: bytes) -> None:
        loud = audio.audible(pcm)
        if self.muted_at:
            self.hushed = 0 if loud else self.hushed + len(pcm)
            if self.hushed < HUSH and time.monotonic() - max(self.muted_at, self.loud_at) < MUTE_SECONDS:
                return
            self.muted_at = 0.0
        self.spoke = self.spoke or loud
        if self.announcement and not self.queue and not loud:
            return
        if (loud or len(self.queue) < BACKLOG) and len(self.queue) < QUEUE_LIMIT:
            self.queue += pcm
            self.longest_queue = max(self.longest_queue, len(self.queue) / 2 / audio.RATE)

    async def exchange(self, caller: bytes) -> bytes:
        """Takes 20 ms of the caller and returns the 20 ms to play. The session's clock only moves on caller audio.

        OpenAI hears nothing of the caller until the announcement has been played.
        """
        if self.announcement:
            caller = audio.SILENCE
        if self.ready and self.announced.is_set():
            await self.send("session.input_audio.append", audio=base64.b64encode(audio.encode(caller)).decode())
        else:
            self.silent_ms += 1000 * audio.FRAME_SAMPLES // audio.RATE
        if self.announcement:
            frame = bytes(self.announcement[:audio.FRAME])
            del self.announcement[:audio.FRAME]
            self.assistant_at = time.monotonic()
            if len(self.announcement) <= self.lead:
                self.announced.set()
            return frame.ljust(audio.FRAME, b"\0")
        await self.yield_to(caller)
        frame = bytes(self.queue[:audio.FRAME])
        del self.queue[:audio.FRAME]
        if audio.audible(frame):
            self.assistant_at = time.monotonic()
        return frame.ljust(audio.FRAME, b"\0")

    async def yield_to(self, caller: bytes) -> None:
        """Stops her voice when the other person speaks into it."""
        loud, now = audio.level(caller) > LOUD, time.monotonic()
        self.recent.append(loud)
        if loud:
            self.loud_at = now
        needed = self.config["voice"]["interrupt_ms"]
        if not needed or self.muted_at or not audio.audible(bytes(self.queue[:audio.FRAME * 10])):
            return
        if sum(self.recent) * 1000 * audio.FRAME_SAMPLES // audio.RATE < needed:
            return
        self.queue.clear()
        self.recent.clear()
        self.muted_at, self.hushed = now, 0
        self.interruptions += 1
        await self.send("session.instructions.append", delegation_id=None,
                        content="The other person is interrupting you. Stop speaking now and say nothing until they finish. Then answer what they said.")

    async def __aexit__(self, *_):
        if not self.ready:
            self.starting.cancel()
            await asyncio.gather(self.starting, return_exceptions=True)
            if self.ws:
                await self.ws.close()
            return
        try:
            if not self.ended.is_set():
                await self.send("session.close")
                async with asyncio.timeout(CLOSE_SECONDS):
                    await self.ended.wait()
        except (TimeoutError, aiohttp.ClientError, ConnectionError):
            self.log("OpenAI did not confirm the end of the session")
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.ws.close()


def describe(event: dict) -> str:
    error = event.get("error") or {}
    return f"OpenAI error {error.get('code') or error.get('type')}: {str(error.get('message'))[:300]}"


async def summarize(http: aiohttp.ClientSession, key: str, config: dict, transcript: str, **url) -> str:
    return await respond(http, key, config["summary"]["model"], config["summary"]["instructions"].strip(), transcript, **url)


async def respond(http: aiohttp.ClientSession, key: str, model: str, instructions: str, text: str,
                  url: str = "https://api.openai.com/v1/responses") -> str:
    body = {"model": model, "store": False, "instructions": instructions, "input": text}
    try:
        async with http.post(url, json=body, headers={"Authorization": f"Bearer {key}"},
                             timeout=aiohttp.ClientTimeout(total=60)) as response:
            reply = await response.json(content_type=None)
            if response.status != 200:
                raise LiveError(describe(reply))
    except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
        raise LiveError(f"text model: {type(exc).__name__}") from None
    return "".join(part.get("text", "") for item in reply.get("output", []) if item.get("type") == "message"
                   for part in item.get("content", [])).strip()
