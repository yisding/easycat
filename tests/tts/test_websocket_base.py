"""Tests for the shared WebSocket TTS base (``_WSTTSBase``).

Cartesia/Deepgram/ElevenLabs share their error-emission, fire-and-forget task
tracking, and WebSocket teardown via this base. The per-provider tests already
assert each provider's ``err.provider`` string end-to-end; these tests pin the
shared mechanism directly so a regression in the base is caught even if a
provider-level test drifts.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from websockets.asyncio.server import ServerConnection, serve

from easycat.audio.format import PCM16_MONO_8K, PCM16_MONO_24K, PCM16_MONO_48K
from easycat.events import Error, ErrorStage, EventBus
from easycat.tts import create_tts
from easycat.tts._websocket_base import WebSocketTTSConfig, _WSTTSBase
from easycat.tts.cartesia import CartesiaTTSConfig
from easycat.tts.deepgram import DeepgramTTSConfig
from easycat.tts.elevenlabs import ElevenLabsTTSConfig


class _Probe(_WSTTSBase):
    """Minimal concrete subclass for exercising base behavior."""

    _provider_error_name = "probe"
    _provider_log_label = "Probe"


class _RecordingBus:
    def __init__(self) -> None:
        self.events: list[object] = []

    async def emit(self, event: object) -> None:
        # Yield control so an un-referenced task could be GC'd before this
        # resumes — the strong reference must keep it alive.
        await asyncio.sleep(0)
        self.events.append(event)


@pytest.mark.asyncio
async def test_emit_provider_error_tracks_task_until_complete():
    """The fire-and-forget emit task is strongly referenced until it finishes."""
    bus = _RecordingBus()
    probe = _Probe(WebSocketTTSConfig(event_bus=bus))

    probe._emit_provider_error(RuntimeError("boom"), code=42)

    # Task is tracked while pending.
    assert len(probe._event_tasks.tasks()) == 1
    # Let it run to completion; the event must have been emitted.
    await asyncio.gather(*probe._event_tasks.tasks())
    assert len(bus.events) == 1
    emitted = bus.events[0]
    assert isinstance(emitted, Error)
    # The provider string comes from the class attribute, not a literal.
    assert emitted.provider == "probe"
    assert emitted.stage == ErrorStage.TTS
    notes = getattr(emitted.exception, "__notes__", [])
    assert any("code=42" in n for n in notes)
    # Done-callback discards the finished task.
    assert not probe._event_tasks.tasks()


@pytest.mark.asyncio
async def test_emit_provider_error_noop_without_bus():
    probe = _Probe(WebSocketTTSConfig(event_bus=None))
    probe._emit_provider_error(RuntimeError("boom"))
    assert not probe._event_tasks.tasks()


@pytest.mark.asyncio
async def test_emit_provider_error_skips_none_context():
    """``None`` context values are dropped instead of attached as notes."""
    bus = _RecordingBus()
    probe = _Probe(WebSocketTTSConfig(event_bus=bus))

    probe._emit_provider_error(RuntimeError("boom"), code=None, status_code=400)

    await asyncio.gather(*probe._event_tasks.tasks())
    notes = getattr(bus.events[0].exception, "__notes__", [])
    assert any("status_code=400" in n for n in notes)
    assert not any("code=" in n and "status_code" not in n for n in notes)


@pytest.mark.asyncio
async def test_close_ws_retains_failed_socket_for_idempotent_retry():
    """``_close_ws`` forgets the exact socket only after close succeeds."""

    class _FakeWS:
        def __init__(self) -> None:
            self.closed = 0

        async def close(self) -> None:
            self.closed += 1
            if self.closed == 1:
                raise RuntimeError("socket close failed")

    probe = _Probe(WebSocketTTSConfig())
    fake = _FakeWS()
    probe._ws = fake  # type: ignore[assignment]

    with pytest.raises(RuntimeError, match="socket close failed"):
        await probe._close_ws()
    assert probe._ws is fake
    assert fake.closed == 1

    await probe._close_ws()
    assert probe._ws is None
    assert fake.closed == 2
    # Once the successful close clears ownership, further calls are no-ops.
    await probe._close_ws()
    assert fake.closed == 2


@pytest.mark.asyncio
async def test_close_drains_emit_tasks_even_when_socket_close_fails():
    bus = _RecordingBus()
    probe = _Probe(WebSocketTTSConfig(event_bus=bus))
    failing_ws = MagicMock()
    failing_ws.close = AsyncMock(side_effect=RuntimeError("socket close failed"))
    probe._ws = failing_ws
    probe._emit_provider_error(RuntimeError("provider failed"))

    with pytest.raises(RuntimeError, match="socket close failed"):
        await probe.close()

    assert not probe._event_tasks.tasks()
    assert len(bus.events) == 1


@pytest.mark.asyncio
async def test_drain_emit_tasks_awaits_pending():
    """Teardown awaits in-flight emit tasks so none dangle past close."""
    bus = _RecordingBus()
    probe = _Probe(WebSocketTTSConfig(event_bus=bus))

    probe._emit_provider_error(RuntimeError("boom"), code=7)
    assert len(probe._event_tasks.tasks()) == 1  # scheduled, not yet awaited

    await probe._drain_emit_tasks()

    assert not probe._event_tasks.tasks()
    assert len(bus.events) == 1


async def _reported(probe: _Probe, bus: _RecordingBus) -> BaseException:
    await probe._drain_emit_tasks()
    [error] = bus.events
    assert isinstance(error, Error)
    return error.exception


async def test_a_server_error_without_a_text_is_an_unknown_error() -> None:
    bus = _RecordingBus()
    probe = _Probe(WebSocketTTSConfig(event_bus=bus))
    probe._report_server_error(None, code="E1")

    exc = await _reported(probe, bus)
    assert str(exc) == "Probe TTS error: unknown error"
    assert "code=E1" in exc.__notes__


@pytest.mark.parametrize("name", ["cartesia", "deepgram", "elevenlabs"])
async def test_a_refusal_is_reported_with_the_close_code_of_the_server(name: str) -> None:
    async def refuse(connection: ServerConnection) -> None:
        await connection.recv()
        await connection.close(1008, "model not allowed")

    bus = EventBus()
    errors: list[Error] = []
    bus.subscribe(Error, errors.append)
    async with serve(refuse, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        tts = create_tts(
            name,
            api_key="k",
            base_url=f"ws://127.0.0.1:{port}",
            reconnect_max_retries=0,
            event_bus=bus,
        )
        with pytest.raises(ConnectionError):
            await anext(aiter(tts.synthesize("Hello")))
        await tts.close()

    synthesis_error = errors[-1].exception
    assert "ws_close_code=1008" in synthesis_error.__notes__
    assert "model not allowed" in str(synthesis_error.__cause__)


_CONFIGS = [CartesiaTTSConfig, DeepgramTTSConfig, ElevenLabsTTSConfig]


@pytest.mark.parametrize("config_type", _CONFIGS)
@pytest.mark.parametrize("name", ["warmup_timeout_s", "sample_rate"])
@pytest.mark.parametrize("value", [0, -1, float("inf"), True, "16000"])
def test_config_rejects_values_that_are_not_positive(
    config_type: type[WebSocketTTSConfig], name: str, value: object
) -> None:
    with pytest.raises(ValueError, match=f"{config_type.__name__}.{name} must be a positive"):
        config_type(**{name: value})


@pytest.mark.parametrize(
    ("config_type", "phone_rate", "browser_rate"),
    [
        (CartesiaTTSConfig, 8000, 24000),
        (DeepgramTTSConfig, 8000, 24000),
        (ElevenLabsTTSConfig, 16000, 44100),
    ],
)
def test_the_session_picks_the_lowest_rate_that_is_enough(
    config_type: type[WebSocketTTSConfig], phone_rate: int, browser_rate: int
) -> None:
    config = config_type(api_key="k")

    phone = config.with_output_format(PCM16_MONO_8K)
    assert (phone.sample_rate, phone.output_format) == (phone_rate, PCM16_MONO_8K)
    browser = config.with_output_format(PCM16_MONO_48K)
    assert (browser.sample_rate, browser.output_format) == (browser_rate, PCM16_MONO_48K)


@pytest.mark.parametrize("config_type", _CONFIGS)
def test_a_chosen_rate_or_format_wins(config_type: type[WebSocketTTSConfig]) -> None:
    assert config_type(sample_rate=16000).with_output_format(PCM16_MONO_8K).sample_rate == 16000
    chosen = config_type(output_format=PCM16_MONO_48K)
    assert chosen.with_output_format(PCM16_MONO_24K) is chosen
