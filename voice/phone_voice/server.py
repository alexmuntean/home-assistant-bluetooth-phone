"""Waits for calls from the phone app, which opens one encrypted WebSocket per call.

The app connects before it dials, sends {"type": "answered", "direction", "number"} once somebody picks up, and then
both sides send binary 8 kHz s16le mono. Closing the WebSocket ends the call.
"""

import asyncio
import datetime
import hashlib
import hmac
import json
import os
import re
import secrets
import ssl
from pathlib import Path

import aiohttp
from aiohttp import web
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from . import config as settings
from . import questions
from .audio import FRAME
from .call import announcement, run_call
from .lines import LineError
from .live import LiveError

ANSWER_SECONDS = 180


def identity(folder: Path) -> tuple[ssl.SSLContext, str, str]:
    """Certificate and token of this computer, made on first use. The link code holds the token and the certificate's hash."""
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    pem, token = folder / "server.pem", folder / "token"
    if not pem.exists():
        private(pem, make_certificate())
    if not token.exists():
        private(token, secrets.token_urlsafe(32).encode())
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.load_cert_chain(pem)
    certificate = x509.load_pem_x509_certificate(pem.read_bytes()).public_bytes(serialization.Encoding.DER)
    secret = token.read_text().strip()
    return context, secret, f"{secret}.{hashlib.sha256(certificate).hexdigest()}"


def private(path: Path, content: bytes) -> None:
    with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as file:
        file.write(content)


def make_certificate() -> bytes:
    """Self-signed: the app checks its hash, not its name or dates."""
    key, name = ec.generate_private_key(ec.SECP256R1()), x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "phone-voice")])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                   .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
                   .not_valid_after(now + datetime.timedelta(days=3650)).sign(key, hashes.SHA256()))
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption()) + certificate.public_bytes(serialization.Encoding.PEM)


class PhoneLine:
    """The caller, through the phone app."""

    def __init__(self, ws: web.WebSocketResponse):
        self.ws, self.frames, self.rest = ws, asyncio.Queue(), bytearray()

    async def receive(self) -> None:
        try:
            async for message in self.ws:
                if message.type == aiohttp.WSMsgType.BINARY:
                    self.rest += message.data
                    while len(self.rest) >= FRAME:
                        self.frames.put_nowait(bytes(self.rest[:FRAME]))
                        del self.rest[:FRAME]
        finally:
            self.frames.put_nowait(None)

    async def __aenter__(self):
        """Sound from before the assistant was ready would only make her late for the whole call."""
        late = [self.frames.get_nowait() for _ in range(self.frames.qsize())]
        if None in late:
            self.frames.put_nowait(None)
        return self

    async def read(self) -> bytes | None:
        return await self.frames.get()

    async def play(self, frame: bytes) -> None:
        try:
            await self.ws.send_bytes(frame)
        except (ConnectionError, aiohttp.ClientError):
            pass  # read() reports the end

    async def __aexit__(self, *_):
        pass


class Server:
    def __init__(self, config_path: Path, token: str, stop: asyncio.Event, log, **urls):
        self.config_path, self.token, self.stop, self.log, self.urls = config_path, token, stop, log, urls
        self.line_in_use = False
        self.phone: web.WebSocketResponse | None = None
        self.jobs: dict[str, dict] = {}
        self.replies: dict[str, asyncio.Future] = {}
        self.results: set[asyncio.Task] = set()

    def check(self, request: web.Request) -> None:
        sent = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if not hmac.compare_digest(sent.encode(), self.token.encode()):
            self.log(f"refused a connection from {request.remote}: wrong link code")
            raise web.HTTPUnauthorized()

    async def control(self, request: web.Request) -> web.StreamResponse:
        """The phone app keeps this open, so that calls can be started from this computer."""
        self.check(request)
        ws = web.WebSocketResponse(heartbeat=10, max_msg_size=4096)
        await ws.prepare(request)
        await self.hang_up_control()
        self.phone = ws
        self.log("the phone app is connected")
        try:
            async for message in ws:
                event = json.loads(message.data) if message.type == aiohttp.WSMsgType.TEXT else {}
                job = self.jobs.get(str(event.get("id")))
                if job and event.get("type") == "dialing" and job["state"] == "asked":
                    job["state"] = "dialing"
                if job and event.get("type") == "finished" and job["state"] in ("asked", "dialing"):
                    self.finish(job, state="failed", error=str(event.get("error") or "failed")[:60])
                if job and (reply := self.replies.pop(job["id"], None)) and not reply.done():
                    reply.set_result(None)
        except (ValueError, AttributeError):
            self.log("the phone app sent something unexpected")
        finally:
            if self.phone is ws:
                self.phone = None
                self.log("the phone app is not connected")
                for job in self.jobs.values():
                    if job["state"] in ("asked", "dialing"):
                        self.finish(job, state="failed", error="phone_app_not_connected")
        return ws

    def finish(self, job: dict, **changes) -> None:
        """Tells the user's program how the call went, unless whoever started it was told at once that it could not be made."""
        started = job.get("state") in ("dialing", "talking")
        job.update(changes)
        if started and job.get("reference"):
            self.results.add(task := asyncio.create_task(self.send_result(dict(job))))
            task.add_done_callback(self.results.discard)

    async def send_result(self, job: dict) -> None:
        try:
            if command := settings.load(self.config_path, job["profile"])["result"]["command"]:
                await questions.run(command, RESULT_SECONDS, job, self.log)
        except (settings.ConfigError, ValueError, OSError) as exc:
            self.log(f"result of the call: {exc}")

    async def hang_up_control(self) -> None:
        if self.phone:
            await self.phone.close()

    async def start(self, request: web.Request) -> web.Response:
        try:
            body = await request.json()
            number, task, reference = (str(body.get(name) or "").strip() for name in ("number", "task", "reference"))
            profile, language = (str(body.get(name) or "").strip() for name in ("profile", "language"))
        except (ValueError, AttributeError):
            return web.json_response({"error": "bad_request"}, status=400)
        if not re.fullmatch(r"\+?\d{6,15}", number) or len(task) > 2000 or len(reference) > 200 or not re.fullmatch(r"([a-z]{2,3})?", language):
            return web.json_response({"error": "bad_request"}, status=400)
        try:
            announcement(settings.load(self.config_path, profile), language)
        except settings.ConfigError as exc:
            return web.json_response({"error": "unknown_profile" if "profile" in str(exc) else "bad_settings"}, status=400)
        except (LineError, ValueError, OSError) as exc:
            self.log(f"error: {exc}")
            return web.json_response({"error": "bad_settings"}, status=503)
        if not self.phone:
            return web.json_response({"error": "phone_app_not_connected"}, status=503)
        if self.line_in_use or any(job["state"] in ("asked", "dialing", "talking") for job in self.jobs.values()):
            return web.json_response({"error": "busy"}, status=409)
        job = {"id": secrets.token_hex(8), "state": "asked", "error": "", "number": number, "task": task, "reference": reference,
               "profile": profile, "language": language}
        self.jobs[job["id"]] = job
        while len(self.jobs) > JOBS:
            del self.jobs[next(iter(self.jobs))]
        reply = self.replies[job["id"]] = asyncio.get_running_loop().create_future()
        try:
            await self.phone.send_json({"type": "dial", "id": job["id"], "number": number})
            await asyncio.wait_for(reply, 10)
        except (TimeoutError, ConnectionError, aiohttp.ClientError):
            self.finish(job, state="failed", error="phone_app_not_connected")
        finally:
            self.replies.pop(job["id"], None)
        return web.json_response(self.public(job), status=502 if job["state"] == "failed" else 200)

    async def report(self, request: web.Request) -> web.Response:
        job = self.jobs.get(request.match_info["id"])
        return web.json_response(self.public(job)) if job else web.json_response({"error": "unknown_call"}, status=404)

    @staticmethod
    def public(job: dict) -> dict:
        return {name: value for name, value in job.items() if name not in ("task", "reference")}

    async def call(self, request: web.Request) -> web.StreamResponse:
        self.check(request)
        if self.line_in_use:
            raise web.HTTPConflict()
        try:
            config = settings.load(self.config_path)
            key = settings.key(config)
            announcement(config)
        except (settings.ConfigError, LineError, ValueError, OSError) as exc:
            self.log(f"error: {exc}")
            raise web.HTTPServiceUnavailable() from None
        self.line_in_use = True
        try:
            ws = web.WebSocketResponse(heartbeat=10, max_msg_size=64 * 1024)
            await ws.prepare(request)
            if answered := await self.answered(ws):
                about, job = answered
                if job.get("profile"):
                    config, about = settings.load(self.config_path, job["profile"]), {**about, "profile": job["profile"]}
                await self.talk(ws, about, job, config, key)
            await ws.close()
            return ws
        finally:
            self.line_in_use = False

    async def answered(self, ws: web.WebSocketResponse) -> tuple[dict, dict] | None:
        """Nothing is sent to OpenAI, and nothing is recorded, before somebody picks up."""
        try:
            async with asyncio.timeout(ANSWER_SECONDS):
                message = await ws.receive()
            event = json.loads(message.data) if message.type == aiohttp.WSMsgType.TEXT else {}
        except (TimeoutError, ValueError):
            return None
        if not isinstance(event, dict) or event.get("type") != "answered":
            return None
        return {"direction": "incoming" if event.get("direction") == "incoming" else "outgoing",
                "number": str(event.get("number") or "")[:32]}, self.jobs.get(str(event.get("id")), {})

    async def talk(self, ws: web.WebSocketResponse, about: dict, job: dict, config: dict, key: str) -> None:
        line = PhoneLine(ws)
        job["state"] = "talking"
        receiving = asyncio.create_task(line.receive())
        try:
            self.log(f"{about['direction']} call")
            folder = await run_call(line, about["direction"], config, key, self.stop, self.log, about=about,
                                    ended=ws.close, task=job.get("task", ""), reference=job.get("reference", ""),
                                    language=job.get("language", ""), **self.urls)
            self.log(f"saved in {folder}")
            summary, details = folder / "summary.md", json.loads((folder / "call.json").read_text())
            self.finish(job, state="finished", folder=str(folder), summary=summary.read_text() if summary.exists() else "",
                       questions=details["questions"], seconds=details["seconds"])
        except (LiveError, LineError, OSError) as exc:
            self.log(f"error: {exc}")
            self.finish(job, state="failed", error="voice_failed")
        finally:
            receiving.cancel()
            await asyncio.gather(receiving, return_exceptions=True)


JOBS = 50
RESULT_SECONDS = 120


async def serve(config_path: Path, stop: asyncio.Event, log, **urls) -> None:
    place = settings.load(config_path)["server"]
    context, token, _ = identity(Path(place["folder"]).expanduser())
    app = web.Application()
    server = Server(config_path, token, stop, log, **urls)
    app.add_routes([web.get("/call", server.call), web.get("/control", server.control)])
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=70)
    local = web.Application()
    local.add_routes([web.post("/calls", server.start), web.get("/calls/{id}", server.report)])
    local_runner = web.AppRunner(local, access_log=None)
    await runner.setup()
    await local_runner.setup()
    socket_path = Path(place["folder"]).expanduser() / "control.sock"
    try:
        await web.UnixSite(local_runner, str(socket_path)).start()
        socket_path.chmod(0o600)
        await web.TCPSite(runner, place["host"], place["port"], ssl_context=context).start()
        log(f"waiting for calls on port {place['port']}")
        await stop.wait()
    finally:
        await server.hang_up_control()
        await local_runner.cleanup()
        await runner.cleanup()
        await asyncio.gather(*server.results)
