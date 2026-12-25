"""Base class for the debugger's groups of HTTP handlers."""

from __future__ import annotations

import json
import re
from typing import Any

from easycat.debugger._sources import DebuggerSource

_TURN_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")


def is_turn_id(value: object) -> bool:
    return isinstance(value, str) and _TURN_ID.fullmatch(value) is not None


class RouteGroup:
    """Handlers that read one source.

    ``web`` is aiohttp's module. It comes from :func:`easycat.debugger.server._make_app`,
    because aiohttp is an optional extra.
    """

    def __init__(self, source: DebuggerSource, *, web: Any) -> None:
        self.source = source
        self.web = web

    def route_table(self) -> list[Any]:
        raise NotImplementedError

    def _turn_id(self, request: Any) -> str:
        """Return the turn that the path names, or answer 400."""
        turn_id = request.match_info["turn"]
        if not is_turn_id(turn_id):
            raise self.web.HTTPBadRequest(text="invalid turn_id")
        return turn_id

    async def _json_object(self, request: Any) -> dict[str, Any]:
        """Return the JSON object in the body, or answer 400."""
        try:
            body = await request.json()
        except (RecursionError, ValueError):
            body = None
        if not isinstance(body, dict):
            error = {"error_code": "BAD_REQUEST", "message": "the body must be a JSON object"}
            raise self.web.HTTPBadRequest(text=json.dumps(error), content_type="application/json")
        return body

    def _error(self, code: str, message: str, *, status: int, **extra: Any) -> Any:
        return self.web.json_response(
            {"error_code": code, "message": message, **extra}, status=status
        )

    def _bad_request(self, message: str) -> Any:
        return self._error("BAD_REQUEST", message, status=400)
