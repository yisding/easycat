"""HTTP/3 CONNECT handling and the aioquic compatibility probe."""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NoReturn
from urllib.parse import urlsplit

from easycat._internal.extras import require_module
from easycat.transports._webtransport_connection import WebTransportConnectionTransport
from easycat.transports._webtransport_session import _read_aioquic_send_buffer
from easycat.transports.webtransport_config import WebTransportTransportConfig

if TYPE_CHECKING:
    from aioquic.asyncio.protocol import QuicConnectionProtocol

    from easycat._internal.auth import AuthPolicy
else:
    # ``_get_protocol_class`` adds the real base class: aioquic is an optional extra.
    QuicConnectionProtocol = object

logger = logging.getLogger(__name__)


_AIOQUIC_BACKPRESSURE_ACCESS_PATH = (
    "QuicConnectionProtocol._quic -> QuicConnection._streams -> QuicStream.sender._buffer"
)


class _AioquicBackpressureCompatibilityError(RuntimeError):
    """Installed aioquic cannot support the bounded WebTransport writer."""


def _raise_aioquic_backpressure_incompatible(reason: str) -> NoReturn:
    raise _AioquicBackpressureCompatibilityError(
        "Installed aioquic is incompatible with EasyCat's bounded WebTransport "
        f"writer: {reason}. Required access path: {_AIOQUIC_BACKPRESSURE_ACCESS_PATH}. "
        "Install a supported aioquic version or upgrade EasyCat before serving traffic."
    )


class _H3SessionMixin(QuicConnectionProtocol):
    """Dispatches WebTransport sessions from aioquic protocol events.

    One instance per QUIC connection.  When a CONNECT-webtransport request
    arrives on the expected path, builds a
    :class:`WebTransportConnectionTransport` and hands it to the configured
    session-accepted callback.  v1 accepts one WebTransport session per QUIC
    connection (matches browser usage).
    """

    # aioquic modules, bound by ``_get_protocol_class``.
    _h3_connection: Any
    _h3_events: Any
    _quic_events: Any

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._h3: Any = None
        # NOTE: do *not* name this ``self._transport`` — the aioquic
        # ``QuicConnectionProtocol`` base class already owns that attribute
        # for the asyncio ``DatagramTransport`` (assigned in
        # ``connection_made``).  Shadowing it both breaks QUIC sending and
        # makes the "already have a session" check below always true, so
        # every CONNECT is rejected with 409.
        self._wt_transport: WebTransportConnectionTransport | None = None
        # CONNECT stream id of the one accepted WebTransport session on
        # this QUIC connection.  Stream-data events carry their own
        # ``session_id``; anything not matching this is for a different
        # (e.g. 409-rejected) session and must not be fed into ours.
        self._accepted_session_id: int | None = None
        # Populated by the protocol factory before events flow.
        self._accept_path: str = ""
        self._on_session: Callable[[WebTransportConnectionTransport], None] = lambda _t: None
        # Capacity gate, checked *before* the 200 is sent so an over-cap
        # client gets a clean HTTP/3 503 instead of a 200 immediately
        # followed by CONNECTION_CLOSE.
        self._can_accept: Callable[[], bool] = lambda: True
        self._session_config: WebTransportTransportConfig = WebTransportTransportConfig()
        self._auth_policy: AuthPolicy | None = None

    def quic_event_received(self, event: Any) -> None:
        if isinstance(event, self._quic_events.ConnectionTerminated):
            # A peer QUIC CONNECTION_CLOSE (or idle timeout) is delivered
            # here as a QUIC event, NOT as asyncio ``connection_lost()``:
            # the aioquic server demultiplexes one UDP socket across many
            # connections, so ``connection_lost()`` is never called per
            # connection.  Surface it so ``wait_closed()`` unblocks and the
            # session slot is released instead of lingering until server
            # shutdown.
            self._mark_session_lost()
            return
        if self._h3 is None:
            self._h3 = self._h3_connection.H3Connection(self._quic, enable_webtransport=True)
        for h3_event in self._h3.handle_event(event):
            self._handle_h3_event(h3_event)

    def _mark_session_lost(self) -> None:
        """Tell the per-session transport its QUIC connection is gone.

        Idempotent (``_mark_connection_lost`` only sets state / enqueues
        teardown sentinels), so the multiple termination paths —
        ``ConnectionTerminated``, the CONNECT-stream FIN, and asyncio
        ``connection_lost`` — can all funnel through here safely.
        """
        if self._wt_transport is not None:
            self._wt_transport._mark_connection_lost()

    def _handle_h3_event(self, event: Any) -> None:
        assert self._h3 is not None
        if isinstance(event, self._h3_events.HeadersReceived):
            self._handle_headers(event)
        elif isinstance(event, self._h3_events.WebTransportStreamDataReceived):
            if self._wt_transport is None:
                return
            if event.session_id != self._accepted_session_id:
                # Stream data targeting a different WebTransport session
                # on this QUIC connection (e.g. a stream opened against a
                # CONNECT we rejected with 409).  Never feed another
                # session's bytes into the one accepted session.
                logger.warning(
                    "Ignoring WebTransport stream %d for session %s (accepted session is %s)",
                    event.stream_id,
                    event.session_id,
                    self._accepted_session_id,
                )
                return
            self._wt_transport._feed_stream_data(event.stream_id, event.data, event.stream_ended)
        elif isinstance(event, self._h3_events.DataReceived):  # noqa: SIM102 nested branches preserve decision context
            # A browser ``transport.close()`` closes the WebTransport
            # session by FINning the CONNECT stream; aioquic surfaces that
            # as a ``DataReceived`` with ``stream_ended`` on the CONNECT /
            # session stream id (the same id as the accepted session).
            # This does not go through ``connection_lost()`` either, so
            # without handling it here ``wait_closed()`` hangs and the
            # session slot leaks until the QUIC idle timeout.
            if (
                event.stream_ended
                and self._accepted_session_id is not None
                and event.stream_id == self._accepted_session_id
            ):
                self._mark_session_lost()

    def _reject(self, stream_id: int, status: bytes, *headers: tuple[bytes, bytes]) -> None:
        """Answer a CONNECT with an error status and close its stream."""
        assert self._h3 is not None
        self._h3.send_headers(stream_id, [(b":status", status), *headers], end_stream=True)
        self.transmit()

    def _handle_headers(self, event: Any) -> None:
        assert self._h3 is not None
        headers = dict(event.headers)
        method = headers.get(b":method", b"").decode("ascii", errors="ignore")
        protocol = headers.get(b":protocol", b"").decode("ascii", errors="ignore")
        path = headers.get(b":path", b"").decode("ascii", errors="ignore")
        try:
            request_path = urlsplit(path).path
        except ValueError:
            self._reject(event.stream_id, b"400")
            return

        if method != "CONNECT" or protocol != "webtransport":
            self._reject(event.stream_id, b"400")
            return

        auth_policy = getattr(self, "_auth_policy", None)
        if auth_policy is not None:
            from easycat._internal.auth import from_h3_headers

            auth_result = auth_policy.authorize(from_h3_headers(event.headers, path))
            if not auth_result.allowed:
                logger.warning(
                    "Rejecting WebTransport CONNECT — bearer authentication %s",
                    auth_result.reason,
                )
                self._reject(event.stream_id, b"401", (b"www-authenticate", b"Bearer"))
                return

        if request_path != self._accept_path:
            self._reject(event.stream_id, b"404")
            return

        if event.stream_ended:
            # A valid WebTransport CONNECT keeps its stream open for the
            # lifetime of the session.  If the HEADERS arrive with
            # END_STREAM set the client has already half-closed the
            # CONNECT stream, and aioquic surfaces that *only* here (no
            # later ``DataReceived`` FIN ever fires for an empty
            # half-closed stream).  Accepting it would create a
            # transport whose ``wait_closed()`` never unblocks until the
            # QUIC idle timeout, pinning a session slot and letting a
            # malformed client exhaust ``max_concurrent_sessions``.
            # Reject before allocating any session resources.
            logger.warning("Rejecting WebTransport CONNECT — HEADERS arrived with END_STREAM")
            self._reject(event.stream_id, b"400")
            return

        if self._wt_transport is not None:
            # Reject additional WT sessions on the same QUIC connection.
            self._reject(event.stream_id, b"409")
            return

        if not self._can_accept():
            # At the concurrent-session cap.  Reject *before* the 200 so
            # the client sees a clean rejection rather than an accepted
            # session that is force-closed a moment later.  No transport
            # is created and ``_on_session`` is not called, so this
            # connection holds no session resources (only QUIC idle
            # timeout bounds it).
            logger.warning("Rejecting WebTransport CONNECT — session cap reached")
            self._reject(event.stream_id, b"503")
            return

        self._h3.send_headers(
            event.stream_id,
            [(b":status", b"200"), (b"sec-webtransport-http3-draft", b"draft02")],
            end_stream=False,
        )
        self.transmit()

        transport = WebTransportConnectionTransport(
            config=self._session_config,
            _h3=self._h3,
            _quic_protocol=self,
            _session_id=event.stream_id,
        )
        self._wt_transport = transport
        self._accepted_session_id = event.stream_id
        self._on_session(transport)

    def connection_lost(self, exc: Exception | None) -> None:
        self._mark_session_lost()
        super().connection_lost(exc)


@functools.cache
def _get_protocol_class() -> type:
    """Combine the session mixin with aioquic's protocol base class.

    The base only exists when the optional ``[webtransport]`` extra is
    installed, so the class is built on first use: importing this module (e.g.
    for the public-API snapshot or unit tests with fake H3 objects) must not
    require aioquic.
    """

    def aioquic(module: str) -> Any:
        return require_module(
            f"aioquic.{module}", extra="webtransport", purpose="WebTransport transport"
        )

    return type(
        "_EasyCatH3Protocol",
        (_H3SessionMixin, aioquic("asyncio.protocol").QuicConnectionProtocol),
        {
            "_h3_connection": aioquic("h3.connection"),
            "_h3_events": aioquic("h3.events"),
            "_quic_events": aioquic("quic.events"),
        },
    )


def _protocol_factory(
    *,
    accept_path: str,
    on_session: Callable[[WebTransportConnectionTransport], None],
    can_accept: Callable[[], bool],
    session_config: WebTransportTransportConfig,
    auth_policy: AuthPolicy | None,
) -> Callable[..., Any]:
    """Build the ``create_protocol`` callable for :func:`aioquic.asyncio.serve`."""

    protocol_cls = _get_protocol_class()

    def factory(*args: Any, **kwargs: Any) -> Any:
        proto = protocol_cls(*args, **kwargs)
        proto._accept_path = accept_path
        proto._on_session = on_session
        proto._can_accept = can_accept
        proto._session_config = session_config
        proto._auth_policy = auth_policy
        return proto

    return factory


def _preflight_aioquic_backpressure_api() -> None:
    """Fail startup when aioquic no longer exposes the bounded-writer probe.

    The probe uses a disposable client-side ``QuicConnection`` to create one
    real stream, then resolves the exact private access path used by live
    WebTransport sessions. No socket is opened and no traffic is sent.
    """
    configuration_module = require_module(
        "aioquic.quic.configuration",
        extra="webtransport",
        purpose="WebTransport transport",
    )
    connection_module = require_module(
        "aioquic.quic.connection",
        extra="webtransport",
        purpose="WebTransport transport",
    )
    try:
        configuration = configuration_module.QuicConfiguration(is_client=True)
        quic = connection_module.QuicConnection(configuration=configuration)
        protocol = _get_protocol_class()(quic)
        stream_id = quic.get_next_available_stream_id()
        quic.send_stream_data(stream_id, b"\0")
        raw_buffer, incompatibility = _read_aioquic_send_buffer(protocol, stream_id)
        if incompatibility is not None:
            _raise_aioquic_backpressure_incompatible(incompatibility)
        if raw_buffer is None:
            _raise_aioquic_backpressure_incompatible(
                "probe stream missing after QuicConnection.send_stream_data"
            )
    except _AioquicBackpressureCompatibilityError:
        raise
    except Exception as exc:  # noqa: BLE001 intentional boundary or best-effort cleanup
        _raise_aioquic_backpressure_incompatible(
            f"compatibility probe raised {type(exc).__name__}"
        )
