"""Construction-time validation for low-level Session policy fields."""

from __future__ import annotations

import pytest

from easycat.errors import EasyCatError, EasyConfigError
from easycat.session._types import SessionParts
from easycat.telephony.call_identity import CallIdentity
from tests.session._session_core_helpers import _full_config


@pytest.mark.parametrize(
    ("field_name", "invalid_value"),
    [
        ("journal_detail", "verbose"),
        ("interruption_mode", "append"),
        ("runtime_mode", "realtime"),
        ("caller_id_exposure", "offf"),
        ("journal_redaction", "everything"),
    ],
)
def test_session_parts_reject_invalid_runtime_policy(
    field_name: str,
    invalid_value: str,
) -> None:
    with pytest.raises(ValueError, match=field_name):
        SessionParts(**{field_name: invalid_value})  # type: ignore[arg-type]


def test_call_identity_rejects_invalid_direction() -> None:
    with pytest.raises(ValueError, match="direction"):
        CallIdentity(direction="sideways")  # type: ignore[arg-type]


def test_session_parts_reject_missing_collaborators_before_session_wiring() -> None:
    with pytest.raises(EasyConfigError, match="requires: agent, stt, tts, transport, vad") as exc:
        SessionParts()

    assert isinstance(exc.value, EasyCatError)
    assert isinstance(exc.value, ValueError)
    assert exc.value.code == "EASYCAT_E105"
    assert "VoiceApp(agent).session(" in str(exc.value)


def test_session_parts_name_the_one_collaborator_that_is_missing() -> None:
    with pytest.raises(EasyConfigError, match=r"requires: agent\."):
        _full_config(agent=None)


def test_text_session_parts_allow_a_noop_agent_for_recording_only_uses() -> None:
    parts = SessionParts(runtime_mode="text_session")

    assert parts.runtime_mode == "text_session"
