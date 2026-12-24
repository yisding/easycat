"""Replay, export, and annotation of the inspected bundle or session."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from easycat.bundles.annotations import (
    Annotation,
    AnnotationError,
    load_annotations,
    save_annotation,
)
from easycat.bundles.turn_timeline import summarise_turns
from easycat.debugger._route_group import RouteGroup
from easycat.debugger._sources import _safe_turn_id, _safe_unlink, _validated_replay_kwargs

logger = logging.getLogger(__name__)

_REPLAY_KEYS = frozenset({"from_sequence", "to_sequence", "stage_filter"})


class BundleRoutes(RouteGroup):
    def route_table(self) -> list[Any]:
        return [
            self.web.post("/api/replay", self.replay),
            self.web.post("/api/export", self.export),
            self.web.post("/api/annotate", self.annotate),
            self.web.get("/api/annotations", self.annotations),
        ]

    async def replay(self, request: Any) -> Any:
        if not self.source.manifest().get("supports_replay"):
            return self.web.Response(status=405, text="this source does not support replay")
        try:
            payload = await request.json()
        except (RecursionError, ValueError):
            return self.web.Response(status=400, text="body must be JSON")
        if not isinstance(payload, dict):
            return self.web.Response(status=400, text="body must be a JSON object")
        unknown = set(payload) - _REPLAY_KEYS
        if unknown:
            return self.web.json_response(
                {"error": f"unknown keys: {sorted(unknown)}"}, status=400
            )
        try:
            validated = _validated_replay_kwargs(payload)
        except ValueError as exc:
            return self._bad_request(str(exc))
        # Reading a large bundle takes a while: keep it off the event loop.
        result = await asyncio.to_thread(self.source.replay, **validated)
        return self.web.json_response(result)

    async def export(self, request: Any) -> Any:
        if not self.source.manifest().get("supports_export"):
            return self.web.Response(status=405, text="export only supported for live sessions")
        # ``?turn=<id>`` writes a single-turn replayable slice (the SPA
        # "Save as test case" button); no turn writes the whole session.
        raw_turn = request.query.get("turn")
        download_name = "session.zip"
        if raw_turn is not None:
            try:
                turn_id = _safe_turn_id(raw_turn)
            except ValueError as exc:
                return self._bad_request(str(exc))
            if not self.source.can_export_turn:
                return self.web.Response(status=503, text="no turn-export function bound")
            try:
                tmp_path = self.source.export_turn(turn_id)
            except ValueError:
                return self.web.Response(status=404, text="no records for that turn")
            except Exception:
                logger.exception("Turn export failed")
                return self.web.Response(status=500, text="export failed")
            download_name = f"turn-{turn_id}.zip"
        else:
            if not self.source.can_export:
                return self.web.Response(status=503, text="no export function bound")
            try:
                tmp_path = self.source.export()
            except Exception:
                # Detail is logged server-side; don't leak exception text to the
                # client (CodeQL py/stack-trace-exposure).
                logger.exception("Export failed")
                return self.web.Response(status=500, text="export failed")
        if tmp_path is None:
            return self.web.Response(status=409, text="session has no journal to export")
        # FileResponse streams the bundle without loading it into memory.
        # The temp file is cleaned up by a delayed callback below.
        response = self.web.FileResponse(
            tmp_path,
            headers={
                "Content-Type": "application/zip",
                "Content-Disposition": f"attachment; filename={download_name}",
            },
        )
        # Schedule cleanup once aiohttp has finished sending.
        loop = asyncio.get_running_loop()
        loop.call_later(60.0, _safe_unlink, tmp_path)
        return response

    async def annotations(self, _request: Any) -> Any:
        """Return the per-turn verdict sidecar map for a bundle source.

        Bundle-only — live sessions carry no on-disk sidecar.  A missing or
        corrupt sidecar yields an empty map (``load_annotations`` tolerates
        both) so the SPA always gets a well-formed response.
        """
        annotate_path = self.source._annotate_path
        if annotate_path is None:
            return self.web.Response(
                status=405, text="annotations only supported for bundle sources"
            )
        return self.web.json_response({"annotations": load_annotations(annotate_path)})

    async def annotate(self, request: Any) -> Any:
        """Persist a per-turn pass/fail verdict into the bundle's sidecar.

        Bundle-only; the journal and the bundle ZIP on disk are never
        touched.  ``origin_guard`` already enforces JSON content-type and a
        present, safe Origin on this POST, so we only validate the payload.
        """
        annotate_path = self.source._annotate_path
        if annotate_path is None:
            return self.web.Response(status=405, text="annotate only supported for bundle sources")
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - malformed body → 400, never 500
            return self._bad_request("request body must be JSON")
        if not isinstance(body, dict):
            return self._bad_request("request body must be a JSON object")
        try:
            turn_id = _safe_turn_id(str(body.get("turn_id", "")))
        except ValueError as exc:
            return self._bad_request(str(exc))
        allowed_turn_ids = {
            turn["turn_id"]
            for turn in summarise_turns(self.source.records())
            if isinstance(turn.get("turn_id"), str)
        }
        if turn_id not in allowed_turn_ids:
            return self._bad_request(f"turn_id does not exist in bundle: {turn_id!r}")
        try:
            annotation = Annotation(
                turn_id=turn_id,
                passed=body.get("passed"),
                failure_type=body.get("failure_type"),
                score=body.get("score"),
                notes=str(body.get("notes") or ""),
            )
        except AnnotationError as exc:
            return self._bad_request(str(exc))
        try:
            record = save_annotation(annotate_path, annotation, allowed_turn_ids=allowed_turn_ids)
        except AnnotationError as exc:
            return self._bad_request(str(exc))
        except OSError:
            logger.exception("Annotation write failed")
            return self.web.Response(status=500, text="annotation write failed")
        return self.web.json_response({"turn_id": turn_id, "annotation": record})
