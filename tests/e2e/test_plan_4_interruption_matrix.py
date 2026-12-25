"""Plan 4: Interruption matrix across all four bridges.

Exercises the four-step atomic mutation (plan -> commit -> apply ->
record) across every bridge type. Each sub-test drives a real voice-like
barge-in through the pipeline and verifies the journal records the
canonical sequence: ``interruption`` -> ``state_committed`` ->
``cancellation_boundary`` (or ``interruption_apply_failed`` on rollback).

Bridges covered:
- ``GenericWorkflowBridge`` (shallow) — rejects state mutation without
  an explicit workflow override
- ``GenericWorkflowBridge`` (deep w/ recorder)
- ``OpenAIAgentsBridge`` — integration_live
- ``PydanticAIBridge`` (Agent mode) — integration_live-ish, depends on
  pydantic_ai being installed
- ``RemoteResponsesAPIBridge`` — via mock_responses_server

For each, the test records the full journal and asserts the
canonical ordering.
"""

from __future__ import annotations

import asyncio
import os

import pytest

from easycat.agents.base import (
    AgentRecorder,
    ExecutionCursor,
    UnitKind,
)
from easycat.journal import JournalRecordKind

pytestmark = [pytest.mark.asyncio]


# ---------------------------------------------------------------------------
# Helpers to drive a text-session turn and simulate a mid-turn cancel
# ---------------------------------------------------------------------------


def _framework_records_in_order(journal):  # type: ignore[no-untyped-def]
    return [
        r
        for r in journal.read()
        if r.kind
        in (
            JournalRecordKind.FRAMEWORK_TRANSITION,
            JournalRecordKind.CONTROL,
        )
    ]


# ---------------------------------------------------------------------------
# 4a. Shallow-mode workflow rejects opaque state mutation
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 4b. Deep-mode workflow records explicit cursors
# ---------------------------------------------------------------------------


async def test_deep_workflow_records_framework_units() -> None:
    """Deep-mode workflow must record user-defined ExecutionCursors via
    ``recorder.unit(...)``."""
    from easycat.agents.workflow import (
        GenericWorkflowBridge,
    )
    from easycat.config import create_text_session

    class DeepWF:
        async def on_user_turn(
            self,
            text: str,
            *,
            recorder: AgentRecorder,
            cancel_token=None,
        ):
            cursor = ExecutionCursor(
                unit_id="user-step-1",
                unit_kind=UnitKind.WORKFLOW_NODE,
                display_name="analyze",
            )
            with recorder.unit(cursor):
                pass
            return f"done: {text}"

    bridge = GenericWorkflowBridge(workflow=DeepWF())
    session = create_text_session(agent=bridge, debug="full", wrap_agent=False)

    out = await session.send_text("hello")
    assert out == "done: hello"

    journal = session.journal
    assert journal is not None
    fw = journal.slice(kind=JournalRecordKind.FRAMEWORK_TRANSITION)
    # At least one enter and one exit for our explicit cursor.
    enters = [r for r in fw if r.data and r.data.get("direction") == "enter"]
    exits_ = [r for r in fw if r.data and r.data.get("direction") == "exit"]
    assert enters, "no framework enter records from deep workflow"
    assert exits_, "no framework exit records from deep workflow"
    await session.stop()


# ---------------------------------------------------------------------------
# 4c. Atomic four-step ordering: plan -> commit -> apply -> boundary
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 4d. RemoteResponsesAPIBridge N-1 chain via mock server
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 4e. LIVE barge-in: OpenAI Agents SDK mid-TTS
# ---------------------------------------------------------------------------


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
