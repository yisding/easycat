"""Keep Chapter 2's documented STT swap executable and self-describing."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from easycat import EasyConfig
from easycat.audio_format import PCM16_MONO_24K, AudioChunk
from easycat.debug.testing import load_bundle
from easycat.events import STTEvent, STTEventType
from easycat.runtime import InMemoryRingBuffer
from tests.teaching import _script_runner as script_runner

pytest.importorskip("numpy")

ROOT = Path(__file__).resolve().parents[2]
CHAPTER = ROOT / "docs" / "teaching" / "02-transcribe"
LOUD = AudioChunk(data=b"\x00\x10" * 480, format=PCM16_MONO_24K)
QUIET = AudioChunk(data=b"\x01\x00" * 480, format=PCM16_MONO_24K)


def _load_streaming():
    path = CHAPTER / "streaming.py"
    spec = importlib.util.spec_from_file_location("teaching_ch02_streaming", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class FakeTransport:
    def __init__(self, _config) -> None:
        self.events: list[str] = []

    async def connect(self) -> None:
        self.events.append("connect")

    async def receive_audio(self):
        yield LOUD

    async def disconnect(self) -> None:
        self.events.append("disconnect")


class FakeSTT:
    def __init__(self) -> None:
        self.events_seen: list[str] = []
        self.ended = False
        self.end_event = asyncio.Event()

    async def start_stream(self) -> None:
        self.events_seen.append("start")

    async def send_audio(self, _chunk) -> None:
        self.events_seen.append("send")

    async def end_stream(self) -> None:
        if not self.ended:
            self.events_seen.append("end")
            self.ended = True
            self.end_event.set()

    async def events(self):
        await self.end_event.wait()
        yield STTEvent(type=STTEventType.FINAL, text="provider-neutral transcript")

    async def close(self) -> None:
        self.events_seen.append("close")


@pytest.mark.parametrize(
    ("provider", "env_var", "timing"),
    [
        ("openai-realtime", "OPENAI_API_KEY", "during_audio"),
        ("openai", "OPENAI_API_KEY", "after_stream_end"),
        ("deepgram", "DEEPGRAM_API_KEY", "during_audio"),
    ],
)
@pytest.mark.asyncio
async def test_streaming_selector_drives_factory_and_bundle(
    provider: str,
    env_var: str,
    timing: str,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    chapter = _load_streaming()
    secret = f"secret-for-{provider}"
    monkeypatch.setenv(env_var, secret)
    chapter.RUNS_DIR = tmp_path / "runs"

    configs = []
    fake_stt = FakeSTT()

    def create_stt(config):
        configs.append(config)
        return fake_stt

    transports: list[FakeTransport] = []

    def create_transport(config):
        transport = FakeTransport(config)
        transports.append(transport)
        return transport

    monkeypatch.setattr(chapter, "create_stt_provider", create_stt)
    monkeypatch.setattr(chapter, "LocalTransport", create_transport)

    await chapter.main(provider)

    assert len(configs) == 1
    config = configs[0]
    assert config.provider == provider
    assert config.api_key == secret
    if provider != "deepgram":
        assert config.params is None
    else:
        assert config.params["sample_rate"] == 24_000
        assert config.params["event_bus"] is not None

    assert transports[0].events == ["connect", "disconnect"]
    assert fake_stt.events_seen == ["start", "send", "end", "close"]

    bundles = list(chapter.RUNS_DIR.glob(f"ch02-streaming-{provider}-*.bundle"))
    assert len(bundles) == 1
    bundle = bundles[0]
    records = list(load_bundle(bundle).records())
    selected = next(record for record in records if record["name"] == "stt.provider.selected")
    assert selected["data"] == {
        "credential_env": env_var,
        "event_timing": timing,
        "provider": provider,
    }
    assert any(record["name"] == "stt.final" for record in records)
    assert secret not in json.dumps(records)


@pytest.mark.parametrize(
    ("provider", "env_var"),
    [
        ("openai-realtime", "OPENAI_API_KEY"),
        ("openai", "OPENAI_API_KEY"),
        ("deepgram", "DEEPGRAM_API_KEY"),
    ],
)
def test_selector_names_the_missing_provider_credential(
    provider: str,
    env_var: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    chapter = _load_streaming()
    monkeypatch.delenv(env_var, raising=False)

    with pytest.raises(SystemExit, match=env_var):
        chapter.build_stt_config(provider)


def test_streaming_defaults_to_easycats_own_default_provider() -> None:
    first = _load_streaming().PROVIDERS[0]

    default = EasyConfig(openai_api_key="test").stt
    assert EasyConfig(openai_api_key="test", stt=first).stt == default


@pytest.mark.asyncio
async def test_finals_are_joined_and_the_wait_starts_at_the_last_sound(
    capsys: pytest.CaptureFixture[str],
) -> None:
    chapter = _load_streaming()

    class TwoSegmentSTT(FakeSTT):
        async def events(self):
            yield STTEvent(type=STTEventType.PARTIAL, text="Look a table")
            yield STTEvent(type=STTEventType.FINAL, text="Book a table")
            await self.end_event.wait()
            yield STTEvent(type=STTEventType.FINAL, text="for two.")

    class QuietEndingTransport(FakeTransport):
        async def receive_audio(self):
            yield LOUD
            for _ in range(20):
                await asyncio.sleep(0.005)
                yield QUIET

    journal = InMemoryRingBuffer(capacity=20)
    text = await chapter.run_streaming(
        TwoSegmentSTT(), QuietEndingTransport(None), journal, "ch02-joined", duration_s=0.05
    )

    assert text == "Book a table for two."
    output = capsys.readouterr().out
    assert "2 segments: Book a table for two." in output
    assert "ms after you stopped speaking." in output
    [ready] = [record for record in journal.read() if record.name == "stt.text_ready"]
    assert ready.data["segments"] == 2
    # The microphone stayed open for about 50 ms of quiet, and that counts.
    assert 40 <= ready.data["last_sound_to_mic_closed_ms"] <= ready.data["last_sound_to_text_ms"]


@pytest.mark.asyncio
async def test_a_failed_run_still_writes_its_bundle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    chapter = _load_streaming()
    monkeypatch.setenv("OPENAI_API_KEY", "placeholder")
    chapter.RUNS_DIR = tmp_path / "runs"

    class BrokenSTT(FakeSTT):
        async def start_stream(self) -> None:
            raise RuntimeError("provider refused the connection")

    monkeypatch.setattr(chapter, "create_stt_provider", lambda _config: BrokenSTT())
    monkeypatch.setattr(chapter, "LocalTransport", FakeTransport)

    with pytest.raises(RuntimeError, match="refused"):
        await chapter.main("openai-realtime")

    [bundle] = chapter.RUNS_DIR.glob("*.bundle")
    assert [record["name"] for record in load_bundle(bundle).records()] == [
        "stt.provider.selected"
    ]


def test_streaming_cli_exposes_every_provider() -> None:
    completed = script_runner.run(
        [sys.executable, str(CHAPTER / "streaming.py"), "--help"],
        cwd=ROOT,
        check=True,
        capture_output=True,
        text=True,
    )

    assert "--provider {openai-realtime,openai,deepgram}" in completed.stdout
