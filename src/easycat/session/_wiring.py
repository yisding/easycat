"""What the parts of a session can ask the session for.

``AudioInput``, ``STTCommitter``, ``TTSScheduler`` and the others read the active turn,
the running flag, the providers and so on from one :class:`SessionWiringContext`. It
holds functions and not values, so a part always gets the current value, and can be
constructed before the part that answers.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from easycat._internal.epoch import Lease
from easycat.cancel import CancelToken
from easycat.session._turn_context import TurnContext

if TYPE_CHECKING:
    from easycat.providers import STTProvider, TTSProvider
    from easycat.session._session import Session
    from easycat.session.actions import SessionActions


class _SessionTurnHandle:
    """The active turn of a session, for the parts that may read and change it."""

    __slots__ = ("_session",)

    def __init__(self, session: Session) -> None:
        self._session = session

    @property
    def current(self) -> TurnContext | None:
        return self._session._turn

    def begin(
        self,
        turn_id: str,
        cancel_token: CancelToken | None = None,
    ) -> TurnContext:
        return self._session._begin_turn(turn_id, cancel_token)

    def set(self, turn: TurnContext | None) -> None:
        if turn is None:
            self._session._turn_lifecycle.clear_identity()
        else:
            self._session._turn_lifecycle.publish_identity(turn)

    def capture_identity(self) -> Lease[TurnContext | None]:
        return self._session._turn_lifecycle.capture_identity()


@dataclass(frozen=True)
class SessionWiringContext:
    """Functions that read a session, or ask it to do something."""

    # ── Turn pointer / correlation ───────────────────────────────
    current_turn: Callable[[], TurnContext | None]
    capture_identity: Callable[[], Lease[TurnContext | None]]
    correlation_ids: Callable[[], tuple[str | None, str | None]]
    with_correlation: Callable[[Any], Any]
    emit: Callable[[Any], Awaitable[None]]

    # ── Lifecycle flags ──────────────────────────────────────────
    is_running: Callable[[], bool]
    input_ended: Callable[[], None]
    is_gated: Callable[[], bool]
    agent_on_hold: Callable[[], bool]
    is_stt_active: Callable[[], bool]

    # ── Pipeline enable knobs (live values) ──────────────────────
    enable_noise_reduction: Callable[[], bool]
    enable_aec: Callable[[], bool]
    enable_vad: Callable[[], bool]
    auto_turn_from_stt_final: Callable[[], bool]

    # ── Provider getters ─────────────────────────────────
    stt: Callable[[], STTProvider]
    tts: Callable[[], TTSProvider]

    # The track that the transport promises to carry only the caller (Twilio's
    # ``"inbound"``), or None. It labels transcripts for the telephony classifiers.
    stt_track_label: Callable[[], str | None]

    # ── Session-owned services ───────────────────────────────────
    session_actions: Callable[[], SessionActions | None]
    drain_session_actions: Callable[[], Awaitable[bool]]
    fence_session_actions: Callable[[str], Awaitable[None]]
    caller_id_system_message: Callable[[], str | None]

    # ── Turn-state mutation ──────────────────────────────────────
    clear_turn: Callable[[], None]
    reset_turn_state: Callable[[], None]

    # ── Lifecycle verbs ──────────────────────────────────────────
    cancel_turn: Callable[..., Awaitable[None]]
    cut_off_tts_for_text_replacement: Callable[[], Awaitable[None]]
    stop: Callable[[], Awaitable[None]]


def _coerce_track_label(value: Any) -> str | None:
    """Return a non-empty string track label, else ``None``."""
    if isinstance(value, str) and value:
        return value
    return None


def build_wiring(session: Session) -> SessionWiringContext:
    """Return the wiring of ``session``."""

    def _clear_turn() -> None:
        session._turn_lifecycle.clear_identity()

    return SessionWiringContext(
        current_turn=lambda: session._turn,
        capture_identity=session._turn_lifecycle.capture_identity,
        correlation_ids=lambda: (
            session.session_id,
            active.id if (active := session._active_turn()) else None,
        ),
        with_correlation=session._with_correlation,
        emit=session._emit,
        is_running=lambda: session._is_running,
        input_ended=session._lifecycle.input_ended,
        is_gated=lambda: session._is_gated,
        agent_on_hold=lambda: session.agent_on_hold,
        is_stt_active=lambda: session._stt_committer.is_active,
        enable_noise_reduction=lambda: session._enable_noise_reduction,
        enable_aec=lambda: session._enable_aec,
        enable_vad=lambda: session._enable_vad,
        auto_turn_from_stt_final=lambda: session._auto_turn_from_stt_final,
        stt=lambda: session.stt,
        tts=lambda: session.tts,
        stt_track_label=lambda: _coerce_track_label(
            getattr(session.transport, "inbound_stt_track", None)
        ),
        session_actions=lambda: session._session_actions,
        drain_session_actions=session._action_runner.drain,
        fence_session_actions=session._action_runner.fence,
        caller_id_system_message=session._caller_id.system_message,
        clear_turn=_clear_turn,
        reset_turn_state=session._cancellation.reset_turn_state,
        cancel_turn=session.cancel_turn,
        cut_off_tts_for_text_replacement=session._cancellation.cut_off_tts_for_text_replacement,
        stop=lambda: session.stop(),
    )


__all__ = ["SessionWiringContext", "_SessionTurnHandle", "build_wiring"]
