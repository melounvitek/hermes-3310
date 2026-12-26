"""Registered Hermes adapters over real WSS. Only the provider, STT and models are simulated."""
import asyncio
import json
import os
import sys

import pytest

from conftest import CALLER, HOME_NUMBER, PIN, ROOT, SHORT_PHRASES, FakeSTT, Phone, deliver, desktop, until
from test_call_approvals import asked, model as model
from test_cron_delivery import cron_delivers
from test_desktop_settings import phone_card
from test_outbound_calls import MESSAGE, enter_pin, recording_handler
from test_pbx_config import broker_config as broker_config
from test_pbx_server import running_pbx as running_pbx

OTHER = "420777000222"


def remote(make_adapter, monkeypatch, pbx, name="a", **override):
    settings = dict(PHONE_PBX_URL=pbx.url, PHONE_PBX_INSTANCE=name, PHONE_PBX_TOKEN=name * 64,
                    PHONE_PBX_CA_FILE=pbx.ca, PHONE_ALLOWED_CALLERS=CALLER if name == "a" else OTHER,
                    PHONE_HOME_NUMBER=HOME_NUMBER if name == "a" else "00" + OTHER,
                    PHONE_PIN=PIN if name == "a" else "5678")
    for key, value in (settings | override).items():
        monkeypatch.setenv(key, value)
    return make_adapter()


@pytest.fixture
async def alice(make_adapter, monkeypatch, pbx):
    adapter = remote(make_adapter, monkeypatch, pbx)
    assert await adapter.connect() and adapter.port is None
    await until(lambda: "a" in pbx.sessions)
    yield adapter
    await adapter.disconnect()
    assert not list(adapter.outgoing_dir.iterdir())


@pytest.mark.parametrize("bad", [dict(PHONE_PBX_URL="ws://localhost/phone"), dict(PHONE_PBX_INSTANCE=""),
                                 dict(PHONE_PBX_TOKEN=""), dict(PHONE_PBX_CA_FILE="/nonexistent"),
                                 dict(PHONE_PBX_URL="wss://token@localhost/phone")])
async def test_invalid_remote_config_never_falls_back_to_local(make_adapter, monkeypatch, pbx, bad):
    adapter = remote(make_adapter, monkeypatch, pbx, **bad)
    assert not await adapter.connect()
    assert adapter.port is None


@pytest.mark.parametrize("bad", [dict(PHONE_PBX_TOKEN="c" * 64), dict(PHONE_PBX_CA_FILE=""),
                                 dict(PHONE_PBX_URL="wrong-host")])
async def test_bad_secret_or_unverified_tls_never_connects_or_spools(make_adapter, monkeypatch, pbx, bad, caplog):
    if "PHONE_PBX_URL" in bad:
        bad = dict(PHONE_PBX_URL=pbx.url.replace("127.0.0.1", "localhost"))
    caplog.set_level("DEBUG")
    adapter = remote(make_adapter, monkeypatch, pbx, **bad)
    assert await adapter.connect() and adapter.port is None
    await asyncio.sleep(0.35)
    assert not pbx.sessions and not (await deliver(adapter, MESSAGE)).success
    assert not list(adapter.outgoing_dir.iterdir()) and not list(pbx.outgoing_dir.iterdir())
    assert "c" * 40 not in caplog.text and "a" * 40 not in caplog.text
    await adapter.disconnect()


async def test_concurrent_instances_keep_pin_voice_interruptions_and_chat_separate(alice, make_adapter, monkeypatch, pbx):
    bob = remote(make_adapter, monkeypatch, pbx, "b")
    assert await bob.connect() and bob.port is None
    await until(lambda: "b" in pbx.sessions)
    a, b = recording_handler(alice), recording_handler(bob)
    FakeSTT(monkeypatch, "Jak se máš?")
    one = await Phone().dial(pbx.port, pbx.calls_dir, "777000111")
    two = await Phone().dial(pbx.port, pbx.calls_dir, "+" + OTHER)
    await asyncio.gather(one.press(PIN + "#"), two.press(PIN + "#"))
    await until(lambda: len(alice._calls) == 1)
    assert not bob._calls
    await two.press("5678#")
    await until(lambda: len(bob._calls) == 1)
    await one.wait_for_silence()
    await one.say("Jak se máš?")
    await until(lambda: a)
    assert [(e.source.user_id, e.text) for e in a] == [(CALLER, "Jak se máš?")]
    assert not b
    await two.press("*")
    await until(lambda: bob._calls[str(two.call_id)].generation == 1)
    assert alice._calls[str(one.call_id)].generation == 0
    await two.hang_up()
    await until(lambda: not bob._calls)
    assert not (await deliver(bob, MESSAGE, CALLER)).success  # outbound disabled on the server
    await bob.disconnect()
    assert not one.hung_up.is_set()
    await one.hang_up()


async def test_disconnect_withdraws_approval_and_reconnect_starts_fresh(alice, pbx, model):
    phone = await Phone().dial(pbx.port, pbx.calls_dir)
    await phone.press(PIN + "#")
    await phone.wait_for_silence()
    approval = await asked(alice, phone)
    await phone.press("1")
    assert await approval.choice() == "once"
    await phone.wait_for_silence()
    approval = await asked(alice, phone)
    old = pbx.sessions["a"]
    await old.ws.close()
    assert await approval.choice(timeout=5) == "withdrawn"
    await asyncio.wait_for(phone.hung_up.wait(), 2)
    await until(lambda: "a" in pbx.sessions and pbx.sessions["a"] is not old)
    new = await Phone().dial(pbx.port, pbx.calls_dir)
    await new.wait_for_silence()
    assert not alice._calls
    await new.hang_up()
    await phone.hang_up()


async def test_remote_cron_ringout_and_missed_messages_stay_in_gateway(alice, pbx, hermes):
    assert await cron_delivers(hermes, alice, {"deliver": "phone"}, MESSAGE) is None
    request = await pbx.spool.next_request()
    assert request.number == HOME_NUMBER
    pbx.spool.ring_out(request)
    await until(lambda: alice._missed_file.exists())
    assert MESSAGE in json.loads(alice._missed_file.read_text())[0]["text"]
    assert (await deliver(alice, "Ahoj.")).success
    phone = await pbx.spool.answer(await pbx.spool.next_request(), pbx.port)
    await phone.wait_for_silence()
    assert not alice._calls and alice._missed_file.exists()
    await enter_pin(phone, SHORT_PHRASES["missed"], MESSAGE, "Ahoj.")
    assert not alice._missed_file.exists()
    await phone.hang_up()


async def test_disconnect_before_acceptance_fails_without_storing_a_duplicate(alice, pbx):
    pbx.spool.running = False
    request = asyncio.create_task(deliver(alice, MESSAGE))
    await until(lambda: pbx.pending)
    await pbx.sessions["a"].ws.close()
    assert not (await request).success
    assert not alice._missed_file.exists()


async def test_token_is_stripped_from_child_environments(alice):
    from terminal_backends.local import build_subprocess_env, hermes_subprocess_env
    assert os.environ.get("PHONE_PBX_TOKEN")
    assert "PHONE_PBX_TOKEN" not in build_subprocess_env()
    assert "PHONE_PBX_TOKEN" not in hermes_subprocess_env()


async def test_disconnected_ring_is_kept_as_missed(alice, pbx):
    assert (await deliver(alice, MESSAGE)).success
    await pbx.sessions["a"].ws.close()
    await until(lambda: alice._missed_file.exists())
    assert json.loads(alice._missed_file.read_text())[0]["text"] == MESSAGE


async def test_remote_adapter_rechecks_the_caller_without_foreign_suffix_matching(make_adapter, monkeypatch, pbx):
    adapter = remote(make_adapter, monkeypatch, pbx, PHONE_ALLOWED_CALLERS="421777000111")
    assert await adapter.connect()
    await until(lambda: "a" in pbx.sessions)
    phone = await Phone().dial(pbx.port, pbx.calls_dir, "777000111")
    await phone.press(PIN + "#")
    await asyncio.wait_for(phone.hung_up.wait(), 5)
    assert not adapter._calls
    await phone.hang_up()
    await adapter.disconnect()


@pytest.mark.parametrize("setting", ["PHONE_PBX_URL", "PHONE_PBX_INSTANCE"])
def test_remote_desktop_card_needs_no_sip_account(hermes, monkeypatch, setting):
    monkeypatch.setenv(setting, "configured")
    platforms, = desktop(hermes.home, ["GET", "/api/messaging/platforms"])
    card = phone_card(platforms)
    assert [field["key"] for field in card["env_vars"]] == ["PHONE_PIN", "PHONE_ALLOWED_CALLERS", "PHONE_HOME_NUMBER"]
    assert "shared PBX" in card["description"]


async def test_simulator_local_and_remote_on_same_host(phone_adapter, alice, pbx, tmp_path):
    async def simulate(port, calls_dir):
        process = await asyncio.create_subprocess_exec(
            sys.executable, ROOT / "tools" / "simulate_call.py", "--port", str(port), "--calls-dir", calls_dir,
            "--caller", CALLER, "--no-transcribe", "--tail", "0.5", "--max-wait", "4", "WAIT:1", "KEY:" + PIN + "#",
            env={**os.environ, "HERMES_HOME": str(tmp_path / "simulator")}, stdout=asyncio.subprocess.PIPE)
        output, _ = await process.communicate()
        assert process.returncode == 0 and output.count(b" speech\n") >= 2, output
    await asyncio.gather(simulate(phone_adapter.port, phone_adapter.calls_dir), simulate(pbx.port, pbx.calls_dir))
