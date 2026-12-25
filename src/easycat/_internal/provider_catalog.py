"""The table of providers behind each audio stage.

Each stage (STT, TTS, VAD, noise reduction, echo cancellation) owns one
:class:`ProviderCatalog`, and each provider is one :class:`ProviderSpec` in it.
Building a provider, ``easycat doctor``, ``easycat init``, and redaction all
read that spec, so a fact about a provider is written once.
"""

from __future__ import annotations

import copy
import importlib.metadata
import logging
import os
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, fields, is_dataclass, replace
from difflib import get_close_matches
from typing import Any

from easycat._internal.credentials import has_usable_credential
from easycat._internal.provider_domains import register_sensitive_api_domains
from easycat._internal.provider_instances import is_provider_instance
from easycat.errors import EASYCAT_E104, EASYCAT_E203, EasyCatError, EasyConfigError

logger = logging.getLogger("easycat")

ProviderCapabilityResolver = Callable[[Any, str | None], frozenset[str]]


def inject_event_bus(config: Any, event_bus: Any) -> Any:
    """Return *config* with ``event_bus`` set when it declares an empty one.

    "Needs an event bus" is read off the config dataclass itself, so a new
    provider only has to declare the field. An ``event_bus`` already set on the
    config wins.
    """
    if event_bus is None or not is_dataclass(config) or isinstance(config, type):
        return config
    dataclass_config: Any = config
    if any(f.name == "event_bus" for f in fields(config)) and dataclass_config.event_bus is None:
        return replace(config, event_bus=event_bus)
    return config


def _with_fields(config: Any, values: Mapping[str, Any]) -> Any:
    """Return a copy of *config* with *values* set, leaving the original alone."""
    if not values:
        return config
    if is_dataclass(config) and not isinstance(config, type):
        return replace(config, **values)
    clone = copy.copy(config)
    for name, value in values.items():
        if not hasattr(clone, name):
            raise TypeError(f"{type(config).__name__} has no field {name!r}")
        setattr(clone, name, value)
    return clone


def _resolve_api_key(env_var: str, given: object, environ: Mapping[str, str] | None) -> str:
    """Return the key the caller gave, else the one in ``environ``.

    ``environ`` is the process environment unless the caller passes another.
    Raises ``EASYCAT_E203`` when both are missing or blank.
    """
    for key in (given, (os.environ if environ is None else environ).get(env_var)):
        if has_usable_credential(key):
            return key
    raise EASYCAT_E203(var=env_var)


@dataclass(frozen=True)
class ProviderSpec:
    """Everything EasyCat knows about one provider."""

    #: Called with one ``config_cls`` instance to build the provider.
    provider_cls: Callable[..., Any]
    config_cls: type
    #: Environment variable holding the API key. ``None`` means no key is needed.
    env_var: str | None = None
    #: Install extra that ``easycat init`` adds to a generated project.
    extra: str | None = None
    #: Domains whose URLs are redacted from logs and bundles.
    api_domains: tuple[str, ...] = ()
    #: Module to look for when checking that the provider's SDK is installed.
    probe_module: str | None = None
    #: URL that ``easycat doctor`` requests to check the network.
    probe_url: str | None = None
    capabilities: frozenset[str] = frozenset()
    #: Adds capabilities that depend on the config or the selected model.
    capability_resolver: ProviderCapabilityResolver | None = None


class ProviderCatalog:
    """The named providers of one audio stage.

    ``instance_methods`` are the methods that tell a built provider from a
    config. VAD, noise reduction, and echo cancellation have built-in backends
    that share one config class, so they are not in the table: such a stage
    passes their names and ``builtin_config``, which turns a name into that
    config.
    """

    def __init__(
        self,
        kind: str,
        *,
        instance_methods: Sequence[str],
        entry_point_group: str | None = None,
        specs: Mapping[str, ProviderSpec] | None = None,
        builtin_names: Iterable[str] = (),
        builtin_config: Callable[[str], Any] | None = None,
    ) -> None:
        self.kind = kind
        self.instance_methods = tuple(instance_methods)
        self.entry_point_group = entry_point_group
        self.builtin_names = frozenset(builtin_names)
        self.specs: dict[str, ProviderSpec] = {}
        self._builtin_config = builtin_config
        self._discovered = False
        self._discovery_owner: int | None = None
        self._lock = threading.RLock()
        for name, spec in (specs or {}).items():
            self._add(name, spec)

    # ── Registration ─────────────────────────────────────────────

    def register(
        self,
        name: str,
        provider_cls: type,
        config_cls: type,
        *,
        env_var: str | None = None,
        extra: str | None = None,
        api_domains: Iterable[str] = (),
        probe_module: str | None = None,
        probe_url: str | None = None,
        capabilities: Iterable[str] = (),
        capability_resolver: ProviderCapabilityResolver | None = None,
    ) -> None:
        """Register a provider under *name*.

        ``provider_cls`` is called with one ``config_cls`` instance. The keyword
        arguments are optional metadata; see :class:`ProviderSpec` for what each
        one feeds. ``capability_resolver`` receives the config (when there is
        one) and the selected model, and its result is added to
        ``capabilities``. Registering the same provider twice does nothing.
        """
        self._add(
            name,
            ProviderSpec(
                provider_cls=provider_cls,
                config_cls=config_cls,
                env_var=env_var,
                extra=extra,
                api_domains=tuple(api_domains),
                probe_module=probe_module,
                probe_url=probe_url,
                capabilities=frozenset(capabilities),
                capability_resolver=capability_resolver,
            ),
        )

    def _add(self, name: str, spec: ProviderSpec) -> None:
        normalized = name.strip().lower() if isinstance(name, str) else ""
        if not normalized:
            raise ValueError(f"{self.kind} provider name must be a non-empty string.")
        if normalized in self.builtin_names:
            raise ValueError(
                f"{self.kind} provider name {normalized!r} is reserved by a built-in backend."
            )
        if spec.env_var is not None and not spec.env_var.strip():
            raise ValueError(
                f"{self.kind} provider {normalized!r} env_var must be non-empty or None."
            )
        with self._lock:
            existing = self.specs.get(normalized)
            if existing == spec:
                return
            if existing is not None:
                raise ValueError(
                    f"{self.kind} provider {normalized!r} is already registered "
                    "with different classes or metadata."
                )
            # Two names may share a config class only as plain aliases: once a
            # config is built, nothing records which name it came from.
            for other_name, other in self.specs.items():
                if other.config_cls is spec.config_cls and other != spec:
                    raise ValueError(
                        f"{self.kind} config class {spec.config_cls.__name__!r} is already "
                        f"registered for provider {other_name!r}. A second name for it, "
                        f"{normalized!r}, must use the same provider class and metadata."
                    )
            self.specs[normalized] = spec
            register_sensitive_api_domains(spec.api_domains)

    def discover(self) -> None:
        """Load entry-point registration callbacks once, logging failures."""
        if self._discovered or not self.entry_point_group:
            return
        with self._lock:
            if self._discovered:
                return
            owner = threading.get_ident()
            if self._discovery_owner == owner:
                return
            self._discovery_owner = owner
            try:
                entry_points = importlib.metadata.entry_points(group=self.entry_point_group)
                for entry_point in entry_points:
                    try:
                        register = entry_point.load()
                        register()
                    except Exception:
                        logger.warning(
                            "Failed to load %s provider entry point %r from group %r",
                            self.kind,
                            entry_point.name,
                            self.entry_point_group,
                            exc_info=True,
                        )
            except Exception:
                # Metadata enumeration can fail independently of any one
                # callback. Do not publish a partial catalog as discovered;
                # a later call must be able to retry the whole enumeration.
                logger.warning(
                    "Failed to enumerate %s provider entry points from group %r",
                    self.kind,
                    self.entry_point_group,
                    exc_info=True,
                )
                return
            else:
                # Completion is published only after every registration
                # callback finishes, so the lock-free fast path cannot observe
                # a partially populated catalog.
                self._discovered = True
            finally:
                self._discovery_owner = None

    # ── Lookup ───────────────────────────────────────────────────

    def available_names(self) -> list[str]:
        """Return every valid provider name for this stage, sorted."""
        self.discover()
        return sorted(self.builtin_names | self.specs.keys())

    def validate_name(self, provider: object) -> str:
        """Return a normalized registered name or raise ``EASYCAT_E104``."""
        self.discover()
        name = provider.strip().lower() if isinstance(provider, str) else ""
        if name not in self.specs:
            available = self.available_names()
            suggestion = get_close_matches(name, available, n=1, cutoff=0.5)
            hint = f" Did you mean {suggestion[0]!r}?" if suggestion else ""
            raise EASYCAT_E104(
                provider=provider,
                available=", ".join(available),
                hint=hint,
            )
        return name

    def name_for_config(self, config: object) -> str | None:
        """Return the provider name behind a config object, or ``None``.

        A subclass of a registered config class belongs to the same provider.
        """
        self.discover()
        return next(
            (
                name
                for config_type in type(config).__mro__
                for name, spec in self.specs.items()
                if spec.config_cls is config_type
            ),
            None,
        )

    def spec_for(self, provider: object) -> ProviderSpec | None:
        """Return the spec behind a ``"provider"`` or ``"provider/model"`` name or a config."""
        self.discover()
        if isinstance(provider, str):
            return self.specs.get(provider.partition("/")[0].strip().lower())
        name = self.name_for_config(provider)
        return None if name is None else self.specs[name]

    def is_config_instance(self, value: object) -> bool:
        """True when ``value`` is an instance of a registered config class."""
        return self.name_for_config(value) is not None

    def can_create(self, value: object) -> bool:
        """True for a provider that is already built, and for the config of a known one."""
        return is_provider_instance(value, self.instance_methods) or self.is_config_instance(value)

    def capabilities_for(
        self,
        provider: str,
        *,
        config: Any = None,
        model: str | None = None,
    ) -> frozenset[str]:
        """Resolve static and config/model-dependent capabilities."""
        self.discover()
        spec = self.specs.get(provider)
        if spec is None:
            return frozenset()
        if spec.capability_resolver is None:
            return spec.capabilities
        return spec.capabilities | spec.capability_resolver(config, model)

    def capabilities_for_config(self, config: Any) -> frozenset[str]:
        """Resolve capabilities for a registered concrete config instance."""
        provider = self.name_for_config(config)
        if provider is None:
            return frozenset()
        return self.capabilities_for(provider, config=config, model=getattr(config, "model", None))

    # ── Building ─────────────────────────────────────────────────

    def create(self, spec: object, options: Mapping[str, Any] | None = None) -> Any:
        """Build a provider from a name string or a config.

        ``options`` are config fields and win over the ones in ``spec``. A
        provider that is already built is returned unchanged and takes no
        options.
        """
        options = options or {}
        if is_provider_instance(spec, self.instance_methods):
            if options:
                raise EasyConfigError(
                    f"{type(spec).__name__} is already built, so it takes no options "
                    f"(got {', '.join(sorted(options))}). Set them where you build it."
                )
            return spec
        if isinstance(spec, str):
            config = self.parse_string(spec, options)
        elif options and self.is_config_instance(spec):
            with self._readable_errors("Invalid options for", self.name_for_config(spec)):
                config = _with_fields(spec, options)
        else:
            config = spec
        name = self.name_for_config(config)
        if name is None:
            if isinstance(config, type):
                problem = f"{config.__name__} is a class, so create an instance of it first."
            else:
                problem = f"Unsupported {self.kind} configuration type: {type(config).__name__!r}."
            raise ValueError(
                f"{problem} Pass the name of the {self.kind} provider, its config, or the "
                "provider itself."
            )
        config = self.with_credential(config)
        with self._readable_errors("Could not construct", name):
            return self.specs[name].provider_cls(config)

    def parse_string(
        self,
        spec: str,
        options: Mapping[str, Any] | None = None,
        *,
        environ: Mapping[str, str] | None = None,
    ) -> Any:
        """Turn ``"provider"`` or ``"provider/model"`` into a config with its API key."""
        provider, _, model = (part.strip() for part in spec.partition("/"))
        if self._builtin_config is not None and provider.lower() in self.builtin_names:
            if model:
                raise ValueError(
                    f"Built-in {self.kind} backend {provider.lower()!r} does not accept a model."
                )
            return _with_fields(self._builtin_config(provider.lower()), options or {})

        name = self.validate_name(provider)
        provider_spec = self.specs[name]
        values = {"model": model, **(options or {})} if model else dict(options or {})
        if provider_spec.env_var is not None:
            values["api_key"] = _resolve_api_key(
                provider_spec.env_var, values.get("api_key"), environ
            )
        with self._readable_errors("Invalid options for", name):
            return provider_spec.config_cls(**values)

    def with_credential(self, config: Any, *, environ: Mapping[str, str] | None = None) -> Any:
        """Return ``config`` with a usable API key, or raise ``EASYCAT_E203``.

        A key found elsewhere goes on a copy, because the caller may share one
        config between sessions.
        """
        name = self.name_for_config(config)
        env_var = self.specs[name].env_var if name is not None else None
        if env_var is None:
            return config
        given = getattr(config, "api_key", None)
        api_key = _resolve_api_key(env_var, given, environ)
        if api_key == given:
            return config
        with self._readable_errors("Invalid options for", name):
            return _with_fields(config, {"api_key": api_key})

    @contextmanager
    def _readable_errors(self, problem: str, name: str | None) -> Iterator[None]:
        """Turn a constructor's ``TypeError`` or ``ValueError`` into ``EasyConfigError``."""
        try:
            yield
        except EasyCatError:
            raise
        except (TypeError, ValueError) as exc:
            raise EasyConfigError(f"{problem} {name!r} {self.kind} provider: {exc}") from exc
