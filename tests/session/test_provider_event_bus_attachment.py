"""What a session gives its providers: its event bus, its id, and a place for their tasks."""

from __future__ import annotations

from contextlib import ExitStack
from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from easycat._internal.provider_errors import ProviderErrorEmitter
from easycat._internal.task_scope import RuntimeScope
from easycat.events import ErrorStage, EventBus
from easycat.providers import EventBusBindable
from easycat.session._session import Session
from easycat.session._types import SessionParts
from easycat.stt.base import STTBase
from tests._fakes import FakeTransport, FakeTTS


class _PublicHookProvider:
    def __init__(self) -> None:
        self.received_bus: EventBus | None = None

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


def _raise(_event_bus: EventBus) -> None:
    raise RuntimeError("not ready")


async def _asynchronous(_event_bus: EventBus) -> None:
    raise AssertionError("nobody awaits this")


async def test_the_tasks_of_a_provider_belong_to_the_session() -> None:
    class ScopedTransport(FakeTransport):
        runtime_scope: RuntimeScope | None = None

        def set_runtime_scope(self, parent: RuntimeScope, *, name: str) -> None:
            self.runtime_scope = parent.create_child(name)

    class ScopedTTS(FakeTTS):
        runtime_scope: RuntimeScope | None = None

        def set_runtime_scope(self, parent: RuntimeScope, *, name: str) -> None:
            self.runtime_scope = parent.create_child(name)

    class ErrorEmittingSTT(ProviderErrorEmitter, STTBase):
        _error_stage = ErrorStage.STT
        _provider_error_name = "fake-stt"

        def __init__(self) -> None:
            super().__init__()
            self._init_emit_tasks()

    stt, tts, transport = ErrorEmittingSTT(), ScopedTTS(), ScopedTransport()
    session = Session(
        SessionParts(runtime_mode="text_session", stt=stt, tts=tts, transport=transport)
    )

    scopes = {
        "stt-provider-runtime": stt._runtime_scope,
        "stt-provider-events": stt._event_tasks.scope,
        "tts-provider-runtime": tts.runtime_scope,
        "transport-runtime": transport.runtime_scope,
    }
    for name, scope in scopes.items():
        assert scope is not None
        assert (scope.name, scope.parent) == (name, session._runtime_scope)
    await session.stop(force=True)


@pytest.mark.parametrize("hook", [_raise, _asynchronous])
def test_a_provider_that_refuses_the_bus_costs_a_warning(
    hook: object, caplog: pytest.LogCaptureFixture
) -> None:
    provider = SimpleNamespace(set_event_bus=hook)

    with caplog.at_level("WARNING", logger="easycat.session"):
        Session(SessionParts(runtime_mode="text_session", stt=provider))

    assert "rejected set_event_bus" in caplog.text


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
            where=FakeTransport(),
        )
        with ExitStack() as rollback:
            return _build._providers(bot, bus, rollback)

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
