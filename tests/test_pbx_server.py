"""Loopback TLS clients vs the real broker and simulated Asterisk. No SIP or gateway needed."""
import asyncio
import os
import socket
import ssl
import subprocess
import sys
import uuid
from contextlib import asynccontextmanager

import pytest
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from conftest import CALLER, HOME_NUMBER, ROOT, Spool, until
from test_pbx_config import broker_config as broker_config, load


@pytest.fixture(name="pbx")
async def running_pbx(tmp_path, config, unused_tcp_port_factory):
    from pbx_server import PBX
    config.update(port=unused_tcp_port_factory(), audiosocket_port=unused_tcp_port_factory())
    broker = PBX(load(tmp_path, config), tmp_path / "pbx" / "phone")
    broker.url = f"wss://127.0.0.1:{config['port']}/phone"
    broker.ca = config["cert"]
    broker.port = config["audiosocket_port"]
    async with broker.listen():
        broker.spool = Spool(broker.outgoing_dir)
        yield broker
        broker.spool.stop()


@asynccontextmanager
async def client(pbx, name, token=None):
    async with connect(pbx.url, ssl=ssl.create_default_context(cafile=pbx.ca)) as ws:
        await ws.send(f"auth {name} {token or name * 64}")
        assert await asyncio.wait_for(ws.recv(), 1) == "ready"
        yield ws
    await until(lambda: name not in pbx.sessions)


async def incoming(pbx, caller=CALLER, call_id=None):
    call_id = call_id or uuid.uuid4()
    if caller is not None:
        (pbx.calls_dir / str(call_id)).write_text(caller + "\n")
    reader, writer = await asyncio.open_connection("127.0.0.1", pbx.port)
    writer.write(b"\x01\x00\x10" + call_id.bytes)
    return call_id, reader, writer


async def test_cli_validates_without_listening_or_printing_secrets(tmp_path, config, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    load(tmp_path, config)
    cmd = [sys.executable, ROOT / "pbx_server.py", "--config", tmp_path / "pbx.json", "--check"]
    subprocess.run(cmd, check=True, capture_output=True)
    result = subprocess.run(cmd, env={**os.environ, "PBX_TOKEN_a": "do-not-print"}, capture_output=True)
    assert result.returncode and b"do-not-print" not in result.stderr


async def test_auth_is_unique_and_not_logged(pbx, caplog):
    caplog.set_level("DEBUG")
    async with client(pbx, "a"):
        for name, token in [("a", "a" * 64), ("b", "a" * 64), ("unknown", "b" * 64)]:
            with pytest.raises(ConnectionClosed):
                async with client(pbx, name, token):
                    pytest.fail("accepted duplicate or invalid credentials")
    # The test client logs wire frames by default; the broker must not.
    assert not any("a" * 40 in r.message for r in caplog.records if r.name != "websockets.client")


async def test_unknown_offline_and_stale_answers_are_closed(pbx):
    for number in [CALLER, "anonymous", None]:
        _, reader, writer = await incoming(pbx, number)
        assert await asyncio.wait_for(reader.read(), 1) == b""
        writer.close()
    assert not list(pbx.calls_dir.iterdir())


async def test_audio_and_keys_are_bound_to_the_authenticated_connection(pbx):
    async with client(pbx, "a") as a, client(pbx, "b") as b:
        one, ra, wa = await incoming(pbx)
        two, rb, wb = await incoming(pbx, "420777000222")
        assert await a.recv() == f"incoming {one} {CALLER}"
        assert await b.recv() == f"incoming {two} 420777000222"
        wa.write(b"\x03\x00\x011")
        wb.write(b"\x10\x01\x40" + b"b" * 320)
        assert await a.recv() == one.bytes + b"\x031"
        assert await b.recv() == two.bytes + b"\x10" + b"b" * 320
        await b.send(one.bytes + b"\x10" + b"x" * 320)
        await b.send(f"end {one}")
        await a.send(one.bytes + b"\x10" + b"a" * 320)
        assert await ra.readexactly(323) == b"\x10\x01\x40" + b"a" * 320
        await b.send(f"end {two}")
        assert await asyncio.wait_for(rb.read(), 1) == b""
        wa.write(b"\x00\x00\x00")
        assert await a.recv() == f"end {one}"
        wa.close()
        wb.close()


async def test_failed_audio_write_or_spool_does_not_end_another_call(pbx, monkeypatch):
    async def reset(*args):
        raise ConnectionResetError

    def no_space(*args):
        raise OSError

    async with client(pbx, "a") as a:
        one, _, wa = await incoming(pbx)
        two, rb, wb = await incoming(pbx)
        await a.recv()
        await a.recv()
        monkeypatch.setattr(pbx.sessions["a"].calls[one.bytes], "send_frame", reset)
        await a.send(one.bytes + b"\x10" + b"a" * 320)
        assert await asyncio.wait_for(a.recv(), 2) == f"end {one}"
        monkeypatch.setattr("pbx_server.write_call_file", no_space)
        request = uuid.uuid4()
        await a.send(f"dial {request} {HOME_NUMBER}")
        assert await a.recv() == f"denied {request}"
        await a.send(two.bytes + b"\x10" + b"b" * 320)
        assert await rb.readexactly(323) == b"\x10\x01\x40" + b"b" * 320
        wa.close()
        wb.close()


async def test_stalled_asterisk_socket_is_aborted_without_starving_the_second_call(pbx):
    async with client(pbx, "a") as a:
        one, _, wa = await incoming(pbx)
        two, rb, wb = await incoming(pbx)
        await a.recv()
        await a.recv()
        # Stop reading and fill the real TCP send buffer. A flushing close would wait forever.
        wa.transport.pause_reading()
        wa.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        stalled = pbx.sessions["a"].calls[one.bytes].writer
        stalled.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
        stalled.write(bytes(1024 * 1024))
        await a.send(one.bytes + b"\x10" + b"a" * 320)
        await a.send(two.bytes + b"\x10" + b"b" * 320)
        try:
            assert await asyncio.wait_for(a.recv(), 3) == f"end {one}"
            assert await asyncio.wait_for(rb.readexactly(323), 1) == b"\x10\x01\x40" + b"b" * 320
        finally:
            stalled.transport.abort()
            wa.close()
            wb.close()


async def test_tenants_cannot_send_raw_audiosocket_or_dtmf(pbx):
    async with client(pbx, "a") as a:
        call, reader, writer = await incoming(pbx)
        await a.recv()
        await a.send(call.bytes + b"\x031")
        assert await asyncio.wait_for(reader.read(), 2) == b""
        writer.close()


async def test_only_server_configured_destination_and_caller_id_can_be_spooled(pbx):
    async with client(pbx, "a") as a, client(pbx, "b") as b:
        request = uuid.uuid4()
        for ws, number in [(a, "00420777000222"), (b, HOME_NUMBER), (a, HOME_NUMBER + "\n")]:
            await ws.send(f"dial {request} {number}")
            assert await ws.recv() == f"denied {request}"
        assert not list(pbx.outgoing_dir.iterdir())
        await a.send(f"dial {request} {HOME_NUMBER}")
        file = await pbx.spool.next_request()
        assert file.number == HOME_NUMBER and file.vars["CALLER_ID"] == "00420123456789"
        physical = uuid.UUID(file.vars["CALLUUID"])
        assert physical != request
        assert await a.recv() == f"ring {request}"
        _, reader, writer = await incoming(pbx, None, physical)
        assert await a.recv() == f"answer {request}"
        await a.close()
        assert await asyncio.wait_for(reader.read(), 2) == b""
        writer.close()


async def test_limits_survive_reconnect_and_late_answer_cannot_rejoin(pbx):
    for i in range(7):
        async with client(pbx, "a") as a:
            request = uuid.uuid4()
            await a.send(f"dial {request} {HOME_NUMBER}")
            if i == 6:
                assert await a.recv() == f"denied {request}"
                assert not list(pbx.outgoing_dir.iterdir())
                break
            file = await pbx.spool.next_request()
            assert await a.recv() == f"ring {request}"
            if i:
                pbx.spool.ring_out(file)
                assert await a.recv() == f"missed {request}"
            else:
                stale = uuid.UUID(file.vars["CALLUUID"])
        if i == 1:
            async with client(pbx, "a"):
                _, reader, writer = await incoming(pbx, None, stale)
                assert await asyncio.wait_for(reader.read(), 1) == b""
                writer.close()
