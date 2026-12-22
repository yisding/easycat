"""Resolving the provider shorthands ``EasyConfig`` accepts to concrete configs."""

from __future__ import annotations

import copy
import os
from dataclasses import is_dataclass, replace
from typing import Any, Literal, cast

from easycat._credentials import has_usable_credential
from easycat._numeric import require_probability
from easycat.errors import EasyCatError, EasyConfigError
from easycat.smart_turn import SmartTurnConfig
from easycat.stt.factory import STTProviderConfig
from easycat.transports.local import LocalTransportConfig
from easycat.tts.factory import TTSProviderConfig


def _stt_uses_native_endpointing(stt: Any) -> bool:
    """Whether ``stt`` does its own turn endpointing (provider-side VAD).

    Shared by the smart-turn default here and
    ``_should_auto_turn_from_stt_final`` in the factory so both stay
    consistent: such providers derive turn boundaries from their own
    endpointing, so EasyCat should drive turns from STT finals and run
    neither smart-turn nor the Silero VAD it pulls in (which would otherwise
    double-endpoint and produce duplicate FINAL transcripts).

    The answer comes from the open STT provider catalog, so third-party
    providers can declare the same ``native_endpointing`` capability as the
    built-ins instead of falling through a closed config-type check.
    """
    from easycat.stt.factory import _CATALOG

    return "native_endpointing" in _CATALOG.capabilities_for_config(stt)


def _normalize_smart_turn_config(
    smart_turn: SmartTurnConfig | bool | None,
    *,
    sensitivity: float | None,
    transport: Any = None,
    stt_native_endpointing: bool = False,
) -> SmartTurnConfig:
    """Resolve EasyConfig's beginner-facing smart-turn shortcuts.

    When ``smart_turn`` is left unset (``None``) and no sensitivity is
    given, smart-turn defaults *on* for the local-microphone transport
    only: a local dev setup is the surface that most benefits from
    confident endpointing, and the bundled ONNX model is warmed up at
    startup so the first turn doesn't cold-stall.  Server and telephony
    presets keep smart-turn off by default — they pick their own
    endpointing strategy and shouldn't pay the warmup cost implicitly.

    A provider-side-endpointing STT (Deepgram Flux, Cartesia ink-2, or
    ElevenLabs realtime with the built-in VAD commit strategy) is the
    exception on the mic preset: it does its own endpointing, so smart-turn
    (and the Silero VAD it would pull in) stays off by default and the
    provider's native end-of-turn signal drives turns.  An explicit
    ``smart_turn=True`` / ``SmartTurnConfig`` still wins.
    """
    if isinstance(smart_turn, bool):
        if not smart_turn and sensitivity is not None:
            raise EasyConfigError("smart_turn_sensitivity requires smart_turn=True.")
        config = SmartTurnConfig(enabled=smart_turn)
    elif smart_turn is None:
        enabled = sensitivity is not None or (
            isinstance(transport, LocalTransportConfig) and not stt_native_endpointing
        )
        config = SmartTurnConfig(enabled=enabled)
    elif isinstance(smart_turn, SmartTurnConfig):
        if not smart_turn.enabled and sensitivity is not None:
            raise EasyConfigError("smart_turn_sensitivity requires smart_turn=True.")
        config = smart_turn
    else:
        raise EasyConfigError("smart_turn must be a bool or SmartTurnConfig.")

    if sensitivity is None:
        return config

    try:
        value = require_probability("smart_turn_sensitivity", sensitivity)
    except ValueError as exc:
        raise EasyConfigError(str(exc)) from exc
    # Higher sensitivity means "treat lower completion probabilities as enough
    # to end the turn", so it maps inversely onto the provider threshold.
    return replace(config, enabled=True, threshold=1.0 - value)


def _catalog_for(kind: Literal["STT", "TTS"]) -> Any:
    """Lazy-import the STT or TTS :class:`ProviderCatalog` (one place)."""
    if kind == "STT":
        from easycat.stt.factory import _CATALOG as catalog
    else:
        from easycat.tts.factory import _CATALOG as catalog
    return catalog


def _catalog_provider_name(
    cfg: Any, kind: Literal["STT", "TTS"], *, strict: bool = False
) -> str | None:
    """The registered provider name for ``cfg``, or ``None`` when unknown.

    One implementation of the "resolve the registered provider name from a
    config instance" walk this module used to carry three near-identical copies
    of. A named wrapper (:class:`STTProviderConfig` / :class:`TTSProviderConfig`)
    is validated by name; any other config is matched by its type against the
    catalog's config classes.

    ``strict=True`` lets ``catalog.validate_name`` raise for an unknown NAMED
    provider — the historical behaviour of :func:`_provider_requires_api_key`,
    which callers depend on for the error it produces, and which reached the
    name path only for a wrapper. The lenient default reproduces the other
    historical caller (``_validate``'s gh-1041 ambient-credential lookup): it
    tries the name path for ANY config carrying a ``provider`` string and falls
    through to the config-type walk when that yields nothing, so a registered
    third-party config subclass still resolves a name.
    """
    catalog = _catalog_for(kind)
    catalog.discover()
    provider = getattr(cfg, "provider", None)
    named = isinstance(cfg, STTProviderConfig | TTSProviderConfig)
    if named or (not strict and isinstance(provider, str)):
        try:
            return cast("str", catalog.validate_name(provider))
        except Exception:
            if strict:
                raise
            # Fall through to the config-type walk, as the pre-DX1-2 code did.
    cfg_type = type(cfg)
    for provider_name, (_provider_cls, config_cls) in catalog.providers.items():
        if config_cls is cfg_type:
            return cast("str", provider_name)
    return None


def _provider_display_name(cfg: Any, kind: Literal["STT", "TTS"]) -> str:
    """Human-facing label for a provider config in error messages.

    Prefers the registered provider name from the STT/TTS
    :class:`~easycat._provider_catalog.ProviderCatalog` (e.g.
    ``"deepgram STT"``) so the missing-API-key error reads consistently
    for every registered provider. Falls back to the config class name
    when the config type isn't in the catalog (e.g. a custom config).
    """
    if isinstance(cfg, STTProviderConfig | TTSProviderConfig):
        # Deliberately UNVALIDATED: an error message must render even for a
        # provider name the catalog does not know.
        return f"{cfg.provider} {kind}"
    provider_name = _catalog_provider_name(cfg, kind)
    if provider_name is not None:
        return f"{provider_name} {kind}"
    return type(cfg).__name__.replace("Config", "")


def _with_resolved_api_key(cfg: Any, api_key: str) -> Any:
    """Return ``cfg`` with ``api_key`` set, leaving the caller's object untouched.

    Typed provider configs are often module-level defaults shared across many
    ``EasyConfig`` instances, each possibly with its own ``openai_api_key``.
    Writing the resolved credential into the shared object would leak the
    first caller's key into every later config, so copy it instead.
    """
    if is_dataclass(cfg) and not isinstance(cfg, type):
        try:
            return replace(cfg, api_key=api_key)
        except (TypeError, ValueError):
            pass
    try:
        clone = copy.copy(cfg)
        clone.api_key = api_key
    except Exception:  # noqa: BLE001
        # Uncopyable third-party config: fall back to the historical in-place
        # injection so create_session still receives a credential.
        try:
            cfg.api_key = api_key
        except Exception:  # noqa: BLE001, S110
            pass
        return cfg
    return clone


def _provider_requires_api_key(cfg: Any, kind: Literal["STT", "TTS"]) -> bool:
    """Consult the open catalog instead of assuming every ``api_key`` field is required."""
    provider_name = _catalog_provider_name(cfg, kind, strict=True)
    if provider_name is not None:
        return _catalog_for(kind).env_vars[provider_name] is not None
    # Preserve the historical conservative behavior for unknown custom config
    # objects while allowing registered keyless providers through.
    return hasattr(cfg, "api_key")


def _resolve_named_provider_config(
    config: STTProviderConfig | TTSProviderConfig,
    kind: Literal["STT", "TTS"],
    api_key_overrides: dict[str, str] | None,
) -> Any:
    """Resolve a named wrapper to its concrete config without creating a client.

    Credential precedence: a usable top-level ``config.api_key`` wins, then a
    usable ``params["api_key"]``. Ambient credentials (``api_key_overrides`` or
    the provider's env var) are only a fallback when neither explicit key is
    usable. This keeps an explicit params key, as ``ProviderCatalog.create_provider``
    does; unlike that path, a blank top-level ``api_key`` does not displace it.
    """
    if kind == "STT":
        from easycat.stt.factory import _CATALOG as catalog
    else:
        from easycat.tts.factory import _CATALOG as catalog
    provider_name = catalog.validate_name(config.provider)
    _provider_cls, config_cls = catalog.providers[provider_name]
    kwargs = dict(config.params or {})
    env_var = catalog.env_vars[provider_name]
    resolved_key = config.api_key
    if not has_usable_credential(resolved_key) and has_usable_credential(kwargs.get("api_key")):
        # An explicit params key beats ambient env/override credentials.
        resolved_key = None
    elif not has_usable_credential(resolved_key) and env_var is not None:
        resolved_key = (api_key_overrides or {}).get(env_var) or os.getenv(env_var)
    if has_usable_credential(resolved_key):
        kwargs["api_key"] = resolved_key
    try:
        return config_cls(**kwargs)
    except EasyCatError:
        raise
    except (TypeError, ValueError) as exc:
        raise EasyConfigError(
            f"Invalid params for {provider_name!r} {kind} provider: {exc}"
        ) from exc
