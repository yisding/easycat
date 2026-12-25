"""Who is on the call: the numbers, direction and carrier metadata of one phone call."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Literal, get_args

CallDirection = Literal["inbound", "outbound", "unknown"]

_CALL_DIRECTIONS = frozenset(get_args(CallDirection))


@dataclass(frozen=True)
class CallIdentity:
    """Caller / callee metadata for a telephony session.

    Populated from the Twilio ``<Stream>`` ``customParameters`` for
    inbound calls and from :meth:`OutboundCallManager.place_call` for
    outbound calls.  Exposed to the agent and to tools via
    :attr:`Session.call_identity`; visibility to tools and the agent
    prompt is controlled by ``TelephonyConfig(caller_id_exposure=...)``.

    ``caller_number`` is the far-end (the human), ``called_number`` is
    the near-end (the bot's DID).  ``display_name`` is the optional
    caller-ID name if the carrier provided one.  ``city`` / ``state``
    / ``zip_code`` / ``country`` carry Twilio's geographic metadata
    (``FromCity`` / ``FromState`` / ``FromZip`` / ``FromCountry`` on
    the voice webhook) when the inbound TwiML forwards them.
    ``custom_fields`` carries extra metadata the transport or app
    attached (e.g. CRM account id, SIP headers).
    """

    caller_number: str = ""
    called_number: str = ""
    direction: CallDirection = "unknown"
    display_name: str | None = None
    call_sid: str | None = None
    city: str | None = None
    state: str | None = None
    zip_code: str | None = None
    country: str | None = None
    custom_fields: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.direction, str) or self.direction not in _CALL_DIRECTIONS:
            raise ValueError(
                f"Invalid direction={self.direction!r}. Must be one of {sorted(_CALL_DIRECTIONS)}."
            )

    def completed_by(self, other: CallIdentity) -> CallIdentity:
        """Add the call SID and the custom fields that only ``other`` knows."""
        return replace(
            self,
            call_sid=self.call_sid or other.call_sid,
            custom_fields={**other.custom_fields, **self.custom_fields},
        )
