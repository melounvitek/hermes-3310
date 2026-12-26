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
                choices = self.config.matches(caller)
                if len(choices) == 1 and (session := self.sessions.get(choices[0])):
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
        parser.error("check PBX configuration, secrets, TLS files, directory permissions and ports")


if __name__ == "__main__":
    main()
