"""The page, and the tables it shows."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from easycat.bundles.issues import build_issues
from easycat.bundles.turn_timeline import (
    extract_turn_transcripts,
    summarise_turns,
    turn_waterfall,
)
from easycat.debugger._route_group import RouteGroup
from easycat.debugger.records import _search_records
from easycat.journal.artifacts import is_artifact_ref
from easycat.journal.record_fields import record_stage

_STATIC_DIR = Path(__file__).parent / "static"


@dataclass(frozen=True, slots=True)
class _RecordsQuery:
    stage: str | None
    turn_id: str | None
    names: tuple[str, ...]
    from_seq: int | None
    to_seq: int | None
    search: str | None
    use_regex: bool
    errors_only: bool
    limit: int | None
    offset: int

    def matches(self, record: dict[str, Any]) -> bool:
        """Return whether the record passes all filters except the search."""
        return (
            (self.from_seq is None or record["sequence"] >= self.from_seq)
            and (self.to_seq is None or record["sequence"] <= self.to_seq)
            and (self.turn_id is None or record.get("turn_id") == self.turn_id)
            and (not self.names or record.get("name") in self.names)
            and (self.stage is None or record_stage(record) == self.stage)
            and (not self.errors_only or bool(record.get("error")))
        )


def _parse_records_query(params: Any, *, web: Any) -> _RecordsQuery:
    """Return the filters that a request names, or answer 400."""
    try:
        from_seq = int(params["from"]) if "from" in params else None
        to_seq = int(params["to"]) if "to" in params else None
        limit = int(params["limit"]) if "limit" in params else None
        offset = int(params["offset"]) if "offset" in params else 0
    except ValueError:
        raise web.HTTPBadRequest(text="from/to/limit/offset must be integers") from None

    if offset < 0 or (limit is not None and limit <= 0):
        raise web.HTTPBadRequest(text="invalid query parameters")

    return _RecordsQuery(
        stage=params.get("stage") or None,
        turn_id=params.get("turn") or None,
        names=tuple(name for name in params.getall("name", ()) if name),
        from_seq=from_seq,
        to_seq=to_seq,
        search=params.get("q") or None,
        use_regex=params.get("regex") == "1",
        errors_only=params.get("errors") == "1",
        limit=limit,
        offset=offset,
    )


class CoreRoutes(RouteGroup):
    def route_table(self) -> list[Any]:
        return [
            self.web.get("/", self.index),
            self.web.get("/api/manifest", self.manifest),
            self.web.get("/api/records", self.records),
            self.web.get("/api/turns", self.turns),
            self.web.get("/api/timeline", self.timeline),
            self.web.get("/api/transcript", self.transcript),
            self.web.get("/api/issues", self.issues),
            self.web.get("/api/artifact/{ref}", self.artifact),
            self.web.static("/static/", path=_STATIC_DIR),
        ]

    async def index(self, _request: Any) -> Any:
        return self.web.FileResponse(_STATIC_DIR / "index.html")

    async def manifest(self, _request: Any) -> Any:
        return self.web.json_response(self.source.manifest())

    async def records(self, request: Any) -> Any:
        query = _parse_records_query(request.query, web=self.web)
        matches = [record for record in self.source.records() if query.matches(record)]
        scan_truncated = False
        if query.search is not None:
            try:
                # A long journal takes a while.
                matches, scan_truncated = await asyncio.to_thread(
                    _search_records, matches, query=query.search, use_regex=query.use_regex
                )
            except ValueError:
                return self.web.Response(
                    status=400,
                    text="the search is too long, or its regular expression cannot be used",
                )
        end = None if query.limit is None else query.offset + query.limit
        return self.web.json_response(
            {
                "records": matches[query.offset : end],
                "total": len(matches),
                "scan_truncated": scan_truncated,
            }
        )

    async def turns(self, _request: Any) -> Any:
        return self.web.json_response({"turns": summarise_turns(self.source.records())})

    async def timeline(self, _request: Any) -> Any:
        return self.web.json_response({"timeline": turn_waterfall(self.source.records())})

    async def transcript(self, _request: Any) -> Any:
        return self.web.json_response(
            {"transcripts": extract_turn_transcripts(self.source.records())}
        )

    async def issues(self, _request: Any) -> Any:
        return self.web.json_response(
            build_issues(
                self.source.records(),
                artifact_resolver=self.source.artifact_for_analysis,
            )
        )

    async def artifact(self, request: Any) -> Any:
        ref = request.match_info["ref"]
        if not is_artifact_ref(ref):
            return self.web.Response(status=400, text="invalid artifact ref")
        blob = self.source.artifact(ref)
        if blob is None:
            return self.web.Response(status=404, text=f"artifact {ref} not found")
        return self.web.Response(body=blob, content_type="application/octet-stream")
