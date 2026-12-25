"""The settings of a Twilio number, and the signed requests that Twilio sends."""

from __future__ import annotations

import pytest

from easycat.events import EventBus
from easycat.telephony import (
    TwilioWebhookSignatureError,
    compute_twilio_webhook_signature,
    reconstruct_public_url,
    twilio_app_settings_from_env,
    twilio_form_items_from_request,
    twilio_public_url_from_request,
    twilio_stream_parameters_from_form,
    validate_twilio_webhook_signature,
)


class _FakeUrl:
    def __init__(self, url: str, *, path: str, query: str = "") -> None:
        self._url = url
        self.path = path
        self.query = query

    def __str__(self) -> str:
        return self._url


class _FakeRequest:
    def __init__(self, *, url: _FakeUrl, headers: dict[str, str], body: str) -> None:
        self.url = url
        self.headers = headers
        self._body = body.encode("utf-8")

    async def body(self) -> bytes:
        return self._body


def test_a_signature_covers_the_address_and_the_form() -> None:
    signature = compute_twilio_webhook_signature(
        auth_token="token",
        url="https://voice.example.com/twiml",
        params={"CallSid": "CA123", "From": "+15551234567"},
    )
    assert validate_twilio_webhook_signature(
        auth_token="token",
        url="https://voice.example.com/twiml",
        params={"CallSid": "CA123", "From": "+15551234567"},
        signature=signature,
    )
    assert not validate_twilio_webhook_signature(
        auth_token="token",
        url="https://voice.example.com/twiml",
        params={},
        signature="not-ascii-é",
    )


def test_twilio_app_settings_from_env_reads_standard_vars() -> None:
    settings = twilio_app_settings_from_env(
        environ={
            "TWILIO_STREAM_URL": "wss://voice.example.com/stream",
            "TWILIO_ACCOUNT_SID": "AC123",
            "TWILIO_AUTH_TOKEN": "token",
            "TWILIO_VOICE_FROM": "+15551234567",
            "TWILIO_TWIML_URL": "https://voice.example.com/twiml",
            "TWILIO_STATUS_CALLBACK_URL": "https://voice.example.com/status",
            "EASYCAT_SERVE_TOKEN": "call-token",
            "TWILIO_SMS_FROM": "+15557654321",
            "TWILIO_DRAIN_TIMEOUT_S": "45",
            "TWILIO_FORCE_SHUTDOWN_TIMEOUT_S": "7.5",
            "TWILIO_PUBLIC_TWIML_URL": "https://voice.example.com/prefix/twiml",
            "TWILIO_MAX_SESSIONS": "12",
        }
    )

    assert settings.stream_url == "wss://voice.example.com/stream"
    assert settings.account_sid == "AC123"
    assert settings.outbound_calling_enabled is True
    assert settings.twilio_actions_enabled is True
    assert settings.call_api_token == "call-token"
    assert settings.drain_timeout_s == 45.0
    assert settings.force_shutdown_timeout_s == 7.5
    assert settings.public_twiml_url == "https://voice.example.com/prefix/twiml"
    assert settings.max_sessions == 12
    actions = settings.twilio_session_actions()
    assert actions is not None
    assert actions.account_sid == "AC123"
    assert actions.auth_token == "token"
    assert actions.sms_from_number == "+15557654321"


def test_twilio_app_settings_stream_url_override_and_missing_error() -> None:
    settings = twilio_app_settings_from_env(
        stream_url="  wss://override.example.com/stream  ",
        environ={"TWILIO_STREAM_URL": "wss://ignored.example.com/stream"},
    )

    assert settings.stream_url == "wss://override.example.com/stream"

    with pytest.raises(RuntimeError, match="TWILIO_STREAM_URL is required"):
        twilio_app_settings_from_env(environ={})

    with pytest.raises(RuntimeError, match="TWILIO_STREAM_URL is required"):
        twilio_app_settings_from_env(environ={"TWILIO_STREAM_URL": "   "})


def test_twilio_app_settings_can_require_auth_and_validate_session_limit() -> None:
    with pytest.raises(RuntimeError, match="TWILIO_AUTH_TOKEN is required"):
        twilio_app_settings_from_env(
            stream_url="wss://voice.example.com/stream",
            require_auth_token=True,
            environ={},
        )

    for value in ("0", "-1", "many"):
        with pytest.raises(RuntimeError, match="TWILIO_MAX_SESSIONS"):
            twilio_app_settings_from_env(
                stream_url="wss://voice.example.com/stream",
                environ={"TWILIO_MAX_SESSIONS": value},
            )

    for name in ("TWILIO_DRAIN_TIMEOUT_S", "TWILIO_FORCE_SHUTDOWN_TIMEOUT_S"):
        for value in ("-0.1", "later", "nan", "inf"):
            with pytest.raises(RuntimeError, match=name):
                twilio_app_settings_from_env(
                    stream_url="wss://voice.example.com/stream",
                    environ={name: value},
                )

    for value in ("-0.1", "later", "nan", "inf"):
        with pytest.raises(RuntimeError, match="TWILIO_START_TIMEOUT_S"):
            twilio_app_settings_from_env(
                stream_url="wss://voice.example.com/stream",
                environ={"TWILIO_START_TIMEOUT_S": value},
            )


def test_twilio_app_settings_treats_whitespace_env_values_as_missing() -> None:
    settings = twilio_app_settings_from_env(
        environ={
            "TWILIO_STREAM_URL": "wss://voice.example.com/stream",
            "TWILIO_ACCOUNT_SID": "   ",
            "TWILIO_AUTH_TOKEN": "   ",
            "TWILIO_VOICE_FROM": "   ",
            "TWILIO_TWIML_URL": "   ",
            "EASYCAT_SERVE_TOKEN": "   ",
            "TWILIO_SMS_FROM": "   ",
        }
    )

    assert settings.account_sid == ""
    assert settings.auth_token == ""
    assert settings.call_api_token == ""
    assert settings.sms_from == ""
    assert settings.outbound_calling_enabled is False
    assert settings.twilio_actions_enabled is False


def test_twilio_app_settings_optional_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = twilio_app_settings_from_env(
        environ={
            "TWILIO_STREAM_URL": "wss://voice.example.com/stream",
            "TWILIO_ACCOUNT_SID": "AC123",
            "TWILIO_AUTH_TOKEN": "token",
            "TWILIO_VOICE_FROM": "+15551234567",
            "TWILIO_TWIML_URL": "https://voice.example.com/twiml",
            "TWILIO_STATUS_CALLBACK_URL": "https://voice.example.com/status",
        }
    )
    calls: list[tuple[EventBus, dict[str, str]]] = []

    class _Manager:
        def __init__(self, event_bus: EventBus, **kwargs: str) -> None:
            calls.append((event_bus, kwargs))
            self.started = False

        def start(self) -> None:
            self.started = True

    monkeypatch.setattr("easycat.telephony.outbound.OutboundCallManager", _Manager)

    bus = EventBus()
    manager = settings.start_outbound_manager(bus)

    assert manager is not None
    assert manager.started is True
    assert calls == [
        (
            bus,
            {
                "from_number": "+15551234567",
                "twilio_account_sid": "AC123",
                "twilio_auth_token": "token",
                "twiml_url": "https://voice.example.com/twiml",
                "status_callback_url": "https://voice.example.com/status",
            },
        )
    ]
    disabled = twilio_app_settings_from_env(environ={"TWILIO_STREAM_URL": "wss://x"})
    assert disabled.start_outbound_manager(EventBus()) is None
    assert disabled.twilio_session_actions() is None


def test_twilio_public_url_from_request_uses_framework_url_without_proxy() -> None:
    request = _FakeRequest(
        url=_FakeUrl("http://internal.example/twiml?x=1", path="/twiml", query="x=1"),
        headers={"Host": "internal.example"},
        body="",
    )

    assert twilio_public_url_from_request(request) == "http://internal.example/twiml?x=1"


def test_twilio_public_url_from_request_honors_forwarded_proxy_headers() -> None:
    request = _FakeRequest(
        url=_FakeUrl("http://internal.example/twiml?x=1", path="/twiml", query="x=1"),
        headers={
            "Host": "internal.example",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "voice.example.com",
        },
        body="",
    )

    assert twilio_public_url_from_request(request) == "https://voice.example.com/twiml?x=1"


async def test_twilio_form_items_from_request_preserves_blank_values() -> None:
    request = _FakeRequest(
        url=_FakeUrl("https://voice.example.com/twiml", path="/twiml"),
        headers={},
        body="CallSid=CA123&Empty=&From=%2B15551234567",
    )

    assert await twilio_form_items_from_request(request) == [
        ("CallSid", "CA123"),
        ("Empty", ""),
        ("From", "+15551234567"),
    ]


async def test_twilio_form_items_from_request_validates_forwarded_signature() -> None:
    params = [("CallSid", "CA123"), ("From", "+15551234567")]
    signature = compute_twilio_webhook_signature(
        auth_token="token",
        url="https://voice.example.com/twiml?x=1",
        params=params,
    )
    request = _FakeRequest(
        url=_FakeUrl("http://internal.example/twiml?x=1", path="/twiml", query="x=1"),
        headers={
            "Host": "internal.example",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "voice.example.com",
            "X-Twilio-Signature": signature,
        },
        body="CallSid=CA123&From=%2B15551234567",
    )

    assert await twilio_form_items_from_request(request, auth_token="token") == params


async def test_twilio_form_items_from_request_rejects_bad_signature() -> None:
    request = _FakeRequest(
        url=_FakeUrl("https://voice.example.com/twiml", path="/twiml"),
        headers={"X-Twilio-Signature": "bad"},
        body="CallSid=CA123",
    )

    with pytest.raises(TwilioWebhookSignatureError):
        await twilio_form_items_from_request(request, auth_token="token")


class TestReconstructPublicUrl:
    """Tests for reconstruct_public_url."""

    def test_default_uses_host_and_https(self) -> None:
        url = reconstruct_public_url({"Host": "voice.example.com"}, "/twiml?x=1")
        assert url == "https://voice.example.com/twiml?x=1"

    def test_ignores_forwarded_headers_without_trust(self) -> None:
        headers = {
            "Host": "internal.lb",
            "X-Forwarded-Proto": "http",
            "X-Forwarded-Host": "voice.example.com",
        }
        url = reconstruct_public_url(headers, "/twiml")
        assert url == "https://internal.lb/twiml"

    def test_honors_forwarded_headers_when_trusted(self) -> None:
        headers = {
            "Host": "internal.lb",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "voice.example.com",
        }
        url = reconstruct_public_url(headers, "/twiml", trust_proxy=True)
        assert url == "https://voice.example.com/twiml"

    def test_forwarded_header_takes_first_entry(self) -> None:
        headers = {
            "Host": "internal.lb",
            "X-Forwarded-Host": "voice.example.com, internal.lb",
            "X-Forwarded-Proto": "https, http",
        }
        url = reconstruct_public_url(headers, "/twiml", trust_proxy=True)
        assert url == "https://voice.example.com/twiml"

    def test_case_insensitive_headers(self) -> None:
        url = reconstruct_public_url({"host": "voice.example.com"}, "/twiml")
        assert url == "https://voice.example.com/twiml"

    def test_prefixes_missing_leading_slash(self) -> None:
        url = reconstruct_public_url({"Host": "voice.example.com"}, "twiml")
        assert url == "https://voice.example.com/twiml"

    def test_no_host_returns_path(self) -> None:
        assert reconstruct_public_url({}, "/twiml") == "/twiml"

    def test_validates_signature_behind_proxy(self) -> None:
        public_url = "https://voice.example.com/twiml"
        params = {"CallSid": "CA123", "From": "+15551234567"}
        signature = compute_twilio_webhook_signature(
            auth_token="token", url=public_url, params=params
        )
        # The app behind a TLS-terminating LB sees http + internal host.
        headers = {
            "Host": "internal.lb",
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "voice.example.com",
        }
        reconstructed = reconstruct_public_url(headers, "/twiml", trust_proxy=True)
        assert validate_twilio_webhook_signature(
            auth_token="token",
            url=reconstructed,
            params=params,
            signature=signature,
        )


class TestValidateWithCandidateUrls:
    """validate_twilio_webhook_signature accepts multiple candidate URLs."""

    def test_matches_one_of_several_candidates(self) -> None:
        public_url = "https://voice.example.com/twiml"
        params = {"CallSid": "CA123"}
        signature = compute_twilio_webhook_signature(
            auth_token="token", url=public_url, params=params
        )
        assert validate_twilio_webhook_signature(
            auth_token="token",
            url=["http://voice.example.com/twiml", public_url],
            params=params,
            signature=signature,
        )

    def test_rejects_when_no_candidate_matches(self) -> None:
        params = {"CallSid": "CA123"}
        signature = compute_twilio_webhook_signature(
            auth_token="token", url="https://voice.example.com/twiml", params=params
        )
        assert not validate_twilio_webhook_signature(
            auth_token="token",
            url=["http://voice.example.com/twiml", "https://other.example.com/twiml"],
            params=params,
            signature=signature,
        )

    def test_empty_candidate_list_rejected(self) -> None:
        assert not validate_twilio_webhook_signature(
            auth_token="token",
            url=[],
            params={},
            signature="x",
        )


def test_twilio_stream_parameters_from_form_defaults_and_copies_caller_fields() -> None:
    assert twilio_stream_parameters_from_form({}) == {"Direction": "inbound"}
    assert twilio_stream_parameters_from_form(
        [
            ("Direction", "outbound-api"),
            ("From", "+15551234567"),
            ("To", "+15557654321"),
            ("CallerId", "+15550001111"),
            ("ForwardedFrom", "+15559990000"),
            ("CallerName", "Ada Lovelace"),
            ("FromCity", "SEATTLE"),
            ("FromState", "WA"),
            ("FromZip", "98101"),
            ("FromCountry", "US"),
            ("Ignored", "value"),
            ("X-Carrier", "pstn"),
        ],
        extra_fields=("X-Carrier",),
    ) == {
        "Direction": "outbound-api",
        "From": "+15551234567",
        "To": "+15557654321",
        "CallerId": "+15550001111",
        "ForwardedFrom": "+15559990000",
        "CallerName": "Ada Lovelace",
        "FromCity": "SEATTLE",
        "FromState": "WA",
        "FromZip": "98101",
        "FromCountry": "US",
        "X-Carrier": "pstn",
    }
