"""A turn manager for tests, with what it did and what it told the session."""

from __future__ import annotations

from typing import Any

from easycat.audio.format import PCM16_MONO_16K, AudioChunk
from easycat.events import (
    BotStartedSpeaking,
    BotStoppedSpeaking,
    Event,
    EventBus,
    Interruption,
    TurnEnded,
    TurnStarted,
    VADStartSpeaking,
    VADStopSpeaking,
)
from easycat.session.turn_manager import TurnManager, TurnTakingConfig


def frame(mark: int = 0, *, n_bytes: int = 640) -> AudioChunk:
    """20 ms of audio. The mark tells it from other frames."""
    return AudioChunk(data=bytes([mark]) * n_bytes, format=PCM16_MONO_16K)


class Turns:
    """Drives a :class:`TurnManager` as a session does. Settings are those of the config."""

    def __init__(self, bus: EventBus | None = None, **settings: Any) -> None:
        self.bus = bus or EventBus()
        self.events: list[Event] = []
        self.steps: list[tuple[str, str, str]] = []
        for kind in (TurnStarted, TurnEnded, BotStartedSpeaking, BotStoppedSpeaking, Interruption):
            self.bus.subscribe(kind, self.events.append)
        self.manager = TurnManager(
            self.bus,
            config=TurnTakingConfig(**settings),
            cancel_turn_callback=self.cut_off_the_bot,
        )
        self.manager.bind_session("session")
        self.manager.bind_journal_hook(
            lambda old, new, reason, _turn_id: self.steps.append((old.value, new.value, reason))
        )

    async def cut_off_the_bot(self) -> bool | None:
        await self.bus.emit(Interruption())
        return None

    @property
    def state(self) -> str:
        return self.manager.state.value

    def count(self, kind: type[Event]) -> int:
        return sum(isinstance(event, kind) for event in self.events)

    # ── What happens in a call ───────────────────────────────────

    async def caller_speaks(self) -> None:
        await self.manager.on_vad_event(VADStartSpeaking())

    async def caller_pauses(self) -> None:
        await self.manager.on_vad_event(VADStopSpeaking())

    async def wait_for_the_end_of_the_turn(self) -> None:
        timer = self.manager._silence_timer_task
        assert timer is not None
        await timer

    async def caller_says_something(self) -> None:
        """One turn of the caller. Give the manager a short ``end_of_turn_silence_ms``."""
        await self.caller_speaks()
        await self.caller_pauses()
        await self.wait_for_the_end_of_the_turn()
