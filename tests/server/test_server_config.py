"""The settings objects behind ``app.run("browser")`` and the other servers."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from easycat.errors import EasyConfigError
from easycat.server import (
    BrowserServerConfig,
    TelnyxServerConfig,
    TwilioServerConfig,
    WebSocketServerConfig,
    WebTransportServerConfig,
)
from easycat.transports import ICEServer

EVERY_SERVER = [
    BrowserServerConfig,
    WebSocketServerConfig,
    WebTransportServerConfig,
    TwilioServerConfig,
    TelnyxServerConfig,
]
#: These ask each caller for the token. A carrier signs its requests instead.
TOKEN_SERVERS = EVERY_SERVER[:3]


@pytest.fixture(autouse=True)
def _no_server_settings_in_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("SERVE_TOKEN", "WEBTRANSPORT_CERT", "WEBTRANSPORT_KEY"):
        monkeypatch.delenv(f"EASYCAT_{name}", raising=False)


def _messages(config: Any, kind: str) -> list[str]:
    return [problem.error.message for problem in config.problems() if problem.kind == kind]


# ── Who may connect ───────────────────────────────────────────────────


@pytest.mark.parametrize("config", TOKEN_SERVERS)
@pytest.mark.parametrize("settings", [{}, {"serve_token": "   "}], ids=["no token", "blank token"])
def test_a_public_server_needs_a_token(
    config: Callable[..., Any], settings: dict[str, Any]
) -> None:
    (message,) = _messages(config(host="0.0.0.0", **settings), "unsafe-bind")

    assert "'0.0.0.0'" in message
    assert "Set EASYCAT_SERVE_TOKEN, or pass serve_token=" in message
    assert "unsafe_allow_no_auth=True" in message


@pytest.mark.parametrize("config", TOKEN_SERVERS)
@pytest.mark.parametrize(
    "settings",
    [
        {"host": "127.0.0.1"},
        {"host": "0.0.0.0", "serve_token": "secret"},
        {"host": "0.0.0.0", "unsafe_allow_no_auth": True},
    ],
    ids=["this machine only", "token", "open on purpose"],
)
def test_a_safe_server_has_no_bind_problem(
    config: Callable[..., Any], settings: dict[str, Any]
) -> None:
    assert _messages(config(**settings), "unsafe-bind") == []


@pytest.mark.parametrize("config", TOKEN_SERVERS)
def test_the_token_comes_from_the_environment_when_it_is_not_set(
    config: Callable[..., Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EASYCAT_SERVE_TOKEN", "from-the-environment")

    assert config().token() == "from-the-environment"
    assert config(serve_token="given").token() == "given"
    assert _messages(config(host="0.0.0.0"), "unsafe-bind") == []


@pytest.mark.parametrize("config", TOKEN_SERVERS)
@pytest.mark.parametrize("host", ["127.0.0.1", "0.0.0.0"])
def test_a_token_from_an_example_is_reported(config: Callable[..., Any], host: str) -> None:
    """No caller gets in with it, not even with the right one."""
    (message,) = _messages(config(host=host, serve_token="change-me"), "missing-key")

    assert "still the value from an example" in message


def test_a_blank_or_misspelled_variable_does_not_count_as_a_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EASYCAT_SERVE_TOKEN", "   ")
    monkeypatch.setenv("EASYCAT_SERVER_TOKEN", "wrong variable")

    assert _messages(BrowserServerConfig(host="0.0.0.0"), "unsafe-bind")


@pytest.mark.parametrize("config", EVERY_SERVER)
def test_the_token_stays_out_of_the_repr(config: Callable[..., Any]) -> None:
    assert "secret" not in repr(config(serve_token="secret"))


# ── Values that cannot work ───────────────────────────────────────────


@pytest.mark.parametrize("config", EVERY_SERVER)
@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("port", "8080"),
        ("port", 70_000),
        ("max_sessions", 0),
        ("max_sessions", True),
        ("force_shutdown_timeout_s", float("nan")),
    ],
)
def test_a_wrong_value_is_refused_where_it_is_written(
    config: Callable[..., Any], name: str, value: Any
) -> None:
    with pytest.raises(EasyConfigError, match=rf"{name} must be"):
        config(**{name: value})


def test_a_phone_server_listens_on_two_ports() -> None:
    with pytest.raises(EasyConfigError, match="media_port must be another port than port=8000"):
        TwilioServerConfig(media_port=8000)


@pytest.mark.parametrize("config", EVERY_SERVER)
def test_every_server_takes_as_many_callers(config: Callable[..., Any]) -> None:
    assert config().max_sessions == 64


# ── What the settings reach ───────────────────────────────────────────


def test_the_browser_settings_reach_the_signaling_routes() -> None:
    config = BrowserServerConfig(
        host="127.0.0.2",
        port=9001,
        serve_token="secret",
        allow_query_token=True,
        max_sessions=3,
        cors_allowed_origins=["https://app.example.com"],
        static_dir=None,
    )

    routes = config.signaling_config()

    assert (routes.host, routes.port, routes.max_sessions) == ("127.0.0.2", 9001, 3)
    assert (routes.auth_token, routes.allow_query_token) == ("secret", True)
    assert routes.cors_allowed_origins == ("https://app.example.com",)
    assert routes.static_dir is None


def test_the_browser_server_uses_the_turn_server_from_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TURN_SERVER_URL", "turn:turn.example.com:3478")
    monkeypatch.setenv("TURN_USERNAME", "user")
    monkeypatch.setenv("TURN_CREDENTIAL", "password")
    monkeypatch.setenv("WEBRTC_EXPOSE_ICE_CREDENTIALS", "yes")

    routes = BrowserServerConfig().signaling_config()
    stun, turn = BrowserServerConfig().transport_config().ice_servers

    assert routes.ice_servers == [stun, turn]
    assert routes.expose_ice_credentials is True
    assert stun.urls == ["stun:stun.l.google.com:19302"]
    assert turn == ICEServer("turn:turn.example.com:3478", "user", "password")

    in_code = BrowserServerConfig(ice_servers=[], expose_ice_credentials=False).signaling_config()
    assert (in_code.ice_servers, in_code.expose_ice_credentials) == ([], False)


@pytest.mark.parametrize("typo", ["", "2", "no", "ture"])
def test_only_a_clear_yes_sends_the_turn_password_to_the_page(
    typo: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("WEBRTC_EXPOSE_ICE_CREDENTIALS", typo)
    assert BrowserServerConfig().signaling_config().expose_ice_credentials is False


def test_a_caller_never_carries_the_token_of_the_server() -> None:
    """The settings of one connection end up in a session, and in its debug bundle."""
    for config in TOKEN_SERVERS:
        transport = config(serve_token="secret").transport_config()
        assert getattr(transport, "auth_token", None) is None


def test_the_webtransport_settings_reach_the_listener(tmp_path: Path) -> None:
    config = WebTransportServerConfig(
        host="0.0.0.0",
        port=4444,
        serve_token="secret",
        max_sessions=3,
        certfile=tmp_path / "cert.pem",
        keyfile=tmp_path / "key.pem",
    )

    listener = config.listener_config()

    assert (listener.host, listener.port) == ("0.0.0.0", 4444)
    assert listener.certfile == str(tmp_path / "cert.pem")
    assert listener.auth_token == "secret"
    assert listener.max_concurrent_sessions == 3


def test_webtransport_needs_a_certificate_that_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (message,) = _messages(WebTransportServerConfig(), "settings")
    assert "EASYCAT_WEBTRANSPORT_CERT" in message
    assert "openssl req" in message

    certfile = tmp_path / "cert.pem"
    monkeypatch.setenv("EASYCAT_WEBTRANSPORT_CERT", str(certfile))
    monkeypatch.setenv("EASYCAT_WEBTRANSPORT_KEY", str(certfile))
    assert len(_messages(WebTransportServerConfig(), "settings")) == 2

    certfile.touch()
    assert _messages(WebTransportServerConfig(), "settings") == []


# ── What run() prints ─────────────────────────────────────────────────


def test_the_page_address_is_one_where_a_browser_allows_the_microphone() -> None:
    for host in ("127.0.0.1", "0.0.0.0"):
        config = BrowserServerConfig(host=host, port=9001)
        assert config.ready_message() == "Open http://localhost:9001 in a browser."


@pytest.mark.parametrize("config", TOKEN_SERVERS)
def test_the_ready_message_says_to_send_the_token_without_printing_it(
    config: Callable[..., Any],
) -> None:
    message = config(serve_token="s3+cr et&x").ready_message()

    assert "serve token" in message
    assert "s3+cr" not in message
    assert "s3%2Bcr" not in message
    if config is BrowserServerConfig:
        # The page reads the token from there, so an address without it would not work.
        assert "#token=" in message
