"""Tests for ElevenLabs TTS provider."""

from __future__ import annotations

import asyncio
import base64
import json
import struct
from collections.abc import AsyncIterator
from unittest.mock import MagicMock, patch

import pytest

from easycat._internal.extras import get_package_version
from easycat.events import Error, EventBus, TTSEventType
from easycat.tts import create_tts
from easycat.tts.elevenlabs import (
    ElevenLabsHTTPTTS,
    ElevenLabsTTS,
    ElevenLabsTTSConfig,
)
from tests.tts._harness import (
    ScriptedContextSocket,
    extract_audio_chunks,
    verify_pcm16_audio,
)


def _pcm16_bytes(n_samples: int = 240) -> bytes:
    return struct.pack(f"<{n_samples}h", *([300] * n_samples))


async def _drain(agen) -> None:
    """Consume a synthesize() async generator to completion."""
    async for _ in agen:
        pass


class TestElevenLabsTTSConfig:
    @pytest.mark.parametrize("maxsize", [0, -1, True, 1.5])
    def test_rejects_invalid_context_queue_maxsize(self, maxsize):
        with pytest.raises(ValueError, match="context_queue_maxsize"):
            ElevenLabsTTSConfig(api_key="key", context_queue_maxsize=maxsize)

    @pytest.mark.parametrize("model", ["eleven_v3", "eleven_v4_turbo"])
    async def test_newer_models_speak_over_http(self, model):
        provider = create_tts("elevenlabs", api_key="key", model=model)
        assert type(provider) is ElevenLabsHTTPTTS
        await provider.close()

    def test_websocket_provider_names_the_http_one(self):
        with pytest.raises(ValueError, match=r"Use create_tts\(\) or ElevenLabsHTTPTTS"):
            ElevenLabsTTS(ElevenLabsTTSConfig(api_key="key", model="eleven_v3"))


class TestElevenLabsTTSValidation:
    @pytest.mark.parametrize("sample_rate", [8000, 48000])
    def test_unsupported_sample_rate_rejected_at_config(self, sample_rate):
        with pytest.raises(ValueError, match="ElevenLabsTTSConfig.sample_rate must be one of"):
            ElevenLabsTTSConfig(api_key="key", sample_rate=sample_rate)

    @pytest.mark.parametrize("sample_rate", [16000, 22050, 24000, 44100])
    def test_all_pcm_rates_accepted(self, sample_rate):
        provider = ElevenLabsTTS(ElevenLabsTTSConfig(api_key="key", sample_rate=sample_rate))
        assert provider._source_format.sample_rate == sample_rate
        assert f"&output_format=pcm_{sample_rate}&" in provider._multi_stream_url()

    def test_invalid_text_normalization_rejected(self):
        with pytest.raises(ValueError, match="apply_text_normalization must be"):
            ElevenLabsTTSConfig(api_key="key", apply_text_normalization="sometimes")

    def test_out_of_range_style_rejected(self):
        with pytest.raises(ValueError, match="style must be in"):
            ElevenLabsTTSConfig(api_key="key", style=1.5)

    @pytest.mark.parametrize(
        ("name", "value"),
        [
            ("stability", 5.0),
            ("stability", float("nan")),
            ("similarity_boost", -1.0),
            ("similarity_boost", float("inf")),
        ],
    )
    def test_out_of_range_voice_settings_rejected(self, name: str, value: float) -> None:
        with pytest.raises(ValueError, match=f"{name} must be in"):
            ElevenLabsTTSConfig(api_key="key", **{name: value})

    @pytest.mark.parametrize("value", [0.0, 1.0])
    def test_voice_settings_bounds_accepted(self, value: float) -> None:
        config = ElevenLabsTTSConfig(
            api_key="key", stability=value, similarity_boost=value, style=value
        )
        assert config.stability == config.similarity_boost == config.style == value


async def test_http_request_carries_the_settings() -> None:
    tts = ElevenLabsHTTPTTS(
        ElevenLabsTTSConfig(
            api_key="secret",
            voice="voice-1",
            model="eleven_v3",
            sample_rate=16000,
            stability=0.4,
            similarity_boost=0.6,
            style=0.3,
            use_speaker_boost=False,
            apply_text_normalization="on",
        )
    )

    assert tts._speech_request("Hello") == {
        "url": "/text-to-speech/voice-1/stream",
        "params": {"output_format": "pcm_16000"},
        "json": {
            "text": "Hello",
            "model_id": "eleven_v3",
            "voice_settings": {
                "stability": 0.4,
                "similarity_boost": 0.6,
                "style": 0.3,
                "use_speaker_boost": False,
            },
            "apply_text_normalization": "on",
        },
    }
    assert str(tts._client.base_url) == "https://api.elevenlabs.io/v1/"
    assert tts._client.headers["xi-api-key"] == "secret"
    assert tts._warmup_path == "/voices/voice-1"
    assert tts.version_info() == {
        "provider": "elevenlabs",
        "model": "eleven_v3",
        "api_version": "v1",
        "sdk_version": get_package_version("httpx"),
    }
    await tts.close()


class TestElevenLabsTTSWebSocket:
    @pytest.fixture(autouse=True)
    async def _close_providers(self) -> AsyncIterator[None]:
        self._providers: list[ElevenLabsTTS] = []
        yield
        for provider in self._providers:
            await provider.close()

    def _make_provider(self, **kwargs) -> ElevenLabsTTS:
        provider = ElevenLabsTTS(ElevenLabsTTSConfig(api_key="test-key", **kwargs))
        self._providers.append(provider)
        return provider

    def _audio_message(self, n_samples: int = 240) -> str:
        """Create a JSON message with base64-encoded audio."""
        audio_data = _pcm16_bytes(n_samples)
        return json.dumps({"audio": base64.b64encode(audio_data).decode()})

    def _final_message(self) -> str:
        return json.dumps({"isFinal": True})

    def _alignment_message(self) -> str:
        return json.dumps(
            {
                "alignment": {"chars": ["H", "i"], "charStartTimesMs": [0, 100]},
            }
        )

    async def test_synthesize_ws_yields_audio(self):
        provider = self._make_provider()
        messages = [
            self._audio_message(240),
            self._audio_message(240),
            self._final_message(),
        ]
        fake_ws = ScriptedContextSocket(context_key="contextId", messages=messages)

        with patch.object(provider, "_build_multi_ws", fake_ws.attach):
            events = []
            async for event in provider.synthesize("Hello"):
                events.append(event)

        audio_events = [e for e in events if e.type == TTSEventType.AUDIO]
        assert len(audio_events) == 2
        chunks = extract_audio_chunks(audio_events)
        assert verify_pcm16_audio(chunks)

    async def test_synthesize_ws_raises_when_stream_ends_before_terminal_response(self):
        provider = self._make_provider()
        fake_ws = ScriptedContextSocket(
            context_key="contextId", messages=[self._audio_message(100)], drop=True
        )
        events = []

        with (
            patch.object(provider, "_build_multi_ws", fake_ws.attach),
            pytest.raises(ConnectionError, match="closed mid-stream"),
        ):
            async for event in provider.synthesize("truncated"):
                events.append(event)

        assert len(events) == 1
        assert not provider.is_active

    async def test_synthesize_ws_url_includes_text_normalization(self):
        provider = self._make_provider(apply_text_normalization="on")
        fake_ws = ScriptedContextSocket(context_key="contextId", messages=[self._final_message()])
        mock_ctor = MagicMock(return_value=fake_ws)

        with patch("easycat.tts._websocket_base.ReconnectingWebSocket", mock_ctor):
            async for _ in provider.synthesize("Hello"):
                pass

        url = mock_ctor.call_args.kwargs["url"]
        assert url.startswith("wss://api.elevenlabs.io/v1/text-to-speech/")
        assert "apply_text_normalization=on" in url
        assert "auto_mode=true" in url

    async def test_synthesize_ws_sends_init_text_and_eos(self):
        provider = self._make_provider()
        fake_ws = ScriptedContextSocket(context_key="contextId", messages=[self._final_message()])

        with patch.object(provider, "_build_multi_ws", fake_ws.attach):
            async for _ in provider.synthesize("Test"):
                pass

        assert len(fake_ws._sent) == 4  # init + text + EOS + close_context

        init_msg = json.loads(fake_ws._sent[0])
        assert init_msg["text"] == " "
        assert "voice_settings" in init_msg
        # Style + speaker boost travel in the WS init voice_settings too.
        assert init_msg["voice_settings"]["style"] == 0.0
        assert init_msg["voice_settings"]["use_speaker_boost"] is True

        text_msg = json.loads(fake_ws._sent[1])
        assert text_msg["text"] == "Test"

        eos_msg = json.loads(fake_ws._sent[2])
        assert eos_msg["text"] == ""

    async def test_synthesize_ws_sends_voice_setting_overrides(self):
        provider = self._make_provider(
            stability=0.7, similarity_boost=0.8, style=0.6, use_speaker_boost=False
        )
        fake_ws = ScriptedContextSocket(context_key="contextId", messages=[self._final_message()])

        with patch.object(provider, "_build_multi_ws", fake_ws.attach):
            async for _ in provider.synthesize("Test"):
                pass

        assert json.loads(fake_ws._sent[0])["voice_settings"] == {
            "stability": 0.7,
            "similarity_boost": 0.8,
            "style": 0.6,
            "use_speaker_boost": False,
        }

    async def test_synthesize_ws_handles_alignment(self):
        provider = self._make_provider()
        messages = [
            self._audio_message(100),
            self._alignment_message(),
            self._final_message(),
        ]
        fake_ws = ScriptedContextSocket(context_key="contextId", messages=messages)

        with patch.object(provider, "_build_multi_ws", fake_ws.attach):
            events = []
            async for event in provider.synthesize("Hi"):
                events.append(event)

        audio_events = [e for e in events if e.type == TTSEventType.AUDIO]
        marker_events = [e for e in events if e.type == TTSEventType.MARKERS]
        assert len(audio_events) == 1
        assert len(marker_events) == 1

    async def test_synthesize_ws_cancel(self):
        provider = self._make_provider()
        messages = [self._audio_message(100)] * 10
        fake_ws = ScriptedContextSocket(context_key="contextId", messages=messages)

        with patch.object(provider, "_build_multi_ws", fake_ws.attach):
            events = []
            async for event in provider.synthesize("long text"):
                events.append(event)
                if len(events) == 2:
                    await provider.cancel()

        assert len(events) == 2
        assert provider.is_cancelled

    async def test_reconnect_replays_the_request_mid_stream(self):
        """A mid-stream reconnect re-sends the request and restarts the utterance.

        The dropped connection leaves half a sample behind. It must not shift
        the replayed audio by one byte.
        """
        provider = self._make_provider()
        split = json.dumps({"audio": base64.b64encode(b"\x01\x00\x02").decode()})
        fake_ws = ScriptedContextSocket(
            context_key="contextId",
            messages=[split, self._final_message()],
            reconnect_after=1,
        )

        with patch.object(provider, "_build_multi_ws", fake_ws.attach):
            audio = await _collect_audio(provider, "Test")

        assert audio == b"\x01\x00" * 2
        sent_texts = [json.loads(msg).get("text") for msg in fake_ws._sent]
        # Initial send (init/text/EOS), the full replayed sequence, and the
        # frame that closes the finished context.
        assert sent_texts == [" ", "Test", "", " ", "Test", "", None]

    async def test_task_cancellation_closes_the_remote_context(self):
        provider = self._make_provider()
        fake_ws = ScriptedContextSocket(
            context_key="contextId", messages=[self._audio_message(120)]
        )
        first_audio = asyncio.Event()

        async def consume() -> None:
            async for _ in provider.synthesize("Test"):
                first_audio.set()

        with patch.object(provider, "_build_multi_ws", fake_ws.attach):
            task = asyncio.create_task(consume())
            await asyncio.wait_for(first_audio.wait(), timeout=1)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        context_id = json.loads(fake_ws._sent[0])["context_id"]
        assert json.loads(fake_ws._sent[-1]) == {"context_id": context_id, "close_context": True}
        assert not provider.is_active


class FakePersistentWS:
    """Fake multi-context socket for the persistent ElevenLabs path."""

    last_drop = None

    def __init__(self, on_reconnect=None, *, fail_send_at=None):
        self.on_reconnect = on_reconnect
        self.sent: list[str] = []
        self._send_count = 0
        self._fail_send_at = fail_send_at or set()
        self.closed = False
        self._queue: asyncio.Queue = asyncio.Queue()

    async def connect(self) -> None:
        return None

    async def send(self, message: str) -> None:
        self._send_count += 1
        if self._send_count in self._fail_send_at:
            raise RuntimeError("send failed")
        self.sent.append(message)
        msg = json.loads(message)
        if msg.get("text") == "" and "context_id" in msg:
            ctx_id = msg["context_id"]
            audio = base64.b64encode(_pcm16_bytes(120)).decode()
            await self._queue.put(json.dumps({"audio": audio, "contextId": ctx_id}))
            await self._queue.put(json.dumps({"is_final": True, "contextId": ctx_id}))

    async def recv_iter(self):
        while True:
            frame = await self._queue.get()
            if frame is None:
                return
            yield frame

    async def close(self) -> None:
        self.closed = True
        await self._queue.put(None)


class InterleavedPersistentWS(FakePersistentWS):
    """Persistent socket that waits for the test to supply interleaved audio."""

    def __init__(self) -> None:
        super().__init__()
        self.contexts_ready = asyncio.Event()

    async def send(self, message: str) -> None:
        self.sent.append(message)
        msg = json.loads(message)
        end_count = sum(json.loads(frame).get("text") == "" for frame in self.sent)
        if msg.get("text") == "" and end_count == 2:
            self.contexts_ready.set()


async def _collect_audio(provider: ElevenLabsTTS, text: str) -> bytes:
    chunks = []
    async for event in provider.synthesize(text):
        if event.type == TTSEventType.AUDIO and event.audio is not None:
            chunks.append(bytes(event.audio.data))
    return b"".join(chunks)


async def _cancel_tasks(*tasks) -> None:
    for task in tasks:
        if not task.done():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


class TestElevenLabsPersistent:
    def _make_provider(self, **kwargs) -> ElevenLabsTTS:
        config = ElevenLabsTTSConfig(
            api_key="test-key",
            **kwargs,
        )
        return ElevenLabsTTS(config)

    def test_multi_stream_url_includes_inactivity_timeout(self):
        provider = self._make_provider(inactivity_timeout=25)
        url = provider._multi_stream_url()
        assert "/multi-stream-input?" in url
        assert "inactivity_timeout=25" in url
        assert "auto_mode=true" in url

    def test_persistent_rejects_out_of_range_inactivity_timeout(self):
        with pytest.raises(ValueError, match=r"inactivity_timeout must be in \[1, 180\]"):
            ElevenLabsTTSConfig(api_key="k", inactivity_timeout=600)

    async def test_persistent_connect_failure_ends_synthesis(self):
        # A failed initial /multi-stream-input connect must emit the error and
        # clear is_active (run _end_synthesis), not leave the provider stuck.
        provider = self._make_provider()

        class FailingConnectWS(FakePersistentWS):
            async def connect(self) -> None:
                raise RuntimeError("connect boom")

        with patch.object(provider, "_build_multi_ws", return_value=FailingConnectWS()):  # noqa: SIM117 nested scopes clarify setup and cleanup
            with pytest.raises(RuntimeError, match="connect boom"):
                async for _ in provider.synthesize("hi"):
                    pass

        assert not provider.is_active
        await provider.close()

    async def test_warmup_connects_once_and_first_synthesis_reuses_socket(self):
        provider = self._make_provider()
        fake = FakePersistentWS()
        factory = MagicMock(return_value=fake)

        with patch.object(provider, "_build_multi_ws", factory):
            await provider.warmup()
            assert factory.call_count == 1
            assert provider._mgr is not None and provider._mgr._contexts == {}
            async for _ in provider.synthesize("first"):
                pass

        assert factory.call_count == 1
        await provider.close()

    async def test_persistent_terminates_on_snake_case_is_final(self):
        # Both spellings of the completion flag must end the turn. The other
        # tests use ``isFinal``.
        provider = self._make_provider()

        class SnakeCaseFinalWS(FakePersistentWS):
            async def send(self, message: str) -> None:
                self.sent.append(message)
                msg = json.loads(message)
                if msg.get("text") == "" and "context_id" in msg:
                    ctx_id = msg["context_id"]
                    audio = base64.b64encode(_pcm16_bytes(120)).decode()
                    await self._queue.put(json.dumps({"audio": audio, "contextId": ctx_id}))
                    await self._queue.put(json.dumps({"is_final": True, "contextId": ctx_id}))

        events = []

        async def _collect(agen):
            async for event in agen:
                events.append(event)

        with patch.object(provider, "_build_multi_ws", return_value=SnakeCaseFinalWS()):
            await asyncio.wait_for(_collect(provider.synthesize("hi")), timeout=2.0)

        assert events  # audio decoded and the turn completed without hanging
        await provider.close()

    async def test_early_consumer_close_cancels_persistent_remote_context(self):
        class UnfinishedPersistentWS(FakePersistentWS):
            async def send(self, message: str) -> None:
                self.sent.append(message)
                msg = json.loads(message)
                if msg.get("text") == "" and "context_id" in msg:
                    audio = base64.b64encode(_pcm16_bytes(120)).decode()
                    await self._queue.put(
                        json.dumps({"audio": audio, "contextId": msg["context_id"]})
                    )

        provider = self._make_provider()
        fake = UnfinishedPersistentWS()
        with patch.object(provider, "_build_multi_ws", return_value=fake):
            stream = provider.synthesize("long text")
            event = await anext(stream)
            assert event.type == TTSEventType.AUDIO
            await stream.aclose()

            requests = [json.loads(message) for message in fake.sent]
            request = next(message for message in requests if message.get("text") == "long text")
            closes = [message for message in requests if message.get("close_context") is True]
            assert closes == [{"context_id": request["context_id"], "close_context": True}]
            assert not fake.closed
        await provider.close()

    async def test_concurrent_contexts_keep_audio_alignment_isolated(self):
        """Interleaved persistent frames cannot share half-samples between contexts."""

        provider = self._make_provider()
        fake = InterleavedPersistentWS()
        with patch.object(provider, "_build_multi_ws", return_value=fake):
            first = asyncio.create_task(_collect_audio(provider, "first"))
            second = asyncio.create_task(_collect_audio(provider, "second"))
            try:
                await asyncio.wait_for(fake.contexts_ready.wait(), timeout=1)
                contexts = {
                    request["text"]: request["context_id"]
                    for request in (json.loads(message) for message in fake.sent)
                    if request.get("text") in {"first", "second"}
                }
                first_context = contexts["first"]
                second_context = contexts["second"]

                for message in (
                    {"audio": "AQ==", "contextId": first_context},
                    {"audio": "AgA=", "contextId": second_context},
                    {"audio": "AA==", "contextId": first_context},
                    {"is_final": True, "contextId": first_context},
                    {"is_final": True, "contextId": second_context},
                ):
                    await fake._queue.put(json.dumps(message))

                first_audio, second_audio = await asyncio.gather(first, second)
                assert first_audio == b"\x01\x00"
                assert second_audio == b"\x02\x00"
                assert provider._context_audio_states == {}
            finally:
                await _cancel_tasks(first, second)
                await provider.close()

    async def test_cancelled_context_drops_resampler_tail_after_successor_starts(self):
        """A successor must not re-enable delayed audio from a cancelled context."""

        class BufferedTailWS(FakePersistentWS):
            async def send(self, message: str) -> None:
                self.sent.append(message)
                msg = json.loads(message)
                if msg.get("text") != "" or "context_id" not in msg:
                    return
                ctx_id = msg["context_id"]
                audio = base64.b64encode(_pcm16_bytes(960)).decode()
                await self._queue.put(json.dumps({"audio": audio, "contextId": ctx_id}))
                await self._queue.put(json.dumps({"is_final": True, "contextId": ctx_id}))

        provider = self._make_provider(sample_rate=44100)
        fake = BufferedTailWS()
        cancelled = provider.synthesize("cancelled")
        successor = provider.synthesize("successor")
        with patch.object(provider, "_build_multi_ws", return_value=fake):
            try:
                first = await anext(cancelled)
                assert first.type == TTSEventType.AUDIO

                await provider.cancel()
                replacement = await anext(successor)
                assert replacement.type == TTSEventType.AUDIO
                assert not provider.is_cancelled

                with pytest.raises(StopAsyncIteration):
                    await anext(cancelled)
            finally:
                await cancelled.aclose()
                await successor.aclose()
                await provider.close()

    async def test_warmup_failure_is_retried_by_synthesis(self):
        provider = self._make_provider()

        class FailingConnectWS(FakePersistentWS):
            async def connect(self) -> None:
                raise RuntimeError("connect boom")

        failed = FailingConnectWS()
        working = FakePersistentWS()
        factory = MagicMock(side_effect=[failed, working])
        with patch.object(provider, "_build_multi_ws", factory):
            await provider.warmup()
            async for _ in provider.synthesize("retry"):
                pass

        assert factory.call_count == 2
        assert failed.closed
        await provider.close()

    async def test_unlimited_retry_warmup_times_out_before_synthesis_retry(self):
        provider = self._make_provider(reconnect_max_retries=-1, warmup_timeout_s=0.01)

        class HangingConnectWS(FakePersistentWS):
            async def connect(self) -> None:
                await asyncio.Event().wait()

        hanging = HangingConnectWS()
        working = FakePersistentWS()
        factory = MagicMock(side_effect=[hanging, working])

        with patch.object(provider, "_build_multi_ws", factory):
            await asyncio.wait_for(provider.warmup(), timeout=0.1)
            await _drain(provider.synthesize("retry after warmup timeout"))

        assert factory.call_count == 2
        assert hanging.closed
        await provider.close()

    async def test_persistent_context_error_frame_surfaced(self):
        # A context-scoped error frame (carrying contextId, no isFinal) must be
        # surfaced as a provider error and end the turn — not hang awaiting more
        # frames or end as a clean truncation.
        from easycat.events import Error

        bus = EventBus()
        errors: list[Error] = []
        bus.subscribe(Error, lambda e: errors.append(e))
        provider = self._make_provider(event_bus=bus)

        class ErrorFrameWS(FakePersistentWS):
            async def send(self, message: str) -> None:
                self.sent.append(message)
                msg = json.loads(message)
                if msg.get("text") == "" and "context_id" in msg:
                    await self._queue.put(
                        json.dumps(
                            {
                                "contextId": msg["context_id"],
                                "error": "quota_exceeded",
                                "message": "You have no characters left",
                            }
                        )
                    )

        with patch.object(provider, "_build_multi_ws", return_value=ErrorFrameWS()):
            await asyncio.wait_for(_drain(provider.synthesize("hi")), timeout=2.0)
        await asyncio.sleep(0)  # let the fire-and-forget Error task run
        assert [str(e.exception) for e in errors] == [
            "ElevenLabs TTS error: You have no characters left"
        ]
        await provider.close()

    async def test_error_frame_without_a_context_is_surfaced(self):
        bus = EventBus()
        errors: list[Error] = []
        bus.subscribe(Error, errors.append)
        provider = self._make_provider(event_bus=bus)
        fake = FakePersistentWS()
        fake._queue.put_nowait(json.dumps({"message": "quota exceeded"}))

        with patch.object(provider, "_build_multi_ws", return_value=fake):
            assert await _collect_audio(provider, "hi")
        await provider.close()

        assert ["quota exceeded" in str(error.exception) for error in errors] == [True]

    async def test_completed_reply_keeps_its_resampler_tail(self):
        """The resampler holds back the end of a reply until the reply is complete."""
        provider = self._make_provider(sample_rate=44_100)

        with patch.object(provider, "_build_multi_ws", return_value=FakePersistentWS()):
            audio = await _collect_audio(provider, "hi")
        await provider.close()

        assert len(audio) // 2 == round(120 * 24_000 / 44_100)

    async def test_persistent_midstream_socket_death_surfaces_error(self):
        # The socket dies mid-utterance (recv_iter ends before isFinal). That
        # must surface a provider error and raise.
        from easycat.events import Error

        bus = EventBus()
        errors: list[Error] = []
        bus.subscribe(Error, lambda e: errors.append(e))
        provider = self._make_provider(event_bus=bus)

        class DyingWS(FakePersistentWS):
            async def send(self, message: str) -> None:
                self.sent.append(message)
                msg = json.loads(message)
                if msg.get("text") == "" and "context_id" in msg:
                    # One audio frame, then the socket dies (no isFinal).
                    cid = msg["context_id"]
                    audio = base64.b64encode(_pcm16_bytes(80)).decode()
                    await self._queue.put(json.dumps({"audio": audio, "contextId": cid}))
                    await self._queue.put(None)  # end recv_iter mid-utterance

        with patch.object(provider, "_build_multi_ws", return_value=DyingWS()):  # noqa: SIM117 nested scopes clarify setup and cleanup
            with pytest.raises(Exception):
                await asyncio.wait_for(_drain(provider.synthesize("hi")), timeout=2.0)
        await asyncio.sleep(0)
        assert errors  # a provider Error was emitted
        await provider.close()

    async def test_per_context_init_text_eos(self):
        provider = self._make_provider()
        fake = FakePersistentWS()

        with patch.object(provider, "_build_multi_ws", return_value=fake):
            async for _ in provider.synthesize("Hello"):
                pass

        frames = [json.loads(s) for s in fake.sent]
        # init(space) + text + EOS, all carrying the same context_id.
        init, text, eos = frames[0], frames[1], frames[2]
        assert init["text"] == " "
        assert "voice_settings" in init
        assert text["text"] == "Hello"
        assert eos["text"] == ""
        ctx_id = init["context_id"]
        assert text["context_id"] == ctx_id
        assert eos["context_id"] == ctx_id
        await provider.close()

    async def test_one_socket_across_two_calls(self):
        provider = self._make_provider()
        fake = FakePersistentWS()
        factory = MagicMock(return_value=fake)

        with patch.object(provider, "_build_multi_ws", factory):
            async for _ in provider.synthesize("first"):
                pass
            async for _ in provider.synthesize("second"):
                pass

        assert factory.call_count == 1
        ctx_ids = {
            json.loads(s)["context_id"]
            for s in fake.sent
            if json.loads(s).get("text") not in (None,) and "context_id" in json.loads(s)
        }
        # Two distinct contexts across the two utterances.
        assert len(ctx_ids) == 2
        close_frames = [
            json.loads(s) for s in fake.sent if json.loads(s).get("close_context") is True
        ]
        assert len(close_frames) == 2
        await provider.close()

    async def test_synthesize_yields_audio(self):
        provider = self._make_provider()
        fake = FakePersistentWS()

        with patch.object(provider, "_build_multi_ws", return_value=fake):
            audio = [e async for e in provider.synthesize("hi") if e.type == TTSEventType.AUDIO]
        assert len(audio) == 1
        assert verify_pcm16_audio(extract_audio_chunks(audio))
        await provider.close()

    async def test_cancel_sends_close_context_without_socket_close(self):
        provider = self._make_provider()
        fake = FakePersistentWS()

        with patch.object(provider, "_build_multi_ws", return_value=fake):
            async for event in provider.synthesize("long"):
                if event.type == TTSEventType.AUDIO:
                    await provider.cancel()

            assert not fake.closed
            close_ctx = [
                json.loads(s) for s in fake.sent if json.loads(s).get("close_context") is True
            ]
            assert close_ctx and close_ctx[0]["close_context"] is True
        await provider.close()

    async def test_close_sends_close_socket(self):
        provider = self._make_provider()
        fake = FakePersistentWS()

        with patch.object(provider, "_build_multi_ws", return_value=fake):
            async for _ in provider.synthesize("hi"):
                pass
            await provider.close()

        assert fake.closed
        assert any(json.loads(s).get("close_socket") for s in fake.sent)

    def test_version_info_still_websockets(self):
        provider = self._make_provider()
        assert provider.version_info()["sdk_version"] == get_package_version("websockets")


class TestElevenLabsTTSGeneral:
    async def test_stop(self):
        config = ElevenLabsTTSConfig(api_key="test-key")
        provider = ElevenLabsTTS(config)
        provider._active = True
        await provider.stop()
        assert not provider.is_active

    @pytest.mark.integration_live
    @pytest.mark.provider_elevenlabs
    @pytest.mark.surface_tts
    @pytest.mark.parametrize("model", ["eleven_flash_v2_5", "eleven_v3"])
    async def test_live_elevenlabs_tts(self, model):
        """Integration test requiring ELEVENLABS_API_KEY env var."""
        import os

        api_key = os.environ.get("ELEVENLABS_API_KEY")
        if not api_key:
            pytest.skip("ELEVENLABS_API_KEY not set")

        provider = create_tts("elevenlabs", api_key=api_key, model=model)
        try:
            events = []
            async for event in provider.synthesize("Hello, this is a test."):
                events.append(event)

            assert len(events) > 0
            chunks = extract_audio_chunks(events)
            assert verify_pcm16_audio(chunks)
        finally:
            await provider.close()
