"""WebSocket voice chat that a supervisor can listen to.

Each caller has a session of their own. A supervisor connects to a second WebSocket
endpoint, names the ``session_id`` to hear, and gets the audio of the caller and of the
bot. The supervisor cannot speak.

This is live audio of other people, so the endpoint asks every supervisor for
``EASYCAT_SUPERVISOR_TOKEN``. The servers listen on this computer only: change ``HOST``
to let other computers in.

Setup:
    export OPENAI_API_KEY="..."
    export EASYCAT_SUPERVISOR_TOKEN="..."
    uv sync --extra openai --extra openai-agents --group dev
    uv run easycat doctor
    uv run python examples/ws_supervisor_server.py
    uv run --env-file .env python examples/ws_supervisor_server.py  # if keys live in .env

Open:
    Caller UI:     http://localhost:8080/ws_browser_client.html
    Supervisor UI: http://localhost:8080/ws_supervisor_client.html
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import json
import threading
from http.server import HTTPServer, SimpleHTTPRequestHandler
from pathlib import Path

import websockets
from websockets.asyncio.server import ServerConnection
from websockets.typing import Origin

from easycat import SessionManager, VoiceApp, require_env
from easycat.server import SessionAudioBroadcaster
from easycat.server.supervisor import serve_supervisor_websocket
from easycat.transports import WebSocketConnectionTransport
from easycat.transports.limits import MAX_WEBSOCKET_MESSAGE_BYTES

HOST = "127.0.0.1"
HTTP_PORT = 8080
CALLER_WS_PORT = 8765
SUPERVISOR_WS_PORT = 8766


def serve_pages() -> None:
    pages = functools.partial(SimpleHTTPRequestHandler, directory=str(Path(__file__).parent))
    HTTPServer((HOST, HTTP_PORT), pages).serve_forever()


async def main() -> None:
    require_env("OPENAI_API_KEY")
    supervisor_token = require_env("EASYCAT_SUPERVISOR_TOKEN")
    from agents import Agent

    bot = VoiceApp(Agent(name="assistant", instructions="You are a helpful voice assistant."))
    manager = SessionManager()
    broadcasters: dict[str, SessionAudioBroadcaster] = {}

    async def handle_caller(ws: ServerConnection) -> None:
        session = bot.session(WebSocketConnectionTransport(ws))
        broadcaster = SessionAudioBroadcaster(session)
        broadcasters[session.session_id] = broadcaster
        try:
            async with manager.connection(session.session_id, session, show_transcript=True):
                # The caller's page shows the id to give to the supervisor.
                await ws.send(json.dumps({"type": "session", "session_id": session.session_id}))
                await ws.wait_closed()
        finally:
            del broadcasters[session.session_id]
            broadcaster.close()

    async def handle_supervisor(ws: ServerConnection) -> None:
        await serve_supervisor_websocket(ws, broadcasters, expected_token=supervisor_token)

    threading.Thread(target=serve_pages, daemon=True).start()
    # A page of any other site could connect to this computer too.
    pages = [Origin(f"http://localhost:{HTTP_PORT}"), None]
    serve = functools.partial(
        websockets.serve, host=HOST, origins=pages, max_size=MAX_WEBSOCKET_MESSAGE_BYTES
    )
    async with (
        serve(handle_caller, port=CALLER_WS_PORT),
        serve(handle_supervisor, port=SUPERVISOR_WS_PORT),
    ):
        print(f"Caller UI:     http://localhost:{HTTP_PORT}/ws_browser_client.html")
        print(f"Supervisor UI: http://localhost:{HTTP_PORT}/ws_supervisor_client.html")
        print("Press Ctrl+C to stop.")
        await asyncio.Future()


if __name__ == "__main__":
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main())
