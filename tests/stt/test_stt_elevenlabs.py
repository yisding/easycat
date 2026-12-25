"""Tests for the ElevenLabs STT provider."""

from __future__ import annotations

import asyncio
import json
from typing import Self

import pytest

from easycat.events import Error, EventBus, STTEventType
from easycat.stt import elevenlabs as elevenlabs_provider
from easycat.stt.elevenlabs import ElevenLabsSTT, ElevenLabsSTTConfig
from tests.stt._fake_socket import FakeServer, FakeSocket
from tests.stt.helpers import collect_stt_events, generate_pcm_sine, make_audio_chunks


class MockWebSocket:
    """Mock WebSocket connection for ElevenLabs tests."""

    def __init__(self, messages: list[str] | None = None) -> None:
        self.messages = messages or []
        self.sent: list[str] = []
        self._closed = False
        self._iter_index = 0

    async def send(self, data: str) -> None:
        self.sent.append(data)

    async def close(self) -> None:
        self._closed = True

    def __aiter__(self):
        return self

    async def __anext__(self) -> str:
        if self._iter_index >= len(self.messages):
            raise StopAsyncIteration
        msg = self.messages[self._iter_index]
        self._iter_index += 1
        return msg


def _el_transcript(
    text: str,
    is_final: bool = False,
    confidence: float | None = None,
    language: str | None = None,
    words: list[dict] | None = None,
) -> str:
    """Create an ElevenLabs-format transcript message."""
    msg_type = "committed_transcript" if is_final else "partial_transcript"
    msg: dict = {"message_type": msg_type, "text": text}
    if confidence is not None:
        msg["confidence"] = confidence
    if language:
        msg["language_code"] = language
    if words:
        msg["message_type"] = "committed_transcript_with_timestamps"
        msg["words"] = words
    return json.dumps(msg)


def _make_el_stt_realtime(
    messages: list[str] | None = None,
) -> tuple[ElevenLabsSTT, MockWebSocket, dict[str, str]]:
    """Create an ElevenLabs realtime STT with a mocked WebSocket."""
    ws = MockWebSocket(messages or [])
    connect_meta: dict[str, str] = {}

    async def mock_connect(url: str, **kwargs) -> MockWebSocket:
        connect_meta["url"] = url
        return ws

    config = ElevenLabsSTTConfig(
        api_key="test-key",
        ws_connect=mock_connect,
        final_transcript_timeout_s=0.05,
    )
    return ElevenLabsSTT(config), ws, connect_meta


@pytest.mark.asyncio
async def test_elevenlabs_realtime_partial_and_final():
    messages = [
        _el_transcript("hel", is_final=False),
        _el_transcript("hello world", is_final=True, confidence=0.9, language="deu"),
    ]
    stt, _ws, _ = _make_el_stt_realtime(messages)

    pcm = generate_pcm_sine(duration_ms=200)
    events = await collect_stt_events(stt, make_audio_chunks(pcm))

    assert len(events) == 2
    assert (events[0].type, events[0].text) == (STTEventType.PARTIAL, "hel")
    assert (events[1].type, events[1].text) == (STTEventType.FINAL, "hello world")
    assert (events[1].confidence, events[1].language) == (0.9, "deu")


@pytest.mark.asyncio
async def test_elevenlabs_realtime_connects_with_query_params():
    stt, _ws, connect_meta = _make_el_stt_realtime([])

    await stt.start_stream()
    chunk = make_audio_chunks(generate_pcm_sine(duration_ms=100), chunk_duration_ms=100)[0]
    await stt.send_audio(chunk)
    await stt.end_stream()

    url = connect_meta["url"]
    assert "/v1/speech-to-text/realtime?" in url
    assert "model_id=scribe_v2_realtime" in url
    assert "audio_format=pcm_16000" in url
    # Built-in VAD commit strategy is the default for the realtime model.
    assert "commit_strategy=vad" in url


@pytest.mark.asyncio
async def test_elevenlabs_realtime_vad_tuning_in_query_params():
    ws = MockWebSocket([])
    connect_meta: dict[str, str] = {}

    async def mock_connect(url: str, **kwargs) -> MockWebSocket:
        connect_meta["url"] = url
        return ws

    config = ElevenLabsSTTConfig(
        api_key="k",
        ws_connect=mock_connect,
        commit_strategy="vad",
        vad_threshold=0.5,
        vad_silence_threshold_secs=1.2,
        min_speech_duration_ms=120,
        min_silence_duration_ms=80,
    )
    stt = ElevenLabsSTT(config)
    await stt.start_stream()
    await stt.end_stream()

    url = connect_meta["url"]
    assert "commit_strategy=vad" in url
    assert "vad_threshold=0.5" in url
    assert "vad_silence_threshold_secs=1.2" in url
    assert "min_speech_duration_ms=120" in url
    assert "min_silence_duration_ms=80" in url


@pytest.mark.asyncio
async def test_elevenlabs_realtime_manual_strategy_omits_vad_params():
    ws = MockWebSocket([])
    connect_meta: dict[str, str] = {}

    async def mock_connect(url: str, **kwargs) -> MockWebSocket:
        connect_meta["url"] = url
        return ws

    config = ElevenLabsSTTConfig(
        api_key="k",
        ws_connect=mock_connect,
        commit_strategy="manual",
        vad_threshold=0.5,
    )
    stt = ElevenLabsSTT(config)
    await stt.start_stream()
    await stt.end_stream()

    url = connect_meta["url"]
    assert "commit_strategy=manual" in url
    assert "vad_threshold" not in url


@pytest.mark.asyncio
async def test_elevenlabs_realtime_sends_audio_as_base64():
    stt, ws, _ = _make_el_stt_realtime([])

    pcm = generate_pcm_sine(duration_ms=100)
    chunks = make_audio_chunks(pcm, chunk_duration_ms=100)

    await stt.start_stream()
    for c in chunks:
        await stt.send_audio(c)
    await stt.end_stream()

    # Audio messages should be base64-encoded JSON
    audio_msgs = [json.loads(s) for s in ws.sent if '"input_audio_chunk"' in s]
    assert len(audio_msgs) >= 1
    assert audio_msgs[0]["message_type"] == "input_audio_chunk"
    assert "audio_base_64" in audio_msgs[0]
    assert audio_msgs[0]["commit"] is False
    assert audio_msgs[0]["sample_rate"] == 16000


@pytest.mark.asyncio
async def test_elevenlabs_realtime_sends_stop():
    stt, ws, _ = _make_el_stt_realtime([])

    await stt.start_stream()
    chunk = make_audio_chunks(generate_pcm_sine(duration_ms=100), chunk_duration_ms=100)[0]
    await stt.send_audio(chunk)
    await stt.end_stream()

    json_sent = [json.loads(s) for s in ws.sent]
    stop_msgs = [
        m
        for m in json_sent
        if m.get("message_type") == "input_audio_chunk" and m.get("commit") is True
    ]
    assert len(stop_msgs) == 1


@pytest.mark.asyncio
async def test_elevenlabs_realtime_close_failure_blocks_restart_until_cleanup_retry(
    monkeypatch,
):
    stt = ElevenLabsSTT(ElevenLabsSTTConfig(api_key="test-key"))
    close_calls = 0

    async def fail_once_close(*, close_before_drain: bool = False) -> None:
        nonlocal close_calls
        assert close_before_drain is True
        close_calls += 1
        if close_calls == 1:
            raise RuntimeError("socket close failed")

    async def start_replacement() -> None:
        return None

    monkeypatch.setattr(stt, "_close_active_websocket", fail_once_close)
    monkeypatch.setattr(stt, "_on_start", start_replacement)
    stt._running = True

    with pytest.raises(RuntimeError, match="socket close failed"):
        await stt.end_stream()

    assert stt._failed_end_cleanup_pending is True
    assert close_calls == 1

    await stt.start_stream()

    assert close_calls == 2
    assert stt._failed_end_cleanup_pending is False
    assert stt._running is True
    await stt.end_stream()


@pytest.mark.asyncio
async def test_elevenlabs_realtime_commit_segment_keeps_stream_open_for_later_audio():
    messages = [
        _el_transcript("hello", is_final=True),
        _el_transcript("world", is_final=True),
    ]
    stt, ws, _ = _make_el_stt_realtime(messages)

    collected = []
    await stt.start_stream()

    async def _collect() -> None:
        async for event in stt.events():
            collected.append(event)

    collect_task = asyncio.create_task(_collect())
    chunk = make_audio_chunks(generate_pcm_sine(duration_ms=100), chunk_duration_ms=100)[0]

    await stt.send_audio(chunk)
    assert await stt.commit_segment() is True
    await stt.send_audio(chunk)
    await stt.end_stream()
    await collect_task

    finals = [event.text for event in collected if event.type == STTEventType.FINAL]
    assert finals == ["hello", "world"]

    json_sent = [json.loads(s) for s in ws.sent]
    commit_msgs = [
        m
        for m in json_sent
        if m.get("message_type") == "input_audio_chunk" and m.get("commit") is True
    ]
    assert len(commit_msgs) == 2


def test_elevenlabs_realtime_url_carries_keyterms_and_no_verbatim():
    config = ElevenLabsSTTConfig(
        api_key="k",
        keyterms=["EasyCat", "Cartesia"],
        no_verbatim=True,
    )
    url = ElevenLabsSTT(config)._build_ws_url()

    # keyterms is one repeated query param per term.
    assert url.count("keyterms=") == 2
    assert "keyterms=EasyCat" in url
    assert "keyterms=Cartesia" in url
    assert "no_verbatim=true" in url


def test_elevenlabs_realtime_url_omits_keyterms_and_verbatim_by_default():
    url = ElevenLabsSTT(ElevenLabsSTTConfig(api_key="k"))._build_ws_url()
    assert "keyterms=" not in url
    assert "no_verbatim" not in url


def test_elevenlabs_realtime_url_carries_language_detection_and_zero_retention():
    config = ElevenLabsSTTConfig(
        api_key="k",
        include_language_detection=True,
        enable_logging=False,
    )
    url = ElevenLabsSTT(config)._build_ws_url()
    assert "include_language_detection=true" in url
    assert "enable_logging=false" in url
    # language_code is only delivered on *_with_timestamps events, so enabling
    # language detection must force include_timestamps on (else it's inert).
    assert "include_timestamps=true" in url


def test_elevenlabs_realtime_url_omits_logging_and_language_detection_by_default():
    # Defaults keep the server defaults: logging on, no language detection.
    url = ElevenLabsSTT(ElevenLabsSTTConfig(api_key="k"))._build_ws_url()
    assert "enable_logging" not in url
    assert "include_language_detection" not in url


def test_elevenlabs_rejects_too_many_keyterms():
    with pytest.raises(ValueError, match="at most 50 terms"):
        ElevenLabsSTTConfig(api_key="k", keyterms=[f"t{i}" for i in range(51)])


def test_elevenlabs_rejects_overlong_keyterm():
    with pytest.raises(ValueError, match="<= 20 characters"):
        ElevenLabsSTTConfig(api_key="k", keyterms=["x" * 21])


@pytest.mark.parametrize("rate", [12345, 0, -5, True, 16000.0])
def test_elevenlabs_stt_config_rejects_unsupported_sample_rate(rate: object) -> None:
    with pytest.raises(ValueError, match="sample_rate"):
        ElevenLabsSTTConfig(api_key="k", sample_rate=rate)


@pytest.mark.parametrize("rate", [8000, 16000, 22050, 24000, 44100, 48000])
def test_elevenlabs_stt_config_accepts_supported_realtime_sample_rates(rate: int) -> None:
    config = ElevenLabsSTTConfig(api_key="k", sample_rate=rate)

    assert f"audio_format=pcm_{rate}&" in ElevenLabsSTT(config)._build_ws_url()


@pytest.mark.parametrize("commit_strategy", ["", "vda", "auto", 1, None])
def test_elevenlabs_stt_config_rejects_unknown_commit_strategy(commit_strategy):
    with pytest.raises(ValueError, match=r"commit_strategy must be 'vad' or 'manual'"):
        ElevenLabsSTTConfig(api_key="k", commit_strategy=commit_strategy)


def test_elevenlabs_stt_config_normalizes_commit_strategy():
    config = ElevenLabsSTTConfig(
        api_key="k",
        commit_strategy=" VAD ",
    )

    assert config.commit_strategy == "vad"
    assert config.model == "scribe_v2_realtime"


@pytest.mark.parametrize("timeout", [True, 0, -1, float("nan"), float("inf")])
def test_elevenlabs_config_rejects_invalid_final_timeout(timeout: object) -> None:
    with pytest.raises(ValueError, match="final_transcript_timeout_s"):
        ElevenLabsSTTConfig(api_key="k", final_transcript_timeout_s=timeout)


@pytest.mark.asyncio
async def test_elevenlabs_empty_committed_transcript_acknowledges_without_final():
    """A silence-only commit releases its waiter without emitting empty text."""
    stt = ElevenLabsSTT(ElevenLabsSTTConfig(api_key="k"))
    final_received = asyncio.Event()
    stt._pending_manual_commits.append(
        elevenlabs_provider._PendingManualCommit(final_received=final_received)
    )
    stt._audio_epoch = 1
    stt._committed_through_epoch = 1
    stt._audio_pending_commit = False

    stt._handle_json_message(
        {
            "message_type": "committed_transcript",
            "text": "",
        }
    )

    assert final_received.is_set()
    assert not stt._pending_manual_commits
    assert stt._committed_through_epoch == 1
    assert stt._audio_pending_commit is False
    assert stt._event_queue.empty()


@pytest.mark.asyncio
async def test_elevenlabs_realtime_vad_commit_clears_pending_no_redundant_commit():
    # In VAD mode (the realtime default) the server emits committed_transcript
    # on its own. Once it does, _audio_pending_commit must be cleared so a
    # later end_stream does not issue a redundant manual commit and block for
    # the full final-transcript timeout waiting on a final that already came.
    ws = MockWebSocket([])

    async def mock_connect(url, **kwargs):
        return ws

    config = ElevenLabsSTTConfig(
        api_key="k",
        ws_connect=mock_connect,
        commit_strategy="vad",
    )
    stt = ElevenLabsSTT(config)

    await stt.start_stream()
    chunk = make_audio_chunks(generate_pcm_sine(duration_ms=100), chunk_duration_ms=100)[0]
    await stt.send_audio(chunk)
    assert stt._audio_pending_commit is True

    # The server transcribes (partial) then VAD-commits the segment it covers.
    stt._handle_json_message(json.loads(_el_transcript("hello", is_final=False)))
    stt._handle_json_message(json.loads(_el_transcript("hello world", is_final=True)))
    assert stt._audio_pending_commit is False

    # Bounded so a regression (redundant commit waiting on a final) fails
    # loudly instead of hanging the suite for the full timeout.
    await asyncio.wait_for(stt.end_stream(), timeout=1.0)

    commit_frames = [
        m
        for m in (json.loads(s) for s in ws.sent if isinstance(s, str))
        if m.get("commit") is True
    ]
    assert commit_frames == []


@pytest.mark.asyncio
async def test_elevenlabs_realtime_vad_commit_without_partial_clears_pending():
    # ElevenLabs can emit a server-driven final without first sending a
    # partial_transcript. The final itself must acknowledge the current audio
    # epoch so end_stream does not send a redundant manual commit.
    ws = MockWebSocket([])

    async def mock_connect(url, **kwargs):
        return ws

    config = ElevenLabsSTTConfig(
        api_key="k",
        ws_connect=mock_connect,
        commit_strategy="vad",
    )
    stt = ElevenLabsSTT(config)

    await stt.start_stream()
    chunk = make_audio_chunks(generate_pcm_sine(duration_ms=100), chunk_duration_ms=100)[0]
    await stt.send_audio(chunk)
    assert stt._audio_pending_commit is True

    stt._handle_json_message(json.loads(_el_transcript("hello world", is_final=True)))
    assert stt._audio_pending_commit is False
    assert stt._committed_through_epoch == stt._audio_epoch

    await asyncio.wait_for(stt.end_stream(), timeout=1.0)

    commit_frames = [
        m
        for m in (json.loads(s) for s in ws.sent if isinstance(s, str))
        if m.get("commit") is True
    ]
    assert commit_frames == []


@pytest.mark.asyncio
async def test_elevenlabs_realtime_vad_commit_without_partial_keeps_newer_audio_pending():
    # If newer audio was streamed before an older no-partial VAD final is
    # processed, the final must not acknowledge that trailing audio.
    config = ElevenLabsSTTConfig(api_key="k")
    stt = ElevenLabsSTT(config)
    stt._ws = MockWebSocket([])
    chunk = make_audio_chunks(generate_pcm_sine(duration_ms=100), chunk_duration_ms=100)[0]

    await stt._on_audio(chunk)
    await stt._on_audio(chunk)
    assert stt._audio_epoch == 2
    assert stt._audio_pending_commit is True

    stt._handle_json_message(json.loads(_el_transcript("segment one", is_final=True)))

    assert stt._committed_through_epoch == 1
    assert stt._audio_pending_commit is True


class Stream:
    """An open stream on a :class:`FakeSocket`. The test plays the server."""

    CHUNK = make_audio_chunks(generate_pcm_sine(duration_ms=100), chunk_duration_ms=100)[0]

    def __init__(self, *spare_sockets: FakeSocket, timeout_s: float = 5.0) -> None:
        self.socket = FakeSocket()
        self.errors: list[Error] = []
        bus = EventBus()
        bus.subscribe(Error, self.errors.append)
        self.stt = ElevenLabsSTT(
            ElevenLabsSTTConfig(
                api_key="k",
                ws_connect=FakeServer(self.socket, *spare_sockets),
                final_transcript_timeout_s=timeout_s,
                event_bus=bus,
            )
        )

    async def __aenter__(self) -> Self:
        await self.stt.start_stream()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.stt.close()

    async def say(self) -> None:
        await self.stt.send_audio(self.CHUNK)

    def transcribe(self, text: str, *, is_final: bool) -> None:
        self.socket.push(_el_transcript(text, is_final=is_final))

    async def settle(self) -> None:
        """Let the provider read everything that the server has sent."""
        for _ in range(20):
            await asyncio.sleep(0)

    @property
    def commits(self) -> int:
        return sum(1 for message in self.socket.sent if message["commit"])

    async def finals(self) -> list[str]:
        return [e.text async for e in self.stt.events() if e.type is STTEventType.FINAL]


async def test_a_late_final_does_not_count_for_newer_audio():
    async with Stream(timeout_s=0.05) as stream:
        await stream.say()
        assert await stream.stt.commit_segment()
        await stream.say()
        stream.transcribe("segment one", is_final=True)
        await stream.settle()

        await stream.stt.end_stream()

        assert stream.commits == 2


async def test_ending_the_stream_waits_for_the_final_of_an_earlier_commit():
    """The turn-taking commits a segment, and the stream ends before its final is here."""
    async with Stream() as stream:
        await stream.say()
        stream.transcribe("book a", is_final=False)
        await stream.settle()
        assert await stream.stt.commit_segment()

        ended = asyncio.create_task(stream.stt.end_stream())
        await stream.settle()
        assert not ended.done()
        stream.transcribe("book a table", is_final=True)
        await ended

        assert stream.commits == 1
        assert await stream.finals() == ["book a table"]


async def test_an_older_final_does_not_end_the_wait_for_the_last_one():
    """Finals carry no request id. They come in the order of the commits."""
    async with Stream() as stream:
        await stream.say()
        assert await stream.stt.commit_segment()
        await stream.say()
        ended = asyncio.create_task(stream.stt.end_stream())
        await stream.settle()

        stream.transcribe("segment one", is_final=True)
        await stream.settle()
        assert not ended.done()
        stream.transcribe("segment two", is_final=True)
        await ended

        assert await stream.finals() == ["segment one", "segment two"]


@pytest.mark.asyncio
async def test_elevenlabs_realtime_vad_commit_keeps_pending_for_trailing_audio():
    # A VAD commit covers only what the server transcribed (up to the last
    # partial). Audio streamed after that must keep pending set so end_stream
    # still commits it — even if no later partial re-arms the flag first.
    config = ElevenLabsSTTConfig(api_key="k")
    stt = ElevenLabsSTT(config)
    stt._ws = MockWebSocket([])  # let _on_audio stream + bump the epoch
    chunk = make_audio_chunks(generate_pcm_sine(duration_ms=100), chunk_duration_ms=100)[0]

    assert not stt._pending_manual_commits  # no manual commit in flight (pure VAD)
    # Segment 1 audio, a partial for it, then segment 2 audio (trailing).
    await stt._on_audio(chunk)
    stt._handle_json_message(json.loads(_el_transcript("seg one", is_final=False)))
    await stt._on_audio(chunk)
    assert stt._audio_pending_commit is True

    # Late VAD commit for segment 1 must NOT clear pending for segment 2.
    stt._handle_json_message(json.loads(_el_transcript("seg one", is_final=True)))
    assert stt._audio_pending_commit is True


@pytest.mark.asyncio
async def test_elevenlabs_realtime_partial_after_vad_commit_rearms_pending():
    # VAD auto-commit clears pending; if speech resumes (a new partial) the
    # pending flag must re-arm so the resumed audio is committed at end-of-turn.
    config = ElevenLabsSTTConfig(api_key="k")
    stt = ElevenLabsSTT(config)

    stt._audio_pending_commit = True
    # Unsolicited VAD commit (no manual commit in flight) clears pending.
    stt._handle_json_message(json.loads(_el_transcript("first", is_final=True)))
    assert stt._audio_pending_commit is False

    # Speech resumes: a partial re-arms pending.
    stt._handle_json_message(json.loads(_el_transcript("second...", is_final=False)))
    assert stt._audio_pending_commit is True


@pytest.mark.asyncio
async def test_elevenlabs_realtime_with_confidence():
    messages = [_el_transcript("test", is_final=True, confidence=0.92)]
    stt, _, _ = _make_el_stt_realtime(messages)

    pcm = generate_pcm_sine(duration_ms=100)
    events = await collect_stt_events(stt, make_audio_chunks(pcm))

    assert events[0].confidence == 0.92


@pytest.mark.asyncio
async def test_elevenlabs_realtime_with_word_timestamps():
    words = [
        {"text": "hello", "start": 0.0, "end": 0.3},
        {"text": "world", "start": 0.4, "end": 0.7},
    ]
    messages = [_el_transcript("hello world", is_final=True, words=words)]
    stt, _, _ = _make_el_stt_realtime(messages)

    pcm = generate_pcm_sine(duration_ms=100)
    events = await collect_stt_events(stt, make_audio_chunks(pcm))

    assert events[0].word_timestamps is not None
    assert len(events[0].word_timestamps) == 2


@pytest.mark.asyncio
async def test_elevenlabs_realtime_ignores_non_transcript():
    messages = [
        json.dumps({"message_type": "session_started"}),
        _el_transcript("hello", is_final=True),
    ]
    stt, _, _ = _make_el_stt_realtime(messages)

    pcm = generate_pcm_sine(duration_ms=100)
    events = await collect_stt_events(stt, make_audio_chunks(pcm))

    assert len(events) == 1


async def test_a_reconnect_ends_the_wait_for_a_lost_final():
    async with Stream(FakeSocket()) as stream:
        await stream.say()
        stream.transcribe("best available transcript", is_final=False)
        await stream.settle()
        ended = asyncio.create_task(stream.stt.end_stream())
        await stream.settle()

        stream.socket.drop()
        async with asyncio.timeout(1):  # The final itself could take 5 seconds.
            await ended

        assert await stream.finals() == ["best available transcript"]


async def test_the_partial_replaces_a_final_that_takes_too_long():
    async with Stream(timeout_s=0.05) as stream:
        await stream.say()
        stream.transcribe("hello wor", is_final=False)
        await stream.settle()
        await stream.stt.end_stream()

        events = [event async for event in stream.stt.events()]

    assert [(e.type, e.text) for e in events] == [
        (STTEventType.PARTIAL, "hello wor"),
        (STTEventType.FINAL, "hello wor"),
    ]
    assert events[1].ends_turn


@pytest.mark.parametrize(
    ("partial", "finals"),
    [
        pytest.param("hello wor", ["hello wor"], id="the-partial-is-in-use"),
        pytest.param(None, ["hello world"], id="nothing-is-in-use"),
    ],
)
async def test_a_final_after_the_timeout_counts_only_without_a_partial(partial, finals):
    async with Stream(timeout_s=0.05) as stream:
        await stream.say()
        if partial is not None:
            stream.transcribe(partial, is_final=False)
            await stream.settle()
        commit = await stream.stt._send_commit()
        assert commit is not None
        await stream.stt._await_final(commit)

        stream.transcribe("hello world", is_final=True)
        await stream.settle()
        await stream.stt.end_stream()

        assert await stream.finals() == finals


# ── Errors ───────────────────────────────────────────────────────


@pytest.mark.parametrize("message_type", ["auth_error", "quota_exceeded", "rate_limited", "error"])
async def test_every_kind_of_server_error_is_reported(message_type):
    """Each kind of error has its own message type, and all of them have ``error``."""
    async with Stream() as stream:
        stream.socket.push({"message_type": message_type, "error": "You have no credits left."})
        await stream.settle()

    (error,) = stream.errors
    assert "You have no credits left." in str(error.exception)
    assert f"code={message_type}" in error.exception.__notes__


# ── version_info ─────────────────────────────────────────────────


def test_elevenlabs_version_info_reports_the_websocket_library():
    from easycat._internal.extras import get_package_version

    stt = ElevenLabsSTT(ElevenLabsSTTConfig(api_key="k"))
    assert stt.version_info()["sdk_version"] == get_package_version("websockets")


# ── Live integration ─────────────────────────────────────────────


@pytest.mark.integration_live
@pytest.mark.provider_elevenlabs
@pytest.mark.surface_stt
async def test_live_elevenlabs_stt_realtime():
    """Integration test requiring ELEVENLABS_API_KEY env var."""
    import os

    api_key = os.environ.get("ELEVENLABS_API_KEY")
    if not api_key:
        pytest.skip("ELEVENLABS_API_KEY not set")

    stt = ElevenLabsSTT(ElevenLabsSTTConfig(api_key=api_key))

    pcm = generate_pcm_sine(duration_ms=500, sample_rate=16000)
    events = await collect_stt_events(stt, make_audio_chunks(pcm))
    # Tone isn't real speech; smoke-gates auth + realtime WebSocket
    # session negotiation.
    assert isinstance(events, list)
