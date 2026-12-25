"""Building a session: the order, who owns what, and the rollback when a step fails."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from easycat import DebugConfig, SmartTurnConfig, VoiceApp
from easycat.agents.runner import AgentRunner
from easycat.audio.noise_reduction import PassthroughNoiseReducer
from easycat.events import EventBus
from easycat.journal.artifacts import InMemoryArtifactStore
from easycat.session import _build
from easycat.session._resolve import Resolved, resolve
from easycat.session._silent import NoopAgent
from easycat.stt.openai import OpenAISTT
from easycat.tts.input import TTSInputPolicy
from easycat.tts.openai import OpenAITTS
from tests._fakes import FakeSTT, FakeTransport, FakeTTS, FakeVAD
from tests._sessions import EchoAgent, make_app, make_session, make_text_session


class _Closable:
    close_calls = 0

    def close(self) -> None:
        self.close_calls += 1


class _ClosableVAD(_Closable, FakeVAD):
    pass


class _ClosableNoiseReducer(_Closable):
    async def process(self, chunk: object) -> object:
        return chunk


class _ClosableEchoCanceller(_ClosableNoiseReducer):
    def feed_reference(self, _chunk: object) -> None:
        pass


class _TrackedArtifactStore(InMemoryArtifactStore):
    def __init__(self) -> None:
        super().__init__()
        self.close_calls = 0
        self.close_error: BaseException | None = None

    def close(self) -> None:
        self.close_calls += 1
        if self.close_error is not None:
            raise self.close_error
        super().close()


def _tracked_journal(monkeypatch: pytest.MonkeyPatch) -> Mock:
    journal = Mock()
    monkeypatch.setattr(_build, "_journal", lambda *_args: journal)
    return journal


def _tracked_artifact_store(monkeypatch: pytest.MonkeyPatch) -> _TrackedArtifactStore:
    artifact_store = _TrackedArtifactStore()
    monkeypatch.setattr(
        _build,
        "_artifact_store",
        lambda *_args, **_kwargs: artifact_store,
    )
    return artifact_store


def test_successful_session_build_transfers_journal_ownership(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact_store = _tracked_artifact_store(monkeypatch)
    journal = Mock()
    captured: dict[str, object] = {}

    def create_tracked_journal(**kwargs: object) -> Mock:
        captured.update(kwargs)
        return journal

    monkeypatch.setattr(_build, "InMemoryRingBuffer", create_tracked_journal)

    session = make_session()

    assert session._journal is journal
    assert session._artifact_store is artifact_store
    assert captured["artifact_store"] is artifact_store
    assert session._run_ctx.journal_detail == "light"
    journal.close.assert_not_called()
    assert artifact_store.close_calls == 0


def test_journal_creation_failure_closes_artifact_store_before_reraising(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact_store = _tracked_artifact_store(monkeypatch)

    def fail_journal(*_args: object) -> object:
        raise RuntimeError("journal build failed")

    monkeypatch.setattr(_build, "_journal", fail_journal)
    retained_error: RuntimeError | None = None

    try:
        make_session()
    except RuntimeError as exc:
        retained_error = exc

    assert retained_error is not None
    assert str(retained_error) == "journal build failed"
    assert artifact_store.close_calls == 1


def test_journal_creation_failure_preserves_error_when_artifact_close_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact_store = _tracked_artifact_store(monkeypatch)
    artifact_store.close_error = RuntimeError("artifact close failed")
    factory_error = RuntimeError("journal build failed")

    def fail_journal(*_args: object) -> object:
        raise factory_error

    monkeypatch.setattr(_build, "_journal", fail_journal)

    with pytest.raises(RuntimeError, match="journal build failed") as caught:
        make_session()

    assert caught.value is factory_error
    assert artifact_store.close_calls == 1


@pytest.mark.parametrize(
    ("debug", "journal_class", "expected"),
    [
        ("light", "InMemoryRingBuffer", {"capacity": 42_000, "redaction": "pii"}),
        (
            "full",
            "SqliteJournal",
            {"data_dir": "DATA_DIR", "retention_mode": "delete", "redaction": "pii"},
        ),
    ],
)
def test_debug_level_picks_the_journal_and_forwards_its_settings(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    debug: str,
    journal_class: str,
    expected: dict[str, object],
) -> None:
    journal = Mock()
    captured: dict[str, object] = {}

    def create_tracked_journal(*_args: object, **kwargs: object) -> Mock:
        captured.update(kwargs)
        return journal

    monkeypatch.setattr(_build, journal_class, create_tracked_journal)

    session = make_session(
        debug=DebugConfig(
            level=debug,
            journal_capacity=42_000,
            redaction="pii",
            retention="delete",
            data_dir=tmp_path,
        )
    )

    assert session._journal is journal
    assert session._run_ctx.journal_detail == debug
    for name, value in expected.items():
        assert captured[name] == (tmp_path if value == "DATA_DIR" else value)


def test_debug_off_records_nothing() -> None:
    session = make_session(debug="off")

    assert session._journal is None
    assert session._artifact_store is None


def test_post_build_failure_rolls_back_acquired_journal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    journal = _tracked_journal(monkeypatch)
    artifact_store = _tracked_artifact_store(monkeypatch)

    def fail_snapshot(_bot: Resolved) -> object:
        raise RuntimeError("snapshot failed")

    monkeypatch.setattr(_build, "_settings_for_bundles", fail_snapshot)

    with pytest.raises(RuntimeError, match="snapshot failed"):
        make_session()

    journal.close.assert_called_once_with()
    assert artifact_store.close_calls == 1


def test_build_failure_rolls_back_acquired_journal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    journal = _tracked_journal(monkeypatch)
    artifact_store = _tracked_artifact_store(monkeypatch)
    artifact_store.close_error = RuntimeError("artifact close failed")
    factory_error = RuntimeError("audio build failed")

    def fail_providers(*_args: object) -> object:
        raise factory_error

    monkeypatch.setattr(_build, "_providers", fail_providers)

    with pytest.raises(RuntimeError, match="audio build failed") as caught:
        make_session()

    assert caught.value is factory_error
    journal.close.assert_called_once_with()
    assert artifact_store.close_calls == 1


def _injected(where: Any = None, **providers: object) -> Resolved:
    """A session made of providers the test built."""
    parts = {"stt": FakeSTT(), "tts": FakeTTS(), "vad": FakeVAD(), **providers}
    return resolve(VoiceApp(EchoAgent(), **parts), where or FakeTransport(), {})


def test_audio_pipeline_failure_closes_sync_noise_and_echo_resources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Later construction failures cannot leak already-created DSP resources."""
    vad = _ClosableVAD()
    noise_reducer = _ClosableNoiseReducer()
    echo_canceller = _ClosableEchoCanceller()

    def fail_transport(_where: object, _event_bus: object) -> object:
        raise RuntimeError("transport build failed")

    monkeypatch.setattr(_build, "_transport", fail_transport)

    with pytest.raises(RuntimeError, match="transport build failed"):
        _build.build(
            _injected(vad=vad, noise_reduction=noise_reducer, echo_cancellation=echo_canceller)
        )

    assert vad.close_calls == 1
    assert noise_reducer.close_calls == 1
    assert echo_canceller.close_calls == 1


def test_text_build_failure_rolls_back_acquired_journal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    journal = _tracked_journal(monkeypatch)
    artifact_store = _tracked_artifact_store(monkeypatch)
    artifact_store.close_error = RuntimeError("artifact close failed")
    factory_error = RuntimeError("text build failed")

    def fail_session(_config: object) -> object:
        raise factory_error

    monkeypatch.setattr(_build, "Session", fail_session)

    with pytest.raises(RuntimeError, match="text build failed") as caught:
        make_text_session()

    assert caught.value is factory_error
    journal.close.assert_called_once_with()
    assert artifact_store.close_calls == 1


def test_a_vad_is_closed_when_the_agent_is_refused() -> None:
    vad = _ClosableVAD()
    refuses_its_settings = Mock(spec=["run", "configure_runtime"])
    refuses_its_settings.configure_runtime.side_effect = RuntimeError("agent refused")

    with pytest.raises(RuntimeError, match="agent refused"):
        _build.build(replace(_injected(vad=vad), agent=refuses_its_settings))

    assert vad.close_calls == 1


def test_an_echo_canceller_failure_comes_before_the_transport_and_after_the_vad(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The VAD is closed again, and no transport was made."""
    vad = _ClosableVAD()
    noise_reducer = _ClosableNoiseReducer()
    transports_built: list[object] = []

    def fail_echo(_config: object) -> object:
        raise RuntimeError("echo build failed")

    monkeypatch.setattr(_build, "create_echo_canceller", fail_echo)
    monkeypatch.setattr(_build, "_transport", lambda where, _bus: transports_built.append(where))

    with pytest.raises(RuntimeError, match="echo build failed"):
        _build.build(_injected(vad=vad, noise_reduction=noise_reducer))

    assert vad.close_calls == 1
    assert noise_reducer.close_calls == 1
    assert transports_built == []


def test_the_providers_the_caller_built_reach_the_session() -> None:
    class PlainTextTTS(FakeTTS):
        input_policy = TTSInputPolicy.plain_text()

    providers = {
        "stt": FakeSTT(),
        "tts": PlainTextTTS(),
        "vad": _ClosableVAD(),
        "noise_reduction": _ClosableNoiseReducer(),
        "echo_cancellation": _ClosableEchoCanceller(),
    }
    bot = _injected(**providers)

    session = _build.build(bot)

    built = (session.stt, session.tts, session.vad, session.noise_reducer, session.echo_canceller)
    assert all(part is given for part, given in zip(built, providers.values(), strict=True))
    assert session.transport is bot.where
    assert session._enable_noise_reduction is True
    assert session._enable_aec is True


def test_a_reducer_that_passes_audio_through_is_no_noise_reduction(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Whoever injects one asked for no noise reduction, so nothing warns that it is missing."""
    session = _build.build(_injected(noise_reduction=PassthroughNoiseReducer()))

    assert session._enable_noise_reduction is False
    assert "passthrough" not in caplog.text


def test_build_uses_the_connection_it_is_given() -> None:
    bot = _injected()
    first, second = FakeTransport(), FakeTransport()

    sessions = [_build.build(replace(bot, where=each)) for each in (first, second)]

    assert [session.transport for session in sessions] == [first, second]
    assert sessions[0].session_id != sessions[1].session_id
    assert _build.build(bot, session_id="caller-1").session_id == "caller-1"


def test_session_keeps_no_reference_to_the_resolved_settings() -> None:
    """They hold the keys, so the session keeps only the settings a bundle may show."""

    session = make_session(debug="off")

    assert not any(isinstance(value, Resolved) for value in vars(session).values())
    assert isinstance(session._easycat_config, SimpleNamespace)


# ── What the session is made of ──────────────────────────────────────


def test_a_provider_name_builds_that_provider_on_the_bus_of_the_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")

    session = make_session(stt="openai", tts="openai")

    assert isinstance(session.stt, OpenAISTT)
    assert isinstance(session.tts, OpenAITTS)
    assert session.stt._config.event_bus is session.event_bus
    assert session.tts._config.event_bus is session.event_bus


@pytest.mark.parametrize("wanted", [False, True])
def test_a_noise_reducer_is_built_only_on_request(
    monkeypatch: pytest.MonkeyPatch, wanted: bool
) -> None:
    built = Mock(return_value=_ClosableNoiseReducer())
    monkeypatch.setattr(_build, "create_noise_reducer", built)

    session = make_session(noise_reduction=wanted)

    assert built.call_count == int(wanted)
    assert session._enable_noise_reduction is wanted


async def test_a_session_can_be_built_on_another_thread(tmp_path: Path) -> None:
    app = make_app(debug=DebugConfig(level="full", data_dir=tmp_path))

    session = await asyncio.to_thread(app.session, FakeTransport())

    assert session._journal is not None
    await session.stop(force=True)


async def test_a_disk_that_fails_turns_no_caller_away(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "data").write_text("a file, where the directory should be")

    session = make_text_session(debug=DebugConfig(level="full", data_dir=tmp_path / "data"))

    assert await session.send_text("Hello") == "You said Hello"
    assert "cannot be recorded on disk" in caplog.text
    await session.stop()
    assert "turn_ended" in [record.name for record in session.journal.read()]


@pytest.mark.parametrize("make", [make_session, make_text_session])
def test_the_settings_reach_the_session(make: Callable[..., Any]) -> None:
    debug = DebugConfig(slow_handler_threshold_s=0.125, handler_error_policy="raise")

    session = make(warmup=False, debug=debug)

    assert session._warmup.enabled is False
    assert isinstance(session.event_bus, EventBus)
    assert session.event_bus.slow_handler_threshold_s == 0.125
    assert session.event_bus.handler_error_policy == "raise"


def test_the_endpoint_threshold_reaches_the_turn_manager(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_build, "create_smart_turn", lambda _config: None)
    monkeypatch.setattr("easycat.session._resolve.is_installed", lambda _module: True)

    session = make_session(smart_turn=SmartTurnConfig(threshold=0.7))

    assert session._turn_manager._config.endpoint_threshold == 0.7


def test_the_data_directory_is_known_when_the_emergency_export_starts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    exports_to: list[object] = []
    monkeypatch.setattr(
        _build,
        "install_emergency_export",
        lambda session: exports_to.append(session._data_dir),
    )

    make_session(debug=DebugConfig(data_dir=tmp_path, emergency_export=True))

    assert exports_to == [tmp_path]


# ── The agent ────────────────────────────────────────────────────────


@pytest.mark.parametrize("make", [make_session, make_text_session])
def test_the_agent_gets_the_mcp_servers_and_a_runner(make: Callable[..., Any]) -> None:
    class ToolAgent(EchoAgent):
        mcp_servers: list[str] | None = None

        def configure_runtime(self, *, mcp_servers: list[str] | None = None, **_: Any) -> None:
            self.mcp_servers = mcp_servers

    agent = ToolAgent()

    with_servers = make(agent=agent, mcp_servers=["https://tools.example"])
    assert isinstance(with_servers.agent, AgentRunner)
    assert with_servers.agent._agent is agent
    assert agent.mcp_servers == ["https://tools.example"]

    # A session without servers takes away the ones that an earlier session gave.
    make(agent=agent)
    assert agent.mcp_servers == []


def test_a_text_session_without_an_agent_answers_nothing() -> None:
    runner = _build._agent(resolve(VoiceApp(None), "text", {}))

    assert isinstance(runner, AgentRunner)
    assert isinstance(runner._agent, NoopAgent)


def test_an_openai_agent_is_adapted() -> None:
    agents = pytest.importorskip("agents")
    from easycat.agents.openai_agents import OpenAIAgentsBridge

    session = make_text_session(agents.Agent(name="test", instructions="hi"))

    assert isinstance(session.agent, AgentRunner)
    assert isinstance(session.agent._agent, OpenAIAgentsBridge)


def test_a_pydantic_ai_agent_is_adapted() -> None:
    pydantic_ai = pytest.importorskip("pydantic_ai")
    from pydantic_ai.models.test import TestModel

    from easycat.agents.pydantic_ai import PydanticAIBridge

    session = make_text_session(pydantic_ai.Agent(TestModel(custom_output_text="ok")))

    assert isinstance(session.agent, AgentRunner)
    assert isinstance(session.agent._agent, PydanticAIBridge)
