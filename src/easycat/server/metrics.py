"""OpenTelemetry metrics of the server layer.

Without an OpenTelemetry SDK every function here is a no-op. The metric names and
label keys are registered in :mod:`easycat._internal.telemetry`, which rejects any
other name or label. It is imported inside each function so that importing the
server package stays light.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal, get_args

if TYPE_CHECKING:
    from easycat._internal.auth import AuthReason

ServerState = Literal["serving", "draining"]
SERVER_STATES: tuple[ServerState, ...] = get_args(ServerState)

#: Every value the ``easycat.route`` label may carry. The label must never hold a
#: raw path, which can contain a token or user content; a request to any other
#: path is recorded as ``"other"``.
ROUTE_TEMPLATES: frozenset[str] = frozenset(
    {
        "/",
        "/health",
        "/health/live",
        "/health/ready",
        "/metrics",
        "/offer",
        "/config",
        "/stats",
        "/twiml",
        "/telnyx",
        "other",
    }
)


def _route_attrs(route: str) -> dict[str, str]:
    """Return the route label, refusing a value outside :data:`ROUTE_TEMPLATES`."""
    if route not in ROUTE_TEMPLATES:
        raise ValueError(
            f"easycat.route must be an enumerated route template, not {route!r}; "
            f"never record a raw path"
        )
    return {"easycat.route": route}


def record_request(route: str, *, duration_s: float, server_state: ServerState) -> None:
    """Record one answered HTTP request: a count and its duration."""
    from easycat._internal import telemetry as observability

    route_attrs = _route_attrs(route)
    observability.increment_counter(
        "easycat.server.requests.total",
        attributes={**route_attrs, "easycat.server_state": server_state},
    )
    observability.record_histogram(
        "easycat.server.request.duration",
        duration_s,
        attributes=route_attrs,
    )


def record_session_rejected(
    *,
    server_state: ServerState,
    auth_result: AuthReason | None = None,
) -> None:
    """Record one conversation turned away.

    ``auth_result`` says why authorization failed (``missing`` or ``invalid``);
    it is ``None`` when the server was full or draining.
    """
    from easycat._internal import telemetry as observability

    attributes: dict[str, str] = {"easycat.server_state": server_state}
    if auth_result is not None:
        attributes["easycat.auth_result"] = auth_result
    observability.increment_counter(
        "easycat.server.sessions.rejected.total",
        attributes=attributes,
    )


def observe_connections_active(count: int, *, server_state: ServerState) -> None:
    """Publish how many conversations hold a capacity slot."""
    from easycat._internal import telemetry as observability

    observability.observe_gauge(
        "easycat.server.connections.active",
        count,
        attributes={"easycat.server_state": server_state},
    )


def observe_draining(is_draining: bool) -> None:
    """Publish whether the server is draining, as 0 or 1."""
    from easycat._internal import telemetry as observability

    observability.observe_gauge("easycat.server.draining", 1 if is_draining else 0)
