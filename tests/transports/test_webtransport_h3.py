"""One client connects over HTTP/3: which sessions it gets, and how they end."""

from __future__ import annotations

from typing import Any

import pytest

from easycat._internal.auth import AuthPolicy, BearerTokenAuth, LocalPagesAuth
from easycat.transports._webtransport_h3 import _get_protocol_class
from easycat.transports.webtransport import WebTransportTransportConfig

from ._webtransport_helpers import _aioquic_available


@pytest.mark.skipif(
    not _aioquic_available(),
    reason="aioquic not installed ([webtransport] extra)",
)
def test_protocol_rejects_stream_data_for_other_session() -> None:
    """A stream can name a session that the server refused."""
    from aioquic.h3.events import WebTransportStreamDataReceived

    class _Recorder:
        def __init__(self) -> None:
            self.fed: list[tuple[int, bytes, bool]] = []

        def _feed_stream_data(self, stream_id: int, data: bytes, ended: bool) -> None:
            self.fed.append((stream_id, data, ended))

    cls = _get_protocol_class()
    proto = cls.__new__(cls)  # skip QUIC-bound __init__
    proto._h3 = object()  # only asserted non-None
    rec = _Recorder()
    proto._wt_transport = rec  # type: ignore[assignment]
    proto._accepted_session_id = 5

    proto._handle_h3_event(
        WebTransportStreamDataReceived(data=b"hi", stream_id=8, stream_ended=False, session_id=5)
    )
    proto._handle_h3_event(
        WebTransportStreamDataReceived(data=b"x", stream_id=12, stream_ended=False, session_id=9)
    )
    # Only the matching-session frame was dispatched.
    assert rec.fed == [(8, b"hi", False)]


class _LostRecorder:
    """Stand-in transport that records ``_mark_connection_lost`` calls."""

    def __init__(self) -> None:
        self.lost_calls = 0

    def _mark_connection_lost(self) -> None:
        self.lost_calls += 1


@pytest.mark.skipif(
    not _aioquic_available(),
    reason="aioquic not installed ([webtransport] extra)",
)
def test_quic_connection_terminated_marks_session_lost() -> None:
    """asyncio's ``connection_lost()`` is not called for one connection of many."""
    from aioquic.quic.events import ConnectionTerminated

    cls = _get_protocol_class()
    proto = cls.__new__(cls)  # skip QUIC-bound __init__
    rec = _LostRecorder()
    proto._wt_transport = rec  # type: ignore[assignment]

    proto.quic_event_received(
        ConnectionTerminated(error_code=0, frame_type=None, reason_phrase="bye")
    )
    assert rec.lost_calls == 1


@pytest.mark.skipif(
    not _aioquic_available(),
    reason="aioquic not installed ([webtransport] extra)",
)
def test_connect_stream_fin_marks_session_lost() -> None:
    """This is all that ``transport.close()`` in a browser sends."""
    from aioquic.h3.events import DataReceived

    cls = _get_protocol_class()
    proto = cls.__new__(cls)  # skip QUIC-bound __init__
    proto._h3 = object()  # only asserted non-None
    rec = _LostRecorder()
    proto._wt_transport = rec  # type: ignore[assignment]
    proto._accepted_session_id = 5

    # FIN on an unrelated stream id → not our session.
    proto._handle_h3_event(DataReceived(data=b"", stream_id=9, stream_ended=True))
    # Non-final data on the CONNECT stream → session still open.
    proto._handle_h3_event(DataReceived(data=b"x", stream_id=5, stream_ended=False))
    assert rec.lost_calls == 0

    # Lone FIN on the accepted CONNECT/session stream → session closed.
    proto._handle_h3_event(DataReceived(data=b"", stream_id=5, stream_ended=True))
    assert rec.lost_calls == 1


@pytest.mark.skipif(
    not _aioquic_available(),
    reason="aioquic not installed ([webtransport] extra)",
)
def test_termination_paths_are_noop_without_accepted_session() -> None:
    """Termination events for a connection that never had an accepted session
    (e.g. a CONNECT rejected with 503) must be safe no-ops."""
    from aioquic.h3.events import DataReceived
    from aioquic.quic.events import ConnectionTerminated

    cls = _get_protocol_class()
    proto = cls.__new__(cls)  # skip QUIC-bound __init__
    proto._h3 = object()
    proto._wt_transport = None
    proto._accepted_session_id = None

    proto.quic_event_received(
        ConnectionTerminated(error_code=0, frame_type=None, reason_phrase="")
    )
    proto._handle_h3_event(DataReceived(data=b"", stream_id=7, stream_ended=True))


class _RecordingH3:
    """Records ``send_headers`` so accept/reject decisions can be asserted."""

    def __init__(self) -> None:
        self.sent: list[tuple[int, list[tuple[bytes, bytes]], bool]] = []

    def send_headers(
        self, stream_id: int, headers: list[tuple[bytes, bytes]], end_stream: bool = False
    ) -> None:
        self.sent.append((stream_id, headers, end_stream))


def _connect_protocol(auth_policy: AuthPolicy | None) -> tuple[Any, _RecordingH3, list[Any]]:
    cls = _get_protocol_class()
    proto = cls.__new__(cls)  # skip QUIC-bound __init__
    h3 = _RecordingH3()
    proto._h3 = h3  # type: ignore[assignment]
    proto._accept_path = "/easycat"
    proto._wt_transport = None
    proto._accepted_session_id = None
    on_session_calls: list[Any] = []
    proto._on_session = on_session_calls.append
    proto._can_accept = lambda: True
    proto._session_config = WebTransportTransportConfig()
    proto._auth_policy = auth_policy
    proto.transmit = lambda: None  # type: ignore[method-assign]
    return proto, h3, on_session_calls


@pytest.mark.skipif(
    not _aioquic_available(),
    reason="aioquic not installed ([webtransport] extra)",
)
@pytest.mark.parametrize(
    "authorization",
    [None, b"Bearer wrong"],
)
def test_connect_bearer_auth_rejects_missing_or_invalid_token(
    authorization: bytes | None,
) -> None:
    from aioquic.h3.events import HeadersReceived

    proto, h3, on_session_calls = _connect_protocol(BearerTokenAuth(token="sekrit"))
    headers = [
        (b":method", b"CONNECT"),
        (b":protocol", b"webtransport"),
        (b":path", b"/easycat"),
    ]
    if authorization is not None:
        headers.append((b"authorization", authorization))

    proto._handle_h3_event(HeadersReceived(headers=headers, stream_id=0, stream_ended=False))

    assert proto._wt_transport is None
    assert on_session_calls == []
    assert dict(h3.sent[0][1]).get(b":status") == b"401"
    assert dict(h3.sent[0][1]).get(b"www-authenticate") == b"Bearer"
    assert h3.sent[0][2] is True


@pytest.mark.skipif(
    not _aioquic_available(),
    reason="aioquic not installed ([webtransport] extra)",
)
def test_a_connect_from_a_page_of_another_site_is_refused_without_a_token() -> None:
    from aioquic.h3.events import HeadersReceived

    proto, h3, on_session_calls = _connect_protocol(LocalPagesAuth())
    headers = [
        (b":method", b"CONNECT"),
        (b":protocol", b"webtransport"),
        (b":path", b"/easycat"),
        (b"origin", b"https://evil.example.com"),
    ]

    proto._handle_h3_event(HeadersReceived(headers=headers, stream_id=0, stream_ended=False))

    assert on_session_calls == []
    assert h3.sent == [(0, [(b":status", b"403")], True)]


@pytest.mark.skipif(
    not _aioquic_available(),
    reason="aioquic not installed ([webtransport] extra)",
)
def test_connect_bearer_auth_accepts_correct_header() -> None:
    from aioquic.h3.events import HeadersReceived

    proto, h3, on_session_calls = _connect_protocol(BearerTokenAuth(token="sekrit"))
    proto._handle_h3_event(
        HeadersReceived(
            headers=[
                (b":method", b"CONNECT"),
                (b":protocol", b"webtransport"),
                (b":path", b"/easycat"),
                (b"authorization", b"Bearer sekrit"),
            ],
            stream_id=0,
            stream_ended=False,
        )
    )

    assert proto._wt_transport is not None
    assert len(on_session_calls) == 1
    assert dict(h3.sent[0][1]).get(b":status") == b"200"


@pytest.mark.skipif(
    not _aioquic_available(),
    reason="aioquic not installed ([webtransport] extra)",
)
@pytest.mark.parametrize(
    ("allow_query_token", "expected_status"),
    [(False, b"401"), (True, b"200")],
)
def test_connect_query_token_requires_explicit_opt_in(
    allow_query_token: bool,
    expected_status: bytes,
) -> None:
    from aioquic.h3.events import HeadersReceived

    proto, h3, on_session_calls = _connect_protocol(
        BearerTokenAuth(token="sekrit", allow_query_token=allow_query_token)
    )
    proto._handle_h3_event(
        HeadersReceived(
            headers=[
                (b":method", b"CONNECT"),
                (b":protocol", b"webtransport"),
                (b":path", b"/easycat?token=sekrit"),
            ],
            stream_id=0,
            stream_ended=False,
        )
    )

    assert dict(h3.sent[0][1]).get(b":status") == expected_status
    assert len(on_session_calls) == (1 if allow_query_token else 0)


@pytest.mark.skipif(
    not _aioquic_available(),
    reason="aioquic not installed ([webtransport] extra)",
)
def test_connect_malformed_path_is_rejected_without_protocol_crash() -> None:
    from aioquic.h3.events import HeadersReceived

    proto, h3, on_session_calls = _connect_protocol(None)
    proto._handle_h3_event(
        HeadersReceived(
            headers=[
                (b":method", b"CONNECT"),
                (b":protocol", b"webtransport"),
                (b":path", b"//[malformed"),
            ],
            stream_id=0,
            stream_ended=False,
        )
    )

    assert dict(h3.sent[0][1]).get(b":status") == b"400"
    assert on_session_calls == []


@pytest.mark.skipif(
    not _aioquic_available(),
    reason="aioquic not installed ([webtransport] extra)",
)
def test_connect_with_end_stream_is_rejected_without_session() -> None:
    """The end of this stream is reported only here, so the session would never end."""
    from aioquic.h3.events import HeadersReceived

    cls = _get_protocol_class()
    proto = cls.__new__(cls)  # skip QUIC-bound __init__
    h3 = _RecordingH3()
    proto._h3 = h3  # type: ignore[assignment]
    proto._accept_path = "/easycat"
    proto._wt_transport = None
    proto._accepted_session_id = None
    on_session_calls: list[Any] = []
    proto._on_session = on_session_calls.append
    proto._can_accept = lambda: True
    proto.transmit = lambda: None  # type: ignore[method-assign]

    proto._handle_h3_event(
        HeadersReceived(
            headers=[
                (b":method", b"CONNECT"),
                (b":protocol", b"webtransport"),
                (b":path", b"/easycat"),
            ],
            stream_id=0,
            stream_ended=True,
        )
    )

    assert proto._wt_transport is None
    assert on_session_calls == []  # handler never invoked
    assert len(h3.sent) == 1
    sid, hdrs, end = h3.sent[0]
    assert sid == 0
    assert dict(hdrs).get(b":status") == b"400"
    assert end is True


@pytest.mark.skipif(
    not _aioquic_available(),
    reason="aioquic not installed ([webtransport] extra)",
)
def test_connect_without_end_stream_is_accepted() -> None:
    """Sanity counterpart: a well-formed CONNECT (HEADERS without END_STREAM)
    is accepted with a 200 and creates the per-session transport.
    """
    from aioquic.h3.events import HeadersReceived

    cls = _get_protocol_class()
    proto = cls.__new__(cls)  # skip QUIC-bound __init__
    h3 = _RecordingH3()
    proto._h3 = h3  # type: ignore[assignment]
    proto._accept_path = "/easycat"
    proto._wt_transport = None
    proto._accepted_session_id = None
    on_session_calls: list[Any] = []
    proto._on_session = on_session_calls.append
    proto._can_accept = lambda: True
    proto._session_config = WebTransportTransportConfig()
    proto.transmit = lambda: None  # type: ignore[method-assign]

    proto._handle_h3_event(
        HeadersReceived(
            headers=[
                (b":method", b"CONNECT"),
                (b":protocol", b"webtransport"),
                (b":path", b"/easycat"),
            ],
            stream_id=0,
            stream_ended=False,
        )
    )

    assert proto._wt_transport is not None
    assert len(on_session_calls) == 1
    _sid, hdrs, end = h3.sent[0]
    assert dict(hdrs).get(b":status") == b"200"
    assert end is False
