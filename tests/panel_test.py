"""Runs inside the app image: python /tests/panel_test.py. Needs no Bluetooth."""

import asyncio
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

import aiohttp
from aiohttp import web

sys.path.insert(0, "/app")
import main as app  # noqa: E402


async def serve(routes, host="127.0.0.1"):
    server = web.Application()
    server.add_routes(routes)
    runner = web.AppRunner(server)
    await runner.setup()
    site = web.TCPSite(runner, host, 0)
    await site.start()
    return runner, site._server.sockets[0].getsockname()[1]


class Panel(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        app.DATA = Path(self.dir.name)
        app.STATE, app.OPTIONS = app.DATA / "state.json", app.DATA / "options.json"
        app.save(token="t" * 40)
        app.ingress_peers.clear()

    def tearDown(self):
        self.dir.cleanup()

    def test_hci_reply(self):
        text = "< HCI Command: ogf 0x3f, ocf 0x001d, plen 0\n> HCI Event: 0x0e plen 9\n  01 1D FC 00 01 02 00 01 01 \n"
        self.assertEqual(app.reply_bytes(text)[4:9], [1, 2, 0, 1, 1])
        self.assertEqual(app.reply_bytes("Device is not available"), [])

    def test_state_is_private_and_merged(self):
        app.save(phone="AA")
        self.assertEqual(app.load(), {"token": "t" * 40, "phone": "AA"})
        self.assertEqual(app.STATE.stat().st_mode & 0o777, 0o600)

    def test_stream_url_from_the_real_reply_format(self):
        from hfp_mcp.contracts import failure, ok
        self.assertEqual(app.stream_url(ok({"stream_url": "ws://x"}, state={})), "ws://x")
        with self.assertRaises(app.Failure):
            app.stream_url(failure("audio_unavailable", "SCO unavailable"))

    def test_errors_inside_a_session_keep_their_key(self):
        self.assertEqual(app.failure_key(ExceptionGroup("a", [ExceptionGroup("b", [app.Failure("no_answer")])])), "no_answer")
        self.assertEqual(app.failure_key(ValueError("private detail")), "failed")

    async def test_address_and_peer_come_from_supervisor(self):
        async def info(request):
            self.assertEqual(request.headers["Authorization"], "Bearer s")
            return web.json_response({"data": {"ip_address": "127.0.0.9", "ingress_port": 1234}})
        runner, port = await serve([web.get("/addons/self/info", info)])
        app.os.environ["SUPERVISOR_TOKEN"] = "s"
        original, app.SUPERVISOR = app.SUPERVISOR, f"127.0.0.1:{port}"
        resolve = app.socket.getaddrinfo
        app.socket.getaddrinfo = lambda *a: [(0, 0, 0, "", ("127.0.0.5", 0))]
        try:
            self.assertEqual(await app.ingress_address(), ("127.0.0.9", 1234))
            self.assertEqual(app.ingress_peers, {"127.0.0.5"})
        finally:
            app.SUPERVISOR, app.socket.getaddrinfo = original, resolve
            await runner.cleanup()

    async def test_panel_access_and_errors(self):
        server = await app.application()
        server.on_startup.clear()
        server.on_cleanup.clear()
        runner = web.AppRunner(server)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        url = f"http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}"
        ok = {"X-Requested-By": "panel"}
        async with aiohttp.ClientSession() as http:
            async def post(path, body, headers=ok):
                async with http.post(url + path, json=body, headers=headers) as r:
                    return r.status, await r.json() if r.content_type == "application/json" else None
            self.assertEqual((await post("/check", {}))[0], 403)
            app.ingress_peers.add("127.0.0.1")
            self.assertEqual((await post("/check", {}, {}))[0], 403)
            self.assertEqual(await post("/test", {"number": "0700000000"}), (500, {"error": "bad_number"}))
            self.assertEqual(await post("/test", {"number": "+40700000000"}), (500, {"error": "not_paired"}))
            app.OPTIONS.write_text(json.dumps({"country": "RO"}))
            self.assertEqual(await post("/test", {"number": "0700 000 000"}), (500, {"error": "not_paired"}))
            status, body = await post("/check", {})
            self.assertEqual((status, len(body["result"])), (200, 6))
            self.assertFalse(body["result"][0]["ok"])
        await runner.cleanup()

    async def test_measure_through_the_real_audio_server(self):
        from hfp_mcp.audio.sidecar import AudioStreamServer

        class Call:
            """Stands in for the Bluetooth link: 8 kHz speech in, playback out."""

            def __init__(self):
                self.start, self.sent, self.played = time.monotonic(), 0, bytearray()

            def pop_stream_frame(self):
                if self.sent * 0.02 > time.monotonic() - self.start:
                    return None
                self.sent += 1
                return app.tone(0.02)

            def queue_playback(self, data):
                self.played.extend(data)

        class Calls:
            call = Call()

            def get_session(self, session_id):
                return self.call if session_id == "s1" else None

        app.WELCOME = app.tone(0.6)
        port = app.free_port()
        server = AudioStreamServer(Calls(), "127.0.0.1", port)
        await asyncio.to_thread(server.start)
        try:
            result = await app.measure(server.stream_url("s1", server.issue_token("s1", owner="mcp_client")))
        finally:
            await asyncio.to_thread(server.stop)
        self.assertTrue(result["ok"], result)
        self.assertAlmostEqual(result["seconds"], 14.5, delta=0.5)
        played, signal = bytes(Calls.call.played), app.tone(1)
        self.assertEqual(played[:len(signal)], signal)
        echo = played[len(signal) + len(app.tone(0.3)):]
        self.assertAlmostEqual(len(echo) / 2 / app.RATE, 6, delta=0.2)
        self.assertGreater(app.level(echo), 3000)

    async def test_a_dropped_link_is_an_error(self):
        async def audio(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.send_bytes(app.tone(0.02))
            await ws.close()
            return ws
        runner, port = await serve([web.get("/a", audio)])
        with self.assertRaises(app.Failure) as raised:
            await app.measure(f"ws://127.0.0.1:{port}/a")
        await runner.cleanup()
        self.assertEqual(str(raised.exception), "link_lost")

    def test_pace_adds_a_reserve_and_drops_only_quiet_surplus(self):
        pace, loud, quiet = app.Pace(), app.tone(0.02), bytes(app.FRAME)
        self.assertEqual(len(pace.feed(loud, 100.0)), app.FRAME + 960)
        for n in range(1, 50):
            self.assertEqual(pace.feed(loud, 100.0 + n * 0.02), loud)
        self.assertAlmostEqual(pace.until - 101.0, 0.06, delta=0.03)
        burst = [pace.feed(quiet, 101.0) for _ in range(50)]
        self.assertGreater(burst.count(b""), 30)
        self.assertEqual(pace.feed(loud, 101.0), loud)
        self.assertLess(pace.until - 101.0, 0.4)
        for _ in range(100):
            pace.feed(loud, 101.0)
        self.assertLess(pace.until - 101.0, 1.25)

    async def relayed(self, voice_side, phone_frames=60, call_state="active"):
        """Runs relay() between a stand-in phone daemon and the given voice program."""
        played = bytearray()

        async def phone(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)

            async def speak():
                for _ in range(phone_frames):
                    await ws.send_bytes(app.tone(0.02))
                    await asyncio.sleep(0.02)
                await ws.close()
            speaking = asyncio.create_task(speak())
            async for message in ws:
                played.extend(message.data)
            speaking.cancel()
            return ws

        async def state(_):
            return web.json_response({"call": {"state": call_state}})
        runner, port = await serve([web.get("/audio", phone), web.get("/voice", voice_side), web.get("/v1/state", state)])
        app.daemon_url = f"http://127.0.0.1:{port}"
        app.hang_up_now = asyncio.Event()
        try:
            async with aiohttp.ClientSession() as http, http.ws_connect(f"http://127.0.0.1:{port}/voice") as voice:
                return await app.relay(f"http://127.0.0.1:{port}/audio", voice), bytes(played)
        finally:
            await runner.cleanup()

    @staticmethod
    async def echo(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for message in ws:
            await ws.send_bytes(message.data)
        return ws

    async def test_relay_until_the_caller_hangs_up(self):
        result, played = await self.relayed(self.echo)
        self.assertEqual((result["ended_by"], result["seconds"]), ("call_ended", 1.2))
        self.assertGreater(len(played), 50 * app.FRAME)

    async def test_relay_ends_when_the_voice_program_goes_away(self):
        async def leaves(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            await ws.receive()
            await ws.close()
            return ws
        result, _ = await self.relayed(leaves, phone_frames=500)
        self.assertEqual(result["ended_by"], "voice_ended")

    async def test_relay_ends_when_the_daemon_says_the_call_is_over(self):
        result, _ = await self.relayed(self.echo, phone_frames=500, call_state="idle")
        self.assertEqual(result["ended_by"], "call_ended")

    async def test_relay_stops_on_the_button_and_the_time_limit(self):
        asyncio.get_running_loop().call_later(0.5, lambda: app.hang_up_now.set())
        result, _ = await self.relayed(self.echo, phone_frames=500)
        self.assertEqual(result["ended_by"], "stopped")
        app.OPTIONS.write_text(json.dumps({"max_call_minutes": 0.01}))
        result, _ = await self.relayed(self.echo, phone_frames=500)
        self.assertEqual(result["ended_by"], "time_limit")

    async def test_nobody_is_called_without_the_voice_program(self):
        app.save(phone="AA:BB:CC:DD:EE:FF")
        code = "t." + "0" * 64
        for wanted, setting in (("voice_not_set", {}), ("voice_code", {"voice_address": "127.0.0.1:1", "voice_code": "bad"}),
                                ("voice_unreachable", {"voice_address": f"127.0.0.1:{app.free_port()}", "voice_code": code})):
            app.OPTIONS.write_text(json.dumps(setting))
            with self.assertRaises(app.Failure) as raised:
                await app.assistant_call("+40700000000")
            self.assertEqual(str(raised.exception), wanted)

    async def test_calls_started_on_the_computer(self):
        class Voice:
            closed = False

            def __init__(self):
                self.sent = []

            async def send_json(self, message):
                self.sent.append((message["type"], message["id"], message.get("error")))
        called = []

        async def do_call(body, call_id):
            called.append((body["number"], call_id))
            if len(called) > 1:
                raise app.Failure("no_answer")
        original, app.do_call = app.do_call, do_call
        try:
            for expected in ([("dialing", "a", None), ("finished", "a", None)], [("dialing", "a", None), ("finished", "a", "no_answer")]):
                voice = Voice()
                await app.dial_for(voice, {"type": "dial", "id": "a", "number": "+40700000000"})
                self.assertEqual(voice.sent, expected)
            async with app.busy:
                voice = Voice()
                await app.dial_for(voice, {"type": "dial", "id": "b", "number": "+40700000000"})
                self.assertEqual(voice.sent, [("finished", "b", "busy")])
        finally:
            app.do_call = original
        self.assertEqual(called, [("+40700000000", "a")] * 2)

    async def test_waiting_for_an_answer(self):
        async def outcome(*states, press=None):
            left = list(states)

            async def state():
                return {"call": {"id": "c", "state": left.pop(0) if len(left) > 1 else left[0]}}
            app.hang_up_now = asyncio.Event()
            if press:
                asyncio.get_running_loop().call_later(press, app.hang_up_now.set)
            original, app.daemon_state = app.daemon_state, state
            start = time.monotonic()
            try:
                return (await app.answered())["state"], time.monotonic() - start
            except app.Failure as exc:
                return str(exc), time.monotonic() - start
            finally:
                app.daemon_state = original
        self.assertEqual((await outcome("idle", "dialing", "ringing", "active"))[0], "active")
        result, seconds = await outcome("dialing", "ringing", "idle")
        self.assertEqual(result, "call_ended")
        self.assertLess(seconds, 2)
        result, seconds = await outcome("ringing", press=0.5)
        self.assertEqual(result, "stopped")
        self.assertLess(seconds, 2)
        original, app.RING_SECONDS = app.RING_SECONDS, 0.5
        try:
            self.assertEqual((await outcome("ringing"))[0], "no_answer")
        finally:
            app.RING_SECONDS = original

    async def test_an_unfinished_hang_up_restarts_the_daemon(self):
        restarted = []

        async def never(*_, **__):
            raise RuntimeError("no answer")

        async def restart():
            restarted.append(True)
        original = app.tool, app.start_daemon
        app.tool, app.start_daemon = never, restart
        try:
            await app.hang_up(None)
        finally:
            app.tool, app.start_daemon = original
        self.assertEqual(restarted, [True])

    def test_trace_keeps_names_only(self):
        trace = app.Trace()
        for line in ("> HCI Event: Hardware Error (0x10) plen 1            #7 [hci0] 12:00:05.225101", "        Code: 0x00",
                     "> ACL Data RX: Handle 11 flags 0x02 dlen 30            #8 [hci0] 12:00:05.300000",
                     "        41 54 44 2b 34 30 37 30 30 30 30 30 30 30 30 3b  ATD+40700000000;",
                     "        Address: AA:BB:CC:DD:EE:FF (OUI AA-BB-CC)"):
            trace.add(line)
        self.assertEqual(trace.lines, ["12:00:05.225101 > HCI Event: Hardware Error (0x10) plen 1", "    Code: 0x00",
                                       "12:00:05.300000 > ACL Data RX: Handle 11 flags 0x02 dlen 30"])

    def test_log_hides_tokens(self):
        app.log("GET /audio/x?token=abc-DEF_1 HTTP")
        self.assertNotIn("abc-DEF_1", app.log_lines[-1])


if __name__ == "__main__":
    unittest.main()
