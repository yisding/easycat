"""Voice detection run again on a recorded turn, with another sensitivity."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from typing import Any

import pytest

from easycat.audio.format import PCM16_MONO_16K, AudioChunk, AudioFormat
from easycat.debugger._audio import MAX_ANALYZED_BYTES
from easycat.debugger._sources import DebuggerSource, _session_source
from easycat.debugger._vad_whatif import vad_whatif
from easycat.events import Event, VADStartSpeaking
from easycat.vad import factory

from ._server_helpers import _SAFE_HEADERS, audio_record, debugger_client, recording


class _VAD:
    """Hears speech in every chunk that is not silent."""

    def __init__(self) -> None:
        self.formats: list[AudioFormat] = []
        self.close_calls = 0

    async def process(self, chunk: AudioChunk) -> AsyncIterator[Event]:
        self.formats.append(chunk.format)
        if any(chunk.data):
            yield VADStartSpeaking()

    async def aclose(self) -> None:
        self.close_calls += 1


@pytest.fixture
def use_vad(monkeypatch: pytest.MonkeyPatch):
    def use(provider: Any) -> None:
        monkeypatch.setattr(factory, "create_vad", lambda _config: provider)

    return use


def _source(*frames: bytes, **data: Any) -> DebuggerSource:
    """A turn in which the session itself heard the caller start once."""
    records = [
        audio_record(sequence, "stage_start", str(sequence), stage="vad", **data)
        for sequence in range(1, len(frames) + 1)
    ]
    heard = {"stage": "vad", "events": [{"type": "VADStartSpeaking"}, {"type": "Other"}]}
    records.append({"sequence": 99, "name": "stage_complete", "turn_id": "t1", "data": heard})
    return recording(records, {str(i): frame for i, frame in enumerate(frames, start=1)})


async def test_it_counts_the_starts_and_compares_them_with_the_recording(use_vad) -> None:
    vad = _VAD()
    use_vad(vad)
    result = await vad_whatif(_source(b"\x01\x00", bytes(2), b"\x02\x00"), "t1", sensitivity=0.3)
    assert result == {
        "threshold": 0.3,
        "baseline_starts": 1,
        "whatif_starts": 2,
        "false_trigger_delta": 1,
    }
    assert vad.formats == [PCM16_MONO_16K] * 3
    assert vad.close_calls == 1


async def test_stereo_audio_becomes_mono_as_in_a_live_session(use_vad) -> None:
    vad = _VAD()
    use_vad(vad)
    source = _source(bytes(32), sample_rate=48_000, channels=2, encoding="pcm")
    await vad_whatif(source, "t1", sensitivity=0.5)
    assert vad.formats == [AudioFormat(48_000, 1, 2)]


@pytest.mark.parametrize("data", [{"sample_width": 1}, {"encoding": "mulaw"}])
async def test_audio_that_is_not_pcm16_is_refused(use_vad, data: dict[str, Any]) -> None:
    vad = _VAD()
    use_vad(vad)
    with pytest.raises(RuntimeError, match="needs recorded 16-bit PCM audio"):
        await vad_whatif(_source(bytes(4), **data), "t1", sensitivity=0.5)
    assert vad.formats == []


async def test_the_provider_is_closed_when_it_fails(use_vad) -> None:
    class _Failing(_VAD):
        async def process(self, chunk: AudioChunk) -> AsyncIterator[Event]:
            raise RuntimeError("VAD failed")
            yield

    vad = _Failing()
    use_vad(vad)
    with pytest.raises(RuntimeError, match="VAD failed"):
        await vad_whatif(_source(bytes(4)), "t1", sensitivity=0.5)
    assert vad.close_calls == 1


async def test_a_cancelled_run_still_closes_the_provider(use_vad) -> None:
    class _Slow(_VAD):
        def __init__(self) -> None:
            super().__init__()
            self.processing, self.closing = asyncio.Event(), asyncio.Event()
            self.may_close = asyncio.Event()
            self.closed = False

        async def process(self, chunk: AudioChunk) -> AsyncIterator[Event]:
            self.processing.set()
            await asyncio.Event().wait()
            yield VADStartSpeaking()

        async def aclose(self) -> None:
            await super().aclose()
            self.closing.set()
            await self.may_close.wait()
            self.closed = True

    vad = _Slow()
    use_vad(vad)
    run = asyncio.create_task(vad_whatif(_source(bytes(4)), "t1", sensitivity=0.5))
    await vad.processing.wait()
    run.cancel()
    await vad.closing.wait()
    run.cancel()
    await asyncio.sleep(0)
    assert not run.done()

    vad.may_close.set()
    with pytest.raises(asyncio.CancelledError):
        await run
    assert vad.closed
    assert vad.close_calls == 1


async def test_a_provider_that_cannot_close_does_not_lose_the_result(
    use_vad, caplog: pytest.LogCaptureFixture
) -> None:
    class _CancelsItsOwnClose(_VAD):
        async def aclose(self) -> None:
            raise asyncio.CancelledError

    use_vad(_CancelsItsOwnClose())
    with caplog.at_level(logging.DEBUG, logger="easycat.debugger._vad_whatif"):
        result = await vad_whatif(_source(bytes(4)), "t1", sensitivity=0.5)
    assert result["whatif_starts"] == 0
    assert "Failed to close the VAD" in caplog.text


# Over HTTP.


async def test_the_route_answers_with_the_counts(use_vad) -> None:
    pytest.importorskip("aiohttp")
    use_vad(_VAD())
    async with debugger_client(_source(b"\x01\x00")) as client:
        response = await client.post("/api/aec/t1/vad-whatif?threshold=0.3", headers=_SAFE_HEADERS)
        assert response.status == 200
        assert (await response.json())["whatif_starts"] == 1
        for threshold in ("loud", "2", "nan"):
            response = await client.post(
                f"/api/aec/t1/vad-whatif?threshold={threshold}", headers=_SAFE_HEADERS
            )
            assert response.status == 400
        # A page of another site can send JSON only together with its origin.
        response = await client.post(
            "/api/aec/t1/vad-whatif", headers={"Content-Type": "application/json"}
        )
        assert response.status == 403


async def test_the_route_says_when_there_is_no_vad(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("aiohttp")

    def missing(_config: Any) -> None:
        raise ImportError("no VAD here")

    monkeypatch.setattr(factory, "create_vad", missing)
    async with debugger_client(_source(bytes(4))) as client:
        response = await client.post("/api/aec/t1/vad-whatif", headers=_SAFE_HEADERS)
        assert response.status == 422
        assert await response.json() == {
            "error_code": "VAD_UNAVAILABLE",
            "message": "Voice detection is not available: no VAD here",
        }


async def test_the_route_refuses_too_much_audio(use_vad) -> None:
    pytest.importorskip("aiohttp")
    vad = _VAD()
    use_vad(vad)
    async with debugger_client(_source(bytes(MAX_ANALYZED_BYTES), bytes(2))) as client:
        response = await client.post("/api/aec/t1/vad-whatif", headers=_SAFE_HEADERS)
        assert response.status == 413
        assert (await response.json())["error_code"] == "AUDIO_TOO_LARGE"
    assert vad.formats == []


async def test_the_route_is_only_for_recordings() -> None:
    pytest.importorskip("aiohttp")

    class _LiveSession:
        session_id = "live-1"
        is_running = True
        turn_state = "idle"
        journal = None
        _artifact_store = None

    async with debugger_client(_session_source(_LiveSession())) as client:
        response = await client.post("/api/aec/t1/vad-whatif", headers=_SAFE_HEADERS)
        assert response.status == 405
