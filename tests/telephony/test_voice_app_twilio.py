"""Twilio-mode delegation, TwiML/token lifecycle, and media lifecycle.

All tests are offline: the server helper is monkeypatched (or driven with fakes)
so no real socket is opened, and ``per_session`` returns a fake session in the
media-lifecycle tests. The TwiML/token path exercises the real
:class:`TwilioStreamTokenStore` and :func:`twiml_connect_stream`.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

import easycat.telephony._voice_server as voice_server_module
import easycat.telephony.twilio_server as server_module
from easycat.app import VoiceApp
from easycat.errors import EasyCatError
from easycat.server import CapacityGate
from easycat.server.health import OperationalEndpoints
from easycat.telephony import twilio_stream_parameters_from_form
from easycat.telephony.twilio_server import (
    TwilioServerConfig,
)
from easycat.transports import TwilioStreamTokenStore
from easycat.transports.limits import MAX_WEBSOCKET_MESSAGE_BYTES
from easycat.transports.twilio import (
    TWILIO_STREAM_TOKEN_PARAMETER,
    twiml_connect_stream,
)
from tests.telephony._voice_server_harness import (
    BotAgent,
    FakeAiohttpWeb,
    FakeMediaServer,
    ServerHarness,
    capture_serve,
    install_every_extra,
)


@pytest.fixture(autouse=True)
def _openai_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide a placeholder key so that an app passes its check."""
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")


@pytest.fixture(autouse=True)
def _every_extra_is_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests replace aiohttp with a fake, so they run without the extra too."""
    install_every_extra(monkeypatch)


@pytest.fixture(autouse=True)
def _clear_twilio_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep env convenience fallbacks from leaking between tests."""
    monkeypatch.delenv("TWILIO_STREAM_URL", raising=False)
    monkeypatch.delenv("TWILIO_STREAM_TOKEN_SECRET", raising=False)
    monkeypatch.delenv("TWILIO_AUTH_TOKEN", raising=False)
    monkeypatch.delenv("TRUST_PROXY_HEADERS", raising=False)
    monkeypatch.delenv("TWILIO_START_TIMEOUT_S", raising=False)
    monkeypatch.delenv("TWILIO_DRAIN_TIMEOUT_S", raising=False)
    monkeypatch.delenv("TWILIO_FORCE_SHUTDOWN_TIMEOUT_S", raising=False)
    monkeypatch.delenv("TWILIO_PUBLIC_TWIML_URL", raising=False)


class _FakeTwilioTransport:
    """Concrete-enough stand-in for ``TwilioConnectionTransport``."""

    def __init__(self, ws: Any = None, *, config: Any = None) -> None:
        self.ws = ws
        self.config = config

    async def wait_for_start(self, *, timeout_s: float | None = None) -> bool:
        assert timeout_s is not None and timeout_s > 0
        events = getattr(self.ws, "_events", None)
        if events is not None:
            events.append("wait_for_start")
        return bool(getattr(self.ws, "start_ok", True))

    async def disconnect(self) -> None:
        events = getattr(self.ws, "_events", None)
        if events is not None:
            events.append("disconnect")


# ── Delegation: run('twilio') ────────────────────────────────────────


def _harness(monkeypatch: pytest.MonkeyPatch) -> ServerHarness:
    return ServerHarness(monkeypatch, server_module)


async def _serve(config: TwilioServerConfig) -> None:
    await server_module.serve(VoiceApp(BotAgent), config, stop=asyncio.Event())


@pytest.fixture
def captured_twilio(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    return capture_serve(monkeypatch, server_module)


def test_twilio_run_delegates_to_the_server(captured_twilio: dict[str, Any]) -> None:
    VoiceApp(BotAgent).run(
        "twilio",
        stream_url="wss://example/media",
        twilio_auth_token="tok",
        media_port=9100,
        port=9200,
    )
    assert captured_twilio["app"].agent is BotAgent
    config = captured_twilio["config"]
    assert isinstance(config, TwilioServerConfig)
    assert config.stream_url == "wss://example/media"
    assert config.media_port == 9100
    assert config.port == 9200


def test_twilio_max_sessions_reaches_the_server(captured_twilio: dict[str, Any]) -> None:
    VoiceApp(BotAgent).run(
        "twilio", stream_url="wss://example/media", twilio_auth_token="tok", max_sessions=7
    )
    assert captured_twilio["config"].max_sessions == 7


def test_twilio_stream_url_from_env(
    monkeypatch: pytest.MonkeyPatch, captured_twilio: dict[str, Any]
) -> None:
    monkeypatch.setenv("TWILIO_STREAM_URL", "wss://env/media")
    monkeypatch.setenv("TWILIO_STREAM_TOKEN_SECRET", "env-secret")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "tok")
    VoiceApp(BotAgent).run("twilio")
    config = captured_twilio["config"]
    assert config.stream_url == "wss://env/media"
    assert config.stream_token_secret == "env-secret"


def test_server_config_defaults_match_spec() -> None:
    config = TwilioServerConfig()
    assert config.host == "0.0.0.0"
    assert config.media_port == 8766
    assert config.port == 8000
    assert config.stream_url is None
    assert config.stream_token_secret is None
    assert config.twilio_auth_token is None
    assert config.trust_proxy_headers is False
    assert config.unsafe_allow_unsigned_webhooks is False
    assert config.max_sessions == 64


# ── Missing telephony extra ───────────────────────────────────────────


@pytest.mark.parametrize("start", ["serve", "run"])
def test_a_missing_extra_is_named(monkeypatch: pytest.MonkeyPatch, start: str) -> None:
    monkeypatch.setattr(voice_server_module, "is_installed", lambda _name: False)
    config = TwilioServerConfig(stream_url="wss://example/media", twilio_auth_token="tok")

    with pytest.raises(EasyCatError, match=r"easycat\[twilio[],]"):
        if start == "run":
            VoiceApp(BotAgent).run(config)
        else:
            asyncio.run(_serve(config))


# ── Settings that would stop the server ───────────────────────────────


@pytest.mark.parametrize("start", ["serve", "run"])
def test_a_missing_stream_url_is_named(start: str) -> None:
    config = TwilioServerConfig(twilio_auth_token="tok")

    with pytest.raises(ValueError, match="Set TWILIO_STREAM_URL, or pass stream_url="):
        if start == "run":
            VoiceApp(BotAgent).run(config)
        else:
            asyncio.run(_serve(config))


def test_a_stream_url_that_is_not_a_websocket_address_is_refused() -> None:
    config = TwilioServerConfig(stream_url="https://example/media", twilio_auth_token="tok")

    with pytest.raises(ValueError, match="stream_url has to start with wss://"):
        asyncio.run(_serve(config))


@pytest.mark.parametrize("start_timeout_s", [float("nan"), float("inf")])
def test_nonfinite_start_timeout_raises_value_error(start_timeout_s: float) -> None:
    with pytest.raises(ValueError, match="start_timeout_s"):
        TwilioServerConfig(start_timeout_s=start_timeout_s)


@pytest.mark.parametrize("field", ["drain_timeout_s", "force_shutdown_timeout_s"])
@pytest.mark.parametrize("bad_value", [float("nan"), float("inf"), -1.0])
def test_invalid_shutdown_timeouts_fail_before_serving(field: str, bad_value: float) -> None:
    """Otherwise the bad value is only rejected inside ``runtime.drain`` at shutdown.

    By then the listeners have served calls, and no live session has been stopped.
    """
    with pytest.raises(ValueError, match=field):
        TwilioServerConfig(**{field: bad_value})


# ── media listener cleanup on HTTP startup failure ────────────────────


def test_media_listener_closed_when_http_startup_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If TwiML HTTP setup fails (e.g. port already in use), the already-
    bound media WebSocket listener must be closed (and the runner cleaned up)
    instead of leaking the media port."""
    web = FakeAiohttpWeb()
    media_server = FakeMediaServer()

    # Simulate ``port`` already in use: TCPSite.start raises after the
    # media listener is already bound.
    async def _boom(self: Any) -> None:
        raise OSError("address already in use")

    monkeypatch.setattr(web.TCPSite, "start", _boom)

    async def _fake_serve_ws(handler: Any, host: str, port: int, **_: Any) -> FakeMediaServer:
        return media_server

    monkeypatch.setattr(server_module, "require_module", lambda *a, **k: web)
    monkeypatch.setattr(voice_server_module.websockets, "serve", _fake_serve_ws)

    config = TwilioServerConfig(stream_url="wss://example/media", twilio_auth_token="tok")

    with pytest.raises(OSError, match="address already in use"):
        asyncio.run(_serve(config))

    assert media_server.closed is True
    assert web.runner_cleaned is True


def test_http_startup_failure_cleans_runner_when_media_close_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The original HTTP startup error survives an independent media cleanup error."""
    web = FakeAiohttpWeb()
    media_server = FakeMediaServer()

    async def fail_site_start(_self: Any) -> None:
        raise OSError("address already in use")

    def fail_media_close(_self: Any, *, close_connections: bool = True) -> None:
        raise RuntimeError("media listener close failed")

    async def fake_serve_ws(handler: Any, host: str, port: int, **_: Any) -> FakeMediaServer:
        return media_server

    monkeypatch.setattr(web.TCPSite, "start", fail_site_start)
    monkeypatch.setattr(FakeMediaServer, "close", fail_media_close)
    monkeypatch.setattr(server_module, "require_module", lambda *a, **k: web)
    monkeypatch.setattr(voice_server_module.websockets, "serve", fake_serve_ws)
    config = TwilioServerConfig(stream_url="wss://example/media", twilio_auth_token="tok")

    with pytest.raises(OSError, match="address already in use"):
        asyncio.run(_serve(config))

    assert web.runner_cleaned is True


@pytest.mark.asyncio
async def test_cancelled_http_cleanup_still_waits_for_media_listener() -> None:
    web = FakeAiohttpWeb()
    cleanup_started = asyncio.Event()

    async def fail_site_start(_self: Any) -> None:
        raise OSError("address already in use")

    async def block_runner_cleanup(_self: Any) -> None:
        cleanup_started.set()
        await asyncio.Event().wait()

    class _RecordingMediaServer(FakeMediaServer):
        def __init__(self) -> None:
            super().__init__()
            self.waited = False

        async def wait_closed(self) -> None:
            self.waited = True

    web.TCPSite.start = fail_site_start
    web.AppRunner.cleanup = block_runner_cleanup
    media_server = _RecordingMediaServer()
    config = TwilioServerConfig(stream_url="wss://example/media")

    starting = asyncio.create_task(
        voice_server_module.start_webhook_listener(
            carrier="Twilio",
            config=config,
            web=web,
            webhook_path="/twiml",
            handle_webhook=lambda _request: None,
            media_server=media_server,
            endpoints=OperationalEndpoints(CapacityGate(1), auth=None),
        )
    )
    await cleanup_started.wait()
    starting.cancel()

    with pytest.raises(asyncio.CancelledError):
        await starting

    assert media_server.closed is True
    assert media_server.waited is True


def test_the_running_server_says_where_it_listens() -> None:
    config = TwilioServerConfig(
        host="127.0.0.1", stream_url="wss://example/media", twilio_auth_token="tw-secret"
    )

    message = config.ready_message()

    assert "Twilio webhook: http://127.0.0.1:8000/twiml" in message
    assert "Call audio: ws://127.0.0.1:8766" in message
    assert "wss://example/media" in message
    assert "tw-secret" not in message


def test_media_listener_bounds_messages_and_disables_compression(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Twilio listener bounds messages and disables permessage-deflate.

    permessage-deflate must stay off for the raw μ-law media stream; the listener
    otherwise inherits the library default and fragments/buffers the audio frames.
    """
    harness = _harness(monkeypatch)
    config = TwilioServerConfig(stream_url="wss://example/media", twilio_auth_token="tok")

    async def body(_h: ServerHarness) -> None:
        pass

    asyncio.run(harness.run(config, body))

    assert harness.serve_kwargs.get("compression", "MISSING") is None
    assert harness.serve_kwargs["max_size"] == MAX_WEBSOCKET_MESSAGE_BYTES
    assert callable(harness.serve_kwargs.get("process_request"))


def test_twilio_drains_media_sessions_after_http_listener_stop_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    harness = _harness(monkeypatch)
    drained = False

    async def fail_site_stop(_self: Any) -> None:
        raise RuntimeError("HTTP listener stop failed")

    async def record_drain(
        _self: Any,
        _media_server: Any,
        *,
        drain_timeout_s: float,
        force_timeout_s: float,
    ) -> None:
        nonlocal drained
        assert drain_timeout_s >= 0
        assert force_timeout_s >= 0
        drained = True

    monkeypatch.setattr(harness.web.TCPSite, "stop", fail_site_stop)
    monkeypatch.setattr(voice_server_module.WebSocketSessionRuntime, "drain", record_drain)
    config = TwilioServerConfig(
        stream_url="wss://example/media",
        unsafe_allow_unsigned_webhooks=True,
    )

    async def run() -> None:
        task = asyncio.create_task(harness.serve(config))
        await harness.started.wait()
        harness.shutdown.set()
        with pytest.raises(RuntimeError, match="HTTP listener stop failed"):
            await task

    asyncio.run(run())

    assert drained is True
    assert harness.web.runner_cleaned is True


def test_twilio_shutdown_preserves_cancellation_during_media_drain(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A prior listener error must not turn a later cancellation into that error."""
    harness = _harness(monkeypatch)
    drain_entered = asyncio.Event()
    never_finishes = asyncio.Event()

    async def fail_site_stop(_self: Any) -> None:
        raise RuntimeError("HTTP listener stop failed")

    async def block_drain(
        _self: Any,
        _media_server: Any,
        *,
        drain_timeout_s: float,
        force_timeout_s: float,
    ) -> None:
        assert drain_timeout_s >= 0
        assert force_timeout_s >= 0
        drain_entered.set()
        await never_finishes.wait()

    monkeypatch.setattr(harness.web.TCPSite, "stop", fail_site_stop)
    monkeypatch.setattr(voice_server_module.WebSocketSessionRuntime, "drain", block_drain)
    config = TwilioServerConfig(
        stream_url="wss://example/media",
        unsafe_allow_unsigned_webhooks=True,
    )

    async def run() -> None:
        task = asyncio.create_task(harness.serve(config))
        await harness.started.wait()
        harness.shutdown.set()
        await drain_entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())

    assert harness.web.runner_cleaned is True


def test_twilio_shutdown_preserves_cancellation_during_http_listener_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cancellation from listener cleanup outranks an earlier close failure."""
    harness = _harness(monkeypatch)
    site_stop_entered = asyncio.Event()
    never_finishes = asyncio.Event()
    drained = False

    def fail_start_draining(_self: Any, _media_server: Any) -> None:
        raise RuntimeError("media listener close failed")

    async def block_site_stop(_self: Any) -> None:
        site_stop_entered.set()
        await never_finishes.wait()

    async def record_drain(
        _self: Any,
        _media_server: Any,
        *,
        drain_timeout_s: float,
        force_timeout_s: float,
    ) -> None:
        nonlocal drained
        assert drain_timeout_s >= 0
        assert force_timeout_s >= 0
        drained = True

    monkeypatch.setattr(
        voice_server_module.WebSocketSessionRuntime, "start_draining", fail_start_draining
    )
    monkeypatch.setattr(harness.web.TCPSite, "stop", block_site_stop)
    monkeypatch.setattr(voice_server_module.WebSocketSessionRuntime, "drain", record_drain)
    config = TwilioServerConfig(
        stream_url="wss://example/media",
        unsafe_allow_unsigned_webhooks=True,
    )

    async def run() -> None:
        task = asyncio.create_task(harness.serve(config))
        await harness.started.wait()
        harness.shutdown.set()
        await site_stop_entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(run())

    assert drained is True
    assert harness.web.runner_cleaned is True


def test_twilio_drains_sessions_after_media_listener_close_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A media-listener close failure cannot skip TwiML cleanup or the drain."""
    harness = _harness(monkeypatch)
    drained = False

    def fail_media_close(_self: Any, *, close_connections: bool = True) -> None:
        raise RuntimeError("media listener close failed")

    async def record_drain(
        _self: Any,
        _media_server: Any,
        *,
        drain_timeout_s: float,
        force_timeout_s: float,
    ) -> None:
        nonlocal drained
        assert drain_timeout_s >= 0
        assert force_timeout_s >= 0
        drained = True

    monkeypatch.setattr(FakeMediaServer, "close", fail_media_close)
    monkeypatch.setattr(voice_server_module.WebSocketSessionRuntime, "drain", record_drain)
    config = TwilioServerConfig(
        stream_url="wss://example/media",
        unsafe_allow_unsigned_webhooks=True,
    )

    async def run() -> None:
        task = asyncio.create_task(harness.serve(config))
        await harness.started.wait()
        harness.shutdown.set()
        with pytest.raises(RuntimeError, match="media listener close failed"):
            await task

    asyncio.run(run())

    assert drained is True
    assert harness.web.site_stopped is True
    assert harness.web.runner_cleaned is True


def test_twilio_shutdown_preserves_drain_cancellation_after_listener_error() -> None:
    async def run() -> None:
        class _Runtime:
            def start_draining(self, _server: object) -> None:
                pass

            async def drain(self, *_args: object, **_kwargs: object) -> None:
                raise asyncio.CancelledError

        site = type(
            "_Site",
            (),
            {"stop": lambda _self: _raise_async(RuntimeError("listener failed"))},
        )()
        runner = type("_Runner", (), {"cleanup": lambda _self: _return_async()})()

        with pytest.raises(asyncio.CancelledError):
            await voice_server_module.shutdown_voice_app(
                carrier="Twilio",
                runtime=_Runtime(),
                media_server=object(),
                site=site,
                runner=runner,
                config=TwilioServerConfig(
                    stream_url="wss://example/media",
                    unsafe_allow_unsigned_webhooks=True,
                ),
            )

    async def _raise_async(exc: BaseException) -> None:
        raise exc

    async def _return_async() -> None:
        return None

    asyncio.run(run())


# ── session('twilio') still raises ────────────────────────────────────


def test_session_twilio_raises() -> None:
    app = VoiceApp(BotAgent)
    with pytest.raises(ValueError):
        app.session("twilio")


# ── TwiML / token lifecycle (real store + real TwiML) ─────────────────


def test_twiml_handler_embeds_consumable_stream_token() -> None:
    """The /twiml handler returns XML embedding a token the same store accepts
    exactly once; replay and forged tokens are rejected."""
    store = TwilioStreamTokenStore("secret")
    token = store.issue()
    form_items = [
        ("From", "+15551234567"),
        ("To", "+15557654321"),
        ("Direction", "inbound"),
    ]

    xml = twiml_connect_stream(
        "wss://example/media",
        parameters=twilio_stream_parameters_from_form(form_items),
        stream_token=token,
    )

    assert xml.startswith('<?xml version="1.0"')
    assert "<Connect>" in xml
    assert "wss://example/media" in xml
    assert TWILIO_STREAM_TOKEN_PARAMETER in xml
    assert token in xml
    assert 'name="From" value="+15551234567"' in xml

    # The embedded token is consumed exactly once; replay and forgery fail.
    assert store.consume(token) is True
    assert store.consume(token) is False
    assert store.consume("forged.999999.sig") is False


class _FakeTwimlRequest:
    def __init__(
        self,
        form: dict[str, str],
        *,
        headers: dict[str, str] | None = None,
        path_qs: str = "/twiml",
        scheme: str = "https",
    ) -> None:
        self._form = form
        self.headers = headers or {}
        self.path_qs = path_qs
        self.raw_path = path_qs
        self.scheme = scheme

    async def post(self) -> dict[str, str]:
        return self._form


def test_twiml_handler_returns_application_xml(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drive the helper, capture the /twiml aiohttp handler, and run it against a
    fake request, asserting the XML response and listener teardown."""
    harness = _harness(monkeypatch)
    result: dict[str, Any] = {}

    async def _body(h: ServerHarness) -> None:
        handler = h.web.routes["/twiml"]
        request = _FakeTwimlRequest(
            {"CallSid": "CA1", "From": "+15551234567", "Direction": "inbound"}
        )
        result["response"] = await handler(request)

    # No auth_token: the unsigned-webhook escape hatch keeps the listener open so
    # this test stays focused on the XML/token response shape.
    config = TwilioServerConfig(
        stream_url="wss://example/media", unsafe_allow_unsigned_webhooks=True
    )
    asyncio.run(harness.run(config, _body))

    response = result["response"]
    assert response.content_type == "application/xml"
    assert "<Connect>" in response.text
    assert "wss://example/media" in response.text
    assert TWILIO_STREAM_TOKEN_PARAMETER in response.text
    # Shutdown tore down both listeners.
    assert harness.media_server.closed is True
    assert harness.web.site_stopped is True
    assert harness.web.runner_cleaned is True


# ── Webhook authentication (signature validation before token minting) ─


def test_serve_requires_auth_token_for_webhook(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without auth_token (and without the escape hatch), the helper refuses to
    serve so an unauthenticated POST /twiml cannot mint a stream token."""
    # Get past the telephony-extra gate; the auth check follows immediately.
    monkeypatch.setattr(server_module, "require_module", lambda *a, **k: object())
    config = TwilioServerConfig(stream_url="wss://example/media")
    with pytest.raises(ValueError) as exc:
        asyncio.run(_serve(config))
    message = str(exc.value)
    assert "auth_token" in message
    assert "unsafe_allow_unsigned_webhooks" in message


def test_run_twilio_requires_auth_token(monkeypatch: pytest.MonkeyPatch) -> None:
    """``run('twilio')`` surfaces the missing-auth_token guard from the helper."""
    monkeypatch.setattr(server_module, "require_module", lambda *a, **k: object())
    with pytest.raises(ValueError) as exc:
        VoiceApp(BotAgent).run("twilio", stream_url="wss://example/media")
    assert "auth_token" in str(exc.value)


def test_twilio_auth_token_from_env(
    monkeypatch: pytest.MonkeyPatch, captured_twilio: dict[str, Any]
) -> None:
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "twilio-secret")
    VoiceApp(BotAgent).run("twilio", stream_url="wss://example/media")
    assert captured_twilio["config"].twilio_auth_token == "twilio-secret"


def test_twiml_handler_validates_signature(monkeypatch: pytest.MonkeyPatch) -> None:
    """With auth_token set, POST /twiml mints a token only for a valid Twilio
    signature; a bad or missing signature is rejected with 403 before any token
    is issued."""
    from easycat.telephony.twiml import compute_twilio_webhook_signature

    harness = _harness(monkeypatch)
    result: dict[str, Any] = {}
    form = {"CallSid": "CA1", "From": "+15551234567", "Direction": "inbound"}
    public_url = "https://relay.example/twiml"
    signature = compute_twilio_webhook_signature(
        auth_token="tw-secret", url=public_url, params=list(form.items())
    )

    async def _body(h: ServerHarness) -> None:
        handler = h.web.routes["/twiml"]
        good = _FakeTwimlRequest(
            form, headers={"Host": "relay.example", "X-Twilio-Signature": signature}
        )
        result["good"] = await handler(good)
        result["good_retry"] = await handler(good)
        bad = _FakeTwimlRequest(
            form, headers={"Host": "relay.example", "X-Twilio-Signature": "wrong"}
        )
        result["bad"] = await handler(bad)
        missing = _FakeTwimlRequest(form, headers={"Host": "relay.example"})
        result["missing"] = await handler(missing)

    config = TwilioServerConfig(stream_url="wss://example/media", twilio_auth_token="tw-secret")
    asyncio.run(harness.run(config, _body))

    # Valid signature -> TwiML with an embedded stream token.
    assert result["good"].status == 200
    assert result["good"].content_type == "application/xml"
    assert TWILIO_STREAM_TOKEN_PARAMETER in result["good"].text
    assert result["good_retry"].text == result["good"].text
    # Forged / missing signature -> 403, no token minted.
    assert result["bad"].status == 403
    assert TWILIO_STREAM_TOKEN_PARAMETER not in result["bad"].text
    assert result["missing"].status == 403


def test_twiml_signature_uses_raw_encoded_target(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from easycat.telephony.twiml import compute_twilio_webhook_signature

    harness = _harness(monkeypatch)
    result: dict[str, Any] = {}
    form = {"CallSid": "CA1", "From": "+15551234567"}
    public_url = "https://relay.example/twiml?label=hello%20world"
    signature = compute_twilio_webhook_signature(
        auth_token="tw-secret", url=public_url, params=list(form.items())
    )

    async def _body(h: ServerHarness) -> None:
        handler = h.web.routes["/twiml"]
        request = _FakeTwimlRequest(
            form,
            headers={"Host": "relay.example", "X-Twilio-Signature": signature},
            path_qs="/twiml?label=hello world",
        )
        request.raw_path = "/twiml?label=hello%20world"
        result["response"] = await handler(request)

    config = TwilioServerConfig(stream_url="wss://example/media", twilio_auth_token="tw-secret")
    asyncio.run(harness.run(config, _body))

    assert result["response"].status == 200


def test_twiml_signature_accepts_explicit_public_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from easycat.telephony.twiml import compute_twilio_webhook_signature

    harness = _harness(monkeypatch)
    result: dict[str, Any] = {}
    form = {"CallSid": "CA1", "From": "+15551234567"}
    public_url = "https://relay.example/prefix/twiml"
    signature = compute_twilio_webhook_signature(
        auth_token="tw-secret", url=public_url, params=list(form.items())
    )

    async def _body(h: ServerHarness) -> None:
        handler = h.web.routes["/twiml"]
        request = _FakeTwimlRequest(
            form,
            headers={"Host": "internal:8000", "X-Twilio-Signature": signature},
        )
        result["response"] = await handler(request)

    config = TwilioServerConfig(
        stream_url="wss://example/media",
        twilio_auth_token="tw-secret",
        public_twiml_url=public_url,
    )
    asyncio.run(harness.run(config, _body))

    assert result["response"].status == 200


def test_twilio_server_config_reads_auth_token_and_trust_proxy_from_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The environment supplies the webhook auth token AND trust_proxy_headers from env."""
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", "env-twilio-secret")
    monkeypatch.setenv("TWILIO_STREAM_URL", "wss://example/media")
    monkeypatch.setenv("TRUST_PROXY_HEADERS", "true")
    monkeypatch.setenv("TWILIO_PUBLIC_TWIML_URL", "https://voice.example.com/prefix/twiml")

    config = TwilioServerConfig.from_env()

    assert config.twilio_auth_token == "env-twilio-secret"
    assert config.trust_proxy_headers is True
    assert config.public_twiml_url == "https://voice.example.com/prefix/twiml"


_TWILIO_TIMEOUT_ENV = {
    "start_timeout_s": "TWILIO_START_TIMEOUT_S",
    "drain_timeout_s": "TWILIO_DRAIN_TIMEOUT_S",
    "force_shutdown_timeout_s": "TWILIO_FORCE_SHUTDOWN_TIMEOUT_S",
}


@pytest.mark.parametrize("env_value", ["soon", "", "   "])
@pytest.mark.parametrize(("field", "env_name"), sorted(_TWILIO_TIMEOUT_ENV.items()))
def test_twilio_explicit_timeout_kwarg_ignores_malformed_env(
    monkeypatch: pytest.MonkeyPatch, field: str, env_name: str, env_value: str
) -> None:
    """An explicit timeout wins without parsing the env fallback."""
    monkeypatch.setenv(env_name, env_value)
    config = TwilioServerConfig.from_env(stream_url="wss://example/media", **{field: 3.5})
    assert getattr(config, field) == 3.5


@pytest.mark.parametrize("env_value", ["", "   "])
@pytest.mark.parametrize(("field", "env_name"), sorted(_TWILIO_TIMEOUT_ENV.items()))
def test_twilio_blank_timeout_env_uses_server_config_default(
    monkeypatch: pytest.MonkeyPatch, field: str, env_name: str, env_value: str
) -> None:
    """A blank timeout env var (e.g. ``X=`` in ``.env``) means "unset"."""
    monkeypatch.setenv(env_name, env_value)
    config = TwilioServerConfig.from_env(stream_url="wss://example/media")
    assert getattr(config, field) == getattr(TwilioServerConfig, field)


@pytest.mark.parametrize(("field", "env_name"), sorted(_TWILIO_TIMEOUT_ENV.items()))
def test_twilio_timeout_env_used_when_kwarg_absent(
    monkeypatch: pytest.MonkeyPatch, field: str, env_name: str
) -> None:
    """A valid timeout env var feeds the config when no kwarg is given."""
    monkeypatch.setenv(env_name, " 7.25 ")
    config = TwilioServerConfig.from_env(stream_url="wss://example/media")
    assert getattr(config, field) == 7.25


@pytest.mark.parametrize(("field", "env_name"), sorted(_TWILIO_TIMEOUT_ENV.items()))
def test_twilio_malformed_timeout_env_error_names_variable(
    monkeypatch: pytest.MonkeyPatch, field: str, env_name: str
) -> None:
    """A malformed timeout env var (no kwarg) raises an error naming the var."""
    monkeypatch.setenv(env_name, "soon")
    with pytest.raises(ValueError, match=f"{env_name} must be a number of seconds"):
        TwilioServerConfig.from_env(stream_url="wss://example/media")


# ── Media lifecycle (fake ServerConnection + stubbed session) ─────────


class _FakeWs:
    def __init__(self, events: list[str], *, start_ok: bool = True) -> None:
        self._events = events
        self.start_ok = start_ok

    async def wait_closed(self) -> None:
        self._events.append("wait_closed")


class _FakeSession:
    def __init__(self, events: list[str]) -> None:
        self._events = events

    async def start(self) -> None:
        self._events.append("start")

    def on(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    async def stop(self, *, force: bool = False) -> None:
        self._events.append("stop")


@pytest.fixture
def _fake_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    import easycat.transports.twilio as twilio_mod

    monkeypatch.setattr(twilio_mod, "TwilioConnectionTransport", _FakeTwilioTransport)


@pytest.mark.usefixtures("_fake_transport")
def test_media_handler_creates_and_tears_down_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """A media connection builds a transport, waits for its start frame, opens a
    session, and stops the session when the connection closes."""
    events: list[str] = []
    transports: list[Any] = []
    harness = _harness(monkeypatch)

    def per_session(_app: VoiceApp, transport: Any) -> _FakeSession:
        events.append("per_session")
        transports.append(transport)
        return _FakeSession(events)

    async def _body(h: ServerHarness) -> None:
        await h.media_handler(_FakeWs(events))  # one full call lifecycle

    config = TwilioServerConfig(
        stream_url="wss://example/media", unsafe_allow_unsigned_webhooks=True
    )
    asyncio.run(harness.run(config, _body, per_session))

    assert [type(transport) for transport in transports] == [_FakeTwilioTransport]
    assert events == ["wait_for_start", "per_session", "start", "wait_closed", "stop"]
    assert harness.media_server.closed is True


@pytest.mark.usefixtures("_fake_transport")
def test_media_handler_rejects_invalid_stream_before_building_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed Twilio start preflight never reaches ``per_session``."""
    events: list[str] = []
    harness = _harness(monkeypatch)

    def per_session(_app: VoiceApp, _transport: Any) -> _FakeSession:
        events.append("per_session")
        return _FakeSession(events)

    async def _body(h: ServerHarness) -> None:
        await h.media_handler(_FakeWs(events, start_ok=False))
        assert "per_session" not in events
        await h.media_handler(_FakeWs(events))

    config = TwilioServerConfig(
        stream_url="wss://example/media", unsafe_allow_unsigned_webhooks=True
    )
    asyncio.run(harness.run(config, _body, per_session))

    assert events.count("per_session") == 1


@pytest.mark.usefixtures("_fake_transport")
def test_media_handler_closes_preflighted_transport_when_session_creation_fails(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    harness = _harness(monkeypatch)

    def per_session(_app: VoiceApp, _transport: Any) -> None:
        raise RuntimeError("invalid session")

    async def _body(h: ServerHarness) -> None:
        with pytest.raises(RuntimeError, match="invalid session"):
            await h.media_handler(_FakeWs(events))

    config = TwilioServerConfig(
        stream_url="wss://example/media", unsafe_allow_unsigned_webhooks=True
    )
    asyncio.run(harness.run(config, _body, per_session))

    assert events == ["wait_for_start", "disconnect"]


class _BlockingWs:
    """Fake ws whose ``wait_closed`` blocks until released, recording closes."""

    def __init__(self) -> None:
        self.entered = asyncio.Event()
        self.release = asyncio.Event()
        self.close_calls: list[tuple[Any, Any]] = []

    async def wait_closed(self) -> None:
        self.entered.set()
        await self.release.wait()

    async def close(self, *, code: Any = None, reason: Any = None) -> None:
        self.close_calls.append((code, reason))


@pytest.mark.usefixtures("_fake_transport")
def test_media_handler_rejects_connections_over_session_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Once ``max_sessions`` sessions are live, extra sockets are closed (1013)
    without building or starting a session."""
    created: list[Any] = []
    harness = _harness(monkeypatch)

    def per_session(_app: VoiceApp, transport: Any) -> _FakeSession:
        created.append(transport)
        return _FakeSession([])

    config = TwilioServerConfig(
        stream_url="wss://example/media",
        unsafe_allow_unsigned_webhooks=True,
        max_sessions=1,
    )

    async def _body(h: ServerHarness) -> None:
        ws_active = _BlockingWs()
        ws_rejected = _BlockingWs()
        # First connection fills the single slot and parks in wait_closed.
        active = asyncio.create_task(h.media_handler(ws_active))
        await ws_active.entered.wait()
        # Second connection is over the limit: rejected with 1013, no session.
        await h.media_handler(ws_rejected)
        assert ws_rejected.close_calls == [(1013, "Server is at the configured session limit")]
        assert len(created) == 1
        # Releasing the first connection frees the slot and lets it tear down.
        ws_active.release.set()
        await active

    asyncio.run(harness.run(config, _body, per_session))

    # Exactly one session was ever created/started despite two connections.
    assert len(created) == 1


def test_twilio_run_rejects_unknown_kwarg(captured_twilio: dict[str, Any]) -> None:
    """A typo'd ``twilio_auth_token`` must raise — never silently start the
    listeners with webhook signature validation disabled."""
    with pytest.raises(ValueError, match="has no option"):
        VoiceApp(BotAgent).run(
            "twilio",
            stream_url="wss://example/media",
            twilio_auth_token="acct-token",
            twilio_auth_tokn="oops",  # typo of twilio_auth_token
        )
    assert captured_twilio == {}
