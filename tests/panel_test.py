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

    async def test_measure_sends_tone_and_counts_sound(self):
        got = bytearray()

        async def audio(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)

            async def receive():
                async for message in ws:
                    got.extend(message.data)
            reader, start, sound = asyncio.create_task(receive()), time.monotonic(), app.tone(0.02)
            for i in range(800):
                if ws.closed:
                    break
                try:
                    await ws.send_bytes(sound)
                except ConnectionError:
                    break
                await asyncio.sleep(max(0, start + (i + 1) * 0.02 - time.monotonic()))
            reader.cancel()
            return ws
        runner, port = await serve([web.get("/a", audio)])
        result = await app.measure(f"ws://127.0.0.1:{port}/a")
        await runner.cleanup()
        self.assertTrue(result["ok"])
        self.assertAlmostEqual(result["seconds"], 13, delta=0.5)
        self.assertEqual(len(got), len(app.tone(3)))


if __name__ == "__main__":
    unittest.main()
