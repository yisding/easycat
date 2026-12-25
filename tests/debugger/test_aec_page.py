"""The turn states that ``aec.js`` draws in the debugger's AEC view."""

from __future__ import annotations

import json
import pathlib
import shutil
import subprocess

import pytest

from easycat.debugger._sources import _run_bundle_source

from ._server_helpers import crash_dump_bundle, debugger_client

_AEC_JS = (
    pathlib.Path(__file__).resolve().parent.parent.parent / "src/easycat/debugger/static/aec.js"
)

# Loads aec.js in a bare Node VM with a minimal ``el()`` stub and prints the
# swimlane's span geometry as JSON.  stdin: {"records": [...], "wall_ms": N}.
_SWIMLANE_NODE_SCRIPT = r"""
const fs = require("fs");
const vm = require("vm");
const input = JSON.parse(fs.readFileSync(0, "utf8"));
function el(tag, attrs, ...kids) {
  return { tag, attrs: attrs || {}, kids, children: [],
           appendChild(c) { this.children.push(c); return c; } };
}
const ctx = { el };
ctx.window = ctx;
vm.createContext(ctx);
vm.runInContext(fs.readFileSync(process.argv[1], "utf8"), ctx);
const aec = ctx.EasyCatAec;
const lane = aec._swimlane(input.records, input.wall_ms, input.width);
const track = lane.children[1];
const spans = track.children.map((s) => {
  const m = /left:([\d.]+)px; width:([\d.]+)px/.exec(s.attrs.style);
  return { to: s.kids[0], left: Number(m[1]), width: Number(m[2]) };
});
const mono = input.records.map((r) => aec._recordMonoNs(r));
const damaged = [{ timing: { mono_ns: true } }, { timing: "bad" }, {}, null].map((r) =>
  aec._recordMonoNs(r));
process.stdout.write(JSON.stringify({ spans, mono, damaged }));
"""


def _run_swimlane(records, *, wall_ms, width=1000):
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    proc = subprocess.run(
        [node, "-e", _SWIMLANE_NODE_SCRIPT, str(_AEC_JS)],
        input=json.dumps({"records": records, "wall_ms": wall_ms, "width": width}),
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )
    return json.loads(proc.stdout)


async def test_aec_js_draws_the_turn_states_of_a_crash_dump(tmp_path):
    pytest.importorskip("aiohttp")
    bundle = crash_dump_bundle(
        tmp_path,
        [
            (1, "turn_state_changed", 1_000_000_000, {"to": "user_speaking"}, None),
            (2, "turn_state_changed", 1_500_000_000, {"to": "bot_speaking"}, None),
        ],
        {},
    )
    async with debugger_client(_run_bundle_source(bundle, label="journal.sqlite")) as client:
        resp = await client.get("/api/records?turn=t1&name=turn_state_changed&limit=500")
        assert resp.status == 200
        records = (await resp.json())["records"]

    out = _run_swimlane(records, wall_ms=1000, width=1000)

    assert out["mono"] == [1_000_000_000, 1_500_000_000]
    assert out["spans"] == [
        {"to": "user_speaking", "left": 0, "width": 500},
        {"to": "bot_speaking", "left": 500, "width": 500},
    ]
    assert out["damaged"] == [0, 0, 0, 0]
