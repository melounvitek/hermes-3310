"""Private Asterisk ↔ Hermes 3310 broker. Run as a service, not in a Hermes gateway."""
import argparse
import asyncio
import contextlib
import hmac
import logging
import os
import time
import uuid
from pathlib import Path

from websockets.asyncio.server import serve
from websockets.exceptions import ConnectionClosed

from asterisk_io import (AUDIO, CALL_ID, DTMF, MAX_CALLS_PER_HOUR, RING_TIMEOUT_S, TAKE_TIMEOUT_S,
                         AudioSocket, taken, write_call_file)
from pbx_config import Config, load_config
from pbx_wire import OPTIONS

MENU_TIMEOUT_S = 10  # time to choose after the last prompt
KEYS = "Jednička Dvojka Trojka Čtyřka Pětka Šestka Sedmička Osmička Devítka".split()


def render_menus(config):
    """Render once before listening. Disjoint routes don't need Piper or NumPy on the PBX."""
    groups = {choices for choices in config.routes.values() if len(choices) > 1}
    if not groups:
        return {}
    try:
        from piper import PiperVoice
        from audio import to_call_rate

        voice = PiperVoice.load(config.menu_voice)
        if voice.config.espeak_voice != "cs":
            raise ValueError("Czech voice required")
        menus = {}
        for choices in groups:
            text = "Stiskněte číslo. " + " ".join(f"{key}: {config.labels[name]}." for key, name in zip(KEYS, choices))
            pcm = bytes(3200).join(to_call_rate(chunk.audio_int16_bytes, chunk.sample_rate)
                                   for chunk in voice.synthesize(text))
            if not any(pcm):
                raise ValueError("Empty menu")
            menus[choices] = pcm
        return menus
    except Exception as exc:
        raise ValueError("Cannot render the local PBX menu") from exc


async def play_menu(line, pcm):
    # Asterisk drops a quiet socket: keep sending 20 ms frames while waiting for a key.
    next_at = time.monotonic()
    offset = 0
    while True:
        await line.send_frame(AUDIO, pcm[offset:offset + 320].ljust(320, b"\x00"))
        offset += 320
        next_at = max(next_at + 0.02, time.monotonic())
        await asyncio.sleep(next_at - time.monotonic())


async def menu_key(line):
    while True:
        kind, payload = await line.read_frame()
        if kind != AUDIO:
            return payload if kind == DTMF else None


class Session:
    """Only this connection can send media to its calls. Reconnecting never resumes a call."""

    def __init__(self, pbx, name, ws):
        self.pbx, self.name, self.ws = pbx, name, ws
        self.calls = {}
        self.dialling = None

    async def run(self):
        try:
            await self.ws.send("ready")
            async for message in self.ws:
                if isinstance(message, bytes):
                    if len(message) != 337 or message[16] != AUDIO:
                        return
                    if line := self.calls.get(message[:16]):
                        try:
                            await asyncio.wait_for(line.send_frame(AUDIO, message[17:]), 1)
                        except OSError:
                            # A flushing close can wait forever on a stalled socket and strand bridge().
                            line.writer.transport.abort()
                    continue  # in-flight frames after a hangup are harmless
                command, _, params = message.partition(" ")
                identifier, _, number = params.partition(" ")
                call_id = uuid.UUID(identifier)
                if str(call_id) != identifier:
                    return
                if command == "end":
                    if line := self.calls.get(call_id.bytes):
                        line.close()
                elif command == "dial":
                    if (number != self.pbx.config.homes.get(self.name) or call_id.bytes in self.calls
                            or (self.dialling and not self.dialling.done()) or not self.pbx.reserve(self.name)):
                        await self.ws.send(f"denied {call_id}")
                    else:
                        self.dialling = asyncio.create_task(self.dial(call_id))
                else:
                    return
        finally:
            for line in self.calls.values():
                line.close()
            if self.dialling:
                self.dialling.cancel()
                await asyncio.gather(self.dialling, return_exceptions=True)

    async def dial(self, call_id):
        # Never put a tenant-supplied ID or destination into Asterisk's namespace.
        physical = uuid.uuid4()
        request = self.pbx.outgoing_dir / f"{physical}.call"
        self.pbx.pending[physical] = self, call_id
        try:
            write_call_file(request, str(physical), self.pbx.config.homes[self.name], self.pbx.config.caller_id)
            if not await taken(request, TAKE_TIMEOUT_S):
                await self.ws.send(f"denied {call_id}")
                return
            if physical not in self.pbx.pending:  # an immediate answer is itself an acknowledgement
                return
            await self.ws.send(f"ring {call_id}")
            deadline = time.monotonic() + RING_TIMEOUT_S
            while physical in self.pbx.pending and request.exists() and time.monotonic() < deadline:
                await asyncio.sleep(0.1)
            if physical in self.pbx.pending:
                await self.ws.send(f"missed {call_id}")
        except OSError:
            logging.error("PBX could not place the call")
            await self.ws.send(f"denied {call_id}")
        finally:
            if self.pbx.pending.pop(physical, None):
                with contextlib.suppress(OSError):
                    request.unlink(missing_ok=True)

    async def bridge(self, line, call_id, caller):
        key = call_id.bytes
        if key in self.calls:
            return
        self.calls[key] = line
        try:
            await self.ws.send(f"incoming {call_id} {caller}" if caller else f"answer {call_id}")
            while True:
                kind, payload = await line.read_frame()
                if kind not in (AUDIO, DTMF):
                    return
                await self.ws.send(key + bytes([kind]) + payload)
        finally:
            self.calls.pop(key)
            await self.ws.send(f"end {call_id}")


class PBX:
    def __init__(self, config: Config, phone: Path):
        self.config = config
        self.menus = render_menus(config)
        self.calls_dir, self.outgoing_dir = phone / "calls", phone / "outgoing"
        self.sessions, self.pending, self.placed = {}, {}, {}

    def reserve(self, name):
        now = time.monotonic()
        recent = [t for t in self.placed.get(name, []) if now - t < 3600]
        if len(recent) >= MAX_CALLS_PER_HOUR:
            return False
        self.placed[name] = [*recent, now]
        return True

    async def gateway(self, ws):
        if ws.request.path != "/phone" or ws.request.headers.get_all("Origin"):
            return
        try:
            auth = await asyncio.wait_for(ws.recv(), 5)
            if not isinstance(auth, str) or not auth.isascii():
                return
            command, name, token = auth.split(" ")
            expected = self.config.tokens.get(name)
            if command != "auth" or not expected or not hmac.compare_digest(token, expected) or name in self.sessions:
                return
            session = self.sessions[name] = Session(self, name, ws)
            try:
                await session.run()
            finally:
                del self.sessions[name]
        except (ConnectionClosed, ValueError, OSError):
            return

    async def select(self, line, caller):
        choices = self.config.matches(caller)
        if len(choices) < 2:
            return self.sessions.get(choices[0]) if choices else None

        # Keep offline slots. A replacement connection must not inherit an in-progress selection.
        slots = {str(i).encode(): self.sessions.get(name) for i, name in enumerate(choices, 1)}
        pcm = self.menus[choices]
        play = asyncio.create_task(play_menu(line, pcm))
        key = asyncio.create_task(menu_key(line))
        try:
            done, _ = await asyncio.wait({play, key}, timeout=len(pcm) / 16000 + MENU_TIMEOUT_S,
                                         return_when=asyncio.FIRST_COMPLETED)
            if key in done and play not in done:
                session = slots.get(key.result())
                if session and self.sessions.get(session.name) is session:
                    return session
        finally:
            play.cancel()
            key.cancel()
            await asyncio.gather(play, key, return_exceptions=True)

    async def asterisk(self, reader, writer):
        line = AudioSocket(reader, writer)
        try:
            kind, payload = await asyncio.wait_for(line.read_frame(), 5)
            if kind != CALL_ID or len(payload) != 16:
                return
            physical = uuid.UUID(bytes=payload)
            if pending := self.pending.pop(physical, None):
                session, call_id = pending
                await session.bridge(line, call_id, None)
            else:
                path = self.calls_dir / str(physical)
                caller = path.read_text().rstrip("\n")
                path.unlink()
                if session := await self.select(line, caller):
                    await session.bridge(line, physical, caller)
        except (asyncio.IncompleteReadError, ConnectionClosed, OSError, UnicodeError):
            return
        finally:
            line.close()

    @contextlib.asynccontextmanager
    async def listen(self):
        for path in (self.calls_dir, self.outgoing_dir):
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
            if path.stat().st_mode & 0o077:
                raise ValueError("PBX directories must be private")
        audio = await asyncio.start_server(self.asterisk, "127.0.0.1", self.config.audiosocket_port)
        async with audio, serve(self.gateway, self.config.bind, self.config.port, ssl=self.config.tls, **OPTIONS):
            yield

    async def run(self):
        async with self.listen():
            await asyncio.Future()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--check", action="store_true", help="validate configuration without listening")
    args = parser.parse_args()
    try:
        home = Path(os.environ.get("HERMES_HOME", ""))
        if not home.is_absolute():
            parser.error("set HERMES_HOME to a private absolute path")
        pbx = PBX(load_config(args.config), home / "phone")
        if not args.check:
            asyncio.run(pbx.run())
    except (ValueError, OSError):
        parser.error("check PBX configuration, menu voice and dependencies, secrets, TLS files, permissions and ports")


if __name__ == "__main__":
    main()
