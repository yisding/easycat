"""Redaction policy for journals, exported bundles, CLI output and cassettes."""

from __future__ import annotations

import functools
import re
from collections.abc import Callable, Mapping, Sequence
from types import MappingProxyType
from typing import Any, Literal, TypeAlias, cast

from easycat._internal.provider_domains import sensitive_api_domains

REDACTION_VERSION = 1

REDACTED_PHONE = "[REDACTED_PHONE]"
REDACTED_PROMPT = "[REDACTED_PROMPT]"
REDACTED_PROVIDER_TEXT = "[REDACTED_PROVIDER_TEXT]"
REDACTED_REQUEST_ID = "[REDACTED_REQUEST_ID]"
REDACTED_SECRET = "[REDACTED_SECRET]"
REDACTED_TRANSCRIPT = "[REDACTED_TRANSCRIPT]"
REDACTED_URL = "[REDACTED_URL]"

RedactionPolicy: TypeAlias = Literal["secrets", "pii"]

UNSAFE_TEXT_FIELDS: Mapping[str, str] = MappingProxyType(
    {
        "generated_provider_text": REDACTED_PROVIDER_TEXT,
        "generated_text": REDACTED_PROVIDER_TEXT,
        "phone_number": REDACTED_PHONE,
        "prompt": REDACTED_PROMPT,
        "provider_output": REDACTED_PROVIDER_TEXT,
        "provider_request_id": REDACTED_REQUEST_ID,
        "provider_text": REDACTED_PROVIDER_TEXT,
        "request_id": REDACTED_REQUEST_ID,
        "transcript": REDACTED_TRANSCRIPT,
    }
)

_SAFE_SECRET_NAME_FIELDS = frozenset(
    {
        "credential_env",
        "credential_env_present",
        "credential_env_var",
        "credential_env_var_present",
        "env_vars",
    }
)

_BARE_SECRET_VALUE_KEYS = frozenset({"api", "auth"})

# Plural forms (``api_keys``, ``credentials``) are accepted only for keywords
# whose plural still names credential material: ``tokens`` / ``max_tokens`` are
# usage counts and ``keys`` is commonly a list of non-secret names.
_SECRET_KEY_RE = re.compile(
    r"(?i)(^|[_\-.])("
    r"api[-_]?keys?|"
    r"x[-_]?api[-_]?key|"
    r"xi[-_]?api[-_]?key|"
    r"(?:api|auth)[-_.]?(?:header|value)|"
    r"access[-_]?tokens?|"
    r"refresh[-_]?tokens?|"
    r"client[-_]?secrets?|"
    r"signed[-_]?url|"
    r"signature|"
    r"authorization|"
    r"bearer|"
    r"credentials?|"
    r"passwords?|"
    r"secrets?|"
    r"token|"
    r"key"
    r")($|[_\-.])"
)
_CAMEL_ACRONYM_BOUNDARY_RE = re.compile(r"(?<=[A-Z])(?=[A-Z][a-z])")
_CAMEL_WORD_BOUNDARY_RE = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")

_URL_RE = re.compile(r"(?:https?|wss?|ws)://[^\s\"')\]}]+", re.IGNORECASE)
# The password in ``scheme://user:password@host``, for any scheme and also without a user.
# It ends before the first ``/``, ``?`` or ``#``, so an ``@`` in a path or query is no password.
_URL_USERINFO_SECRET_RE = re.compile(
    r"(?i)((?<![a-z0-9+.-])[a-z][a-z0-9+.-]*://[^/?#\s:@]*:)[^/?#\s@]+(@)"
)
_URL_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:"
    r"[^&=#\s]*(?:api[-_]?key|access[-_]?token|refresh[-_]?token|token|secret|"
    r"password|signature|credential)[^&=#\s]*|key|sig"
    r")=)[^&#\s]+"
)
# Keys on their own: ``sk-...`` of OpenAI, ``sk_<hex>`` of ElevenLabs, ``sk_car_<token>`` of
# Cartesia. After ``sk_``, 20 characters with a digit or a capital letter must follow, because
# ``sk_learn_model_config`` is no key.
_SECRET_RE = re.compile(
    r"\b(?:(?:sk|sess|key|tok)-[A-Za-z0-9_-]{12,}|"
    r"sk_(?:[a-z]{2,8}_)?(?=[a-z0-9]*[0-9A-Z])[A-Za-z0-9]{20,}(?:[_-][A-Za-z0-9]+)*)\b"
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")
# The end of a quoted key such as ``"api_key": ...``, also when the JSON is inside a string.
_KEY_CLOSING_QUOTE = r"""(?:\\?["'])?[ \t]*"""
# A value in quotes goes with all its spaces and commas, and one without ends at the first of
# them. An empty value (``"api_key": ""``) is no secret.
_SECRET_VALUE = (
    r"""(?!""|''|\\"\\")"""
    r"""(?:(?P<quote>\\?["'])(?:\\.|(?!(?P=quote))[^\\\n])+(?P=quote)|"""
)
# The word before the token stays readable (``Authorization: Basic [REDACTED_SECRET]``). Only
# known words do, or a token that comes first would stay readable too.
_AUTH_TOKEN_SCHEME = (
    r"(?P<scheme>(?:basic|token|negotiate|ntlm|dpop|concealed|privatetoken|vapid|"
    r"apikey|api-key)[ \t]+)"
)
# Here a list of ``name=value`` pairs follows, and any of them can be the secret. So the rest
# of the line is hidden, although that can be too much.
_AUTH_PARAMS_SCHEME = (
    r"(?P<param_scheme>(?:digest|oauth|signature|hawk|aws4-hmac-sha256|"
    r"scram-sha-1|scram-sha-256|mutual|hoba|gnap)[ \t]+)"
)
_HEADER_SECRET_RE = re.compile(
    r"(?i)((?:authorization|x-api-key|xi-api-key|openai-organization|openai-project)"
    + _KEY_CLOSING_QUOTE
    + r"[:=]\s*)"
    + _SECRET_VALUE
    + _AUTH_PARAMS_SCHEME
    # Keep trailing horizontal whitespace outside the redacted value.
    + r"(?P<param_value>\S(?:[^\r\n]*\S)?)|"
    + r"(?:bearer\s+|"
    + _AUTH_TOKEN_SCHEME
    + r")?[^\s;,]+)"
)
_BEARER_RE = re.compile(r"(?i)(bearer\s+)[^\s;,]+")
_KEY_VALUE_SECRET_RE = re.compile(
    r"(?i)((?:--(?:api[-_]?key|token|secret|password|access[-_]?token|client[-_]?secret)"
    r"\s+)|"
    r"(?:(?:--)?(?:api[-_]?key|token|secret|password|access[-_]?token|client[-_]?secret)"
    # ``token = os.environ["NAME"]`` is source code. With spaces around it, ``=`` counts
    # only after a quoted key.
    + r"""(?:\\?["'][ \t]*=[ \t]*|=))|"""
    r"(?:(?:api[-_]?key|x[-_]?api[-_]?key|xi[-_]?api[-_]?key|token|secret|password|"
    r"access[-_]?token|refresh[-_]?token|client[-_]?secret|signed[-_]?url|signature)"
    + _KEY_CLOSING_QUOTE
    + r":\s*))"
    + _SECRET_VALUE
    + r"[^\s;,]+)"
)
# A longer name that ends in one of the keywords: ``AWS_SECRET_ACCESS_KEY=``, ``API_KEYS=``.
# ``_key`` alone is not enough (``record_key=cp_42``), and neither is a keyword at the start
# (``token_count``).
_COMPOUND_SECRET_NAME_RE = re.compile(
    r"(?i)((?<![\w.-])(?:--)?(?:[a-z0-9]+[_.-])*"
    r"(?:(?:secret|private|access|signing|encryption)[-_.]?keys?|"
    r"api[-_]?keys|access[-_]?tokens|refresh[-_]?tokens|client[-_]?secrets|"
    r"credentials?|passwords|secrets)"
    r"""(?:=|\\?["'][ \t]*[:=][ \t]*))""" + _SECRET_VALUE + r"[^\s;,]+)"
)
_REQUEST_ID_RE = re.compile(r"\b(?:req|request|resp|response)_[A-Za-z0-9_-]{6,}\b")
# An extension without a space belongs to the number (``415-555-2671x22``). The first lookarounds
# keep dates and times out: ``2026-11-05 12:30``, and the digits after ``12:30:00.``.
_PHONE_RE = re.compile(
    r"(?<!\w)(?<!\d:)(?<!\d\d:\d\d:\d\d\.)(?!\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2})"
    r"(?:\+?\d[\d\s().-]{7,}\d)(?:(?i:x|ext\.?)\d+)?(?!\w)"
)
# Not after a name or a path: ``/srv/home/x`` and ``example.com/home/x`` are no home folders.
_HOME_PATH_RE = re.compile(r"(?<![\w/.~-])(?:/home|/Users)/[^/\s:]+")


def _secret_after_prefix(match: re.Match[str]) -> str:
    groups = match.groupdict()
    quote = groups.get("quote") or ""
    scheme = groups.get("scheme") or groups.get("param_scheme") or ""
    return f"{match.group(1)}{quote}{scheme}{REDACTED_SECRET}{quote}"


def _redacted_home_path(match: re.Match[str]) -> str:
    return "~"


def _redacted_url_secret(match: re.Match[str]) -> str:
    suffix = match.group(2) if match.lastindex == 2 else ""
    return f"{match.group(1)}{REDACTED_SECRET}{suffix}"


_TextReplacement = str | Callable[[re.Match[str]], str]
_SECRET_TEXT_REDACTIONS: tuple[tuple[re.Pattern[str], _TextReplacement], ...] = (
    (_URL_USERINFO_SECRET_RE, _redacted_url_secret),
    (_URL_QUERY_SECRET_RE, _redacted_url_secret),
    (_HEADER_SECRET_RE, _secret_after_prefix),
    (_BEARER_RE, _secret_after_prefix),
    (_KEY_VALUE_SECRET_RE, _secret_after_prefix),
    (_COMPOUND_SECRET_NAME_RE, _secret_after_prefix),
    (_JWT_RE, REDACTED_SECRET),
    (_SECRET_RE, REDACTED_SECRET),
)
_PII_TEXT_REDACTIONS: tuple[tuple[re.Pattern[str], _TextReplacement], ...] = (
    (_URL_RE, REDACTED_URL),
    *_SECRET_TEXT_REDACTIONS,
    (_REQUEST_ID_RE, REDACTED_REQUEST_ID),
    (_PHONE_RE, REDACTED_PHONE),
    (_HOME_PATH_RE, _redacted_home_path),
)
# A quick look before the patterns above: without one of these, none of them can match. When
# this matches and they do not, nothing is lost but time.
_PII_TEXT_REDACTION_TRIGGER_RE = re.compile(
    rf"[:/=_\-.]|bearer\s|{_PHONE_RE.pattern}",
    re.IGNORECASE,
)
_SECRET_TEXT_REDACTION_TRIGGER_RE = re.compile(r"[:=_\-.]|bearer\s", re.IGNORECASE)
_SENSITIVE_COMMAND_FLAGS = frozenset(
    {
        "--access-token",
        "--api-key",
        "--client-secret",
        "--password",
        "--secret",
        "--token",
    }
)


def validate_redaction_policy(policy: str) -> RedactionPolicy:
    """Narrow a redaction policy name, rejecting an unknown one."""
    if policy not in ("secrets", "pii"):
        raise ValueError(f"Unknown redaction policy: {policy!r}")
    return cast(RedactionPolicy, policy)


def redact_text(value: str, *, policy: RedactionPolicy = "pii") -> str:
    """Hide what must not be shown in *value*.

    ``"secrets"`` hides keys, tokens and passwords. ``"pii"`` also hides phone numbers, URLs,
    request ids and home folders.
    """
    if policy == "secrets":
        redactions = _SECRET_TEXT_REDACTIONS
        trigger = _SECRET_TEXT_REDACTION_TRIGGER_RE
    elif policy == "pii":
        redactions = _PII_TEXT_REDACTIONS
        trigger = _PII_TEXT_REDACTION_TRIGGER_RE
    else:
        raise ValueError(f"Unknown redaction policy: {policy!r}")
    if trigger.search(value) is None:
        return value
    redacted = value
    for pattern, replacement in redactions:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def redact_value(
    value: Any,
    key: str | None = None,
    *,
    policy: RedactionPolicy = "pii",
) -> Any:
    """Redact a JSON-compatible value using both field-name and value policy."""
    normalized_key = _normalize_key_name(key)
    if normalized_key == "command":
        return redact_command(value, policy=policy)
    if (
        policy == "pii"
        and normalized_key is not None
        and normalized_key in UNSAFE_TEXT_FIELDS
        and _has_value(value)
    ):
        return UNSAFE_TEXT_FIELDS[normalized_key]
    if _is_secret_value_key(normalized_key) and not isinstance(value, bool | type(None)):
        return REDACTED_SECRET

    if isinstance(value, str):
        return redact_text(value, policy=policy)
    if isinstance(value, bool | int | float) or value is None:
        return value
    if isinstance(value, Mapping):
        return {
            str(item_key): redact_value(item_value, str(item_key), policy=policy)
            for item_key, item_value in sorted(value.items(), key=lambda item: str(item[0]))
        }
    if isinstance(value, Sequence) and not isinstance(value, str | bytes | bytearray):
        return [redact_value(item, key, policy=policy) for item in value]
    return value


def contains_unredacted_sensitive_text(value: str) -> bool:
    """Return True when contract artifacts still contain sensitive patterns."""
    if any(pattern.search(value) for pattern in (_sensitive_url_re(), _SECRET_RE, _JWT_RE)):
        return True
    for pattern in (
        _HEADER_SECRET_RE,
        _KEY_VALUE_SECRET_RE,
        _COMPOUND_SECRET_NAME_RE,
        _REQUEST_ID_RE,
    ):
        for match in pattern.finditer(value):
            if _is_placeholder_match(match.group(0)) and not _has_unredacted_auth_params(match):
                continue
            return True
    return False


def _has_unredacted_auth_params(match: re.Match[str]) -> bool:
    """Whether something is left beside the placeholder of an ``Authorization`` list."""
    param_value = match.groupdict().get("param_value")
    return param_value is not None and param_value != REDACTED_SECRET


@functools.lru_cache(maxsize=32)
def _compile_sensitive_url_re(domains: tuple[str, ...]) -> re.Pattern[str]:
    alternatives = "|".join(re.escape(domain) for domain in domains)
    if not alternatives:
        return re.compile(r"(?!x)x")
    return re.compile(
        r"(?:https?|wss?|ws)://(?:[^/\s:@]+:[^/\s:@]+@)?[^\s\"')\]}]*(?:"
        + alternatives
        + r")[^\s\"')\]}]*",
        re.IGNORECASE,
    )


def _sensitive_url_re() -> re.Pattern[str]:
    """Compile against the current domain snapshot, including plugin registrations."""
    return _compile_sensitive_url_re(sensitive_api_domains())


def redact_command(value: Any, *, policy: RedactionPolicy = "pii") -> Any:
    """Redact command strings and argv-style command sequences."""
    if isinstance(value, str):
        return redact_text(value, policy=policy)
    if not isinstance(value, Sequence) or isinstance(value, bytes | bytearray):
        return redact_value(value, policy=policy)

    redacted: list[Any] = []
    redact_next = False
    for item in value:
        if redact_next:
            redacted.append(
                REDACTED_SECRET if isinstance(item, str) else redact_value(item, policy=policy)
            )
            redact_next = False
            continue
        if isinstance(item, str):
            redacted_item = redact_text(item, policy=policy)
            flag_name = item.split("=", 1)[0].lower()
            if flag_name in _SENSITIVE_COMMAND_FLAGS and "=" not in item:
                redact_next = True
            redacted.append(redacted_item)
            continue
        redacted.append(redact_value(item, policy=policy))
    return redacted


def should_redact_secret_key(key: str | None) -> bool:
    """Return whether *key* names credential material rather than PII content."""
    normalized_key = _normalize_key_name(key)
    return normalized_key in _BARE_SECRET_VALUE_KEYS or _is_secret_value_key(normalized_key)


def _normalize_key_name(key: str | None) -> str | None:
    """Normalize case boundaries before credential-key classification."""
    if key is None:
        return None
    value = str(key)
    value = _CAMEL_ACRONYM_BOUNDARY_RE.sub("_", value)
    return _CAMEL_WORD_BOUNDARY_RE.sub("_", value).lower()


@functools.lru_cache(maxsize=256)
def _is_secret_value_key(key: str | None) -> bool:
    """Remember the answer for each key, because records use few names over and over."""
    if not key or key in _SAFE_SECRET_NAME_FIELDS:
        return False
    return bool(_SECRET_KEY_RE.search(key))


def _has_value(value: Any) -> bool:
    return value is not None and value != "" and value != {} and value != () and value != []


def _is_placeholder_match(value: str) -> bool:
    return any(
        placeholder in value
        for placeholder in (
            REDACTED_PHONE,
            REDACTED_PROMPT,
            REDACTED_PROVIDER_TEXT,
            REDACTED_REQUEST_ID,
            REDACTED_SECRET,
            REDACTED_TRANSCRIPT,
            REDACTED_URL,
        )
    )


__all__ = [
    "REDACTED_SECRET",
    "REDACTION_VERSION",
    "UNSAFE_TEXT_FIELDS",
    "RedactionPolicy",
    "contains_unredacted_sensitive_text",
    "redact_command",
    "redact_text",
    "redact_value",
    "validate_redaction_policy",
]
