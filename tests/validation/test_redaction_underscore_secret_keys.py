from __future__ import annotations

import pytest

from easycat.runtime.records import ErrorInfo
from easycat.runtime.safe_defaults import _redact_error
from easycat.validation.redaction import (
    REDACTED_SECRET,
    contains_unredacted_sensitive_text,
    redact_text,
)

# Synthetic keys in the shapes two built-in providers issue. Cartesia documents
# the ``sk_car_`` prefix; ElevenLabs keys are ``sk_`` plus a long hex string.
# Neither contains the hyphen that the bare-secret pattern requires after
# ``sk``, so unlike an OpenAI ``sk-...`` key they are only caught when a
# recognised key name or header sits directly in front of them.
_CARTESIA_KEY = "sk_car_AbCdEfGhIjKlMnOpQrStUvWxYz012345"
_ELEVENLABS_KEY = "sk_0123456789abcdef0123456789abcdef0123456789abcdef"
_OPENAI_KEY = "sk-proj-abcdefghijklmnop1234"

_UNDERSCORE_KEY_XFAIL = pytest.mark.xfail(
    strict=True,
    reason=(
        "redaction: the bare-secret pattern only knows hyphenated prefixes (sk-, key-, ...), "
        "so bare sk_ provider keys (Cartesia sk_car_..., ElevenLabs sk_...) are left in text"
    ),
)

_FREE_TEXT_TEMPLATES = [
    # A provider/SDK error message that echoes the rejected key.
    "TTS request rejected: invalid API key {key} (HTTP 401)",
    # A .env / TOML style line with spaces around ``=``. The key-name rule
    # deliberately skips the spaced form, so only the bare-key pattern can
    # catch the value.
    "PROVIDER_API_KEY = {key}",
    # A command line captured into a validation log.
    "running: synth --voice sonic {key} --out a.wav",
]


@_UNDERSCORE_KEY_XFAIL
@pytest.mark.parametrize("policy", ["secrets", "pii"])
@pytest.mark.parametrize("key", [_CARTESIA_KEY, _ELEVENLABS_KEY], ids=["cartesia", "elevenlabs"])
@pytest.mark.parametrize("template", _FREE_TEXT_TEMPLATES)
def test_redact_text_covers_bare_underscore_provider_keys(
    template: str, key: str, policy: str
) -> None:
    redacted = redact_text(template.format(key=key), policy=policy)  # type: ignore[arg-type]

    assert key not in redacted
    assert REDACTED_SECRET in redacted


@pytest.mark.parametrize("policy", ["secrets", "pii"])
@pytest.mark.parametrize("template", _FREE_TEXT_TEMPLATES)
def test_redact_text_covers_bare_hyphenated_key_in_same_text(template: str, policy: str) -> None:
    # Control: the identical sentences are scrubbed when the key is OpenAI-shaped.
    redacted = redact_text(template.format(key=_OPENAI_KEY), policy=policy)  # type: ignore[arg-type]

    assert _OPENAI_KEY not in redacted
    assert REDACTED_SECRET in redacted


@_UNDERSCORE_KEY_XFAIL
@pytest.mark.parametrize("key", [_CARTESIA_KEY, _ELEVENLABS_KEY], ids=["cartesia", "elevenlabs"])
def test_sensitive_text_detector_flags_bare_underscore_provider_keys(key: str) -> None:
    # ``bundles export`` uses this detector as its last check before writing a
    # context pack, so a key it cannot see is published.
    assert contains_unredacted_sensitive_text(f"invalid API key {key}")


def test_sensitive_text_detector_flags_bare_hyphenated_key() -> None:
    assert contains_unredacted_sensitive_text(f"invalid API key {_OPENAI_KEY}")


@_UNDERSCORE_KEY_XFAIL
@pytest.mark.parametrize("key", [_CARTESIA_KEY, _ELEVENLABS_KEY], ids=["cartesia", "elevenlabs"])
def test_journal_error_redaction_covers_bare_underscore_provider_keys(key: str) -> None:
    # The journal scrubs exception text with ``redact_text`` before it is
    # persisted; this is where an SDK error that echoes the key ends up.
    error = ErrorInfo(type="RuntimeError", message=f"invalid API key {key}")

    redacted = _redact_error(error, redaction="secrets")

    assert redacted is not None
    assert key not in redacted.message


@pytest.mark.parametrize(
    "text",
    [
        "task_scheduler_runtime_state was reset",
        "risk_assessment_score_v2=0.42",
        "see disk_usage_report_latest.json",
    ],
)
def test_redact_text_keeps_identifiers_that_merely_contain_sk_underscore(text: str) -> None:
    # Guard for the fix: ``sk_`` inside a longer identifier is not a key.
    assert redact_text(text, policy="secrets") == text
