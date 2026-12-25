"""The operational endpoints every HTTP-capable EasyCat server answers.

* ``GET /health/live``: 200 as long as the process can answer.
* ``GET /health/ready``: 200, or 503 with the reasons while the server is
  draining or at capacity.
* ``GET /metrics``: the server's counters as JSON.

The health answers are open, because a probe carries no token, and they name
nothing but the check that failed. ``/metrics`` asks for what the server asks its
callers for: its bearer token, whenever it has one.
"""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

from websockets.datastructures import Headers
from websockets.http11 import Request, Response

from easycat._internal.auth import from_aiohttp_request, from_websocket
from easycat.server.metrics import ROUTE_TEMPLATES, record_request

if TYPE_CHECKING:
    from easycat._internal.auth import AuthPolicy, RequestLike
    from easycat.server.capacity import CapacityGate


class OperationalEndpoints:
    """Answer ``/health/live``, ``/health/ready`` and ``/metrics`` for one server.

    An aiohttp server calls :meth:`add_to`. A ``websockets`` server calls
    :meth:`answer_handshake` first thing in its ``process_request`` hook.
    """

    PATHS = ("/health/live", "/health/ready", "/metrics")

    def __init__(self, gate: CapacityGate[Any], *, auth: AuthPolicy | None) -> None:
        self._gate = gate
        self._auth = auth
        self._requests_total = 0

    def add_to(self, app: Any, *, web: Any) -> None:
        """Add the endpoints to an aiohttp ``app`` and count all its requests."""

        def handler_for(path: str) -> Callable[[Any], Awaitable[Any]]:
            async def handle(request: Any) -> Any:
                status, body = self._answer(path, from_aiohttp_request(request))
                return web.json_response(body, status=status)

            return handle

        for path in self.PATHS:
            app.router.add_get(path, handler_for(path))

        @web.middleware
        async def count_requests(request: Any, handler: Any) -> Any:
            started = time.perf_counter()
            # ``finally`` so that a handler that raises is counted too.
            try:
                return await handler(request)
            finally:
                resource = request.match_info.route.resource
                route = resource.canonical if resource is not None else "other"
                self._count_request(route, started)

        app.middlewares.append(count_requests)

    def answer_handshake(self, request: Request) -> Response | None:
        """Answer a plain HTTP request that reached a ``websockets`` listener.

        Returns ``None`` for any other path, so that the handshake goes on.
        """
        path = request.path.partition("?")[0]
        if path not in self.PATHS:
            return None
        started = time.perf_counter()
        status, body = self._answer(path, from_websocket(request.headers, request.path))
        self._count_request(path, started)
        payload = json.dumps(body).encode()
        headers = Headers(
            {
                "Content-Type": "application/json; charset=utf-8",
                "Content-Length": str(len(payload)),
                "Connection": "close",
            }
        )
        return Response(status.value, status.phrase, headers, payload)

    def _answer(self, path: str, request: RequestLike) -> tuple[HTTPStatus, dict[str, object]]:
        if path == "/health/ready" and (reasons := self._not_ready_reasons()):
            return HTTPStatus.SERVICE_UNAVAILABLE, {"status": "not_ready", "reasons": reasons}
        if path != "/metrics":
            return HTTPStatus.OK, {"status": "ok"}
        if self._auth is not None and not (result := self._auth.authorize(request)).allowed:
            status_code, message = result.refusal
            return status_code, {"error": message}
        return HTTPStatus.OK, {
            "active_sessions": self._gate.reserved_count,
            "max_sessions": self._gate.max_sessions,
            "draining": self._gate.is_draining,
            "requests_total": self._requests_total,
            "sessions_rejected_total": self._gate.rejected_total,
        }

    def _not_ready_reasons(self) -> list[str]:
        reasons = []
        if self._gate.is_draining:
            reasons.append("draining")
        if self._gate.reserved_count >= self._gate.max_sessions:
            reasons.append("at_capacity")
        return reasons

    def _count_request(self, route: str, started: float) -> None:
        self._requests_total += 1
        record_request(
            route if route in ROUTE_TEMPLATES else "other",
            duration_s=time.perf_counter() - started,
            server_state=self._gate.state,
        )
