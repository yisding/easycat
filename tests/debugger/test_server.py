"""Starting the debugger's server: its routes, its address, and what it needs."""

from __future__ import annotations

import errno
import socket
import sys
import threading
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from easycat.bundles.bundle import RunBundle
from easycat.debugger import serve_bundle, serve_session, server
from easycat.debugger._dev_routes import PickedSession
from easycat.debugger._sources import DebuggerSource
from easycat.debugger.session_registry import SessionIndex
from tests._sessions import make_text_session

from ._server_helpers import record_call


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


@pytest.fixture
def tabs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """Collect the addresses that would open in the browser."""
    addresses: list[str] = []
    monkeypatch.setattr("webbrowser.open", addresses.append)
    return addresses


def test_the_routes() -> None:
    pytest.importorskip("aiohttp")

    def routes(source: DebuggerSource) -> set[tuple[str, str]]:
        app = server._make_app(source)
        return {
            (route.method, route.resource.canonical)
            for route in app.router.routes()
            if route.method != "HEAD"
        }

    base = {
        ("GET", "/"),
        ("GET", "/static"),
        ("GET", "/ws"),
        ("GET", "/api/manifest"),
        ("GET", "/api/records"),
        ("GET", "/api/turns"),
        ("GET", "/api/timeline"),
        ("GET", "/api/transcript"),
        ("GET", "/api/issues"),
        ("GET", "/api/artifact/{ref}"),
        ("GET", "/api/audio/concat/{turn}"),
        ("GET", "/api/audio/waveform/{turn}"),
        ("GET", "/api/aec/{turn}"),
        ("POST", "/api/aec/{turn}/vad-whatif"),
        ("POST", "/api/replay"),
        ("POST", "/api/export"),
        ("POST", "/api/annotate"),
        ("GET", "/api/annotations"),
    }
    assert routes(DebuggerSource()) == base
    assert routes(PickedSession(SessionIndex())) == base | {
        ("GET", "/api/dev/sessions"),
        ("GET", "/api/dev/overview"),
        ("POST", "/api/dev/select"),
    }


def test_a_session_is_served_on_another_thread(tabs: list[str]) -> None:
    pytest.importorskip("aiohttp")
    port = _free_port()
    thread = serve_session(make_text_session(), port=port, in_thread=True)
    assert thread is not None
    assert thread.daemon
    assert tabs == [f"http://127.0.0.1:{port}/"]
    for _ in range(100):
        try:
            with urllib.request.urlopen(tabs[0], timeout=2) as page:
                assert b"<html" in page.read()
            return
        except OSError:
            threading.Event().wait(0.05)
    pytest.fail("the page did not open")


async def test_a_taken_port_is_an_error_before_anything_opens(
    tmp_path: Path, tabs: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    web = pytest.importorskip("aiohttp.web")
    monkeypatch.setattr(web, "run_app", lambda *_a, **_k: pytest.fail("the server started"))
    path = await record_call(tmp_path)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        with pytest.raises(OSError, match=f"Port {port} of 127.0.0.1 is already in use") as error:
            serve_session(make_text_session(), port=port, in_thread=True)
        assert error.value.errno == errno.EADDRINUSE
        with pytest.raises(OSError, match="already in use"):
            serve_bundle(path, port=port)
    assert tabs == []


@pytest.mark.skipif(sys.platform == "win32", reason="Windows has no such state")
def test_a_port_that_was_closed_a_moment_ago_is_free() -> None:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port)) as client:
            connection, _ = listener.accept()
            # The side that closes first keeps the port for a while.
            connection.close()
            assert client.recv(1) == b""
    assert server.port_is_free("127.0.0.1", port)


def test_an_ipv6_address_is_in_brackets(tabs: list[str], monkeypatch: pytest.MonkeyPatch) -> None:
    web = pytest.importorskip("aiohttp.web")
    monkeypatch.setattr(web, "run_app", lambda *_a, **_k: None)
    monkeypatch.setattr(server, "port_is_free", lambda _host, _port: True)
    serve_session(make_text_session(), host="::1", port=8765)
    assert tabs == ["http://[::1]:8765/"]


def test_a_loaded_bundle_can_have_a_place_for_its_verdicts(monkeypatch, tmp_path: Path) -> None:
    served: list[DebuggerSource] = []
    monkeypatch.setattr(server, "_serve", lambda source, **_how: served.append(source))
    server.serve_run_bundle(RunBundle(), annotate_path=str(tmp_path / "call.zip"))
    server.serve_run_bundle(RunBundle(), label="journal.sqlite")
    assert [source.annotate_path for source in served] == [tmp_path / "call.zip", None]
    assert [source.label for source in served] == ["bundle", "journal.sqlite"]


@pytest.mark.parametrize("host", ["0.0.0.0", "192.0.2.1", "debugger.example"])
def test_other_computers_need_an_opt_in(host: str, caplog: pytest.LogCaptureFixture) -> None:
    with pytest.raises(RuntimeError, match="non-loopback host.*allow_remote=True"):
        serve_session(make_text_session(), host=host)
    server._check_host(host, allow_remote=True)
    assert f"The debugger is open on {host}" in caplog.text


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
def test_this_computer_needs_none(host: str) -> None:
    server._check_host(host, allow_remote=False)


def test_without_aiohttp_the_error_says_what_to_install(monkeypatch: Any) -> None:
    monkeypatch.setitem(sys.modules, "aiohttp", None)
    with pytest.raises(RuntimeError) as error:
        serve_session(make_text_session())
    assert "uv add 'easycat[debugger]'" in str(error.value)
    assert "uv sync --extra debugger --group dev" in str(error.value)
