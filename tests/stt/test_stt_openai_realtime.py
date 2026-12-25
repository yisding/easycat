"""OpenAI Realtime: what it sends, and how a turn ends on a commit.

What it shares with Deepgram Nova is in ``test_persistent_socket.py``.
"""

from __future__ import annotations

import asyncio
import base64
import os
from typing import Any

import pytest

from easycat._internal.concurrency import RuntimeSupervisor
from easycat._internal.task_scope import RuntimeScope
from easycat.events import Error, ErrorStage, EventBus, STTEvent, STTEventType
from easycat.providers import PendingCommitReporter
from easycat.stt.openai_realtime import OpenAIRealtimeSTT, OpenAIRealtimeSTTConfig
from tests.stt._fake_socket import FakeServer, FakeSocket, RealtimeSocket, until
from tests.stt.helpers import collect_stt_events, generate_pcm_sine, make_audio_chunks

_FIRST, _SECOND = make_audio_chunks(generate_pcm_sine(duration_ms=200))
"""Two times 100 ms, which is the least audio that OpenAI accepts in a commit."""


def _short(duration_ms: int) -> Any:
    [chunk] = make_audio_chunks(generate_pcm_sine(duration_ms=duration_ms))
    return chunk


def _stt(*sockets: FakeSocket, **settings: Any) -> OpenAIRealtimeSTT:
    server = FakeServer(*sockets)
    return OpenAIRealtimeSTT(OpenAIRealtimeSTTConfig(api_key="k", ws_connect=server, **settings))


async def _events(stt: OpenAIRealtimeSTT) -> list[tuple[STTEventType, str]]:
    return [(event.type, event.text) async for event in stt.events()]


async def _turn(stt: OpenAIRealtimeSTT, *chunks: Any) -> list[str]:
    return [event.text for event in await collect_stt_events(stt, list(chunks))]


# ── Connecting ───────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("settings", "transcription"),
    [
        ({}, {"model": "gpt-realtime-whisper"}),
        ({"model": "gpt-4o-mini-transcribe"}, {"model": "gpt-4o-mini-transcribe"}),
        ({"language": "es"}, {"model": "gpt-realtime-whisper", "language": "es"}),
        ({"delay": "low"}, {"model": "gpt-realtime-whisper", "delay": "low"}),
    ],
)
async def test_the_first_message_sets_up_the_session(
    settings: dict[str, str], transcription: dict[str, str]
) -> None:
    stt = _stt(socket := RealtimeSocket(), **settings)
    await stt.warmup()

    assert socket.sent == [
        {
            "type": "session.update",
            "session": {
                "type": "transcription",
                "audio": {
                    "input": {
                        "format": {"type": "audio/pcm", "rate": 24000},
                        "transcription": transcription,
                        "turn_detection": None,
                    }
                },
            },
        }
    ]
    await stt.aclose()


@pytest.mark.parametrize(
    ("settings", "url"),
    [
        ({}, "wss://api.openai.com/v1/realtime?intent=transcription"),
        (
            {"base_url": "wss://proxy.example/v1/realtime?foo=bar"},
            "wss://proxy.example/v1/realtime?foo=bar&intent=transcription",
        ),
    ],
)
async def test_the_address_and_the_key(settings: dict[str, str], url: str) -> None:
    server = FakeServer(RealtimeSocket())
    stt = OpenAIRealtimeSTT(
        OpenAIRealtimeSTTConfig(api_key="secret", ws_connect=server, **settings)
    )
    await stt.warmup()

    assert server.urls == [url]
    assert server.headers == {"Authorization": "Bearer secret"}
    await stt.aclose()


async def test_the_session_can_also_be_ready_in_the_older_spelling() -> None:
    def answer(message: Any) -> list[dict[str, Any]]:
        return [{"type": "transcription_session.updated"}] * (message["type"] == "session.update")

    stt = _stt(FakeSocket(answer=answer))
    await asyncio.wait_for(stt.start_stream(), timeout=1)
    await stt.aclose()


@pytest.mark.usefixtures("no_reconnects")
async def test_a_socket_that_closes_before_the_session_is_ready_fails_the_start_at_once() -> None:
    def answer(_message: Any) -> list[Any]:
        socket.hang_up()
        return []

    socket = FakeSocket(answer=answer)
    stt = _stt(socket)
    with pytest.raises(RuntimeError, match="closed before session was ready"):
        await asyncio.wait_for(stt.start_stream(), timeout=1)
    await stt.aclose()


async def test_a_refused_key_is_the_error_even_when_the_socket_closes_first() -> None:
    stt = _stt(RealtimeSocket())

    async def refused_while_sending() -> None:
        stt._handle_json_message({"type": "error", "error": {"message": "Incorrect API key"}})
        raise ConnectionError("the socket is closed")

    stt._send_session_update = refused_while_sending  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="Incorrect API key"):
        await stt.start_stream()
    await stt.aclose()


async def test_a_failed_warmup_leaves_no_task_behind_for_the_session() -> None:
    stt = _stt(RealtimeSocket())

    async def fail() -> None:
        raise ConnectionError("no answer")

    stt._send_session_update = fail  # type: ignore[method-assign]
    await stt.warmup()
    assert stt._runtime_scope is not None
    assert stt._runtime_scope.empty

    session = RuntimeScope.create_root(
        name="session",
        root_id="session:warmup-failure",
        supervisor=RuntimeSupervisor(capacity=1),
        survivor_capacity=1,
    )
    stt.set_runtime_scope(session, name="stt-provider-runtime")

    assert stt._runtime_scope.parent is session
    await stt.aclose()
    await session.close()


# ── Audio and commits ────────────────────────────────────────────


async def test_the_audio_goes_out_at_24_khz_and_the_end_commits_it() -> None:
    stt = _stt(socket := RealtimeSocket())

    assert await _turn(stt, _FIRST) == ["turn 1"]

    _setup, *audio, commit = socket.sent
    assert {message["type"] for message in audio} == {"input_audio_buffer.append"}
    pcm = b"".join(base64.b64decode(message["audio"]) for message in audio)
    assert len(pcm) == len(_FIRST.data) * 24_000 // 16_000
    assert commit == {"type": "input_audio_buffer.commit"}
    await stt.aclose()


async def test_a_turn_can_have_more_than_one_commit() -> None:
    stt = _stt(RealtimeSocket())
    await stt.start_stream()
    await stt.send_audio(_FIRST)
    assert await stt.commit_segment() is True
    await stt.send_audio(_SECOND)
    await stt.end_stream()

    assert [text for _, text in await _events(stt)] == ["turn 1", "turn 2"]
    await stt.aclose()


async def test_a_commit_waits_for_the_answer_to_the_one_before() -> None:
    stt = _stt(socket := RealtimeSocket(answers=False), final_transcript_timeout_s=5.0)
    await stt.start_stream()
    await stt.send_audio(_FIRST)
    assert await stt.commit_segment()
    await stt.send_audio(_SECOND)

    second = asyncio.create_task(stt.commit_segment())
    await asyncio.sleep(0)
    assert socket.commits == 1
    socket.push(socket.final("first"))
    assert await asyncio.wait_for(second, timeout=1)
    assert socket.commits == 2

    ending = asyncio.create_task(stt.end_stream())
    await asyncio.sleep(0)
    assert not ending.done()
    socket.push(socket.final("second"))
    await asyncio.wait_for(ending, timeout=1)

    assert stt._ws is not None
    assert stt._ws.is_connected
    await stt.aclose()


async def test_too_little_audio_is_kept_for_the_next_commit() -> None:
    """OpenAI refuses a commit of less than 100 ms, but it keeps the audio that it has."""
    stt = _stt(socket := RealtimeSocket())
    assert isinstance(stt, PendingCommitReporter)
    await stt.start_stream()
    assert stt.pending_commit_bytes() == 0

    await stt.send_audio(_short(50))
    pending = stt.pending_commit_bytes()
    assert await stt.commit_segment() is False
    assert stt.pending_commit_bytes() == pending
    assert pending > 0
    assert socket.commits == 0

    await stt.send_audio(_short(60))
    assert await stt.commit_segment() is True
    assert stt.pending_commit_bytes() == 0
    assert socket.commits == 1
    await stt.aclose()


async def test_too_little_audio_at_the_end_does_not_get_into_the_next_turn() -> None:
    stt = _stt(socket := RealtimeSocket())

    assert await _turn(stt, _short(20)) == []
    assert socket.sent[-1] == {"type": "input_audio_buffer.clear"}
    assert await _turn(stt, _FIRST) == ["turn 1"]
    assert socket.commits == 1
    await stt.aclose()


async def test_a_turn_without_audio_has_no_events() -> None:
    stt = _stt(socket := RealtimeSocket())
    assert await _turn(stt) == []
    assert socket.commits == 0
    await stt.aclose()


# ── Transcripts ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("completed", "final"), [("hello world.", "hello world."), ("", "hello world")]
)
async def test_the_partials_grow_until_the_final(completed: str, final: str) -> None:
    """A final without text takes the words of the partials."""
    stt = _stt(socket := RealtimeSocket(answers=False))
    await stt.start_stream()
    await stt.send_audio(_FIRST)
    ending = asyncio.create_task(stt.end_stream())
    await until(lambda: socket.commits == 1)
    for message in (socket.partial("hello wor"), socket.partial("ld"), socket.final(completed)):
        socket.push(message)
    await asyncio.wait_for(ending, timeout=0.5)

    assert await _events(stt) == [
        (STTEventType.PARTIAL, "hello wor"),
        (STTEventType.PARTIAL, "hello world"),
        (STTEventType.FINAL, final),
    ]
    await stt.aclose()


async def test_an_error_of_the_server_goes_to_the_event_bus() -> None:
    bus = EventBus()
    errors: list[Error] = []
    bus.subscribe(Error, errors.append)
    stt = _stt(socket := RealtimeSocket(), event_bus=bus)
    await stt.start_stream()
    details = {"message": "buffer too small", "code": "buffer_too_small"}
    socket.push({"type": "error", "error": details})
    await until(lambda: bool(errors))
    await stt.aclose()

    [error] = errors
    assert (error.stage, error.provider) == (ErrorStage.STT, "openai-realtime")
    assert "buffer too small" in str(error.exception)
    assert {"code=buffer_too_small", "buffer_bytes=0"} <= set(error.exception.__notes__)


# ── A final that does not come in time ───────────────────────────


@pytest.mark.parametrize("timeout", [True, 0, -1, float("nan"), float("inf")])
def test_the_timeout_must_be_a_positive_number(timeout: object) -> None:
    with pytest.raises(ValueError, match="final_transcript_timeout_s"):
        OpenAIRealtimeSTTConfig(api_key="k", final_transcript_timeout_s=timeout)


async def test_the_partial_becomes_the_final_and_the_next_turn_gets_a_new_socket() -> None:
    silent, working = RealtimeSocket(answers=False), RealtimeSocket()
    stt = _stt(silent, working, final_transcript_timeout_s=0.01)
    await stt.start_stream()
    await stt.send_audio(_FIRST)
    silent.push(silent.partial("almost all"))
    await stt.end_stream()

    assert await _events(stt) == [
        (STTEventType.PARTIAL, "almost all"),
        (STTEventType.FINAL, "almost all"),
    ]
    assert silent.close_code == 1000
    assert await _turn(stt, _FIRST) == ["turn 1"]
    await stt.aclose()


@pytest.mark.parametrize(
    ("partial", "expected"),
    [
        ("hello", [(STTEventType.PARTIAL, "hello"), (STTEventType.FINAL, "hello")]),
        # Nothing took the place of the final, so it still counts.
        ("", [(STTEventType.FINAL, "hello there")]),
    ],
)
async def test_a_late_final_does_not_repeat_the_partial(
    partial: str, expected: list[tuple[STTEventType, str]]
) -> None:
    stt = _stt(socket := RealtimeSocket(answers=False), final_transcript_timeout_s=0.01)
    events: list[STTEvent] = []
    stt._emit_event = events.append  # type: ignore[method-assign]
    await stt.start_stream()
    await stt.send_audio(_FIRST)
    stt._handle_json_message(dict(socket.partial(partial)))
    assert await stt._send_commit(wait_for_final=True) is True

    # The words that are still on their way end with the late final.
    late = [socket.partial(" there")] if partial else []
    for message in (*late, socket.final("hello there")):
        stt._handle_json_message(dict(message))
    for message in (socket.partial("the"), socket.final("the next")):
        stt._handle_json_message(dict(message))

    heard = [(event.type, event.text) for event in events]
    assert [event for event in heard if event != (STTEventType.PARTIAL, " there")] == [
        *expected,
        (STTEventType.PARTIAL, "the"),
        (STTEventType.FINAL, "the next"),
    ]
    await stt.aclose()


async def test_a_new_connection_ends_the_wait_with_the_partial() -> None:
    dropped, new = RealtimeSocket(answers=False), RealtimeSocket()
    stt = _stt(dropped, new, final_transcript_timeout_s=5.0)
    await stt.start_stream()
    await stt.send_audio(_FIRST)
    dropped.push(dropped.partial("before the drop"))
    ending = asyncio.create_task(stt.end_stream())
    await until(lambda: dropped.commits == 1)

    dropped.drop()
    await asyncio.wait_for(ending, timeout=1)

    assert (await _events(stt))[-1] == (STTEventType.FINAL, "before the drop")
    assert new.commits == 0
    assert stt.pending_commit_bytes() == 0
    await stt.aclose()


async def test_a_new_connection_has_none_of_the_audio_so_there_is_nothing_to_commit() -> None:
    dropped, new = RealtimeSocket(), RealtimeSocket()
    stt = _stt(dropped, new)
    await stt.start_stream()
    await stt.send_audio(_FIRST)
    assert stt.pending_commit_bytes() > 0

    dropped.drop()
    await until(lambda: bool(new.sent))

    assert stt.pending_commit_bytes() == 0
    await stt.end_stream()
    assert [message["type"] for message in new.sent] == ["session.update"]
    await stt.aclose()


# ── Closing ──────────────────────────────────────────────────────


async def test_a_stream_starts_only_when_the_failed_close_of_the_last_one_has_worked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stt = _stt()
    closes = 0

    async def fail_once(*, close_before_drain: bool = False) -> None:
        nonlocal closes
        assert close_before_drain
        closes += 1
        if closes == 1:
            raise RuntimeError("could not close")

    async def connect() -> None: ...

    monkeypatch.setattr(stt, "_close_active_websocket", fail_once)
    monkeypatch.setattr(stt, "_open_connection", connect)
    stt._running = True
    # A final that did not come in time makes end_stream() close the socket.
    stt._final_wait_timed_out = True

    with pytest.raises(RuntimeError, match="could not close"):
        await stt.end_stream()
    assert stt._end_cleanup.pending is True

    await stt.start_stream()
    assert closes == 2
    assert stt._end_cleanup.pending is False
    await stt.end_stream()


# ── Live integration ─────────────────────────────────────────────


@pytest.mark.integration_live
@pytest.mark.provider_openai
@pytest.mark.surface_stt
async def test_live_openai_realtime_stt() -> None:
    """A tone is no speech, so this checks only the key and the set-up of the session."""
    api_key = os.environ.get("OPENAI_API_KEY")
    if not api_key:
        pytest.skip("OPENAI_API_KEY not set")

    stt = OpenAIRealtimeSTT(OpenAIRealtimeSTTConfig(api_key=api_key))
    try:
        await collect_stt_events(stt, make_audio_chunks(generate_pcm_sine(duration_ms=500)))
    finally:
        await stt.aclose()
