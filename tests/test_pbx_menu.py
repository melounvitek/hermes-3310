"""Pre-PIN menu at the broker's AudioSocket boundary; gateways are real authenticated WSS peers."""
import asyncio
import os
import subprocess
import sys
import uuid

import pytest

from conftest import CALLER, HOME_NUMBER, PIN, ROOT, VOICE, Phone, deliver, until
from test_pbx_client import remote
from test_pbx_config import broker_config as broker_config, load, share_number
from test_pbx_server import client, incoming, running_pbx as running_pbx


@pytest.fixture(autouse=True)
def shared(config, monkeypatch):
    share_number(config)
    monkeypatch.setenv("PBX_TOKEN_c", "c" * 64)
    config["instances"]["c"] = dict(allowed_callers=["420777000333"], menu_label="Eva")


@pytest.fixture
def short_menu(monkeypatch):
    # Exercise timeouts without waiting through real speech on every negative path.
    monkeypatch.setattr("pbx_server.render_menus", lambda config: {("a", "b"): b"m" * 640})
    monkeypatch.setattr("pbx_server.MENU_TIMEOUT_S", 0.3)


def test_check_rejects_unavailable_local_voice(tmp_path, config):
    config["menu_voice"] = str(tmp_path / "missing.onnx")
    load(tmp_path, config)
    result = subprocess.run([sys.executable, ROOT / "pbx_server.py", "--config", tmp_path / "pbx.json", "--check"],
                            env={**os.environ, "HERMES_HOME": str(tmp_path)}, capture_output=True)
    assert result.returncode and b"Traceback" not in result.stderr


@pytest.fixture
def spoken(monkeypatch):
    if not VOICE.exists():
        pytest.skip("needs local Czech Piper voice")
    from piper import PiperVoice
    prompts, synthesize = [], PiperVoice.synthesize

    def record(voice, text, *args, **kwargs):
        prompts.append(text)
        return synthesize(voice, text, *args, **kwargs)

    monkeypatch.setattr(PiperVoice, "synthesize", record)
    return prompts


async def test_real_czech_menu_only_names_matching_instances_and_consumes_the_selection(spoken, pbx):
    assert spoken == ["Vítek, stiskněte jedničku. Ivet, stiskněte dvojku."]
    async with client(pbx, "a") as a, client(pbx, "b") as b, client(pbx, "c") as c:
        phone = await Phone().dial(pbx.port, pbx.calls_dir, "777000111")
        await phone.wait_for_silence()
        assert phone.speech_frames() > 80
        assert all(len(frame) == 320 for _, frame in phone.frames)
        assert phone.frames[-1][0] - phone.frames[0][0] >= (len(phone.frames) - 5) * 0.02
        await phone.press("2")
        assert await b.recv() == f"incoming {phone.call_id} 777000111"
        await phone.press("5")
        assert await b.recv() == phone.call_id.bytes + b"\x035"  # never the preceding menu key
        await phone.hang_up()
        assert await b.recv() == f"end {phone.call_id}"
        for ws in (a, c):
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(ws.recv(), 0.1)


async def test_direct_and_unknown_callers_do_not_get_a_menu(short_menu, pbx):
    async with client(pbx, "b") as b:
        _, reader, writer = await incoming(pbx, "421777000111")
        assert await asyncio.wait_for(reader.read(), 1) == b""
        writer.close()
        call, _, writer = await incoming(pbx, "777000222")
        assert await asyncio.wait_for(b.recv(), 1) == f"incoming {call} 777000222"
        writer.write(b"\x03\x00\x012")
        assert await b.recv() == call.bytes + b"\x032"
        writer.close()


@pytest.mark.parametrize("frame", [b"\x03\x00\x010", b"\x03\x00\x013", b"\x03\x00\x01#", b"\x03\x00\x0212",
                                  b"\x00\x00\x00", b"\xff\x00\x01\x01", b"\x10\x00\x0212", b""])
async def test_invalid_key_hangup_voice_or_timeout_never_selects(short_menu, pbx, frame):
    async with client(pbx, "a") as a, client(pbx, "b") as b:
        _, reader, writer = await incoming(pbx)
        assert await reader.readexactly(323) == b"\x10\x01\x40" + b"m" * 320
        writer.write(frame)
        rest = await asyncio.wait_for(reader.read(), 1)
        if not frame or frame.startswith(b"\x10"):
            assert rest.count(b"\x10\x01\x40" + bytes(320)) >= 8  # paced silence keeps AudioSocket alive
        for ws in (a, b):
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(ws.recv(), 0.05)
        writer.close()


async def test_offline_and_reconnected_choices_are_not_replaced_or_renumbered(short_menu, pbx):
    async with client(pbx, "b") as b:
        _, reader, writer = await incoming(pbx)
        await reader.readexactly(323)
        writer.write(b"\x03\x00\x011")  # offline a, not the only online b
        await asyncio.wait_for(reader.read(), 1)
        writer.close()
        async with client(pbx, "a"):
            _, reader, writer = await incoming(pbx)
            await reader.readexactly(323)
        async with client(pbx, "a") as replacement:
            writer.write(b"\x03\x00\x011")
            await asyncio.wait_for(reader.read(), 1)
            writer.close()
            for ws in (replacement, b):
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(ws.recv(), 0.05)
        call, reader, writer = await incoming(pbx)
        await reader.readexactly(323)
        writer.write(b"\x03\x00\x012")
        assert await asyncio.wait_for(b.recv(), 1) == f"incoming {call} {CALLER}"
        writer.close()


async def test_two_gateways_share_a_mobile_but_not_pins_or_outbound_messages(make_adapter, monkeypatch, pbx):
    a = remote(make_adapter, monkeypatch, pbx)
    b = remote(make_adapter, monkeypatch, pbx, "b", PHONE_ALLOWED_CALLERS=CALLER, PHONE_HOME_NUMBER=HOME_NUMBER)
    assert await a.connect() and await b.connect()
    try:
        await until(lambda: len(pbx.sessions) == 2)
        one, two = await asyncio.gather(Phone().dial(pbx.port, pbx.calls_dir, HOME_NUMBER),
                                        Phone().dial(pbx.port, pbx.calls_dir, "777000111"))
        # Barge in on both prompts. The menu key is not part of either PIN.
        await asyncio.gather(one.press("1" + PIN + "#"), two.press("2" + PIN + "#"))
        await until(lambda: a._calls and b._wrong_pins)
        assert list(a._calls) == [str(one.call_id)] and not a._wrong_pins and not b._calls
        await two.press("5678#")
        await until(lambda: b._calls)
        assert list(b._calls) == [str(two.call_id)]
        await asyncio.gather(one.hang_up(), two.hang_up())
        await until(lambda: not a._calls and not b._calls)

        phones = []
        for adapter, text in [(a, "První zpráva."), (b, "Druhá zpráva.")]:
            assert (await deliver(adapter, text)).success
            request = await pbx.spool.next_request()
            assert request.number == HOME_NUMBER
            phones.append(await pbx.spool.answer(request, pbx.port))
        one, two = phones
        await asyncio.gather(one.wait_for_silence(), two.wait_for_silence())
        assert not a._calls and not b._calls
        one.frames.clear()
        two.frames.clear()
        # An outbound answer goes directly to the initiator's PIN, not the shared menu.
        await asyncio.gather(one.press("5678#"), two.press("5678#"))
        await until(lambda: a._wrong_pins and b._calls)
        assert not a._calls
        await one.press(PIN + "#")
        await asyncio.gather(one.wait_for_silence(), two.wait_for_silence())
        await until(lambda: a._calls and next(iter(a._calls.values())).context)
        assert next(iter(a._calls.values())).context == ["První zpráva."]
        assert next(iter(b._calls.values())).context == ["Druhá zpráva."]
        await asyncio.gather(one.hang_up(), two.hang_up())
    finally:
        await asyncio.gather(a.disconnect(), b.disconnect())


async def test_outbound_limits_are_per_instance_even_for_the_same_mobile(short_menu, pbx):
    async with client(pbx, "a") as a, client(pbx, "b") as b:
        for peer in [a] * 6 + [b]:
            request = uuid.uuid4()
            await peer.send(f"dial {request} {HOME_NUMBER}")
            file = await pbx.spool.next_request()
            assert file.number == HOME_NUMBER and await peer.recv() == f"ring {request}"
            pbx.spool.ring_out(file)
            assert await peer.recv() == f"missed {request}"
        request = uuid.uuid4()
        await a.send(f"dial {request} {HOME_NUMBER}")
        assert await a.recv() == f"denied {request}"
        await until(lambda: not pbx.pending)
