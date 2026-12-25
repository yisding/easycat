"""Settings and QUIC limits for the WebTransport transports."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, ClassVar

from easycat._internal.extras import require_module
from easycat._internal.numeric import is_finite_number
from easycat._internal.teardown_budgets import SERVER_FORCE_SHUTDOWN_TIMEOUT_S
from easycat.audio.format import PCM16_MONO_16K, AudioFormat
from easycat.transports.limits import DEFAULT_INBOUND_AUDIO_MAX_BYTES

if TYPE_CHECKING:
    from aioquic.quic.configuration import QuicConfiguration


# Inbound (mic→server) queue size: prefer preserving user audio.  Higher than
# WebSocketTransport's 200.
_DEFAULT_INBOUND_MAX_PENDING = 500
# Outbound (TTS→client) queue size: still well above WebRTC defaults, but
# intentionally lower than inbound so we drop TTS more readily under pressure.
_DEFAULT_OUTBOUND_MAX_PENDING = 300

# Per-QUIC-stream flow-control window (~2 s of 16 kHz PCM16 audio).  This is
# the *initial* receive window we advertise per stream; aioquic auto-grows it
# as we actually consume, so a slow legitimate stream is never starved while a
# burst from a stalled/malicious peer is still bounded.
_MAX_STREAM_DATA = 64 * 1024
# Connection-wide initial receive window.  A client opens at most an inbound
# audio + control stream (each capped at ``_MAX_STREAM_DATA``); four windows
# leaves headroom for a re-opened audio stream during a sample-rate change
# while keeping the connection-level bound well under aioquic's 1 MiB default
# (aioquic auto-doubles this as data is consumed, so long sessions are fine).
_MAX_CONNECTION_DATA = 4 * _MAX_STREAM_DATA

# Voice turns can have multi-second silences between user/bot exchanges, so
# don't tear the QUIC connection down on short idle periods.
_IDLE_TIMEOUT_SEC = 30.0

_DEFAULT_PATH = "/easycat"


@dataclass
class WebTransportTransportConfig:
    """Shared configuration for :class:`WebTransportTransport` and
    :class:`WebTransportServer`.
    """

    # The server sees datagram/write time, not the browser's playout clock, so
    # browser endpoint echo cancellation is the safe automatic default.
    default_echo_cancellation_enabled: ClassVar[bool] = False

    host: str = "127.0.0.1"
    port: int = 4433
    certfile: str = ""
    keyfile: str = ""
    audio_format: AudioFormat = field(default_factory=lambda: PCM16_MONO_16K)
    max_pending_chunks: int = _DEFAULT_INBOUND_MAX_PENDING
    outbound_max_pending: int = _DEFAULT_OUTBOUND_MAX_PENDING
    path: str = _DEFAULT_PATH
    # Hard cap on concurrent accepted WebTransport sessions on a single
    # ``WebTransportServer``.  Each session retains a QUIC connection plus
    # inbound/outbound queues; without a cap a single client IP can open
    # arbitrarily many sessions and exhaust process memory.
    max_concurrent_sessions: int = 64
    # Bearer auth is enforced on the HTTP/3 CONNECT request before any session
    # transport or provider-backed EasyCat session is created. These auth fields
    # stay after the original positional config fields for compatibility.
    auth_token: str | None = field(default=None, repr=False)
    # Browser WebTransport cannot set arbitrary CONNECT headers. Query-token
    # auth therefore exists as an explicit opt-in and remains off by default.
    allow_query_token: bool = False
    # The only way to bind a non-loopback interface without ``auth_token``.
    unsafe_allow_no_auth: bool = False
    max_pending_bytes: int = DEFAULT_INBOUND_AUDIO_MAX_BYTES
    # Hard bound for server-side handler/listener teardown. A user-provided
    # session handler can suppress cancellation, and aioquic's listener can
    # retain one such handler while waiting to close; neither may wedge
    # ``WebTransportServer.stop()`` indefinitely.
    force_shutdown_timeout_s: float = SERVER_FORCE_SHUTDOWN_TIMEOUT_S

    def __post_init__(self) -> None:
        if (
            isinstance(self.outbound_max_pending, bool)
            or not isinstance(self.outbound_max_pending, int)
            or self.outbound_max_pending < 1
        ):
            raise ValueError("outbound_max_pending must be an integer >= 1")
        if (
            isinstance(self.max_concurrent_sessions, bool)
            or not isinstance(self.max_concurrent_sessions, int)
            or self.max_concurrent_sessions < 1
        ):
            raise ValueError("max_concurrent_sessions must be an integer >= 1")
        if (
            not is_finite_number(self.force_shutdown_timeout_s)
            or self.force_shutdown_timeout_s < 0
        ):
            raise ValueError("force_shutdown_timeout_s must be a finite number >= 0")
        if (
            self.audio_format.encoding != "pcm"
            or self.audio_format.sample_width != 2
            or self.audio_format.channels != 1
        ):
            raise ValueError(
                "audio_format must be mono PCM16 audio "
                f"(got encoding={self.audio_format.encoding!r}, "
                f"sample_width={self.audio_format.sample_width!r}, "
                f"channels={self.audio_format.channels!r})"
            )


def _build_quic_configuration(certfile: str, keyfile: str) -> QuicConfiguration:
    if not certfile or not keyfile:
        raise ValueError(
            "WebTransport requires certfile and keyfile paths (TLS is mandatory). "
            "Generate a local cert with: openssl req -x509 -newkey rsa:2048 "
            '-keyout key.pem -out cert.pem -days 1 -nodes -subj "/CN=localhost"'
        )
    quic_config_mod = require_module(
        "aioquic.quic.configuration", extra="webtransport", purpose="WebTransport transport"
    )
    config = quic_config_mod.QuicConfiguration(
        alpn_protocols=["h3"],
        is_client=False,
        # Required, not optional: aioquic's H3 settings validation rejects
        # ENABLE_WEBTRANSPORT unless H3_DATAGRAM is also negotiated, and
        # H3_DATAGRAM in turn requires the max_datagram_frame_size transport
        # parameter.  We still don't *send* datagrams (v1 is all-reliable
        # streams); this only satisfies the handshake contract.
        max_datagram_frame_size=65536,
        idle_timeout=_IDLE_TIMEOUT_SEC,
    )
    config.load_cert_chain(certfile, keyfile)
    # aioquic 1.x exposes a single ``max_stream_data`` field that seeds the
    # bidi-local / bidi-remote / uni per-stream windows; the older
    # ``max_stream_data_bidi_local`` / ``_remote`` / ``_uni`` names are NOT
    # ``QuicConfiguration`` attributes, so assigning them only created unused
    # attributes and left the default 1 MiB window in place.  Set the real
    # fields so the intended 64 KiB per-stream and bounded connection-wide
    # windows are actually advertised.
    config.max_stream_data = _MAX_STREAM_DATA
    config.max_data = _MAX_CONNECTION_DATA
    return config
