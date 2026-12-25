"""One conversation, from the microphone to the speaker.

A :class:`Session` holds one caller, one agent and the providers between them. This
is the way of one turn, and the module to open for each step:

1. ``_audio_input`` reads the caller's audio from the transport. It removes the echo
   and the noise, lets the VAD listen for speech, and sends the audio to the STT.
2. ``turn_manager`` decides when the caller starts and stops speaking. ``_turn_start``
   opens the turn and the STT stream.
3. ``_stt_committer`` asks the STT for the transcript whenever the caller pauses.
   ``_turn_runner`` waits for the last of it, and lets no two turns use the agent at
   once. ``_preemptive`` can ask the agent before that, and the answer is used if the
   caller says no more.
4. ``_spoken_reply`` gives the transcript to the agent and speaks its reply.
   ``_streaming`` reads the reply, ``_sentence_buffer`` cuts it into sentences while it
   arrives, and ``_tts_scheduler`` turns each one into audio.
5. ``_audio_output`` sends that audio to the transport, no faster than it can play.
6. When the caller speaks over the bot, ``_cancellation`` silences it and cancels the
   turn. ``interruption`` estimates how much of the reply the caller heard.

``_components`` shows which step runs on which event.

The caller can start a new turn while any of these steps waits. So a step holds two
leases, ``identity`` for its turn and ``activity`` for the state of the turn manager. It
checks them after an ``await``, and stops quietly if one is out of date.
``easycat._internal.epoch`` explains leases.

``_application_turns`` runs the turns that the application starts itself:
``send_text()`` and ``prompt_agent()``.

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
