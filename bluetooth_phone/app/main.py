"""Bluetooth check, pairing and a test call, on top of the unmodified hfp-mcp daemon."""

import array
import asyncio
import json
import math
import os
import re
import secrets
import signal
import socket
import time
import uuid
from pathlib import Path

import aiohttp
from aiohttp import web
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client

DATA = Path(os.environ.get("DATA_DIR", "/data"))
SUPERVISOR = "supervisor"
RATE = 8000
FRAME = 320  # 20 ms, 8 kHz s16le mono
WELCOME = bytes(RATE) + (Path(__file__).parent / "welcome.pcm").read_bytes()  # half a second to lift the phone
LISTEN_SECONDS = 6
SPEECH_LEVEL = 150  # loudest 200 ms; an open line without speech stays near 30
HFP_AG = "0000111f"
NUMBER = re.compile(r"^\+?[0-9]{3,15}$")

STATE = DATA / "state.json"
OPTIONS = DATA / "options.json"
log_lines: list[str] = []
daemon: asyncio.subprocess.Process | None = None
busy = asyncio.Lock()
last_test: dict = {}
last_trace: list[str] = []
daemon_url = ""
visible_name = ""
ingress_peers: set[str] = set()


class Failure(Exception):
    """The message is a key that the page translates."""


def log(text: str) -> None:
    text = re.sub(r"token=[\w-]+", "token=…", text)
    log_lines.append(f"{time.strftime('%H:%M:%S')}  {text}")
    del log_lines[:-200]
    print(text, flush=True)


def load() -> dict:
    return json.loads(STATE.read_text()) if STATE.exists() else {}


def options() -> dict:
    return json.loads(OPTIONS.read_text()) if OPTIONS.exists() else {}


def adapter() -> str:
    return options().get("adapter") or "hci0"


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def save(**changes) -> dict:
    state = {**load(), **changes}
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state))
    tmp.chmod(0o600)
    tmp.replace(STATE)
    return state


async def run(*cmd: str, timeout: float = 15) -> tuple[int, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return 124, "timeout"
    return proc.returncode, out.decode(errors="replace").strip()


def reply_bytes(output: str) -> list[int]:
    """Parameters of the HCI Command Complete event printed by hcitool cmd."""
    event = output.split("> HCI Event", 1)
    if len(event) < 2:
        return []
    return [int(x, 16) for line in event[1].splitlines()[1:] for x in line.split()]


async def sco_routing() -> list[int]:
    _, out = await run("hcitool", "-i", adapter(), "cmd", "0x3f", "0x1d")
    data = reply_bytes(out)
    return data[4:9] if len(data) >= 9 and data[3] == 0 else []


async def route_sco_to_host() -> tuple[bool, str]:
    """Raspberry Pi OS does this in bthelper; Home Assistant OS does not, and call audio then goes to unused PCM pins."""
    _, info = await run("hciconfig", "-a", adapter())
    if "BD Address" not in info:
        return False, "adapter not found"
    if "Bus: UART" not in info or "Broadcom" not in info and "Cypress" not in info:
        return True, "not needed for this adapter"
    before = await sco_routing()
    if before[:1] != [1]:
        await run("hcitool", "-i", adapter(), "cmd", "0x3f", "0x1c", "0x01", "0x02", "0x00", "0x01", "0x01")
    after = await sco_routing()
    return after[:1] == [1], f"before {before or '?'}, now {after or '?'}"


async def daemon_state() -> dict | None:
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4)) as http:
            async with http.get(f"{daemon_url}/v1/state", headers=auth()) as r:
                return await r.json() if r.status == 200 else None
    except (aiohttp.ClientError, asyncio.TimeoutError):
        return None


def auth() -> dict:
    return {"Authorization": f"Bearer {load()['token']}"}


async def adapter_address() -> str | None:
    _, out = await run("hciconfig", adapter())
    found = re.search(r"BD Address: ([0-9A-F:]{17})", out)
    return found.group(1) if found else None


async def bluetoothctl(*command: str) -> str:
    """One command on the chosen adapter; bluetoothctl alone acts on the default one."""
    address = await adapter_address()
    script = (f"select {address}\n" if address else "") + " ".join(command) + "\n"
    proc = await asyncio.create_subprocess_exec(
        "bluetoothctl", stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    proc.stdin.write(script.encode())
    await proc.stdin.drain()
    await asyncio.sleep(0.7)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(b"quit\n"), 10)
    except asyncio.TimeoutError:
        proc.kill()
        out, _ = await proc.communicate()
    return re.sub(r"\x1b\[[0-9;]*[A-Za-z]|[\x01\x02\r]", "", out.decode(errors="replace"))


async def device_name() -> str:
    found = re.search(r"^\s*Alias: (.+)$", await bluetoothctl("show"), re.M)
    return found.group(1).strip() if found else ""


async def apply_device_name() -> None:
    global visible_name
    wanted = (options().get("device_name") or "").strip()
    if wanted and wanted != await device_name():
        await bluetoothctl("system-alias", f'"{wanted}"')
    visible_name = await device_name()
    log(f"visible to phones as: {visible_name or 'unknown'}")


async def start_daemon() -> bool:
    global daemon, daemon_url
    await stop_daemon()
    state, port = load(), free_port()
    daemon_url = f"http://127.0.0.1:{port}"
    address = await adapter_address()
    runtime = Path("/run/hfp")
    runtime.mkdir(mode=0o700, parents=True, exist_ok=True)
    env = {**os.environ, "HFP_MCP_BEARER_TOKEN": state["token"], "XDG_RUNTIME_DIR": str(runtime),
           "XDG_STATE_HOME": str(DATA / "state"), "HOME": str(DATA), "HFP_FULL_TRANSCRIPTS": "false", "PYTHONUNBUFFERED": "1"}
    env.pop("SUPERVISOR_TOKEN", None)
    for name, value in (("HFP_PHONE_ADDRESS", state.get("phone")), ("HFP_ADAPTER_ADDRESS", address),
                        ("HFP_PHONE_SELF_NUMBER", options().get("sim_number")),
                        ("HFP_DEFAULT_REGION", options().get("country"))):
        if value:
            env[name] = value
    daemon = await asyncio.create_subprocess_exec(
        "/opt/venv/bin/hfp-mcp-server", "--transport", "streamable-http", "--host", "127.0.0.1", "--port", str(port),
        env=env, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    asyncio.create_task(pump(daemon))
    for _ in range(40):
        if daemon.returncode is not None:
            return False
        if await daemon_state():
            return True
        await asyncio.sleep(0.5)
    return False


async def pump(proc: asyncio.subprocess.Process) -> None:
    async for line in proc.stdout:
        log("daemon: " + line.decode(errors="replace").rstrip()[:300])
    log(f"daemon stopped (code {await proc.wait()})")


async def stop_daemon() -> None:
    global daemon
    if daemon and daemon.returncode is None:
        daemon.terminate()
        try:
            await asyncio.wait_for(daemon.wait(), 15)
        except asyncio.TimeoutError:
            daemon.kill()
            await daemon.wait()
    daemon = None


async def tool(session: ClientSession, name: str, **arguments) -> dict:
    result = await session.call_tool(name, arguments)
    text = "".join(getattr(c, "text", "") for c in result.content)
    data = result.structuredContent or (json.loads(text) if text.startswith("{") else {"ok": False, "error": text})
    return data.get("result", data) if set(data) == {"result"} else data


async def checks() -> list[dict]:
    rows = []

    def row(check: str, ok: bool, detail: str) -> None:
        rows.append({"check": check, "ok": ok, "detail": detail})

    address = await adapter_address()
    row("adapter", bool(address), f"{adapter()} {address or ''}".strip())
    shown = await bluetoothctl("show") if address else ""
    row("powered", "Powered: yes" in shown, "")
    routed, detail = await route_sco_to_host() if address else (False, "")
    row("sco", routed, detail)
    state = await daemon_state()
    row("daemon", bool(state), "")
    row("handsfree", "0000111e" in shown.lower(), "")
    row("phone", bool(state) and state["connection"]["state"] == "connected", load().get("phone") or "")
    return rows


async def paired_phones() -> set[str]:
    return set(re.findall(r"Device ([0-9A-F:]{17})", await bluetoothctl("devices", "Paired")))


async def pair(seconds: int = 180) -> str:
    """Same steps as `hfp-mcp enroll`, which needs systemd."""
    from hfp_mcp.enrollment import close_gate, open_gate
    os.environ["XDG_RUNTIME_DIR"] = "/run/hfp"
    previous, before = load().get("phone"), await paired_phones()
    save(phone=None)
    found = None
    try:
        if not await start_daemon():
            raise Failure("daemon_down")
        open_gate(seconds)
        for command in (("power", "on"), ("pairable", "on"), ("discoverable", "on")):
            await bluetoothctl(*command)
        log(f"pairing open for {seconds} s")
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline and not found:
            for address in await paired_phones():
                info = await bluetoothctl("info", address)
                if HFP_AG in info.lower() and (address not in before or "Connected: yes" in info):
                    found = address
                    break
            await asyncio.sleep(1)
    finally:
        close_gate()
        for command in ("discoverable", "pairable"):
            await bluetoothctl(command, "off")
        if found:
            await bluetoothctl("trust", found)
        save(phone=found or previous)
        await start_daemon()
    if not found:
        raise Failure("pairing_timeout")
    log("phone paired")
    return found


def level(pcm: bytes) -> float:
    samples = array.array("h", pcm[: len(pcm) // 2 * 2])
    return round(math.sqrt(sum(s * s for s in samples) / len(samples)), 1) if samples else 0.0


def tone(seconds: float) -> bytes:
    return array.array("h", (int(5000 * math.sin(2 * math.pi * 440 * n / RATE))
                             for n in range(int(RATE * seconds)))).tobytes()


class Trace:
    """Names of the messages between the host and the Bluetooth chip; never audio, numbers or addresses."""

    HEADER = re.compile(r"^[<>@=] .*?(?= {2,}|$)")
    DETAIL = re.compile(r"^ {8}(Status|Reason|Mode|Role|Interval|Code|Air mode|Link type|Packet type|"
                        r"Transmission interval|Retransmission window|RX packet length|TX packet length): [^#]*$")

    def __init__(self):
        self.lines: list[str] = []
        self.count = 0
        self.proc = None

    async def __aenter__(self):
        try:
            self.proc = await asyncio.create_subprocess_exec(
                "stdbuf", "-oL", "btmon", "-t", stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
            self.reader = asyncio.create_task(self.read())
        except OSError as exc:
            log(f"trace unavailable: {exc}")
        return self

    async def read(self) -> None:
        async for raw in self.proc.stdout:
            self.add(re.sub(r"\x1b\[[0-9;]*m", "", raw.decode(errors="replace")).rstrip())

    def add(self, line: str) -> None:
        header, stamp = self.HEADER.match(line), re.search(r"(\d\d:\d\d:\d\d\.\d+)$", line)
        if header:
            self.count += 1
            name = re.sub(r"([0-9A-F]{2}:){5}[0-9A-F]{2}", "…", header.group(0).split(" {")[0])
            self.lines.append(f"{stamp.group(1) if stamp else ''} {name}")
        elif self.DETAIL.match(line):
            self.lines.append("    " + line.strip())
        del self.lines[:-400]

    async def __aexit__(self, *_):
        if self.proc:
            if self.proc.returncode is None:
                self.proc.terminate()
            await self.proc.wait()
            await asyncio.gather(self.reader, return_exceptions=True)


async def traffic() -> str:
    _, out = await run("hciconfig", adapter())
    return " ".join(re.findall(r"[RT]X bytes:\d+|sco:\d+|errors:\d+", out))


def stream_url(reply: dict) -> str:
    url = (reply.get("result") or {}).get("stream_url")
    if not reply.get("ok") or not url:
        log(f"audio: {str(reply.get('error'))[:300]}")
        raise Failure("no_audio")
    return url


def failure_key(exc: BaseException) -> str:
    """The MCP client wraps errors raised inside a session in exception groups."""
    while isinstance(exc, BaseExceptionGroup) and len(exc.exceptions) == 1:
        exc = exc.exceptions[0]
    log(f"error: {type(exc).__name__}: {exc}")
    return str(exc) if isinstance(exc, Failure) else "failed"


async def test_call(number: str) -> dict:
    """Rings the number and echoes what the other side says. No audio is kept."""
    phone = load().get("phone")
    if not phone:
        raise Failure("not_paired")
    async with streamablehttp_client(f"{daemon_url}/mcp", headers=auth()) as (read, write, _):
        async with ClientSession(read, write) as session:
            await session.initialize()
            state = await daemon_state()
            if not state or state["connection"]["state"] != "connected":
                r = await tool(session, "connect_and_wait", address=phone, timeout_seconds=20)
                if not r.get("ok"):
                    log(f"connect: {json.dumps(r)[:300]}")
                    raise Failure("not_connected")
            r = await tool(session, "dial_and_wait", number=number, timeout_seconds=45)
            log(f"dial: ok={r.get('ok')} {(r.get('error') or '')!s:.200}")
            try:
                for _ in range(60):
                    call = (await daemon_state() or {}).get("call", {})
                    if call.get("state") == "active":
                        break
                    if call.get("state") == "idle":
                        raise Failure("call_ended")
                    await asyncio.sleep(0.5)
                else:
                    raise Failure("no_answer")
                r = await tool(session, "acquire_audio_stream", call_id=call["id"], owner="mcp_client",
                               request_id=str(uuid.uuid4()))
                url = stream_url(r)
                async with Trace() as trace:
                    before = await traffic()
                    try:
                        return await measure(url)
                    finally:
                        await asyncio.sleep(1)
                        log(f"trace: {trace.count} messages; before {before}; after {await traffic()}")
                        global last_trace
                        last_trace = trace.lines[:]
            finally:
                await tool(session, "hangup")


async def measure(url: str) -> dict:
    """Spoken message and tone, then listen, then play the caller's own words back."""
    heard, gaps, last = bytearray(), 0, None
    intro = WELCOME + tone(0.4)
    listen_from = len(intro) / 2 / RATE + 0.2
    listen_to = listen_from + LISTEN_SECONDS
    async with aiohttp.ClientSession() as http, http.ws_connect(url, headers=auth()) as ws:
        start = time.monotonic()

        async def send(sound: bytes) -> None:
            begun = time.monotonic()
            for i in range(0, len(sound), FRAME):
                await ws.send_bytes(sound[i:i + FRAME])
                await asyncio.sleep(max(0.0, begun + (i // FRAME + 1) * 0.02 - time.monotonic()))

        async def play() -> None:
            await send(intro)
            await asyncio.sleep(max(0.0, start + listen_to - time.monotonic()))
            await send(tone(0.3) + spoken())

        def spoken() -> bytes:
            return bytes(heard[int(listen_from * RATE) * 2:int(listen_to * RATE) * 2])

        player = asyncio.create_task(play())
        end = start + listen_to + LISTEN_SECONDS + 1.3
        while (left := end - time.monotonic()) > 0:
            try:
                message = await ws.receive(timeout=left)
            except asyncio.TimeoutError:
                break
            if message.type != aiohttp.WSMsgType.BINARY:
                if message.type in (aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                    break
                continue
            now = time.monotonic()
            gaps += last is not None and now - last > 0.1
            last = now
            heard += message.data
        player.cancel()
        await asyncio.gather(player, return_exceptions=True)
    if time.monotonic() < end - 0.5:
        log(f"audio stopped after {len(heard) / 2 / RATE:.1f} s")
        raise Failure("link_lost")
    voice, step = spoken(), RATE // 5 * 2
    loudest = max((level(voice[i:i + step]) for i in range(0, len(voice), step)), default=0.0)
    return {"seconds": round(len(heard) / 2 / RATE, 1), "gaps": gaps, "level": loudest, "ok": loudest >= SPEECH_LEVEL}


@web.middleware
async def only_ingress(request: web.Request, handler):
    if request.remote not in ingress_peers:
        raise web.HTTPForbidden()
    if request.method == "POST" and request.headers.get("X-Requested-By") != "panel":
        raise web.HTTPForbidden()
    return await handler(request)


async def page(_: web.Request) -> web.Response:
    return web.Response(text=(Path(__file__).parent / "index.html").read_text(), content_type="text/html")


async def trace_page(_: web.Request) -> web.Response:
    return web.Response(text="\n".join(last_trace) or "-")


async def status(_: web.Request) -> web.Response:
    state = await daemon_state() or {}
    return web.json_response({"busy": busy.locked(), "name": visible_name, "phone": load().get("phone"),
                              "connection": state.get("connection", {}).get("state"),
                              "call": state.get("call", {}).get("state"), "test": last_test, "log": log_lines[-60:]})


def action(work):
    async def handler(request: web.Request) -> web.Response:
        if busy.locked():
            return web.json_response({"error": "busy"}, status=409)
        async with busy:
            try:
                return web.json_response({"result": await work(await request.json())})
            except Exception as exc:
                return web.json_response({"error": failure_key(exc)}, status=500)
    return handler


async def do_checks(_: dict):
    return await checks()


async def do_pair(_: dict):
    return await pair()


async def do_test(body: dict):
    global last_test
    number = re.sub(r"[ .\-]", "", str(body.get("number", "")))
    if not NUMBER.match(number) or not (number.startswith("+") or options().get("country")):
        raise Failure("bad_number")
    last_test = {}
    last_test = await test_call(number)
    log(f"test call: {json.dumps(last_test)}")
    return last_test


async def on_start(app: web.Application) -> None:
    save(token=load().get("token") or secrets.token_urlsafe(48))
    app["boot"] = asyncio.create_task(boot())
    app["reconnect"] = asyncio.create_task(keep_connected())


async def boot() -> None:
    async with busy:
        log("call audio routing: " + (await route_sco_to_host())[1])
        await apply_device_name()
        log("phone service started" if await start_daemon() else "phone service did NOT start")


async def keep_connected() -> None:
    """The phone does not always return by itself after the link drops."""
    while True:
        await asyncio.sleep(30)
        phone, state = load().get("phone"), await daemon_state()
        if busy.locked() or not phone or not state or state["connection"]["state"] != "disconnected":
            continue
        try:
            async with streamablehttp_client(f"{daemon_url}/mcp", headers=auth()) as (read, write, _):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    r = await tool(session, "connect_and_wait", address=phone, timeout_seconds=15)
                    log("phone reconnected" if r.get("ok") else "phone not in reach")
        except Exception as exc:
            log(f"reconnect: {type(exc).__name__}")


async def on_stop(app: web.Application) -> None:
    for task in (app["boot"], app["reconnect"]):
        task.cancel()
    await asyncio.gather(app["boot"], app["reconnect"], return_exceptions=True)
    await stop_daemon()


async def ingress_address() -> tuple[str, int]:
    """Supervisor tells this app where to listen and is the only peer allowed in."""
    headers = {"Authorization": f"Bearer {os.environ['SUPERVISOR_TOKEN']}"}
    async with aiohttp.ClientSession(raise_for_status=True) as http:
        async with http.get(f"http://{SUPERVISOR}/addons/self/info", headers=headers) as r:
            info = (await r.json())["data"]
    ingress_peers.update(a[4][0] for a in socket.getaddrinfo(SUPERVISOR, None, socket.AF_INET))
    return info["ip_address"], info["ingress_port"]


async def application() -> web.Application:
    app = web.Application(middlewares=[only_ingress])
    app.add_routes([web.get("/", page), web.get("/status", status), web.get("/trace", trace_page),
                    web.post("/check", action(do_checks)),
                    web.post("/pair", action(do_pair)), web.post("/test", action(do_test))])
    app.on_startup.append(on_start)
    app.on_cleanup.append(on_stop)
    return app


async def main() -> None:
    host, port = await ingress_address()
    runner = web.AppRunner(await application())
    await runner.setup()
    await web.TCPSite(runner, host, port).start()
    stopped = asyncio.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        asyncio.get_running_loop().add_signal_handler(sig, stopped.set)
    await stopped.wait()
    await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
