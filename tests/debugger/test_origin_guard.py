"""Pages of other sites cannot read or change anything through the browser of the developer."""

from __future__ import annotations

import pytest

pytest.importorskip("aiohttp")

from aiohttp.test_utils import TestClient, TestServer

from easycat.debugger.server import _make_app

from ._server_helpers import HEADERS, debugger_client, recording

_PAGE = {"Host": "localhost:8765", "Origin": "http://localhost:8765"}


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        ({}, 200),
        (_PAGE, 200),
        ({"Origin": "https://evil.example.com"}, 403),
        # Another program on this computer.
        ({**_PAGE, "Origin": "http://localhost:3000"}, 403),
        # A name of an attacker that resolves to this computer.
        ({"Origin": "http://localhost.attacker.example:8765"}, 403),
        ({"Host": "localhost.attacker.example:8765"}, 403),
        ({**_PAGE, "Sec-Fetch-Site": "cross-site"}, 403),
        ({**_PAGE, "Sec-Fetch-Site": "same-origin"}, 200),
    ],
)
async def test_reading(headers: dict[str, str], status: int) -> None:
    async with debugger_client(recording([])) as client:
        assert (await client.get("/api/manifest", headers=headers)).status == status


@pytest.mark.parametrize(
    ("headers", "status"),
    [
        # 405 comes from the route: the guard let it through.
        (HEADERS, 405),
        (_PAGE, 405),
        ({**HEADERS, "Host": "127.0.0.1:8765"}, 403),
        ({"Host": HEADERS["Host"], "Content-Type": "application/json"}, 403),
        # A form can be sent from any site without asking first.
        ({**HEADERS, "Content-Type": "application/x-www-form-urlencoded"}, 415),
    ],
)
async def test_changing(headers: dict[str, str], status: int) -> None:
    async with debugger_client(recording([])) as client:
        response = await client.post(
            "/api/replay", headers=headers, skip_auto_headers=["Content-Type"]
        )
        assert response.status == status


async def test_allow_remote_turns_the_guard_off() -> None:
    app = _make_app(recording([]), allow_remote=True)
    async with TestClient(TestServer(app)) as client:
        headers = {"Host": "debugger.example", "Origin": "https://debugger.example"}
        assert (await client.get("/api/manifest", headers=headers)).status == 200
