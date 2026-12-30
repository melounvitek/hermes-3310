"""Exercise the private PIN worker pipes without needing Thinny's models."""
import asyncio
from pathlib import Path

import pytest

import tinyasr

pytestmark = pytest.mark.skipif(not Path("/usr/bin/node").exists(), reason="needs Node")


@pytest.fixture
def worker(tmp_path, monkeypatch):
    script = tmp_path / "worker.mjs"
    monkeypatch.setattr(tinyasr, "ASSETS", tmp_path)
    monkeypatch.setattr(tinyasr, "WORKER", script)
    script.write_text("""
        import { createInterface } from 'node:readline';
        console.log('ready');
        for await (const line of createInterface({input: process.stdin})) {
            const text = Buffer.from(line, 'base64').toString();
            if (text === 'stall') await new Promise(() => {});
            console.log(JSON.stringify(text));
        }
    """)
    return script


async def test_overlapping_calls_get_their_own_complete_reply(worker):
    model = await tinyasr.TinyASR.load()
    try:
        clips = [b"\x00\n" + b"a" * 60000, "tři".encode(), b""]
        replies = await asyncio.gather(*(model.transcribe(clip) for clip in clips))
        assert replies == [clip.decode() for clip in clips]
    finally:
        await model.close()
    assert model.process.returncode is not None


async def test_a_timeout_discards_the_worker_not_just_this_calls_reply(worker, monkeypatch):
    model = await tinyasr.TinyASR.load()
    monkeypatch.setattr(tinyasr, "TIMEOUT_S", 0.1)
    with pytest.raises(TimeoutError):
        await model.transcribe(b"stall")
    assert model.process.returncode is not None
    await model.close()


async def test_a_failed_load_does_not_leave_a_worker_running(worker):
    worker.write_text("console.log('failed'); setInterval(() => {}, 1000);")
    with pytest.raises(RuntimeError):
        await tinyasr.TinyASR.load()
