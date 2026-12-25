"""Provider Protocol interfaces for EasyCat.

All providers are defined as typing.Protocol classes so that implementations
use structural subtyping (duck typing) rather than requiring inheritance.

Providers produce provider-scoped events (STTEvent, TTSEvent) via async
iterators. The Session is the single place that maps these to EasyCat events.

The required interfaces come first. The rest of the file is optional: a provider
gains a capability by having the hooks it names, and the helpers next to each
protocol tell whether a given object has them.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import AsyncIterator
from functools import lru_cache
from typing import TYPE_CHECKING, Any, ClassVar, Protocol, cast, runtime_checkable

from easycat._internal.task_scope import RuntimeScope
from easycat.audio.format import AudioChunk
from easycat.events import Event, EventBus, STTEvent, TTSEvent

if TYPE_CHECKING:
    from easycat.audio.dtmf_tones import DTMFPlaybackOutcome
    from easycat.tts.input import TTSInput

logger = logging.getLogger(__name__)


class ProviderConfig(Protocol):
    """The settings of a provider, such as ``DeepgramSTTConfig``: any dataclass."""

    __dataclass_fields__: ClassVar[dict[str, Any]]


# ── STT Provider ───────────────────────────────────────────────────


@runtime_checkable
class STTProvider(Protocol):
    """Speech-to-text provider interface.

    Providers stream audio in via `send_audio` and produce `STTEvent` objects
    via the `events()` async iterator. Session consumes these and emits
    EasyCat-level STTPartial/STTFinal events. Providers never emit EasyCat
    events directly.

    Optional teardown hook
    ----------------------
    Session invokes an ``async def aclose(self) -> None`` (or sync/async
    ``close``) on the provider during ``stop()``/``close`` via
    ``close_if_supported``. It is *not* a required
    member of this Protocol (so stubs like ``NoopSTT`` stay conformant and
    ``isinstance`` checks keep working), but providers that hold a socket
    or an ``httpx`` client should implement it to release those resources
    on session teardown rather than relying on garbage collection.
    """

    async def start_stream(self) -> None:
        """Begin a new STT stream session."""
        ...

    async def send_audio(self, chunk: AudioChunk) -> None:
        """Send an audio chunk to the active STT stream."""
        ...

    async def commit_segment(self) -> bool:
        """Finalize the current STT segment without ending the stream.

        Returns ``True`` when the provider accepted a segment commit request.
        Acceptance does not guarantee a subsequent ``FINAL``: providers may
        suppress empty/silent segments or receive an empty backend response.
        Consumers must use the :meth:`events` stream as the source of
        transcript completion. Providers that do not support segmented
        commits return ``False``.
        """
        ...

    async def end_stream(self) -> None:
        """Signal that no more audio will be sent for the current stream."""
        ...

    def events(self) -> AsyncIterator[STTEvent]:
        """Return a fresh async iterator of provider-scoped STT events.

        Every call must return a new iterator for the current stream. It must
        terminate after :meth:`end_stream`; Session calls ``events()`` again
        on the next turn and an exhausted cached iterator would silently lose
        all later transcripts.
        """
        ...


@runtime_checkable
class PendingCommitReporter(Protocol):
    """Optional STT-provider capability: report uncommitted audio size.

    Providers that can measure how much audio is buffered but not yet
    committed implement ``pending_commit_bytes()`` so the journal can
    record *why* a segment commit was accepted or skipped. This is an
    opt-in capability, not part of the core :class:`STTProvider` contract;
    providers that cannot report it are simply not instances of this
    Protocol and the committer records ``None``.
    """

    def pending_commit_bytes(self) -> int | None:
        """Return bytes buffered since the last successful commit, if known."""
        ...


# ── TTS Provider ───────────────────────────────────────────────────


@runtime_checkable
class TTSProvider(Protocol):
    """Text-to-speech provider interface.

    Call `synthesize` with text to get an async iterator of TTSEvent objects.
    Session maps these to EasyCat-level TTSAudio/TTSMarkers events. Note that
    ``TTSMarkers`` is a best-effort, debug-only event carrying the provider's
    *native* alignment shape (not a normalized cross-provider schema); see
    :class:`~easycat.events.TTSMarkers` for the contract.

    Optional teardown hook
    ----------------------
    Session invokes an ``async def aclose(self) -> None`` (or sync/async
    ``close``) on the provider during ``stop()``/``close`` via
    ``close_if_supported``. It is *not* a required
    member of this Protocol (so stubs like ``NoopTTS`` stay conformant and
    ``isinstance`` checks keep working), but providers that hold a socket
    or an ``httpx`` client (e.g. ``OpenAITTS``, ``ElevenLabsTTS``) should
    implement it to release those resources on session teardown rather
    than relying on garbage collection.
    """

    def synthesize(self, payload: TTSInput | str) -> AsyncIterator[TTSEvent]:
        """Synthesize text into streaming TTSEvent objects."""
        ...

    async def stop(self) -> None:
        """Gracefully stop the current synthesis."""
        ...

    async def cancel(self) -> None:
        """Immediately cancel synthesis and discard pending output."""
        ...


# ── VAD Provider ───────────────────────────────────────────────────


@runtime_checkable
class VADProvider(Protocol):
    """Voice activity detection provider interface.

    Process audio chunks and yield speech start/stop events.
    """

    def process(self, chunk: AudioChunk) -> AsyncIterator[Event]:
        """Process an audio chunk and yield any VAD events (start/stop speaking)."""
        ...

    def configure(
        self,
        *,
        min_speech_duration_ms: int = 250,
        min_silence_duration_ms: int = 150,
        sensitivity: float = 0.5,
    ) -> None:
        """Configure VAD thresholds."""
        ...


# ── Noise Reducer ──────────────────────────────────────────────────


@runtime_checkable
class NoiseReducer(Protocol):
    """Noise reduction provider interface.

    Processes an audio chunk and returns a cleaned version.
    """

    async def process(self, chunk: AudioChunk) -> AudioChunk:
        """Process an audio chunk and return a noise-reduced version."""
        ...


# ── Echo Canceller ────────────────────────────────────────────────


@runtime_checkable
class EchoCanceller(Protocol):
    """Echo cancellation provider interface.

    Processes near-end (mic) audio and accepts far-end (speaker) reference.
    """

    async def process(self, chunk: AudioChunk) -> AudioChunk:
        """Process a near-end audio chunk and return an echo-cancelled version."""
        ...

    def feed_reference(self, chunk: AudioChunk) -> None:
        """Feed a far-end audio chunk as the AEC reference signal."""
        ...


# ── Transport ──────────────────────────────────────────────────────


@runtime_checkable
class Transport(Protocol):
    """Audio transport interface for sending/receiving audio.

    Handles connection lifecycle and bidirectional audio streaming.
    """

    async def connect(self) -> None:
        """Establish the transport connection."""
        ...

    async def disconnect(self) -> None:
        """Close the transport connection."""
        ...

    def receive_audio(self) -> AsyncIterator[AudioChunk]:
        """Return an async iterator that yields incoming audio chunks."""
        ...

    async def send_audio(self, chunk: AudioChunk) -> bool:
        """Send an audio chunk to the remote end.

        Returns ``True`` when the chunk was accepted for delivery and
        ``False`` when it was silently dropped (transport disconnected,
        no active peer, etc.).
        """
        ...

    # Optional *playback-time* capabilities are intentionally not declared as
    # methods on this ``runtime_checkable`` protocol: only a few transports can
    # provide them, so requiring stubs everywhere would make
    # ``isinstance(x, Transport)`` reject otherwise-valid minimal transports
    # (including custom out-of-tree ones). The Session discovers them
    # structurally via the helpers below, which treat a missing hook as a
    # strict no-op:
    #
    # - ``clear_audio() -> None`` — discard queued outbound audio during
    #   barge-in; transports without outbound buffering omit it entirely.
    # - ``pending_playout_ms() -> float`` — milliseconds of accepted audio the
    #   listener has yet to hear. The bot counts as speaking until it reaches 0;
    #   without the hook that point is estimated from the audio sent.
    # - ``drain_aec_reference_frames() -> list[AudioChunk]`` — typed far-end
    #   (speaker) reference frames captured at playback time and fed to the echo
    #   canceller before the matching near-end mic frame (LocalTransport +
    #   WebRTC). The runtime still accepts legacy raw-byte frames.
    # - ``send_playback_mark(...)`` — see :class:`PlaybackAcknowledgements`.
    # - ``send_audio_is_nonblocking: bool`` — opt in only when every
    #   ``send_audio`` path completes without suspending. AudioRouter combines
    #   this with deferred delivery reporting before preserving first-frame
    #   ownership in the caller task; missing/false stays conservative.


# ── Optional: version and event bus ────────────────────────────────


@runtime_checkable
class VersionedProvider(Protocol):
    """Optional capability: name the exact backend behind a provider.

    Each session journals what :func:`provider_version_info` returns for its
    providers, so a bundle shows which backend produced a failure. Every
    built-in provider implements this method with four non-empty keys, and
    writes ``"unknown"`` where a field does not apply:

    - ``provider``: stable short name of the provider (e.g. ``"openai"``).
    - ``model``: the model that produced the output.
    - ``api_version``: the provider's HTTP/WebSocket API version.
    - ``sdk_version``: the version of the client library in use, such as
      ``websockets`` or ``httpx``.

    Never return credentials, signed URLs, or request ids.
    """

    def version_info(self) -> dict[str, str]:
        """Return a mapping of version metadata for this provider."""
        ...


def provider_version_info(provider: object) -> dict[str, str]:
    """Return ``provider``'s version metadata, or its class name if it has none."""
    if isinstance(provider, VersionedProvider):
        return provider.version_info()
    return {"provider": type(provider).__name__}


@runtime_checkable
class EventBusBindable(Protocol):
    """Optional capability for a live provider instance to receive the session bus.

    Session calls this synchronous hook during construction before any provider
    work starts. Implementations should retain an explicitly configured bus and
    otherwise store the supplied session bus.
    """

    def set_event_bus(self, event_bus: EventBus) -> None:
        """Attach the session event bus used for provider-scoped events."""
        ...


# ── Optional: playback, warmup and cleanup ─────────────────────────

PROTECTED_PLAYBACK_CHUNK_ATTR = "_easycat_protected_playback"
"""Chunk attribute that tags outbound audio with an active protected-playback token.

The router stamps ``setattr(chunk, PROTECTED_PLAYBACK_CHUNK_ATTR, token)`` on
every frame of a protected sequence (in-band DTMF tones) so a transport
holding untagged audio behind a deferred ``clear`` still sends those frames
immediately.
"""


@runtime_checkable
class PlaybackAcknowledgements(Protocol):
    """Transport capability for explicit playback position marks."""

    async def send_playback_mark(self, name: str | None = None) -> str:
        """Enqueue a playback mark and return the mark name used."""
        ...


@runtime_checkable
class ProtectedPlayback(Protocol):
    """Transport capability for audio that a barge-in ``clear`` must not cut.

    In-band DTMF tones are a key sequence: wiping half of them on the wire
    turns ``"1234#"`` into ``"12"``. A transport that implements this protocol
    defers outbound ``clear`` requests while a protected sequence plays, then
    writes the deferred clear once the far end has played it (so the clear
    only wipes audio queued *after* the tones).

    The expected call order is::

        # True: earlier audio left the buffer (played or discarded by a clear);
        # False: not confirmed (timed out, no stream is active, the stream
        # stopped or was replaced during the fence, or the fence mark could
        # not be sent), so earlier audio may still be queued.
        await t.wait_playout_fence(timeout_s=...)
        token = t.begin_protected_playback(max_duration_s=...)  # no await between
        ...send frames tagged with ``PROTECTED_PLAYBACK_CHUNK_ATTR = token``...
        done = await t.end_protected_playback(token)
        # done resolves "played" on the far-end ack of the completion mark,
        # "timeout" when the guard deadline passes first, or "disconnected"
        # when the mark cannot be sent, the stream ends or is replaced, or
        # the guard is aborted.

    ``abort_protected_playback`` releases the guard early (a rejected frame, or
    a forced session stop).

    A transport may also implement the OPTIONAL synchronous hook
    ``protected_playback_stream_id() -> object | None``, which returns the
    identity of the active stream (``None`` when no stream is active). It is
    not part of the required hooks checked by :func:`protected_playback`. When
    present, a burst is cancelled before any fence or frame if the identity
    changes between submission and arming the guard, so a burst queued behind
    earlier audio is never pressed on a replacement stream.
    """

    async def wait_playout_fence(self, *, timeout_s: float) -> bool:
        """Send a playout fence and wait until the far end echoes it.

        Returns ``True`` once everything queued before the fence has left the
        far end's buffer, either played or discarded by a ``clear`` (Twilio
        echoes pending marks when it clears), so ``True`` means the audio is no
        longer queued, not that it was heard. Returns ``False`` on timeout,
        when no stream is active, or when the stream stopped or was replaced
        during the wait (callers continue). ``clear`` requests issued while
        waiting are NOT deferred.
        """
        ...

    def begin_protected_playback(self, *, max_duration_s: float) -> object:
        """Arm the clear guard synchronously and return an opaque token.

        Raises :class:`RuntimeError` when no stream is active, and when the
        stream the preceding :meth:`wait_playout_fence` targeted is no longer
        the active one (it ended or was replaced during the fence), so a guard
        is never armed, and tones never sent, on a replacement stream. The
        guard self-expires after *max_duration_s* seconds.
        """
        ...

    async def end_protected_playback(
        self,
        token: object,
    ) -> asyncio.Future[DTMFPlaybackOutcome]:
        """Mark the end of the sequence and return a future for its outcome.

        The future resolves ``"played"`` once the far end acknowledges the
        whole sequence. It can also resolve with a non-played outcome:
        ``"timeout"`` when the guard's *max_duration_s* deadline passes first,
        or ``"disconnected"`` when the end marker cannot be sent, the stream
        ends or is replaced, or the guard is aborted.
        """
        ...

    def abort_protected_playback(self, token: object | None) -> None:
        """Release one guard early, or every guard when *token* is ``None``."""
        ...


@runtime_checkable
class Warmupable(Protocol):
    """Provider capability for startup warmup work."""

    def warmup(self) -> Any:
        """Prime provider resources before first user traffic."""
        ...


@runtime_checkable
class RuntimeScopeBindable(Protocol):
    """Provider capability for attaching background work to a lifecycle tree."""

    def set_runtime_scope(self, parent: RuntimeScope, *, name: str) -> None:
        """Attach provider-owned runtime work beneath *parent*."""
        ...


def is_passthrough_provider(provider: Any) -> bool:
    """Return True when a provider explicitly marks itself as no-op/passthrough."""
    return bool(getattr(provider, "is_passthrough_provider", False))


def is_active_provider(provider: Any) -> bool:
    """Return True for a configured provider that is not marked passthrough."""
    return provider is not None and not is_passthrough_provider(provider)


def playback_acknowledgements(provider: Any) -> PlaybackAcknowledgements | None:
    """Return the playback-ack capability when supported."""
    if callable(getattr(provider, "send_playback_mark", None)):
        return cast(PlaybackAcknowledgements, provider)
    return None


def protected_playback(provider: Any) -> ProtectedPlayback | None:
    """Return the protected-playback capability when the transport supports it.

    Duck-typed like :func:`playback_acknowledgements`: every hook must be
    callable, so a transport that implements only part of the protocol is
    treated as not supporting it.
    """
    hooks = (
        "wait_playout_fence",
        "begin_protected_playback",
        "end_protected_playback",
        "abort_protected_playback",
    )
    if provider is not None and all(callable(getattr(provider, hook, None)) for hook in hooks):
        return cast(ProtectedPlayback, provider)
    return None


def transport_reports_audio_delivery(provider: Any) -> bool:
    """Return whether the transport publishes deferred delivery events."""
    return bool(getattr(provider, "reports_audio_delivery", False))


def pending_playout_ms(provider: Any) -> float | None:
    """Return how many milliseconds of accepted audio are still unheard.

    Transports that own their playout buffer (``LocalTransport``, WebRTC)
    expose ``pending_playout_ms()`` so the bot counts as speaking until that
    buffer is empty. Returns ``None`` for transports that lack the hook, or whose
    hook fails; callers then ignore playout or estimate it from the audio sent.
    """
    hook = getattr(provider, "pending_playout_ms", None)
    if not callable(hook):
        return None
    try:
        return float(hook())
    except Exception as exc:  # noqa: BLE001 a transport's bug must not silence the bot
        _warn_playout_hook_failed(type(provider).__qualname__, repr(exc))
        return None


@lru_cache(maxsize=64)
def _warn_playout_hook_failed(transport_name: str, error: str) -> None:
    """Log a broken hook once; it is polled many times per second."""
    logger.warning(
        "%s.pending_playout_ms() failed (%s); estimating playback instead", transport_name, error
    )


def drain_aec_reference_frames(provider: Any) -> list[AudioChunk | bytes] | None:
    """Drain the transport's playback-time far-end (speaker) reference frames.

    Transports that capture a far-end reference at playback time (e.g.
    ``LocalTransport`` and the WebRTC outbound source) can expose
    ``drain_aec_reference_frames()`` returning and draining typed
    :class:`AudioChunk` reference frames accumulated since the last call.
    ``AudioRouter`` drains them before the near-end mic frame so the echo
    canceller sees far-end audio before the matching near-end audio.

    Raw ``bytes`` remain accepted for backward compatibility with third-party
    transports that implemented the original optional hook; the router must
    infer their format from the near-end stream. Returns ``None`` for
    transports that lack the hook, keeping the check a strict no-op for them.
    """
    hook = getattr(provider, "drain_aec_reference_frames", None)
    if callable(hook):
        return list(hook())
    return None


async def clear_audio_if_supported(provider: Any) -> bool:
    """Clear outbound audio and return whether the transport supports that."""
    clear_audio = getattr(provider, "clear_audio", None)
    if not callable(clear_audio):
        return False
    await clear_audio()
    return True


def bind_identity_sink_if_supported(provider: Any, sink: Any) -> bool:
    """Bind an identity sink when the transport exposes that capability."""
    bind_identity_sink = getattr(provider, "bind_identity_sink", None)
    if callable(bind_identity_sink):
        bind_identity_sink(sink)
        return True
    return False


def warmupable(provider: Any) -> Warmupable | None:
    """Return the warmup capability when supported."""
    if callable(getattr(provider, "warmup", None)):
        return cast(Warmupable, provider)
    return None


async def warmup_if_supported(provider: Any) -> bool:
    """Run ``provider.warmup()`` when exposed, accepting sync or async hooks."""
    warmup_provider = warmupable(provider)
    if warmup_provider is None:
        return False

    result = warmup_provider.warmup()
    if inspect.isawaitable(result):
        await result
    return True


async def rollback_warmup_if_supported(provider: Any) -> None:
    """Release resources opened by warmup while keeping the provider reusable."""
    rollback = getattr(provider, "rollback_warmup", None)
    if not callable(rollback):
        return

    result = rollback()
    if inspect.isawaitable(result):
        await result


async def aclose_if_supported(provider: Any) -> None:
    """Close async resources when a provider exposes ``aclose``."""
    aclose = getattr(provider, "aclose", None)
    if callable(aclose):
        await aclose()


async def close_if_supported(provider: Any) -> None:
    """Close provider resources when ``aclose`` or ``close`` is exposed."""
    close = getattr(provider, "aclose", None)
    if not callable(close):
        close = getattr(provider, "close", None)
    if not callable(close):
        return

    result = close()
    if inspect.isawaitable(result):
        await result


def reports_call_answered(transport_or_config: Any) -> bool:
    """Return whether a transport emits ``CallAnswered`` when the call is answered.

    A phone does, so its bot greets then. A bot anywhere else greets when it starts.
    """
    return bool(getattr(transport_or_config, "reports_call_answered", False))


def default_echo_cancellation_enabled(provider_or_config: Any) -> bool:
    """Return a transport's default echo-cancellation preference."""
    return bool(getattr(provider_or_config, "default_echo_cancellation_enabled", False))
