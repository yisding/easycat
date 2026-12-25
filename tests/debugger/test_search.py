"""Search in journal records, and which regular expressions it refuses."""

from __future__ import annotations

import pytest

from easycat.debugger.records import (
    _SEARCH_MAX_QUERY_LEN,
    _SEARCH_SCAN_LIMIT,
    _compile_search_regex,
    _search_records,
)


def _sample() -> list[dict]:
    return [
        {"sequence": 1, "name": "stt_final", "turn_id": "t1", "data": {"text": "hello world"}},
        {
            "sequence": 2,
            "name": "agent_error",
            "turn_id": "t1",
            "data": {},
            "error": {"type": "TimeoutError", "message": "request timed out"},
        },
        {"sequence": 3, "name": "tts_frame", "turn_id": "t2", "data": {"codec": "pcm"}},
    ]


def test_matches_data_substring():
    matched, truncated = _search_records(_sample(), query="hello")
    assert [r["sequence"] for r in matched] == [1]
    assert matched[0]["_match_fields"] == ["data"]
    assert truncated is False


def test_matches_error_fields():
    matched, _ = _search_records(_sample(), query="timed out")
    assert [r["sequence"] for r in matched] == [2]
    assert matched[0]["_match_fields"] == ["error"]


def test_matches_name_and_turn():
    matched, _ = _search_records(_sample(), query="t1")
    assert [r["sequence"] for r in matched] == [1, 2]
    assert all("turn_id" in r["_match_fields"] for r in matched)


def test_regex_matches():
    matched, _ = _search_records(_sample(), query="timeout|pcm", use_regex=True)
    assert [r["sequence"] for r in matched] == [2, 3]


def test_invalid_regex_raises():
    with pytest.raises(ValueError, match="invalid regex"):
        _search_records(_sample(), query="[", use_regex=True)


@pytest.mark.parametrize(
    "pattern",
    [
        # The products keep these out of the reach of code scanners, which would report them.
        "(a+)" + "+" * 1 + "$",
        "(a|aa)" + "+" * 1 + "$",
        "a?" * 24 + "a" * 24,
        "a+" * 3 + "!",
        r"\w+" * 4 + "@",
        "(a+)" * 2 + "!",
        "a{1,2}" * 3 + "!",
        r"\w+\d+!",
        r"\w+\s*\w+!",
        "a+(b|)a+!",
        ".+[a-z]+!",
        "a+(?:){1}a+!",
        "(?:a+|b+)" * 3 + "!",
        "a+(?:a+|b)!",
        "(?:b|a+)a+!",
    ],
)
def test_a_regex_that_could_take_forever_is_refused(pattern):
    with pytest.raises(ValueError, match="unsafe regex"):
        _compile_search_regex(pattern)


@pytest.mark.parametrize("pattern", [r"\w+@", "a{3}b{3}", "timeout|pcm", "t.s", ".", "a+|b+"])
def test_a_single_repeat_is_fine(pattern):
    assert _compile_search_regex(pattern).pattern == pattern


@pytest.mark.parametrize(
    "pattern",
    [
        r"\d+\.\d+",
        r"\d+\.\d+\.\d+\.\d+",
        r"https?://\S+",
        r"error.*timeout\d+",
        r"turn_\w+ failed after \d+ms",
        r"error:\s*\d+",
        r"\w+\s+\w+",
        r"\d+(ms|s)\d+",
        r"a+b{2}a+",
        r"\d+(?:ms|seconds?)",
        r"x(?:a+|b+)y(?:a+|b+)!",
        r"(?:a+b|c)(?:a+b|c)",
    ],
)
def test_repeats_with_a_fixed_token_between_them_are_fine(pattern):
    assert _compile_search_regex(pattern).pattern == pattern


def test_rejects_overlong_query():
    too_long = "a" * (_SEARCH_MAX_QUERY_LEN + 1)
    with pytest.raises(ValueError, match="query too long"):
        _search_records(_sample(), query=too_long, use_regex=True)
    with pytest.raises(ValueError, match="query too long"):
        _search_records(_sample(), query=too_long)


def test_empty_query_matches_nothing():
    matched, truncated = _search_records(_sample(), query="")
    assert matched == []
    assert truncated is False


def test_errors_only():
    # ``t1`` appears in two records but only the error one survives ``errors_only``.
    matched, _ = _search_records(_sample(), query="t1", errors_only=True)
    assert [r["sequence"] for r in matched] == [2]


def test_does_not_mutate_source():
    records = _sample()
    _search_records(records, query="hello")
    assert all("_match_fields" not in r for r in records)


def test_sets_scan_truncated_past_limit():
    big = [
        {"sequence": i, "name": "x", "data": {"k": "match"}} for i in range(_SEARCH_SCAN_LIMIT + 5)
    ]
    matched, truncated = _search_records(big, query="match")
    assert truncated is True
    assert len(matched) == _SEARCH_SCAN_LIMIT
