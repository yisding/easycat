"""Credential-bearing config fields must never appear in dataclass reprs."""

from __future__ import annotations

import ast
from collections.abc import Callable
from dataclasses import fields, is_dataclass
from functools import cache
from pathlib import Path
from typing import Any

import pytest

import easycat
import easycat.server
from easycat._internal.auth import BearerTokenAuth
from easycat.app import VoiceApp
from easycat.audio.noise_reduction import NoiseReducerConfig
from easycat.config import (
    EasyConfig,
    OutboundCallConfig,
    TelephonyConfig,
    TextSessionConfig,
    VoicemailDetectionConfig,
)
from easycat.journal.sanitize import _is_secret_name
from easycat.server import (
    BrowserServerConfig,
    TelnyxServerConfig,
    TwilioServerConfig,
    WebSocketServerConfig,
    WebTransportServerConfig,
)
from easycat.session.debug import DebugConfig
from easycat.session.turn_manager import TurnTakingConfig
from easycat.smart_turn import SmartTurnConfig
from easycat.stt.deepgram import DeepgramSTTConfig
from easycat.stt.factory import _CATALOG as _STT_CATALOG
from easycat.telephony.session_actions import TelnyxSessionActionConfig, TwilioSessionActionConfig
from easycat.telephony.telnyx_app import TelnyxAppSettings
from easycat.telephony.twilio_app import TwilioAppSettings
from easycat.timeouts import TimeoutConfig
from easycat.transports.local import LocalTransportConfig
from easycat.transports.webrtc_config import ICEServer, WebRTCTransportConfig
from easycat.transports.websocket import WebSocketSessionServerConfig, WebSocketTransportConfig
from easycat.transports.webtransport import WebTransportTransportConfig
from easycat.tts.factory import _CATALOG as _TTS_CATALOG
from easycat.tts.openai import OpenAITTSConfig
from easycat.vad import VADConfig

_SENTINEL = "easycat-repr-secret-sentinel"
_SOURCE_ROOT = Path(__file__).parents[2] / "src" / "easycat"
_PROVIDER_CONFIGS = tuple(
    (catalog.kind, provider_name, spec.config_cls)
    for catalog in (_STT_CATALOG, _TTS_CATALOG)
    for provider_name, spec in catalog.specs.items()
)

# This is an exact source inventory, not a best-effort runtime import walk.
# Optional provider SDKs therefore cannot make the guard skip a config module.
_SECRET_FIELD_INVENTORY = frozenset(
    {
        "config/easy.py:EasyConfig.openai_api_key",
        "telephony/config.py:OutboundCallConfig.telnyx_api_key",
        "telephony/config.py:OutboundCallConfig.twilio_auth_token",
        "config/easy.py:_AgentSessionConfig.remote_agent_api_key",
        "session/_resolve.py:Resolved.remote_agent_api_key",
        "_internal/auth.py:BearerTokenAuth.token",
        "stt/cartesia.py:CartesiaSTTConfig.api_key",
        "stt/deepgram.py:DeepgramSTTConfig.api_key",
        "stt/elevenlabs.py:ElevenLabsSTTConfig.api_key",
        "stt/openai.py:OpenAISTTConfig.api_key",
        "stt/openai_realtime.py:OpenAIRealtimeSTTConfig.api_key",
        "server/config.py:ServerConfig.serve_token",
        "telephony/_voice_server.py:PhoneServerConfig.stream_token_secret",
        "telephony/twilio_server.py:TwilioServerConfig.twilio_auth_token",
        "telephony/session_actions.py:TelnyxSessionActionConfig.api_key",
        "telephony/session_actions.py:TwilioSessionActionConfig.auth_token",
        "telephony/telnyx_app.py:TelnyxAppSettings.api_key",
        "telephony/telnyx_app.py:TelnyxAppSettings.stream_token_secret",
        "telephony/telnyx_server.py:TelnyxServerConfig.telnyx_api_key",
        "telephony/twilio_app.py:TwilioAppSettings.auth_token",
        "telephony/twilio_app.py:TwilioAppSettings.call_api_token",
        "telephony/twilio_app.py:TwilioAppSettings.stream_token_secret",
        "transports/webrtc_config.py:ICEServer.credential",
        "transports/webrtc_config.py:WebRTCTransportConfig.auth_token",
        "transports/websocket.py:WebSocketSessionServerConfig.auth_token",
        "transports/webtransport_config.py:WebTransportTransportConfig.auth_token",
        "tts/cartesia.py:CartesiaTTSConfig.api_key",
        "tts/deepgram.py:DeepgramTTSConfig.api_key",
        "tts/elevenlabs.py:ElevenLabsTTSConfig.api_key",
        "tts/openai.py:OpenAITTSConfig.api_key",
    }
)


def _public_config_factories() -> dict[str, Callable[[], Any]]:
    """Every config that a user meets first, with a secret wherever it takes one."""
    return {
        "BrowserServerConfig": lambda: BrowserServerConfig(serve_token=_SENTINEL),
        "DebugConfig": DebugConfig,
        "TelnyxServerConfig": lambda: TelnyxServerConfig(
            serve_token=_SENTINEL, stream_token_secret=_SENTINEL, telnyx_api_key=_SENTINEL
        ),
        "TimeoutConfig": TimeoutConfig,
        "TwilioServerConfig": lambda: TwilioServerConfig(
            serve_token=_SENTINEL, stream_token_secret=_SENTINEL, twilio_auth_token=_SENTINEL
        ),
        "VoiceApp": lambda: VoiceApp(
            None,
            stt=DeepgramSTTConfig(api_key=_SENTINEL),
            tts=OpenAITTSConfig(api_key=_SENTINEL),
            telephony=TelephonyConfig(
                twilio_actions=TwilioSessionActionConfig(auth_token=_SENTINEL)
            ),
        ),
        "WebSocketServerConfig": lambda: WebSocketServerConfig(serve_token=_SENTINEL),
        "WebTransportServerConfig": lambda: WebTransportServerConfig(serve_token=_SENTINEL),
        "EasyConfig": lambda: EasyConfig(
            openai_api_key=_SENTINEL,
            remote_agent_api_key=_SENTINEL,
        ),
        "ICEServer": lambda: ICEServer(
            urls="turn:example.test",
            credential=_SENTINEL,
        ),
        "LocalTransportConfig": LocalTransportConfig,
        "NoiseReducerConfig": NoiseReducerConfig,
        "OutboundCallConfig": lambda: OutboundCallConfig(
            from_number="+15555550100",
            twilio_auth_token=_SENTINEL,
        ),
        "SmartTurnConfig": SmartTurnConfig,
        "TelephonyConfig": lambda: TelephonyConfig(
            outbound=OutboundCallConfig(
                from_number="+15555550100",
                twilio_auth_token=_SENTINEL,
            ),
            twilio_actions=TwilioSessionActionConfig(
                auth_token=_SENTINEL,
            ),
        ),
        "TurnTakingConfig": TurnTakingConfig,
        "TwilioSessionActionConfig": lambda: TwilioSessionActionConfig(
            auth_token=_SENTINEL,
        ),
        "VADConfig": VADConfig,
        "VoicemailDetectionConfig": VoicemailDetectionConfig,
        "WebRTCTransportConfig": lambda: WebRTCTransportConfig(
            auth_token=_SENTINEL,
            ice_servers=[
                ICEServer(urls="turn:example.test", credential=_SENTINEL),
            ],
        ),
        "WebSocketTransportConfig": WebSocketTransportConfig,
        "WebTransportTransportConfig": lambda: WebTransportTransportConfig(
            auth_token=_SENTINEL,
        ),
    }


def _is_dataclass_decorator(node: ast.expr) -> bool:
    target = node.func if isinstance(node, ast.Call) else node
    return (isinstance(target, ast.Name) and target.id == "dataclass") or (
        isinstance(target, ast.Attribute) and target.attr == "dataclass"
    )


def _is_config_dataclass(node: ast.ClassDef) -> bool:
    config_name = node.name.lstrip("_")
    return any(_is_dataclass_decorator(item) for item in node.decorator_list) and (
        config_name.endswith(("Config", "Settings", "Auth"))
        or config_name in {"ICEServer", "VoiceApp", "Resolved"}
    )


def _is_direct_secret_field_name(name: str) -> bool:
    """Identify raw credential values, excluding boolean policy/metadata fields."""
    if name.startswith(("allow_", "expose_", "unsafe_")):
        return False
    return name in {"api_key", "credential", "password", "secret", "token"} or name.endswith(
        ("_api_key", "_credential", "_password", "_secret", "_token")
    )


def _field_sets_repr_false(value: ast.expr | None) -> bool:
    if not isinstance(value, ast.Call):
        return False
    target = value.func
    if not (
        (isinstance(target, ast.Name) and target.id == "field")
        or (isinstance(target, ast.Attribute) and target.attr == "field")
    ):
        return False
    return any(
        keyword.arg == "repr"
        and isinstance(keyword.value, ast.Constant)
        and keyword.value.value is False
        for keyword in value.keywords
    )


@cache
def _source_dataclass_inventory() -> tuple[frozenset[str], dict[str, bool]]:
    config_class_names: set[str] = set()
    discovered: dict[str, bool] = {}
    for path in sorted(_SOURCE_ROOT.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        relative = path.relative_to(_SOURCE_ROOT).as_posix()
        for node in ast.walk(tree):
            if not isinstance(node, ast.ClassDef) or not _is_config_dataclass(node):
                continue
            config_class_names.add(node.name)
            for item in node.body:
                if not isinstance(item, ast.AnnAssign) or not isinstance(item.target, ast.Name):
                    continue
                if _is_direct_secret_field_name(item.target.id):
                    identity = f"{relative}:{node.name}.{item.target.id}"
                    discovered[identity] = _field_sets_repr_false(item.value)
    return frozenset(config_class_names), discovered


def _source_secret_fields() -> dict[str, bool]:
    return _source_dataclass_inventory()[1]


def test_every_exported_config_has_a_sentinel() -> None:
    config_names, _secret_fields = _source_dataclass_inventory()
    exported = {*easycat.__all__, *easycat.server.__all__} & config_names

    assert exported - set(_public_config_factories()) == {"BearerTokenAuth"}  # It has its own row.
    for name, factory in _public_config_factories().items():
        assert is_dataclass(factory()), name
        assert type(factory()).__name__ == name


@pytest.mark.parametrize(
    ("config_name", "factory"),
    _public_config_factories().items(),
)
def test_public_config_repr_omits_secret_sentinel(
    config_name: str,
    factory: Callable[[], Any],
) -> None:
    instance = factory()

    for dataclass_field in fields(instance):
        if _is_direct_secret_field_name(dataclass_field.name):
            assert dataclass_field.repr is False, f"{config_name}.{dataclass_field.name}"
    assert _SENTINEL not in repr(instance), config_name


def test_source_secret_field_inventory_is_complete_and_repr_safe() -> None:
    discovered = _source_secret_fields()

    assert set(discovered) == set(_SECRET_FIELD_INVENTORY)
    assert {name for name, repr_safe in discovered.items() if not repr_safe} == set()


@pytest.mark.parametrize(
    ("provider_kind", "provider_name", "config_cls"),
    _PROVIDER_CONFIGS,
)
def test_registered_provider_config_repr_omits_api_key(
    provider_kind: str,
    provider_name: str,
    config_cls: type,
) -> None:
    """Walk the catalogs so every present and future built-in gets this guard."""
    api_key_field = next(field for field in fields(config_cls) if field.name == "api_key")

    assert _is_secret_name(api_key_field.name), (
        f"{provider_kind} provider {provider_name!r} credential field escaped "
        "the shared secret-name policy"
    )
    assert api_key_field.repr is False
    assert _SENTINEL not in repr(config_cls(api_key=_SENTINEL))


@pytest.mark.parametrize(
    ("config_cls", "secret_field_names", "factory"),
    [
        (
            EasyConfig,
            ("openai_api_key", "remote_agent_api_key"),
            lambda: EasyConfig(
                openai_api_key=_SENTINEL,
                remote_agent_api_key=_SENTINEL,
            ),
        ),
        (
            TextSessionConfig,
            ("remote_agent_api_key",),
            lambda: TextSessionConfig(remote_agent_api_key=_SENTINEL),
        ),
        (
            BearerTokenAuth,
            ("token",),
            lambda: BearerTokenAuth(token=_SENTINEL),
        ),
        (
            ICEServer,
            ("credential",),
            lambda: ICEServer(urls="turn:example.test", credential=_SENTINEL),
        ),
        (
            WebRTCTransportConfig,
            ("auth_token",),
            lambda: WebRTCTransportConfig(auth_token=_SENTINEL),
        ),
        (
            WebSocketSessionServerConfig,
            ("auth_token",),
            lambda: WebSocketSessionServerConfig(auth_token=_SENTINEL),
        ),
        (
            OutboundCallConfig,
            ("telnyx_api_key", "twilio_auth_token"),
            lambda: OutboundCallConfig(
                from_number="+15555550100",
                telnyx_api_key=_SENTINEL,
                twilio_auth_token=_SENTINEL,
            ),
        ),
        (
            TelnyxSessionActionConfig,
            ("api_key",),
            lambda: TelnyxSessionActionConfig(api_key=_SENTINEL),
        ),
        (
            TelnyxAppSettings,
            ("api_key", "stream_token_secret"),
            lambda: TelnyxAppSettings(
                stream_url="wss://example.test/media",
                api_key=_SENTINEL,
                stream_token_secret=_SENTINEL,
            ),
        ),
        (
            TelnyxServerConfig,
            ("stream_token_secret", "telnyx_api_key"),
            lambda: TelnyxServerConfig(
                stream_url="wss://example.test/media",
                stream_token_secret=_SENTINEL,
                telnyx_api_key=_SENTINEL,
            ),
        ),
        (
            TwilioServerConfig,
            ("stream_token_secret", "twilio_auth_token"),
            lambda: TwilioServerConfig(
                stream_token_secret=_SENTINEL,
                twilio_auth_token=_SENTINEL,
            ),
        ),
        (
            TwilioAppSettings,
            ("auth_token", "call_api_token", "stream_token_secret"),
            lambda: TwilioAppSettings(
                stream_url="wss://example.test/media",
                auth_token=_SENTINEL,
                call_api_token=_SENTINEL,
                stream_token_secret=_SENTINEL,
            ),
        ),
    ],
)
def test_credential_config_repr_omits_secret_fields(
    config_cls: type,
    secret_field_names: tuple[str, ...],
    factory: Callable[[], Any],
) -> None:
    fields_by_name = {field.name: field for field in fields(config_cls)}

    for field_name in secret_field_names:
        assert _is_secret_name(field_name)
        assert fields_by_name[field_name].repr is False
    assert _SENTINEL not in repr(factory())
