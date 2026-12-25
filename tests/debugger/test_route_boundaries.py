"""Architecture contracts for debugger HTTP route groups."""

from __future__ import annotations

from types import SimpleNamespace

from easycat.debugger._core_routes import CoreRoutes
from easycat.debugger._sources import DebuggerSource


def test_core_route_group_owns_read_only_source_endpoints() -> None:
    web = SimpleNamespace(
        get=lambda path, _handler: ("GET", path),
        static=lambda prefix, **_kwargs: ("STATIC", prefix),
    )
    source = DebuggerSource(
        label="test",
        _records_fn=list,
        _progress_fn=lambda: (0, 0),
        _artifact_fn=lambda _ref: None,
        _manifest_fn=dict,
        _bundle_fn=None,
        _replay_fn=None,
        is_live=False,
    )

    routes = CoreRoutes(source, web=web).route_table()

    assert routes == [
        ("GET", "/"),
        ("GET", "/api/manifest"),
        ("GET", "/api/records"),
        ("GET", "/api/turns"),
        ("GET", "/api/timeline"),
        ("GET", "/api/transcript"),
        ("GET", "/api/issues"),
        ("GET", "/api/artifact/{ref}"),
        ("STATIC", "/static/"),
    ]
