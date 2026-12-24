"""Resolving the provider shorthands ``EasyConfig`` accepts to concrete configs."""

from __future__ import annotations

from dataclasses import replace
from typing import Any, Literal

from easycat._internal.numeric import require_probability
from easycat._internal.provider_catalog import ProviderCatalog
from easycat.errors import EasyConfigError
from easycat.smart_turn import SmartTurnConfig
from easycat.transports.local import LocalTransportConfig


def _stt_uses_native_endpointing(stt: Any) -> bool:
    """Whether ``stt`` does its own turn endpointing (provider-side VAD).

    Shared by the smart-turn default here and
    ``_should_auto_turn_from_stt_final`` in the factory so both stay
    consistent: such providers derive turn boundaries from their own
    endpointing, so EasyCat should drive turns from STT finals, leave
    smart-turn off, and use its VAD only to notice barge-in (anything more
    would double-endpoint and produce duplicate FINAL transcripts).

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
    stays off by default and the provider's native end-of-turn signal drives
    turns.  An explicit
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


def _catalog_for(kind: Literal["STT", "TTS"]) -> ProviderCatalog:
    """Lazy-import the STT or TTS :class:`ProviderCatalog` (one place)."""
    if kind == "STT":
        from easycat.stt.factory import _CATALOG as catalog
    else:
        from easycat.tts.factory import _CATALOG as catalog
    return catalog


def _provider_display_name(cfg: Any, kind: Literal["STT", "TTS"]) -> str:
    """Name the provider for messages: ``"deepgram STT"``, or the class name if unknown."""
    name = _catalog_for(kind).name_for_config(cfg)
    if name is not None:
        return f"{name} {kind}"
    return type(cfg).__name__.replace("Config", "")
