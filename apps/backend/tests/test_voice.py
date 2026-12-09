"""The Transcriber's idle unload: the whisper model leaves RAM when unused."""

from __future__ import annotations

import asyncio
import threading

import pytest

from balam import voice
from balam.voice import Transcriber

IDLE = 0.05


@pytest.fixture
def transcriber(monkeypatch: pytest.MonkeyPatch) -> Transcriber:
    """A Transcriber whose "model" is a sentinel: loading and decoding are faked."""
    monkeypatch.setattr(voice, "_release_memory", lambda: None)
    t = Transcriber("small", idle_unload_seconds=IDLE)
    t.loads = 0  # type: ignore[attr-defined]

    def fake_transcribe_sync(audio: bytes) -> str:
        if t._model is None:
            t.loads += 1  # type: ignore[attr-defined]
            t._model = object()
        return audio.decode()

    monkeypatch.setattr(t, "_transcribe_sync", fake_transcribe_sync)
    return t


async def test_model_unloads_after_idle(transcriber: Transcriber) -> None:
    assert await transcriber.transcribe(b"hello") == "hello"
    assert transcriber._model is not None

    await asyncio.sleep(IDLE * 3)

    assert transcriber._model is None
    assert transcriber._unload_task is None


async def test_next_note_after_unload_reloads(transcriber: Transcriber) -> None:
    await transcriber.transcribe(b"one")
    await asyncio.sleep(IDLE * 3)
    await transcriber.transcribe(b"two")

    assert transcriber.loads == 2  # type: ignore[attr-defined]
    assert transcriber._model is not None


async def test_each_note_restarts_the_idle_clock(transcriber: Transcriber) -> None:
    await transcriber.transcribe(b"one")
    await asyncio.sleep(IDLE * 0.6)
    await transcriber.transcribe(b"two")
    await asyncio.sleep(IDLE * 0.6)

    # 1.2 × IDLE since the first note, but only 0.6 × IDLE since the last.
    assert transcriber._model is not None
    assert transcriber.loads == 1  # type: ignore[attr-defined]


async def test_never_unloads_mid_transcription(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(voice, "_release_memory", lambda: None)
    t = Transcriber("small", idle_unload_seconds=IDLE)
    t._model = object()  # loaded by an earlier note
    t._unload_task = asyncio.create_task(t._unload_when_idle())
    release = threading.Event()

    def slow_transcribe_sync(audio: bytes) -> str:
        assert t._model is not None
        release.wait(timeout=5)
        assert t._model is not None  # the idle timer fired meanwhile, but waited
        return "done"

    monkeypatch.setattr(t, "_transcribe_sync", slow_transcribe_sync)
    note = asyncio.create_task(t.transcribe(b""))
    await asyncio.sleep(IDLE * 3)  # well past the idle deadline
    release.set()

    assert await note == "done"
    assert t._model is not None


async def test_failed_transcription_still_schedules_unload(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(voice, "_release_memory", lambda: None)
    t = Transcriber("small", idle_unload_seconds=IDLE)

    def boom(audio: bytes) -> str:
        t._model = object()  # loaded, then decoding failed
        raise RuntimeError("bad audio")

    monkeypatch.setattr(t, "_transcribe_sync", boom)
    with pytest.raises(RuntimeError):
        await t.transcribe(b"")
    await asyncio.sleep(IDLE * 3)

    assert t._model is None
