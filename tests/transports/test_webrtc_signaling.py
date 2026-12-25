"""The WebRTC signaling answers that both signaling servers share.

``WebRTCTransport`` and ``WebRTCRoutes`` hold one ``WebRTCSignalingHandlers`` each, so
the header, permission and quota rules are stated once here. The HTTP tests in
``test_webrtc_lifecycle_server.py`` check that the routes are connected to them.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from easycat._internal.auth import BearerTokenAuth
from easycat.transports.webrtc_config import WebRTCTransportConfig
from easycat.transports.webrtc_signaling import WebRTCSignalingHandlers
from easycat.transports.webrtc_stats import WebRTCStatsState

from ._webrtc_fakes import _FakeWeb

_APP = "https://app.example.com"
_OWN = "http://127.0.0.1:8080"


def _request(origin: str | None = None, *, scheme="http", host="127.0.0.1:8080", token=None):
    headers = {}
    if origin is not None:
        headers["Origin"] = origin
    if token is not None:
        headers["Authorization"] = f"Bearer {token}"
    return SimpleNamespace(headers=headers, query={}, scheme=scheme, host=host)


def _handlers(*, token: str | None = None, **config) -> WebRTCSignalingHandlers:
    return WebRTCSignalingHandlers(
        WebRTCTransportConfig(**config),
        web=_FakeWeb,
        auth=BearerTokenAuth(token=token) if token is not None else None,
        stats=WebRTCStatsState(),
    )


@pytest.mark.parametrize(
    ("allowed", "request_", "expected"),
    [
        pytest.param((), _request(), None, id="no-origin"),
        pytest.param((), _request(_OWN), _OWN, id="same-origin"),
        pytest.param((), _request(_APP), None, id="unknown-origin"),
        pytest.param((_APP,), _request(_APP), _APP, id="configured"),
        pytest.param((_APP + "/",), _request(_APP), _APP, id="configured-with-slash"),
        pytest.param((_APP,), _request("https://evil.example.com"), None, id="other-origin"),
        pytest.param((_APP,), _request(_APP + ".evil.example"), None, id="suffix-of-allowed"),
        pytest.param(("*",), _request(_APP), "*", id="wildcard"),
        pytest.param(("*",), _request(), None, id="wildcard-without-origin"),
        pytest.param(_APP, _request(_APP), _APP, id="one-string"),
        pytest.param(_APP, _request("h"), None, id="one-string-is-not-its-letters"),
        pytest.param((), _request("http://None", scheme=None, host=None), None, id="no-host"),
        pytest.param((), _request("://", scheme="", host=""), None, id="empty-host"),
    ],
)
def test_cors_allow_origin(allowed, request_, expected) -> None:
    headers = _handlers(cors_allowed_origins=allowed).cors_headers(request_)

    assert headers.get("Access-Control-Allow-Origin") == expected
    assert set(headers) == (
        {
            "Access-Control-Allow-Origin",
            "Access-Control-Allow-Methods",
            "Access-Control-Allow-Headers",
        }
        if expected
        else set()
    )


@pytest.mark.parametrize(
    ("host", "token", "request_", "expected"),
    [
        pytest.param("127.0.0.1", None, _request(_OWN), True, id="loopback-same-origin"),
        pytest.param("127.0.0.1", None, _request(_APP), False, id="loopback-other-origin"),
        pytest.param("127.0.0.1", None, _request(), False, id="loopback-no-origin"),
        pytest.param(
            "127.0.0.1", None, _request("x", scheme=None, host=None), False, id="no-request-host"
        ),
        pytest.param("0.0.0.0", None, _request(_OWN), False, id="public-without-token"),
        pytest.param("0.0.0.0", "s3cret", _request(token="s3cret"), True, id="public-token"),
        pytest.param("0.0.0.0", "s3cret", _request(token="wrong"), False, id="wrong-token"),
        pytest.param("127.0.0.1", "s3cret", _request(_OWN), False, id="token-beats-loopback"),
    ],
)
def test_stats_write_permission(host, token, request_, expected) -> None:
    handlers = _handlers(token=token, host=host)

    assert handlers.stats_write_permitted(request_) is expected


@pytest.mark.parametrize(
    ("response", "status", "error"),
    [
        (lambda h, r: h.unauthorized_response(r), 401, "Missing or invalid bearer token"),
        (lambda h, r: h.stats_forbidden_response(r), 403, "requires a bearer token"),
        (lambda h, r: h.stats_quota_response(r, "too many"), 429, "too many"),
    ],
    ids=["401", "403", "429"],
)
def test_refusals_are_json_and_readable_across_origins(response, status, error) -> None:
    result = response(_handlers(cors_allowed_origins=(_APP,)), _request(_APP))

    assert result.status == status
    assert result.content_type == "application/json"
    assert error in json.loads(result.text)["error"]
    assert result.headers["Access-Control-Allow-Origin"] == _APP


@pytest.mark.parametrize(
    ("limits", "existing", "writes", "expected"),
    [
        pytest.param({}, "", 0, None, id="below-every-limit"),
        pytest.param(
            {"stats_max_requests_per_minute": 1}, None, 1, "rate limit exceeded", id="rate"
        ),
        # The snapshot below is 19 bytes as a line of JSON.
        pytest.param({"stats_max_file_bytes": 19}, None, 0, None, id="exact-size"),
        pytest.param({"stats_max_file_bytes": 19}, "{}\n", 0, "size limit exceeded", id="size"),
        pytest.param(
            {"stats_max_records": 2}, "{}\n{}\n", 0, "record limit exceeded", id="existing-records"
        ),
        pytest.param({"stats_max_records": 3}, "{}\n{}\n", 0, None, id="existing-below-limit"),
        pytest.param(
            {"stats_max_records": 3}, "{}\n{}\n", 1, "record limit exceeded", id="own-writes-count"
        ),
        pytest.param({"stats_max_records": 0}, None, 0, "record limit exceeded", id="zero"),
        pytest.param(
            {
                "stats_max_records": -1,
                "stats_max_file_bytes": -1,
                "stats_max_requests_per_minute": -1,
            },
            "{}\n",
            5,
            None,
            id="unlimited",
        ),
    ],
)
def test_stats_quota(tmp_path, limits, existing, writes, expected) -> None:
    path = tmp_path / "stats.ndjson"
    if existing is not None:
        path.write_text(existing, encoding="utf-8")
    handlers = _handlers(**limits)
    snapshot = {"client_id": "c"}
    for _ in range(writes):
        assert handlers.stats_quota_error(path, snapshot) is None
        handlers.record_stats_write()

    error = handlers.stats_quota_error(path, snapshot)

    if expected is None:
        assert error is None
    else:
        assert error is not None and expected in error


def test_stats_rate_limit_looks_back_one_minute(tmp_path, monkeypatch) -> None:
    clock = SimpleNamespace(now=1000.0)
    monkeypatch.setattr(
        "easycat.transports.webrtc_signaling.time", SimpleNamespace(monotonic=lambda: clock.now)
    )
    handlers = _handlers(stats_max_requests_per_minute=1)
    handlers.record_stats_write()

    clock.now += 59.0
    assert handlers.stats_quota_error(tmp_path / "stats.ndjson", {}) is not None
    clock.now += 2.0
    assert handlers.stats_quota_error(tmp_path / "stats.ndjson", {}) is None


def test_stats_record_count_restarts_when_the_file_is_removed(tmp_path) -> None:
    path = tmp_path / "stats.ndjson"
    path.write_text("{}\n", encoding="utf-8")
    handlers = _handlers(stats_max_records=1)
    assert handlers.stats_quota_error(path, {}) is not None

    path.unlink()

    assert handlers.stats_quota_error(path, {}) is None
