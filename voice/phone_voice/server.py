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
from .audio import FRAME
from .call import run_call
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

    async def call(self, request: web.Request) -> web.StreamResponse:
        sent = request.headers.get("Authorization", "").removeprefix("Bearer ")
        if not hmac.compare_digest(sent.encode(), self.token.encode()):
            self.log(f"refused a connection from {request.remote}: wrong link code")
            raise web.HTTPUnauthorized()
        if self.line_in_use:
            raise web.HTTPConflict()
        try:
            config = settings.load(self.config_path)
            key = settings.key(config)
        except (settings.ConfigError, ValueError, OSError) as exc:
            self.log(f"error: {exc}")
            raise web.HTTPServiceUnavailable() from None
        self.line_in_use = True
        try:
            ws = web.WebSocketResponse(heartbeat=10, max_msg_size=64 * 1024)
            await ws.prepare(request)
            if about := await self.answered(ws):
                await self.talk(ws, about, config, key)
            await ws.close()
            return ws
        finally:
            self.line_in_use = False

    async def answered(self, ws: web.WebSocketResponse) -> dict | None:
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
                "number": str(event.get("number") or "")[:32]}

    async def talk(self, ws: web.WebSocketResponse, about: dict, config: dict, key: str) -> None:
        line = PhoneLine(ws)
        receiving = asyncio.create_task(line.receive())
        try:
            self.log(f"{about['direction']} call")
            folder = await run_call(line, about["direction"], config, key, self.stop, self.log, about=about,
                                    ended=ws.close, **self.urls)
            self.log(f"saved in {folder}")
        except (LiveError, LineError, OSError) as exc:
            self.log(f"error: {exc}")
        finally:
            receiving.cancel()
            await asyncio.gather(receiving, return_exceptions=True)


async def serve(config_path: Path, stop: asyncio.Event, log, **urls) -> None:
    place = settings.load(config_path)["server"]
    context, token, _ = identity(Path(place["folder"]).expanduser())
    app = web.Application()
    app.add_routes([web.get("/call", Server(config_path, token, stop, log, **urls).call)])
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=70)
    await runner.setup()
    try:
        await web.TCPSite(runner, place["host"], place["port"], ssl_context=context).start()
        log(f"waiting for calls on port {place['port']}")
        await stop.wait()
    finally:
        await runner.cleanup()
