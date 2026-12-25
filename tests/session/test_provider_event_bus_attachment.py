"""Public EventBus attachment contracts for injected and configured providers."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from easycat.events import EventBus
from easycat.providers import EventBusBindable
from easycat.session._session import Session
from easycat.session._types import SessionParts
from tests.config._helpers import _IdentitySinkTransport


class _PublicHookProvider:
    def __init__(self) -> None:
        self.received_bus: EventBus | None = None
        self._event_bus: EventBus | None = None
        self._config = SimpleNamespace(event_bus=None)

    def set_event_bus(self, event_bus: EventBus) -> None:
        self.received_bus = event_bus


class _SessionIdProducer(_PublicHookProvider):
    def __init__(self) -> None:
        super().__init__()
        self.received_session_id: str | None = None

    def set_session_id(self, session_id: str) -> None:
        self.received_session_id = session_id


def test_session_attaches_public_event_bus_hook_to_every_audio_stage() -> None:
    bus = EventBus()
    providers = [_PublicHookProvider() for _ in range(6)]

    Session(
        SessionParts(
            runtime_mode="text_session",
            event_bus=bus,
            stt=providers[0],
            tts=providers[1],
            vad=providers[2],
            noise_reducer=providers[3],
            echo_canceller=providers[4],
            transport=providers[5],
        )
    )

    assert all(isinstance(provider, EventBusBindable) for provider in providers)
    assert all(provider.received_bus is bus for provider in providers)
    # The public hook wins; private-name fallbacks are not touched.
    assert all(provider._event_bus is None for provider in providers)
    assert all(provider._config.event_bus is None for provider in providers)


def test_session_binds_correlation_id_to_transport_and_telephony_producers() -> None:
    transport = _SessionIdProducer()
    helper = _SessionIdProducer()

    Session(
        SessionParts(
            runtime_mode="text_session",
            session_id="session-owned-events",
            transport=transport,
            telephony_helpers=(helper,),
        )
    )

    assert transport.received_session_id == "session-owned-events"
    assert helper.received_session_id == "session-owned-events"


def test_failed_public_hook_uses_legacy_event_bus_fallback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class BrokenPublicHook:
        def __init__(self) -> None:
            self._event_bus: EventBus | None = None

        def set_event_bus(self, event_bus: EventBus) -> None:
            del event_bus
            raise RuntimeError("not ready")

    bus = EventBus()
    provider = BrokenPublicHook()
    session = object.__new__(Session)
    session.event_bus = bus

    with caplog.at_level("WARNING", logger="easycat.session"):
        session._maybe_attach_event_bus(provider)

    assert provider._event_bus is bus
    assert "rejected set_event_bus" in caplog.text


def test_async_public_hook_is_rejected_and_uses_legacy_fallback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class AsyncPublicHook:
        def __init__(self) -> None:
            self._event_bus: EventBus | None = None

        async def set_event_bus(self, event_bus: EventBus) -> None:
            self._event_bus = event_bus

    bus = EventBus()
    provider = AsyncPublicHook()
    session = object.__new__(Session)
    session.event_bus = bus

    with caplog.at_level("WARNING", logger="easycat.session"):
        session._maybe_attach_event_bus(provider)

    assert provider._event_bus is bus
    assert "set_event_bus() must be synchronous" in caplog.text


def test_legacy_config_fallback_remains_compatible_and_preserves_explicit_bus() -> None:
    session_bus = EventBus()
    explicit_bus = EventBus()
    unset = SimpleNamespace(_config=SimpleNamespace(event_bus=None))
    configured = SimpleNamespace(_config=SimpleNamespace(event_bus=explicit_bus))
    session = object.__new__(Session)
    session.event_bus = session_bus

    session._maybe_attach_event_bus(unset)
    session._maybe_attach_event_bus(configured)

    assert unset._config.event_bus is session_bus
    assert configured._config.event_bus is explicit_bus


@dataclass(frozen=True)
class _ConfiguredStage:
    event_bus: EventBus | None = None


@dataclass
class _DataclassLiveStage:
    event_bus: EventBus | None = None

    async def process(self, chunk):
        if False:
            yield chunk

    def configure(self, **kwargs) -> None:
        del kwargs

    def feed_reference(self, chunk) -> None:
        del chunk

    def set_event_bus(self, event_bus: EventBus) -> None:
        self.event_bus = event_bus


def test_build_injects_bus_into_registered_stage_configs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from easycat.session import _build

    captured: dict[str, _ConfiguredStage] = {}

    def record(name: str):
        def create(stage: _ConfiguredStage) -> object:
            captured[name] = stage
            return object()

        return create

    def build_stages(stage: object, bus: EventBus) -> _build.Providers:
        bot = SimpleNamespace(
            stt=stage,
            tts=stage,
            vad=stage,
            noise_reduction=stage,
            echo_cancellation=stage,
            stt_ends_turns=False,
            where=_IdentitySinkTransport(),
        )
        with ExitStack() as rollback:
            return _build._providers(bot, None, bus, rollback)

    names = ("create_stt", "create_tts", "create_vad", "create_noise_reducer")
    for name in (*names, "create_echo_canceller"):
        monkeypatch.setattr(_build, name, record(name))

    bus = EventBus()
    build_stages(_ConfiguredStage(), bus)

    assert captured == {
        name: _ConfiguredStage(event_bus=bus) for name in (*names, "create_echo_canceller")
    }

    captured.clear()
    live_stage = _DataclassLiveStage()
    providers = build_stages(live_stage, bus)

    # The builder uses a provider the caller built, so it never makes another.
    assert providers.vad is providers.noise_reducer is providers.echo_canceller is live_stage
    assert set(captured) == {"create_stt", "create_tts"}
    assert live_stage.event_bus is None  # Session attaches it through set_event_bus.
