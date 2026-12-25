"""Doubles for the tests of one turn: its start, its reply and its end."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from typing import Any

from easycat._internal.log_context import CorrelationFilter
from easycat.agents.base import AgentBridgeEvent, AgentRecorder, AgentTurnInput
from easycat.audio.format import AudioChunk
from easycat.cancel import CancelToken
from easycat.session._stt_committer import STTCommitter
from easycat.session._types import SessionParts
from tests._bridge_helpers import _TestBridgeBase
from tests._fakes import FakeSTT
from tests.session._session_core_helpers import _FAST_TURN, _full_config


class CountingSTT(FakeSTT):
    """Counts the streams it closed, and fails to start or to take audio on request."""

    def __init__(
        self,
        transcript: str = "hello world",
        *,
        fail_on_start: bool = False,
        fail_on_send: bool = False,
    ) -> None:
        super().__init__(transcript)
        self._fail_on_start = fail_on_start
        self._fail_on_send = fail_on_send
        self.end_stream_calls = 0
        self.stream_open = False

    async def start_stream(self) -> None:
        if self._fail_on_start:
            raise RuntimeError("STT start_stream failed")
        self.stream_open = True

    async def send_audio(self, chunk: AudioChunk) -> None:
        if self._fail_on_send:
            raise RuntimeError("STT send_audio failed")

    async def end_stream(self) -> None:
        self.end_stream_calls += 1
        self.stream_open = False
        await super().end_stream()


class ReplyAgent(_TestBridgeBase):
    """Streams one sentence followed by done."""

    async def invoke(
        self,
        turn_input: AgentTurnInput,
        recorder: AgentRecorder,
        cancel_token: CancelToken | None = None,
    ) -> AsyncIterator[AgentBridgeEvent]:
        yield AgentBridgeEvent(kind="text_delta", text="Reply.")
        yield AgentBridgeEvent(kind="done", text="Reply.")


def _config(**overrides: Any) -> SessionParts:
    base = {
        "stt": CountingSTT(transcript="hello"),
        "agent": ReplyAgent(),
        "turn_taking": _FAST_TURN,
    }
    return _full_config(**(base | overrides))


def _current_turn_log_context() -> str:
    record = logging.LogRecord(
        name="easycat.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="hi",
        args=(),
        exc_info=None,
    )
    CorrelationFilter().filter(record)
    return str(record.turn_id)


async def _await_provider_error_notification_parked(committer: STTCommitter) -> None:
    """Join the Error-notification controller that parks a resistant handler.

    The controller parks the handler only after its hard deadline plus a few
    more loop iterations, so a fixed sleep past the deadline loses that race
    when a CPU-starved loop fires both timers in the same iteration. A
    controller that already finished has parked the handler and dropped out
    of the scope, which leaves nothing to join.
    """
    controllers = committer._provider_error_runtime_scope.tasks(
        f"{committer.PROVIDER_ERROR_TASK_NAME}_controller"
    )
    await asyncio.wait_for(asyncio.gather(*controllers), timeout=1)
