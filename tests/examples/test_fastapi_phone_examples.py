"""The FastAPI phone examples must refuse callers that do not authenticate.

These need the ``twilio`` and ``telnyx`` extras, so the
CI integration job installs them and runs this file with ``--fail-on-skip``.
"""

from __future__ import annotations

import asyncio
import base64
import json
import sys
import time
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import websockets
from websockets.exceptions import InvalidStatus

from easycat.telephony import OutboundCallManager
from easycat.telephony.twiml import compute_twilio_webhook_signature
from tests._fakes import FakeSTT, FakeVAD
from tests._sessions import EchoAgent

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
    monkeypatch.setenv("EASYCAT_SERVE_TOKEN", CALL_API_TOKEN)


@pytest.fixture
def telnyx_env(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("aiohttp")
    monkeypatch.setenv("TELNYX_API_KEY", "telnyx-test-key")
    monkeypatch.setenv("TELNYX_PUBLIC_KEY", "dGVzdC1wdWJsaWMta2V5")
    monkeypatch.setenv("TELNYX_CONNECTION_ID", "connection")
    monkeypatch.setenv("TELNYX_VOICE_FROM", "+15550001111")
    monkeypatch.setenv("TELNYX_WEBHOOK_URL", "https://example.com/status")
    monkeypatch.setenv("EASYCAT_SERVE_TOKEN", CALL_API_TOKEN)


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
    monkeypatch.delenv("EASYCAT_SERVE_TOKEN")

    response = await _post(_twilio_app(), "/calls", json={"to": "+15552223333"})

    assert response.status_code == 503
    assert placed_calls == []


async def test_telnyx_app_places_no_calls_until_a_token_is_set(
    telnyx_env: None, placed_calls: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("EASYCAT_SERVE_TOKEN")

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


@pytest.mark.integration_socket
async def test_telnyx_app_calls_somebody_and_leaves_a_message(
    telnyx_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """From ``POST /calls`` to the end of the call, with a stand-in for Telnyx."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from examples import telnyx_app
    from tests.telephony._fake_telnyx import CALL, FakeTelnyx, HalfASecond, report

    key = Ed25519PrivateKey.generate()
    monkeypatch.setenv(
        "TELNYX_PUBLIC_KEY", base64.b64encode(key.public_key().public_bytes_raw()).decode()
    )
    ports: list[int] = []
    serve = websockets.serve

    async def serve_on_a_free_port(
        handler: Any, _host: str, _port: int, **options: Any
    ) -> websockets.Server:
        server = await serve(handler, "127.0.0.1", 0, **options)
        ports.append(server.sockets[0].getsockname()[1])
        return server

    sessions: list[Any] = []

    def without_openai(config: Any) -> Any:
        fakes = {"stt": FakeSTT(), "tts": HalfASecond(), "vad": FakeVAD(), "agent": EchoAgent()}
        sessions.append(create_session(replace(config, **fakes)))
        return sessions[-1]

    create_session = telnyx_app.create_session
    monkeypatch.setitem(sys.modules, "agents", SimpleNamespace(Agent=SimpleNamespace))
    monkeypatch.setattr(telnyx_app, "create_session", without_openai)
    monkeypatch.setattr(websockets, "serve", serve_on_a_free_port)

    async def webhook(path: str, event_type: str, **payload: Any) -> None:
        body = json.dumps({"data": report(event_type, **payload)}).encode()
        timestamp = str(int(time.time()))
        signature = base64.b64encode(key.sign(f"{timestamp}|".encode() + body)).decode()
        headers = {"telnyx-signature-ed25519": signature, "telnyx-timestamp": timestamp}
        response = await _post(app, path, content=body, headers=headers)
        assert response.status_code in (200, 204)

    app = _telnyx_app()
    async with (
        FakeTelnyx(media_port=lambda: ports[0]) as telnyx,
        app.router.lifespan_context(app),
    ):
        monkeypatch.setattr("easycat.telephony.telnyx_client.TELNYX_API_BASE_URL", telnyx.api_url)
        response = await _post(
            app, "/calls", json={"to": "+15552223333"}, headers=_bearer(CALL_API_TOKEN)
        )
        assert response.json() == {"call_control_id": CALL}
        # Telnyx reports the new call to the application's own address, too.
        await webhook("/telnyx", "call.initiated")
        assert telnyx.commands == []

        await telnyx.person_answers()
        await webhook("/status", "call.answered")
        async with asyncio.timeout(10):
            while not sessions or not sessions[0].is_running:  # noqa: ASYNC110
                await asyncio.sleep(0.01)
            await webhook("/status", "call.machine.detection.ended", result="machine")
            await webhook("/status", "call.machine.greeting.ended", result="beep_detected")
            while not telnyx.call_is_over:  # noqa: ASYNC110
                await asyncio.sleep(0.01)

    assert sessions[0].tts.synthesized_texts == [
        "Hi, this is EasyCat. Sorry I missed you. Goodbye!"
    ]
    assert telnyx.heard
    assert telnyx.commands == ["hangup"]
