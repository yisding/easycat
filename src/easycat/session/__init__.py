"""One conversation, from the microphone to the speaker.

A :class:`Session` holds one caller, one agent and the providers between them. This
is the way of one turn, and the module to open for each step:

1. ``_audio_router`` reads the caller's audio from the transport. It removes the echo
   and the noise, and the VAD listens for speech.
2. ``turn_manager`` decides when the caller starts and stops speaking.
   ``_stt_committer`` sends the speech to the STT and collects the transcript.
3. ``_turn_runner`` runs the turn: it gives the transcript to the agent.
4. ``_streaming`` cuts the agent's reply into sentences while it arrives.
   ``_tts_scheduler`` turns each one into audio.
5. ``_audio_router`` sends that audio to the transport, no faster than it can play.
6. When the caller speaks over the bot, ``_cancellation`` silences it and cancels the
   turn. ``interruption`` estimates how much of the reply the caller heard.

``_stages`` holds the provider calls, and each one writes to the journal. ``actions``
is what an agent can ask of the call, such as to end or transfer it, and
``_action_runner`` does it.

Before the first turn, ``_resolve`` makes every choice the settings leave open and
``_build`` constructs the parts. ``_components`` and ``_wiring`` connect them, and
``_lifecycle`` starts and stops the whole. ``_session`` is the object an application
holds: each of its methods hands the work to one of these files.
"""

from __future__ import annotations

from easycat.session._session import Session
from easycat.session._types import (
    Agent,
    CallerIdExposure,
    TurnState,
)
from easycat.session.actions import (
    CustomAction,
    EndCallAction,
    SendDTMFAction,
    SendSMSAction,
    SessionAction,
    SessionActionExecutor,
    SessionActionResult,
    SessionActions,
    SessionActionType,
    TransferCallAction,
    TransferPlan,
)
from easycat.telephony.call_identity import CallDirection, CallIdentity
from easycat.text.sentences import split_at_sentence_boundaries

__all__ = [
    "Agent",
    "CallDirection",
    "CallIdentity",
    "CallerIdExposure",
    "CustomAction",
    "EndCallAction",
    "SendDTMFAction",
    "SendSMSAction",
    "Session",
    "SessionAction",
    "SessionActionExecutor",
    "SessionActionResult",
    "SessionActionType",
    "SessionActions",
    "TransferCallAction",
    "TransferPlan",
    "TurnState",
    "split_at_sentence_boundaries",
]
