"""Tests for the ``easycat`` logging surface.

Covers library hygiene (NullHandler / no ``basicConfig`` on import),
correlation-id enrichment, the opt-in JSON formatter, console-handler
ownership/idempotency, and the degraded-journal WARNING path — all via real
``caplog`` records rather than mocks.
"""

from __future__ import annotations

import asyncio
import json
import logging
import subprocess
import sys

import pytest
import websockets

from easycat import Session
from easycat._internal.console import color_enabled
from easycat._internal.log_context import (
    CorrelationFilter,
    bind_session,
    bind_turn,
    reset_session,
    reset_turn,
)
from easycat._internal.logging import (
    _HANDLER_TAG,
    WEBSOCKET_SERVER_LOGGER,
    _coerce_level,
    _JsonFormatter,
    _make_handler,
    _resolve_log_format,
    _wants_json_logs,
    enable_console_logging,
    set_easycat_log_level,
)
from easycat.reconnecting_ws import ReconnectConfig, ReconnectingWebSocket
from easycat.session._silent import NoopAgent, NoopSTT, NoopTransport, NoopTTS, NoopVAD
from easycat.session._types import SessionParts
from tests._fakes import FakeTransport
from tests._sessions import make_app


@pytest.fixture
def easycat_logger_state():
    """Snapshot and restore the ``easycat`` logger's mutable state.

    ``enable_console_logging`` attaches handlers and flips ``propagate``; without
    restoring it, that state would leak into other tests (and break ``caplog``,
    which relies on propagation reaching the root handler).
    """
    logger = logging.getLogger("easycat")
    handlers = logger.handlers[:]
    level = logger.level
    propagate = logger.propagate
    filters = logger.filters[:]
    try:
        yield logger
    finally:
        logger.handlers[:] = handlers
        logger.setLevel(level)
        logger.propagate = propagate
        logger.filters[:] = filters


@pytest.fixture(autouse=True)
def _reset_correlation_context():
    """Ensure each test starts with unbound correlation ids.

    Session/turn tests elsewhere bind ids into the module-level ``ContextVar``
    slots and do not reset them; without this, collection order would leak a
    stale id into the unbound-default assertions here.
    """
    bind_session(None)
    bind_turn(None)
    yield


def test_import_installs_only_nullhandler_and_leaves_root_untouched() -> None:
    """A fresh ``import easycat`` adds one NullHandler and nothing to root."""
    code = (
        "import logging\n"
        "before = list(logging.root.handlers)\n"
        "import easycat\n"
        "lg = logging.getLogger('easycat')\n"
        "null = [h for h in lg.handlers if isinstance(h, logging.NullHandler)]\n"
        "after = list(logging.root.handlers)\n"
        "assert len(lg.handlers) == 1, lg.handlers\n"
        "assert len(null) == 1, lg.handlers\n"
        "assert before == after, (before, after)\n"
        "print('OK')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "OK"


def test_import_does_not_call_basicconfig() -> None:
    """Importing easycat (and EasyConfig) must not configure root logging."""
    code = (
        "import logging\n"
        "import easycat\n"
        "from easycat.config import EasyConfig\n"
        "assert logging.root.handlers == [], logging.root.handlers\n"
        "print('OK')\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "OK"


def test_degraded_journal_emits_warning_not_error(caplog) -> None:
    from easycat.journal import InMemoryRingBuffer
    from easycat.journal.records import JournalRecordKind

    journal = InMemoryRingBuffer(capacity=10)

    def broken(*args, **kwargs):
        raise RuntimeError("disk full")

    journal._do_append = broken

    with caplog.at_level(logging.WARNING, logger="easycat"):
        seq = journal.append(
            kind=JournalRecordKind.EVENT,
            name="e1",
            session_id="s1",
        )

    assert seq == -1
    assert journal.degraded is True
    assert "Journal entered degraded mode" in caplog.text
    warnings = [rec for rec in caplog.records if rec.levelno == logging.WARNING]
    assert warnings, caplog.records
    assert not any(rec.levelno >= logging.ERROR for rec in caplog.records)


def test_bound_contextvars_enrich_records() -> None:
    """Records emitted under bound contextvars carry session/turn ids."""
    record = logging.LogRecord(
        name="easycat.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="hello",
        args=(),
        exc_info=None,
    )
    filt = CorrelationFilter()

    session_token = bind_session("sess-42")
    turn_token = bind_turn("turn-7")
    try:
        assert filt.filter(record) is True
        assert record.session_id == "sess-42"
        assert record.turn_id == "turn-7"
    finally:
        reset_session(session_token)
        reset_turn(turn_token)


def test_reset_helpers_restore_previous_correlation_values() -> None:
    filt = CorrelationFilter()
    record = logging.LogRecord(
        name="easycat.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="hello",
        args=(),
        exc_info=None,
    )

    session_token = bind_session("outer-session")
    turn_token = bind_turn("outer-turn")
    nested_session = bind_session("inner-session")
    nested_turn = bind_turn("inner-turn")
    try:
        assert filt.filter(record) is True
        assert record.session_id == "inner-session"
        assert record.turn_id == "inner-turn"

        reset_session(nested_session)
        reset_turn(nested_turn)
        assert filt.filter(record) is True
        assert record.session_id == "outer-session"
        assert record.turn_id == "outer-turn"
    finally:
        reset_session(session_token)
        reset_turn(turn_token)


class _ActiveSTT(NoopSTT):
    is_passthrough_provider = False


class _ActiveTTS(NoopTTS):
    is_passthrough_provider = False


class _ActiveVAD(NoopVAD):
    is_passthrough_provider = False


class _ActiveTransport(NoopTransport):
    is_passthrough_provider = False


@pytest.mark.asyncio
async def test_session_stop_restores_session_log_context() -> None:
    import easycat._internal.log_context as ctx

    outer = bind_session("outer-session")
    session = Session(
        SessionParts(
            session_id="session-inner",
            stt=_ActiveSTT(),
            tts=_ActiveTTS(),
            vad=_ActiveVAD(),
            transport=_ActiveTransport(),
            agent=NoopAgent(),
        )
    )
    try:
        await session.start()
        assert ctx._session_id.get() == "session-inner"
        await session.stop(force=True)
        assert ctx._session_id.get() == "outer-session"
    finally:
        if not session._closed:
            await session.stop(force=True)
        reset_session(outer)


@pytest.mark.asyncio
async def test_session_stop_in_different_task_does_not_raise() -> None:
    """Cross-task ``stop()`` must not break teardown.

    Mirrors ``SessionManager.stop_all()``, which gathers each ``stop()`` as a
    fresh task: ``start()`` binds the session-log token in one context, and the
    gathered ``stop()`` runs in another, so ``ContextVar.reset(token)`` would
    raise ``ValueError`` ("Token was created in a different Context"). The
    guarded reset must swallow that so ``stop()`` completes and ``_stopping`` is
    cleared.
    """
    session = Session(
        SessionParts(
            session_id="session-cross-task",
            stt=_ActiveSTT(),
            tts=_ActiveTTS(),
            vad=_ActiveVAD(),
            transport=_ActiveTransport(),
            agent=NoopAgent(),
        )
    )

    async def _start() -> None:
        await session.start()

    async def _stop() -> None:
        await session.stop(force=True)

    try:
        # start() binds the token in its own task context.
        await asyncio.gather(_start())
        # stop() runs in a separate, fresh task context (as stop_all does), so
        # reset(token) sees a token created in a different context.
        results = await asyncio.gather(_stop(), return_exceptions=True)
        assert results == [None], f"stop() raised: {results!r}"
        assert session._stopping is False
        assert session._closed is True
    finally:
        if not session._closed:
            await session.stop(force=True)


@pytest.mark.asyncio
async def test_text_turn_restores_turn_log_context() -> None:
    import easycat._internal.log_context as ctx

    outer = bind_turn("outer-turn")
    session = Session(
        SessionParts(
            session_id="session-text",
            runtime_mode="text_session",
            agent=NoopAgent(),
        )
    )
    try:
        response = await session.send_text("hello")
        assert response == "hello"
        assert ctx._turn_id.get() == "outer-turn"
    finally:
        await session.stop(force=True)
        reset_turn(outer)


def test_unbound_contextvars_default_to_dash() -> None:
    record = logging.LogRecord(
        name="easycat.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="hi",
        args=(),
        exc_info=None,
    )
    assert CorrelationFilter().filter(record) is True
    assert record.session_id == "-"
    assert record.turn_id == "-"


def test_json_formatter_round_trips_with_correlation_fields() -> None:
    record = logging.LogRecord(
        name="easycat.session",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="turn %s done",
        args=("abc",),
        exc_info=None,
    )
    # Populate the correlation slots the way the filter would at runtime.
    record.session_id = "sess-1"
    record.turn_id = "turn-1"

    line = _JsonFormatter().format(record)
    payload = json.loads(line)

    assert payload["level"] == "INFO"
    assert payload["logger"] == "easycat.session"
    assert payload["msg"] == "turn abc done"
    assert payload["session_id"] == "sess-1"
    assert payload["turn_id"] == "turn-1"
    assert "ts" in payload
    assert "exc" not in payload


def test_json_formatter_includes_exception() -> None:
    try:
        raise ValueError("boom")
    except ValueError:
        record = logging.LogRecord(
            name="easycat.test",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="failed",
            args=(),
            exc_info=sys.exc_info(),
        )

    payload = json.loads(_JsonFormatter().format(record))
    assert payload["level"] == "ERROR"
    assert "ValueError: boom" in payload["exc"]


def test_enable_console_logging_attaches_exactly_one_tagged_handler(
    easycat_logger_state,
) -> None:
    logger = easycat_logger_state
    # Start from a clean slate so the assertion is about this call only.
    logger.handlers[:] = []

    enable_console_logging()

    tagged = [h for h in logger.handlers if getattr(h, _HANDLER_TAG, False)]
    assert len(tagged) == 1
    assert logger.propagate is False
    # The handler carries the correlation filter so formatter slots resolve.
    assert any(isinstance(f, CorrelationFilter) for f in tagged[0].filters)


def test_enable_console_logging_is_idempotent(easycat_logger_state) -> None:
    logger = easycat_logger_state
    logger.handlers[:] = []

    enable_console_logging()
    first = [h for h in logger.handlers if getattr(h, _HANDLER_TAG, False)]
    enable_console_logging()
    second = [h for h in logger.handlers if getattr(h, _HANDLER_TAG, False)]

    assert len(first) == 1
    assert len(second) == 1
    assert first[0] is second[0]


def test_enable_console_logging_force_adds_a_second_handler(easycat_logger_state) -> None:
    logger = easycat_logger_state
    logger.handlers[:] = []

    enable_console_logging()
    enable_console_logging(force=True)

    tagged = [h for h in logger.handlers if getattr(h, _HANDLER_TAG, False)]
    assert len(tagged) == 2


# ── level coercion (C1/C2) ────────────────────────────────────────────


def test_coerce_level_accepts_case_insensitive_name_and_int() -> None:
    assert _coerce_level("InFo") == logging.INFO
    assert _coerce_level("debug") == logging.DEBUG
    assert _coerce_level(logging.ERROR) == logging.ERROR


def test_coerce_level_rejects_unknown_name() -> None:
    with pytest.raises(ValueError, match="Unknown logging level: 'bogus'"):
        _coerce_level("bogus")


def test_set_easycat_log_level_accepts_name_and_int(easycat_logger_state) -> None:
    logger = easycat_logger_state
    set_easycat_log_level("warning")
    assert logger.level == logging.WARNING
    set_easycat_log_level(logging.DEBUG)
    assert logger.level == logging.DEBUG


def test_set_easycat_log_level_rejects_unknown_name() -> None:
    with pytest.raises(ValueError, match="Unknown logging level: 'nope'"):
        set_easycat_log_level("nope")


def test_enable_console_logging_rejects_unknown_level(easycat_logger_state) -> None:
    with pytest.raises(ValueError, match="Unknown logging level: 'loud'"):
        enable_console_logging(level="loud")


# ── handler selection + color policy (T4) ─────────────────────────────


def test_make_handler_uses_json_formatter_when_env_set(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EASYCAT_LOG_FORMAT", "json")
    handler = _make_handler()
    assert isinstance(handler.formatter, _JsonFormatter)


def test_make_handler_uses_json_formatter_in_prod_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EASYCAT_LOG_FORMAT", raising=False)
    monkeypatch.setenv("EASYCAT_ENV", "prod")
    handler = _make_handler()
    assert isinstance(handler.formatter, _JsonFormatter)


def test_explicit_log_format_overrides_prod_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EASYCAT_LOG_FORMAT", "text")
    monkeypatch.setenv("EASYCAT_ENV", "prod")
    assert _resolve_log_format() == "text"
    assert _wants_json_logs() is False


def test_log_format_rejects_unknown_value(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EASYCAT_LOG_FORMAT", "jsn")
    with pytest.raises(ValueError, match="Unknown EASYCAT_LOG_FORMAT: 'jsn'"):
        _wants_json_logs()


def test_explicit_text_log_format_forces_plain_stream(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("EASYCAT_LOG_FORMAT", "text")
    monkeypatch.setenv("EASYCAT_ENV", "dev")
    monkeypatch.setattr("easycat._internal.console.color_enabled", lambda: True)

    handler = _make_handler()

    assert isinstance(handler, logging.StreamHandler)
    assert not isinstance(handler.formatter, _JsonFormatter)
    assert handler.formatter is not None
    assert handler.formatter._fmt == (
        "%(asctime)s [%(session_id)s/%(turn_id)s] %(name)s %(levelname)s %(message)s"
    )


def test_explicit_human_log_format_uses_rich_when_color_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rich.logging import RichHandler

    monkeypatch.setenv("EASYCAT_LOG_FORMAT", "human")
    monkeypatch.setenv("EASYCAT_ENV", "prod")
    monkeypatch.setattr("easycat._internal.console.color_enabled", lambda: True)

    assert _resolve_log_format() == "human"
    assert isinstance(_make_handler(), RichHandler)


def test_make_handler_uses_rich_when_color_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    from rich.logging import RichHandler

    monkeypatch.delenv("EASYCAT_LOG_FORMAT", raising=False)
    monkeypatch.setenv("EASYCAT_ENV", "dev")
    monkeypatch.setattr("easycat._internal.console.color_enabled", lambda: True)
    assert isinstance(_make_handler(), RichHandler)


def test_make_handler_rich_renders_correlation_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    """The interactive (color) path must still surface session/turn ids."""
    monkeypatch.delenv("EASYCAT_LOG_FORMAT", raising=False)
    monkeypatch.setenv("EASYCAT_ENV", "dev")
    monkeypatch.setattr("easycat._internal.console.color_enabled", lambda: True)
    handler = _make_handler()
    record = logging.LogRecord(
        name="easycat.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="hi",
        args=(),
        exc_info=None,
    )
    record.session_id = "sess-9"
    record.turn_id = "turn-3"
    rendered = handler.format(record)
    assert "sess-9" in rendered
    assert "turn-3" in rendered


def test_make_handler_plain_stream_when_color_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("EASYCAT_LOG_FORMAT", raising=False)
    monkeypatch.setenv("EASYCAT_ENV", "dev")
    monkeypatch.setattr("easycat._internal.console.color_enabled", lambda: False)
    handler = _make_handler()
    assert isinstance(handler, logging.StreamHandler)
    assert not isinstance(handler.formatter, _JsonFormatter)


def test_color_enabled_honors_no_color(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NO_COLOR", "1")
    assert color_enabled() is False


def test_color_enabled_honors_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.setenv("CI", "true")
    assert color_enabled() is False


def test_color_enabled_true_on_tty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NO_COLOR", raising=False)
    monkeypatch.delenv("CI", raising=False)

    class _TTY:
        def isatty(self) -> bool:
            return True

    monkeypatch.setattr("sys.stderr", _TTY())
    assert color_enabled() is True


# ── downstream safety + async correlation (T6 / A1) ───────────────────


def test_easycat_records_do_not_propagate_to_root_when_enabled(easycat_logger_state) -> None:
    """propagate=False keeps easycat records out of a host's root handlers."""
    logger = easycat_logger_state
    logger.handlers[:] = []
    captured: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured.append(record)

    root = logging.getLogger()
    sink = _Capture()
    root.addHandler(sink)
    try:
        enable_console_logging()
        logging.getLogger("easycat.test").warning("should not reach root")
        assert captured == []
    finally:
        root.removeHandler(sink)


async def test_correlation_filter_enriches_record_bound_in_task(easycat_logger_state) -> None:
    """A record emitted inside a task that bound a turn id is enriched by the
    handler-level filter — the mechanism the long-lived audio router relies on."""
    logger = easycat_logger_state
    logger.handlers[:] = []
    logger.setLevel(logging.DEBUG)
    captured: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            captured.append(record)

    handler = _Capture()
    handler.addFilter(CorrelationFilter())
    logger.addHandler(handler)

    async def _emit_in_task() -> None:
        bind_session("sess-in-task")
        bind_turn("turn-in-task")
        logging.getLogger("easycat.session._audio_router").debug("pipeline log")

    await asyncio.create_task(_emit_in_task())

    assert captured, "expected a captured record"
    assert captured[-1].session_id == "sess-in-task"
    assert captured[-1].turn_id == "turn-in-task"


async def test_debug_logs_leave_out_the_keys_and_the_words_of_a_websocket(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def echo(connection: websockets.ServerConnection) -> None:
        await connection.send(await connection.recv())

    caplog.set_level(logging.DEBUG)
    async with websockets.serve(echo, "127.0.0.1", 0, logger=WEBSOCKET_SERVER_LOGGER) as server:
        port = server.sockets[0].getsockname()[1]
        client = ReconnectingWebSocket(
            f"ws://127.0.0.1:{port}/?token=query-secret",
            ReconnectConfig(extra_headers={"Authorization": "Token header-secret"}),
        )
        await client.connect()
        await client.send("spoken-secret")
        assert await client.recv() == "spoken-secret"
        await client.close()

    assert "secret" not in caplog.text
    # What went wrong is still logged.
    assert WEBSOCKET_SERVER_LOGGER.isEnabledFor(logging.INFO)


def test_a_server_warns_about_the_setup_once_and_not_for_every_caller(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "livekit.rtc", None)
    app = make_app(echo_cancellation=True)

    for _caller in range(3):
        app.session(FakeTransport())

    assert caplog.text.count("LiveKit AEC not available") == 1
