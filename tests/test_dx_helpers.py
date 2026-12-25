"""Tests for the public DX helpers."""

from __future__ import annotations

import asyncio
import inspect
import logging
import os

import pytest

from easycat import require_env
from easycat._internal.logging import _EASYCAT_LOG_LEVELS, _resolve_easycat_log_level
from easycat.config import EasyConfig
from easycat.helpers import _feedback_enabled, run
from easycat.session._resolve import describe
from easycat.stt.openai_realtime import OpenAIRealtimeSTTConfig
from easycat.transports.local import LocalTransportConfig
from easycat.transports.twilio import TwilioTransportConfig
from easycat.transports.webrtc import WebRTCTransportConfig

# ── EASYCAT_LOG_LEVEL ─────────────────────────────────────────────


def test_log_level_env_respected(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("EASYCAT_LOG_LEVEL", "warning")
    assert _resolve_easycat_log_level(default=logging.DEBUG) == logging.WARNING


def test_log_level_unknown_falls_back_to_default(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("EASYCAT_LOG_LEVEL", "loud")
    assert _resolve_easycat_log_level(default=logging.INFO) == logging.INFO


def test_log_level_unset_returns_default(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("EASYCAT_LOG_LEVEL", raising=False)
    assert _resolve_easycat_log_level(default=logging.ERROR) == logging.ERROR


def test_run_docstring_tracks_log_level_env_vocabulary() -> None:
    doc = run.__doc__ or ""
    missing = sorted(level for level in _EASYCAT_LOG_LEVELS if level not in doc)

    assert not missing, "run() docstring missing EASYCAT_LOG_LEVEL values: " + ", ".join(missing)


def test_run_docstring_tracks_feedback_modes() -> None:
    doc = run.__doc__ or ""

    assert 'feedback="auto"' in doc
    assert 'feedback="on"' in doc
    assert 'feedback="off"' in doc


def test_run_feedback_auto_uses_tty_outside_pytest(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PYTEST_CURRENT_TEST", raising=False)

    assert _feedback_enabled("auto", stderr_isatty=True) is True
    assert _feedback_enabled("auto", stderr_isatty=False) is False

    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/test_dx_helpers.py::test")
    assert _feedback_enabled("auto", stderr_isatty=True) is False


def test_run_feedback_on_off_are_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTEST_CURRENT_TEST", "tests/test_dx_helpers.py::test")

    assert _feedback_enabled("on", stderr_isatty=False) is True
    assert _feedback_enabled("off", stderr_isatty=True) is False


def test_run_feedback_quiet_overrides_explicit_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EASYCAT_QUIET", "1")

    assert _feedback_enabled("on", stderr_isatty=True) is False


def test_run_feedback_rejects_unknown_value() -> None:
    with pytest.raises(ValueError, match="Unknown feedback mode.*auto.*on.*off"):
        _feedback_enabled("loud")  # type: ignore[arg-type]


def test_a_live_echo_canceller_is_named() -> None:
    class _CustomEchoCanceller:
        async def process(self, chunk: object) -> object:
            return chunk

        def feed_reference(self, chunk: object) -> None:
            pass

    config = EasyConfig(
        openai_api_key="test-key",
        echo_cancellation=_CustomEchoCanceller(),
    )

    assert describe(config._resolve())["echo_cancellation"] == "_CustomEchoCanceller"


def test_require_env_missing_value_gives_actionable_hint(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)

    with pytest.raises(SystemExit) as excinfo:
        require_env("OPENAI_API_KEY")

    message = str(excinfo.value)
    assert "OPENAI_API_KEY is required." in message
    assert "export OPENAI_API_KEY=..." in message
    assert "uv run easycat doctor" in message
    assert "uv run --env-file .env ..." in message
    assert "uv run easycat doctor --env-file .env" in message


@pytest.mark.parametrize(
    ("var", "expected"),
    [("OPENAI_API_KEY", "EASYCAT_E203"), ("TWILIO_STREAM_URL", "EASYCAT_E210")],
)
def test_require_env_carries_the_shared_code_without_clobbering_the_exit_payload(
    var: str, expected: str, monkeypatch: pytest.MonkeyPatch
):
    """E-4: the code is attached BESIDE the exit payload, never over it.

    ``SystemExit.code`` is the payload the interpreter prints and exits with, so
    ``errors._attach_error_code`` (which assigns ``.code``) must never be used
    here. ``str(exc)`` reads from ``args`` and therefore cannot detect that
    regression — the ``exc.code`` assertions below are the ones that can.
    """
    monkeypatch.delenv(var, raising=False)

    with pytest.raises(SystemExit) as excinfo:
        require_env(var)

    exc = excinfo.value
    assert type(exc) is SystemExit
    assert exc.easycat_code == expected  # type: ignore[attr-defined]
    assert exc.easycat_context["var"] == var  # type: ignore[attr-defined]
    assert f"{expected}:" in " ".join(getattr(exc, "__notes__", ()))
    # The exit payload is still the actionable message, not the code.
    assert exc.code == exc.args[0]
    assert isinstance(exc.code, str)
    assert "is required." in exc.code
    message = str(exc)
    assert f"{var} is required." in message
    assert f"export {var}=..." in message
    assert "uv run easycat doctor" in message
    assert "uv run --env-file .env ..." in message
    assert "uv run easycat doctor --env-file .env" in message


def test_require_env_uncaught_prints_the_hint_and_exits_one():
    """E-6: what a scaffolded phone server's operator sees is unchanged.

    The only assertion in the suite that exercises the interpreter's own
    ``SystemExit`` printing path, which is where a clobbered ``.code`` would
    replace the hint with the bare error code.
    """
    import subprocess
    import sys

    env = dict(os.environ)
    env.pop("OPENAI_API_KEY", None)
    result = subprocess.run(
        [sys.executable, "-c", "from easycat import require_env; require_env('OPENAI_API_KEY')"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )

    assert result.returncode == 1
    assert "OPENAI_API_KEY is required." in result.stderr
    assert "export OPENAI_API_KEY=" in result.stderr
    assert result.stderr.strip() != "EASYCAT_E203"


async def test_create_shutdown_event_wires_signal_handlers(monkeypatch: pytest.MonkeyPatch):
    from easycat.helpers import create_shutdown_event

    captured: dict[str, object] = {}

    def install_shutdown(loop: asyncio.AbstractEventLoop, event: asyncio.Event) -> bool:
        captured["loop"] = loop
        captured["event"] = event
        return True

    monkeypatch.setattr(
        "easycat._internal.signals.install_shutdown_signal_handlers", install_shutdown
    )

    event = create_shutdown_event()

    assert isinstance(event, asyncio.Event)
    assert captured["loop"] is asyncio.get_running_loop()
    assert captured["event"] is event


# ── Config factory presets ───────────────────────────────────────


def test_mic_preset_uses_local_transport(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    cfg = EasyConfig.mic()
    assert isinstance(cfg.transport, LocalTransportConfig)


def test_browser_preset_uses_webrtc_transport_and_aec(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    cfg = EasyConfig.browser()
    assert isinstance(cfg.transport, WebRTCTransportConfig)
    assert cfg.transport.host == "127.0.0.1"
    assert cfg.echo_cancellation is not None
    assert cfg.echo_cancellation.enabled is True


def test_phone_preset_uses_twilio_transport(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    cfg = EasyConfig.phone()
    assert isinstance(cfg.transport, TwilioTransportConfig)


def test_preset_still_honors_explicit_overrides(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    cfg = EasyConfig.mic(stt=OpenAIRealtimeSTTConfig(api_key="override"))
    # Explicit keyword takes precedence over the preset's transport-only
    # default — the preset must not clobber other fields.
    assert isinstance(cfg.stt, OpenAIRealtimeSTTConfig)
    assert cfg.stt.api_key == "override"


def test_session_teardown_surface_has_no_legacy_aliases() -> None:
    """Session's public teardown surface is ``stop(force=...)`` only.

    Relocated from the now-deleted plan-status test
    ``test_dx_onramp_plan_marks_lifecycle_idiom_landed_with_current_evidence``:
    this is the one piece of that test with real (non-prose) signal —
    everything else there asserted hand-locked wording in README/AGENTS.md/
    CLAUDE.md/the plan doc, which is not product behavior.
    """
    from easycat.session._session import Session

    stop_signature = inspect.signature(Session.stop)

    assert inspect.iscoroutinefunction(Session.__aenter__)
    assert inspect.iscoroutinefunction(Session.__aexit__)
    assert inspect.iscoroutinefunction(Session.wait_ended)
    assert inspect.iscoroutinefunction(Session.stop)
    assert stop_signature.parameters["force"].kind is inspect.Parameter.KEYWORD_ONLY
    assert stop_signature.parameters["force"].default is False
    for removed in ("shutdown", "close", "destroy", "_close", "_destroy"):
        assert not hasattr(Session, removed)
    assert callable(Session._finalize_debug_backends)


@pytest.mark.parametrize("value", ["0", "false", "off"])
def test_wired_banner_suppressed_by_any_non_empty_no_color(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    value: str,
) -> None:
    """``NO_COLOR`` disables output decoration whenever it is non-empty.

    https://no-color.org: "when present and not an empty string (regardless of
    its value)". ``easycat._internal.console.color_enabled()`` honors that, but the
    banner policy in ``helpers._prepare_configured_session`` routes
    ``NO_COLOR`` through ``is_truthy``, so ``NO_COLOR=0`` still prints it.
    """
    from easycat import helpers

    monkeypatch.setenv("NO_COLOR", value)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.delenv("EASYCAT_QUIET", raising=False)
    monkeypatch.setattr(helpers, "attach_runtime_feedback", lambda _session: None)
    monkeypatch.setattr("easycat.config.create_session", lambda _config: object())

    config = EasyConfig(openai_api_key="test-key")
    helpers._prepare_configured_session(config, feedback="on")

    assert "easycat: wired" not in capsys.readouterr().err
