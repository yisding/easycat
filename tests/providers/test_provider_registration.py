"""Your own STT, TTS, VAD, noise reducer or echo canceller: by name, config or instance."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any

import pytest

from easycat import AudioChunk
from easycat import providers as protocols
from easycat._internal.provider_catalog import ProviderCatalog
from easycat._provider_registry import (
    credential_env_vars,
    provider_env_vars,
    provider_extras,
    provider_probe_modules,
)
from easycat.audio import echo_cancellation, noise_reduction
from easycat.events import Event
from easycat.stt import factory as stt_factory
from easycat.tts import factory as tts_factory
from easycat.vad import factory as vad_factory
from tests import _fakes
from tests._sessions import make_session
from tests.cli._projects import render


@dataclass
class FakeConfig:
    model: str = "fake-v1"


class FakeSTT(_fakes.FakeSTT):
    def __init__(self, config: FakeConfig) -> None:
        super().__init__()
        self.config = config


class FakeTTS(_fakes.FakeTTS):
    def __init__(self, config: FakeConfig) -> None:
        super().__init__()
        self.config = config


class FakeVAD:
    def __init__(self, config: FakeConfig) -> None:
        self.config = config

    async def process(self, chunk: AudioChunk) -> AsyncIterator[Event]:
        return
        yield

    def configure(self, **_settings: float) -> None:
        pass


class FakeNoiseReducer:
    def __init__(self, config: FakeConfig) -> None:
        self.config = config

    async def process(self, chunk: AudioChunk) -> AudioChunk:
        return chunk


class FakeEchoCanceller(FakeNoiseReducer):
    def feed_reference(self, chunk: AudioChunk) -> None:
        pass


@dataclass(frozen=True)
class Stage:
    app_field: str
    provider: type
    protocol: type
    catalog: ProviderCatalog
    register: Callable[..., None]
    available: Callable[[], list[str]]
    create: Callable[[Any], Any]
    builtin_name: str
    entry_point_group: str
    session_attribute: str


STT = Stage(
    "stt",
    FakeSTT,
    protocols.STTProvider,
    stt_factory._CATALOG,
    stt_factory.register_stt_provider,
    stt_factory.available_stt_providers,
    stt_factory.create_stt,
    builtin_name="deepgram",
    entry_point_group="easycat.stt_providers",
    session_attribute="stt",
)
TTS = Stage(
    "tts",
    FakeTTS,
    protocols.TTSProvider,
    tts_factory._CATALOG,
    tts_factory.register_tts_provider,
    tts_factory.available_tts_providers,
    tts_factory.create_tts,
    builtin_name="cartesia",
    entry_point_group="easycat.tts_providers",
    session_attribute="tts",
)
VAD = Stage(
    "vad",
    FakeVAD,
    protocols.VADProvider,
    vad_factory._CATALOG,
    vad_factory.register_vad_provider,
    vad_factory.available_vad_providers,
    vad_factory.create_vad,
    builtin_name="silero",
    entry_point_group="easycat.vad_providers",
    session_attribute="vad",
)
NOISE_REDUCTION = Stage(
    "noise_reduction",
    FakeNoiseReducer,
    protocols.NoiseReducer,
    noise_reduction._CATALOG,
    noise_reduction.register_noise_reducer_provider,
    noise_reduction.available_noise_reducer_providers,
    noise_reduction.create_noise_reducer,
    builtin_name="rnnoise",
    entry_point_group="easycat.noise_reducer_providers",
    session_attribute="noise_reducer",
)
ECHO_CANCELLATION = Stage(
    "echo_cancellation",
    FakeEchoCanceller,
    protocols.EchoCanceller,
    echo_cancellation._CATALOG,
    echo_cancellation.register_echo_canceller_provider,
    echo_cancellation.available_echo_canceller_providers,
    echo_cancellation.create_echo_canceller,
    builtin_name="livekit",
    entry_point_group="easycat.echo_canceller_providers",
    session_attribute="echo_canceller",
)
STAGES = [STT, TTS, VAD, NOISE_REDUCTION, ECHO_CANCELLATION]


@pytest.fixture(params=STAGES, ids=lambda stage: stage.app_field)
def stage(request: pytest.FixtureRequest) -> Stage:
    return request.param


@pytest.fixture(autouse=True)
def restore_catalogs(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep what a test registers out of the other tests."""
    for each in STAGES:
        monkeypatch.setattr(each.catalog, "specs", dict(each.catalog.specs))
        monkeypatch.setattr(each.catalog, "_discovered", True)


def test_a_registered_name_works_wherever_a_provider_goes(stage: Stage) -> None:
    stage.register("fake", stage.provider, FakeConfig)

    assert "fake" in stage.available()
    for spec in ("fake/fake-v2", FakeConfig(model="fake-v2")):
        session = make_session(**{stage.app_field: spec})
        for provider in (stage.create(spec), getattr(session, stage.session_attribute)):
            assert isinstance(provider, stage.provider)
            assert provider.config == FakeConfig(model="fake-v2")


def test_an_instance_is_used_as_it_is(stage: Stage) -> None:
    provider = stage.provider(FakeConfig())

    assert stage.create(provider) is provider
    session = make_session(**{stage.app_field: provider})
    assert getattr(session, stage.session_attribute) is provider


def test_a_package_can_register_a_provider_through_an_entry_point(
    stage: Stage, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry_point = SimpleNamespace(
        name="fake", load=lambda: lambda: stage.register("fake", stage.provider, FakeConfig)
    )
    monkeypatch.setattr(
        "importlib.metadata.entry_points",
        lambda *, group: [entry_point] if group == stage.entry_point_group else [],
    )
    monkeypatch.setattr(stage.catalog, "_discovered", False)

    assert "fake" in stage.available()


def test_a_builtin_name_cannot_be_taken(stage: Stage) -> None:
    with pytest.raises(ValueError, match="reserved|already registered"):
        stage.register(stage.builtin_name, stage.provider, FakeConfig)


def test_an_object_without_all_the_methods_is_not_a_provider(stage: Stage) -> None:
    methods = stage.catalog.instance_methods
    assert set(methods) <= set(vars(stage.protocol))

    for missing in methods:
        others = {name: lambda self: None for name in methods if name != missing}
        with pytest.raises(ValueError):
            stage.create(type("Incomplete", (), others)())


def test_a_class_is_not_a_provider(stage: Stage) -> None:
    with pytest.raises(ValueError, match="is a class, so create an instance of it first"):
        stage.create(stage.provider)


# ── What doctor and init read ────────────────────────────────────────


def test_a_registration_names_its_key_and_its_extra() -> None:
    STT.register("fake", FakeSTT, FakeConfig, env_var="FAKE_API_KEY")
    VAD.register("fake-vad", FakeVAD, FakeConfig, extra="fake-audio", probe_module="fake_audio")

    assert credential_env_vars()["fake"] == "FAKE_API_KEY"
    assert "fake-vad" not in credential_env_vars()
    assert provider_extras()["fake-vad"] == "fake-audio"
    assert provider_probe_modules()["fake-audio"] == "fake_audio"


def test_two_providers_with_one_key_need_one_check() -> None:
    checks = credential_env_vars()

    assert checks["openai"] == "OPENAI_API_KEY"
    assert "openai-realtime" not in checks


def test_a_vad_does_not_hide_an_stt_with_the_same_name() -> None:
    VAD.register("deepgram", FakeVAD, FakeConfig, env_var="FAKE_VAD_API_KEY")

    assert provider_env_vars()["deepgram"] == "DEEPGRAM_API_KEY"


def test_a_new_project_names_the_key_of_a_registered_provider() -> None:
    TTS.register("fake", FakeTTS, FakeConfig, env_var="FAKE_API_KEY")

    files = render("openai-agents", tts="fake/fake-1")
    assert "\nFAKE_API_KEY=\n" in files[".env.example"]
