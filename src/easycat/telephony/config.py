"""What a bot does on a phone call: the settings ``VoiceApp(telephony=...)`` takes."""

from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal

from easycat._internal.numeric import is_finite_number
from easycat.errors import EasyConfigError
from easycat.telephony.dtmf import DTMFAggregatorConfig
from easycat.telephony.voicemail import VoicemailDetectorConfig

if TYPE_CHECKING:
    from easycat.audio.dtmf_tones import DTMFToneConfig
    from easycat.telephony.compliance import DNCStore
    from easycat.telephony.ivr import AgentCallback, IVRDTMFSender
    from easycat.telephony.retry import RetryStrategyConfig
    from easycat.telephony.session_actions import (
        TelnyxSessionActionConfig,
        TwilioSessionActionConfig,
    )


_VALID_VOICEMAIL_MODES = {"detect", "detect_end_of_greeting"}
_VALID_IVR_DTMF_MODES = ("auto", "in_band", "rest")
_VALID_CALLER_ID_EXPOSURES = ("off", "system_message", "tools_only")


def _require_positive(name: str, value: object) -> None:
    """Require a finite built-in number greater than zero."""
    if not is_finite_number(value) or value <= 0:
        raise EasyConfigError(f"{name} must be positive and finite")


def _require_non_negative(name: str, value: object) -> None:
    """Require a finite built-in number greater than or equal to zero."""
    if not is_finite_number(value) or value < 0:
        raise EasyConfigError(f"{name} must be non-negative and finite")


def _require_positive_integer(name: str, value: object) -> None:
    """Require a positive integer suitable for a counter or timer."""
    if not is_finite_number(value) or not isinstance(value, int) or value <= 0:
        raise EasyConfigError(f"{name} must be positive and a finite integer")


def _require_non_negative_integer(name: str, value: object) -> None:
    """Require a non-negative integer suitable for a provider parameter."""
    if not is_finite_number(value) or not isinstance(value, int) or value < 0:
        raise EasyConfigError(f"{name} must be non-negative and a finite integer")


def _require_boolean(name: str, value: object) -> None:
    if not isinstance(value, bool):
        raise EasyConfigError(f"{name} must be a boolean")


@dataclass
class VoicemailDetectionConfig:
    """Provider-neutral voicemail / answering machine detection knobs.

    The shape mirrors Twilio's AMD parameters today because Twilio
    is the only supported outbound provider, but the names are
    provider-neutral so future Telnyx / Plivo / SIP backends can
    honor the same config without renaming.

    ``mode`` selects how aggressively the provider tries to classify:

    - ``"detect"``: classify answered-by (human/machine) as fast as possible
    - ``"detect_end_of_greeting"``: wait for the voicemail greeting to
      finish so the bot can leave a message (Twilio's
      ``DetectMessageEnd``). This is the default.

    ``detection_timeout_s`` is the ceiling for the classifier; after
    that the pipeline proceeds with whatever signal it has.
    ``speech_threshold_ms`` and ``speech_end_threshold_ms`` tune the
    provider's internal voice-onset / end detectors.
    ``silence_timeout_ms`` bounds how long the provider waits for any
    audio before giving up.
    """

    mode: Literal["detect", "detect_end_of_greeting"] = "detect_end_of_greeting"
    async_mode: bool = True
    detection_timeout_s: int = 30
    speech_threshold_ms: int = 2400
    speech_end_threshold_ms: int = 1200
    silence_timeout_ms: int = 5000

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Validate mutable answering-machine policy before provider dispatch."""
        if not isinstance(self.mode, str) or self.mode not in _VALID_VOICEMAIL_MODES:
            raise EasyConfigError(
                f"Invalid voicemail_detection.mode={self.mode!r}. "
                f"Must be one of {sorted(_VALID_VOICEMAIL_MODES)}."
            )
        _require_boolean("async_mode", self.async_mode)
        # ``detection_timeout_s`` flows into ``asyncio.sleep`` in the outbound
        # state machine with no runtime guard, so a non-positive value either
        # raises an uncaught ``ValueError`` (negative) or instantly
        # misclassifies the call (zero) — fail fast at construction instead.
        _require_positive_integer("detection_timeout_s", self.detection_timeout_s)
        _require_non_negative_integer("speech_threshold_ms", self.speech_threshold_ms)
        _require_non_negative_integer("speech_end_threshold_ms", self.speech_end_threshold_ms)
        _require_non_negative_integer("silence_timeout_ms", self.silence_timeout_ms)

    def to_twilio_params(self) -> dict[str, Any]:
        """Render as the kwargs :class:`OutboundCallManager` expects today."""
        # A caller may change a field after construction. Validate again here, so
        # that a typo cannot fall through to Twilio's more aggressive ``Enable`` mode.
        self.validate()
        twilio_mode = "DetectMessageEnd" if self.mode == "detect_end_of_greeting" else "Enable"
        return {
            "amd_mode": twilio_mode,
            "async_amd": self.async_mode,
            "amd_timeout": self.detection_timeout_s,
            "speech_threshold": self.speech_threshold_ms,
            "speech_end_threshold": self.speech_end_threshold_ms,
            "silence_timeout": self.silence_timeout_ms,
        }

    def to_telnyx_params(self) -> dict[str, Any]:
        """Render as Telnyx ``answering_machine_detection`` dial parameters."""
        # Revalidate at this external-policy boundary, mirroring
        # ``to_twilio_params``.
        self.validate()
        telnyx_mode = "greeting_end" if self.mode == "detect_end_of_greeting" else "detect"
        return {"answering_machine_detection": telnyx_mode}


def _accepts_ivr_sender_calls(delivery: object) -> bool:
    """Whether *delivery*'s methods accept the calls :class:`IVRNavigator` makes.

    A runtime-checkable protocol checks only that the attributes exist, so a
    ``send_dtmf_with_retry(self, digits)`` without ``should_continue`` would
    pass and then raise ``TypeError`` on the first key press. ``**kwargs``
    implementations are accepted; a signature that cannot be inspected is
    given the benefit of the doubt.
    """
    calls: tuple[tuple[str, tuple[object, ...], dict[str, object]], ...] = (
        ("send_dtmf_with_retry", ("1",), {"should_continue": None}),
        ("send_speech", ("text",), {}),
    )
    for name, args, kwargs in calls:
        method = getattr(delivery, name, None)
        if not callable(method):
            return False
        try:
            signature = inspect.signature(method)
        except (TypeError, ValueError):
            continue
        try:
            signature.bind(*args, **kwargs)
        except TypeError:
            return False
    return True


@dataclass(frozen=True)
class LeaveMessage:
    """Speak ``text`` after the greeting of an answering machine, then hang up."""

    text: str

    def __post_init__(self) -> None:
        if not isinstance(self.text, str) or not self.text.strip():
            raise EasyConfigError("LeaveMessage needs the text to speak.")


@dataclass
class OutboundCallConfig:
    """How a bot behaves on a call that was placed to somebody.

    With ``from_number`` and the credentials of a phone provider, the session places the
    call itself. Leave them out when another part of your app places it, and the session
    only joins the audio.
    """

    from_number: str = ""
    #: What to do when a machine answers: ``"hang_up"``, or
    #: ``LeaveMessage("Hi, this is ...")`` to speak after the greeting and then hang up.
    #: ``None`` lets the agent go on talking, for an app that acts on
    #: :class:`~easycat.events.CallStateChanged` to ``OutboundCallState.VOICEMAIL`` itself.
    on_voicemail: Literal["hang_up"] | LeaveMessage | None = field(default="hang_up", kw_only=True)
    # Voicemail / answering-machine detection.  Defaults are Twilio's
    # ``DetectMessageEnd`` posture — wait for the greeting to finish
    # so the bot can leave a message.  Pre-release code accepted the
    # flat Twilio fields directly; use
    # ``VoicemailDetectionConfig(...).to_twilio_params()`` when
    # migrating.
    voicemail_detection: VoicemailDetectionConfig = field(default_factory=VoicemailDetectionConfig)
    enable_screening_detection: bool = True
    screening_response: str = ""
    screening_use_agent: bool = False
    max_screening_turns: int = 3
    enable_realtime_transcription: bool = True
    classification_gate: bool = True
    classification_gate_timeout_s: float = 5.0
    classification_gate_hold_audio: str = ""
    max_call_duration_s: int = 300
    late_voicemail_window_s: float = 30.0
    # Disabled by default: voicemail-to-human pickup requires explicit opt-in
    # and reliable inbound STT track metadata in the call state machine.
    voicemail_pickup_window_s: float = 0.0
    callee_language: str = "en"
    twilio_account_sid: str = field(default="", repr=False)
    twilio_auth_token: str = field(default="", repr=False)
    provider: Literal["twilio", "telnyx"] = "twilio"
    telnyx_api_key: str = field(default="", repr=False)
    telnyx_connection_id: str = ""
    telnyx_webhook_url: str = ""
    #: The public ``wss://`` address where the session's transport listens, or a function
    #: that returns it with a fresh token for each call
    #: (:meth:`~easycat.telephony.stream_tokens.StreamTokenStore.sign_url`).
    telnyx_stream_url: str | Callable[[], str] = field(default="", kw_only=True, repr=False)
    twiml_url: str = ""
    status_callback_url: str = ""
    ivr_agent_callback: AgentCallback | None = None
    # How the IVR navigator presses keys. ``"auto"`` (default) plays in-band
    # tones on the live media stream when a stock Twilio ``DTMFDelivery`` is
    # supplied (one ``InBandDTMFDelivery`` per session), keeps a custom sender
    # as-is, and leaves ``None`` as emit-only. ``"in_band"`` always uses
    # in-band tones (Twilio only). ``"rest"`` keeps the supplied
    # ``DTMFDelivery``, whose REST ``<Play digits>`` update ends the stream.
    # The two new fields are keyword-only so positional arguments written for
    # the fields below (``enable_number_health`` onward) keep their meaning.
    ivr_dtmf_delivery: IVRDTMFSender | None = None
    ivr_dtmf_mode: Literal["auto", "in_band", "rest"] = field(default="auto", kw_only=True)
    ivr_dtmf_tones: DTMFToneConfig | None = field(default=None, kw_only=True)

    # Observability / reliability extras.  All default to on — they're
    # pure event-bus listeners with no external dependencies and give
    # the caller per-number answer rates, disposition breakdowns, and
    # a ready-to-use retry policy for failed Twilio attempts.
    enable_number_health: bool = True
    enable_disposition_tracker: bool = True
    enable_retry_strategy: bool = True
    retry_strategy: RetryStrategyConfig | None = None

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Revalidate mutable outbound policy before runtime wiring."""
        if not isinstance(self.voicemail_detection, VoicemailDetectionConfig):
            raise EasyConfigError(
                "voicemail_detection must be a VoicemailDetectionConfig instance."
            )
        self.voicemail_detection.validate()
        self._validate_on_voicemail()
        if self.provider not in ("twilio", "telnyx"):
            raise EasyConfigError(
                f"Invalid outbound provider={self.provider!r}. Must be 'twilio' or 'telnyx'."
            )
        if self.provider == "telnyx":
            self._validate_telnyx()
        if self.retry_strategy is not None:
            from easycat.telephony.retry import RetryStrategyConfig

            if not isinstance(self.retry_strategy, RetryStrategyConfig):
                raise EasyConfigError(
                    "retry_strategy must be a RetryStrategyConfig instance or None."
                )
            try:
                self.retry_strategy.validate()
            except ValueError as exc:
                raise EasyConfigError(f"Invalid retry_strategy: {exc}") from exc
        for name in (
            "enable_screening_detection",
            "screening_use_agent",
            "enable_realtime_transcription",
            "classification_gate",
            "enable_number_health",
            "enable_disposition_tracker",
            "enable_retry_strategy",
        ):
            _require_boolean(name, getattr(self, name))
        places_calls = bool(self.twilio_account_sid or self.telnyx_api_key)
        if places_calls and not self.from_number.strip():
            raise EasyConfigError("outbound.from_number must be a non-empty E.164 number.")
        _require_positive("classification_gate_timeout_s", self.classification_gate_timeout_s)
        _require_positive("max_call_duration_s", self.max_call_duration_s)
        _require_positive_integer("max_screening_turns", self.max_screening_turns)
        # The late/pickup windows are ``> 0``-guarded in the state machine
        # (a non-positive value simply disables the window), but reject
        # negatives for clarity since they are never meaningful.
        _require_non_negative("late_voicemail_window_s", self.late_voicemail_window_s)
        _require_non_negative("voicemail_pickup_window_s", self.voicemail_pickup_window_s)
        self._validate_ivr_dtmf()

    def _validate_telnyx(self) -> None:
        for name in ("telnyx_connection_id", "telnyx_api_key", "telnyx_stream_url"):
            if not getattr(self, name):
                raise EasyConfigError(f"outbound.{name} is required when provider='telnyx'.")

    def _validate_on_voicemail(self) -> None:
        choice = self.on_voicemail
        if choice not in ("hang_up", None) and not isinstance(choice, LeaveMessage):
            raise EasyConfigError(
                f"Invalid on_voicemail={choice!r}. "
                "Must be 'hang_up', LeaveMessage(\"...\") or None."
            )

    def _validate_ivr_dtmf(self) -> None:
        mode = self.ivr_dtmf_mode
        if mode not in _VALID_IVR_DTMF_MODES:
            raise EasyConfigError(
                f"Invalid ivr_dtmf_mode={mode!r}. Must be one of "
                f"{', '.join(repr(m) for m in _VALID_IVR_DTMF_MODES)}."
            )
        if self.ivr_dtmf_tones is not None:
            from easycat.audio.dtmf_tones import DTMFToneConfig

            if not isinstance(self.ivr_dtmf_tones, DTMFToneConfig):
                raise EasyConfigError("ivr_dtmf_tones must be a DTMFToneConfig instance or None.")
        kind = self._validate_ivr_dtmf_delivery()
        if kind == "in_band" and self.ivr_dtmf_tones is not None:
            raise EasyConfigError(
                "ivr_dtmf_tones cannot be combined with an InBandDTMFDelivery in "
                "ivr_dtmf_delivery; set tone_config on the InBandDTMFDelivery instead."
            )
        self._validate_ivr_dtmf_combination(
            mode,
            is_rest_delivery=kind == "rest",
            is_in_band_delivery=kind == "in_band",
        )

    def _validate_ivr_dtmf_delivery(self) -> Literal["none", "rest", "in_band", "custom"]:
        """Check the configured IVR sender and classify it."""
        delivery = self.ivr_dtmf_delivery
        if delivery is None:
            return "none"
        # Imported only when a sender is configured, so a plain outbound
        # config never loads the IVR runtime module.
        from easycat.telephony.ivr import DTMFDelivery, InBandDTMFDelivery, IVRDTMFSender

        if not isinstance(delivery, IVRDTMFSender) or not _accepts_ivr_sender_calls(delivery):
            raise EasyConfigError(
                "ivr_dtmf_delivery must provide async send_dtmf_with_retry(digits, *, "
                "should_continue=None) and send_speech(text) (an IVRDTMFSender such "
                "as DTMFDelivery)."
            )
        if isinstance(delivery, DTMFDelivery):
            return "rest"
        if isinstance(delivery, InBandDTMFDelivery):
            return "in_band"
        return "custom"

    def _validate_ivr_dtmf_combination(
        self,
        mode: str,
        *,
        is_rest_delivery: bool,
        is_in_band_delivery: bool,
    ) -> None:
        if mode == "auto":
            return
        if self.provider != "twilio":
            raise EasyConfigError(
                f"ivr_dtmf_mode={mode!r} is supported only for provider='twilio'."
            )
        if mode == "rest" and not is_rest_delivery:
            raise EasyConfigError(
                "ivr_dtmf_mode='rest' requires ivr_dtmf_delivery to be a DTMFDelivery."
            )
        if (
            mode == "in_band"
            and self.ivr_dtmf_delivery is not None
            and not (is_rest_delivery or is_in_band_delivery)
        ):
            raise EasyConfigError(
                "ivr_dtmf_mode='in_band' cannot be combined with a custom "
                "ivr_dtmf_delivery; use ivr_dtmf_mode='auto' to keep the custom sender."
            )


@dataclass
class TelephonyConfig:
    """What a bot does on a phone call, beyond talking.

    Everything is off until it is switched on, and nothing here applies to a bot on
    a microphone or in a browser.

    ``outbound`` is for calls that the bot places. It works out who or what answers,
    and acts on it. The session may place the call itself, or join one that another part
    of your app placed. Calls that come in ignore it.

    ``dnc_list`` holds the numbers the bot must not call. An outbound call to one is
    refused, and the agent's do-not-call action writes to it.

    ``caller_id_exposure`` says who may see the caller's number: the tools
    (``"tools_only"``), the model's prompt as well (``"system_message"``), or neither
    (``"off"``).
    """

    enable_dtmf_aggregator: bool = False
    enable_voicemail_detector: bool = False
    dtmf_aggregator: DTMFAggregatorConfig = field(default_factory=DTMFAggregatorConfig)
    voicemail_detector: VoicemailDetectorConfig = field(default_factory=VoicemailDetectorConfig)
    outbound: OutboundCallConfig | None = None
    twilio_actions: TwilioSessionActionConfig | None = None
    telnyx_actions: TelnyxSessionActionConfig | None = None
    dnc_list: DNCStore | None = None
    caller_id_exposure: Literal["off", "system_message", "tools_only"] = "tools_only"

    def __post_init__(self) -> None:
        self.validate()

    def validate(self) -> None:
        """Revalidate mutable telephony switches and nested outbound policy."""
        if self.caller_id_exposure not in _VALID_CALLER_ID_EXPOSURES:
            raise EasyConfigError(
                f"Invalid caller_id_exposure={self.caller_id_exposure!r}. "
                f"Must be one of {', '.join(repr(e) for e in _VALID_CALLER_ID_EXPOSURES)}."
            )
        for name in ("enable_dtmf_aggregator", "enable_voicemail_detector"):
            _require_boolean(name, getattr(self, name))
        if self.telnyx_actions is not None:
            from easycat.telephony.session_actions import TelnyxSessionActionConfig

            if not isinstance(self.telnyx_actions, TelnyxSessionActionConfig):
                raise EasyConfigError(
                    "telephony.telnyx_actions must be a TelnyxSessionActionConfig instance."
                )
        if self.twilio_actions is not None:
            from easycat.telephony.session_actions import TwilioSessionActionConfig

            if not isinstance(self.twilio_actions, TwilioSessionActionConfig):
                raise EasyConfigError(
                    "telephony.twilio_actions must be a TwilioSessionActionConfig instance."
                )
        if self.outbound is None:
            return
        if not isinstance(self.outbound, OutboundCallConfig):
            raise EasyConfigError("telephony.outbound must be an OutboundCallConfig instance.")
        self.outbound.validate()
