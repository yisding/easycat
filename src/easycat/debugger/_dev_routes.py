"""The session selector behind the dev debugger."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from easycat.debug._turn_timeline import summarise_turns
from easycat.debugger._route_group import RouteGroup
from easycat.debugger._sources import (
    DebuggerSource,
    _exportable_session_source,
    _session_source,
)

logger = logging.getLogger(__name__)

_EMPTY_DEV_SOURCE_LABEL = "no-session"


def _empty_dev_source() -> DebuggerSource:
    """A well-formed empty source for when no live session is selected.

    Every panel renders against zero records rather than 500'ing before the
    developer has picked a session from the selector.
    """
    return DebuggerSource(
        label=_EMPTY_DEV_SOURCE_LABEL,
        _records_fn=list,
        _progress_fn=lambda: (0, 0),
        _artifact_fn=lambda _ref: None,
        _manifest_fn=lambda: {
            "source": "dev",
            "session_id": "",
            "is_live": False,
            "supports_replay": False,
            "supports_export": False,
            "supports_annotate": False,
            "active_session": None,
            "replay_entry_points": [],
        },
        _bundle_fn=None,
        _replay_fn=None,
        is_live=False,
    )


def _session_overview_stats(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Reduce one session's journal records to cheap, journal-only triage stats.

    No audio decode and no issue analysis — just the per-turn rollups
    (:func:`summarise_turns`) summed: turn count, total errors/interruptions,
    and the wall time of the most recent turn. Powers the cross-session overview
    strip so a developer can see which of N concurrent calls is hot or erroring.
    """
    turns = summarise_turns(records)
    error_count = sum(int(t.get("error_count", 0) or 0) for t in turns)
    interruption_count = sum(int(t.get("interruption_count", 0) or 0) for t in turns)
    last_turn_wall_ms = 0.0
    if turns:
        first_ns = turns[-1].get("first_wall_ns")
        last_ns = turns[-1].get("last_wall_ns")
        if isinstance(first_ns, (int, float)) and isinstance(last_ns, (int, float)):
            last_turn_wall_ms = max(0.0, (last_ns - first_ns) / 1e6)
    return {
        "turn_count": len(turns),
        "error_count": error_count,
        "interruption_count": interruption_count,
        "last_turn_wall_ms": round(last_turn_wall_ms, 1),
    }


class _DevDebuggerState:
    """Per-app dev state: the selected session and the live proxy source.

    Holds a process-local :class:`SessionIndex` and the currently selected
    registry id. ``proxy_source()`` returns a single :class:`DebuggerSource`
    whose accessors resolve, on every call, against the selected session's
    source — so the standard routes (records/timeline/cost/…) follow the
    selector without being rebuilt.
    """

    def __init__(self, registry: Any) -> None:
        self._registry = registry
        self._active_id: str | None = None
        # Bumps whenever the active session changes (explicit select OR the
        # single-session auto-select), so the WS loop knows to reset live-follow.
        self._selection_epoch = 0

    @property
    def registry(self) -> Any:
        return self._registry

    def selection_epoch(self) -> int:
        return self._selection_epoch

    def _set_active(self, registry_id: str | None) -> None:
        """Point at *registry_id*, bumping the selection epoch on a real change."""
        if registry_id != self._active_id:
            self._active_id = registry_id
            self._selection_epoch += 1

    def select(self, registry_id: str | None) -> bool:
        """Set the active registry id. Returns ``True`` when it resolves."""
        if registry_id is None:
            self._set_active(None)
            return True
        if self._registry.get(registry_id) is None:
            return False
        self._set_active(registry_id)
        return True

    def active_id(self) -> str | None:
        # Auto-select the only running session so a single-session dev run shows
        # data immediately without a manual selector click.
        if self._active_id is not None and self._registry.get(self._active_id) is not None:
            return self._active_id
        sessions = self._registry.list()
        if len(sessions) == 1:
            self._set_active(sessions[0].registry_id)
            return self._active_id
        return None

    def active_session(self) -> Any | None:
        active = self.active_id()
        return self._registry.get(active) if active is not None else None

    def _active_source(self) -> DebuggerSource:
        session = self.active_session()
        if session is None:
            return _empty_dev_source()
        return _exportable_session_source(session)

    def proxy_source(self) -> DebuggerSource:
        """Return a DebuggerSource that delegates to the active session source."""
        state = self

        def _manifest() -> dict[str, Any]:
            payload = state._active_source().manifest()
            payload["source"] = payload.get("source", "dev")
            payload["dev_mode"] = True
            payload["active_session"] = state.active_id()
            return payload

        def _export() -> Path | None:
            source = state._active_source()
            return source.export() if source.can_export else None

        def _export_turn(turn_id: str) -> Path | None:
            source = state._active_source()
            return source.export_turn(turn_id) if source.can_export_turn else None

        return DebuggerSource(
            label="dev-registry",
            _records_fn=lambda: state._active_source().records(),
            _progress_fn=lambda: state._active_source().progress(),
            _records_since_fn=lambda after, cap: state._active_source().records_since(after, cap),
            _artifact_fn=lambda ref: state._active_source().artifact(ref),
            _manifest_fn=_manifest,
            _bundle_fn=lambda: state._active_source().bundle(),
            _replay_fn=None,
            _export_fn=_export,
            _export_turn_fn=_export_turn,
            _selection_epoch_fn=state.selection_epoch,
            is_live=True,
        )


class DevRoutes(RouteGroup):
    """Selector handlers, served only when a session registry is attached."""

    def __init__(self, source: DebuggerSource, *, web: Any, dev: _DevDebuggerState) -> None:
        super().__init__(source, web=web)
        self.dev = dev

    def route_table(self) -> list[Any]:
        return [
            self.web.get("/api/dev/sessions", self.sessions),
            self.web.post("/api/dev/select", self.select),
            self.web.get("/api/dev/overview", self.overview),
        ]

    async def sessions(self, _request: Any) -> Any:
        """List the live sessions the dev registry is tracking.

        Powers the UI session selector. Returns the active registry id so the
        selector can highlight the session every other panel is showing.
        """
        return self.web.json_response(
            {
                "sessions": [summary.to_dict() for summary in self.dev.registry.list()],
                "active_session": self.dev.active_id(),
            }
        )

    async def select(self, request: Any) -> Any:
        """Switch the active session every panel renders against.

        ``origin_guard`` already enforces JSON content-type + a present Origin
        on this POST. A ``null``/absent ``registry_id`` clears the selection.
        """
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - malformed body → 400, never 500
            return self._bad_request("request body must be JSON")
        if not isinstance(body, dict):
            return self._bad_request("body must be a JSON object")
        registry_id = body.get("registry_id")
        if registry_id is not None and not isinstance(registry_id, str):
            return self._bad_request("registry_id must be a string or null")
        if not self.dev.select(registry_id):
            return self._error("NOT_FOUND", f"unknown session {registry_id!r}", status=404)
        return self.web.json_response({"active_session": self.dev.active_id()})

    async def overview(self, _request: Any) -> Any:
        """Cross-session triage: per-session journal stats + an aggregate strip.

        At a glance: which of N concurrent live sessions is hot, idle, or
        erroring. Journal-derived only (no audio decode); a flaky session is
        skipped rather than 500'ing the whole strip, and zero sessions yields an
        empty-but-200 report.
        """
        sessions_out: list[dict[str, Any]] = []
        sessions_running = 0
        active_turns = 0
        errors_total = 0
        for summary in self.dev.registry.list():
            session = self.dev.registry.get(summary.registry_id)
            stats = {
                "turn_count": 0,
                "error_count": 0,
                "interruption_count": 0,
                "last_turn_wall_ms": 0.0,
            }
            if session is not None:
                try:
                    stats = _session_overview_stats(_session_source(session).records())
                except Exception:
                    logger.debug(
                        "overview stats failed for %s", summary.registry_id, exc_info=True
                    )
            if summary.is_running:
                sessions_running += 1
            if summary.activity == "active":
                active_turns += 1
            errors_total += int(stats["error_count"])
            sessions_out.append({**summary.to_dict(), **stats})
        return self.web.json_response(
            {
                "summary": {
                    "sessions_total": len(sessions_out),
                    "sessions_running": sessions_running,
                    "active_turns": active_turns,
                    "errors_total": errors_total,
                },
                "sessions": sessions_out,
                "active_session": self.dev.active_id(),
            }
        )
