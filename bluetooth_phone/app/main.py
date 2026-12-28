"""Bluetooth check, pairing, a test call and calls with the voice assistant, on top of the unmodified hfp-mcp daemon."""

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
from contextlib import asynccontextmanager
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
RING_SECONDS = 60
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
last_call: dict = {}
hang_up_now = asyncio.Event()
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


@asynccontextmanager
async def outgoing(number: str):
    """Rings the number and yields the address of the call's sound once somebody answers. Always hangs up at the end."""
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
            try:
                r = await tool(session, "dial", number=number)
                if not r.get("ok"):
                    log(f"dial: {r.get('error')!s:.200}")
                    raise Failure("failed")
                call = await answered()
                r = await tool(session, "acquire_audio_stream", call_id=call["id"], owner="mcp_client",
                               request_id=str(uuid.uuid4()))
                yield stream_url(r)
            finally:
                await hang_up(session)


async def answered() -> dict:
    """Waits until somebody picks up. The daemon's own dial_and_wait does not notice a declined call."""
    start, ringing = time.monotonic(), False
    while (waited := time.monotonic() - start) < RING_SECONDS:
        if hang_up_now.is_set():
            raise Failure("stopped")
        call = (await daemon_state() or {}).get("call", {})
        if call.get("state") == "active":
            return call
        ringing = ringing or call.get("state") in ("dialing", "ringing")
        if call.get("state") == "idle" and (ringing or waited > 10):
            raise Failure("call_ended")
        await asyncio.sleep(0.3)
    raise Failure("no_answer")


async def hang_up(session: ClientSession) -> None:
    """A call left open costs money, so when the daemon does not confirm the end, it is restarted, which drops the call."""
    try:
        async with asyncio.timeout(15):
            await tool(session, "hangup")
            for _ in range(10):
                state = await daemon_state()
                if state and state.get("call", {}).get("state") == "idle":
                    return
                await asyncio.sleep(0.5)
    except Exception as exc:
        log(f"hang up: {type(exc).__name__}")
    log("the call did not end, restarting the phone service")
    await start_daemon()


async def test_call(number: str) -> dict:
    """Echoes what the other side says. No audio is kept."""
    async with outgoing(number) as url, Trace() as trace:
        before = await traffic()
        try:
            return await measure(url)
        finally:
            await asyncio.sleep(1)
            log(f"trace: {trace.count} messages; before {before}; after {await traffic()}")
            global last_trace
            last_trace = trace.lines[:]


@asynccontextmanager
async def voice_link(path: str = "/call"):
    """The encrypted connection to the voice program on the computer, recognised by its certificate."""
    address, code = options().get("voice_address"), options().get("voice_code") or ""
    if not address or not code:
        raise Failure("voice_not_set")
    token, _, fingerprint = code.strip().partition(".")
    try:
        pinned = aiohttp.Fingerprint(bytes.fromhex(fingerprint))
    except ValueError:
        raise Failure("voice_code") from None
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None)) as http:
        try:
            async with asyncio.timeout(8):
                ws = await http.ws_connect(f"https://{address}{path}", ssl=pinned, heartbeat=10,
                                           headers={"Authorization": f"Bearer {token}"})
        except aiohttp.ServerFingerprintMismatch:
            raise Failure("voice_code") from None
        except aiohttp.WSServerHandshakeError as exc:
            raise Failure({401: "voice_code", 409: "voice_busy"}.get(exc.status, "voice_not_ready")) from None
        except (aiohttp.ClientError, OSError) as exc:
            log(f"voice program: {type(exc).__name__}")
            raise Failure("voice_unreachable") from None
        try:
            yield ws
        finally:
            await ws.close()


class Pace:
    """Keeps the sound on its way to the phone near real time.

    The phone plays at a fixed speed. After a pause in the network, sound arrives in a burst that would stay queued and
    delay every later answer, so quiet parts of the surplus are dropped. After running dry, a short silence is added as reserve.
    """

    RESERVE, QUIET_LIMIT, LIMIT, QUIET = 0.06, 0.3, 1.2, 60

    def __init__(self):
        self.until = 0.0
        self.dropped = self.dry = 0

    def feed(self, pcm: bytes, now: float) -> bytes:
        if self.until < now:
            self.dry += 1
            self.until = now
            pcm = bytes(int(self.RESERVE * RATE) * 2) + pcm
        ahead = self.until - now
        if ahead > self.LIMIT or ahead > self.QUIET_LIMIT and level(pcm) < self.QUIET:
            self.dropped += 1
            return b""
        self.until += len(pcm) / 2 / RATE
        return pcm


async def assistant_call(number: str, call_id: str | None = None) -> dict:
    """The voice program must be reachable before anybody's phone rings."""
    async with voice_link() as voice, outgoing(number) as url:
        await voice.send_json({"type": "answered", "direction": "outgoing", "number": number, "id": call_id})
        return await relay(url, voice)


async def relay(url: str, voice) -> dict:
    """Moves sound both ways until one side, the time limit, a lost link or the button ends the call."""
    pace, start = Pace(), time.monotonic()
    last = {"phone": start, "voice": start}
    received = {"phone": 0, "voice": 0}

    async def copy(name: str, source, send) -> None:
        async for message in source:
            if message.type != aiohttp.WSMsgType.BINARY:
                continue
            last[name] = time.monotonic()
            received[name] += len(message.data)
            await send(message.data)

    async def to_phone(pcm: bytes) -> None:
        if pcm := pace.feed(pcm, time.monotonic()):
            await phone.send_bytes(pcm)

    async def watch() -> str:
        """Notices what the sockets do not report: a call that is over, or a side that went silent for good."""
        while True:
            await asyncio.sleep(1)
            now = time.monotonic()
            if now - start > (options().get("max_call_minutes") or 15) * 60:
                return "time_limit"
            if now - last["phone"] > 5:
                return "link_lost"
            if now - last["voice"] > 20:
                return "voice_lost"
            if (await daemon_state() or {}).get("call", {}).get("state") == "idle":
                return "call_ended"

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None)) as http, \
            http.ws_connect(url, headers=auth()) as phone:
        tasks = {asyncio.create_task(copy("phone", phone, voice.send_bytes)): "call_ended",
                 asyncio.create_task(copy("voice", voice, to_phone)): "voice_ended",
                 asyncio.create_task(hang_up_now.wait()): "stopped", asyncio.create_task(watch()): ""}
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        ended = next(iter(done))
        error = ended.exception()
        if error:
            log(f"call: {type(error).__name__}")
        reason = tasks[ended] or ("failed" if error else ended.result())
    return {"seconds": round(received["phone"] / 2 / RATE, 1), "ended_by": reason,
            "refilled": pace.dry, "dropped": pace.dropped}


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
                              "call": state.get("call", {}).get("state"), "test": last_test, "assistant": last_call,
                              "voice": bool(options().get("voice_address")), "log": log_lines[-60:]})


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


def wanted_number(body: dict) -> str:
    number = re.sub(r"[ .\-]", "", str(body.get("number", "")))
    if not NUMBER.match(number) or not (number.startswith("+") or options().get("country")):
        raise Failure("bad_number")
    return number


async def do_test(body: dict):
    global last_test
    number = wanted_number(body)
    hang_up_now.clear()
    last_test = {}
    last_test = await test_call(number)
    log(f"test call: {json.dumps(last_test)}")
    return last_test


async def do_call(body: dict, call_id: str | None = None):
    global last_call
    number = wanted_number(body)
    hang_up_now.clear()
    last_call = {}
    last_call = await assistant_call(number, call_id)
    log(f"assistant call: {json.dumps(last_call)}")
    return last_call


async def dial_for(voice, event: dict) -> None:
    """A call that was started on the computer with the voice program."""
    call_id, error = event.get("id"), None
    if busy.locked():
        error = "busy"
    else:
        async with busy:
            try:
                await voice.send_json({"type": "dialing", "id": call_id})
                await do_call({"number": event.get("number")}, call_id)
            except Exception as exc:
                error = failure_key(exc)
    if not voice.closed:
        await voice.send_json({"type": "finished", "id": call_id, "error": error})


async def follow_voice_program() -> None:
    """The connection goes from here to the computer, so that the computer needs no way into Home Assistant."""
    said, calls = None, set()
    while True:
        try:
            async with voice_link("/control") as voice:
                log("connected to the voice program")
                said = None
                async for message in voice:
                    event = json.loads(message.data) if message.type == aiohttp.WSMsgType.TEXT else {}
                    if event.get("type") == "dial":
                        calls.add(task := asyncio.create_task(dial_for(voice, event)))
                        task.add_done_callback(calls.discard)
            log("lost the voice program")
        except Failure as exc:
            if str(exc) != said:
                said = str(exc)
                log(f"voice program: {said}")
            if said == "voice_not_set":
                return
        except (ValueError, AttributeError, aiohttp.ClientError, ConnectionError) as exc:
            log(f"voice program: {type(exc).__name__}")
        await asyncio.sleep(10)


async def do_voice_check(_: dict):
    async with voice_link():
        return True


async def stop_call(_: web.Request) -> web.Response:
    hang_up_now.set()
    return web.json_response({"result": True})


async def on_start(app: web.Application) -> None:
    save(token=load().get("token") or secrets.token_urlsafe(48))
    app["boot"] = asyncio.create_task(boot())
    app["reconnect"] = asyncio.create_task(keep_connected())
    app["voice"] = asyncio.create_task(follow_voice_program())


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
    tasks = [app[name] for name in ("boot", "reconnect", "voice")]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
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
                    web.post("/pair", action(do_pair)), web.post("/test", action(do_test)),
                    web.post("/voice", action(do_voice_check)), web.post("/call", action(do_call)),
                    web.post("/hangup", stop_call)])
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
