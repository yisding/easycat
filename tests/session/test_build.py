"""Building a session: the order, who owns what, and the rollback when a step fails."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from easycat import EasyConfig, create_session, create_text_session
from easycat.audio.noise_reduction import PassthroughNoiseReducer
from easycat.config import TextSessionConfig
from easycat.journal.artifacts import InMemoryArtifactStore
from easycat.session import _build
from easycat.session._resolve import Description, Resolved, resolve
from tests.config._helpers import (
    _DummyAgent,
    _IdentitySinkTransport,
    _stub_audio_backends,
)


class _RollbackSTT:
    async def start_stream(self) -> None:
        pass

    async def send_audio(self, _chunk: object) -> None:
        pass

    async def commit_segment(self) -> None:
        pass

    async def end_stream(self) -> None:
        pass

    async def events(self):
        if False:
            yield None


class _RollbackTTS:
    async def synthesize(self, _text: str):
        if False:
            yield None

    async def stop(self) -> None:
        pass

    async def cancel(self) -> None:
        pass


class _ClosableVAD:
    def __init__(self) -> None:
        self.close_calls = 0

    def configure(self, **_kwargs: object) -> None:
        pass

    async def process(self, _chunk: object):
        if False:
            yield None

    def close(self) -> None:
        self.close_calls += 1


class _ClosableNoiseReducer:
    def __init__(self) -> None:
        self.close_calls = 0

    async def process(self, chunk: object) -> object:
        return chunk

    def close(self) -> None:
        self.close_calls += 1


class _ClosableEchoCanceller:
    def __init__(self) -> None:
        self.close_calls = 0

    async def process(self, chunk: object) -> object:
        return chunk

    def feed_reference(self, _chunk: object) -> None:
        pass

    def close(self) -> None:
        self.close_calls += 1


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
    _stub_audio_backends(monkeypatch)
    artifact_store = _tracked_artifact_store(monkeypatch)
    journal = Mock()
    captured: dict[str, object] = {}

    def create_tracked_journal(**kwargs: object) -> Mock:
        captured.update(kwargs)
        return journal

    monkeypatch.setattr(_build, "InMemoryRingBuffer", create_tracked_journal)

    session = create_session(
        EasyConfig(openai_api_key="test-key", agent=_DummyAgent(), debug="light")
    )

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
        create_session(EasyConfig(openai_api_key="test-key", agent=_DummyAgent(), debug="light"))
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
        create_session(EasyConfig(openai_api_key="test-key", agent=_DummyAgent(), debug="light"))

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
    _stub_audio_backends(monkeypatch)
    journal = Mock()
    captured: dict[str, object] = {}

    def create_tracked_journal(*_args: object, **kwargs: object) -> Mock:
        captured.update(kwargs)
        return journal

    monkeypatch.setattr(_build, journal_class, create_tracked_journal)

    session = create_session(
        EasyConfig(
            openai_api_key="test-key",
            agent=_DummyAgent(),
            debug=debug,
            journal_capacity=42_000,
            journal_redaction="pii",
            journal_retention="delete",
            data_dir=tmp_path,
        )
    )

    assert session._journal is journal
    assert session._run_ctx.journal_detail == debug
    for name, value in expected.items():
        assert captured[name] == (tmp_path if value == "DATA_DIR" else value)


def test_debug_off_records_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _stub_audio_backends(monkeypatch)

    session = create_session(
        EasyConfig(openai_api_key="test-key", agent=_DummyAgent(), debug="off")
    )

    assert session._journal is None
    assert session._artifact_store is None


def test_post_build_failure_rolls_back_acquired_journal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stub_audio_backends(monkeypatch)
    journal = _tracked_journal(monkeypatch)
    artifact_store = _tracked_artifact_store(monkeypatch)

    def fail_snapshot(_bot: Resolved) -> object:
        raise RuntimeError("snapshot failed")

    monkeypatch.setattr(_build, "_settings_for_bundles", fail_snapshot)

    with pytest.raises(RuntimeError, match="snapshot failed"):
        create_session(EasyConfig(openai_api_key="test-key", agent=_DummyAgent(), debug="light"))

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
        create_session(EasyConfig(openai_api_key="test-key", agent=_DummyAgent(), debug="light"))

    assert caught.value is factory_error
    journal.close.assert_called_once_with()
    assert artifact_store.close_calls == 1


def _injected(**providers: object) -> Resolved:
    """A session made of providers the test built."""
    settings: dict[str, object] = {
        "agent": _DummyAgent(),
        "stt": _RollbackSTT(),
        "tts": _RollbackTTS(),
        "vad": _ClosableVAD(),
        **providers,
    }
    return resolve(Description(**settings), _IdentitySinkTransport(), {})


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
        create_text_session(TextSessionConfig(agent=_DummyAgent(), debug="light"))

    assert caught.value is factory_error
    journal.close.assert_called_once_with()
    assert artifact_store.close_calls == 1


def test_an_echo_canceller_failure_comes_before_the_transport_and_after_the_vad(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Construction order: VAD and noise precede echo, and echo precedes transport.

    Failing the *echo* step pins two orderings the transport-failure test cannot
    see: the parts built before it are already registered for rollback, and the
    transport is never reached.
    """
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
    providers = {
        "stt": _RollbackSTT(),
        "tts": _RollbackTTS(),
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


def test_a_reducer_that_passes_audio_through_is_no_noise_reduction(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Whoever injects one asked for no noise reduction, so nothing warns that it is missing."""
    session = _build.build(_injected(noise_reduction=PassthroughNoiseReducer()))

    assert session._enable_noise_reduction is False
    assert "passthrough" not in caplog.text


def test_build_uses_the_connection_it_is_given(monkeypatch: pytest.MonkeyPatch) -> None:
    """A server resolves once and builds a session for every connection."""
    bot = _injected()
    first, second = _IdentitySinkTransport(), _IdentitySinkTransport()

    sessions = [_build.build(bot, transport=connection) for connection in (first, second)]

    assert [session.transport for session in sessions] == [first, second]
    assert sessions[0].session_id != sessions[1].session_id
    assert _build.build(bot, session_id="caller-1").session_id == "caller-1"


def test_the_built_transport_gets_the_session_bus_unless_it_has_one() -> None:
    connection = _IdentitySinkTransport()
    connection._event_bus = None

    session = _build.build(_injected(), transport=connection)

    assert connection._event_bus is session.event_bus


def test_session_keeps_no_reference_to_the_resolved_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """They hold the keys, so the session keeps only the settings a bundle may show."""
    _stub_audio_backends(monkeypatch)

    session = create_session(
        EasyConfig(openai_api_key="test-key", agent=_DummyAgent(), debug="off")
    )

    assert not any(isinstance(value, Resolved) for value in vars(session).values())
    assert isinstance(session._easycat_config, SimpleNamespace)
