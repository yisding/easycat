"""The WebSocket that connects again by itself."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any, Self
from unittest.mock import AsyncMock, patch

import pytest
from websockets.exceptions import ConnectionClosed, ConnectionClosedOK
from websockets.frames import Close

from easycat._internal.logging import WEBSOCKET_CLIENT_LOGGER
from easycat.events import EventBus, ReconnectAttempt, ReconnectFailure, ReconnectSuccess
from easycat.reconnecting_ws import ReconnectConfig, ReconnectingWebSocket, connect_until_stopped


class FakeConnection:
    """Gives *messages*. Then it drops, or it is closed with *close_code*, or it goes on."""

    def __init__(
        self, *messages: str | bytes, drops: bool = False, close_code: int | None = None
    ) -> None:
        self.messages = list(messages)
        self.drops = drops
        self.close_code = close_code
        self.sent: list[str | bytes] = []
        self.close = AsyncMock()

    async def send(self, message: str | bytes) -> None:
        self.sent.append(message)

    async def recv(self) -> str | bytes:
        return self.messages.pop(0)

    async def __aiter__(self) -> AsyncIterator[str | bytes]:
        for message in self.messages:
            yield message
        if self.drops:
            raise ConnectionClosed(Close(1006, "abnormal"), None)


def _connector(*results: Any) -> AsyncMock:
    """A server that answers one attempt after the other with a connection or an error."""
    return AsyncMock(side_effect=results)


_DOWN = ConnectionError("the server is down")


def _make(connect: Any = None, *, max_retries: int = 0, **options: Any) -> ReconnectingWebSocket:
    config = ReconnectConfig(
        max_retries=max_retries, base_delay=0.001, max_delay=0.001, jitter_factor=0.0
    )
    return ReconnectingWebSocket("wss://server.test", config, connect_fn=connect, **options)


async def _connected(*results: Any, **options: Any) -> ReconnectingWebSocket:
    ws = _make(_connector(*results), **options)
    await ws.connect()
    return ws


async def _read(ws: ReconnectingWebSocket) -> list[str | bytes]:
    return [message async for message in ws.recv_iter()]


async def _until(condition: Any) -> None:
    for _ in range(100):
        if condition():
            return
        await asyncio.sleep(0)
    pytest.fail("it did not happen")


# ── Settings ─────────────────────────────────────────────────────

_NAN, _INF, _TOO_BIG = float("nan"), float("inf"), 10**1000


@pytest.mark.parametrize(
    ("field", "values"),
    [
        ("max_retries", [-2, True]),
        ("base_delay", [0.0, -0.1, _NAN, _INF, _TOO_BIG]),
        ("max_delay", [0.0, _NAN, _INF, _TOO_BIG]),
        ("backoff_factor", [0.99, _NAN, _INF, _TOO_BIG]),
        ("jitter_factor", [-0.01, 1.01, True, _NAN, _INF, _TOO_BIG]),
    ],
)
def test_a_setting_without_a_meaning_is_refused(field: str, values: list[Any]) -> None:
    for value in values:
        with pytest.raises(ValueError, match=field):
            ReconnectConfig(**{field: value})


def test_the_longest_wait_is_not_shorter_than_the_first() -> None:
    with pytest.raises(ValueError, match="max_delay"):
        ReconnectConfig(base_delay=10.0, max_delay=5.0)


@pytest.mark.parametrize(
    ("jitter", "random", "expected"),
    [
        (0.0, 1.0, [1.0, 2.0, 3.0]),
        (0.5, 0.0, [0.5, 1.0, 1.5]),
        (0.5, 1.0, [1.5, 3.0, 3.0]),
    ],
    ids=["no jitter", "shortest", "longest"],
)
async def test_the_waits_get_longer_up_to_the_maximum(
    jitter: float, random: float, expected: list[float]
) -> None:
    config = ReconnectConfig(
        max_retries=3, base_delay=1.0, max_delay=3.0, backoff_factor=2.0, jitter_factor=jitter
    )
    ws = ReconnectingWebSocket("wss://server.test", config, connect_fn=_connector(*[_DOWN] * 4))

    with (
        patch("easycat.reconnecting_ws.random.random", return_value=random),
        patch.object(ws, "_backoff_or_close", AsyncMock()) as wait,
        pytest.raises(ConnectionError),
    ):
        await ws.connect()

    assert [call.args[0] for call in wait.await_args_list] == expected


# ── Connecting ───────────────────────────────────────────────────


async def test_it_connects_with_the_websockets_package_and_a_quiet_logger() -> None:
    config = ReconnectConfig(extra_headers={"Authorization": "k"})
    ws = ReconnectingWebSocket("wss://server.test", config)
    connection = FakeConnection()

    with patch("easycat.reconnecting_ws.websockets.connect", new_callable=AsyncMock) as connect:
        connect.return_value = connection
        await ws.connect()

    connect.assert_awaited_once_with(
        "wss://server.test",
        additional_headers={"Authorization": "k"},
        logger=WEBSOCKET_CLIENT_LOGGER,
    )
    assert ws._ws is connection


@pytest.mark.parametrize(("failures", "max_retries"), [(0, 0), (2, 2), (4, -1)])
async def test_connect_tries_again_until_it_works(failures: int, max_retries: int) -> None:
    connect = _connector(*[_DOWN] * failures, FakeConnection())
    prepare = AsyncMock()
    ws = _make(connect, max_retries=max_retries, on_reconnect=prepare)

    await ws.connect()

    assert ws.is_connected
    assert connect.await_count == failures + 1
    # The caller prepares the connection itself when the first attempt works.
    assert prepare.await_count == (1 if failures else 0)


async def test_connect_gives_up_after_the_last_attempt() -> None:
    bus = EventBus()
    events: list[Any] = []
    for event_type in (ReconnectAttempt, ReconnectFailure, ReconnectSuccess):
        bus.subscribe(event_type, events.append)
    give_up = AsyncMock()
    ws = _make(
        _connector(_DOWN, _DOWN),
        max_retries=1,
        event_bus=bus,
        provider_name="mine",
        on_give_up=give_up,
    )

    with pytest.raises(ConnectionError, match="Failed to connect after 2 attempts"):
        await ws.connect()

    give_up.assert_awaited_once()
    first, second, failure = events
    assert (first.provider, first.attempt, second.attempt) == ("mine", 1, 2)
    assert isinstance(failure, ReconnectFailure)
    assert (failure.provider, failure.error) == ("mine", "the server is down")


async def test_the_event_bus_hears_of_a_connection() -> None:
    bus = EventBus()
    events: list[Any] = []
    bus.subscribe(ReconnectAttempt, events.append)
    bus.subscribe(ReconnectSuccess, events.append)

    await _connected(FakeConnection(), event_bus=bus, provider_name="mine")

    attempt, success = events
    assert isinstance(attempt, ReconnectAttempt) and isinstance(success, ReconnectSuccess)
    assert (attempt.provider, attempt.attempt, success.provider) == ("mine", 1, "mine")


async def test_it_does_not_connect_twice() -> None:
    connection = FakeConnection()
    ws = await _connected(connection)

    await ws.connect()

    assert ws._ws is connection
    connection.close.assert_not_awaited()


async def test_it_is_not_connected_after_the_server_closed() -> None:
    connection = FakeConnection()
    ws = _make(_connector(connection))
    assert not ws.is_connected
    await ws.connect()
    assert ws.is_connected

    connection.close_code = 1000
    assert not ws.is_connected


# ── Sending, receiving and closing ───────────────────────────────


async def test_messages_go_both_ways() -> None:
    connection = FakeConnection("one", b"two")
    ws = await _connected(connection)

    await ws.send("hello")
    await ws.send(b"\x00\x01")

    assert connection.sent == ["hello", b"\x00\x01"]
    assert await _read(ws) == ["one", b"two"]
    assert await ws.recv() == "one"


async def test_nothing_works_before_connect() -> None:
    ws = _make()
    for action in (ws.send("hello"), ws.recv(), _read(ws)):
        with pytest.raises(RuntimeError, match="not connected"):
            await action


async def test_close_is_for_good() -> None:
    connection = FakeConnection()
    ws = await _connected(connection)

    await ws.close()

    connection.close.assert_awaited_once()
    assert not ws.is_connected
    assert await _read(ws) == []
    for action in (ws.connect(), ws.send("hello")):
        with pytest.raises(RuntimeError, match="has been closed"):
            await action


async def test_close_works_before_connect() -> None:
    ws = _make()
    await ws.close()
    with pytest.raises(RuntimeError, match="has been closed"):
        await ws.connect()


# ── A connection that drops ──────────────────────────────────────


async def test_the_messages_go_on_over_a_new_connection() -> None:
    prepare = AsyncMock()
    ws = await _connected(
        FakeConnection("one", "two", drops=True),
        FakeConnection("three"),
        max_retries=1,
        on_reconnect=prepare,
    )

    assert await _read(ws) == ["one", "two", "three"]
    prepare.assert_awaited_once()


async def test_a_server_that_accepts_and_drops_is_not_tried_forever() -> None:
    ws = await _connected(
        FakeConnection("one", drops=True),
        FakeConnection("two", drops=True),
        max_retries=1,
        on_reconnect=AsyncMock(),
    )

    assert await _read(ws) == ["one", "two"]

    assert ws.died_abnormally
    assert ws.reconnect_attempts_exhausted == 1
    assert ws.reconnect_exhaustion_reason == "successful reconnect cycle budget"


@pytest.mark.parametrize("error_policy", ["continue", "raise"])
async def test_after_the_last_failed_attempt_the_messages_end_and_a_send_fails_at_once(
    error_policy: Any,
) -> None:
    """The iterator does not raise, also when a handler of the event bus does."""
    bus = EventBus(handler_error_policy=error_policy)
    bus.subscribe(ReconnectFailure, AsyncMock(side_effect=RuntimeError("handler failed")))
    ws = await _connected(
        FakeConnection("one", drops=True),
        _DOWN,
        _DOWN,
        max_retries=1,
        event_bus=bus,
        on_reconnect=AsyncMock(),
    )
    ws._send_wait_timeout = 60

    assert await _read(ws) == ["one"]

    assert ws.died_abnormally
    assert ws.reconnect_attempts_exhausted == 2
    assert ws.reconnect_exhaustion_reason == "failed reconnect attempts"
    async with asyncio.timeout(1):
        with pytest.raises(RuntimeError, match="not connected"):
            await ws.send("hello")


async def test_a_later_connect_clears_the_failure() -> None:
    ws = await _connected(
        FakeConnection(drops=True), FakeConnection(), max_retries=0, on_reconnect=AsyncMock()
    )
    await _read(ws)
    assert ws.died_abnormally

    await ws.connect()

    assert not ws.died_abnormally
    assert ws.reconnect_attempts_exhausted is None
    assert ws.reconnect_exhaustion_reason is None


async def test_a_server_that_closes_normally_counts_as_a_drop() -> None:
    dropped = AsyncMock()
    ws = await _connected(
        FakeConnection(close_code=1000), on_reconnect=AsyncMock(), on_disconnect=dropped
    )

    assert await _read(ws) == []

    dropped.assert_awaited_once()
    assert ws.died_abnormally
    assert ws.reconnect_attempts_exhausted == 0
    assert ws.reconnect_exhaustion_reason == "successful reconnect cycle budget"


@pytest.mark.parametrize(
    ("connection", "error", "abnormal"),
    [
        (lambda: FakeConnection("one", close_code=1000), ConnectionClosedOK, False),
        (lambda: FakeConnection("one", drops=True), ConnectionClosed, True),
    ],
    ids=["normal close", "drop"],
)
async def test_without_a_hook_to_prepare_a_new_connection_the_drop_is_raised(
    connection: Any, error: type[Exception], abnormal: bool
) -> None:
    ws = await _connected(connection(), max_retries=3)
    messages = []

    with pytest.raises(error):
        async for message in ws.recv_iter():
            messages.append(message)

    assert messages == ["one"]
    assert not ws.is_connected
    assert ws.died_abnormally is abnormal
    assert ws.reconnect_attempts_exhausted == (0 if abnormal else None)
    assert ws.reconnect_exhaustion_reason == ("no on_reconnect callback" if abnormal else None)


@pytest.mark.parametrize("hooks", [{}, {"on_reconnect": AsyncMock()}])
async def test_after_close_the_messages_just_end(hooks: dict[str, Any]) -> None:
    connect, dropped = _connector(FakeConnection("one", drops=True)), AsyncMock()
    ws = _make(connect, max_retries=3, on_disconnect=dropped, **hooks)
    await ws.connect()
    messages = []

    async for message in ws.recv_iter():
        messages.append(message)
        await ws.close()

    assert messages == ["one"]
    assert not ws.died_abnormally
    connect.assert_awaited_once()
    dropped.assert_not_awaited()


async def test_the_disconnect_hook_can_close() -> None:
    connect = _connector(FakeConnection(drops=True))
    ws = _make(
        connect,
        max_retries=3,
        on_reconnect=AsyncMock(),
        on_disconnect=lambda _drop: ws.close(),
    )
    await ws.connect()

    assert await _read(ws) == []
    connect.assert_awaited_once()


async def test_close_ends_the_wait_between_two_attempts() -> None:
    old = FakeConnection("one", drops=True)
    prepare, dropped = AsyncMock(), AsyncMock()
    connect = _connector(old, _DOWN)
    config = ReconnectConfig(max_retries=2, base_delay=60, max_delay=60)
    ws = ReconnectingWebSocket(
        "wss://server.test",
        config,
        connect_fn=connect,
        on_reconnect=prepare,
        on_disconnect=dropped,
    )
    await ws.connect()
    reading = asyncio.create_task(_read(ws))
    await _until(
        lambda: "websocket_reconnect_backoff" in {task.get_name() for task in asyncio.all_tasks()}
    )

    async with asyncio.timeout(1):
        await ws.close()
        assert await reading == ["one"]

    dropped.assert_awaited_once()
    prepare.assert_not_awaited()
    old.close.assert_awaited_once()
    assert not ws.died_abnormally
    assert ws.reconnect_attempts_exhausted is None


@pytest.mark.parametrize("connection", [FakeConnection(), None], ids=["connects", "fails"])
async def test_an_attempt_that_ends_after_close_is_the_last(
    connection: FakeConnection | None,
) -> None:
    async def close_then_answer(*_args: Any, **_headers: Any) -> Any:
        await ws.close()
        if connection is None:
            raise _DOWN
        return connection

    connect = AsyncMock(side_effect=close_then_answer)
    ws = _make(connect, max_retries=3)

    with pytest.raises(ConnectionError, match="closed during reconnect"):
        await ws.connect()

    connect.assert_awaited_once()
    if connection is not None:
        connection.close.assert_awaited_once()


# ── Sending while a new connection is on its way ─────────────────


class _Reconnect:
    """The first connection has dropped. The second one arrives when the test says so."""

    def __init__(self, **options: Any) -> None:
        self.old, self.new = FakeConnection(drops=True), FakeConnection()
        self.arrive = asyncio.Event()
        self._waiting = asyncio.Event()
        self.ws = _make(self._connect, max_retries=1, **{"on_reconnect": AsyncMock(), **options})

    async def _connect(self, *_args: Any, **_headers: Any) -> FakeConnection:
        if not self.ws._ever_connected:
            return self.old
        self._waiting.set()
        await self.arrive.wait()
        return self.new

    async def __aenter__(self) -> Self:
        await self.ws.connect()
        self._reading = asyncio.create_task(_read(self.ws))
        await self._waiting.wait()
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.ws.close()
        await self._reading


async def _start(sending: Any) -> asyncio.Task[Any]:
    """Start a send and see that it waits."""
    task = asyncio.create_task(sending)
    await asyncio.sleep(0)
    assert not task.done()
    return task


async def test_a_send_waits_for_the_new_connection() -> None:
    async with _Reconnect() as reconnect:
        sending = await _start(reconnect.ws.send("hello"))

        reconnect.arrive.set()
        await sending

        assert reconnect.new.sent == ["hello"]
        assert reconnect.old.sent == []


async def test_a_send_does_not_wait_longer_than_its_limit() -> None:
    async with _Reconnect() as reconnect:
        reconnect.ws._send_wait_timeout = 0.01
        with pytest.raises(RuntimeError, match="not connected"):
            await reconnect.ws.send("hello")


async def test_close_ends_the_wait_of_a_send() -> None:
    async with _Reconnect() as reconnect:
        sending = await _start(reconnect.ws.send("hello"))
        await reconnect.ws.close()

        # Which one depends on whether the send or the close runs first.
        with pytest.raises((RuntimeError, TimeoutError, asyncio.CancelledError)):
            await sending
        assert reconnect.old.sent == reconnect.new.sent == []


async def test_the_reconnect_hook_sends_first() -> None:
    prepared, go_on = asyncio.Event(), asyncio.Event()

    async def prepare() -> None:
        await reconnect.ws.send("session.update")
        prepared.set()
        await go_on.wait()

    reconnect = _Reconnect(on_reconnect=prepare)
    async with reconnect:
        reconnect.arrive.set()
        await prepared.wait()
        sending = await _start(reconnect.ws.send("audio.append"))
        assert reconnect.new.sent == ["session.update"]

        go_on.set()
        await sending
        assert reconnect.new.sent == ["session.update", "audio.append"]


async def test_a_prepared_message_is_made_after_the_reconnect_hook() -> None:
    """The hook resets an encoder, and the next frame must come from the fresh one."""
    encoder = "old"

    async def reset() -> None:
        nonlocal encoder
        encoder = "fresh"

    async with _Reconnect(on_reconnect=reset) as reconnect:
        sending = await _start(reconnect.ws.send_prepared(lambda: encoder))
        reconnect.arrive.set()

        assert await sending is True
        assert reconnect.new.sent == ["fresh"]


async def test_a_task_that_the_hook_started_must_wait_like_the_others() -> None:
    go_on = asyncio.Event()
    tasks: list[asyncio.Task[Any]] = []

    async def shortcut_later() -> Any:
        await go_on.wait()
        return reconnect.ws._reconnect_callback_connection()

    async def prepare() -> None:
        assert reconnect.ws._reconnect_callback_connection() is reconnect.new
        tasks.append(asyncio.create_task(shortcut_later()))

    reconnect = _Reconnect(on_reconnect=prepare)
    async with reconnect:
        reconnect.arrive.set()
        await reconnect.ws.send("hello")
        go_on.set()
        assert await tasks[0] is None


# ── Connections that nobody wants any more are closed ────────────


async def test_a_handler_that_refuses_the_connection_closes_it() -> None:
    bus = EventBus(handler_error_policy="raise")
    bus.subscribe(ReconnectSuccess, AsyncMock(side_effect=RuntimeError("handler failed")))
    connection = FakeConnection()
    connect = _connector(connection)
    ws = _make(connect, max_retries=3, event_bus=bus)

    with pytest.raises(RuntimeError, match="handler failed"):
        await ws.connect()

    connect.assert_awaited_once()
    connection.close.assert_awaited_once()
    assert not ws.is_connected


async def test_a_reconnect_hook_that_fails_closes_the_connection() -> None:
    bus = EventBus()
    success = AsyncMock()
    bus.subscribe(ReconnectSuccess, success)
    connection = FakeConnection()
    connect = _connector(_DOWN, connection)
    prepare = AsyncMock(side_effect=RuntimeError("could not prepare"))
    ws = _make(connect, max_retries=3, event_bus=bus, on_reconnect=prepare)

    with pytest.raises(RuntimeError, match="could not prepare"):
        await ws.connect()

    assert connect.await_count == 2
    connection.close.assert_awaited_once()
    success.assert_not_awaited()
    assert not ws.is_connected


@pytest.mark.parametrize("next_step", ["close", "connect"])
async def test_a_refused_connection_that_did_not_close_is_closed_later(next_step: str) -> None:
    bus = EventBus(handler_error_policy="raise")
    bus.subscribe(ReconnectSuccess, AsyncMock(side_effect=[RuntimeError("handler failed"), None]))
    refused, second = FakeConnection(), FakeConnection()
    refused.close.side_effect = [RuntimeError("close failed"), None]
    ws = _make(_connector(refused, second), event_bus=bus)
    with pytest.raises(RuntimeError, match="handler failed"):
        await ws.connect()

    await getattr(ws, next_step)()

    assert refused.close.await_count == 2
    assert ws._pending_connection_closes == []
    assert ws.is_connected is (next_step == "connect")


@pytest.mark.parametrize("failure", [RuntimeError("close failed"), asyncio.CancelledError()])
async def test_close_can_be_called_again_after_it_failed(failure: BaseException) -> None:
    connection = FakeConnection()
    connection.close.side_effect = [failure, None]
    ws = await _connected(connection)

    with pytest.raises(RuntimeError, match="connection cleanup is incomplete"):
        await ws.close()
    # A cancellation from inside the connection is not one of the caller.
    assert asyncio.current_task().cancelling() == 0

    await ws.close()
    assert connection.close.await_count == 2


async def test_close_can_be_called_again_after_the_caller_was_cancelled() -> None:
    connection = FakeConnection()
    started = asyncio.Event()

    async def hang() -> None:
        started.set()
        await asyncio.Future()

    connection.close.side_effect = hang
    ws = await _connected(connection)
    closing = asyncio.create_task(ws.close())
    await started.wait()
    closing.cancel()
    with pytest.raises(asyncio.CancelledError):
        await closing

    connection.close.side_effect = None
    await ws.close()
    assert connection.close.await_count == 2


@pytest.mark.parametrize("close_fails", [False, True])
async def test_a_connection_that_arrives_after_close_is_closed(close_fails: bool) -> None:
    """The connector does not listen to its cancellation, and close() does not wait for it."""
    started, release = asyncio.Event(), asyncio.Event()
    late = FakeConnection()
    late.close.side_effect = [RuntimeError("close failed") if close_fails else None, None]

    async def stubborn_connect(*_args: Any, **_headers: Any) -> FakeConnection:
        started.set()
        try:
            await asyncio.Future()
        except asyncio.CancelledError:
            await release.wait()
        return late

    ws = _make(stubborn_connect, max_retries=-1)
    connecting = asyncio.create_task(ws.connect())
    await started.wait()
    async with asyncio.timeout(1):
        await ws.close()
        with pytest.raises(ConnectionError, match="closed during reconnect"):
            await connecting

    release.set()
    await _until(lambda: late.close.await_count == 1)
    await _until(lambda: ws._background_tasks.empty)

    await ws.close()
    assert late.close.await_count == (2 if close_fails else 1)


async def test_two_attempts_at_once_get_their_own_connection() -> None:
    ws = _make()
    gates = [asyncio.Event(), asyncio.Event()]
    connections = [FakeConnection(), FakeConnection()]

    async def connect(number: int) -> Any:
        await gates[number].wait()
        return connections[number]

    attempts = []
    for number in (0, 1):
        attempts.append(asyncio.create_task(ws._connect_attempt_or_close(connect(number))))
        await asyncio.sleep(0)
    for gate in gates:
        gate.set()

    assert await asyncio.gather(*attempts) == connections
    assert ws._background_tasks.empty


# ── connect_until_stopped ────────────────────────────────────────


class _Client:
    """Connects when *release* is set."""

    def __init__(self) -> None:
        self.started, self.release = asyncio.Event(), asyncio.Event()
        self.result = "waiting"
        self.close = AsyncMock()

    async def connect(self) -> None:
        self.started.set()
        try:
            await self.release.wait()
        except asyncio.CancelledError:
            self.result = "cancelled"
            raise
        self.result = "connected"


async def test_it_returns_true_when_connect_comes_first() -> None:
    client = _Client()
    client.release.set()

    assert await connect_until_stopped(client, asyncio.Event()) is True
    assert client.result == "connected"
    client.close.assert_not_awaited()


async def test_it_closes_and_returns_false_when_the_stop_comes_first() -> None:
    client, stop = _Client(), asyncio.Event()
    joining = asyncio.create_task(connect_until_stopped(client, stop))
    await client.started.wait()

    stop.set()

    assert await joining is False
    assert client.result == "cancelled"
    client.close.assert_awaited_once()


async def test_it_closes_when_it_is_cancelled() -> None:
    client = _Client()
    joining = asyncio.create_task(connect_until_stopped(client, asyncio.Event()))
    await client.started.wait()

    joining.cancel()

    with pytest.raises(asyncio.CancelledError):
        await joining
    assert client.result == "cancelled"
    client.close.assert_awaited_once()


async def test_the_error_of_connect_or_close_comes_out_as_it_is() -> None:
    client = _Client()
    client.connect = AsyncMock(side_effect=RuntimeError("connect failed"))
    with pytest.raises(RuntimeError, match="connect failed"):
        await connect_until_stopped(client, asyncio.Event())

    client, stop = _Client(), asyncio.Event()
    client.close.side_effect = RuntimeError("close failed")
    joining = asyncio.create_task(connect_until_stopped(client, stop))
    await client.started.wait()
    stop.set()
    with pytest.raises(RuntimeError, match="close failed"):
        await joining
