"""The settings of the servers.

``app.run("browser", port=9000)`` is short for
``app.run(BrowserServerConfig(port=9000))``. The Twilio and Telnyx servers add their
settings in :mod:`easycat.telephony.twilio_server` and
:mod:`easycat.telephony.telnyx_server`.
"""

from __future__ import annotations

import os
from abc import ABC, abstractmethod
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from easycat._internal.auth import (
    EASYCAT_SERVE_TOKEN_ENV,
    AuthPolicy,
    BearerTokenAuth,
    auth_for,
)
from easycat._internal.credentials import is_example_value
from easycat._internal.net import is_loopback_host, normalize_auth_token
from easycat._internal.numeric import is_finite_number
from easycat._internal.teardown_budgets import (
    SERVER_DRAIN_TIMEOUT_S,
    SERVER_FORCE_SHUTDOWN_TIMEOUT_S,
    STANDALONE_WEBRTC_FORCE_SHUTDOWN_TIMEOUT_S,
)
from easycat.audio.format import PCM16_MONO_16K, AudioFormat
from easycat.errors import EasyConfigError
from easycat.session._resolve import Problem, ProblemKind
from easycat.transports.webrtc_config import (
    ICEServer,
    WebRTCTransportConfig,
    ice_credentials_exposed_by_env,
    webrtc_ice_servers_from_env,
)
from easycat.transports.websocket import WebSocketTransportConfig
from easycat.transports.webtransport_config import WebTransportTransportConfig

_CERT_ENV = "EASYCAT_WEBTRANSPORT_CERT"
_KEY_ENV = "EASYCAT_WEBTRANSPORT_KEY"


@dataclass(frozen=True, kw_only=True)
class ServerConfig(ABC):
    """What every server has: an address, a password and a limit."""

    #: ``"0.0.0.0"`` lets other machines connect.
    host: str = "127.0.0.1"
    port: int = 8080
    #: The password of this server, sent as ``Authorization: Bearer <token>``. When it is
    #: not set here, the server uses the ``EASYCAT_SERVE_TOKEN`` environment variable.
    serve_token: str | None = field(default=None, repr=False)
    #: Callers beyond this many are turned away until one leaves.
    max_sessions: int = 64
    #: How long a stopping server waits for the calls it cuts off.
    force_shutdown_timeout_s: float = SERVER_FORCE_SHUTDOWN_TIMEOUT_S

    def __post_init__(self) -> None:
        self._require_whole_number("port", 0, 65535)
        self._require_whole_number("max_sessions", 1)
        for name in ("drain_timeout_s", "force_shutdown_timeout_s"):
            seconds = getattr(self, name, 0)
            if not is_finite_number(seconds) or seconds < 0:
                raise self._invalid(name, "a finite number of seconds, 0 or more")

    def _require_whole_number(self, name: str, lowest: int, highest: int | None = None) -> None:
        value = getattr(self, name)
        is_whole = isinstance(value, int) and not isinstance(value, bool)
        if not is_whole or value < lowest or (highest is not None and value > highest):
            limits = f"from {lowest} to {highest}" if highest else f"of at least {lowest}"
            raise self._invalid(name, f"a whole number {limits}")

    def _invalid(self, name: str, requirement: str) -> EasyConfigError:
        value = getattr(self, name)
        return EasyConfigError(
            f"{type(self).__name__}.{name} must be {requirement} (got {value!r})."
        )

    def token(self) -> str | None:
        """Return the token to ask for, or ``None``. A blank token is no token."""
        return normalize_auth_token(self.serve_token) or normalize_auth_token(
            os.environ.get(EASYCAT_SERVE_TOKEN_ENV)
        )

    def auth(self) -> AuthPolicy | None:
        """Return the check that a request has to pass, or ``None`` for an open server."""
        token = self.token()
        return None if token is None else BearerTokenAuth(token=token)

    @abstractmethod
    def problems(self) -> Iterator[Problem]:
        """Report what would stop this server from starting."""

    @abstractmethod
    def transport_config(self) -> Any:
        """Return the settings of one caller's connection."""

    @abstractmethod
    def ready_message(self) -> str:
        """Say how to reach the running server."""


@dataclass(frozen=True, kw_only=True)
class _TokenServerConfig(ServerConfig):
    """A server that asks each caller for the token."""

    #: Accept ``?token=`` in the URL too, for a browser client that cannot send headers.
    #: URLs end up in logs, so prefer the header.
    allow_query_token: bool = False
    #: Let anybody who can reach the server use it, and spend your provider credits.
    unsafe_allow_no_auth: bool = False

    def auth(self) -> AuthPolicy | None:
        """Return the check that each caller has to pass, or ``None`` for an open server.

        A server without a token still refuses the web pages of other sites.
        """
        return auth_for(
            self.token(),
            allow_query_token=self.allow_query_token,
            unsafe_allow_no_auth=self.unsafe_allow_no_auth,
        )

    def problems(self) -> Iterator[Problem]:
        """Report what would stop this server from starting."""
        token = self.token()
        if token is not None and is_example_value(token):
            yield where_problem(
                "missing-key",
                f"{EASYCAT_SERVE_TOKEN_ENV} or serve_token= is still the value from an example. "
                "No caller gets in with that. Choose a long random password.",
            )
        if token is None and not self.unsafe_allow_no_auth and not is_loopback_host(self.host):
            yield where_problem(
                "unsafe-bind",
                f"Refusing to listen on {self.host!r} without a token, because anybody could use "
                f"your bot. Set {EASYCAT_SERVE_TOKEN_ENV}, or pass serve_token=. To serve "
                "everybody on purpose, pass unsafe_allow_no_auth=True.",
            )

    def _address(self, scheme: str) -> str:
        """Return the address to open on this machine, where a browser allows the microphone."""
        is_here = is_loopback_host(self.host) or self.host in ("0.0.0.0", "::", "")
        host = "localhost" if is_here else self.host
        return f"{scheme}://{f'[{host}]' if ':' in host else host}:{self.port}"

    def _token_hint(self) -> str:
        if self.token() is None:
            return ""
        return "\nEach client has to send the header Authorization: Bearer <your serve token>."


@dataclass(frozen=True, kw_only=True)
class BrowserServerConfig(_TokenServerConfig):
    """Serve a web page that talks to the bot over WebRTC. Needs ``easycat[browser]``."""

    #: Your own page instead of the bundled one. ``None`` serves no files.
    static_dir: str | Path | None = WebRTCTransportConfig._USE_BUNDLED
    #: Web origins, such as ``"https://example.com"``, whose pages may connect here. Without
    #: a token, only these and the pages of this computer may.
    cors_allowed_origins: Sequence[str] = ()
    #: Callers behind a strict firewall need a TURN server of yours in this list. When it is
    #: not set here, the server uses a public STUN server, and your TURN server from the
    #: ``TURN_SERVER_URL``, ``TURN_USERNAME`` and ``TURN_CREDENTIAL`` environment variables.
    ice_servers: Sequence[ICEServer] | None = None
    #: Send the TURN username and password to the page. Use short-lived ones. When it is not
    #: set here, ``WEBRTC_EXPOSE_ICE_CREDENTIALS=1`` allows it.
    expose_ice_credentials: bool | None = None
    audio_format: AudioFormat = PCM16_MONO_16K
    #: How long a stopping server waits for the bot to finish its sentence in each call.
    drain_timeout_s: float = SERVER_DRAIN_TIMEOUT_S
    force_shutdown_timeout_s: float = STANDALONE_WEBRTC_FORCE_SHUTDOWN_TIMEOUT_S

    def auth(self) -> AuthPolicy | None:
        """Return the check that each caller has to pass, or ``None`` for an open server."""
        return auth_for(
            self.token(),
            allow_query_token=self.allow_query_token,
            allowed_origins=self.cors_allowed_origins,
            unsafe_allow_no_auth=self.unsafe_allow_no_auth,
        )

    def transport_config(self) -> WebRTCTransportConfig:
        """Return the settings of one caller's connection."""
        ice_servers = self.ice_servers
        if ice_servers is None:
            ice_servers = webrtc_ice_servers_from_env()
        return WebRTCTransportConfig(ice_servers=list(ice_servers), audio_format=self.audio_format)

    def signaling_config(self) -> WebRTCTransportConfig:
        """Return the settings of the HTTP routes that connect the callers."""
        expose_ice_credentials = self.expose_ice_credentials
        if expose_ice_credentials is None:
            expose_ice_credentials = ice_credentials_exposed_by_env()
        return replace(
            self.transport_config(),
            host=self.host,
            port=self.port,
            static_dir=None if self.static_dir is None else str(self.static_dir),
            cors_allowed_origins=self.cors_allowed_origins,
            expose_ice_credentials=expose_ice_credentials,
            auth_token=self.token(),
            allow_query_token=self.allow_query_token,
            max_sessions=self.max_sessions,
        )

    def ready_message(self) -> str:
        """Say how to reach the running server. The token itself is never printed."""
        address = self._address("http")
        if self.token() is None:
            return f"Open {address} in a browser."
        return (
            f"Open {address}/webrtc_client.html#token=<your serve token> in a browser.\n"
            "Put your URL-encoded serve token after #token=. The page does not send that part "
            "of the address over the network."
        )


@dataclass(frozen=True, kw_only=True)
class WebSocketServerConfig(_TokenServerConfig):
    """Serve any program that can open a WebSocket. Needs no extra."""

    port: int = 8765
    audio_format: AudioFormat = PCM16_MONO_16K
    #: How long a stopping server waits for the bot to finish its sentence in each call.
    drain_timeout_s: float = SERVER_DRAIN_TIMEOUT_S

    def transport_config(self) -> WebSocketTransportConfig:
        """Return the settings of one caller's connection."""
        return WebSocketTransportConfig(audio_format=self.audio_format)

    def ready_message(self) -> str:
        """Say how to reach the running server."""
        return f"Connect a WebSocket client to {self._address('ws')}.{self._token_hint()}"


@dataclass(frozen=True, kw_only=True)
class WebTransportServerConfig(_TokenServerConfig):
    """Serve browsers over HTTP/3. Needs ``easycat[webtransport]`` and a TLS certificate."""

    port: int = 4433
    path: str = "/easycat"
    #: PEM files. Without them, the server uses ``EASYCAT_WEBTRANSPORT_CERT`` and
    #: ``EASYCAT_WEBTRANSPORT_KEY``.
    certfile: str | Path | None = None
    keyfile: str | Path | None = None
    audio_format: AudioFormat = PCM16_MONO_16K

    def certificate(self) -> tuple[str, str]:
        """Return the paths of the certificate and its key, or blanks for what is not set."""
        return (
            str(self.certfile or os.environ.get(_CERT_ENV) or ""),
            str(self.keyfile or os.environ.get(_KEY_ENV) or ""),
        )

    def problems(self) -> Iterator[Problem]:
        """Report what would stop this server from starting."""
        yield from super().problems()
        certfile, keyfile = self.certificate()
        if not certfile or not keyfile:
            yield where_problem(
                "settings",
                "webtransport needs a TLS certificate and its key. Pass certfile= and keyfile=, "
                f"or set {_CERT_ENV} and {_KEY_ENV}. To make a pair for this machine: "
                "openssl req -x509 -newkey rsa:2048 -keyout key.pem -out cert.pem -days 1 "
                '-nodes -subj "/CN=localhost"',
            )
            return
        for name, path in (("certfile", certfile), ("keyfile", keyfile)):
            if not Path(path).is_file():
                yield where_problem("settings", f"There is no file at {name}={path!r}.")

    def transport_config(self) -> WebTransportTransportConfig:
        """Return the settings of one caller's connection."""
        return WebTransportTransportConfig(audio_format=self.audio_format)

    def listener_config(self) -> WebTransportTransportConfig:
        """Return the settings of the HTTP/3 listener."""
        certfile, keyfile = self.certificate()
        return replace(
            self.transport_config(),
            host=self.host,
            port=self.port,
            path=self.path,
            certfile=certfile,
            keyfile=keyfile,
            auth_token=self.token(),
            allow_query_token=self.allow_query_token,
            unsafe_allow_no_auth=self.unsafe_allow_no_auth,
            max_concurrent_sessions=self.max_sessions,
            force_shutdown_timeout_s=self.force_shutdown_timeout_s,
        )

    def ready_message(self) -> str:
        """Say how to reach the running server."""
        address = f"{self._address('https')}{self.path}"
        return f"Connect a WebTransport client to {address}.{self._token_hint()}"


def where_problem(kind: ProblemKind, message: str) -> Problem:
    """Describe something that stops a bot in the place it was told to run."""
    return Problem(kind, "where", EasyConfigError(message))
