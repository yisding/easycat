"""Building blocks for a multi-session server: capacity, draining, and WebSocket sessions.

Import these names from here; generated phone-server projects do. The
implementations live in :mod:`easycat.server.capacity` and
:mod:`easycat.server.websocket_runtime`.
"""

from __future__ import annotations

from easycat._internal.concurrency import RuntimeSupervisor
from easycat.server.capacity import CapacityGate
from easycat.server.websocket_runtime import (
    WebSocketSessionRuntime,
    cancel_handler_tasks,
    close_websocket_connections,
)

__all__ = [
    "CapacityGate",
    "RuntimeSupervisor",
    "WebSocketSessionRuntime",
    "cancel_handler_tasks",
    "close_websocket_connections",
]
