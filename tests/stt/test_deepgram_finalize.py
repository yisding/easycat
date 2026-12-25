"""How Deepgram Nova ends a turn: it asks for the rest with "Finalize", and keeps the socket.

What Deepgram Nova and OpenAI Realtime have in common is in ``test_persistent_socket.py``.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from easycat.events import STTEventType
from easycat.stt.deepgram import DeepgramSTT, DeepgramSTTConfig
from tests.stt._fake_socket import FakeServer, NovaSocket, until
from tests.stt.helpers import collect_stt_events, generate_pcm_sine, make_audio_chunks

_FIRST, _SECOND = make_audio_chunks(generate_pcm_sine(duration_ms=200))
_BARE_ANSWER = {"from_finalize": True}
"""An answer to "Finalize" without the words. They can still be on their way."""


class _LastWordsSocket(NovaSocket):
    """Gives out one more final while it closes, as the websockets library does with a frame
    that arrived before ``close()`` was done."""

    async def close(self) -> None:
        if self.close_code is None:
            self.push(self.final("the real end"))
        await super().close()


def _stt(*sockets: NovaSocket, timeout: float = 5.0) -> tuple[DeepgramSTT, FakeServer]:
    server = FakeServer(*sockets)
    config = DeepgramSTTConfig(api_key="k", final_transcript_timeout_s=timeout, ws_connect=server)
    return DeepgramSTT(config), server


async def _events(stt: DeepgramSTT) -> list[tuple[STTEventType, str]]:
    return [(event.type, event.text) async for event in stt.events()]


async def _finals(stt: DeepgramSTT) -> list[str]:
    return [text for kind, text in await _events(stt) if kind is STTEventType.FINAL]


async def _next_turn(stt: DeepgramSTT) -> list[str]:
    return [event.text for event in await collect_stt_events(stt, [_FIRST])]


async def _soon(task: asyncio.Task[Any]) -> None:
    """The task must end long before the five seconds that the provider waits for a final."""
    await asyncio.wait_for(task, timeout=1)


# ── The answer ───────────────────────────────────────────────────


async def test_a_commit_sends_finalize() -> None:
    stt, _ = _stt(socket := NovaSocket())
    assert await stt.commit_segment() is False, "there is no stream yet"
    await stt.start_stream()

    assert await stt.commit_segment() is True

    assert {"type": "Finalize"} in socket.sent
    await stt.aclose()


async def test_the_end_waits_for_the_answer_and_not_for_any_final() -> None:
    stt, _ = _stt(socket := NovaSocket(answers=False))
    await stt.start_stream()
    await stt.send_audio(_FIRST)
    ending = asyncio.create_task(stt.end_stream())
    await until(lambda: socket.commits == 1)

    socket.push(socket.result("a natural segment", is_final=True))
    await asyncio.sleep(0)
    assert not ending.done()

    socket.push(socket.final("and its tail"))
    await _soon(ending)
    assert await _finals(stt) == ["a natural segment", "and its tail"]
    await stt.aclose()


async def test_the_end_uses_the_finalize_that_is_still_open() -> None:
    stt, _ = _stt(socket := NovaSocket(answers=False))
    await stt.start_stream()
    await stt.send_audio(_FIRST)
    assert await stt.commit_segment()

    ending = asyncio.create_task(stt.end_stream())
    await asyncio.sleep(0)
    socket.push(socket.final("the tail"))
    await _soon(ending)

    assert socket.commits == 1
    assert stt._ws is not None
    assert stt._ws.is_connected
    await stt.aclose()


async def test_audio_after_a_commit_gets_its_own_finalize() -> None:
    stt, _ = _stt(socket := NovaSocket(answers=False))
    await stt.start_stream()
    await stt.send_audio(_FIRST)
    assert await stt.commit_segment()
    await stt.send_audio(_SECOND)

    ending = asyncio.create_task(stt.end_stream())
    await asyncio.sleep(0)
    assert socket.commits == 1, "one at a time"

    socket.push(_BARE_ANSWER)
    await until(lambda: socket.commits == 2)
    socket.push(_BARE_ANSWER)
    await _soon(ending)
    await stt.aclose()


# ── No words in time ─────────────────────────────────────────────


async def test_a_bare_answer_ends_the_turn_with_the_last_partial() -> None:
    """The socket is closed too, because the words can still arrive on it."""
    stt, _ = _stt(socket := NovaSocket(answers=False))
    await stt.start_stream()
    await stt.send_audio(_FIRST)
    socket.push(socket.result("almost all", is_final=False))
    ending = asyncio.create_task(stt.end_stream())
    await until(lambda: socket.commits == 1)

    socket.push(_BARE_ANSWER)
    await _soon(ending)

    assert stt._ws is None
    assert socket.close_code == 1000
    assert await _events(stt) == [
        (STTEventType.PARTIAL, "almost all"),
        (STTEventType.FINAL, "almost all"),
    ]
    await stt.aclose()


async def test_no_answer_ends_the_turn_with_the_last_partial() -> None:
    silent, working = NovaSocket(answers=False), NovaSocket()
    stt, server = _stt(silent, working, timeout=0.01)
    await stt.start_stream()
    await stt.send_audio(_FIRST)
    silent.push(silent.result("almost all", is_final=False))

    await stt.end_stream()

    assert silent.close_code == 1000
    assert await _events(stt) == [
        (STTEventType.PARTIAL, "almost all"),
        (STTEventType.FINAL, "almost all"),
    ]
    assert await _next_turn(stt) == ["turn 1"]
    assert len(server.urls) == 2
    await stt.aclose()


async def test_a_finalize_that_cannot_be_sent_ends_the_turn_with_the_last_partial(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stt, _ = _stt(socket := NovaSocket(answers=False))
    await stt.start_stream()
    await stt.send_audio(_FIRST)
    socket.push(socket.result("almost all", is_final=False))
    await asyncio.sleep(0)

    async def fail(payload: dict[str, Any], *, label: str) -> bool:
        assert (payload, label) == ({"type": "Finalize"}, "Deepgram Finalize")
        return False

    monkeypatch.setattr(stt, "_send_json_control", fail)
    await stt.end_stream()

    assert await _finals(stt) == ["almost all"]
    assert stt._partial_text == ""
    assert socket.close_code == 1000


@pytest.mark.parametrize("bare_answer", [True, False])
async def test_words_that_arrive_while_the_socket_closes_replace_the_partial(
    bare_answer: bool,
) -> None:
    """The turn gets the real final once, and the next turn does not get it."""
    socket = _LastWordsSocket(answers=False)
    stt, _ = _stt(socket, NovaSocket(), timeout=5.0 if bare_answer else 0.01)
    await stt.start_stream()
    await stt.send_audio(_FIRST)
    socket.push(socket.result("almost all", is_final=False))
    ending = asyncio.create_task(stt.end_stream())
    await until(lambda: socket.commits == 1)

    if bare_answer:
        socket.push(_BARE_ANSWER)
    await _soon(ending)

    assert await _finals(stt) == ["the real end"]
    assert await _next_turn(stt) == ["turn 1"]
    await stt.aclose()


async def test_words_that_arrive_too_late_do_not_go_to_the_next_turn() -> None:
    late, working = NovaSocket(answers=False), NovaSocket()
    stt, server = _stt(late, working)
    await stt.start_stream()
    await stt.send_audio(_FIRST)
    ending = asyncio.create_task(stt.end_stream())
    await until(lambda: late.commits == 1)
    late.push(_BARE_ANSWER)
    await _soon(ending)

    late.push(late.final("of the first turn"))

    assert await _next_turn(stt) == ["turn 1"]
    assert len(server.urls) == 2
    await stt.aclose()


# ── The connection drops before the answer ───────────────────────


async def test_the_new_connection_gets_its_own_finalize() -> None:
    dropped, new = NovaSocket(answers=False), NovaSocket()
    stt, server = _stt(dropped, new)
    await stt.start_stream()
    await stt.send_audio(_FIRST)
    dropped.push(dropped.result("before the drop", is_final=False))
    await asyncio.sleep(0)
    assert await stt.commit_segment()
    dropped.drop()
    await until(lambda: len(server.urls) == 2)

    await stt.send_audio(_SECOND)
    await stt.end_stream()

    assert new.commits == 1
    assert await _finals(stt) == ["before the drop", "turn 1"]
    await stt.aclose()


async def test_the_end_does_not_wait_for_the_answer_of_a_dropped_connection() -> None:
    dropped, new = NovaSocket(answers=False), NovaSocket()
    stt, server = _stt(dropped, new)
    await stt.start_stream()
    await stt.send_audio(_FIRST)
    ending = asyncio.create_task(stt.end_stream())
    await until(lambda: dropped.commits == 1)

    dropped.drop()
    await _soon(ending)

    assert len(server.urls) == 2
    assert new.commits == 0, "the new connection has no audio yet"
    await stt.aclose()
