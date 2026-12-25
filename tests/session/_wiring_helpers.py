"""Test helper: a :class:`SessionWiringContext` for a part of a session built on its own."""

from __future__ import annotations

from typing import Any

from easycat._internal.epoch import Epoch
from easycat.session._turn_context import TurnContext
from easycat.session._wiring import SessionWiringContext


async def _noop_drain() -> bool:
    return False


async def _noop_async(*_args: Any, **_kwargs: Any) -> None:
    return None


def make_wiring(**overrides: Any) -> SessionWiringContext:
    """Return a wiring context that does nothing; override what a test needs."""
    identity: Epoch[TurnContext | None] = Epoch(None)
    defaults: dict[str, Any] = {
        "current_turn": lambda: None,
        "capture_identity": identity.capture,
        "correlation_ids": lambda: (None, None),
        "with_correlation": lambda event: event,
        "emit": _noop_async,
        "is_running": lambda: True,
        "input_ended": lambda: None,
        "is_gated": lambda: False,
        "agent_on_hold": lambda: False,
        "is_stt_active": lambda: False,
        "enable_noise_reduction": lambda: False,
        "enable_aec": lambda: False,
        "enable_vad": lambda: False,
        "auto_turn_from_stt_final": lambda: False,
        "stt": lambda: None,
        "tts": lambda: None,
        "stt_track_label": lambda: None,
        "session_actions": lambda: None,
        "drain_session_actions": _noop_drain,
        "fence_session_actions": _noop_async,
        "caller_id_system_message": lambda: None,
        "clear_turn": lambda: None,
        "reset_turn_state": lambda: None,
        "cancel_turn": _noop_async,
        "cut_off_tts_for_text_replacement": _noop_async,
        "stop": _noop_async,
    }
    return SessionWiringContext(**(defaults | overrides))
