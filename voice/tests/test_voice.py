import asyncio
import base64
import json
import math
import socket
import stat
import sys
import tempfile
import unittest
import wave
from array import array
from pathlib import Path
from unittest.mock import patch

import aiohttp
from aiohttp import web

sys.path.insert(0, str(Path(__file__).parent.parent))
from phone_voice import audio, config, live, record  # noqa: E402
from phone_voice.call import announcement, run_call  # noqa: E402
from phone_voice.lines import WavFile  # noqa: E402
from phone_voice.server import identity, serve  # noqa: E402

TONE = array("h", (int(8000 * math.sin(i / 3)) for i in range(audio.RATE // 2))).tobytes()


class FakeOpenAI:
    """Follows the documented protocol; it says nothing about how the real service behaves."""

    def __init__(self, refuse=False, drop=False, summary_status=200, words=(" there.",), slow=0):
        self.slow = slow
        self.refuse, self.drop, self.summary_status, self.words = refuse, drop, summary_status, words
        self.received, self.auth, self.input_bytes, self.summary_request = [], [], 0, None
        self.loud_before_greeting = 0

    async def __aenter__(self):
        app = web.Application()
        app.add_routes([web.get("/live", self.session), web.post("/responses", self.responses)])
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        self.urls = {"live": f"http://127.0.0.1:{port}/live", "summary": f"http://127.0.0.1:{port}/responses"}
        return self

    async def __aexit__(self, *_):
        await self.runner.cleanup()

    async def session(self, request):
        self.auth.append(request.headers["Authorization"])
        await asyncio.sleep(self.slow)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for message in ws:
            event = json.loads(message.data)
            if event["type"] == "session.input_audio.append":
                sound = base64.b64decode(event["audio"])
                self.input_bytes += len(sound)
                if len(self.received) < 2:
                    self.loud_before_greeting += audio.audible(audio.decode(sound))
                if self.drop and self.input_bytes > 1600:
                    await ws.close()
                continue
            self.received.append(event)
            if event["type"] == "session.start":
                if self.refuse:
                    await ws.send_json({"type": "error", "error": {"code": "invalid_model", "message": "no such model"}})
                    continue
                await ws.send_json({"type": "session.started", "session": {"id": "s1"}})
            elif event["type"] == "session.instructions.append":
                quiet = base64.b64encode(audio.encode(bytes(audio.RATE * 2))).decode()
                await ws.send_json({"type": "session.output_audio.delta", "delta": quiet})
                await ws.send_json({"type": "session.output_audio.delta",
                                    "delta": base64.b64encode(audio.encode(TONE)).decode()})
                said = [("output", "Hello", 100), *(("output", w, 300) for w in self.words), ("input", "Hi, Ana here.", 900)]
                if "still there" in event["content"]:
                    said = [("output", "Are you still there?", 2000)]
                for role, text, at in said:
                    await ws.send_json({"type": f"session.{role}_transcript.delta", "delta": text,
                                        "start_ms": at, "end_ms": at + 100})
                await ws.send_json({"type": "session.delegation.created", "delegation": {"id": "d1", "target": "client"}})
                await ws.send_json({"type": "session.usage.updated", "usage": {"seconds": 1}})
            elif event["type"] == "session.close":
                await ws.send_json({"type": "session.closed", "reason": "close_requested", "usage": {"seconds": 2}})
        return ws

    async def responses(self, request):
        self.summary_request = await request.json()
        if self.summary_status != 200:
            return web.json_response({"error": {"code": "bad", "message": "no"}}, status=self.summary_status)
        return web.json_response({"output": [{"type": "reasoning"}, {"type": "message", "content": [
            {"type": "output_text", "text": "Ana called."}]}]})


class VoiceTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name)
        self.config = config.load(config.EXAMPLE)
        self.config["records"] = str(self.root / "records")
        self.config["voice"]["interrupt_ms"] = 0  # these callers speak from the first second
        self.logged = []

    def tearDown(self):
        self.directory.cleanup()

    def caller(self, seconds=0.5):
        path = self.root / "caller.wav"
        with wave.open(str(path), "wb") as wav:
            wav.setparams((1, 2, audio.RATE, 0, "NONE", ""))
            wav.writeframes(TONE)
        return WavFile(path, before=0.2, after=seconds)

    async def call(self, server, line=None, stop=None):
        return await run_call(line or self.caller(), "file", self.config, "secret-key", stop or asyncio.Event(),
                              self.logged.append, **server.urls)

    async def test_a_call_is_recorded_transcribed_and_summarized(self):
        async with FakeOpenAI() as server:
            folder = await self.call(server)
        start = server.received[0]["session"]
        self.assertEqual(start["audio"]["format"], {"type": "audio/pcmu", "rate": 8000})
        self.assertNotIn("speech_eagerness", start)
        self.assertEqual((folder / "transcript.txt").read_text(),
                         "[00:00] assistant: Hello there.\n[00:00] caller: Hi, Ana here.\n")
        self.assertEqual((folder / "summary.md").read_text(), "Ana called.\n")
        self.assertIn("Ana here", server.summary_request["input"])
        details = json.loads((folder / "call.json").read_text())
        self.assertEqual((details["ended_by"], details["billed_seconds"], details["problems"]), ("line", 2, []))
        with wave.open(str(folder / "recording.wav")) as wav:
            self.assertEqual((wav.getnchannels(), wav.getframerate()), (2, 8000))
            self.assertAlmostEqual(wav.getnframes() / 8000, details["seconds"], places=1)
            both = audio.samples(wav.readframes(wav.getnframes()))
        self.assertGreater(max(both[0::2]), 7000)
        self.assertGreater(max(both[1::2]), 7000)
        self.assertEqual(server.input_bytes, len(both) // 2)
        delegated = [e for e in server.received if e.get("delegation_id") == "d1"]
        self.assertEqual([e["type"] for e in delegated], ["session.commentary.append"])

    async def test_files_are_private_and_never_hold_the_key(self):
        async with FakeOpenAI() as server:
            folder = await self.call(server)
        self.assertEqual(server.auth, ["Bearer secret-key"])
        for path in [folder, *folder.iterdir()]:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode) & 0o077, 0, path)
        for path in folder.iterdir():
            self.assertNotIn(b"secret-key", path.read_bytes())
        self.assertNotIn("secret-key", " ".join(self.logged))

    async def test_a_lost_connection_keeps_the_recording(self):
        async with FakeOpenAI(drop=True) as server:
            folder = await self.call(server, self.caller(5))
        details = json.loads((folder / "call.json").read_text())
        self.assertTrue(details["ended_by"].startswith("connection_lost"), details)
        self.assertGreater((folder / "recording.wav").stat().st_size, 1000)

    async def test_a_refused_session_says_why_and_stores_nothing(self):
        async with FakeOpenAI(refuse=True) as server:
            with self.assertRaisesRegex(live.LiveError, "invalid_model"):
                await self.call(server)
        self.assertFalse((self.root / "records").exists())

    async def test_a_failed_summary_keeps_the_transcript(self):
        async with FakeOpenAI(summary_status=400) as server:
            folder = await self.call(server)
        self.assertTrue((folder / "transcript.txt").exists())
        self.assertFalse((folder / "summary.md").exists())
        self.assertEqual(len(json.loads((folder / "call.json").read_text())["problems"]), 1)

    async def test_stop_ends_the_call(self):
        stop = asyncio.Event()
        asyncio.get_running_loop().call_later(0.6, stop.set)
        async with FakeOpenAI() as server:
            folder = await self.call(server, self.caller(20), stop)
        details = json.loads((folder / "call.json").read_text())
        self.assertEqual(details["ended_by"], "stopped")
        self.assertLess(details["seconds"], 2)

    async def test_the_time_limit_ends_the_call(self):
        self.config["max_minutes"] = 0.01
        async with FakeOpenAI() as server:
            folder = await self.call(server, self.caller(20))
        self.assertEqual(json.loads((folder / "call.json").read_text())["ended_by"], "time_limit")

    async def test_the_assistant_hangs_up_after_the_goodbye(self):
        with patch.multiple(live, GOODBYE_SECONDS=0.5, LAST_WORD_SECONDS=1):
            async with FakeOpenAI(words=(" there. Have a nice day!", "Good", "bye.")) as server:
                folder = await self.call(server, self.caller(20))
        details = json.loads((folder / "call.json").read_text())
        self.assertEqual(details["ended_by"], "goodbye")
        self.assertLess(details["seconds"], 4)
        self.assertIn('"goodbye"', server.received[0]["session"]["instructions"])

    async def test_a_goodbye_for_each_language(self):
        self.config["ending"]["goodbye"] = ["goodbye", "arrivederci"]
        text = live.session_config(self.config)["instructions"]
        self.assertIn('language you are speaking: "goodbye", "arrivederci"', text)
        self.assertIn('is not there, add "goodbye"', text)
        async with aiohttp.ClientSession() as http:
            session = live.Live(http, "k", self.config, print)
            session.said = "Grazie mille, arrivederci!"
            self.assertTrue(session.said_goodbye())

    async def test_a_call_without_a_recording(self):
        self.config["record_sound"] = False
        async with FakeOpenAI() as server:
            folder = await self.call(server, self.caller(2))
        self.assertFalse((folder / "recording.wav").exists())
        self.assertGreater(json.loads((folder / "call.json").read_text())["seconds"], 1)
        self.assertIn("Ana", (folder / "transcript.txt").read_text())

    async def test_a_silent_call_is_asked_once_and_then_ended(self):
        self.config["ending"]["silence_seconds"] = 0.7
        async with FakeOpenAI() as server:
            folder = await self.call(server, self.caller(20))
        self.assertEqual(json.loads((folder / "call.json").read_text())["ended_by"], "silence")
        self.assertEqual(sum("still there" in e.get("content", "") for e in server.received), 1)

    async def test_she_stops_when_somebody_speaks_into_her_words(self):
        self.config["voice"]["interrupt_ms"] = 300
        speech, quiet = audio.to_bytes(array("h", [2000, -2000] * 80)), audio.SILENCE
        async with aiohttp.ClientSession() as http:
            session, sent = live.Live(http, "k", self.config, print), []

            async def send(type_, **fields):
                sent.append(type_)
            session.send = send

            async def play(caller, frames, output=speech):
                heard = 0
                for _ in range(frames):
                    session.enqueue(output)
                    heard += audio.audible(await session.exchange(caller))
                return heard
            self.assertEqual(await play(quiet, 20), 20)
            self.assertEqual(await play(speech, 10), 10, "a short yes does not stop her")
            await play(quiet, 30)
            self.assertLess(await play(speech, 40), 17)
            self.assertEqual((session.interruptions, sent.count("session.instructions.append")), (1, 1))
            self.assertEqual(await play(quiet, 10), 0, "the rest of the old sentence is not played")
            await play(quiet, 25, quiet)
            self.assertEqual(await play(quiet, 5), 5, "the answer is played")
            self.config["voice"]["interrupt_ms"] = 0
            self.assertEqual(await play(speech, 40), 40)

    async def test_only_a_final_goodbye_counts(self):
        async with aiohttp.ClientSession() as http:
            self.config["ending"]["goodbye"] = ["la revedere"]
            session = live.Live(http, "k", self.config, print)
            for said, expected in (("O zi bună!La revedere!", True), ("la  revedere", True), ("Spun la revedere când terminăm.", False),
                                   ("Bila revedere", False), ("", False)):
                session.said = said
                self.assertEqual(session.said_goodbye(), expected, said)
            session.said, session.said_until_ms = "La revedere!", 1000
            session.assistant_at = session.after_goodbye_at = -1e9
            session.notice(True, {"delta": "Încă ceva", "start_ms": 1500, "end_ms": 1900})
            self.assertEqual(await session.over(), "")
            session.after_goodbye_at = -1e9
            session.notice(True, {"delta": "ciao", "start_ms": 500, "end_ms": 700})
            self.assertEqual(await session.over(), "goodbye")
            self.config["ending"]["goodbye"] = []
            self.assertEqual(await session.over(), "")

    async def ask_people(self, program, wait=5, **options):
        """A call in which the assistant needs help; `program` is the Python code that passes on the question."""
        self.config["questions"].update(command=[sys.executable, "-c", program], wait_seconds=wait)
        self.config["persona"]["outgoing_greeting"] = "Hello, I am calling you."
        with patch.object(live, "SETTLE_SECONDS", 0.1):
            async with FakeOpenAI() as server:
                folder = await run_call(self.caller(1.5), "outgoing", self.config, "secret-key", asyncio.Event(), self.logged.append,
                                        task="Remind them of the visit.", reference="team 7", **options, **server.urls)
        said = [e["content"] for e in server.received if e["type"] == "session.commentary.append"]
        return json.loads((folder / "call.json").read_text()), said, server

    async def test_a_question_goes_to_people_and_the_answer_comes_back(self):
        details, said, server = await self.ask_people(
            "import json, sys; q = json.load(sys.stdin); print('Yes,', q['reference'], 'says:', q['question'])")
        question, = details["questions"]
        self.assertEqual((question["question"], question["answer"]), ("Ana called.", "Yes, team 7 says: Ana called."))
        self.assertIn("Yes, team 7 says", said[-1])
        self.assertIn("Remind them of the visit.", server.received[0]["session"]["instructions"])
        self.assertIn("Delegate to the backend", server.received[0]["session"]["instructions"])
        self.assertIn("Hello, I am calling you.", server.received[1]["content"])

    async def test_no_answer_and_a_broken_program_are_admitted(self):
        for program in ("import time; time.sleep(30)", "raise SystemExit(1)"):
            details, said, _ = await self.ask_people(program, wait=0.6)
            self.assertEqual(details["questions"][0]["answer"], "")
            self.assertIn("did not answer", said[-1])

    async def test_the_end_of_the_call_stops_the_question_program(self):
        mark = self.root / "stopped"
        started = asyncio.get_running_loop().time()
        details, _, _ = await self.ask_people(
            f"import pathlib, signal, sys, time\nsignal.signal(signal.SIGTERM, lambda *_: (pathlib.Path({str(mark)!r}).touch(), sys.exit()))\n"
            "time.sleep(30)", wait=30)
        self.assertEqual(details["ended_by"], "line")
        self.assertTrue(mark.exists())
        self.assertLess(asyncio.get_running_loop().time() - started, 10)

    async def test_the_announcement_comes_before_everything_else(self):
        path = self.root / "announcement.wav"
        with wave.open(str(path), "wb") as wav:
            wav.setparams((1, 2, audio.RATE, 0, "NONE", ""))
            wav.writeframes(audio.to_bytes(array("h", [3000] * audio.RATE)))
        self.config["persona"]["announcement"] = str(path)
        async with FakeOpenAI() as server:
            with patch.object(live, "GREETING_LEAD", 1600):
                folder = await self.call(server, self.caller(2.5))
        self.assertTrue((folder / "transcript.txt").read_text().startswith("[00:01] assistant: Hello"))
        with wave.open(str(folder / "recording.wav")) as wav:
            both = array("h", wav.readframes(wav.getnframes()))
        heard = both[1::2]
        self.assertEqual(set(heard[:audio.RATE // 2]), {0})
        self.assertEqual(set(heard[audio.RATE // 2:audio.RATE * 3 // 2]), {3000})
        self.assertGreater(max(heard[audio.RATE * 3 // 2:audio.RATE * 3 // 2 + 800]), 7000, "the greeting must already be waiting")
        self.assertEqual(server.loud_before_greeting, 0)
        self.assertLess(server.input_bytes / audio.RATE, 2.6, "the session must wait too")
        async with FakeOpenAI(slow=1.8) as server:
            folder = await self.call(server, self.caller(3))
        with wave.open(str(folder / "recording.wav")) as wav:
            heard = array("h", wav.readframes(wav.getnframes()))[1::2]
        self.assertEqual(set(heard[audio.RATE // 2:audio.RATE * 3 // 2]), {3000}, "the announcement must not wait for OpenAI")
        self.assertGreater(max(heard[audio.RATE * 3 // 2:]), 7000)
        for options in ({"refuse": True}, {"refuse": True, "slow": 1.8}):
            async with FakeOpenAI(**options) as server:
                with self.assertRaisesRegex(live.LiveError, "invalid_model"):
                    await self.call(server, self.caller(3))
        self.assertEqual(len(list((self.root / "records").iterdir())), 2)

    async def test_an_opening_question_in_the_language_of_the_call(self):
        with wave.open(str(self.root / "hello-it.wav"), "wb") as wav:
            wav.setparams((1, 2, audio.RATE, 0, "NONE", ""))
            wav.writeframes(audio.to_bytes(array("h", [3000] * audio.RATE)))
        self.config["persona"] |= {"announcement": str(self.root / "hello-{language}.wav"), "wait_for_answer": True, "outgoing_greeting": "It is Daniela."}
        self.assertEqual([len(announcement(self.config, code)) for code in ("it", "sv", "")], [audio.RATE * 2, 0, 0])
        for code, waits in (("it", True), ("sv", False)):
            async with FakeOpenAI() as server:
                await run_call(self.caller(3), "file", self.config, "k", asyncio.Event(), self.logged.append, task="Ask the price.", language=code, **server.urls)
            self.assertIn(f"ISO code {code}", server.received[0]["session"]["instructions"])
            told = next(e["content"] for e in server.received if e["type"] == "session.instructions.append")
            self.assertEqual("Stay silent until they answer" in told, waits)
            self.assertIn("It is Daniela.", told)

    async def test_nobody_answers_the_opening_question(self):
        async with aiohttp.ClientSession() as http:
            self.config["persona"]["wait_for_answer"] = True
            for spoke, sent in ((False, ["session.instructions.append", "session.commentary.append"]), (True, ["session.instructions.append"])):
                session, types = live.Live(http, "k", self.config, print, announcement=b"\0" * 320), []

                async def send(type_, **fields):
                    types.append(type_)
                session.send, session.spoke = send, spoke
                session.announced.set()
                with patch.multiple(live, REPLY_SECONDS=0.01, GREETING_SECONDS=0.01):
                    await session.greet()
                self.assertEqual(types, sent)

    async def test_a_missing_announcement_stops_the_call(self):
        self.config["persona"]["announcement"] = str(self.root / "missing.wav")
        async with FakeOpenAI() as server:
            with self.assertRaises(OSError):
                await self.call(server)
        self.assertEqual(server.received, [])

    async def test_waiting_for_people_is_not_silence(self):
        async with aiohttp.ClientSession() as http:
            self.config["ending"]["silence_seconds"] = 5
            session, sent = live.Live(http, "k", self.config, print), []

            async def send(type_, **fields):
                sent.append(fields["content"])
            session.send, session.waiting = send, 1
            for _ in range(3):
                session.assistant_at = session.caller_at = -1e9
                self.assertEqual(await session.over(), "")
            self.assertEqual(len(sent), 3)
            self.assertIn("still waiting", sent[0])

    async def test_a_call_started_on_this_computer(self):
        program, results = self.root / "result.py", self.root / "results.txt"
        program.write_text(f"import sys\nopen({str(results)!r}, 'a').write(sys.stdin.read() + '\\n')\n")

        (self.root / "profiles").mkdir()
        (self.root / "profiles" / "other.toml").write_text('[persona]\ninstructions = "You work for another company."\n')

        async def outcome(count):
            async with asyncio.timeout(5):
                while not results.exists() or len(results.read_text().splitlines()) < count:
                    await asyncio.sleep(0.05)
            return json.loads(results.read_text().splitlines()[-1])

        async def work(connect):
            async with aiohttp.ClientSession(connector=aiohttp.UnixConnector(str(self.root / "server" / "control.sock"))) as local:
                async def start(**body):
                    async with local.post("http://voice/calls", json=body) as response:
                        return response.status, await response.json()
                self.assertEqual(await start(number="+40700000000"), (503, {"error": "phone_app_not_connected"}))
                async with connect(path="/control") as app:
                    self.assertEqual((await start(number="12"))[0], 400)
                    for wrong in ("missing", "../c"):
                        self.assertEqual(await start(number="+40700000000", profile=wrong), (400, {"error": "unknown_profile"}))
                    starting = asyncio.create_task(start(number="+40700000000", task="Say hello.", reference="team 7", profile="other"))
                    dial = await app.receive_json()
                    self.assertEqual((dial["type"], dial["number"]), ("dial", "+40700000000"))
                    await app.send_json({"type": "dialing", "id": dial["id"]})
                    status, job = await starting
                    self.assertEqual((status, job["state"], "task" in job), (200, "dialing", False))
                    self.assertEqual((await start(number="+40700000000"))[0], 409)
                    async with connect() as ws:
                        await ws.send_json({"type": "answered", "direction": "outgoing", "number": "+40700000000", "id": dial["id"]})
                        for _ in range(40):
                            await ws.send_bytes(TONE[:audio.FRAME])
                            await asyncio.sleep(0.02)
                    async with asyncio.timeout(5):
                        while job["state"] != "finished":
                            await asyncio.sleep(0.05)
                            async with local.get(f"http://voice/calls/{job['id']}") as response:
                                job = await response.json()
                    self.assertEqual(job["summary"], "Ana called.\n")
                    result = await outcome(1)
                    self.assertEqual((result["state"], result["reference"], result["summary"]), ("finished", "team 7", "Ana called.\n"))
                    self.assertTrue((Path(result["folder"]) / "recording.wav").exists())
                    starting = asyncio.create_task(start(number="+40700000000", reference="team 7"))
                    dial = await app.receive_json()
                    await app.send_json({"type": "dialing", "id": dial["id"]})
                    await starting
                    await app.send_json({"type": "finished", "id": dial["id"], "error": "no_answer"})
                    result = await outcome(2)
                    self.assertEqual((result["state"], result["error"]), ("failed", "no_answer"))
                    starting = asyncio.create_task(start(number="+40700000000", reference="team 7"))
                    dial = await app.receive_json()
                    await app.send_json({"type": "finished", "id": dial["id"], "error": "busy"})
                    status, job = await starting
                    self.assertEqual((status, job["state"], job["error"]), (502, "failed", "busy"))
                    await asyncio.sleep(0.5)
                    self.assertEqual(len(results.read_text().splitlines()), 2)
        async with FakeOpenAI() as server:
            await self.serving(work, server, more=f'[result]\ncommand = ["{sys.executable}", "{program}"]\n')
        self.assertIn("You work for another company.", server.received[0]["session"]["instructions"])
        self.assertIn("Say hello.", server.received[0]["session"]["instructions"])

    async def test_silence_does_not_pile_up_behind_speech(self):
        async with aiohttp.ClientSession() as http:
            session = live.Live(http, "k", self.config, print)
            for _ in range(4):
                session.enqueue(TONE)
            session.enqueue(bytes(8000))
            self.assertEqual(len(session.queue), 4 * len(TONE))

    async def serving(self, work, server, key="secret-key", more=""):
        """Runs `work(connect, folder)` against the real server; connect() opens the app's side of a call."""
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        (self.root / "key").write_text(key)
        (self.root / "key").chmod(0o600)
        path = self.root / "c.toml"
        path.write_text(f'records = "{self.root}/records"\nkey_file = "{self.root}/key"\n'
                        '[voice]\ninterrupt_ms = 0\n'
                        f'[server]\nhost = "127.0.0.1"\nport = {port}\nfolder = "{self.root}/server"\n' + more)
        stop = asyncio.Event()
        running = asyncio.create_task(serve(path, stop, self.logged.append, **server.urls))
        while not any("waiting" in line for line in self.logged):
            await asyncio.sleep(0.02)
            self.assertFalse(running.done())
        token, _, fingerprint = identity(self.root / "server")[2].partition(".")
        async with aiohttp.ClientSession() as http:
            def connect(token=token, fingerprint=fingerprint, path="/call"):
                return http.ws_connect(f"https://127.0.0.1:{port}{path}", ssl=aiohttp.Fingerprint(bytes.fromhex(fingerprint)),
                                       headers={"Authorization": f"Bearer {token}"})
            try:
                return await work(connect)
            finally:
                stop.set()
                await running

    async def test_a_phone_call_through_the_server(self):
        async def work(connect):
            async with connect() as ws:
                with self.assertRaises(aiohttp.WSServerHandshakeError) as second:
                    await connect()
                self.assertEqual(second.exception.status, 409)
                await ws.send_json({"type": "answered", "direction": "outgoing", "number": "+40700000000"})
                heard = bytearray()
                for n in range(75):
                    await ws.send_bytes(TONE[:audio.FRAME])
                    await asyncio.sleep(0.02)
                try:
                    while (message := await ws.receive(timeout=0.3)).type == aiohttp.WSMsgType.BINARY:
                        heard += message.data
                except TimeoutError:
                    pass
            async with asyncio.timeout(5):
                while not any("saved" in line for line in self.logged):
                    await asyncio.sleep(0.02)
            return heard
        async with FakeOpenAI() as server:
            heard = await self.serving(work, server)
        self.assertGreater(max(audio.samples(bytes(heard))), 7000)
        folder, = (self.root / "records").iterdir()
        self.assertTrue(folder.name.endswith(" outgoing"))
        details = json.loads((folder / "call.json").read_text())
        self.assertEqual((details["direction"], details["number"], details["ended_by"]), ("outgoing", "+40700000000", "line"))
        self.assertEqual((folder / "summary.md").read_text(), "Ana called.\n")
        self.assertNotIn("+40700000000", " ".join(self.logged))

    async def test_only_the_app_with_the_link_code_gets_in(self):
        async def work(connect):
            with self.assertRaises(aiohttp.WSServerHandshakeError) as refused:
                await connect(token="wrong")
            self.assertEqual(refused.exception.status, 401)
            with self.assertRaises(aiohttp.ServerFingerprintMismatch):
                await connect(fingerprint="0" * 64)
            async with connect() as ws:
                await ws.send_json({"type": "something else"})
                self.assertEqual((await ws.receive(timeout=2)).type, aiohttp.WSMsgType.CLOSE)
        async with FakeOpenAI() as server:
            await self.serving(work, server)
        self.assertEqual(server.received, [])
        self.assertFalse((self.root / "records").exists())
        for path in [self.root / "server", *(self.root / "server").iterdir()]:
            self.assertEqual(stat.S_IMODE(path.stat().st_mode) & 0o077, 0, path)

    async def test_the_phone_is_released_when_openai_refuses(self):
        async def work(connect):
            async with connect() as ws:
                await ws.send_json({"type": "answered", "direction": "incoming", "number": None})
                self.assertEqual((await ws.receive(timeout=3)).type, aiohttp.WSMsgType.CLOSE)
        async with FakeOpenAI(refuse=True) as server:
            await self.serving(work, server)
        self.assertIn("invalid_model", " ".join(self.logged))

    def test_mulaw_matches_g711(self):
        self.assertEqual(audio.encode(array("h", [0, -1, 32767, -32768, 1000]).tobytes()), b"\xff\x7f\x80\x00\xce")
        self.assertEqual(audio.samples(audio.decode(b"\xff\x80\x00")).tolist(), [0, 32124, -32124])
        for value in range(-32000, 32001, 97):
            back = audio.samples(audio.decode(audio.encode(array("h", [value]).tobytes())))[0]
            self.assertLessEqual(abs(back - value), max(8, abs(value) / 16))

    def test_speech_eagerness_is_sent_when_set(self):
        self.config["voice"]["speech_eagerness"] = "low"
        self.assertEqual(live.session_config(self.config)["speech_eagerness"], "low")

    def test_settings(self):
        path = self.root / "c.toml"
        path.write_text('[voice]\nvoice = "willow"\n')
        loaded = config.load(path)
        self.assertEqual((loaded["voice"]["voice"], loaded["voice"]["model"]), ("willow", "gpt-live-1.2"))
        path.write_text('[voice]\nvoise = "willow"\n')
        with self.assertRaises(config.ConfigError):
            config.load(path)

    def test_the_key_file_must_be_private_and_filled(self):
        path = self.root / "key"
        self.config["key_file"] = str(path)
        path.touch(mode=0o600)
        with self.assertRaisesRegex(config.ConfigError, "no OpenAI key"):
            config.key(self.config)
        path.write_text("abc\n")
        path.chmod(0o644)
        with self.assertRaisesRegex(config.ConfigError, "other users"):
            config.key(self.config)
        path.chmod(0o600)
        self.assertEqual(config.key(self.config), "abc")

    def test_turns_follow_the_clock(self):
        parts = [{"role": r, "text": t, "start_ms": s, "end_ms": s} for r, t, s in
                 (("assistant", "One", 0), ("assistant", " two", 65000), ("caller", "Yes", 61000), ("caller", " ", 99000))]
        self.assertEqual(record.transcript(parts), "[00:00] assistant: One\n[01:01] caller: Yes\n[01:05] assistant: two")

    def test_talking_at_once_keeps_each_sentence_whole(self):
        parts = [{"role": r, "text": t, "start_ms": s, "end_ms": s + 200} for r, t, s in
                 (("assistant", "How can I he", 0), ("caller", "Hel", 100), ("assistant", "lp?", 300), ("caller", "lo.", 400),
                  ("assistant", "Yes?", 2500), ("caller", "It's Ana.", 4000))]
        self.assertEqual(record.transcript(parts), "[00:00] assistant: How can I help?\n[00:00] caller: Hello.\n"
                                                   "[00:02] assistant: Yes?\n[00:04] caller: It's Ana.")


if __name__ == "__main__":
    unittest.main()
