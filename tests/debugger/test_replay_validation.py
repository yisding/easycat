"""Debugger replay request validation that does not require aiohttp."""

from __future__ import annotations

import pytest

from easycat.debugger._bundle_routes import BundleRoutes
from easycat.debugger._sources import DebuggerSource, _validated_replay_kwargs


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("from_sequence", "7"),
        ("from_sequence", True),
        ("to_sequence", []),
        ("stage_filter", "tts"),
        ("stage_filter", [{}]),
        ("stage_filter", ["unknown"]),
    ],
)
def test_replay_validation_rejects_invalid_values(name: str, value: object) -> None:
    with pytest.raises(ValueError, match=name):
        _validated_replay_kwargs({name: value})


def test_replay_validation_preserves_valid_values() -> None:
    payload = {"from_sequence": 3, "to_sequence": 9, "stage_filter": ["tts"]}
    assert _validated_replay_kwargs(payload) == {
        "from_sequence": 3,
        "to_sequence": 9,
        "stages": ["tts"],
    }


@pytest.mark.parametrize(
    ("name", "value"),
    [("from_sequence", []), ("stage_filter", {})],
)
async def test_replay_route_maps_invalid_controls_to_bad_request(name: str, value: object) -> None:
    class Web:
        @staticmethod
        def json_response(payload: object, *, status: int) -> tuple[int, object]:
            return status, payload

    class Request:
        async def json(self) -> dict[str, object]:
            return {name: value}

    source = DebuggerSource(
        label="test",
        _records_fn=list,
        _artifact_fn=lambda _ref: None,
        _manifest_fn=lambda: {"supports_replay": True},
    )
    routes = BundleRoutes(source, web=Web)

    status, payload = await routes.replay(Request())

    assert status == 400
    assert isinstance(payload, dict)
    assert payload["error_code"] == "BAD_REQUEST"
    assert name in str(payload["message"])
