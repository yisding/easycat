"""Mid-utterance cancellation tests for all TTS providers.

For each provider, verify:
- Start synthesis of a long text
- Cancel partway through
- No more audio chunks are yielded after cancel
- Provider connection is cleaned up (no resource leaks)
"""

from __future__ import annotations

import json
import struct
from unittest.mock import patch

from easycat.tts.deepgram_tts import DeepgramTTS, DeepgramTTSConfig
from easycat.tts.elevenlabs_tts import ElevenLabsTTS, ElevenLabsTTSConfig
from easycat.tts.openai_tts import OpenAITTS, OpenAITTSConfig
from tests.tts._deepgram_socket import QueueDeepgramSocket
from tests.tts._harness import ScriptedContextSocket


def _pcm16_bytes(n_samples: int = 480) -> bytes:
    """Generate PCM16 data simulating a chunk of speech."""
    return struct.pack(f"<{n_samples}h", *([1000] * n_samples))


LONG_TEXT = "This is a very long text that would produce many audio chunks from the TTS provider."


# ── Fake stream helpers ───────────────────────────────────────────


class FakeHTTPStream:
    def __init__(self, chunks: list[bytes], status_code: int = 200):
        self._chunks = chunks
        self.status_code = status_code
        self._closed = False

    @property
    def is_success(self) -> bool:
        return 200 <= self.status_code < 300

    def raise_for_status(self) -> None:
        pass

    async def aread(self) -> bytes:
        return b""

    async def aiter_bytes(self, chunk_size: int = 4096):
        for chunk in self._chunks:
            yield chunk

    async def aclose(self):
        self._closed = True

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        await self.aclose()


# ── OpenAI cancellation ──────────────────────────────────────────


class TestOpenAICancellation:
    async def test_cancel_mid_stream(self):
        """Cancel OpenAI TTS after receiving 3 chunks from a long stream."""
        provider = OpenAITTS(OpenAITTSConfig(api_key="test"))
        many_chunks = [_pcm16_bytes() for _ in range(20)]
        fake_response = FakeHTTPStream(many_chunks)

        with patch.object(provider._client, "stream", return_value=fake_response):
            events = []
            async for event in provider.synthesize(LONG_TEXT):
                events.append(event)
                if len(events) == 3:
                    await provider.cancel()

        assert len(events) == 3
        assert provider.is_cancelled
        assert not provider.is_active
        # HTTP response should have been closed
        assert provider._response is None

    async def test_cancel_on_first_chunk(self):
        """Cancel immediately on first chunk, should yield only 1 event."""
        provider = OpenAITTS(OpenAITTSConfig(api_key="test"))
        many_chunks = [_pcm16_bytes() for _ in range(10)]
        fake_response = FakeHTTPStream(many_chunks)

        with patch.object(provider._client, "stream", return_value=fake_response):
            events = []
            async for event in provider.synthesize(LONG_TEXT):
                events.append(event)
                await provider.cancel()

        assert len(events) == 1
        assert provider.is_cancelled
        assert provider._response is None

    async def test_cancel_cleanup(self):
        """Verify no resource leaks after cancel."""
        provider = OpenAITTS(OpenAITTSConfig(api_key="test"))
        fake_response = FakeHTTPStream([_pcm16_bytes()] * 5)

        with patch.object(provider._client, "stream", return_value=fake_response):
            events = []
            async for event in provider.synthesize(LONG_TEXT):
                events.append(event)
                if len(events) == 1:
                    await provider.cancel()

        assert provider._response is None
        assert not provider.is_active


# ── Deepgram cancellation ────────────────────────────────────────


class TestDeepgramCancellation:
    async def test_cancel_mid_stream(self):
        """Cancel Deepgram TTS after receiving 3 audio chunks."""
        provider = DeepgramTTS(DeepgramTTSConfig(api_key="test"))
        many_chunks = [_pcm16_bytes() for _ in range(20)]
        fake_ws = QueueDeepgramSocket(many_chunks, auto_flush=False, acknowledge_clear=False)

        with patch.object(provider, "_create_ws", return_value=fake_ws):
            events = []
            async for event in provider.synthesize(LONG_TEXT):
                events.append(event)
                if len(events) == 3:
                    await provider.cancel()

        assert len(events) == 3
        assert provider.is_cancelled
        assert not provider.is_active
        assert json.loads(fake_ws._sent[-1])["type"] == "Clear"
        assert provider._ws is None

    async def test_cancel_without_clear_ack_closes_websocket(self):
        """A missing Cleared boundary must discard the potentially dirty socket."""
        provider = DeepgramTTS(DeepgramTTSConfig(api_key="test"))
        fake_ws = QueueDeepgramSocket(
            [_pcm16_bytes()] * 10, auto_flush=False, acknowledge_clear=False
        )

        with patch.object(provider, "_create_ws", return_value=fake_ws):
            async for event in provider.synthesize(LONG_TEXT):
                await provider.cancel()
                break

        assert provider._ws is None
        assert fake_ws._closed
        assert json.loads(fake_ws._sent[-1])["type"] == "Clear"
        assert not provider.is_active

    async def test_cancel_on_first_chunk(self):
        """Cancel on the first audio chunk."""
        provider = DeepgramTTS(DeepgramTTSConfig(api_key="test"))
        fake_ws = QueueDeepgramSocket(
            [_pcm16_bytes()] * 5, auto_flush=False, acknowledge_clear=False
        )

        with patch.object(provider, "_create_ws", return_value=fake_ws):
            events = []
            async for event in provider.synthesize(LONG_TEXT):
                events.append(event)
                await provider.cancel()

        assert len(events) == 1
        assert provider.is_cancelled
        assert provider._ws is None
        assert json.loads(fake_ws._sent[-1])["type"] == "Clear"


# ── ElevenLabs WebSocket cancellation ────────────────────────────


class TestElevenLabsWSCancellation:
    def _make_provider(self) -> ElevenLabsTTS:
        return ElevenLabsTTS(ElevenLabsTTSConfig(api_key="test"))

    def _audio_msg(self, n_samples: int = 480) -> str:
        import base64

        audio = _pcm16_bytes(n_samples)
        return json.dumps({"audio": base64.b64encode(audio).decode()})

    async def test_cancel_mid_stream(self):
        """Cancel ElevenLabs WS TTS after receiving 3 audio messages."""
        provider = self._make_provider()
        messages = [self._audio_msg() for _ in range(20)]
        fake_ws = ScriptedContextSocket(messages, context_key="contextId")

        with patch.object(provider, "_build_multi_ws", fake_ws.attach):
            events = []
            async for event in provider.synthesize(LONG_TEXT):
                events.append(event)
                if len(events) == 3:
                    await provider.cancel()

        assert len(events) == 3
        assert provider.is_cancelled
        assert not provider.is_active
        await provider.close()

    async def test_cancel_closes_the_context_and_keeps_the_socket(self):
        provider = self._make_provider()
        messages = [self._audio_msg() for _ in range(10)]
        fake_ws = ScriptedContextSocket(messages, context_key="contextId")

        with patch.object(provider, "_build_multi_ws", fake_ws.attach):
            async for event in provider.synthesize(LONG_TEXT):
                await provider.cancel()

        assert json.loads(fake_ws._sent[-1])["close_context"] is True
        assert not fake_ws._closed
        assert not provider.is_active
        await provider.close()
