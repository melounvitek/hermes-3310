"""One warm, local TinyASR worker for spoken PINs. Never use Hermes's configured STT command here."""
import asyncio
import base64
import json
from pathlib import Path

ASSETS = Path("/usr/local/lib/tinyasr")
WORKER = Path(__file__).with_name("tinyasr.mjs")
TIMEOUT_S = 20


class TinyASR:
    def __init__(self, process):
        self.process = process
        self.replied = False
        self._lock = asyncio.Lock()

    @classmethod
    async def load(cls):
        if not ASSETS.is_dir() or not Path("/usr/bin/node").is_file():
            return None
        # No gateway secrets, NODE_OPTIONS or diagnostics (which can include a transcript).
        process = await asyncio.create_subprocess_exec(
            "/usr/bin/node", WORKER, cwd=ASSETS, env={}, stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        worker = cls(process)
        try:
            async with asyncio.timeout(TIMEOUT_S):
                if await process.stdout.readline() != b"ready\n":
                    raise RuntimeError("TinyASR failed to load")
        except BaseException:
            await worker.close()
            raise
        return worker

    async def transcribe(self, pcm: bytes) -> str:
        async with asyncio.timeout(TIMEOUT_S), self._lock:
            if self.process.returncode is not None:
                raise RuntimeError("TinyASR stopped")
            try:
                self.process.stdin.write(base64.b64encode(pcm) + b"\n")
                await self.process.stdin.drain()
                text = json.loads(await self.process.stdout.readline())
                if not isinstance(text, str):
                    raise RuntimeError("Invalid TinyASR response")
                self.replied = True
                return text
            except BaseException:
                # Even on cancellation, a late reply must never reach the next caller.
                await self.close()
                raise

    async def close(self) -> None:
        if self.process.returncode is None:
            try:
                self.process.kill()
            except ProcessLookupError:
                pass
        await self.process.wait()
