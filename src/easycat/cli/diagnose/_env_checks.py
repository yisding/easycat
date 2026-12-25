"""Checks on the environment variables, and on the network behind them."""

from __future__ import annotations

import os
from collections.abc import Iterable, Iterator

from easycat._internal.credentials import has_usable_credential, is_example_value
from easycat._provider_registry import (
    credential_env_vars,
    provider_env_vars,
    provider_probe_urls,
)
from easycat.cli.diagnose._results import CheckResult, Status, fix_for

_NETWORK_TIMEOUT_S = 2.0


def check_variable(variable: str, *, required: bool, name: str | None = None) -> CheckResult:
    """Say whether ``variable`` is set to something real. Its value is never printed."""
    value = os.getenv(variable, "")
    is_example = is_example_value(value)
    status: Status
    if has_usable_credential(value):
        status, detail = "ok", f"{variable} set"
    elif required or is_example:
        status = "fail"
        detail = f"{variable} is {'still the value of the example' if is_example else 'not set'}"
    else:
        status, detail = "skip", f"{variable} not set"
    is_key = variable in credential_env_vars().values()
    code = ("EASYCAT_E203" if is_key else "EASYCAT_E210") if status == "fail" else ""
    return CheckResult(
        name=name or variable,
        status=status,
        detail=detail,
        requirement="required" if required else "optional",
        code=code,
        fix=fix_for(code, var=variable) if code else "",
        field=variable,
    )


def check_provider_keys(only_provider: str | None = None) -> Iterator[CheckResult]:
    """Check the key of ``only_provider``, or see which providers have one."""
    if only_provider is not None:
        variable = provider_env_vars()[only_provider]
        yield check_variable(variable, required=True, name=f"env_{only_provider}")
        yield from check_reachability([variable], required=True)
        return
    keys = credential_env_vars()
    for provider, variable in keys.items():
        yield check_variable(variable, required=False, name=f"env_{provider}")
    if not any(has_usable_credential(os.getenv(variable)) for variable in keys.values()):
        yield CheckResult(
            name="env_any",
            status="skip",
            detail="no provider has a key, which is fine if yours do not need one",
            requirement="optional",
        )
    yield from check_reachability(keys.values(), required=False)


def check_reachability(variables: Iterable[str], *, required: bool) -> Iterator[CheckResult]:
    """Ask the provider behind each variable for an answer, if the variable is set.

    The request has no key in it. So any answer will do, also a refusal, and a key that does
    not work goes unnoticed.
    """
    import httpx

    wanted = set(variables)
    urls = provider_probe_urls()
    for provider, variable in credential_env_vars().items():
        url = urls.get(provider)
        if variable not in wanted or url is None or not has_usable_credential(os.getenv(variable)):
            continue
        status: Status
        try:
            response = httpx.head(url, timeout=_NETWORK_TIMEOUT_S, follow_redirects=True)
        except (httpx.HTTPError, httpx.InvalidURL, OSError) as error:
            status, code = "fail", "EASYCAT_E204"
            detail = f"{provider}: {type(error).__name__}"
            fix = f"Check network connectivity, DNS, and provider status. HEAD {url} failed."
        else:
            status, code, fix = "ok", "", ""
            detail = (
                f"{provider} network reachable (HTTP {response.status_code}); "
                "credential validity not checked"
            )
        yield CheckResult(
            name=f"reach_{provider}",
            status=status,
            detail=detail,
            requirement="required" if required else "optional",
            code=code,
            fix=fix,
            field=variable,
            probe="network",
        )
