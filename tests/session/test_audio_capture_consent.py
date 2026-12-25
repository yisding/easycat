"""A session records audio only while it is allowed to."""

from __future__ import annotations

import asyncio
import threading
import uuid
from dataclasses import replace
from typing import Any

import pytest

from easycat import AudioChunk, DebugConfig, Session
from easycat.audio.format import PCM16_MONO_16K
from easycat.journal.artifacts import ArtifactWriteReceipt
from easycat.session._stages.capture import put_artifact_async
from tests._sessions import make_session, make_text_session


def _recording(capture_audio: Any) -> Session:
    return make_session(debug=DebugConfig(capture_audio=capture_audio))


class _BlockingArtifactStore:
    """Stores one artifact, once the test lets it."""

    writes_block = True

    def __init__(self) -> None:
        self.started = threading.Event()
        self.release = threading.Event()
        self.refs: set[str] = set()
        self._cleanup_token: str | None = None
        self._lock = threading.Lock()

    def put(self, payload: bytes) -> str:
        return self.put_with_cleanup_token(payload).ref

    def put_with_cleanup_token(self, payload: bytes) -> ArtifactWriteReceipt:
        del payload
        self.started.set()
        if not self.release.wait(timeout=5):
            raise AssertionError("timed out waiting to release artifact put")
        with self._lock:
            created = "blocked-ref" not in self.refs
            self.refs.add("blocked-ref")
            self._cleanup_token = uuid.uuid4().hex
            return ArtifactWriteReceipt(
                "blocked-ref", created=created, cleanup_token=self._cleanup_token
            )

    def delete(self, ref: str) -> None:
        with self._lock:
            self.refs.discard(ref)
            self._cleanup_token = None

    def delete_if_cleanup_token(self, ref: str, cleanup_token: str) -> bool:
        with self._lock:
            if cleanup_token != self._cleanup_token:
                return False
            self.refs.discard(ref)
            self._cleanup_token = None
            return True


async def test_the_setting_is_asked_each_time_and_the_session_can_override_it() -> None:
    consent = {"given": False}
    session = _recording(lambda: consent["given"])

    async def is_recorded(audio: bytes) -> bool:
        ref = await put_artifact_async(session._run_ctx, audio)
        assert ref is None or session._artifact_store.get(ref) == audio
        return ref is not None

    assert not await is_recorded(b"before-consent")
    consent["given"] = True
    assert await is_recorded(b"after-consent")

    session.set_audio_capture_enabled(False)
    assert not await is_recorded(b"paused")
    session.set_audio_capture_enabled(True)
    assert await is_recorded(b"resumed")

    consent["given"] = False
    assert not await is_recorded(b"revoked")
    session.set_audio_capture_enabled(None)
    consent["given"] = True
    assert await is_recorded(b"policy-restored")


def test_the_override_must_be_a_bool() -> None:
    with pytest.raises(TypeError, match="bool"):
        make_session().set_audio_capture_enabled(1)  # type: ignore[arg-type]


def test_an_answer_that_is_no_bool_records_nothing() -> None:
    assert _recording(lambda: "yes")._capture_consent.is_given() is False


def test_a_text_session_has_the_setting_too() -> None:
    session = make_text_session(debug=DebugConfig(capture_audio=False))

    assert session._capture_consent.is_given() is False


def test_consent_does_not_cover_what_was_said_before() -> None:
    consent = {"given": False}
    session = _recording(lambda: consent["given"])
    assert session._capture_consent.is_given() is False
    session._turn_manager.on_audio_frame(AudioChunk(data=b"\x00\x00" * 160, format=PCM16_MONO_16K))
    assert session._turn_manager._pre_roll_buffer

    consent["given"] = True
    assert session._capture_consent.is_given() is True

    assert not session._turn_manager._pre_roll_buffer
    assert session._turn_manager.turn_audio == []


async def test_a_write_that_was_running_is_undone_when_consent_ends() -> None:
    store = _BlockingArtifactStore()
    session = _recording(True)
    ctx = replace(session._run_ctx, artifact_store=store)
    write_task = asyncio.create_task(put_artifact_async(ctx, b"sensitive"))
    assert await asyncio.wait_for(asyncio.to_thread(store.started.wait), timeout=1)

    session.set_audio_capture_enabled(False)
    store.release.set()

    assert await write_task is None
    assert store.refs == set()
