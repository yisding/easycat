"""The FastAPI phone examples must refuse callers that do not authenticate.

These need the ``telephony``, ``telnyx`` and ``telephony-fastapi`` extras, so the
CI integration job installs them and runs this file with ``--fail-on-skip``.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest
import websockets
from websockets.exceptions import InvalidStatus

from easycat.telephony import OutboundCallManager
from easycat.telephony.twiml import compute_twilio_webhook_signature

pytest.importorskip("fastapi")

STREAM_URL = "wss://example.com/stream"
CALL_API_TOKEN = "call-api-token"
TWILIO_AUTH_TOKEN = "twilio-test-token"


@pytest.fixture
def twilio_env(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("twilio")
    monkeypatch.setenv("TWILIO_AUTH_TOKEN", TWILIO_AUTH_TOKEN)
    monkeypatch.setenv("TWILIO_ACCOUNT_SID", "ACtest")
    monkeypatch.setenv("TWILIO_VOICE_FROM", "+15550001111")
    monkeypatch.setenv("TWILIO_TWIML_URL", "https://example.com/twiml")
    monkeypatch.setenv("TWILIO_CALL_API_TOKEN", CALL_API_TOKEN)


@pytest.fixture
def telnyx_env(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("aiohttp")
    monkeypatch.setenv("TELNYX_API_KEY", "telnyx-test-key")
    monkeypatch.setenv("TELNYX_PUBLIC_KEY", "dGVzdC1wdWJsaWMta2V5")
    monkeypatch.setenv("TELNYX_CONNECTION_ID", "connection")
    monkeypatch.setenv("TELNYX_VOICE_FROM", "+15550001111")
    monkeypatch.setenv("TELNYX_WEBHOOK_URL", "https://example.com/status")
    monkeypatch.setenv("TELNYX_CALL_API_TOKEN", CALL_API_TOKEN)


@pytest.fixture
def placed_calls(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Record the numbers dialled instead of calling the carrier."""
    numbers: list[str] = []

    async def place_call(self: OutboundCallManager, to: str) -> str:
        numbers.append(to)
        return "call-1"

    monkeypatch.setattr(OutboundCallManager, "place_call", place_call)
    return numbers


def _twilio_app() -> Any:
    from examples import twilio_app

    return twilio_app.create_app(api_key="test-key", stream_url=STREAM_URL)


def _telnyx_app() -> Any:
    from examples import telnyx_app

    return telnyx_app.create_app(api_key="test-key", stream_url=STREAM_URL)


async def _post(app: Any, path: str, **kwargs: Any) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(path, **kwargs)


def _bearer(token: str | None) -> dict[str, str]:
    return {} if token is None else {"Authorization": f"Bearer {token}"}


async def _assert_calls_needs_the_token(app: Any, placed_calls: list[str]) -> None:
    for token in (None, "", "wrong-token"):
        response = await _post(app, "/calls", json={"to": "+15552223333"}, headers=_bearer(token))
        assert response.status_code == 401, token
    assert placed_calls == []

    response = await _post(
        app, "/calls", json={"to": "+15552223333"}, headers=_bearer(CALL_API_TOKEN)
    )
    assert response.status_code == 200
    assert placed_calls == ["+15552223333"]


@pytest.mark.parametrize("path", ["/twiml", "/status"])
async def test_twilio_app_rejects_unsigned_webhooks(twilio_env: None, path: str) -> None:
    response = await _post(_twilio_app(), path, data={"CallSid": "CA123"})

    assert response.status_code == 403


@pytest.mark.parametrize("path", ["/telnyx", "/status"])
async def test_telnyx_app_rejects_unsigned_webhooks(telnyx_env: None, path: str) -> None:
    response = await _post(_telnyx_app(), path, json={"data": {}})

    assert response.status_code == 403


async def test_twilio_app_places_calls_only_for_the_api_token(
    twilio_env: None, placed_calls: list[str]
) -> None:
    await _assert_calls_needs_the_token(_twilio_app(), placed_calls)


async def test_telnyx_app_places_calls_only_for_the_api_token(
    telnyx_env: None, placed_calls: list[str]
) -> None:
    await _assert_calls_needs_the_token(_telnyx_app(), placed_calls)


async def test_twilio_app_places_no_calls_until_a_token_is_set(
    twilio_env: None, placed_calls: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TWILIO_CALL_API_TOKEN")

    response = await _post(_twilio_app(), "/calls", json={"to": "+15552223333"})

    assert response.status_code == 503
    assert placed_calls == []


async def test_telnyx_app_places_no_calls_until_a_token_is_set(
    telnyx_env: None, placed_calls: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("TELNYX_CALL_API_TOKEN")

    response = await _post(_telnyx_app(), "/calls", json={"to": "+15552223333"})

    assert response.status_code == 503
    assert placed_calls == []


@pytest.mark.integration_socket
async def test_twilio_app_accepts_only_signed_media_sockets(
    twilio_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    servers: list[websockets.Server] = []
    serve = websockets.serve

    async def serve_on_a_free_port(
        handler: Any, _host: str, _port: int, **options: Any
    ) -> websockets.Server:
        servers.append(await serve(handler, "127.0.0.1", 0, **options))
        return servers[0]

    monkeypatch.setattr(websockets, "serve", serve_on_a_free_port)
    signature = compute_twilio_webhook_signature(
        auth_token=TWILIO_AUTH_TOKEN, url=STREAM_URL, params=[]
    )
    app = _twilio_app()

    async with app.router.lifespan_context(app):
        url = f"ws://127.0.0.1:{servers[0].sockets[0].getsockname()[1]}"
        for headers in ({}, {"X-Twilio-Signature": "forged"}):
            with pytest.raises(InvalidStatus) as refused:
                await websockets.connect(url, additional_headers=headers)
            assert refused.value.response.status_code == 401

        async with websockets.connect(url, additional_headers={"X-Twilio-Signature": signature}):
            pass
