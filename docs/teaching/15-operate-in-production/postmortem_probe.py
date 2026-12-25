"""Chapter 15 — read a journal after its session has stopped.

It runs one text turn with an agent that repeats what it hears, and keeps a full SQLite
journal in a temporary directory. Then it compares the journal before the stop, after the
stop, and in a bundle that was exported after the stop. You need no API key.

    uv run python docs/teaching/15-operate-in-production/postmortem_probe.py
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from easycat import DebugConfig, RunBundle, VoiceApp
from easycat.testing import ScriptedAgent


async def probe(directory: Path) -> dict[str, object]:
    app = VoiceApp(
        ScriptedAgent(lambda text: text),
        debug=DebugConfig(level="full", data_dir=directory),
    )
    session = app.session("text")
    async with session:
        view = session.journal
        assert view is not None
        backend_before = type(view._journal).__name__
        append_before = hasattr(view, "append")
        response = await session.send_text("postmortem check")
        before = view.read()
        await session.stop()

    after = view.read()
    bundle_path = directory / "postmortem.bundle"
    session.export_debug_bundle(bundle_path)
    bundled = list(RunBundle.load(bundle_path).records())
    return {
        "response": response,
        "journal_view": {
            "type": type(view).__name__,
            "same_object_after_stop": view is session.journal,
            "append_exposed_before_stop": append_before,
            "append_exposed_after_stop": hasattr(view, "append"),
            "backend_before_stop": backend_before,
            "backend_after_stop": type(view._journal).__name__,
            "records_before_stop": len(before),
            "records_after_stop": len(after),
            "records_preserved": after[: len(before)] == before,
        },
        "bundle": {
            "exported_after_stop": bundle_path.is_file(),
            "record_count": len(bundled),
            "matches_postmortem_view": [record.get("name") for record in bundled]
            == [record.name for record in after],
        },
    }


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        print(json.dumps(asyncio.run(probe(Path(directory))), indent=2))
