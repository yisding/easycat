from __future__ import annotations

import pytest

pytest.importorskip("aiohttp")

import pathlib


async def test_static_aec_js_served_with_correct_content_type(tmp_path):
    """The static route serves ``aec.js`` as JavaScript."""
    from easycat.bundles.bundle import RunBundle
    from easycat.debugger.server import _bundle_source, _make_app

    from ._server_helpers import _build_voice_bundle

    bundle_path = await _build_voice_bundle(tmp_path)
    RunBundle.load(bundle_path)
    source = _bundle_source(bundle_path)
    app = _make_app(source)

    from aiohttp.test_utils import TestClient, TestServer

    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/static/aec.js")
        assert resp.status == 200
        ctype = resp.headers["Content-Type"]
        assert "javascript" in ctype or "ecmascript" in ctype, ctype
        body = await resp.text()
        assert "EasyCatAec" in body


def _static_dir() -> pathlib.Path:
    return pathlib.Path(__file__).resolve().parent.parent.parent / "src/easycat/debugger/static"


async def test_static_waveform_js_served_with_correct_content_type(tmp_path):
    """The static route serves ``waveform.js`` as JavaScript."""
    from easycat.bundles.bundle import RunBundle
    from easycat.debugger.server import _bundle_source, _make_app

    from ._server_helpers import _build_voice_bundle

    bundle_path = await _build_voice_bundle(tmp_path)
    RunBundle.load(bundle_path)
    source = _bundle_source(bundle_path)
    app = _make_app(source)

    from aiohttp.test_utils import TestClient, TestServer

    async with TestClient(TestServer(app)) as client:
        resp = await client.get("/static/waveform.js")
        assert resp.status == 200
        ctype = resp.headers["Content-Type"]
        assert "javascript" in ctype or "ecmascript" in ctype, ctype
        body = await resp.text()
        assert "EasyCatWaveform" in body
