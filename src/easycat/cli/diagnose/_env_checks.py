"""Doctor checks on credentials and the project's declared environment."""

from __future__ import annotations

import math
import os
import re
import shlex
import tomllib
from pathlib import Path
from typing import Literal

from easycat._credentials import has_usable_credential
from easycat._provider_registry import credential_env_vars, provider_env_vars
from easycat.cli.diagnose._requirements import SelectedApp
from easycat.cli.diagnose._results import CheckResult, ScaffoldRequirements, _registry_fix


def _provider_env() -> dict[str, str]:
    """Provider → env var that holds its API key.

    Used for both the env-var presence check (E203) and the reachability
    check (E204).  Derived from the live STT/TTS provider catalogs (which
    run entry-point discovery), so third-party providers registered via
    ``register_stt_provider`` / ``register_tts_provider`` or the
    ``easycat.stt_providers`` / ``easycat.tts_providers`` entry-point
    groups get the same checks as built-ins.  Providers sharing an env
    var are collapsed to one row (e.g. ``openai`` and ``openai-realtime``
    both use ``OPENAI_API_KEY``).  ``--provider NAME`` scoping uses
    :func:`_scoped_provider_env` instead, so every provider name is accepted.
    """
    return credential_env_vars()


def _scoped_provider_env() -> dict[str, str]:
    """Every credentialed provider → env var, without credential dedup.

    ``doctor --provider NAME`` validates and resolves *NAME* against this
    map so a provider that shares a credential with another (for example
    ``openai-realtime``, which shares ``OPENAI_API_KEY`` with ``openai``)
    is still a valid scope.
    """
    return provider_env_vars()


# ``\Z``, not ``$``: ``$`` also matches before a trailing newline.
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*\Z")
_SCAFFOLD_TABLE_HEADER = "[tool.easycat.scaffold]"


def _load_scaffold_requirements(
    path: Path = Path("pyproject.toml"),
) -> ScaffoldRequirements | None:
    """Load generated-project requirements, or return ``None`` outside a scaffold.

    EasyCat-generated projects carry a small metadata table in ``pyproject.toml``.
    Reading that table lets the ordinary README preflight command validate the
    project's complete required environment, including non-provider settings such
    as Twilio's public stream URL and auth token. Generic projects remain untouched.
    """
    if not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise ValueError(f"could not read {path}: {exc}") from exc
    if _SCAFFOLD_TABLE_HEADER not in text:
        return None
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"{path} has invalid TOML: {exc}") from exc

    scaffold = data.get("tool", {}).get("easycat", {}).get("scaffold")
    if not isinstance(scaffold, dict):
        raise ValueError(f"{path} {_SCAFFOLD_TABLE_HEADER} must be a table")  # noqa: TRY004 domain-specific validation error
    template = scaffold.get("template")
    required_env = scaffold.get("required_env")
    optional_env = scaffold.get("optional_env", [])
    if not isinstance(template, str) or not template.strip():
        raise ValueError(f"{path} scaffold template must be a non-empty string")
    if not isinstance(required_env, list) or not all(
        isinstance(name, str) and _ENV_NAME_RE.match(name) for name in required_env
    ):
        raise ValueError(f"{path} scaffold required_env must be an array of env-var names")
    if not isinstance(optional_env, list) or not all(
        isinstance(name, str) and _ENV_NAME_RE.match(name) for name in optional_env
    ):
        raise ValueError(f"{path} scaffold optional_env must be an array of env-var names")
    required_names = tuple(dict.fromkeys(required_env))
    optional_names = tuple(dict.fromkeys(optional_env))
    overlap = sorted(set(required_names) & set(optional_names))
    if overlap:
        raise ValueError(
            f"{path} scaffold env vars cannot be both required and optional: " + ", ".join(overlap)
        )
    return ScaffoldRequirements(
        template=template,
        required_env=required_names,
        optional_env=optional_names,
    )


_PLACEHOLDER_VALUES = frozenset(
    {
        "...",
        "changeme",
        "change-me",
        "change_me",
        "replace-me",
        "replace_me",
        "placeholder",
        "todo",
    }
)
_PLACEHOLDER_MARKERS = (
    "your-key",
    "your_key",
    "your-api-key",
    "your_api_key",
    "your-auth-token",
    "your_auth_token",
    "your-twilio",
    "your_twilio",
    "your-telnyx",
    "your_telnyx",
    "://your-public-host",
    "://example.",
)


def _looks_like_placeholder(value: str | None) -> bool:
    """Return whether a non-empty env value is an obvious example sentinel."""
    if not has_usable_credential(value):
        return False
    normalized = str(value).strip().casefold()
    return (
        normalized in _PLACEHOLDER_VALUES
        or normalized.startswith(("your-", "your_", "<"))
        or normalized.endswith(">")
        or any(marker in normalized for marker in _PLACEHOLDER_MARKERS)
    )


def _env_value_state(value: str | None) -> str:
    if not has_usable_credential(value):
        return "missing"
    if _looks_like_placeholder(value):
        return "placeholder"
    return "usable"


def _parse_env_file(  # noqa: C901, PLR0912
    path: Path, *, allowed_names: set[str]
) -> dict[str, str]:
    """Parse provider credentials from a dotenv file.

    Doctor imports optional integrations and probes local file/network resources,
    so project dotenv files must not be allowed to rewrite process-wide knobs such
    as PATH, HOME, proxy, SSL, or cache variables before those checks run.
    Variables already exported in the process environment win over file values,
    matching standard dotenv precedence (file entries act as defaults only).
    """
    if not path.is_file():
        raise ValueError(f"{path} is not a file")

    values: dict[str, str] = {}
    for line_number, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        # Handle optional `export` prefix (allow `export FOO=bar`)
        if stripped.startswith("export "):
            stripped = stripped[len("export ") :].lstrip()
        elif stripped == "export":
            continue
        if "=" not in stripped:
            raise ValueError(f"{path}:{line_number}: expected KEY=VALUE")
        key_part, value_part = stripped.split("=", 1)
        key = key_part.strip()
        if not _ENV_NAME_RE.match(key):
            raise ValueError(f"{path}:{line_number}: invalid env var name {key!r}")
        value_raw = value_part.strip()
        # Strip inline comment only when `#` is preceded by whitespace (dotenv semantics, gh 1009)
        # and not inside quotes.
        # Remove trailing comment outside quotes.
        in_single = False
        in_double = False
        comment_idx = None
        escaped = False
        for idx, ch in enumerate(value_raw):
            if escaped:
                escaped = False
                continue
            if ch == "\\" and in_double:
                escaped = True
                continue
            if ch == "'" and not in_double:
                in_single = not in_single
            elif ch == '"' and not in_single:
                in_double = not in_double
            elif (
                ch == "#"
                and not in_single
                and not in_double
                and (idx == 0 or value_raw[idx - 1].isspace())
            ):
                comment_idx = idx
                break
        if comment_idx is not None:
            value_raw = value_raw[:comment_idx].rstrip()
        # Parse quoted value via shlex (posix) without comment handling
        if value_raw and (value_raw[0] in ('"', "'")):
            try:
                parts = shlex.split(value_raw, posix=True)
            except ValueError as exc:
                raise ValueError(f"{path}:{line_number}: invalid .env syntax: {exc}") from exc
            # Raised outside the except above: a prefixed message caught by it
            # would be re-wrapped and reported with a duplicated location.
            if len(parts) != 1:
                raise ValueError(
                    f"{path}:{line_number}: invalid .env syntax: extra tokens after quoted value"
                )
            value = parts[0]
        else:
            # Unquoted: value is up to comment boundary already stripped
            value = value_raw
            # Unescape? dotenv doesn't unescape unquoted, keep as is
        if key in allowed_names and key not in os.environ:
            values[key] = value
    return values


def _missing_provider_result(
    provider: str,
    var: str,
    *,
    state: str,
    requirement: Literal["required", "optional"] = "required",
    role: str = "",
    code: str = "EASYCAT_E203",
) -> CheckResult:
    """One failed hosted-credential row.

    *code* is the planner's verdict for this var when a profile was selected
    (``SelectedApp.issue_for_env``), so a doctor row and a ``plan --json`` issue
    for the same cause carry the same code by construction; it falls back to
    ``EASYCAT_E203``, the code startup raises for a missing provider key.
    """
    detail = f"{var} looks like a placeholder" if state == "placeholder" else f"{var} is not set"
    return CheckResult(
        name=f"env_{provider}",
        status="fail",
        detail=detail,
        requirement=requirement,
        code=code,
        role=role,
        field=var,
        fix=_registry_fix(code, var=var),
    )


def _scaffold_env_value_error(var: str, value: str) -> str | None:
    """Return the generated runtime's numeric validation error, if any."""
    if var in {
        "TWILIO_WS_PORT",
        "TWILIO_MAX_SESSIONS",
        "TELNYX_WS_PORT",
        "TELNYX_MAX_SESSIONS",
    }:
        try:
            parsed_int = int(value)
        except ValueError:
            parsed_int = 0
        if var in {"TWILIO_WS_PORT", "TELNYX_WS_PORT"} and not 1 <= parsed_int <= 65_535:
            return f"{var} must be an integer from 1 to 65535"
        if var in {"TWILIO_MAX_SESSIONS", "TELNYX_MAX_SESSIONS"} and parsed_int <= 0:
            return f"{var} must be a positive integer"

    if var in {
        "TWILIO_START_TIMEOUT_S",
        "TWILIO_DRAIN_TIMEOUT_S",
        "TWILIO_FORCE_SHUTDOWN_TIMEOUT_S",
        "TELNYX_START_TIMEOUT_S",
        "TELNYX_DRAIN_TIMEOUT_S",
        "TELNYX_FORCE_SHUTDOWN_TIMEOUT_S",
    }:
        try:
            parsed_float = float(value)
        except ValueError:
            parsed_float = float("nan")
        start_timeout = var in {"TWILIO_START_TIMEOUT_S", "TELNYX_START_TIMEOUT_S"}
        valid = math.isfinite(parsed_float) and (
            parsed_float > 0 if start_timeout else parsed_float >= 0
        )
        if not valid:
            if start_timeout:
                return f"{var} must be a finite number greater than zero"
            return f"{var} must be a finite non-negative number"
    return None


def _check_scaffold_env_var(
    var: str,
    *,
    requirement: Literal["required", "optional"],
    code: str = "EASYCAT_E210",
    field: str = "",
    role: str = "",
) -> CheckResult:
    """One row for a declared env var; *code* applies ONLY to the unset state.

    ``code`` is the caller's answer to "what does startup raise when this var is
    UNSET?" — ``EASYCAT_E604`` for a manifest ``bearer-env:`` reference. Every
    other failure here (a placeholder, a non-``wss://`` stream URL, a malformed
    number) is a value that IS set, which ``EnvReference.resolve`` accepts, so
    those rows keep ``EASYCAT_E210`` rather than naming a code startup cannot
    produce for that value.
    """
    value = os.getenv(var)
    state = _env_value_state(value)
    detail: str | None = None
    if state == "missing":
        if requirement == "optional":
            return CheckResult(
                name=f"env_{var.casefold()}",
                status="skip",
                detail=f"{var} not set (optional)",
                requirement="optional",
                role=role,
                field=field,
            )
        detail = f"{var} is not set"
    elif state == "placeholder":
        detail = f"{var} looks like a placeholder"
    elif var in {"TWILIO_STREAM_URL", "TELNYX_STREAM_URL"} and not str(
        value
    ).casefold().startswith("wss://"):
        detail = f"{var} must use wss://"
    else:
        detail = _scaffold_env_value_error(var, str(value))

    name = f"env_{var.casefold()}"
    if detail is None:
        return CheckResult(
            name=name,
            status="ok",
            detail=f"{var} set",
            requirement=requirement,
            role=role,
            field=field,
        )
    row_code = code if state == "missing" else "EASYCAT_E210"
    return CheckResult(
        name=name,
        status="fail",
        detail=detail,
        requirement=requirement,
        code=row_code,
        fix=_registry_fix(row_code, var=var),
        role=role,
        field=field,
    )


def _provider_env_result(
    provider: str,
    var: str,
    *,
    state: str,
    required: bool,
    optional: bool,
    requirements_scoped: bool,
    role: str = "",
    code: str = "EASYCAT_E203",
) -> tuple[CheckResult, bool]:
    """Classify one hosted-provider credential and whether it is active."""
    if requirements_scoped and not required and not optional:
        detail = (
            f"{var} set but unused by this scaffold" if state == "usable" else f"{var} not set"
        )
        return (
            CheckResult(
                name=f"env_{provider}",
                status="skip",
                detail=detail,
                requirement="unused",
                role=role,
                field=var,
            ),
            False,
        )
    if state == "usable":
        return (
            CheckResult(
                name=f"env_{provider}",
                status="ok",
                detail=f"{var} set",
                requirement="required" if required else "optional",
                role=role,
                field=var,
            ),
            True,
        )
    if state == "placeholder" or required:
        return (
            _missing_provider_result(
                provider,
                var,
                state=state,
                requirement="required" if required else "optional",
                role=role,
                code=code,
            ),
            False,
        )
    if optional:
        return (
            CheckResult(
                name=f"env_{provider}",
                status="skip",
                detail=f"{var} not set (optional)",
                requirement="optional",
                role=role,
                field=var,
            ),
            False,
        )
    return (
        CheckResult(
            name=f"env_{provider}",
            status="skip",
            detail=f"{var} not set",
            requirement="unused",
            role=role,
            field=var,
        ),
        False,
    )


def _env_role(selected: SelectedApp | None, var: str) -> str:
    """Pipeline role that needs *var*, preferring the planner's attribution."""
    if selected is None:
        return ""
    issue = selected.issue_for_env(var)
    if issue is not None and issue.role:
        return issue.role
    return selected.role_for_env(var)


def _env_code(selected: SelectedApp | None, var: str, *, fallback: str) -> str:
    """Code for an env-var row, stamped from the planner issue when there is one.

    A ``plan --json`` issue and the doctor row for the same var then carry the
    same ``EASYCAT_Exxx`` by construction rather than by two tables agreeing.
    A manifest ``bearer-env:`` reference still resolves to ``EASYCAT_E604`` even
    when the planner made no issue for it (the var IS set, but the row failed a
    value check). Otherwise the row keeps *fallback* — the code doctor has
    always used for that scope (``EASYCAT_E203`` for a hosted provider
    credential, ``EASYCAT_E210`` for a project-declared var).
    """
    if selected is None:
        return fallback
    issue = selected.issue_for_env(var)
    if issue is not None:
        return issue.code
    if var in selected.reference_vars:
        return "EASYCAT_E604"
    return fallback


def check_env_vars(
    only_provider: str | None = None,
    *,
    selected: SelectedApp | None = None,
) -> list[CheckResult]:
    # Scoped mode: user asked to verify a specific provider.  A missing
    # key for *that* provider must fail — otherwise `doctor --provider X`
    # can false-green when a different provider happens to be configured.
    if only_provider is not None:
        var = _scoped_provider_env().get(only_provider)
        if var is None:
            return []
        state = _env_value_state(os.getenv(var))
        if state == "usable":
            return [
                CheckResult(
                    name=f"env_{only_provider}",
                    status="ok",
                    detail=f"{var} set",
                    requirement="required",
                )
            ]
        return [_missing_provider_result(only_provider, var, state=state)]

    provider_env = _provider_env()
    required_env_names = selected.required_env if selected is not None else ()
    optional_env_names = selected.optional_env if selected is not None else ()
    requirements_scoped = selected is not None

    results: list[CheckResult] = []
    any_set = False
    required = set(required_env_names)
    optional = set(optional_env_names)
    for provider, var in provider_env.items():
        result, active = _provider_env_result(
            provider,
            var,
            state=_env_value_state(os.getenv(var, "")),
            required=var in required,
            optional=var in optional,
            requirements_scoped=requirements_scoped,
            role=_env_role(selected, var),
            code=_env_code(selected, var, fallback="EASYCAT_E203"),
        )
        results.append(result)
        any_set = any_set or active
    provider_vars = set(provider_env.values())
    for var in required_env_names:
        if var not in provider_vars:
            results.append(
                _check_scaffold_env_var(
                    var,
                    requirement="required",
                    code=_env_code(selected, var, fallback="EASYCAT_E210"),
                    field=var,
                    role=_env_role(selected, var),
                )
            )
    for var in optional_env_names:
        if var not in provider_vars:
            results.append(
                _check_scaffold_env_var(
                    var,
                    requirement="optional",
                    code=_env_code(selected, var, fallback="EASYCAT_E210"),
                    field=var,
                    role=_env_role(selected, var),
                )
            )

    if not any_set:
        # No hosted key is a valid generic state: local and custom providers can
        # be keyless. A selected scaffold/provider requirement already has a
        # dedicated failed row above, while this aggregate remains informational.
        results.append(
            CheckResult(
                name="env_any",
                status="skip",
                detail="no hosted provider API keys set (valid for keyless/local/custom setups)",
                requirement="not_applicable",
            )
        )
    return results


# Provider → base URL probed with a HEAD request.  Failures here are
# almost always network/DNS/regional, not auth — the HEAD request
# does not include the API key.
_PROVIDER_PROBE_URL: dict[str, str] = {
    "openai": "https://api.openai.com/v1",
    "deepgram": "https://api.deepgram.com",
    "elevenlabs": "https://api.elevenlabs.io/v1",
    "cartesia": "https://api.cartesia.ai",
}


def check_provider_reachability(
    only_provider: str | None = None,
    timeout: float = 2.0,
    *,
    selected: SelectedApp | None = None,
) -> list[CheckResult]:
    import httpx

    results: list[CheckResult] = []
    requirements_scoped = selected is not None
    required = set(selected.required_env) if selected is not None else set()
    scoped = required | (set(selected.optional_env) if selected is not None else set())
    provider_env = _provider_env()
    probe_provider = only_provider
    if only_provider:
        # A scoped provider that shares its credential with another (for
        # example ``openai-realtime`` → ``OPENAI_API_KEY``) probes the
        # canonical provider that owns that credential's row (``openai``).
        scoped_var = _scoped_provider_env().get(only_provider)
        probe_provider = next(
            (name for name, var in provider_env.items() if var == scoped_var),
            only_provider,
        )
    for provider, var in provider_env.items():
        if probe_provider and probe_provider != provider:
            continue
        if requirements_scoped and var not in scoped:
            continue
        if _env_value_state(os.getenv(var)) != "usable":
            # Skip probes for unconfigured providers; we only care that
            # the configured ones are reachable.
            continue
        url = _PROVIDER_PROBE_URL.get(provider)
        if url is None:
            # Discovered third-party providers carry no probe URL; their
            # availability is covered by the env-var check above.
            continue
        try:
            r = httpx.head(url, timeout=timeout, follow_redirects=True)
            # Any response (even 4xx) means the host is reachable.
            results.append(
                CheckResult(
                    name=f"reach_{provider}",
                    status="ok",
                    detail=(
                        f"{provider} network reachable (HTTP {r.status_code}); "
                        "credential validity not checked"
                    ),
                    requirement=(
                        "required" if only_provider is not None or var in required else "optional"
                    ),
                    role=selected.role_for_env(var) if selected is not None else "",
                    field=var,
                    probe="network",
                )
            )
        except (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError) as exc:
            results.append(
                CheckResult(
                    name=f"reach_{provider}",
                    status="fail",
                    detail=f"{provider}: {type(exc).__name__}",
                    requirement=(
                        "required" if only_provider is not None or var in required else "optional"
                    ),
                    code="EASYCAT_E204",
                    fix=(
                        f"Check network connectivity, DNS, and provider status. HEAD {url} failed."
                    ),
                    role=selected.role_for_env(var) if selected is not None else "",
                    field=var,
                    probe="network",
                )
            )
        except Exception as exc:  # noqa: BLE001
            results.append(
                CheckResult(
                    name=f"reach_{provider}",
                    status="fail",
                    detail=f"{provider}: {exc}",
                    requirement=(
                        "required" if only_provider is not None or var in required else "optional"
                    ),
                    code="EASYCAT_E204",
                    fix="Unexpected probe error — check network connectivity.",
                    role=selected.role_for_env(var) if selected is not None else "",
                    field=var,
                    probe="network",
                )
            )
    return results
