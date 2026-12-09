"""``bearer-env:NAME`` must reject a NAME that ends in a newline.

``easycat.project.schema._ENV_NAME_RE`` is anchored with ``$``, and Python's
``$`` also matches *before* a trailing ``\\n``. ``parse_auth_reference`` therefore
accepts ``"bearer-env:EASYCAT_SERVE_TOKEN\\n"`` and stores ``env_var`` as
``"EASYCAT_SERVE_TOKEN\\n"``, a variable no shell can export. The documented
contract ("a malformed env-var name RAISES EASYCAT_E603") is broken: the
manifest validates, and the failure only appears at serve time as a misleading
EASYCAT_E604 ("points at an unset variable") even though the operator exported
``EASYCAT_SERVE_TOKEN``.

The strict-xfail cases document the bug; the controls pin behavior that is
already correct.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from easycat.errors import EasyCatError
from easycat.project import load_manifest, parse_manifest
from easycat.project.schema import parse_auth_reference

_BUG = (
    "_ENV_NAME_RE uses '$', which matches before a trailing newline, so a "
    "malformed bearer-env NAME passes validation instead of raising EASYCAT_E603"
)


def _server_auth_manifest(auth: str) -> dict[str, object]:
    return {
        "server": {"auth": auth},
        "voice": {"default": {"transport": "local"}},
    }


@pytest.mark.xfail(strict=True, reason=_BUG)
def test_parse_auth_reference_rejects_trailing_newline_name() -> None:
    with pytest.raises(EasyCatError) as exc_info:
        parse_auth_reference("bearer-env:EASYCAT_SERVE_TOKEN\n", field_name="[server] auth")
    assert exc_info.value.code == "EASYCAT_E603"


@pytest.mark.xfail(strict=True, reason=_BUG)
def test_server_auth_with_trailing_newline_name_is_rejected_at_parse_time() -> None:
    with pytest.raises(EasyCatError) as exc_info:
        parse_manifest(_server_auth_manifest("bearer-env:EASYCAT_SERVE_TOKEN\n"))
    assert exc_info.value.code == "EASYCAT_E603"


@pytest.mark.xfail(strict=True, reason=_BUG)
def test_voice_token_with_trailing_newline_name_is_rejected_at_parse_time() -> None:
    with pytest.raises(EasyCatError) as exc_info:
        parse_manifest(
            {
                "voice": {
                    "phone": {
                        "transport": "twilio",
                        "token": "bearer-env:TWILIO_STREAM_TOKEN\n",
                    }
                }
            }
        )
    assert exc_info.value.code == "EASYCAT_E603"


@pytest.mark.xfail(strict=True, reason=_BUG)
def test_toml_manifest_with_escaped_newline_in_auth_is_rejected(tmp_path: Path) -> None:
    # The same value reached through a real easycat.toml (TOML "\n" escape).
    path = tmp_path / "easycat.toml"
    path.write_text(
        '[server]\nauth = "bearer-env:EASYCAT_SERVE_TOKEN\\n"\n\n'
        '[voice.default]\ntransport = "local"\n',
        encoding="utf-8",
    )
    with pytest.raises(EasyCatError) as exc_info:
        load_manifest(path)
    assert exc_info.value.code == "EASYCAT_E603"


# ── controls (already pass) ────────────────────────────────────────────


def test_well_formed_reference_is_accepted() -> None:
    reference = parse_auth_reference("bearer-env:EASYCAT_SERVE_TOKEN", field_name="auth")
    assert reference.env_var == "EASYCAT_SERVE_TOKEN"


@pytest.mark.parametrize(
    "value",
    [
        "bearer-env:EASYCAT_SERVE_TOKEN\nX",  # newline in the middle
        "bearer-env:\nEASYCAT_SERVE_TOKEN",  # leading newline
        "bearer-env:EASYCAT_SERVE_TOKEN ",  # trailing space
    ],
)
def test_other_whitespace_in_name_is_already_rejected(value: str) -> None:
    with pytest.raises(EasyCatError) as exc_info:
        parse_auth_reference(value, field_name="auth")
    assert exc_info.value.code == "EASYCAT_E603"
