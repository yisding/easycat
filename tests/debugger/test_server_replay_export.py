from __future__ import annotations

import pytest

pytest.importorskip("aiohttp")

from easycat.config import create_text_session
from easycat.debugger._sources import _session_source
from easycat.debugger.server import _bundle_source, _make_app
from easycat.journal import InMemoryRingBuffer
from easycat.journal.artifacts import InMemoryArtifactStore

from ._server_helpers import _SAFE_HEADERS, _build_voice_bundle, _DeterministicAgent


async def test_api_replay_runs_against_bundle(tmp_path):
    """``POST /api/replay`` returns the bundle's records as frames."""
    bundle_path = await _build_voice_bundle(tmp_path)
    source = _bundle_source(bundle_path)
    app = _make_app(source)
    from aiohttp.test_utils import TestClient, TestServer

    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/api/replay", json={}, headers=_SAFE_HEADERS)
        assert resp.status == 200
        body = await resp.json()
        assert body["frame_count"] > 0


async def test_api_replay_runs_off_event_loop_thread(tmp_path):
    """Reading a large bundle must not block aiohttp."""
    import threading

    bundle_path = await _build_voice_bundle(tmp_path)
    source = _bundle_source(bundle_path)
    original_replay = source._replay_fn
    assert original_replay is not None
    event_loop_thread = threading.current_thread()
    replay_threads = []

    def _record_thread(**kwargs):
        replay_threads.append(threading.current_thread())
        return original_replay(**kwargs)

    source._replay_fn = _record_thread
    app = _make_app(source)
    from aiohttp.test_utils import TestClient, TestServer

    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/api/replay", json={}, headers=_SAFE_HEADERS)
        assert resp.status == 200

    assert replay_threads
    assert replay_threads[0] is not event_loop_thread


async def test_api_replay_rejected_for_live_sessions():
    """Live-session sources don't have a bundle to replay; the endpoint
    must respond with 405, not crash."""
    artifact_store = InMemoryArtifactStore()
    journal = InMemoryRingBuffer(capacity=4, artifact_store=artifact_store)

    class _StubSession:
        session_id = "live-1"
        is_running = True
        turn_state = "IDLE"
        _artifact_store = artifact_store

        @property
        def journal(self):
            return journal

    source = _session_source(_StubSession())
    app = _make_app(source)
    from aiohttp.test_utils import TestClient, TestServer

    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/api/replay", json={}, headers=_SAFE_HEADERS)
        assert resp.status == 405


async def test_export_endpoint_returns_zip_for_live_session():
    """``POST /api/export`` should bundle a live session and return a ZIP."""
    session = create_text_session(agent=_DeterministicAgent(), debug="full", wrap_agent=False)
    await session.send_text("export-me")
    source = _session_source(session)
    from easycat.debugger import _sources as sources

    source._export_fn = lambda: sources._bundle_zip_from_session(session)
    app = _make_app(source)
    from aiohttp.test_utils import TestClient, TestServer

    try:
        async with TestClient(TestServer(app)) as client:
            resp = await client.post("/api/export", headers=_SAFE_HEADERS)
            assert resp.status == 200
            body = await resp.read()
            # ZIP magic.
            assert body[:2] == b"PK"
    finally:
        await session.stop()


async def test_export_turn_returns_single_turn_slice(tmp_path):
    """``POST /api/export?turn=<id>`` returns a ZIP whose journal has only
    that turn — the SPA "Save as test case" flow."""
    import io
    import zipfile

    from easycat.debugger import _sources as sources

    session = create_text_session(agent=_DeterministicAgent(), debug="full", wrap_agent=False)
    await session.send_text("slice-me")
    # Resolve the turn id the session recorded.
    turn_ids = sorted({r.turn_id for r in session.journal.read() if getattr(r, "turn_id", None)})
    assert turn_ids, "session should have recorded at least one turn"
    turn_id = turn_ids[0]

    source = _session_source(session)
    source._export_turn_fn = lambda tid: sources._turn_bundle_zip_from_session(session, tid)
    app = _make_app(source)
    from aiohttp.test_utils import TestClient, TestServer

    try:
        async with TestClient(TestServer(app)) as client:
            resp = await client.post(f"/api/export?turn={turn_id}", headers=_SAFE_HEADERS)
            assert resp.status == 200
            body = await resp.read()
            assert body[:2] == b"PK"
            with zipfile.ZipFile(io.BytesIO(body)) as zf:
                journal = zf.read("journal.ndjson").decode("utf-8")
            import json as _json

            turns = {_json.loads(line)["turn_id"] for line in journal.splitlines() if line.strip()}
            assert turns == {turn_id}
    finally:
        await session.stop()


async def test_export_turn_unknown_turn_returns_404(tmp_path):
    from easycat.debugger import _sources as sources

    session = create_text_session(agent=_DeterministicAgent(), debug="full", wrap_agent=False)
    await session.send_text("hi")
    source = _session_source(session)
    source._export_turn_fn = lambda tid: sources._turn_bundle_zip_from_session(session, tid)
    app = _make_app(source)
    from aiohttp.test_utils import TestClient, TestServer

    try:
        async with TestClient(TestServer(app)) as client:
            resp = await client.post("/api/export?turn=turn-does-not-exist", headers=_SAFE_HEADERS)
            assert resp.status == 404
    finally:
        await session.stop()


async def test_export_turn_invalid_turn_id_returns_400(tmp_path):
    session = create_text_session(agent=_DeterministicAgent(), debug="full", wrap_agent=False)
    await session.send_text("hi")
    source = _session_source(session)
    from easycat.debugger import _sources as sources

    source._export_turn_fn = lambda tid: sources._turn_bundle_zip_from_session(session, tid)
    app = _make_app(source)
    from aiohttp.test_utils import TestClient, TestServer

    try:
        async with TestClient(TestServer(app)) as client:
            resp = await client.post("/api/export?turn=" + "x" * 200, headers=_SAFE_HEADERS)
            assert resp.status == 400
    finally:
        await session.stop()


async def test_export_rejected_for_bundle_source(tmp_path):
    bundle_path = await _build_voice_bundle(tmp_path)
    source = _bundle_source(bundle_path)
    app = _make_app(source)
    from aiohttp.test_utils import TestClient, TestServer

    async with TestClient(TestServer(app)) as client:
        resp = await client.post(
            "/api/export",
            headers=_SAFE_HEADERS,
        )
        assert resp.status == 405


async def test_replay_rejects_unknown_keys(tmp_path):
    bundle_path = await _build_voice_bundle(tmp_path)
    source = _bundle_source(bundle_path)
    app = _make_app(source)
    from aiohttp.test_utils import TestClient, TestServer

    async with TestClient(TestServer(app)) as client:
        resp = await client.post(
            "/api/replay",
            json={"rm_rf": "/"},
            headers=_SAFE_HEADERS,
        )
        assert resp.status == 400


async def test_replay_rejects_malformed_json(tmp_path):
    bundle_path = await _build_voice_bundle(tmp_path)
    source = _bundle_source(bundle_path)
    app = _make_app(source)
    from aiohttp.test_utils import TestClient, TestServer

    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/api/replay", data=b"{not json", headers=_SAFE_HEADERS)
        assert resp.status == 400


async def test_replay_rejects_oversized_json_integer(tmp_path):
    bundle_path = await _build_voice_bundle(tmp_path)
    source = _bundle_source(bundle_path)
    app = _make_app(source)
    from aiohttp.test_utils import TestClient, TestServer

    async with TestClient(TestServer(app)) as client:
        resp = await client.post(
            "/api/replay",
            data=b'{"from_sequence":' + b"9" * 5000 + b"}",
            headers=_SAFE_HEADERS,
        )
        assert resp.status == 400


async def test_replay_rejects_non_object_json(tmp_path):
    bundle_path = await _build_voice_bundle(tmp_path)
    source = _bundle_source(bundle_path)
    app = _make_app(source)
    from aiohttp.test_utils import TestClient, TestServer

    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/api/replay", data=b"null", headers=_SAFE_HEADERS)
        assert resp.status == 400


async def test_export_without_journal_returns_409(tmp_path):
    """Live session with debug='off' (no journal) can't export — endpoint
    must return 409, not crash."""
    artifact_store = InMemoryArtifactStore()

    class _StubSession:
        session_id = "no-journal"
        is_running = False
        turn_state = "IDLE"
        _artifact_store = artifact_store
        journal = None

    source = _session_source(_StubSession())

    # Wire the export function so the endpoint can call it.
    from easycat.debugger import _sources as sources

    source._export_fn = lambda: sources._bundle_zip_from_session(_StubSession())
    app = _make_app(source)
    from aiohttp.test_utils import TestClient, TestServer

    async with TestClient(TestServer(app)) as client:
        resp = await client.post(
            "/api/export",
            headers=_SAFE_HEADERS,
        )
        assert resp.status == 409


async def test_api_replay_returns_serialized_frames(tmp_path):
    """``POST /api/replay`` should return the frame list, with bytes
    blobs stripped (raw bytes can't go through JSON) and refs preserved
    so the UI can fetch artifacts on demand from ``/api/artifact/{ref}``."""
    bundle_path = await _build_voice_bundle(tmp_path)
    source = _bundle_source(bundle_path)
    app = _make_app(source)
    from aiohttp.test_utils import TestClient, TestServer

    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/api/replay", json={}, headers=_SAFE_HEADERS)
        assert resp.status == 200
        body = await resp.json()
        assert isinstance(body["frames"], list)
        assert len(body["frames"]) == body["frame_count"]
        assert body["total_frames"] >= body["frame_count"]
        assert body["frames_truncated"] is False
        for frame in body["frames"]:
            # Bytes blobs must be stripped; refs survive.
            assert "input_blob" not in frame
            assert "output_blob" not in frame
            for required in ("sequence", "stage", "kind", "name", "data"):
                assert required in frame
            assert isinstance(frame["input_blob_size"], int)
            assert isinstance(frame["output_blob_size"], int)


async def test_api_replay_accepts_window_and_stage_filter(tmp_path):
    """``from_sequence``/``to_sequence`` and ``stage_filter`` pick the frames."""
    bundle_path = await _build_voice_bundle(tmp_path)
    source = _bundle_source(bundle_path)
    app = _make_app(source)
    from aiohttp.test_utils import TestClient, TestServer

    async with TestClient(TestServer(app)) as client:
        resp = await client.post(
            "/api/replay",
            json={"stage_filter": ["tts"]},
            headers=_SAFE_HEADERS,
        )
        assert resp.status == 200
        body = await resp.json()
        assert body["frames"], "tts stage should produce at least one frame"
        for frame in body["frames"]:
            assert frame["stage"] == "tts"

        first = body["frames"][0]["sequence"]
        resp = await client.post(
            "/api/replay",
            json={"from_sequence": first, "to_sequence": first},
            headers=_SAFE_HEADERS,
        )
        assert resp.status == 200
        body = await resp.json()
        assert [frame["sequence"] for frame in body["frames"]] == [first]


async def test_api_replay_rejects_unknown_stage(tmp_path):
    """An unknown stage in ``stage_filter`` must return 400 with a
    ``BAD_REQUEST`` error_code rather than silently producing no frames."""
    bundle_path = await _build_voice_bundle(tmp_path)
    source = _bundle_source(bundle_path)
    app = _make_app(source)
    from aiohttp.test_utils import TestClient, TestServer

    async with TestClient(TestServer(app)) as client:
        resp = await client.post(
            "/api/replay",
            json={"stage_filter": ["bogus_stage"]},
            headers=_SAFE_HEADERS,
        )
        assert resp.status == 400
        body = await resp.json()
        assert body["error_code"] == "BAD_REQUEST"
        assert "bogus_stage" in body["message"]


async def test_api_replay_caps_frame_count(tmp_path, monkeypatch):
    """Frame payload is capped at ``_REPLAY_FRAME_LIMIT`` so a giant
    bundle can't blow the response.  When the cap fires, ``frames``
    is truncated, ``frames_truncated`` is True, and ``total_frames``
    reports the full count."""
    from easycat.debugger import _sources

    # ``_REPLAY_FRAME_LIMIT`` physically lives in ``_sources`` (QS3); patch the
    # module the replay closure reads it from, not the ``server`` facade alias.
    monkeypatch.setattr(_sources, "_REPLAY_FRAME_LIMIT", 3)

    bundle_path = await _build_voice_bundle(tmp_path)
    source = _bundle_source(bundle_path)
    app = _make_app(source)
    from aiohttp.test_utils import TestClient, TestServer

    async with TestClient(TestServer(app)) as client:
        resp = await client.post("/api/replay", json={}, headers=_SAFE_HEADERS)
        assert resp.status == 200
        body = await resp.json()
        assert body["frames_truncated"] is True
        assert body["frame_count"] == 3
        assert body["total_frames"] > 3
        assert len(body["frames"]) == 3
