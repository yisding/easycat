"""A caller interrupts a live bot in the middle of its answer."""

from __future__ import annotations

import asyncio
import os

import pytest

from easycat.journal import JournalRecordKind

pytestmark = [pytest.mark.asyncio]


@pytest.mark.integration_socket
@pytest.mark.integration_live
@pytest.mark.provider_openai
@pytest.mark.surface_agent
@pytest.mark.surface_stt
@pytest.mark.surface_transport
@pytest.mark.surface_tts
async def test_live_openai_agents_barge_in(
    voice_fixtures,
    ws_server_factory,
) -> None:
    """End-to-end real barge-in: drive a long-reply agent, then stream an
    interruption utterance while the bot is speaking."""
    if not os.environ.get("OPENAI_API_KEY"):
        pytest.skip("OPENAI_API_KEY required")
    pytest.importorskip("agents")

    from easycat.transports.websocket import WebSocketConnectionTransport
    from tests.e2e._clients import WSVoiceClient
    from tests.e2e.conftest import build_live_session

    async def builder(ws):  # type: ignore[no-untyped-def]
        transport = WebSocketConnectionTransport(ws)
        return build_live_session(
            transport=transport,
            instructions=(
                "Respond with a very long, detailed answer. Include at least 5 complete sentences."
            ),
        )

    handle = await ws_server_factory(builder)

    question = voice_fixtures["question"].read_bytes()
    interrupt = voice_fixtures["interrupt"].read_bytes()

    async with WSVoiceClient(handle.url) as client:
        await client.wait_for_ready(timeout=5.0)
        await client.negotiate_config(sample_rate=16000)

        # Drive the initial question.
        await client.send_pcm_realtime(question, sample_rate=16000)
        await client.send_silence(seconds=0.8, sample_rate=16000)

        # Wait for bot to start speaking (binary frames start arriving).
        await client.collect_outbound(min_bytes=2000, timeout=30.0)
        # Now barge in.
        await client.send_pcm_realtime(interrupt, sample_rate=16000)
        await client.send_silence(seconds=0.5, sample_rate=16000)
        await asyncio.sleep(2.0)

    session = handle.session
    assert session is not None
    controls = session.journal.slice(kind=JournalRecordKind.CONTROL)
    assert controls, "no CONTROL records; interruption didn't reach journal"

    fw = session.journal.slice(kind=JournalRecordKind.FRAMEWORK_TRANSITION)
    directions = {(r.data.get("direction") if r.data else None) for r in fw}
    assert "enter" in directions and "exit" in directions, (
        f"expected enter/exit framework records, saw {directions}"
    )
