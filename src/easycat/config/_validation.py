"""Checks shared by the ``EasyConfig`` family of dataclasses."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from typing import Any

from easycat._numeric import is_finite_number
from easycat._session_id import validate_session_id
from easycat.errors import EasyConfigError
from easycat.timeouts import TimeoutConfig

_VALID_MCP_SCHEMES = ("stdio://", "sse://", "http://", "https://")
_VALID_DEBUG = {"off", "light", "full"}
_VALID_HANDLER_ERROR_POLICY = {"continue", "raise"}
_VALID_JOURNAL_BACKEND = {"sqlite", "sqlite+litestream", "libsql"}
_VALID_JOURNAL_REDACTION = {"secrets", "pii"}
_VALID_JOURNAL_RETENTION = {"archive", "delete"}


def _require_positive(name: str, value: object) -> None:
    """Require a finite built-in number greater than zero."""
    if not is_finite_number(value) or value <= 0:
        raise EasyConfigError(f"{name} must be positive and finite")


def _require_non_negative(name: str, value: object) -> None:
    """Require a finite built-in number greater than or equal to zero."""
    if not is_finite_number(value) or value < 0:
        raise EasyConfigError(f"{name} must be non-negative and finite")


def _require_positive_integer(name: str, value: object) -> None:
    """Require a positive integer suitable for a counter or timer."""
    if not is_finite_number(value) or not isinstance(value, int) or value <= 0:
        raise EasyConfigError(f"{name} must be positive and a finite integer")


def _require_non_negative_integer(name: str, value: object) -> None:
    """Require a non-negative integer suitable for a provider parameter."""
    if not is_finite_number(value) or not isinstance(value, int) or value < 0:
        raise EasyConfigError(f"{name} must be non-negative and a finite integer")


def _require_boolean(name: str, value: object) -> None:
    if not isinstance(value, bool):
        raise EasyConfigError(f"{name} must be a boolean")


def _validate_on_agent_failure(
    policy: str | Callable[[Exception], str] | None,
) -> None:
    if policy is not None and not (isinstance(policy, str) or callable(policy)):
        raise EasyConfigError("on_agent_failure must be text, a callable, or None")
    if isinstance(policy, str) and not policy.strip():
        raise EasyConfigError("on_agent_failure text must not be empty")


def _validate_timeouts(timeouts: Any) -> None:
    if not isinstance(timeouts, TimeoutConfig):
        raise EasyConfigError("timeouts must be a TimeoutConfig instance.")
    timeouts.validate()


def _validate_capture_audio(policy: bool | Callable[[], bool]) -> None:
    if not isinstance(policy, bool) and not callable(policy):
        raise EasyConfigError("capture_audio must be a bool or zero-argument callable")
    predicate_call = type(policy).__call__ if callable(policy) else None
    if callable(policy) and (
        inspect.iscoroutinefunction(policy) or inspect.iscoroutinefunction(predicate_call)
    ):
        raise EasyConfigError("capture_audio predicate must be synchronous")


def _validate_journal_capacity(capacity: int) -> None:
    if not isinstance(capacity, int) or isinstance(capacity, bool) or capacity <= 0:
        raise EasyConfigError("journal_capacity must be a positive integer")


def _validate_journal_redaction(policy: str) -> None:
    if not isinstance(policy, str) or policy not in _VALID_JOURNAL_REDACTION:
        raise EasyConfigError(
            f"Invalid journal_redaction={policy!r}. "
            f"Must be one of {sorted(_VALID_JOURNAL_REDACTION)}."
        )


def _validate_event_dispatch(
    slow_handler_threshold_s: float | None,
    handler_error_policy: str,
) -> None:
    if slow_handler_threshold_s is not None and (
        not is_finite_number(slow_handler_threshold_s) or slow_handler_threshold_s < 0
    ):
        raise EasyConfigError("slow_handler_threshold_s must be non-negative and finite")
    if (
        not isinstance(handler_error_policy, str)
        or handler_error_policy not in _VALID_HANDLER_ERROR_POLICY
    ):
        raise EasyConfigError(
            f"Invalid handler_error_policy={handler_error_policy!r}. "
            f"Must be one of {sorted(_VALID_HANDLER_ERROR_POLICY)}."
        )


def _validate_mcp_servers(mcp_servers: Any) -> None:
    if isinstance(mcp_servers, (str, bytes)):
        raise EasyConfigError(
            f"Invalid mcp_servers={mcp_servers!r}. Must be a list of URI strings, "
            "not a single string; wrap it in a list."
        )
    try:
        uris = list(mcp_servers)
    except TypeError:
        raise EasyConfigError(
            f"Invalid mcp_servers={mcp_servers!r}. Must be a list of URI strings."
        ) from None
    for uri in uris:
        if not isinstance(uri, str):
            raise EasyConfigError(f"Invalid MCP server URI: {uri!r}. Must be a string.")
        if not any(uri.startswith(scheme) for scheme in _VALID_MCP_SCHEMES):
            raise EasyConfigError(
                f"Invalid MCP server URI: {uri!r}. "
                f"Must start with one of {', '.join(_VALID_MCP_SCHEMES)}"
            )


def _validate_common(
    *,
    debug: str,
    slow_handler_threshold_s: float | None,
    handler_error_policy: str,
    journal_backend: str,
    journal_capacity: int,
    journal_redaction: str,
    journal_retention: str,
    mcp_servers: list[str] | None = None,
    session_id: str | None = None,
    agent: Any | None = None,
    agent_model: str | None = None,
    capture_audio: bool | Callable[[], bool] = True,
) -> None:
    """Validate the shared fields used by both session factories."""
    if not isinstance(debug, str) or debug not in _VALID_DEBUG:
        raise EasyConfigError(f"Invalid debug={debug!r}. Must be one of {sorted(_VALID_DEBUG)}.")
    _validate_event_dispatch(slow_handler_threshold_s, handler_error_policy)
    if not isinstance(journal_backend, str) or journal_backend not in _VALID_JOURNAL_BACKEND:
        raise EasyConfigError(
            f"Invalid journal_backend={journal_backend!r}. "
            f"Must be one of {sorted(_VALID_JOURNAL_BACKEND)}."
        )
    _validate_journal_capacity(journal_capacity)
    _validate_journal_redaction(journal_redaction)
    if not isinstance(journal_retention, str) or journal_retention not in _VALID_JOURNAL_RETENTION:
        raise EasyConfigError(
            f"Invalid journal_retention={journal_retention!r}. "
            f"Must be one of {sorted(_VALID_JOURNAL_RETENTION)}."
        )
    _validate_capture_audio(capture_audio)
    if mcp_servers is not None:
        _validate_mcp_servers(mcp_servers)
    if session_id is not None:
        try:
            validate_session_id(session_id)
        except ValueError as exc:
            raise EasyConfigError(str(exc)) from exc
    if isinstance(agent, str):
        from urllib.parse import urlparse

        parsed = urlparse(agent)
        if parsed.scheme in ("http", "https") and parsed.netloc and agent_model is None:
            raise EasyConfigError(
                "agent_model is required when agent is a URL string. "
                "Set agent_model to the model identifier the remote "
                "Responses API server should use."
            )
