"""Every speech-to-text provider with every text-to-speech provider, in a session.

The tests of a provider do not notice when a session stops handing it what it needs, or when a
setting of its config changes the session around it. These do, also for a new provider, because
the configs come from the tables of the factories.
"""

from __future__ import annotations

from typing import Any

import pytest

from easycat import VoiceApp
from easycat.events import (
    AgentFinal,
    BotStoppedSpeaking,
    STTFinal,
    TTSAudio,
    TurnEnded,
    TurnStarted,
)
from easycat.session.turn_manager import TurnTakingConfig
from easycat.stt.cartesia import CartesiaSTTConfig
from easycat.stt.elevenlabs import ElevenLabsSTTConfig
from easycat.stt.factory import _CATALOG as _STT_CATALOG
from easycat.tts.factory import _CATALOG as _TTS_CATALOG
from tests._sessions import EchoAgent
from tests.integration.harness import (
    EventCollector,
    QueueTransport,
    RecordingTTS,
    ScriptedSTT,
    ScriptedVAD,
    make_chunk,
    patch_provider_factories,
)

pytestmark = [pytest.mark.contract, pytest.mark.integration_local]

# These end the turn themselves by default. The scripted turn here ends with the VAD.
_VAD_ENDS_THE_TURN: dict[type, dict[str, Any]] = {
    CartesiaSTTConfig: {"model": "ink-whisper"},
    ElevenLabsSTTConfig: {"commit_strategy": "manual"},
}


_PAIRS = [
    pytest.param(stt.config_cls, tts.config_cls, id=f"{stt_name}-{tts_name}")
    for stt_name, stt in _STT_CATALOG.specs.items()
    for tts_name, tts in _TTS_CATALOG.specs.items()
]


@pytest.mark.parametrize(("stt_config", "tts_config"), _PAIRS)
def test_a_session_builds_the_providers_with_its_event_bus(
    stt_config: type, tts_config: type
) -> None:
    session = VoiceApp(
        EchoAgent,
        stt=stt_config(api_key="k"),
        tts=tts_config(api_key="k"),
        vad=ScriptedVAD([]),
    ).session(QueueTransport())

    assert session.stt._config.event_bus is session.event_bus
    assert session.tts._config.event_bus is session.event_bus


@pytest.mark.parametrize(("stt_config", "tts_config"), _PAIRS)
async def test_one_turn_runs_from_start_to_end(
    stt_config: type, tts_config: type, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The session gets the real configs, but scripted providers instead of those."""
    vad = ScriptedVAD(["start", "stop"])
    patch_provider_factories(
        monkeypatch, stt=ScriptedSTT(["hello"]), tts=RecordingTTS(chunk_sizes=(640,)), vad=vad
    )
    transport = QueueTransport()
    session = VoiceApp(
        EchoAgent,
        stt=stt_config(api_key="k", **_VAD_ENDS_THE_TURN.get(stt_config, {})),
        tts=tts_config(api_key="k"),
        vad=vad,
        turn_taking=TurnTakingConfig(end_of_turn_silence_ms=1),
    ).session(transport)
    collector = EventCollector(session.event_bus)
    collector.subscribe(TurnStarted, TurnEnded, STTFinal, AgentFinal, TTSAudio, BotStoppedSpeaking)

    async with session:
        await transport.push_audio(make_chunk(), make_chunk())
        await collector.wait_for(BotStoppedSpeaking, timeout=3.0)

    order = [type(event) for event in collector.events]
    assert set(order) == {
        TurnStarted,
        TurnEnded,
        STTFinal,
        AgentFinal,
        TTSAudio,
        BotStoppedSpeaking,
    }
    # The caller's turn can end before or after the answer, so it has no fixed place.
    assert order.index(TurnStarted) < order.index(STTFinal)
    assert order.index(STTFinal) < order.index(AgentFinal)
    assert order.index(STTFinal) < order.index(TTSAudio)
