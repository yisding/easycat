"""Who is on the call: the numbers, direction and carrier metadata of one phone call."""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Literal, get_args

CallDirection = Literal["inbound", "outbound", "unknown"]

_CALL_DIRECTIONS = frozenset(get_args(CallDirection))


@dataclass(frozen=True)
class CallIdentity:
    """Who is on the phone, as ``session.call_identity``.

    ``caller_number`` is always the other person, and ``called_number`` the bot's number. The
    name and the place are there if the provider passed them on. ``custom_fields`` holds what
    your app added to the call.

    ``TelephonyConfig(caller_id_exposure=...)`` says whether tools and the model may see it.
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
