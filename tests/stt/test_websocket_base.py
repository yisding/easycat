"""What the streaming speech-to-text providers share: the socket of a stream, and its audio.

How errors get to the event bus is in ``tests/providers/test_provider_errors.py``.
"""

from __future__ import annotations

import asyncio
import struct
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import pytest

from easycat._internal.concurrency import RuntimeSupervisor
from easycat._internal.task_scope import RuntimeScope
from easycat.audio.format import PCM16_MONO_16K, AudioChunk, AudioFormat
from easycat.events import Error, ErrorStage, EventBus, ReconnectAttempt, ReconnectSuccess
from easycat.reconnecting_ws import ReconnectConfig
from easycat.stt._websocket_base import WebSocketSTTBase
from tests.stt._fake_socket import FakeServer, FakeSocket, until


class _Socket:
    """In place of ``ReconnectingWebSocket``. It gives *messages* and then waits to be closed."""

    reconnect_exhaustion_reason = None

    def __init__(
        self,
        *messages: str,
        connects: bool = True,
        failing_closes: int = 0,
        lost_after: int | None = None,
    ) -> None:
        self.messages = messages
        self.connecting = asyncio.Event()
        self.closes = 0
        self.died_abnormally = lost_after is not None
        self.reconnect_attempts_exhausted = lost_after
        self._connects = connects
        self._failing_closes = failing_closes
        self._closed = asyncio.Event()

    async def connect(self) -> None:
        self.connecting.set()
        if not self._connects:
            await asyncio.Event().wait()

    async def recv_iter(self) -> AsyncIterator[str]:
        for message in self.messages:
            yield message
        if not self.died_abnormally:
            await self._closed.wait()

    async def close(self) -> None:
        self.closes += 1
        if self.closes <= self._failing_closes:
            raise RuntimeError("could not close")
        self._closed.set()


class _Probe(WebSocketSTTBase):
    """A provider that connects at the start and closes at the end."""

    _provider_error_name = "probe"
    _provider_log_label = "Probe"
    _provider_name = "probe_stt"

    def __init__(self, server: Callable[..., Awaitable[Any]] | None = None) -> None:
        super().__init__()
        self._server = server
        self.audio: list[AudioChunk] = []
        self.received: list[str] = []
        self.starts = self.ends = 0

    async def connect(self) -> Any:
        async def configure() -> None: ...

        return await self._connect_websocket(
            url="wss://probe.invalid",
            headers={},
            connect_fn=self._server,
            on_reconnect=configure,
        )

    async def _on_start(self) -> None:
        self.starts += 1
        await self.connect()

    async def _on_audio(self, chunk: AudioChunk) -> None:
        self.audio.append(chunk)

    async def _on_end(self) -> None:
        self.ends += 1
        await self._close_active_websocket(close_before_drain=True)

    def _handle_json_message(self, msg: dict[str, Any]) -> None:
        if "text" not in msg:
            raise ValueError("invalid provider frame")
        self.received.append(msg["text"])


@pytest.fixture
def use_sockets(monkeypatch: pytest.MonkeyPatch) -> Callable[..., None]:
    """The provider gets these instead of a real ``ReconnectingWebSocket``, one by one."""

    def use(*sockets: _Socket) -> None:
        remaining = iter(sockets)
        monkeypatch.setattr(
            "easycat.stt._websocket_base.ReconnectingWebSocket",
            lambda *_args, **_settings: next(remaining),
        )

    return use


def _bus() -> tuple[EventBus, list[Any]]:
    bus = EventBus()
    events: list[Any] = []
    for kind in (Error, ReconnectAttempt, ReconnectSuccess):
        bus.subscribe(kind, events.append)
    return bus, events


# ── A start or an end that fails ─────────────────────────────────


async def test_a_start_that_is_cancelled_closes_its_socket(
    use_sockets: Callable[..., None],
) -> None:
    hanging, working = _Socket(connects=False), _Socket()
    use_sockets(hanging, working)
    probe = _Probe()
    starting = asyncio.create_task(probe.start_stream())
    await hanging.connecting.wait()
    starting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await starting

    assert hanging.closes
    assert probe._ws is None
    assert probe._receive_task is None

    await probe.start_stream()
    assert probe._ws is working
    await probe.end_stream()
    assert working.closes


async def test_the_next_start_closes_the_socket_that_a_failed_start_could_not_close(
    use_sockets: Callable[..., None],
) -> None:
    class FailsOnce(_Probe):
        async def _on_start(self) -> None:
            await super()._on_start()
            if self.starts == 1:
                raise RuntimeError("the start failed")

    stuck, working = _Socket(failing_closes=1), _Socket()
    use_sockets(stuck, working)
    probe = FailsOnce()

    with pytest.raises(RuntimeError, match="the start failed") as failure:
        await probe.start_stream()
    assert str(failure.value.__cause__) == "could not close"
    assert probe._ws is stuck
    assert probe._receive_task is not None
    assert probe._start_cleanup.pending is True

    await probe.start_stream()
    assert stuck.closes >= 2
    assert probe._ws is working
    assert probe._start_cleanup.pending is False
    await probe.end_stream()


async def test_the_next_start_closes_the_socket_that_a_failed_end_could_not_close(
    use_sockets: Callable[..., None],
) -> None:
    """It only closes the socket. The turn has ended already."""
    stuck, working = _Socket(failing_closes=1), _Socket()
    use_sockets(stuck, working)
    probe = _Probe()
    await probe.start_stream()

    with pytest.raises(RuntimeError, match="could not close"):
        await probe.end_stream()
    assert probe._ws is stuck
    assert probe._end_cleanup.pending is True

    await probe.start_stream()
    assert stuck.closes >= 2
    assert probe._ws is working
    assert probe._end_cleanup.pending is False
    assert probe.ends == 1
    await probe.end_stream()


@pytest.mark.parametrize("failing", ["start", "end"])
async def test_who_hears_of_the_error_can_close_the_provider(failing: str) -> None:
    """The subscriber runs while start or end still fails, and must not wait for itself."""

    class Fails(_Probe):
        async def _on_start(self) -> None:
            self._ws = socket  # type: ignore[assignment]
            if failing == "start":
                self._fail()

        async def _on_end(self) -> None:
            self.ends += 1
            self._fail()

        def _fail(self) -> None:
            error = RuntimeError("it failed")
            self._emit_provider_error(error)
            raise error

    async def close_provider(_error: Error) -> None:
        await probe.close()
        closed.set()

    socket, closed, bus = _Socket(), asyncio.Event(), EventBus()
    bus.subscribe(Error, close_provider)
    probe = Fails()
    probe.set_event_bus(bus)
    if failing == "end":
        await probe.start_stream()

    with pytest.raises(RuntimeError, match="it failed"):
        await asyncio.wait_for(getattr(probe, f"{failing}_stream")(), timeout=1)

    assert closed.is_set()
    assert socket.closes
    assert probe.ends == (1 if failing == "end" else 0)
    assert probe._ws is None
    assert not probe._start_cleanup.pending
    assert not probe._end_cleanup.pending
    assert not probe._event_tasks.tasks()
    assert not probe._lifecycle_lock.locked()


async def test_closing_does_not_wait_forever_for_the_receive_loop() -> None:
    async def never_ends() -> None:
        await asyncio.Event().wait()

    probe = _Probe()
    probe._close_timeout = 0.01
    probe._ws = socket = _Socket()  # type: ignore[assignment]
    probe._receive_task = receiving = asyncio.create_task(never_ends())

    await asyncio.wait_for(probe._close_active_websocket(close_before_drain=True), timeout=1)

    assert receiving.cancelled()
    assert socket.closes
    assert probe._ws is None
    assert probe._receive_task is None


async def test_closing_delivers_the_errors_first(use_sockets: Callable[..., None]) -> None:
    use_sockets(_Socket())
    bus, events = _bus()
    probe = _Probe()
    probe.set_event_bus(bus)
    await probe.start_stream()

    probe._emit_provider_error(RuntimeError("the last one"))
    assert events == []
    await probe.close()

    assert [str(error.exception) for error in events] == ["the last one"]
    assert not probe._event_tasks.tasks()


# ── Audio ────────────────────────────────────────────────────────

_STEREO = AudioFormat(sample_rate=16000, channels=2, sample_width=2)


def _samples(*values: int, timestamp: float = 0.0) -> AudioChunk:
    return AudioChunk(
        data=struct.pack(f"<{len(values)}h", *values), format=_STEREO, timestamp=timestamp
    )


@pytest.fixture
async def probe(use_sockets: Callable[..., None]) -> AsyncIterator[_Probe]:
    """A provider with an open stream."""
    use_sockets(_Socket(), _Socket())
    probe = _Probe()
    await probe.start_stream()
    yield probe
    await probe.end_stream()


async def test_a_provider_gets_mono_audio(probe: _Probe) -> None:
    await probe.send_audio(_samples(1200, -1200, -900, 700, timestamp=1.25))

    [chunk] = probe.audio
    assert chunk.data == struct.pack("<2h", 0, -100)
    assert chunk.format == PCM16_MONO_16K
    assert chunk.timestamp == 1.25


async def test_a_chunk_can_end_between_the_two_channels(probe: _Probe) -> None:
    await probe.send_audio(_samples(100, 300, 1000))
    await probe.send_audio(_samples(2000, 3000, 4000))

    assert [chunk.data for chunk in probe.audio] == [
        struct.pack("<h", 200),
        struct.pack("<2h", 1500, 3500),
    ]
    assert probe._source_frame_carry == b""


async def test_the_rest_of_a_chunk_does_not_get_into_the_next_stream(probe: _Probe) -> None:
    await probe.send_audio(_samples(100))
    assert probe.audio == []
    await probe.end_stream()
    await probe.start_stream()

    await probe.send_audio(_samples(300, 500))

    assert [chunk.data for chunk in probe.audio] == [struct.pack("<h", 400)]


async def test_only_pcm16_audio_is_accepted(probe: _Probe) -> None:
    eight_bit = AudioFormat(sample_rate=16000, channels=1, sample_width=1)
    with pytest.raises(ValueError, match="PCM16"):
        await probe.send_audio(AudioChunk(data=b"\x80", format=eight_bit))


# ── What the receive loop reports ────────────────────────────────


@pytest.mark.parametrize("lost_after", [None, 3])
async def test_a_lost_connection_is_an_error_and_a_regular_end_is_not(
    lost_after: int | None,
) -> None:
    bus, events = _bus()
    probe = _Probe()
    probe.set_event_bus(bus)
    probe._ws = socket = _Socket(lost_after=lost_after)  # type: ignore[assignment]
    await socket.close()

    await probe._receive_loop()
    await probe._drain_emit_tasks()

    if lost_after is None:
        assert events == []
    else:
        [error] = events
        assert (error.stage, error.code) == (ErrorStage.STT, "EASYCAT_E305")
        assert "after 3 attempt" in str(error.exception)
    assert probe._event_queue.get_nowait() is None, "events() ends in both cases"


async def test_a_receive_loop_that_ends_late_does_not_end_the_next_stream() -> None:
    probe = _Probe()
    probe._ws = socket = _Socket()  # type: ignore[assignment]
    receiving = asyncio.create_task(probe._receive_loop())
    await asyncio.sleep(0)
    its_stream, next_stream = probe._event_queue, asyncio.Queue()
    probe._event_queue = next_stream

    await socket.close()
    await receiving

    assert its_stream.get_nowait() is None
    assert next_stream.empty()


async def test_a_bad_message_is_an_error_and_the_next_ones_still_count() -> None:
    bus, events = _bus()
    probe = _Probe()
    probe.set_event_bus(bus)
    socket = _Socket('{"bad": true}', '{"text": "still received"}')
    probe._ws = socket  # type: ignore[assignment]
    await socket.close()

    await probe._receive_loop()
    await probe._drain_emit_tasks()

    assert probe.received == ["still received"]
    [error] = events
    assert (error.stage, error.provider) == (ErrorStage.STT, "probe")
    assert str(error.exception) == "invalid provider frame"
    assert {"phase=receive_frame", "frame_type=json"} <= set(error.exception.__notes__)


async def test_a_drop_is_reported_and_the_stream_goes_on() -> None:
    session = RuntimeScope.create_root(
        name="session",
        root_id="session:test",
        supervisor=RuntimeSupervisor(capacity=1),
        survivor_capacity=1,
    )
    dropped, new = FakeSocket(), FakeSocket('{"text": "after the drop"}')
    dropped.drop()
    probe = _Probe(server := FakeServer(dropped, new))
    probe.set_runtime_scope(session, name="stt-provider-runtime")
    bus, events = _bus()
    probe.set_event_bus(bus)

    ws = await probe.connect()
    assert probe._receive_task in session.tasks("stt_receive_loop")
    assert "stt-receive" in session.cohorts(force=False)
    await until(lambda: bool(probe.received))
    await probe._drain_emit_tasks()

    assert probe.received == ["after the drop"]
    assert len(server.urls) == 2
    connected = [ReconnectAttempt, ReconnectSuccess]
    assert [type(event) for event in events] == [*connected, Error, *connected]
    error = events[2]
    assert (error.stage, error.code) == (ErrorStage.STT, "EASYCAT_E304")
    assert "1006" in str(error.exception)
    assert "abnormal" in str(error.exception)
    assert ws.died_abnormally is False

    await probe._close_active_websocket(close_before_drain=True)
    assert session.tasks("stt_receive_loop") == ()
    await session.close()


async def test_a_drop_without_a_new_connection_ends_the_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def one_quick_retry(**settings: Any) -> ReconnectConfig:
        return ReconnectConfig(
            max_retries=1, base_delay=0.001, max_delay=0.001, jitter_factor=0.0, **settings
        )

    monkeypatch.setattr("easycat.stt._websocket_base.ReconnectConfig", one_quick_retry)
    dropped = FakeSocket()
    dropped.drop()
    probe = _Probe(server := FakeServer(dropped))
    bus, events = _bus()
    probe.set_event_bus(bus)

    ws = await probe.connect()
    assert probe._receive_task is not None
    await probe._receive_task
    await probe._drain_emit_tasks()

    errors = [event for event in events if isinstance(event, Error)]
    assert [error.code for error in errors] == ["EASYCAT_E304", "EASYCAT_E305"]
    assert "after 2 attempt" in str(errors[1].exception)
    assert ws.died_abnormally is True
    assert ws.reconnect_attempts_exhausted == 2
    assert ws.reconnect_exhaustion_reason == "failed reconnect attempts"
    assert len(server.urls) == 3
    assert probe._event_queue.get_nowait() is None
    await ws.close()
