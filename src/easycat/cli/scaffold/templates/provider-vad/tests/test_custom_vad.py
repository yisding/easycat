"""Offline tests: EasyCat's contract for a VAD, then what this one promises on top.

Run them with ``uv run pytest``.
"""

import asyncio

import pytest
from easycat import AudioChunk
from easycat.audio import PCM16_MONO_16K
from easycat.events import VADStartSpeaking, VADStopSpeaking
from easycat.testing import VADProviderContractSuite
from easycat.vad import available_vad_providers, create_vad

from custom_vad import EnergyVAD, EnergyVADConfig, register

LOUD = AudioChunk(data=b"\xe8\x03" * 160, format=PCM16_MONO_16K)  # 1000-amplitude PCM16
QUIET = AudioChunk(data=b"\x00\x00" * 160, format=PCM16_MONO_16K)


def events_for(vad: EnergyVAD, chunk: AudioChunk) -> list[object]:
    async def collect() -> list[object]:
        return [event async for event in vad.process(chunk)]

    return asyncio.run(collect())


class TestEnergyVADContract(VADProviderContractSuite):
    provider_factory = EnergyVAD


def test_register_makes_the_name_available() -> None:
    register()
    assert "energy" in available_vad_providers()
    assert isinstance(create_vad("energy"), EnergyVAD)


def test_emits_events_only_on_speech_transitions() -> None:
    vad = EnergyVAD(EnergyVADConfig(threshold=100.0))

    started = events_for(vad, LOUD)
    assert len(started) == 1 and isinstance(started[0], VADStartSpeaking)
    assert events_for(vad, LOUD) == []  # Still speaking.

    stopped = events_for(vad, QUIET)
    assert len(stopped) == 1 and isinstance(stopped[0], VADStopSpeaking)
    assert events_for(vad, QUIET) == []  # Still silent.


def test_ignores_incomplete_pcm16_sample() -> None:
    vad = EnergyVAD(EnergyVADConfig(threshold=100.0))

    odd_loud = AudioChunk(data=LOUD.data + b"\xff", format=PCM16_MONO_16K)
    started = events_for(vad, odd_loud)
    assert len(started) == 1 and isinstance(started[0], VADStartSpeaking)

    trailing_byte_only = AudioChunk(data=b"\xff", format=PCM16_MONO_16K)
    assert events_for(EnergyVAD(), trailing_byte_only) == []


def test_configure_scales_threshold_with_sensitivity() -> None:
    vad = EnergyVAD()
    vad.configure(sensitivity=1.0)  # Any sound is speech.
    assert isinstance(events_for(vad, LOUD)[0], VADStartSpeaking)


def test_the_demo_is_ready_to_run(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("agents", reason="run `uv sync` to install the agent SDK")
    from agent import app

    # The check wants to see keys, but it sends nothing.
    monkeypatch.setenv("OPENAI_API_KEY", "not-used")
    app.check("local").raise_for_problems()
