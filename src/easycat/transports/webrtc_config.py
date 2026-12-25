"""WebRTC transport configuration and environment helpers."""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar

from easycat._internal.env import is_truthy
from easycat._internal.net import origin_names
from easycat.audio.convert import validate_pcm16_format
from easycat.audio.format import PCM16_MONO_16K, AudioFormat
from easycat.transports.limits import DEFAULT_INBOUND_AUDIO_MAX_BYTES
from easycat.transports.webrtc_stats import default_webrtc_stats_path

_CORS_ALLOW_METHODS = "POST, GET, OPTIONS"
_CORS_ALLOW_HEADERS = "Content-Type, Authorization"


@dataclass
class ICEServer:
    """STUN or TURN server descriptor."""

    urls: str | list[str]
    username: str | None = None
    credential: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if isinstance(self.urls, str):
            self.urls = [self.urls]


@dataclass
class WebRTCTransportConfig:
    """Settings for :class:`WebRTCTransport` and its signaling server.

    Parameters
    ----------
    ice_servers:
        STUN and TURN servers. The default is a public STUN server; callers behind a strict
        firewall need a TURN server as well.
    audio_format:
        The format of the audio in the pipeline.
    max_pending_chunks, max_pending_bytes:
        How much incoming audio to keep before chunks are dropped.
    static_dir:
        The directory with the web page. The default is the page in EasyCat, and ``None``
        serves none.
    expose_ice_credentials:
        Give the TURN credentials to every page that asks for ``/config``. Without this, the
        page learns about STUN servers only. Use short-lived credentials.
    cors_allowed_origins:
        Other origins whose pages may call the signaling server. Without ``auth_token``, only
        these and the pages of this computer may.
    stats_path:
        A JSONL file for the connection statistics of the browsers. The default is
        ``EASYCAT_WEBRTC_STATS_PATH``.
    auth_token:
        The token that ``/config``, ``/offer`` and ``/stats`` ask for, as
        ``Authorization: Bearer``.
    allow_query_token:
        Accept the token as ``?token=`` too. Addresses end up in logs.
    max_sessions:
        How many offers may be open at once.
    stats_max_records, stats_max_file_bytes, stats_max_requests_per_minute:
        Limits for ``stats_path``.
    """

    _BUNDLED_STATIC_DIR: ClassVar[str] = str(Path(__file__).parent / "static")
    _USE_BUNDLED: ClassVar[str] = "__USE_BUNDLED__"

    #: The page plays the bot through a speaker, next to the microphone.
    default_echo_cancellation_enabled: ClassVar[bool] = True

    host: str = "127.0.0.1"
    port: int = 8080
    ice_servers: list[ICEServer] = field(
        default_factory=lambda: [ICEServer(urls="stun:stun.l.google.com:19302")]
    )
    audio_format: AudioFormat = field(default_factory=lambda: PCM16_MONO_16K)
    max_pending_chunks: int = 200
    static_dir: str | None = _USE_BUNDLED
    expose_ice_credentials: bool = False
    cors_allowed_origins: Sequence[str] = ()
    stats_path: str | None = field(default_factory=default_webrtc_stats_path)
    auth_token: str | None = field(default=None, repr=False)
    allow_query_token: bool = False
    max_sessions: int = 64
    stats_max_records: int = 1_000
    stats_max_file_bytes: int = 1_048_576
    stats_max_requests_per_minute: int = 120
    max_pending_bytes: int = DEFAULT_INBOUND_AUDIO_MAX_BYTES

    def __post_init__(self) -> None:
        self.cors_allowed_origins = origin_names(self.cors_allowed_origins)
        validate_pcm16_format("audio_format", self.audio_format)
        if self.audio_format.channels != 1:
            raise ValueError(
                "audio_format must be mono PCM16 audio "
                f"(got channels={self.audio_format.channels!r})"
            )


def sanitize_webrtc_base(raw: str) -> str:
    """Return a safe same-origin path prefix from an untrusted base value."""
    if not raw or not raw.startswith("/"):
        return ""
    if "//" in raw or "\\" in raw or ":" in raw or "?" in raw or "#" in raw:
        return ""
    if ".." in raw.split("/"):
        return ""
    return raw.rstrip("/")


def webrtc_ice_servers_from_env() -> list[ICEServer]:
    """Return a public STUN server, and the TURN server that the environment describes."""
    servers = [ICEServer(urls="stun:stun.l.google.com:19302")]
    turn_url = os.getenv("TURN_SERVER_URL", "").strip()
    if turn_url:
        servers.append(
            ICEServer(
                urls=turn_url,
                username=os.getenv("TURN_USERNAME"),
                credential=os.getenv("TURN_CREDENTIAL"),
            )
        )
    return servers


def ice_credentials_exposed_by_env() -> bool:
    """Whether the environment allows the browser page to read the TURN credentials."""
    return is_truthy(os.getenv("WEBRTC_EXPOSE_ICE_CREDENTIALS"))
