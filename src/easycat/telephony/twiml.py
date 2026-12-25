"""TwiML generation and parsing helpers for EasyCat telephony."""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
from collections.abc import Iterable, Mapping, Sequence
from typing import Any, Literal
from urllib.parse import parse_qsl
from xml.sax.saxutils import escape, quoteattr

from easycat.events import DTMF
from easycat.telephony.dtmf import VALID_DTMF_OUTPUT_CHARS

logger = logging.getLogger(__name__)


def sanitize_dtmf_digits(digits: str) -> str:
    """Strip characters outside :data:`VALID_DTMF_OUTPUT_CHARS` from *digits*.

    TwiML ``digits``/``sendDigits`` attributes must only carry DTMF digits and
    ``W``/``w`` pause markers.  Stripping anything else closes the TwiML
    injection / garbage surface that bare XML attribute quoting would otherwise
    leave open.  Dropped characters are logged at WARNING level.
    """
    if not digits:
        return ""
    sanitized = "".join(c for c in digits if c in VALID_DTMF_OUTPUT_CHARS)
    if sanitized != digits:
        logger.warning(
            "Stripped invalid DTMF characters from output digits: %r -> %r",
            digits,
            sanitized,
        )
    return sanitized


# ── Twilio webhook validation ────────────────────────────────────


class TwilioWebhookSignatureError(ValueError):
    """Raised when a Twilio webhook request fails signature validation."""


def validate_twilio_webhook_signature(
    *,
    auth_token: str,
    url: str | Iterable[str],
    params: Mapping[str, Any] | Sequence[tuple[str, Any]],
    signature: str | None,
) -> bool:
    """Whether Twilio sent this webhook: *signature* is its ``X-Twilio-Signature`` header.

    *url* must be the public address that Twilio asked for, with its query string. Behind a
    proxy the app sees another one, so use :func:`reconstruct_public_url`, or pass several
    candidates. *params* are the form fields of the request.
    """
    if not auth_token or not signature:
        return False

    candidates = [url] if isinstance(url, str) else list(url)
    if not candidates:
        return False

    provided = signature.strip()
    if not provided.isascii():
        return False
    for candidate in candidates:
        expected = compute_twilio_webhook_signature(
            auth_token=auth_token,
            url=candidate,
            params=params,
        )
        if hmac.compare_digest(expected, provided):
            return True
    return False


def reconstruct_public_url(
    headers: Mapping[str, Any],
    path: str,
    *,
    trust_proxy: bool = False,
    default_scheme: str = "https",
) -> str:
    """Return the public URL of a request, which is the one that Twilio signed.

    Behind a proxy that ends TLS, the app sees ``http`` and an internal host. With
    *trust_proxy* the URL comes from ``X-Forwarded-Proto`` and ``X-Forwarded-Host``. Clients
    can set these headers too, so trust them only behind a proxy that overwrites them.
    Without it, the URL is *default_scheme* and the ``Host`` header.

    *path* includes the query string. Without any host header, *path* itself is returned.
    """
    lookup = {str(key).lower(): value for key, value in headers.items()}

    def _first(value: Any) -> str:
        """Take the first comma-separated entry of a forwarded header value."""
        return str(value).split(",")[0].strip()

    scheme = default_scheme
    host = lookup.get("host")
    if trust_proxy:
        forwarded_proto = lookup.get("x-forwarded-proto")
        if forwarded_proto:
            scheme = _first(forwarded_proto)
        forwarded_host = lookup.get("x-forwarded-host")
        if forwarded_host:
            host = _first(forwarded_host)

    if not host:
        return path

    if not path.startswith("/"):
        path = "/" + path
    return f"{scheme}://{str(host).strip()}{path}"


def twilio_public_url_from_request(request: Any) -> str:
    """Return the public URL Twilio signed for a FastAPI/Starlette-like request.

    The helper is intentionally duck-typed so telephony users can keep FastAPI
    as an optional dependency.  When trusted proxy headers are present, it
    mirrors the public scheme/host Twilio used; otherwise it falls back to the
    request URL the framework exposes.
    """
    headers = getattr(request, "headers", {})
    proto = _header_value(headers, "x-forwarded-proto")
    host = _header_value(headers, "x-forwarded-host") or _header_value(headers, "host")
    if proto and host:
        scheme = proto.split(",", 1)[0].strip() or "https"
        return reconstruct_public_url(
            headers,
            _request_path_with_query(request),
            trust_proxy=True,
            default_scheme=scheme,
        )
    return str(getattr(request, "url", ""))


async def twilio_form_items_from_request(
    request: Any,
    *,
    auth_token: str | None = None,
    public_url: str | None = None,
) -> list[tuple[str, str]]:
    """Parse a Twilio webhook form body and optionally validate its signature."""
    body = await request.body()
    if isinstance(body, str):
        text = body
    else:
        text = bytes(body).decode("utf-8")
    form_items = parse_qsl(text, keep_blank_values=True)

    if auth_token and not validate_twilio_webhook_signature(
        auth_token=auth_token,
        url=public_url or twilio_public_url_from_request(request),
        params=form_items,
        signature=_header_value(getattr(request, "headers", {}), "x-twilio-signature"),
    ):
        raise TwilioWebhookSignatureError("Twilio webhook signature validation failed")

    return form_items


def twilio_stream_parameters_from_form(
    form: Mapping[str, Any] | Sequence[tuple[str, Any]],
    *,
    extra_fields: Sequence[str] = (),
) -> dict[str, str]:
    """Build caller/call metadata parameters for ``twiml_connect_stream``.

    The returned fields become Twilio ``start.customParameters``. EasyCat
    preserves unrecognized parameters in ``CallIdentity.custom_fields``.
    """
    values = _form_values(form)
    parameters = {"Direction": values.get("Direction") or "inbound"}
    for name in (
        "From",
        "To",
        "CallerId",
        "CallerName",
        "ForwardedFrom",
        "FromCity",
        "FromState",
        "FromZip",
        "FromCountry",
        *extra_fields,
    ):
        if values.get(name):
            parameters[name] = values[name]
    return parameters


def compute_twilio_webhook_signature(
    *,
    auth_token: str,
    url: str,
    params: Mapping[str, Any] | Sequence[tuple[str, Any]],
) -> str:
    """Compute Twilio's HMAC-SHA1 webhook signature for form parameters."""
    signed = url + "".join(
        key + value
        for key, values in sorted(_twilio_signature_values(params).items())
        for value in sorted(set(values))
    )
    digest = hmac.new(auth_token.encode("utf-8"), signed.encode("utf-8"), hashlib.sha1).digest()
    return base64.b64encode(digest).decode("ascii")


def twilio_webhook_idempotency_key(
    *,
    url: str,
    params: Mapping[str, Any] | Sequence[tuple[str, Any]],
    signature: str | None,
) -> str:
    """Return a stable key for retries of the same Twilio webhook request."""
    signed_values = "".join(
        key + value
        for key, values in sorted(_twilio_signature_values(params).items())
        for value in sorted(set(values))
    )
    material = f"{url}\0{signed_values}\0{(signature or '').strip()}"
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def _twilio_signature_values(
    params: Mapping[str, Any] | Sequence[tuple[str, Any]],
) -> dict[str, list[str]]:
    values_by_key: dict[str, list[str]] = {}
    source = params.items() if isinstance(params, Mapping) else params
    for key, value in source:
        key_text = str(key)
        values = values_by_key.setdefault(key_text, [])
        if isinstance(value, (list, tuple)):
            for item in value:
                values.append("" if item is None else str(item))
        else:
            values.append("" if value is None else str(value))
    return values_by_key


def _header_value(headers: Any, name: str) -> str | None:
    getter = getattr(headers, "get", None)
    if callable(getter):
        value = getter(name)
        if value is None:
            value = getter(name.lower())
        if value is None:
            value = getter("-".join(part.capitalize() for part in name.split("-")))
        if value is not None:
            return str(value)

    items = getattr(headers, "items", None)
    if callable(items):
        lowered = name.lower()
        for key, value in items():
            if str(key).lower() == lowered:
                return str(value)
    return None


def _request_path_with_query(request: Any) -> str:
    raw_path = getattr(request, "raw_path", None)
    if isinstance(raw_path, bytes):
        raw_path = raw_path.decode("ascii")
    if isinstance(raw_path, str) and raw_path:
        return raw_path
    scope = getattr(request, "scope", None)
    if isinstance(scope, Mapping):
        raw_path = scope.get("raw_path")
        query = scope.get("query_string", b"")
        if isinstance(raw_path, bytes):
            raw_path = raw_path.decode("ascii")
        if isinstance(query, bytes):
            query = query.decode("ascii")
        if isinstance(raw_path, str) and raw_path:
            return f"{raw_path}?{query}" if query else raw_path
    url = getattr(request, "url", None)
    path = str(getattr(url, "path", "/"))
    query = getattr(url, "query", "")
    if isinstance(query, bytes):
        query = query.decode("utf-8")
    if query:
        return f"{path}?{query}"
    return path


def _form_values(form: Mapping[str, Any] | Sequence[tuple[str, Any]]) -> dict[str, str]:
    source = form.items() if isinstance(form, Mapping) else form
    values: dict[str, str] = {}
    for key, value in source:
        values[str(key)] = "" if value is None else str(value)
    return values


# ── TwiML Gather fallback ────────────────────────────────────────


def parse_gather_webhook(params: dict[str, Any]) -> list[DTMF]:
    """Return one ``DTMF`` event for each key in the ``Digits`` field of a ``<Gather>`` webhook."""
    digits = params.get("Digits", "")
    if not isinstance(digits, str):
        return []

    events: list[DTMF] = []
    for ch in digits:
        ch = ch.upper()
        if ch in "0123456789*#ABCD":
            events.append(DTMF(digit=ch))
    return events


# ── DTMF output via TwiML ────────────────────────────────────────


def twiml_play_digits(digits: str) -> str:
    """Return TwiML that plays *digits* as key tones, for example ``"1234#"``.

    Everything but keys and the pauses ``W`` and ``w`` is dropped.
    """
    safe = quoteattr(sanitize_dtmf_digits(digits))
    return f'<?xml version="1.0" encoding="UTF-8"?><Response><Play digits={safe}/></Response>'


def twiml_dial_number(
    phone_number: str,
    *,
    caller_id: str | None = None,
    send_digits: str = "",
    preamble: str | None = None,
) -> str:
    """Generate TwiML to optionally speak a message and then dial a number."""
    safe_number = escape(phone_number)
    dial_attrs = ""
    if caller_id:
        dial_attrs = f" callerId={quoteattr(caller_id)}"
    number_attrs = ""
    safe_send_digits = sanitize_dtmf_digits(send_digits)
    if safe_send_digits:
        number_attrs = f" sendDigits={quoteattr(safe_send_digits)}"
    say = f"<Say>{escape(preamble)}</Say>" if preamble else ""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<Response>{say}<Dial{dial_attrs}>"
        f"<Number{number_attrs}>{safe_number}</Number>"
        "</Dial></Response>"
    )


def twiml_gather(
    *,
    action_url: str,
    num_digits: int | None = None,
    timeout: int = 5,
    finish_on_key: str = "#",
    input_type: str = "dtmf",
    say_text: str | None = None,
) -> str:
    """Return TwiML that asks for keys, and has Twilio send them to *action_url*.

    *num_digits* is how many to wait for, *timeout* how many seconds to wait for each,
    *finish_on_key* ends the input early, and *say_text* is spoken meanwhile. *input_type* is
    ``"dtmf"``, ``"speech"`` or ``"dtmf speech"``.
    """
    attrs = [
        f"action={quoteattr(action_url)}",
        f"timeout={quoteattr(str(timeout))}",
        f"finishOnKey={quoteattr(finish_on_key)}",
        f"input={quoteattr(input_type)}",
    ]
    if num_digits is not None:
        attrs.append(f"numDigits={quoteattr(str(num_digits))}")

    attr_str = " ".join(attrs)
    inner = ""
    if say_text:
        inner = f"<Say>{escape(say_text)}</Say>"

    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<Response><Gather {attr_str}>{inner}</Gather></Response>"
    )


def twiml_hangup() -> str:
    """Return TwiML that hangs up."""
    return '<?xml version="1.0" encoding="UTF-8"?><Response><Hangup/></Response>'


def twiml_reject(reason: Literal["rejected", "busy"] = "rejected") -> str:
    """Generate TwiML to reject an inbound call before answering it.

    Twilio accepts only ``"rejected"`` and ``"busy"`` as reject reasons.

    Raises:
        ValueError: If *reason* is not accepted by Twilio.
    """
    if reason not in {"rejected", "busy"}:
        raise ValueError("reason must be 'rejected' or 'busy'")
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<Response><Reject reason={quoteattr(reason)}/></Response>"
    )


def twiml_redirect(
    url: str,
    *,
    method: Literal["GET", "POST"] | None = None,
) -> str:
    """Generate TwiML to redirect call handling to another TwiML URL.

    Raises:
        ValueError: If *url* is blank or *method* is not ``"GET"``, ``"POST"``,
            or ``None``.
    """
    if not url.strip():
        raise ValueError("url must be non-empty")
    url = url.strip()
    if method is not None and method not in {"GET", "POST"}:
        raise ValueError("method must be 'GET' or 'POST'")
    method_attr = f" method={quoteattr(method)}" if method else ""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<Response><Redirect{method_attr}>{escape(url)}</Redirect></Response>"
    )


def twiml_say_and_hangup(text: str) -> str:
    """Generate TwiML to say text and then hang up the call."""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        f"<Response><Say>{escape(text)}</Say><Hangup/></Response>"
    )
