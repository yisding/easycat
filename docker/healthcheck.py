#!/usr/bin/env python3
"""Container HEALTHCHECK probe for EasyCat server images.

Asks the server's own ``GET /health/live`` and requires an HTTP 2xx response. By
default that is the WebSocket server of the image's CMD, on ``EASYCAT_WS_HOST``
and ``EASYCAT_WS_PORT`` (``127.0.0.1`` and ``8765``). Set ``EASYCAT_HEALTH_URL``
to probe another server, for example
``http://127.0.0.1:8080/health/live`` for the browser server.

The probe asks for liveness, not readiness: some orchestrators replace a container
that is unhealthy, and a server that is only full or draining still has callers.
Point the load balancer at ``/health/ready`` instead.

Exits 0 (healthy) or 1 (unhealthy) per the Docker HEALTHCHECK contract.
"""

from __future__ import annotations

import asyncio
import os
import sys

import httpx

TIMEOUT_S = 2.0


def _health_url() -> str:
    """Return the URL to probe, from the environment."""
    explicit = os.environ.get("EASYCAT_HEALTH_URL", "").strip()
    if explicit:
        return explicit
    host = os.environ.get("EASYCAT_WS_HOST", "127.0.0.1").strip("[]")
    # Wildcard bind addresses are not usable probe destinations; use the loopback
    # address of the same IP family instead.
    host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
    port = os.environ.get("EASYCAT_WS_PORT", "8765")
    return f"http://{f'[{host}]' if ':' in host else host}:{port}/health/live"


async def _check_http(url: str) -> bool:
    try:
        # ``trust_env=False``: the server is in this container, so the probe must not
        # go through the HTTP_PROXY that the container uses for the outside world.
        async with httpx.AsyncClient(
            timeout=TIMEOUT_S, follow_redirects=False, trust_env=False
        ) as client:
            response = await client.get(url)
        return response.is_success
    except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError):
        return False


async def main() -> int:
    return 0 if await _check_http(_health_url()) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
