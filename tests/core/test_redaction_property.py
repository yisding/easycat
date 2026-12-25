"""Property-based tests for secret redaction.

Redaction protects journals, bundles, CLI output and cassettes from leaking
secrets, URLs, phone numbers, request ids, and home paths. The critical
invariant is that redaction is idempotent: re-redacting a redacted string is
a fixed point, so repeated serialization never corrupts the output.
"""

from __future__ import annotations

import base64
import json
import re

import pytest
from hypothesis import given
from hypothesis import strategies as st

from easycat import redaction as redaction_module
from easycat._internal.provider_catalog import ProviderCatalog
from easycat.redaction import (
    REDACTED_SECRET,
    RedactionPolicy,
    contains_unredacted_sensitive_text,
    redact_command,
    redact_text,
    redact_value,
)

# A character set rich in the characters the redactors key off of (the
# letters spelling sk-/sess-/key-/tok-, req_/resp_, http(s)://, bearer,
# authorization, plus separators) so the generator organically assembles
# strings that exercise the URL / secret / request-id / phone branches.
# ``st.text`` requires single-character alphabet elements, so tokens are
# spelled out rather than passed as multi-char literals.
_REDACTION_ALPHABET = st.text(
    alphabet=st.sampled_from(list("skestoyrphbnaiquXYZ0123 -_/:.@+()=")),
    max_size=80,
)


@given(value=_REDACTION_ALPHABET)
def test_redact_text_is_idempotent(value: str) -> None:
    once = redact_text(value)
    # Re-redacting must reach a fixed point: no placeholder gets mangled.
    assert redact_text(once) == once


@given(value=st.text(max_size=200))
def test_redact_text_is_idempotent_arbitrary(value: str) -> None:
    once = redact_text(value)
    assert redact_text(once) == once


@pytest.mark.parametrize(
    ("value", "redacted_marker"),
    [
        ("https://api.openai.com/v1", "[REDACTED_URL]"),
        ("Authorization: Bearer short-secret", "[REDACTED_SECRET]"),
        ("bearer short-secret", "[REDACTED_SECRET]"),
        ("token=short-secret", "[REDACTED_SECRET]"),
        ("eyJabcdefghijk.abcdefghijk.abcdefghijk", "[REDACTED_SECRET]"),
        ("sk-abcdefghijkl", "[REDACTED_SECRET]"),
        ("request_abcdef", "[REDACTED_REQUEST_ID]"),
        ("+1 (415) 555-0123", "[REDACTED_PHONE]"),
        ("failed in /Users/alice/project", "~"),
    ],
)
def test_redact_text_prefilter_covers_every_pattern_family(
    value: str,
    redacted_marker: str,
) -> None:
    assert redacted_marker in redact_text(value)


def test_redact_text_prefilter_covers_midword_bearer_policy() -> None:
    assert redact_text("clientBearer abc123") == f"clientBearer {REDACTED_SECRET}"


@pytest.mark.parametrize(
    "pattern",
    [pattern for pattern, _replacement in redaction_module._PII_TEXT_REDACTIONS],
)
@given(data=st.data())
def test_text_redaction_trigger_is_policy_superset(
    pattern: re.Pattern[str],
    data: st.DataObject,
) -> None:
    value = data.draw(st.from_regex(pattern, fullmatch=True))
    assert redaction_module._PII_TEXT_REDACTION_TRIGGER_RE.search(value) is not None


def test_redact_text_preserves_ordinary_text() -> None:
    for value in (
        "ordinary transcript without sensitive material",
        "partial transcript word 123",
    ):
        assert redact_text(value) is value


def test_secrets_policy_preserves_replay_content() -> None:
    value = (
        "call +1 (415) 555-0123; visit https://acme.example/orders; "
        "request req_abcdef123; path /Users/alice/report.pdf"
    )

    assert redact_text(value, policy="secrets") == value
    assert redact_value(value, "transcript", policy="secrets") == value


def test_secrets_policy_still_redacts_credentials() -> None:
    assert (
        redact_text(
            "Authorization: Bearer sk-testsecret123456",
            policy="secrets",
        )
        == f"Authorization: {REDACTED_SECRET}"
    )
    assert redact_value(
        {"transcript": "order 1234567890", "api_key": "short"},
        policy="secrets",
    ) == {
        "api_key": REDACTED_SECRET,
        "transcript": "order 1234567890",
    }


def test_secrets_policy_scrubs_credentials_inside_urls() -> None:
    password = "hunter" + "2"
    authority = f"alice:{password}@acme.example"
    value = f"https://{authority}/orders?order=1234567890&X-Amz-Signature=signed-value"

    redacted = redact_text(value, policy="secrets")

    redacted_authority = f"alice:{REDACTED_SECRET}@acme.example"
    assert redacted == (
        f"https://{redacted_authority}/orders?order=1234567890&X-Amz-Signature={REDACTED_SECRET}"
    )

    assert redact_text(
        "https://maps.example/route?key=maps-secret-value&sig=signed-value",
        policy="secrets",
    ) == (f"https://maps.example/route?key={REDACTED_SECRET}&sig={REDACTED_SECRET}")


def test_redact_text_rejects_unknown_policy() -> None:
    with pytest.raises(ValueError, match="Unknown redaction policy"):
        redact_text("value", policy="everything")  # type: ignore[arg-type]


def test_secret_key_classification_cache_is_bounded() -> None:
    redaction_module._is_secret_value_key.cache_clear()
    try:
        for index in range(512):
            redact_value("ordinary value", f"field_{index}")
        cache_info = redaction_module._is_secret_value_key.cache_info()
        assert cache_info.maxsize == 256
        assert cache_info.currsize == 256
    finally:
        redaction_module._is_secret_value_key.cache_clear()


def test_key_based_redaction_catches_short_secret_values() -> None:
    payload = {
        "api_key": "short",
        "headers": {
            "Authorization": "Bearer short-token",
            "xi-api-key": "xi-short",
        },
        "auth": {
            "credential_env_var": "OPENAI_API_KEY",
            "credential_env_var_present": True,
        },
    }

    assert redact_value(payload) == {
        "api_key": REDACTED_SECRET,
        "auth": {
            "credential_env_var": "OPENAI_API_KEY",
            "credential_env_var_present": True,
        },
        "headers": {
            "Authorization": REDACTED_SECRET,
            "xi-api-key": REDACTED_SECRET,
        },
    }


def test_unsafe_text_fields_use_domain_specific_placeholders() -> None:
    assert redact_value("customer said hello", "transcript") == "[REDACTED_TRANSCRIPT]"
    assert redact_value("system prompt", "prompt") == "[REDACTED_PROMPT]"
    assert redact_value("provider output", "generated_provider_text") == (
        "[REDACTED_PROVIDER_TEXT]"
    )


def test_shared_detector_flags_cassette_sensitive_patterns() -> None:
    assert contains_unredacted_sensitive_text("Authorization: Bearer sk-testsecret123456")
    assert contains_unredacted_sensitive_text("https://api.openai.com/v1/audio")
    assert not contains_unredacted_sensitive_text("https://api.openai.test/v1/audio")
    assert not contains_unredacted_sensitive_text("[REDACTED_SECRET] [REDACTED_URL]")


@pytest.mark.parametrize("policy", ["pii", "secrets"])
def test_redact_text_redacts_unquoted_key_value_secret_control(policy) -> None:
    """The unquoted ``key: value`` spelling keeps redacting after the quote fix."""
    secret = "abcdefghijklmnopqrstuvwxyz0123456789AB"
    assert redact_text(f"api_key: {secret}", policy=policy) == "api_key: [REDACTED_SECRET]"


_JSON_QUOTED_SECRET = "abcdefghijklmnopqrstuvwxyz0123456789AB"


@pytest.mark.parametrize("policy", ["pii", "secrets"])
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Regression for #1165: a JSON-style quote between keyword and colon.
        (
            f'"api_key": "{_JSON_QUOTED_SECRET}"',
            '"api_key": "[REDACTED_SECRET]"',
        ),
        (
            f"'api_key': '{_JSON_QUOTED_SECRET}'",
            "'api_key': '[REDACTED_SECRET]'",
        ),
        (
            f'"password"="{_JSON_QUOTED_SECRET}"',
            '"password"="[REDACTED_SECRET]"',
        ),
        (
            f'"client_secret" : "{_JSON_QUOTED_SECRET}"',
            '"client_secret" : "[REDACTED_SECRET]"',
        ),
        (
            f'{{"model": "gpt", "access_token": "{_JSON_QUOTED_SECRET}", "n": 1}}',
            '{"model": "gpt", "access_token": "[REDACTED_SECRET]", "n": 1}',
        ),
        # JSON embedded in an already-serialized string keeps its escapes.
        (
            f'\\"api_key\\": \\"{_JSON_QUOTED_SECRET}\\"',
            '\\"api_key\\": \\"[REDACTED_SECRET]\\"',
        ),
        # A quoted value with spaces/commas is redacted whole.
        (
            f'"password": "hunter 2, {_JSON_QUOTED_SECRET}"',
            '"password": "[REDACTED_SECRET]"',
        ),
        (
            f'"Authorization": "Bearer {_JSON_QUOTED_SECRET}"',
            '"Authorization": "[REDACTED_SECRET]"',
        ),
    ],
)
def test_redact_text_redacts_json_quoted_key_value_secret(policy, text, expected) -> None:
    redacted = redact_text(text, policy=policy)

    assert _JSON_QUOTED_SECRET not in redacted
    assert redacted == expected
    assert redact_text(redacted, policy=policy) == redacted
    assert not contains_unredacted_sensitive_text(redacted)


@pytest.mark.parametrize(
    "text",
    [
        f'"api_key": "{_JSON_QUOTED_SECRET}"',
        f"'token': '{_JSON_QUOTED_SECRET}'",
        f'"password"="{_JSON_QUOTED_SECRET}"',
        f'"Authorization": "Bearer {_JSON_QUOTED_SECRET}"',
    ],
)
def test_shared_detector_flags_json_quoted_key_value_secret(text) -> None:
    assert contains_unredacted_sensitive_text(text)


def _basic_credential() -> str:
    # Built at runtime so no credential-shaped literal is committed.
    return base64.b64encode(b"user:hunter2-password").decode()


@pytest.mark.parametrize("policy", ["secrets", "pii"])
@pytest.mark.parametrize(
    "scheme",
    ["Basic", "Token", "Digest", "NTLM", "Negotiate", "DPoP", "ApiKey", "basic", "TOKEN"],
)
def test_redact_text_hides_non_bearer_authorization_credentials(
    policy: RedactionPolicy,
    scheme: str,
) -> None:
    # Regression for #1203: ``Authorization: Basic <base64(user:password)>``
    # carries a reusable credential. Only the scheme word used to be redacted,
    # so the credential itself leaked into reports.
    credential = _basic_credential()
    text = f"Authorization: {scheme} {credential}"

    redacted = redact_text(text, policy=policy)

    assert credential not in redacted
    assert redacted == f"Authorization: {scheme} {REDACTED_SECRET}"
    assert redact_text(redacted, policy=policy) == redacted
    assert contains_unredacted_sensitive_text(text)
    assert not contains_unredacted_sensitive_text(redacted)


@pytest.mark.parametrize("policy", ["secrets", "pii"])
@pytest.mark.parametrize(
    ("template", "expected"),
    [
        ("Proxy-Authorization: Basic {cred}", "Proxy-Authorization: Basic {redacted}"),
        ("authorization=basic {cred}", "authorization=basic {redacted}"),
        ("Authorization:  Basic\t{cred}; next", "Authorization:  Basic\t{redacted}; next"),
        ("Authorization: Token {cred}, retry", "Authorization: Token {redacted}, retry"),
        # JSON-quoted header values are redacted whole, scheme included.
        ('{{"authorization": "Basic {cred}"}}', '{{"authorization": "{redacted}"}}'),
        ('\\"Authorization\\": \\"Token {cred}\\"', '\\"Authorization\\": \\"{redacted}\\"'),
    ],
)
def test_redact_text_hides_non_bearer_authorization_header_variants(
    policy: RedactionPolicy,
    template: str,
    expected: str,
) -> None:
    credential = _basic_credential()
    text = template.format(cred=credential)

    redacted = redact_text(text, policy=policy)

    assert credential not in redacted
    assert redacted == expected.format(redacted=REDACTED_SECRET)
    assert redact_text(redacted, policy=policy) == redacted
    assert contains_unredacted_sensitive_text(text)
    assert not contains_unredacted_sensitive_text(redacted)


@pytest.mark.parametrize("policy", ["secrets", "pii"])
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Bearer keeps its historical spelling: the scheme is redacted too.
        ("Authorization: Bearer short-secret", f"Authorization: {REDACTED_SECRET}"),
        # A lone scheme word with no credential is redacted as the value.
        ("Authorization: Basic", f"Authorization: {REDACTED_SECRET}"),
        # A scheme followed by a line break does not swallow the next line.
        ("Authorization: Basic\nnext line", f"Authorization: {REDACTED_SECRET}\nnext line"),
        # A word that merely starts with a scheme name is the value itself.
        ("Authorization: Tokenized-value rest", f"Authorization: {REDACTED_SECRET} rest"),
        # An unknown first word is treated as a bare credential, never skipped.
        (
            "Authorization: opaque-credential (from env)",
            f"Authorization: {REDACTED_SECRET} (from env)",
        ),
    ],
)
def test_redact_text_authorization_scheme_edge_cases(
    policy: RedactionPolicy,
    text: str,
    expected: str,
) -> None:
    redacted = redact_text(text, policy=policy)

    assert redacted == expected
    assert redact_text(redacted, policy=policy) == redacted
    assert not contains_unredacted_sensitive_text(redacted)


def _param_credential() -> str:
    # Obviously fake, low-entropy marker so no credential-shaped literal is
    # committed; every sensitive parameter in the fixtures below carries it.
    return "fake-param-credential"


_PARAMETER_LIST_AUTHORIZATIONS = [
    pytest.param(
        "Digest",
        'username="u", realm="r", nonce="{cred}", uri="/x", response="{cred}"',
        id="digest",
    ),
    pytest.param(
        "OAuth",
        'oauth_consumer_key="k", oauth_nonce="{cred}", oauth_signature="{cred}"',
        id="oauth",
    ),
    pytest.param(
        "Signature",
        'keyId="k",algorithm="hmac-sha256",headers="date",signature="{cred}"',
        id="signature",
    ),
    pytest.param(
        "AWS4-HMAC-SHA256",
        "Credential=k/20260101/us-east-1/s3/aws4_request, SignedHeaders=host, Signature={cred}",
        id="aws4-hmac-sha256",
    ),
    pytest.param("Hawk", 'id="k", ts="1", nonce="n", mac="{cred}"', id="hawk"),
    pytest.param("digest", 'username="u", response="{cred}"', id="digest-lowercase"),
    pytest.param("SIGNATURE", 'keyId="k", signature="{cred}"', id="signature-uppercase"),
]


@pytest.mark.parametrize("policy", ["secrets", "pii"])
@pytest.mark.parametrize("header", ["Authorization: ", "Proxy-Authorization: ", "authorization="])
@pytest.mark.parametrize(("scheme", "params"), _PARAMETER_LIST_AUTHORIZATIONS)
def test_redact_text_hides_every_parameter_of_parameter_list_authorization(
    policy: RedactionPolicy,
    header: str,
    scheme: str,
    params: str,
) -> None:
    # Digest, OAuth 1.0, HTTP Signatures, AWS SigV4, and Hawk carry their
    # credential in a later ``name=value`` parameter, so redacting only the
    # first parameter left ``response=``/``signature=``/``mac=`` visible.
    credential = _param_credential()
    text = f"{header}{scheme} {params.format(cred=credential)}\nnext line"

    redacted = redact_text(text, policy=policy)

    assert credential not in redacted
    assert redacted == f"{header}{scheme} {REDACTED_SECRET}\nnext line"
    assert redact_text(redacted, policy=policy) == redacted
    assert contains_unredacted_sensitive_text(text)
    assert not contains_unredacted_sensitive_text(redacted)


@pytest.mark.parametrize("policy", ["secrets", "pii"])
@pytest.mark.parametrize(("scheme", "params"), _PARAMETER_LIST_AUTHORIZATIONS)
def test_redact_text_hides_quoted_parameter_list_authorization(
    policy: RedactionPolicy,
    scheme: str,
    params: str,
) -> None:
    # A JSON-quoted header value is consumed whole by the quoted-value branch,
    # escaped inner quotes included.
    credential = _param_credential()
    value = f"{scheme} {params.format(cred=credential)}"
    text = json.dumps({"authorization": value})

    redacted = redact_text(text, policy=policy)

    assert credential not in redacted
    assert redacted == f'{{"authorization": "{REDACTED_SECRET}"}}'
    assert redact_text(redacted, policy=policy) == redacted
    assert contains_unredacted_sensitive_text(text)
    assert not contains_unredacted_sensitive_text(redacted)


def test_shared_detector_flags_partially_redacted_parameter_list_authorization() -> None:
    # A placeholder in the first parameter must not hide a later credential.
    text = f'Authorization: Digest {REDACTED_SECRET}, response="{_param_credential()}"'

    assert contains_unredacted_sensitive_text(text)
    assert not contains_unredacted_sensitive_text(redact_text(text))


@pytest.mark.parametrize("policy", ["secrets", "pii"])
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # Trailing horizontal whitespace stays outside the redacted value.
        ("Authorization: Hawk id=x  ", f"Authorization: Hawk {REDACTED_SECRET}  "),
        # A parameter-list scheme with no parameters is redacted as the value.
        ("Authorization: Digest", f"Authorization: {REDACTED_SECRET}"),
        ("Authorization: Digest  \nnext", f"Authorization: {REDACTED_SECRET}  \nnext"),
        # Single-token schemes still stop at the first separator.
        ("Authorization: Token x, retry", f"Authorization: Token {REDACTED_SECRET}, retry"),
    ],
)
def test_redact_text_parameter_list_authorization_edge_cases(
    policy: RedactionPolicy,
    text: str,
    expected: str,
) -> None:
    redacted = redact_text(text, policy=policy)

    assert redacted == expected
    assert redact_text(redacted, policy=policy) == redacted
    assert not contains_unredacted_sensitive_text(redacted)


@pytest.mark.parametrize("policy", ["pii", "secrets"])
@pytest.mark.parametrize(
    "text",
    [
        '{"tokenizer": "cl100k", "secretary": "bob", "token_count": 5, "api_key": ""}',
        # Guidance that names a secret reference, not a secret.
        "set token = 'bearer-env:TWILIO_STREAM_TOKEN_SECRET'",
    ],
)
def test_redact_text_keeps_non_secret_json_keys_and_guidance(policy, text) -> None:
    assert redact_text(text, policy=policy) == text
    assert not contains_unredacted_sensitive_text(text)


@pytest.mark.parametrize("policy", ["pii", "secrets"])
def test_redact_value_redacts_secret_embedded_in_unclassified_text_field(policy) -> None:
    payload = {
        "error_message": f'upstream rejected request: {{"api_key": "{_JSON_QUOTED_SECRET}"}}'
    }

    redacted = redact_value(payload, policy=policy)

    assert redacted["error_message"] == (
        'upstream rejected request: {"api_key": "[REDACTED_SECRET]"}'
    )


def test_shared_detector_tracks_dynamically_registered_provider_domains() -> None:
    class Provider:
        pass

    class Config:
        pass

    catalog = ProviderCatalog("TEST", instance_methods=("run",))
    catalog.register(
        "custom",
        Provider,
        Config,
        api_domains=("api.custom-provider.invalid",),
    )

    assert contains_unredacted_sensitive_text("https://api.custom-provider.invalid/v1/transcribe")


def test_redact_command_redacts_split_secret_flags() -> None:
    assert redact_command(["easycat", "doctor", "--api-key", "short"]) == [
        "easycat",
        "doctor",
        "--api-key",
        REDACTED_SECRET,
    ]
    assert redact_command("easycat doctor --api-key=short") == (
        f"easycat doctor --api-key={REDACTED_SECRET}"
    )


@pytest.mark.parametrize("key", ["api_keys", "credentials", "secrets", "passwords"])
def test_secrets_policy_redacts_plural_secret_field_names(key: str) -> None:
    """A plural secret field name is as sensitive as its singular form.

    ``{"api_key": "short"}`` is redacted by field name alone; the value has no
    recognizable secret shape, so a plural key must be redacted the same way.
    """
    assert redact_value({"api_key": "short"}, policy="secrets") == {"api_key": REDACTED_SECRET}
    assert redact_value({key: "short"}, policy="secrets") == {key: REDACTED_SECRET}


@pytest.mark.parametrize("key", ["tokens", "max_tokens", "input_tokens", "keys"])
def test_secrets_policy_keeps_plural_non_secret_field_names(key: str) -> None:
    """Usage counts and key-name lists are not credentials (gh 1270)."""
    assert redact_value({key: 7}, policy="secrets") == {key: 7}


@pytest.mark.parametrize("container", [list, tuple])
def test_redact_value_reaches_into_sequences(container: type) -> None:
    secret = "sk-abcdefghijklmnopqrstuvwx"
    value = {"items": container([f"key {secret}", {"api_key": "short"}, 7])}

    redacted = redact_value(value, policy="secrets")

    assert secret not in json.dumps(redacted)
    assert redacted["items"][1:] == [{"api_key": REDACTED_SECRET}, 7]
