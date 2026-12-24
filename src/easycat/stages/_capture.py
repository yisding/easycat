"""Debug capture for pipeline stages: consent checks and artifact writes."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any, Literal, TypeVar

from easycat.runtime.artifacts import ArtifactWriteReceipt, FilesystemArtifactStore
from easycat.runtime.context import RunContext

logger = logging.getLogger(__name__)

REDACT_CAPTURE_CHUNK_ATTR = "_easycat_redact_capture"
"""Chunk attribute asking capture to store silence instead of the chunk's audio.

Set by the session router on in-band DTMF tone frames under
``journal_redaction="pii"``: the tones encode the digits, so the captured
artifact keeps the frame length but not its content.
"""

_T = TypeVar("_T")
_ArtifactClass = Literal["replay_critical", "debug_verbose"]


def captures_verbose_stage_io(ctx: RunContext) -> bool:
    """Whether per-frame stage spans and replay artifacts should be retained."""
    return ctx.journal is not None and ctx.journal_detail == "full"


def audio_capture_allowed(ctx: RunContext, audio: Any = None) -> bool:
    """Return and, where possible, stamp the capture decision for audio."""
    stamped = getattr(audio, "_easycat_capture_allowed", None)
    if isinstance(stamped, bool):
        return stamped
    allowed = ctx.audio_capture_enabled is None or ctx.audio_capture_enabled()
    set_audio_capture_allowed(audio, allowed)
    return allowed


def audio_input_capture_allowed(ctx: RunContext, input_: Any) -> bool:
    """Require every chunk in a buffered input to have been capture-eligible."""
    if input_ is None or isinstance(input_, (bytes, bytearray)):
        return audio_capture_allowed(ctx, input_)
    if isinstance(getattr(input_, "data", None), (bytes, bytearray)):
        return audio_capture_allowed(ctx, input_)
    try:
        decisions = [audio_capture_allowed(ctx, item) for item in input_]
    except TypeError:
        return audio_capture_allowed(ctx, input_)
    return bool(decisions) and all(decisions)


def set_audio_capture_allowed(audio: Any, allowed: bool) -> None:
    if audio is None or isinstance(audio, (bytes, bytearray)):
        return
    try:
        audio._easycat_capture_allowed = allowed
    except Exception:
        logger.debug("Could not stamp audio capture decision", exc_info=True)


async def store_audio(ctx: RunContext, audio: Any, *, allowed: bool = True) -> str | None:
    """Store the bytes behind *audio*, if its capture is allowed, and return their ref.

    ``allowed`` narrows the consent stamped on *audio* itself: pass the decision
    made for the input when *audio* was derived from it.
    """
    payload = audio_payload(audio)
    if payload and getattr(audio, REDACT_CAPTURE_CHUNK_ATTR, False):
        payload = bytes(len(payload))
    allowed = allowed and audio_capture_allowed(ctx, audio)
    return await put_artifact_async(ctx, payload, capture_allowed=allowed)


async def put_artifact_async(
    ctx: RunContext,
    payload: bytes | None,
    *,
    artifact_class: _ArtifactClass = "replay_critical",
    capture_allowed: bool | None = None,
) -> str | None:
    """Store ``payload`` in ``ctx.artifact_store`` and return its ref.

    Returns ``None`` when there is no store, the payload is empty, the
    journal is already degraded, or the store silently rejects the write
    (over size cap). Callers should treat the ref as optional and fall back
    to inline ``data``.

    ``FilesystemArtifactStore.put`` does a sha256 plus a temp
    write-and-rename (a blocking, fsync-class syscall). On the live audio
    loop — where every mic/VAD/TTS frame runs through a stage's ``execute``
    — doing that inline would stall the asyncio event loop, so for a
    filesystem store the write runs on a worker thread via
    :func:`asyncio.to_thread` and ``debug="full"`` still captures durably.

    In-memory stores (``debug="light"``, the default) do a microsecond-scale
    sha256 + lock + dict insert with no syscall, so the write runs inline: a
    thread hop there is pure overhead (executor queue contention, GIL
    ping-pong, an extra loop wakeup) at ~50 fps across every capture site.

    Either way the write settles before this coroutine returns. If the
    caller cancels a blocking write, this helper waits for the worker and,
    when the store supports conditional cleanup tokens, removes an artifact
    created by that write before propagating cancellation.
    """
    store = ctx.artifact_store
    if (
        store is None
        or not payload
        or _journal_is_degraded(ctx)
        or not _capture_is_enabled(ctx, capture_allowed)
    ):
        return None
    capture_epoch = _capture_epoch(ctx)
    if _writes_block(store):
        return await _put_blocking_artifact(ctx, store, payload, artifact_class, capture_epoch)
    receipt = _put_with_cleanup_receipt(store, payload, artifact_class)
    ref = receipt.ref if receipt is not None else store.put(payload, artifact_class=artifact_class)
    if ref and not _capture_write_is_current(ctx, capture_epoch):
        cleanup = _receipt_cleanup(receipt)
        if cleanup is not None:
            store.delete_if_cleanup_token(*cleanup)
        return None
    return ref or None


async def _put_blocking_artifact(
    ctx: RunContext,
    store: Any,
    payload: bytes,
    artifact_class: _ArtifactClass,
    capture_epoch: int | None,
) -> str | None:
    put_with_token = _cleanup_token_put(store)
    owns_cleanup = put_with_token is not None
    put = put_with_token or store.put
    put_operation = asyncio.create_task(
        asyncio.to_thread(put, payload, artifact_class=artifact_class)
    )
    result, cancellation = await _await_artifact_put(
        put_operation,
        token_aware=owns_cleanup,
    )
    if owns_cleanup and not isinstance(result, ArtifactWriteReceipt):
        if cancellation is not None:
            raise cancellation
        raise TypeError("put_with_cleanup_token() must return ArtifactWriteReceipt")
    receipt = result if isinstance(result, ArtifactWriteReceipt) else None
    ref = receipt.ref if receipt is not None else result
    if cancellation is not None:
        cleanup = _receipt_cleanup(receipt)
        if cleanup is not None:
            try:
                await _delete_blocking_artifact(store, *cleanup)
            except BaseException:
                # Cancellation remains the caller-visible outcome, but retain
                # diagnostics if a custom store could not clean up.
                logger.warning(
                    "Artifact cleanup failed after cancellation for ref=%s",
                    ref,
                    exc_info=True,
                )
        raise cancellation
    if ref and not _capture_write_is_current(ctx, capture_epoch):
        cleanup = _receipt_cleanup(receipt)
        if cleanup is not None:
            delete_cancellation = await _delete_blocking_artifact(store, *cleanup)
            if delete_cancellation is not None:
                raise delete_cancellation
        return None
    return ref or None


async def _await_artifact_put(
    operation: asyncio.Task[Any],
    *,
    token_aware: bool,
) -> tuple[Any, asyncio.CancelledError | None]:
    """Settle a blocking put while preserving its non-raising contract."""
    try:
        return await _await_owned_artifact_io(operation)
    except Exception:
        # ArtifactStore.put is a non-raising boundary. Keep a custom blocking
        # store that violates that contract from aborting the calling stage.
        logger.warning("Artifact write failed", exc_info=True)
        fallback = (
            ArtifactWriteReceipt("", created=False, cleanup_token=None) if token_aware else ""
        )
        return fallback, None


async def _await_owned_artifact_io(
    operation: asyncio.Task[_T],
) -> tuple[_T, asyncio.CancelledError | None]:
    """Wait for thread-backed artifact I/O without abandoning its worker."""
    cancellation: asyncio.CancelledError | None = None
    try:
        return await asyncio.shield(operation), None
    except asyncio.CancelledError as exc:
        if operation.cancelled():
            raise
        cancellation = exc

    settled = asyncio.Event()
    operation.add_done_callback(lambda _operation: settled.set())
    while not operation.done():
        try:
            await settled.wait()
        except asyncio.CancelledError:
            # Repeated cancellation must not detach the worker or its cleanup.
            continue

    try:
        return operation.result(), cancellation
    except BaseException:
        if cancellation is not None:
            # The caller already cancelled this operation. Retrieve the worker
            # failure above, then keep cancellation as the observable result.
            raise cancellation from None
        raise


async def _delete_blocking_artifact(
    store: Any,
    ref: str,
    cleanup_token: str,
) -> asyncio.CancelledError | None:
    """Delete a ref while retaining ownership through repeated cancellation."""
    delete_operation = asyncio.create_task(
        asyncio.to_thread(
            store.delete_if_cleanup_token,
            ref,
            cleanup_token,
        )
    )
    _, cancellation = await _await_owned_artifact_io(delete_operation)
    return cancellation


def _cleanup_token_put(store: Any) -> Callable[..., Any] | None:
    """Return the store's token-issuing put when it can also redeem the token."""
    put_with_token = getattr(store, "put_with_cleanup_token", None)
    delete_with_token = getattr(store, "delete_if_cleanup_token", None)
    if callable(put_with_token) and callable(delete_with_token):
        return put_with_token
    return None


def _put_with_cleanup_receipt(
    store: Any,
    payload: bytes,
    artifact_class: _ArtifactClass,
) -> ArtifactWriteReceipt | None:
    put_with_token = _cleanup_token_put(store)
    if put_with_token is None:
        return None
    receipt = put_with_token(payload, artifact_class=artifact_class)
    if not isinstance(receipt, ArtifactWriteReceipt):
        raise TypeError("put_with_cleanup_token() must return ArtifactWriteReceipt")
    return receipt


def _receipt_cleanup(receipt: ArtifactWriteReceipt | None) -> tuple[str, str] | None:
    if receipt is None or not receipt.ref or not receipt.created or receipt.cleanup_token is None:
        return None
    return receipt.ref, receipt.cleanup_token


def _journal_is_degraded(ctx: RunContext) -> bool:
    """Whether stage artifacts can no longer receive a journal reference."""
    return ctx.journal is not None and bool(ctx.journal.degraded)


def _capture_is_enabled(ctx: RunContext, capture_allowed: bool | None) -> bool:
    return capture_allowed is not False and (
        ctx.audio_capture_enabled is None or ctx.audio_capture_enabled()
    )


def _capture_epoch(ctx: RunContext) -> int | None:
    return ctx.audio_capture_epoch() if ctx.audio_capture_epoch is not None else None


def _capture_write_is_current(ctx: RunContext, started_epoch: int | None) -> bool:
    if ctx.audio_capture_enabled is not None and not ctx.audio_capture_enabled():
        return False
    return (
        started_epoch is None
        or ctx.audio_capture_epoch is None
        or ctx.audio_capture_epoch() == started_epoch
    )


def _writes_block(store: Any) -> bool:
    """Whether ``store.put`` blocks on a syscall and should run off-loop.

    A store can declare this itself via a ``writes_block`` attribute — the
    escape hatch for custom ``ArtifactStore`` implementations (S3/NFS-backed,
    wrappers around the filesystem store) whose ``put`` does I/O. Otherwise
    only disk-backed stores (``FilesystemArtifactStore``) do fsync-class
    I/O; in-memory backends insert into a dict and must run inline to avoid
    a per-frame thread hop on the live audio loop.
    """
    declared = getattr(store, "writes_block", None)
    if declared is not None:
        return bool(declared)
    return isinstance(store, FilesystemArtifactStore)


def audio_format_fields(audio: Any) -> dict[str, Any]:
    """Best-effort extraction of PCM format fields from an AudioChunk-like.

    Returns an empty dict for inputs without a ``format`` attribute so
    callers can unconditionally splice it into ``data_extra``.
    """
    fmt = getattr(audio, "format", None)
    if fmt is None:
        return {}
    return {
        "sample_rate": getattr(fmt, "sample_rate", None),
        "channels": getattr(fmt, "channels", None),
        "sample_width": getattr(fmt, "sample_width", None),
        "encoding": getattr(fmt, "encoding", None),
    }


def audio_payload(audio: Any) -> Any:
    """Return the raw bytes behind *audio*: a chunk's ``data``, or bytes as given."""
    return audio if isinstance(audio, bytes) else getattr(audio, "data", None)


def audio_payload_fields(audio: Any) -> dict[str, Any]:
    """Return the ``audio_bytes`` count and PCM format fields for a journal record."""
    payload = audio_payload(audio)
    size = len(payload) if isinstance(payload, (bytes, bytearray)) else 0
    return {"audio_bytes": size, **audio_format_fields(audio)}


def audio_frame_fields(audio: Any) -> dict[str, Any]:
    """Return :func:`audio_payload_fields` plus ``duration_ms`` when it is known."""
    fields = audio_payload_fields(audio)
    duration = getattr(audio, "duration_ms", None)
    if duration is not None:
        fields["duration_ms"] = duration
    return fields
