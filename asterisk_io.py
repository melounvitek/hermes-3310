"""Local-only Asterisk handoff shared by a standalone adapter and the private PBX."""
import asyncio
import contextlib
import os
import struct
import tempfile
import time
from pathlib import Path

HANGUP, CALL_ID, DTMF, AUDIO, ERROR = 0x00, 0x01, 0x03, 0x10, 0xFF
MAX_CALLS_PER_HOUR = 6
TAKE_TIMEOUT_S = 5
RING_TIMEOUT_S = 60


class AudioSocket:
    def __init__(self, reader, writer):
        self.reader, self.writer = reader, writer

    async def read_frame(self):
        kind, length = struct.unpack(">BH", await self.reader.readexactly(3))
        return kind, await self.reader.readexactly(length)

    async def send_frame(self, kind, payload=b""):
        self.writer.write(struct.pack(">BH", kind, len(payload)) + payload)
        await self.writer.drain()

    def close(self):
        self.writer.close()


def write_call_file(request: Path, call_id: str, home_number: str, caller_id: str) -> None:
    """Asterisk dials as soon as a call file appears, so it is written next to the dir and moved in."""
    fd, tmp = tempfile.mkstemp(dir=request.parent.parent, prefix=".phone-call-")
    try:
        with os.fdopen(fd, "w") as f:
            f.write(f"Channel: Local/{home_number}@hermes-callout/n\n"
                    "MaxRetries: 0\nWaitTime: 30\n"
                    "Context: hermes-answered\nExtension: s\nPriority: 1\n"
                    f"Setvar: CALLUUID={call_id}\n"
                    # The dialplan drops a request that sat unclaimed (e.g. Asterisk was down).
                    f"Setvar: __CALL_EXPIRES={int(time.time()) + 60}\n"
                    + (f"Setvar: __CALLER_ID={caller_id}\n" if caller_id.isdigit() else ""))
        os.rename(tmp, request)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


async def taken(request: Path, timeout: float) -> bool:
    """Asterisk appends a StartRetry line when it starts dialling, and removes the file when done."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            if "StartRetry:" in request.read_text():
                return True
        except FileNotFoundError:
            return True
        await asyncio.sleep(0.05)
    return False
