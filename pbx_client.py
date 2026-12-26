"""Outbound-only shared PBX transport. Imported only in remote mode."""
import asyncio
import contextlib
import logging
import ssl
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import websockets
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from .asterisk_io import AUDIO, CALL_ID, DTMF, HANGUP, TAKE_TIMEOUT_S
from .pbx_config import INSTANCE, TOKEN
from .pbx_wire import OPTIONS

logger = logging.getLogger(__name__)


class DirectConnection(connect):
    # Never follow a redirect with the instance's credential, even to another valid TLS host.
    def process_redirect(self, exc):
        return exc


class RemoteLine:
    def __init__(self, ws, call_id):
        self.ws, self.call_id = ws, call_id
        self.frames = asyncio.Queue(maxsize=256)
        self.frames.put_nowait((CALL_ID, call_id.bytes))
        self.closed = False

    async def read_frame(self):
        return await self.frames.get()

    async def send_frame(self, kind, payload=b""):
        if kind == HANGUP:
            self.close()
        elif not self.closed:
            try:
                await self.ws.send(self.call_id.bytes + bytes([kind]) + payload)
            except WebSocketException:
                raise ConnectionError from None

    def close(self):
        self.closed = True


class RemotePBX:
    def __init__(self, url, instance, token, ca_file, on_call, on_missed):
        uri = urlsplit(url)
        if (uri.scheme != "wss" or not uri.hostname or uri.port == 0 or uri.username is not None
                or uri.path != "/phone" or uri.query or uri.fragment or not INSTANCE.fullmatch(instance)
                or not TOKEN.fullmatch(token) or (ca_file and not Path(ca_file).is_absolute())):
            raise ValueError("Invalid remote PBX settings")
        self.tls = ssl.create_default_context(cafile=ca_file or None)
        self.tls.hostname_checks_common_name = False  # require a matching subjectAltName
        self.url, self.instance, self.token = url, instance, token
        self.on_call, self.on_missed = on_call, on_missed
        self.ws = self.request = self.ack = None
        self.lines = {}

    async def dial(self, call_id, number):
        ws = self.ws
        if ws is None:
            return False
        self.request = call_id
        self.ack = asyncio.get_running_loop().create_future()
        try:
            await ws.send(f"dial {call_id} {number}")
            return await asyncio.wait_for(self.ack, TAKE_TIMEOUT_S + 5)
        except (WebSocketException, OSError):
            await ws.close()
            return False

    async def run(self):
        # websockets 15 added automatic proxy discovery. This is a private, direct connection.
        options = dict(OPTIONS)
        if int(websockets.__version__.split(".")[0]) >= 15:
            options["proxy"] = None
        delay = 1
        while True:
            try:
                async with DirectConnection(self.url, ssl=self.tls, **options) as ws:
                    await ws.send(f"auth {self.instance} {self.token}")
                    if await asyncio.wait_for(ws.recv(), 5) != "ready":
                        raise ValueError
                    delay = 1
                    self.ws = ws
                    logger.info("phone: connected to shared PBX")
                    try:
                        async for message in ws:
                            self.receive(message)
                    finally:
                        self.ws = None
                        if self.ack and not self.ack.done():
                            self.ack.set_result(False)
                        tasks = [task for _, task in self.lines.values()]
                        for task in tasks:
                            task.cancel()
                        await asyncio.gather(*tasks, return_exceptions=True)
                        self.lines.clear()
                        if self.ack and not self.ack.cancelled() and self.ack.result():
                            self.on_missed()  # only after the PBX accepted the request
                        self.request = None
            except (OSError, ValueError, WebSocketException, asyncio.QueueFull):
                pass  # never log handshake details, credentials or frames
            logger.warning("phone: shared PBX disconnected; retrying in %ds", delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 30)

    def receive(self, message):
        if isinstance(message, bytes):
            if len(message) < 18 or message[16] not in (AUDIO, DTMF):
                raise ValueError
            if entry := self.lines.get(message[:16]):
                entry[0].frames.put_nowait((message[16], message[17:]))
            return
        command, _, params = message.partition(" ")
        identifier, _, caller = params.partition(" ")
        call_id = uuid.UUID(identifier)
        if command == "end":
            if entry := self.lines.get(call_id.bytes):
                entry[0].frames.put_nowait((HANGUP, b""))
            return
        if command in ("denied", "ring", "answer", "missed"):
            if identifier != self.request:
                raise ValueError
            if not self.ack.done():
                self.ack.set_result(command in ("ring", "answer"))
            if command != "ring":
                self.request = None
            if command == "missed":
                self.on_missed()
            if command != "answer":
                return
        elif command != "incoming" or not caller:
            raise ValueError
        if call_id.bytes in self.lines:
            raise ValueError
        line = RemoteLine(self.ws, call_id)
        self.lines[call_id.bytes] = line, asyncio.create_task(self.call(line, caller))

    async def call(self, line, caller):
        try:
            await self.on_call(line, caller)
        finally:
            self.lines.pop(line.call_id.bytes, None)
            with contextlib.suppress(WebSocketException):
                await line.ws.send(f"end {line.call_id}")
