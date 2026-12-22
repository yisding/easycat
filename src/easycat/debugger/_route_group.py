"""Base class for the debugger's groups of HTTP handlers."""

from __future__ import annotations

from typing import Any

from easycat.debugger._sources import DebuggerSource, _safe_turn_id


class RouteGroup:
    """Handlers that read one source.

    ``web`` is aiohttp's ``web`` namespace, passed in by the app composer so
    importing a route module stays safe without the optional debugger extra.
    """

    def __init__(self, source: DebuggerSource, *, web: Any) -> None:
        self.source = source
        self.web = web

    def route_table(self) -> list[Any]:
        """Return the aiohttp route definitions this group serves."""
        raise NotImplementedError

    def _turn_id(self, request: Any) -> str:
        """Return the validated ``{turn}`` path segment, or answer 400."""
        try:
            return _safe_turn_id(request.match_info["turn"])
        except ValueError as exc:
            raise self.web.HTTPBadRequest(text="invalid turn_id") from exc

    def _error(self, code: str, message: str, *, status: int, **extra: Any) -> Any:
        return self.web.json_response(
            {"error_code": code, "message": message, **extra}, status=status
        )

    def _bad_request(self, message: str) -> Any:
        return self._error("BAD_REQUEST", message, status=400)
