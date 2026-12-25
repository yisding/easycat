"""Replay, export and the verdicts of a reviewer."""

from __future__ import annotations

import asyncio
import logging
import tempfile
from pathlib import Path
from typing import Any

from easycat.bundles.annotations import (
    Annotation,
    AnnotationError,
    load_annotations,
    save_annotation,
)
from easycat.bundles.replay import STAGE_NAMES
from easycat.bundles.turn_timeline import summarise_turns
from easycat.debugger._route_group import RouteGroup, is_turn_id

logger = logging.getLogger(__name__)


class BundleRoutes(RouteGroup):
    def route_table(self) -> list[Any]:
        return [
            self.web.post("/api/replay", self.replay),
            self.web.post("/api/export", self.export),
            self.web.post("/api/annotate", self.annotate),
            self.web.get("/api/annotations", self.annotations),
        ]

    async def replay(self, request: Any) -> Any:
        if not self.source.manifest()["supports_replay"]:
            return self.web.Response(status=405, text="only a recording can be replayed")
        try:
            options = replay_options(await self._json_object(request))
        except ValueError as exc:
            return self._bad_request(str(exc))
        # A long recording takes a while.
        return self.web.json_response(await asyncio.to_thread(self.source.replay, **options))

    async def export(self, request: Any) -> Any:
        """Send a bundle of everything, or of the turn in ``?turn=``."""
        if not self.source.manifest()["supports_export"]:
            return self.web.Response(status=409, text="there is no journal to export")
        turn_id = request.query.get("turn")
        if turn_id is not None and not is_turn_id(turn_id):
            return self._bad_request("invalid turn_id")
        # A bundle has what people said, so it leaves the disk as soon as it is sent.
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder, "bundle.zip")
            try:
                await asyncio.to_thread(self.source.export, path, turn_id)
            except ValueError as exc:
                return self._error("NOT_FOUND", str(exc), status=404)
            except Exception:
                logger.exception("Export failed")
                return self.web.Response(status=500, text="export failed")
            name = f"turn-{turn_id}.zip" if turn_id else "session.zip"
            return await self._send_file(request, path, name)

    async def _send_file(self, request: Any, path: Path, name: str) -> Any:
        response = self.web.StreamResponse(
            headers={
                "Content-Type": "application/zip",
                "Content-Disposition": f"attachment; filename={name}",
            }
        )
        await response.prepare(request)
        with path.open("rb") as file:
            while part := await asyncio.to_thread(file.read, 256 * 1024):
                await response.write(part)
        await response.write_eof()
        return response

    async def annotations(self, _request: Any) -> Any:
        """Send the verdict of each turn that has one."""
        path = self.source.annotate_path
        if path is None:
            return self.web.Response(status=405, text="only a bundle file has annotations")
        return self.web.json_response({"annotations": load_annotations(path)})

    async def annotate(self, request: Any) -> Any:
        """Save a verdict about a turn next to the bundle, which itself does not change."""
        path = self.source.annotate_path
        if path is None:
            return self.web.Response(status=405, text="only a bundle file has annotations")
        body = await self._json_object(request)
        turns = {turn["turn_id"] for turn in summarise_turns(self.source.records())}
        try:
            annotation = Annotation(
                turn_id=str(body.get("turn_id", "")),
                passed=body.get("passed"),
                failure_type=body.get("failure_type"),
                score=body.get("score"),
                notes=str(body.get("notes") or ""),
            )
            record = save_annotation(path, annotation, allowed_turn_ids=turns)
        except AnnotationError as exc:
            return self._bad_request(str(exc))
        except OSError:
            logger.exception("Could not save the annotation")
            return self.web.Response(status=500, text="annotation write failed")
        return self.web.json_response({"turn_id": annotation.turn_id, "annotation": record})


def replay_options(body: dict[str, Any]) -> dict[str, Any]:
    """Return the options of :meth:`RunBundle.replay` that a request names, or raise ValueError."""
    options: dict[str, Any] = {}
    for name, value in body.items():
        if name in ("from_sequence", "to_sequence"):
            if value is not None and type(value) is not int:
                raise ValueError(f"{name} must be an integer")
            options[name] = value
        elif name == "stage_filter":
            if not isinstance(value, list) or not all(isinstance(stage, str) for stage in value):
                raise ValueError("stage_filter must be a list of strings")
            if unknown := sorted(set(value) - STAGE_NAMES):
                raise ValueError(f"unknown stage(s) in stage_filter: {unknown}")
            options["stages"] = value
        else:
            raise ValueError(f"unknown key: {name!r}")
    return options
