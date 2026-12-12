from __future__ import annotations

import pytest

from easycat.runtime.records import ErrorInfo
from easycat.runtime.safe_defaults import _redact_error
from easycat.validation.redaction import REDACTED_SECRET, redact_text

# A synthetic password with no shape any other redaction rule recognises, so
# only the URL-userinfo rule can remove it.
_PASSWORD = "hunter2Tr0ub4dor"

_NON_HTTP_USERINFO_XFAIL = pytest.mark.xfail(
    strict=True,
    reason=(
        "redaction: the URL-userinfo rule only knows http(s)/ws(s) URLs, so the password "
        "of scheme://user:password@host is left in text for every other scheme "
        "(sftp, s3, abs, postgres, redis, ...)"
    ),
)

_EMPTY_USER_XFAIL = pytest.mark.xfail(
    strict=True,
    reason=(
        "redaction: the URL-userinfo rule requires a non-empty user, so the password of "
        "https://:password@host is left in text under the secrets policy"
    ),
)

# ``scheme://user:password@host`` URLs with a scheme other than http(s)/ws(s).
# The first three use Litestream replica schemes (``runtime/journal_sql.py``
# treats ``s3``/``abs`` userinfo as credentials); the rest are common
# connection strings that show up in captured logs and exception messages.
_NON_HTTP_CREDENTIAL_URLS = [
    pytest.param(f"sftp://backup:{_PASSWORD}@backup.example.com:22/journals", id="sftp"),
    pytest.param(f"s3://AKIAIOSFODNN7EXAMPLE:{_PASSWORD}@bucket/journals", id="s3"),
    pytest.param(f"abs://account:{_PASSWORD}@container/journals", id="abs"),
    pytest.param(f"postgres://app:{_PASSWORD}@db.internal:5432/easycat", id="postgres"),
    pytest.param(f"postgresql://app:{_PASSWORD}@db.internal/easycat", id="postgresql"),
    pytest.param(f"mongodb+srv://app:{_PASSWORD}@cluster0.example.net/db", id="mongodb-srv"),
    pytest.param(f"amqp://guest:{_PASSWORD}@mq.internal/", id="amqp"),
    # Redis has no user name: the password follows an empty user.
    pytest.param(f"redis://:{_PASSWORD}@cache.internal:6379/0", id="redis-empty-user"),
]

_TEXT_TEMPLATES = [
    "{url}",
    # A subprocess or driver error that echoes the URL it could not reach.
    "replica sync failed: cannot connect to {url}: connection refused",
    # A generic command line captured into a log.
    "running: backup-tool sync journal.sqlite {url}",
]


@_NON_HTTP_USERINFO_XFAIL
@pytest.mark.parametrize("policy", ["secrets", "pii"])
@pytest.mark.parametrize("template", _TEXT_TEMPLATES)
@pytest.mark.parametrize("url", _NON_HTTP_CREDENTIAL_URLS)
def test_redact_text_covers_userinfo_password_of_non_http_urls(
    url: str, template: str, policy: str
) -> None:
    redacted = redact_text(template.format(url=url), policy=policy)  # type: ignore[arg-type]

    assert _PASSWORD not in redacted


@pytest.mark.parametrize("scheme", ["http", "https", "ws", "wss"])
@pytest.mark.parametrize("template", _TEXT_TEMPLATES)
def test_redact_text_covers_userinfo_password_of_http_and_ws_urls(
    template: str, scheme: str
) -> None:
    # Control: the same texts are scrubbed when the scheme is http(s)/ws(s).
    url = f"{scheme}://app:{_PASSWORD}@db.internal/easycat"

    redacted = redact_text(template.format(url=url), policy="secrets")

    assert _PASSWORD not in redacted
    assert REDACTED_SECRET in redacted


def test_redact_text_keeps_user_and_host_of_https_userinfo_url() -> None:
    # Control: the "secrets" policy removes only the password half.
    redacted = redact_text(f"GET https://app:{_PASSWORD}@db.internal/x", policy="secrets")

    assert redacted == f"GET https://app:{REDACTED_SECRET}@db.internal/x"


@_EMPTY_USER_XFAIL
@pytest.mark.parametrize("scheme", ["http", "https", "ws", "wss"])
def test_redact_text_covers_http_userinfo_password_with_empty_user(scheme: str) -> None:
    # ``https://:password@host`` is valid userinfo with an empty user. The
    # "secrets" policy keeps URLs, so only the userinfo rule can scrub it.
    redacted = redact_text(f"GET {scheme}://:{_PASSWORD}@example.com/x", policy="secrets")

    assert _PASSWORD not in redacted


@_NON_HTTP_USERINFO_XFAIL
@pytest.mark.parametrize("redaction", ["secrets", "pii"])
@pytest.mark.parametrize("url", _NON_HTTP_CREDENTIAL_URLS)
def test_journal_error_redaction_covers_non_http_userinfo_password(
    url: str, redaction: str
) -> None:
    # The journal scrubs exception text with ``redact_text`` before it is
    # persisted; a failed replica or database connection lands here.
    error = ErrorInfo(type="ConnectionError", message=f"cannot connect to {url}")

    redacted = _redact_error(error, redaction=redaction)  # type: ignore[arg-type]

    assert redacted is not None
    assert _PASSWORD not in redacted.message


@pytest.mark.parametrize(
    "text",
    [
        # No userinfo at all: the colon introduces a port.
        "replica sftp://backup.example.com:22/journals is healthy",
        # A user name without a password is not a credential.
        "cloning ssh://git@github.com/org/repo.git",
        "connected to postgres://app@db.internal:5432/easycat",
        # ``@`` and ``:`` outside a URL authority.
        "ratio 3:1 @ 16kHz",
        "s3://bucket/journals/2026-11-05T12:30:00@v2.sqlite",
    ],
)
def test_redact_text_keeps_urls_without_a_userinfo_password(text: str) -> None:
    # Guard for the fix: only the password half of ``user:password@`` goes.
    # Checked under "secrets" only, since "pii" may replace a whole URL.
    assert redact_text(text, policy="secrets") == text
