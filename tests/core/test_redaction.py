"""What redaction hides, and what it must leave alone.

``test_redaction_property.py`` gives the same functions text made at random.
"""

from __future__ import annotations

import base64
import json
from typing import Any

import pytest

from easycat import redaction
from easycat._internal.provider_catalog import ProviderCatalog
from easycat.journal.records import ErrorInfo
from easycat.journal.sanitize import _redact_error
from easycat.redaction import (
    REDACTED_PHONE,
    REDACTED_SECRET,
    RedactionPolicy,
    contains_unredacted_sensitive_text,
    redact_command,
    redact_text,
    redact_value,
)

both_policies = pytest.mark.parametrize("policy", ["secrets", "pii"])

_SECRET = "abcdefghijklmnopqrstuvwxyz0123456789AB"
_HIDDEN = REDACTED_SECRET


def _assert_hidden(text: str, expected: str, policy: RedactionPolicy) -> None:
    redacted = redact_text(text, policy=policy)

    assert redacted == expected
    assert redact_text(redacted, policy=policy) == redacted
    assert not contains_unredacted_sensitive_text(redacted)


def test_an_unknown_policy_is_an_error() -> None:
    with pytest.raises(ValueError, match="Unknown redaction policy"):
        redact_text("value", policy="everything")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "text",
    ["ordinary transcript without sensitive material", "partial transcript word 123"],
)
def test_text_without_anything_to_hide_is_not_copied(text: str) -> None:
    assert redact_text(text) is text


# ── Keys on their own ────────────────────────────────────────────

# Made up, in the shapes that the providers give out.
_KEYS = {
    "openai": "sk-proj-abcdefghijklmnop1234",
    "cartesia": "sk_car_AbCdEfGhIjKlMnOpQrStUvWxYz012345",
    "elevenlabs": "sk_0123456789abcdef0123456789abcdef0123456789abcdef",
    "jwt": "eyJabcdefghijk.abcdefghijk.abcdefghijk",
}


@both_policies
@pytest.mark.parametrize("key", _KEYS.values(), ids=_KEYS)
@pytest.mark.parametrize(
    "template",
    [
        "TTS request rejected: invalid API key {} (HTTP 401)",
        # With spaces around "=", only the shape of the key can give it away.
        "PROVIDER_API_KEY = {}",
        "running: synth --voice sonic {} --out a.wav",
    ],
)
def test_a_key_on_its_own_is_hidden(template: str, key: str, policy: RedactionPolicy) -> None:
    text = template.format(key)

    assert contains_unredacted_sensitive_text(text)
    _assert_hidden(text, template.format(_HIDDEN), policy)


@pytest.mark.parametrize(
    "text",
    [
        "task_scheduler_runtime_state was reset",
        "risk_assessment_score_v2=0.42",
        "see disk_usage_report_latest.json",
        "called sk_learnmodelconfigurationdefaults()",
    ],
)
def test_a_longer_name_with_sk_in_it_is_no_key(text: str) -> None:
    assert redact_text(text, policy="secrets") == text


# ── A name with a value ──────────────────────────────────────────


@both_policies
@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("api_key: {}", "api_key: {}"),
        ("token={}", "token={}"),
        ('"api_key": "{}"', '"api_key": "{}"'),
        ("'api_key': '{}'", "'api_key': '{}'"),
        ("'token': '{}'", "'token': '{}'"),
        ('"password"="{}"', '"password"="{}"'),
        ('"client_secret" : "{}"', '"client_secret" : "{}"'),
        (
            '{{"model": "gpt", "access_token": "{}", "n": 1}}',
            '{{"model": "gpt", "access_token": "{}", "n": 1}}',
        ),
        # JSON inside a string of JSON.
        ('\\"api_key\\": \\"{}\\"', '\\"api_key\\": \\"{}\\"'),
        # A value in quotes goes with its spaces and commas.
        ('"password": "hunter 2, {}"', '"password": "{}"'),
        ('"Authorization": "Bearer {}"', '"Authorization": "{}"'),
    ],
)
def test_the_value_of_a_secret_name_is_hidden(
    template: str, expected: str, policy: RedactionPolicy
) -> None:
    text = template.format(_SECRET)

    assert contains_unredacted_sensitive_text(text)
    _assert_hidden(text, expected.format(_HIDDEN), policy)


@pytest.mark.parametrize(
    "name",
    [
        "AWS_SECRET_ACCESS_KEY",
        "secret_key",
        "SECRET_KEY",
        "private_key",
        "API_KEYS",
        "passwords",
        "client_credentials",
    ],
)
def test_a_longer_secret_name_counts_in_text_in_a_command_and_as_a_field(name: str) -> None:
    pair = f"{name}={_SECRET}"

    assert redact_text(f"export {pair}", policy="secrets") == f"export {name}={_HIDDEN}"
    assert redact_command(f"{pair} python app.py", policy="secrets") == (
        f"{name}={_HIDDEN} python app.py"
    )
    assert redact_text(json.dumps({name: "a b"}), policy="secrets") == json.dumps({name: _HIDDEN})
    assert redact_value({name: _SECRET}, policy="secrets") == {name: _HIDDEN}


@both_policies
@pytest.mark.parametrize(
    "text",
    [
        "monkey=banana",
        "monkey_name=banana",
        "token_count=5",
        "record_key=cp_42",
        "max_tokens=100",
        "sort_keys=true",
        '{"tokenizer": "cl100k", "secretary": "bob", "token_count": 5, "api_key": ""}',
        # The name of a secret, not the secret.
        "token = 'bearer-env:NAME'",
        "set token = 'bearer-env:TWILIO_STREAM_TOKEN_SECRET'",
    ],
)
def test_a_name_that_only_looks_secret_keeps_its_value(text: str, policy: RedactionPolicy) -> None:
    assert redact_text(text, policy=policy) == text
    assert not contains_unredacted_sensitive_text(text)


# ── Authorization ────────────────────────────────────────────────

# Made here, so that nothing in the file looks like a real one.
_BASIC = base64.b64encode(b"user:hunter2-password").decode()


@both_policies
@pytest.mark.parametrize(
    ("template", "expected"),
    [
        *(
            (f"Authorization: {scheme} {{}}", f"Authorization: {scheme} {{}}")
            for scheme in (
                "Basic",
                "Token",
                "Digest",
                "NTLM",
                "Negotiate",
                "DPoP",
                "ApiKey",
                "basic",
                "TOKEN",
            )
        ),
        ("Proxy-Authorization: Basic {}", "Proxy-Authorization: Basic {}"),
        ("authorization=basic {}", "authorization=basic {}"),
        ("Authorization:  Basic\t{}; next", "Authorization:  Basic\t{}; next"),
        ("Authorization: Token {}, retry", "Authorization: Token {}, retry"),
        # In quotes and after "Bearer", the scheme goes too.
        ("Authorization: Bearer {}", "Authorization: {}"),
        ('{{"authorization": "Basic {}"}}', '{{"authorization": "{}"}}'),
        ('\\"Authorization\\": \\"Token {}\\"', '\\"Authorization\\": \\"{}\\"'),
        # The next line stays.
        ("Authorization: Hawk id={}  \nnext", "Authorization: Hawk {}  \nnext"),
        # A first word that is no known scheme can be the secret itself.
        ("Authorization: {} (from env)", "Authorization: {} (from env)"),
        ("Authorization: Tokenized-{} rest", "Authorization: {} rest"),
    ],
)
def test_the_token_after_authorization_is_hidden(
    template: str, expected: str, policy: RedactionPolicy
) -> None:
    text = template.format(_BASIC)

    assert contains_unredacted_sensitive_text(text)
    _assert_hidden(text, expected.format(_HIDDEN), policy)


@both_policies
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Authorization: Basic", f"Authorization: {_HIDDEN}"),
        ("Authorization: Basic\nnext line", f"Authorization: {_HIDDEN}\nnext line"),
        ("Authorization: Digest", f"Authorization: {_HIDDEN}"),
        ("Authorization: Digest  \nnext", f"Authorization: {_HIDDEN}  \nnext"),
    ],
)
def test_a_scheme_without_a_token_is_hidden_itself(
    text: str, expected: str, policy: RedactionPolicy
) -> None:
    _assert_hidden(text, expected, policy)


# These schemes send a list, and the secret is not always in its first pair.
_LISTS = [
    ("Digest", 'username="u", realm="r", nonce="{0}", uri="/x", response="{0}"'),
    ("OAuth", 'oauth_consumer_key="k", oauth_nonce="{0}", oauth_signature="{0}"'),
    ("Signature", 'keyId="k",algorithm="hmac-sha256",headers="date",signature="{0}"'),
    (
        "AWS4-HMAC-SHA256",
        "Credential=k/20260101/us-east-1/s3/aws4_request, SignedHeaders=host, Signature={0}",
    ),
    ("Hawk", 'id="k", ts="1", nonce="n", mac="{0}"'),
    ("digest", 'username="u", response="{0}"'),
    ("SIGNATURE", 'keyId="k", signature="{0}"'),
]


@both_policies
@pytest.mark.parametrize(("scheme", "pairs"), _LISTS)
def test_an_authorization_list_is_hidden_to_the_end_of_the_line(
    scheme: str, pairs: str, policy: RedactionPolicy
) -> None:
    value = f"{scheme} {pairs.format('fake-param-credential')}"

    for header in ("Authorization: ", "Proxy-Authorization: ", "authorization="):
        text = f"{header}{value}\nnext line"
        assert contains_unredacted_sensitive_text(text)
        _assert_hidden(text, f"{header}{scheme} {_HIDDEN}\nnext line", policy)

    text = json.dumps({"authorization": value})
    assert contains_unredacted_sensitive_text(text)
    _assert_hidden(text, json.dumps({"authorization": _HIDDEN}), policy)


def test_one_hidden_pair_does_not_make_the_list_safe() -> None:
    text = f'Authorization: Digest {_HIDDEN}, response="fake-param-credential"'

    assert contains_unredacted_sensitive_text(text)
    assert not contains_unredacted_sensitive_text(redact_text(text))


@pytest.mark.parametrize("name", ["bearer", "clientBearer"])
def test_the_token_after_bearer_is_hidden_without_a_header(name: str) -> None:
    assert redact_text(f"{name} abc123") == f"{name} {_HIDDEN}"


# ── URLs ─────────────────────────────────────────────────────────

_PASSWORD = "hunter2Tr0ub4dor"  # No other rule knows this shape.


@pytest.mark.parametrize(
    "template",
    [
        "{}",
        "replica sync failed: cannot connect to {}: connection refused",
        "running: backup-tool sync journal.sqlite {}",
    ],
)
@pytest.mark.parametrize(
    "url",
    [
        "http://app:{}@db.internal/easycat",
        "https://app:{}@db.internal/easycat",
        "ws://app:{}@db.internal/easycat",
        "wss://app:{}@db.internal/easycat",
        "https://:{}@example.com/x",
        "sftp://backup:{}@backup.example.com:22/journals",
        "s3://AKIAIOSFODNN7EXAMPLE:{}@bucket/journals",
        "abs://account:{}@container/journals",
        "postgres://app:{}@db.internal:5432/easycat",
        "postgresql://app:{}@db.internal/easycat",
        "mongodb+srv://app:{}@cluster0.example.net/db",
        "amqp://guest:{}@mq.internal/",
        # Redis has no user name.
        "redis://:{}@cache.internal:6379/0",
    ],
)
def test_the_password_in_a_url_is_hidden(url: str, template: str) -> None:
    text = template.format(url.format(_PASSWORD))

    _assert_hidden(text, template.format(url.format(_HIDDEN)), "secrets")
    assert _PASSWORD not in redact_text(text, policy="pii")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        (
            "https://acme.example/orders?order=1234567890&X-Amz-Signature=signed-value",
            f"https://acme.example/orders?order=1234567890&X-Amz-Signature={_HIDDEN}",
        ),
        (
            "https://maps.example/route?key=maps-secret-value&sig=signed-value",
            f"https://maps.example/route?key={_HIDDEN}&sig={_HIDDEN}",
        ),
    ],
)
def test_a_secret_in_the_query_of_a_url_is_hidden(url: str, expected: str) -> None:
    _assert_hidden(url, expected, "secrets")


@pytest.mark.parametrize(
    "text",
    [
        # A port, not a password.
        "replica sftp://backup.example.com:22/journals is healthy",
        # A user without a password is no secret.
        "cloning ssh://git@github.com/org/repo.git",
        "connected to postgres://app@db.internal:5432/easycat",
        "ratio 3:1 @ 16kHz",
        # An "@" after the host.
        "s3://bucket/journals/2026-11-05T12:30:00@v2.sqlite",
        "redis://cache.internal:6379?contact=ops@example.com",
        "https://example.com:8443#owner:ops@example.com",
    ],
)
def test_a_url_without_a_password_is_kept(text: str) -> None:
    assert redact_text(text, policy="secrets") == text


# ── What only the "pii" policy hides ─────────────────────────────


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("https://api.openai.com/v1", "[REDACTED_URL]"),
        ("failed: request_abcdef", "failed: [REDACTED_REQUEST_ID]"),
        ("+1 (415) 555-0123", REDACTED_PHONE),
        ("12:30 call 415-555-2671", f"12:30 call {REDACTED_PHONE}"),
        ("dial 415.555.2671 now", f"dial {REDACTED_PHONE} now"),
        ("contact1.415.555.2671", f"contact1.{REDACTED_PHONE}"),
        (
            "at 2026-11-05 12:30:00Z call +1 (415) 555-2671",
            f"at 2026-11-05 12:30:00Z call {REDACTED_PHONE}",
        ),
        ("call 415-555-2671 x22", f"call {REDACTED_PHONE} x22"),
        ("call 415-555-2671x22", f"call {REDACTED_PHONE}"),
        ("call (415) 555-2671ext5", f"call ({REDACTED_PHONE}"),
        ("loaded from /home/bob/x.py", "loaded from ~/x.py"),
        ("see (/home/bob/x.py)", "see (~/x.py)"),
        ("file `/Users/alice/x.py`", "file `~/x.py`"),
        ("paths [/home/bob/x.py]", "paths [~/x.py]"),
        ("a,/home/bob/x.py", "a,~/x.py"),
        ("<path>/home/bob/x.py</path>", "<path>~/x.py</path>"),
    ],
)
def test_personal_data_is_hidden_by_pii_and_kept_by_secrets(text: str, expected: str) -> None:
    _assert_hidden(text, expected, "pii")
    assert redact_text(text, policy="secrets") == text


@pytest.mark.parametrize(
    "text",
    [
        "2026-11-05T12:30:00",
        "2026-11-05T12:30:00.123456789Z",
        "started at 2026-11-05 12:30:00Z",
        "started at 2026-11-05 12:30:00.123456",
        "started at 2026-11-05 12:30:00.123456789",
        "2026-11-05 12:30:00 ERROR provider timed out",
    ],
)
def test_a_date_and_time_is_no_phone_number(text: str) -> None:
    assert redact_text(text, policy="pii") == text


# ── Values with a field name ─────────────────────────────────────


def test_a_secret_field_is_hidden_whatever_its_value_looks_like() -> None:
    auth = {"credential_env_var": "OPENAI_API_KEY", "credential_env_var_present": True}

    assert redact_value(
        {
            "api_key": "short",
            "headers": {"Authorization": "Bearer short-token", "xi-api-key": "xi-short"},
            "auth": auth,
        }
    ) == {
        "api_key": _HIDDEN,
        "headers": {"Authorization": _HIDDEN, "xi-api-key": _HIDDEN},
        "auth": auth,
    }


@pytest.mark.parametrize("name", ["api_keys", "credentials", "secrets", "passwords"])
def test_the_plural_of_a_secret_field_is_hidden(name: str) -> None:
    assert redact_value({name: "short"}, policy="secrets") == {name: _HIDDEN}


@pytest.mark.parametrize("name", ["tokens", "max_tokens", "input_tokens", "keys"])
def test_a_field_that_counts_tokens_or_lists_names_is_kept(name: str) -> None:
    assert redact_value({name: 7}, policy="secrets") == {name: 7}


@pytest.mark.parametrize(
    ("name", "placeholder"),
    [
        ("transcript", "[REDACTED_TRANSCRIPT]"),
        ("prompt", "[REDACTED_PROMPT]"),
        ("generated_provider_text", "[REDACTED_PROVIDER_TEXT]"),
    ],
)
def test_pii_hides_what_was_said_and_secrets_keeps_it(name: str, placeholder: str) -> None:
    assert redact_value("order 1234567890", name) == placeholder
    assert redact_value("order 1234567890", name, policy="secrets") == "order 1234567890"


@both_policies
def test_a_secret_in_the_text_of_any_other_field_is_hidden(policy: RedactionPolicy) -> None:
    value = {"error_message": f'upstream rejected request: {{"api_key": "{_SECRET}"}}'}

    assert redact_value(value, policy=policy) == {
        "error_message": f'upstream rejected request: {{"api_key": "{_HIDDEN}"}}'
    }


@pytest.mark.parametrize("container", [list, tuple])
def test_lists_and_tuples_are_searched(container: type) -> None:
    value = {"items": container([f"key {_KEYS['openai']}", {"api_key": "short"}, 7])}

    assert redact_value(value, policy="secrets") == {
        "items": [f"key {_HIDDEN}", {"api_key": _HIDDEN}, 7]
    }


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("easycat doctor --api-key=short", f"easycat doctor --api-key={_HIDDEN}"),
        (["easycat", "--api-key", "short", "-v"], ["easycat", "--api-key", _HIDDEN, "-v"]),
    ],
)
def test_a_command_is_searched_for_flags_with_a_secret(command: Any, expected: Any) -> None:
    assert redact_command(command) == expected
    assert redact_value({"command": command}) == {"command": expected}


@pytest.mark.parametrize("message", [*_KEYS.values(), f"postgres://app:{_PASSWORD}@db.internal/x"])
@both_policies
def test_the_journal_hides_secrets_in_the_text_of_an_error(
    message: str, policy: RedactionPolicy
) -> None:
    error = _redact_error(
        ErrorInfo(type="ConnectionError", message=f"refused: {message}"), redaction=policy
    )

    assert error is not None
    assert _HIDDEN in error.message
    assert not contains_unredacted_sensitive_text(error.message)
    assert _PASSWORD not in error.message


# ── The last check before something is shared ────────────────────


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("https://api.openai.com/v1/audio", True),
        ("https://api.openai.test/v1/audio", False),
        ("[REDACTED_SECRET] [REDACTED_URL]", False),
    ],
)
def test_the_check_knows_the_urls_of_the_providers(text: str, found: bool) -> None:
    assert contains_unredacted_sensitive_text(text) is found


def test_the_check_knows_the_urls_of_an_added_provider() -> None:
    catalog = ProviderCatalog("TEST", instance_methods=("run",))
    catalog.register("custom", object, object, api_domains=("api.custom-provider.invalid",))

    assert contains_unredacted_sensitive_text("https://api.custom-provider.invalid/v1/transcribe")


def test_the_answers_for_field_names_do_not_grow_without_end() -> None:
    for index in range(512):
        redact_value("ordinary value", f"field_{index}")

    info = redaction._is_secret_value_key.cache_info()
    assert info.currsize == info.maxsize == 256
