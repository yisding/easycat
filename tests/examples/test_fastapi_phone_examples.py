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
from collections.abc import AsyncIterator, Callable
from functools import partial
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
import websockets
from websockets.exceptions import InvalidStatus

pytest.importorskip("aiohttp")
pytest.importorskip("fastapi")

from easycat.telephony import OutboundCallManager, telnyx_client
from easycat.telephony.twiml import compute_twilio_webhook_signature
from tests._sessions import make_app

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
    monkeypatch.setitem(sys.modules, "agents", SimpleNamespace(Agent=SimpleNamespace))
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    monkeypatch.setenv("TELNYX_API_KEY", "telnyx-test-key")
    monkeypatch.setenv("TELNYX_PUBLIC_KEY", "dGVzdC1wdWJsaWMta2V5")
    monkeypatch.setenv("TELNYX_CONNECTION_ID", "connection")
    monkeypatch.setenv("TELNYX_VOICE_FROM", "+15550001111")
    monkeypatch.setenv("TELNYX_MAX_SESSIONS", "2")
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

    return telnyx_app.create_app(stream_url=STREAM_URL)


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


async def test_telnyx_app_rejects_unsigned_webhooks(telnyx_env: None) -> None:
    response = await _post(_telnyx_app(), "/telnyx", json={"data": {}})

    assert response.status_code == 403


@pytest.mark.parametrize("variable", ["OPENAI_API_KEY", "TELNYX_API_KEY", "TELNYX_PUBLIC_KEY"])
def test_telnyx_app_names_the_setting_that_is_missing(
    telnyx_env: None, monkeypatch: pytest.MonkeyPatch, variable: str
) -> None:
    monkeypatch.delenv(variable)

    with pytest.raises((RuntimeError, SystemExit), match=f"{variable} is required"):
        _telnyx_app()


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


@pytest.fixture
async def running_telnyx_app(
    telnyx_env: None, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[SimpleNamespace]:
    """Run the example against a stand-in for Telnyx, with fakes instead of OpenAI."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from examples import telnyx_app
    from tests.telephony._fake_telnyx import FakeTelnyx, HalfASecond, report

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

    async def webhook(event_type: str, **payload: Any) -> None:
        body = json.dumps({"data": report(event_type, **payload)}).encode()
        timestamp = str(int(time.time()))
        signature = base64.b64encode(key.sign(f"{timestamp}|".encode() + body)).decode()
        headers = {"telnyx-signature-ed25519": signature, "telnyx-timestamp": timestamp}
        response = await _post(app, "/telnyx", content=body, headers=headers)
        assert response.status_code == 200

    async def call(number: str) -> httpx.Response:
        return await _post(app, "/calls", json={"to": number}, headers=_bearer(CALL_API_TOKEN))

    voices: list[HalfASecond] = []

    def make_voice() -> HalfASecond:
        voices.append(HalfASecond())
        return voices[-1]

    monkeypatch.setattr(websockets, "serve", serve_on_a_free_port)
    monkeypatch.setattr(
        telnyx_app, "VoiceApp", lambda _agent, **fields: make_app(tts=make_voice, **fields)
    )
    async with FakeTelnyx(media_port=lambda: ports[0]) as telnyx:
        monkeypatch.setattr(telnyx_client, "TELNYX_API_BASE_URL", telnyx.api_url)
        monkeypatch.setattr(
            telnyx_app,
            "TelnyxCallControlClient",
            partial(telnyx_client.TelnyxCallControlClient, base_url=telnyx.api_url),
        )
        app = _telnyx_app()
        async with app.router.lifespan_context(app):
            yield SimpleNamespace(telnyx=telnyx, webhook=webhook, call=call, voices=voices)


async def _until(condition: Callable[[], object]) -> None:
    async with asyncio.timeout(10):
        while not condition():  # noqa: ASYNC110 - looks at state that has no event
            await asyncio.sleep(0.01)


@pytest.mark.integration_socket
async def test_telnyx_app_calls_somebody_and_leaves_a_message(
    running_telnyx_app: SimpleNamespace,
) -> None:
    phone, telnyx = running_telnyx_app, running_telnyx_app.telnyx
    response = await phone.call("+15552223333")
    assert response.json() == {"call_control_id": "v3:call-1"}
    await phone.webhook("call.initiated")
    assert telnyx.commands == []

    await telnyx.person_answers()
    # These reports can arrive while the session still starts.
    await phone.webhook("call.answered")
    await phone.webhook("call.machine.detection.ended", result="machine")
    await phone.webhook("call.machine.greeting.ended", result="beep_detected")

    await _until(lambda: telnyx.call_is_over)
    assert phone.voices[0].synthesized_texts == [
        "Hi, this is EasyCat. Sorry I missed you. Goodbye!"
    ]
    assert telnyx.heard
    assert telnyx.commands == ["hangup"]


@pytest.mark.integration_socket
async def test_telnyx_app_answers_a_call(running_telnyx_app: SimpleNamespace) -> None:
    phone, telnyx = running_telnyx_app, running_telnyx_app.telnyx
    await phone.webhook("call.initiated", direction="incoming")
    await telnyx.person_answers()
    await phone.webhook("call.answered", direction="incoming")
    await _until(lambda: phone.voices)

    await telnyx.person_hangs_up()
    await phone.webhook("call.hangup", hangup_cause="normal_clearing")

    assert telnyx.commands == ["answer"]


@pytest.mark.integration_socket
async def test_telnyx_app_lets_several_phones_ring_until_all_lines_are_busy(
    running_telnyx_app: SimpleNamespace,
) -> None:
    phone, telnyx = running_telnyx_app, running_telnyx_app.telnyx
    placed = [await phone.call(f"+1555222333{digit}") for digit in range(3)]

    assert [response.status_code for response in placed] == [200, 200, 503]
    await phone.webhook("call.initiated", call_control_id="v3:call-9", direction="incoming")
    assert telnyx.commands == ["reject"]

    # A phone that nobody picks up frees its line.
    await phone.webhook("call.hangup", hangup_cause="no_answer")
    assert (await phone.call("+15552223339")).status_code == 200


@pytest.mark.integration_socket
async def test_telnyx_app_ends_a_call_whose_audio_failed(
    running_telnyx_app: SimpleNamespace,
) -> None:
    await running_telnyx_app.call("+15552223333")

    await running_telnyx_app.webhook("streaming.failed", failure_reason="connection_failed")

    assert running_telnyx_app.telnyx.commands == ["hangup"]


@pytest.mark.integration_socket
async def test_telnyx_app_counts_the_calls_that_it_is_placing(
    running_telnyx_app: SimpleNamespace,
) -> None:
    running_telnyx_app.telnyx.answers_a_dial_after_s = 0.1

    placed = await asyncio.gather(
        *(running_telnyx_app.call(f"+1555222333{digit}") for digit in range(4))
    )

    assert sorted(response.status_code for response in placed) == [200, 200, 503, 503]
