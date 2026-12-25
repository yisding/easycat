"""The debugger page and its scripts, checked without a server or a browser."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from easycat.bundles.annotations import FAILURE_TYPES
from easycat.bundles.replay import STAGE_NAMES
from easycat.bundles.turn_timeline import turn_waterfall

_STATIC = Path(__file__).resolve().parents[2] / "src/easycat/debugger/static"
_PAGE = (_STATIC / "index.html").read_text(encoding="utf-8")


def _js_block(start: str, end: str) -> str:
    begin = _PAGE.index(start)
    return _PAGE[begin : _PAGE.index(end, begin) + len(end)]


@pytest.mark.parametrize("name", ["index.html", "aec.js", "waveform.js"])
def test_untrusted_bundle_text_never_becomes_markup(name: str) -> None:
    text = (_STATIC / name).read_text(encoding="utf-8")

    for forbidden in (".innerHTML", ".outerHTML", ".insertAdjacentHTML"):
        assert forbidden not in text


def test_every_tab_has_a_view_and_a_loader() -> None:
    tabs = set(re.findall(r'data-tab="(\w+)"', _PAGE))
    loaders = _js_block("const TAB_LOADERS = new Map(", "\n}));")
    loaded = set(re.findall(r"^  (\w+): ", loaders, re.MULTILINE))

    assert "overview" in tabs
    assert tabs == loaded
    assert tabs == set(re.findall(r'<section id="(\w+)-view"', _PAGE))


def test_page_loads_the_scripts_that_define_its_two_namespaces() -> None:
    loaded = re.findall(r'<script src="/static/([\w.]+)">', _PAGE)

    assert sorted(loaded) == ["aec.js", "waveform.js"]
    for name, namespace in (("aec.js", "EasyCatAec"), ("waveform.js", "EasyCatWaveform")):
        assert f"window.{namespace}" in _PAGE
        assert namespace in (_STATIC / name).read_text(encoding="utf-8")


def test_page_lists_match_python() -> None:
    failures = _js_block("const ANNOTATION_FAILURE_TYPES = [", "];")
    replay = _js_block("const REPLAY_STAGE_NAMES = [", "];")
    pipeline = _js_block("const PIPELINE_STAGES = [", "\n];")

    assert re.findall(r'"(\w+)"', failures) == list(FAILURE_TYPES)
    assert set(re.findall(r'"(\w+)"', replay)) == set(STAGE_NAMES)
    assert set(re.findall(r'id: "(\w+)"', pipeline)) == set(STAGE_NAMES)


def test_every_milestone_on_the_page_exists() -> None:
    [turn] = turn_waterfall([{"turn_id": "t1", "timing": {"wall_ns": 1}}])
    shown = set(re.findall(r"\w+_to_\w+_ms", _PAGE))

    assert len(shown) == 5
    assert shown <= set(turn["milestones"])


def test_the_page_follows_only_a_running_session() -> None:
    """A recording has no feed. To ask again and again would load every table each time."""
    assert re.findall(r"^ *(.*)\bconnectWS\(\);", _PAGE, re.MULTILINE) == [
        'if (document.visibilityState === "visible") ',
        "if (state.manifest.is_live) ",
    ]


def test_live_sessions_get_no_annotation_controls() -> None:
    # Once around loading the verdicts, once around drawing the controls.
    assert _PAGE.count("if (state.manifest && state.manifest.supports_annotate) {") == 2


def _call(function: str, values: list[str]) -> list[str]:
    node = shutil.which("node")
    if node is None:
        pytest.skip("node is not installed")
    script = (
        _js_block(f"function {function}(", "\n}\n")
        + f"process.stdout.write(JSON.stringify({json.dumps(values)}.map({function})));"
    )
    proc = subprocess.run(
        [node, "-e", script], capture_output=True, text=True, check=True, timeout=30
    )
    return json.loads(proc.stdout)


def test_untrusted_urls_stay_on_this_origin_or_a_safe_scheme() -> None:
    refused = [
        "//evil.test/x",
        " \t//evil.test/x",
        "javascript:alert(1)",
        "JavaScript:alert(1)",
        "vbscript:x",
        "file:///etc/passwd",
        "data:text/html,<script>",
        "mailto:a@evil.test",
        "",
    ]
    kept = [
        "/api/audio/1",
        "#turn",
        "?turn=1",
        "https://host.test/a",
        "blob:x",
        "data:audio/wav,x",
    ]

    assert _call("_sanitiseUrl", refused) == [""] * len(refused)
    assert _call("_sanitiseUrl", kept) == kept


def test_copied_replay_command_quotes_untrusted_names() -> None:
    assert _call("_shellQuoteArg", ["a b", "$(id)", "it's"]) == ["'a b'", "'$(id)'", "'it'\\''s'"]
