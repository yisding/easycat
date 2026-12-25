"""``ProviderCatalog``: names, configs and keys for the providers of one stage."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from threading import Event as ThreadEvent
from threading import Thread
from types import SimpleNamespace

import pytest

from easycat._internal.provider_catalog import ProviderCatalog, ProviderSpec, inject_event_bus
from easycat.errors import EasyCatError, EasyConfigError


class _CatalogProvider:
    def __init__(self, config: _CatalogConfig) -> None:
        self.config = config


class _OtherCatalogProvider:
    def __init__(self, config: _CatalogConfig) -> None:
        self.config = config


@dataclass
class _CatalogConfig:
    api_key: str = ""
    option: str = ""
    event_bus: object | None = None


def _catalog(specs: dict[str, ProviderSpec] | None = None, **kwargs) -> ProviderCatalog:
    return ProviderCatalog("Test", instance_methods=("run",), specs=specs, **kwargs)


def _known_catalog() -> ProviderCatalog:
    return _catalog(
        {
            "known": ProviderSpec(
                _CatalogProvider,
                _CatalogConfig,
                env_var="KNOWN_API_KEY",
                extra="known",
                api_domains=("known.example",),
            )
        }
    )


def test_normalizes_and_validates_names():
    catalog = _known_catalog()

    assert catalog.validate_name(" KNOWN ") == "known"
    with pytest.raises(EasyCatError, match="Did you mean 'known'") as exc_info:
        catalog.validate_name("knwn")
    assert exc_info.value.code == "EASYCAT_E104"


def test_creates_named_provider():
    catalog = _known_catalog()

    provider = catalog.create("known", {"api_key": "given", "option": "value"})

    assert provider.config == _CatalogConfig(api_key="given", option="value")


def test_rejects_missing_key_and_invalid_options(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = _known_catalog()
    monkeypatch.delenv("KNOWN_API_KEY", raising=False)

    for options in ({}, {"api_key": " \t "}):
        with pytest.raises(EasyCatError, match="Missing API key: KNOWN_API_KEY") as missing:
            catalog.create("known", options)
        assert missing.value.code == "EASYCAT_E203"

    with pytest.raises(EasyConfigError, match="Invalid options for 'known' Test provider"):
        catalog.create("known", {"api_key": "given", "unknown": True})


def test_options_win_over_the_config_and_leave_it_unchanged():
    catalog = _known_catalog()
    config = _CatalogConfig(api_key="key", option="old")

    provider = catalog.create(config, {"option": "new"})

    assert provider.config == _CatalogConfig(api_key="key", option="new")
    assert config.option == "old"
    with pytest.raises(EasyConfigError, match="Invalid options for 'known' Test provider"):
        catalog.create(config, {"unknown": True})


def test_key_order_is_given_then_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = _known_catalog()
    monkeypatch.setenv("KNOWN_API_KEY", "ambient")
    environ = {"KNOWN_API_KEY": "passed"}

    given = _CatalogConfig(api_key="given")
    blank = _CatalogConfig(api_key=" ")

    assert catalog.with_credential(given, environ=environ) is given
    assert catalog.with_credential(blank, environ=environ).api_key == "passed"
    assert catalog.with_credential(blank).api_key == "ambient"
    assert blank.api_key == " "
    assert catalog.parse_string("known", environ=environ).api_key == "passed"
    assert catalog.parse_string("known").api_key == "ambient"


def test_copies_a_config_that_is_not_a_dataclass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _PlainConfig:
        api_key = ""
        voice = "alloy"

    catalog = _catalog()
    catalog.register("plain", _CatalogProvider, _PlainConfig, env_var="PLAIN_API_KEY")
    monkeypatch.setenv("PLAIN_API_KEY", "ambient")
    shared = _PlainConfig()

    built = catalog.create(shared, {"voice": "coral"})

    assert (built.config.api_key, built.config.voice) == ("ambient", "coral")
    assert (shared.api_key, shared.voice) == ("", "alloy")
    with pytest.raises(EasyConfigError, match="_PlainConfig has no field 'voise'"):
        catalog.create(shared, {"voise": "coral"})


def test_returns_a_built_provider_and_refuses_options_for_it():
    class _Built:
        def run(self) -> None:
            pass

    catalog = _known_catalog()
    built = _Built()

    assert catalog.create(built) is built
    with pytest.raises(EasyConfigError, match="_Built is already built.*got option"):
        catalog.create(built, {"option": "value"})


def test_rejects_an_unregistered_config():
    with pytest.raises(ValueError, match="Unsupported Test configuration type: 'int'"):
        _known_catalog().create(3)


def test_parse_rejects_a_blank_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = _known_catalog()

    with pytest.raises(EasyCatError) as passed_error:
        catalog.parse_string("known/model", environ={"KNOWN_API_KEY": "   "})
    assert passed_error.value.code == "EASYCAT_E203"

    monkeypatch.setenv("KNOWN_API_KEY", "\t ")
    with pytest.raises(EasyCatError) as env_error:
        catalog.parse_string("known/model")
    assert env_error.value.code == "EASYCAT_E203"


def test_inject_event_bus_fills_or_preserves_the_field():
    injected = object()
    existing = object()

    created = inject_event_bus(_CatalogConfig(api_key="key"), injected)
    preserved = inject_event_bus(_CatalogConfig(api_key="key", event_bus=existing), object())

    assert created.event_bus is injected
    assert preserved.event_bus is existing


def test_discovery_is_atomic_across_threads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    callback_started = ThreadEvent()
    release_callback = ThreadEvent()
    second_started = ThreadEvent()
    second_finished = ThreadEvent()
    results: list[tuple[str, ...]] = []
    errors: list[BaseException] = []

    catalog = _catalog(entry_point_group="easycat.test_providers")

    class _EntryPoint:
        name = "slow"

        def load(self):
            def register() -> None:
                callback_started.set()
                if not release_callback.wait(timeout=2):
                    raise RuntimeError("test entry-point callback was not released")
                catalog.register(
                    "plugin",
                    _CatalogProvider,
                    _CatalogConfig,
                    api_domains=("api.plugin.test",),
                )

            return register

    monkeypatch.setattr(
        "importlib.metadata.entry_points",
        lambda *, group: [_EntryPoint()] if group == catalog.entry_point_group else [],
    )

    def discover(
        *,
        started: ThreadEvent | None = None,
        finished: ThreadEvent | None = None,
    ) -> None:
        if started is not None:
            started.set()
        try:
            catalog.discover()
            results.append(
                tuple(domain for spec in catalog.specs.values() for domain in spec.api_domains)
            )
        except BaseException as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
            errors.append(exc)
        finally:
            if finished is not None:
                finished.set()

    first = Thread(target=discover)
    second = Thread(
        target=discover,
        kwargs={"started": second_started, "finished": second_finished},
    )
    first.start()
    assert callback_started.wait(timeout=1)
    second.start()
    assert second_started.wait(timeout=1)
    assert not second_finished.wait(timeout=0.1)

    release_callback.set()
    first.join(timeout=2)
    second.join(timeout=2)

    assert not first.is_alive()
    assert not second.is_alive()
    assert errors == []
    assert results == [("api.plugin.test",), ("api.plugin.test",)]
    assert catalog.specs["plugin"].api_domains == ("api.plugin.test",)


def test_direct_registration_waits_for_discovery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    callback_started = ThreadEvent()
    release_callback = ThreadEvent()
    registration_started = ThreadEvent()
    registration_finished = ThreadEvent()
    catalog = _catalog(entry_point_group="easycat.test_providers")

    class _EntryPoint:
        name = "slow"

        def load(self):
            def register() -> None:
                callback_started.set()
                assert release_callback.wait(timeout=2)
                catalog.register("discovered", _CatalogProvider, _CatalogConfig)

            return register

    monkeypatch.setattr("importlib.metadata.entry_points", lambda **_kwargs: [_EntryPoint()])

    discovery = Thread(target=catalog.discover)

    def register_directly() -> None:
        registration_started.set()
        catalog.register("direct", _CatalogProvider, _CatalogConfig)
        registration_finished.set()

    registration = Thread(target=register_directly)
    discovery.start()
    assert callback_started.wait(timeout=1)
    registration.start()
    assert registration_started.wait(timeout=1)
    assert not registration_finished.wait(timeout=0.1)

    release_callback.set()
    discovery.join(timeout=2)
    registration.join(timeout=2)

    assert not discovery.is_alive()
    assert not registration.is_alive()
    assert set(catalog.specs) == {"direct", "discovered"}


def test_discovery_is_reentrant_on_owner_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = _catalog(entry_point_group="easycat.test_providers")
    callback_calls = 0

    class _EntryPoint:
        name = "recursive"

        def load(self):
            def register() -> None:
                nonlocal callback_calls
                callback_calls += 1
                catalog.discover()
                catalog.register("plugin", _CatalogProvider, _CatalogConfig)

            return register

    monkeypatch.setattr("importlib.metadata.entry_points", lambda **_kwargs: [_EntryPoint()])

    catalog.discover()
    catalog.discover()

    assert callback_calls == 1
    assert catalog.specs["plugin"] == ProviderSpec(_CatalogProvider, _CatalogConfig)
    assert catalog._discovered is True


def test_retries_entry_point_enumeration_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    catalog = _catalog(entry_point_group="easycat.test_providers")
    attempts = 0

    class _EntryPoint:
        name = "retry"

        def load(self):
            return lambda: catalog.register("plugin", _CatalogProvider, _CatalogConfig)

    def entry_points(**_kwargs):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("metadata unavailable")
        return [_EntryPoint()]

    monkeypatch.setattr("importlib.metadata.entry_points", entry_points)

    catalog.discover()
    assert catalog._discovered is False
    assert catalog.specs == {}

    catalog.discover()
    assert attempts == 2
    assert catalog._discovered is True
    assert catalog.specs["plugin"] == ProviderSpec(_CatalogProvider, _CatalogConfig)


@pytest.mark.parametrize("api_key", ["", " \t "])
def test_rejects_unusable_key_from_concrete_config(
    api_key: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    catalog = _known_catalog()
    monkeypatch.delenv("KNOWN_API_KEY", raising=False)

    with pytest.raises(EasyCatError, match="Missing API key: KNOWN_API_KEY"):
        catalog.create(_CatalogConfig(api_key=api_key))


def test_rejects_config_class_mapped_to_different_provider():
    catalog = _known_catalog()

    with pytest.raises(ValueError, match="config class '_CatalogConfig' is already registered"):
        catalog.register("other", _OtherCatalogProvider, _CatalogConfig)

    assert "other" not in catalog.specs
    assert catalog.name_for_config(_CatalogConfig()) == "known"


def test_rejects_ambiguous_initial_specs():
    specs = {
        "first": ProviderSpec(
            _CatalogProvider,
            _CatalogConfig,
        ),
        "second": ProviderSpec(
            _OtherCatalogProvider,
            _CatalogConfig,
        ),
    }

    with pytest.raises(ValueError, match="config class '_CatalogConfig' is already registered"):
        _catalog(specs)


def test_rejects_initial_alias_with_different_metadata():
    specs = {
        "plain": ProviderSpec(
            _CatalogProvider,
            _CatalogConfig,
        ),
        "native": ProviderSpec(
            _CatalogProvider,
            _CatalogConfig,
            capabilities=frozenset({"native_endpointing"}),
        ),
    }

    with pytest.raises(ValueError, match="'native', must use the same provider class"):
        _catalog(specs)


def test_allows_alias_for_same_provider_and_config():
    catalog = _known_catalog()

    catalog.register(
        "known-alias",
        _CatalogProvider,
        _CatalogConfig,
        env_var="KNOWN_API_KEY",
        extra="known",
        api_domains=("known.example",),
    )

    assert catalog.specs["known-alias"] == catalog.specs["known"]
    assert catalog.name_for_config(_CatalogConfig()) == "known"


def test_rejects_dynamic_alias_with_different_metadata():
    catalog = _known_catalog()

    with pytest.raises(ValueError, match="'known-native', must use the same provider class"):
        catalog.register(
            "known-native",
            _CatalogProvider,
            _CatalogConfig,
            env_var="KNOWN_API_KEY",
            extra="known",
            api_domains=("known.example",),
            capabilities=frozenset({"native_endpointing"}),
        )

    assert "known-native" not in catalog.specs


def test_a_subclass_of_a_config_belongs_to_the_same_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _WiderConfig(_CatalogConfig):
        pass

    monkeypatch.setenv("KNOWN_API_KEY", "ambient")

    config = _known_catalog().with_credential(_WiderConfig())

    assert type(config) is _WiderConfig
    assert config.api_key == "ambient"


def test_a_provider_without_a_variable_needs_no_key() -> None:
    catalog = _catalog({"local": ProviderSpec(_CatalogProvider, _CatalogConfig)})

    assert catalog.create("local").config == _CatalogConfig()


def test_registering_twice_is_fine_until_something_differs() -> None:
    catalog = _catalog()
    for _ in range(2):
        catalog.register("plugin", _CatalogProvider, _CatalogConfig, env_var="PLUGIN_API_KEY")
    assert catalog.available_names() == ["plugin"]

    with pytest.raises(ValueError, match="already registered"):
        catalog.register("plugin", _CatalogProvider, _CatalogConfig, env_var="OTHER_KEY")


def test_a_name_and_a_variable_cannot_be_empty() -> None:
    with pytest.raises(ValueError, match="non-empty"):
        _catalog().register("  ", _CatalogProvider, _CatalogConfig)
    with pytest.raises(ValueError, match="env_var"):
        _catalog().register("plugin", _CatalogProvider, _CatalogConfig, env_var="")


def test_capabilities_can_depend_on_the_model() -> None:
    def native_only(config: object, model: str | None) -> frozenset[str]:
        chosen = config.option if isinstance(config, _CatalogConfig) else model
        return frozenset({"native_endpointing"} if chosen == "native" else ())

    catalog = _catalog()
    catalog.register(
        "plugin",
        _CatalogProvider,
        _CatalogConfig,
        capabilities={"word_timestamps"},
        capability_resolver=native_only,
    )
    both = {"word_timestamps", "native_endpointing"}

    assert catalog.capabilities_for_config(_CatalogConfig(option="native")) == both
    assert catalog.capabilities_for("plugin", model="native") == both
    assert catalog.capabilities_for_config(_CatalogConfig()) == {"word_timestamps"}


def test_a_broken_package_does_not_stop_the_others(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def explode() -> None:
        raise RuntimeError("plugin import exploded")

    catalog = _catalog(entry_point_group="easycat.test_providers")
    works = SimpleNamespace(
        name="works",
        load=lambda: lambda: catalog.register("works", _CatalogProvider, _CatalogConfig),
    )
    monkeypatch.setattr(
        "importlib.metadata.entry_points",
        lambda **_kwargs: [SimpleNamespace(name="broken", load=explode), works],
    )

    with caplog.at_level(logging.WARNING, logger="easycat"):
        assert catalog.available_names() == ["works"]

    assert "entry point 'broken'" in caplog.text
