"""What every TTS provider with an HTTP API does, checked against real ``httpx`` responses."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable

import httpx
import pytest

from easycat.events import Error, ErrorStage, EventBus
from easycat.tts import create_tts
from easycat.tts._http_base import (
    FIRST_AUDIO_CHUNK_BYTES,
    STEADY_AUDIO_CHUNK_BYTES,
    _HTTPTTSBase,
)
from tests.tts._harness import extract_audio_chunks

pytestmark = pytest.mark.parametrize(
    "spec", ["openai/gpt-4o-mini-tts", "elevenlabs/eleven_v3"], ids=["openai", "elevenlabs"]
)

PIECE = bytes(960)


class Body(httpx.AsyncByteStream):
    """A response body that gives *pieces*, and with ``hold`` stays open until it is closed.

    A real connection fails a pending read when the response is closed, and so does this.
    """

    def __init__(self, *pieces: bytes, hold: bool = False, drop: bool = False) -> None:
        self.pieces = pieces
        self.read = 0
        self.closed = asyncio.Event()
        self._hold = hold
        self._drop = drop

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for piece in self.pieces:
            if self.closed.is_set():
                raise httpx.ReadError("closed")
            self.read += 1
            yield piece
        if self._hold:
            await self.closed.wait()
        if self._hold or self._drop:
            raise httpx.ReadError("connection lost")

    async def aclose(self) -> None:
        self.closed.set()


class Api:
    """A provider of *spec* on top of scripted responses, and the errors it reports."""

    def __init__(self, spec: str) -> None:
        self.bus = EventBus()
        self.errors: list[Error] = []
        self.bus.subscribe(Error, self.errors.append)
        self.requests: list[httpx.Request] = []
        self.answer: Callable[[httpx.Request], object] = lambda _request: Body()
        provider = create_tts(spec, api_key="k", event_bus=self.bus)
        assert isinstance(provider, _HTTPTTSBase)
        self.tts = provider
        self.tts._client = httpx.AsyncClient(
            base_url="https://api.test", transport=httpx.MockTransport(self._handle)
        )

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answer(request)
        if asyncio.iscoroutine(answer):
            answer = await answer
        if isinstance(answer, Body):
            return httpx.Response(200, stream=answer)
        assert isinstance(answer, httpx.Response)
        return answer

    async def speak(self, body: Body, text: str = "Hello") -> list[bytes]:
        self.answer = lambda _request: body
        events = [event async for event in self.tts.synthesize(text)]
        return [chunk.data for chunk in extract_audio_chunks(events)]

    async def reported(self) -> list[Error]:
        await self.tts._drain_emit_tasks()
        return self.errors


@pytest.fixture
async def api(spec: str) -> AsyncIterator[Api]:
    api = Api(spec)
    yield api
    await api.tts.close()


async def test_first_chunk_is_short_and_nothing_is_lost(api: Api) -> None:
    source = b"".join(bytes([index]) * 480 for index in range(13))
    pieces = [source[start : start + 480] for start in range(0, len(source), 480)]

    chunks = await api.speak(Body(b"", *pieces, b""))

    assert [len(chunk) for chunk in chunks] == [
        FIRST_AUDIO_CHUNK_BYTES,
        STEADY_AUDIO_CHUNK_BYTES,
        480,
    ]
    assert b"".join(chunks) == source


async def test_is_active_while_it_speaks(api: Api) -> None:
    api.answer = lambda _request: Body(PIECE)
    assert not api.tts.is_active
    async for _event in api.tts.synthesize("Hello"):
        assert api.tts.is_active
    assert not api.tts.is_active


async def test_cancel_closes_the_response_at_once(api: Api) -> None:
    body = Body(*[PIECE] * 20)
    api.answer = lambda _request: body
    events = 0
    async for _event in api.tts.synthesize("a long text"):
        events += 1
        if events == 2:
            await api.tts.cancel()
            # Not only when the consumer comes back for more.
            assert body.closed.is_set()
            assert not api.tts.is_active

    assert events == 2
    assert api.tts.is_cancelled
    assert body.read == 6
    assert await api.reported() == []


async def test_stop_ends_the_utterance_without_an_error(api: Api) -> None:
    body = Body(PIECE, hold=True)
    api.answer = lambda _request: body
    speech = api.tts.synthesize("a long text")
    await anext(speech)
    rest = asyncio.ensure_future(anext(speech, None))
    await asyncio.sleep(0)

    await api.tts.stop()

    assert await asyncio.wait_for(rest, 1) is None
    assert body.closed.is_set()
    assert not api.tts.is_cancelled
    assert not api.tts.is_active
    assert await api.reported() == []


async def test_stop_before_the_response_plays_nothing(api: Api) -> None:
    asked = asyncio.Event()
    answer_now = asyncio.Event()

    async def answer_late() -> Body:
        asked.set()
        await answer_now.wait()
        return Body(PIECE)

    api.answer = lambda _request: answer_late()
    speech = api.tts.synthesize("Hello")
    first = asyncio.ensure_future(anext(speech, None))
    await asked.wait()

    await api.tts.stop()
    answer_now.set()

    assert await asyncio.wait_for(first, 1) is None


async def test_a_lost_connection_is_reported_also_after_an_earlier_stop(api: Api) -> None:
    await api.tts.stop()

    with pytest.raises(httpx.ReadError):
        await api.speak(Body(PIECE, drop=True))

    [error] = await api.reported()
    assert isinstance(error.exception, httpx.ReadError)


async def test_a_consumer_that_leaves_closes_the_response(api: Api) -> None:
    body = Body(PIECE, hold=True)
    api.answer = lambda _request: body
    speech = api.tts.synthesize("Hello")
    await anext(speech)

    await speech.aclose()  # type: ignore[attr-defined]

    assert body.closed.is_set()
    assert not api.tts.is_active


@pytest.mark.parametrize("status", [302, 401, 429, 500])
async def test_a_refused_request_is_reported_with_its_answer(
    api: Api, spec: str, status: int
) -> None:
    api.answer = lambda _request: httpx.Response(status, stream=Body(b"invalid api key"))

    with pytest.raises(httpx.HTTPStatusError):
        await anext(aiter(api.tts.synthesize("Hello")))

    [error] = await api.reported()
    assert error.stage == ErrorStage.TTS
    assert error.provider == spec.split("/")[0]
    notes = error.exception.__notes__
    assert f"http_status={status}" in notes
    assert "body=invalid api key" in notes


async def test_errors_are_raised_without_an_event_bus(spec: str) -> None:
    tts = create_tts(spec, api_key="k")
    assert isinstance(tts, _HTTPTTSBase)
    tts._client = httpx.AsyncClient(
        base_url="https://api.test",
        transport=httpx.MockTransport(lambda _request: httpx.Response(500)),
    )
    with pytest.raises(httpx.HTTPStatusError):
        await anext(aiter(tts.synthesize("Hello")))
    await tts.close()


async def test_close_closes_the_client(api: Api) -> None:
    await api.tts.close()
    assert api.tts._client.is_closed


async def test_warmup_sends_one_free_request(api: Api) -> None:
    api.answer = lambda _request: httpx.Response(200)
    await api.tts.warmup()

    [request] = api.requests
    assert request.method == "GET"
    assert request.url.path == api.tts._warmup_path


async def test_a_failed_warmup_does_not_stop_the_session(api: Api) -> None:
    def refuse(_request: httpx.Request) -> object:
        raise httpx.ConnectError("boom")

    api.answer = refuse
    await api.tts.warmup()


async def test_warmup_has_a_time_limit(api: Api) -> None:
    api.tts._warmup_timeout_s = 0.01
    api.answer = lambda _request: asyncio.Event().wait()
    await asyncio.wait_for(api.tts.warmup(), 1)
