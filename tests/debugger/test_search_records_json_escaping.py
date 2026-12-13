"""Journal full-text search must match the text a record holds, not its JSON escaping.

``_search_records`` (the debugger search box and ``easycat journal grep``)
builds each record's haystack with ``json.dumps(record["data"])``. The default
``ensure_ascii=True`` turns ``José`` into ``Jos\\u00e9``, and JSON string escaping
(whatever ``ensure_ascii`` is) turns ``"`` into ``\\"``, ``\\`` into ``\\\\`` and a
newline into ``\\n``. A query for text that is visibly in the record therefore
finds nothing: any query containing a non-ASCII character, quote, backslash or
newline in record data returns zero matches.

The ``xfail(strict=True)`` cases document the bug; they start passing (and so
fail the suite) once the haystack is built from unescaped text.
"""

from __future__ import annotations

import pytest

from easycat.debugger._records import _search_records

_NON_ASCII_BUG = (
    "_search_records matches against json.dumps(data) with ensure_ascii=True, so "
    "non-ASCII text in data is \\uXXXX-escaped in the haystack"
)
_JSON_ESCAPE_BUG = (
    "_search_records matches against json.dumps(data), whose string escaping turns "
    'quotes, backslashes and newlines in data into \\", \\\\ and \\n'
)


def _records() -> list[dict]:
    return [
        {
            "sequence": 1,
            "name": "stt_final",
            "turn_id": "t1",
            "data": {"text": "Hola, me llamo José Muñoz"},
        },
        {"sequence": 2, "name": "stt_final", "turn_id": "t2", "data": {"text": "我想订一张票"}},
        {"sequence": 3, "name": "agent_response", "turn_id": "t3", "data": {"text": "Grüße 👋"}},
        {
            "sequence": 4,
            "name": "agent_response",
            "turn_id": "t4",
            "data": {"text": 'She said "hello" and left'},
        },
        {
            "sequence": 5,
            "name": "tool_call",
            "turn_id": "t5",
            "data": {"arguments": {"path": "C:\\Users\\caller"}},
        },
        {"sequence": 6, "name": "tts_frame", "turn_id": "t6", "data": {"codec": "pcm"}},
    ]


@pytest.mark.xfail(strict=True, reason=_NON_ASCII_BUG)
@pytest.mark.parametrize("use_regex", [False, True], ids=["substring", "regex"])
@pytest.mark.parametrize(
    ("query", "sequence"),
    [
        ("José", 1),
        ("muñoz", 1),
        ("订一张票", 2),
        ("Grüße", 3),
        ("👋", 3),
    ],
)
def test_search_records_matches_non_ascii_data(query: str, sequence: int, use_regex: bool) -> None:
    matched, _ = _search_records(_records(), query=query, use_regex=use_regex)
    assert [r["sequence"] for r in matched] == [sequence]
    assert matched[0]["_match_fields"] == ["data"]


@pytest.mark.xfail(strict=True, reason=_JSON_ESCAPE_BUG)
@pytest.mark.parametrize(
    ("query", "sequence"),
    [
        ('said "hello"', 4),
        ("C:\\Users", 5),
    ],
    ids=["double-quote", "backslash"],
)
def test_search_records_matches_quotes_and_backslashes_in_data(query: str, sequence: int) -> None:
    matched, _ = _search_records(_records(), query=query)
    assert [r["sequence"] for r in matched] == [sequence]


@pytest.mark.xfail(strict=True, reason=_JSON_ESCAPE_BUG)
def test_search_records_regex_sees_real_newlines_in_data() -> None:
    records = [{"sequence": 1, "name": "agent_response", "data": {"text": "line one\nline two"}}]
    matched, _ = _search_records(records, query="one\\nline", use_regex=True)
    assert [r["sequence"] for r in matched] == [1]


# Controls that pass today: the same records are found by ASCII-only queries,
# and non-ASCII text outside ``data`` (error fields are joined with ``str``,
# not ``json.dumps``) is already searchable.


@pytest.mark.parametrize(
    ("query", "sequence"),
    [("llamo", 1), ("hello", 4), ("Users", 5), ("pcm", 6)],
)
def test_search_records_matches_ascii_data(query: str, sequence: int) -> None:
    matched, _ = _search_records(_records(), query=query)
    assert [r["sequence"] for r in matched] == [sequence]


def test_search_records_matches_non_ascii_error_message() -> None:
    records = [
        {
            "sequence": 1,
            "name": "agent_failed",
            "data": {},
            "error": {"type": "ToolError", "message": "no se encontró la reserva"},
        }
    ]
    matched, _ = _search_records(records, query="encontró")
    assert [r["sequence"] for r in matched] == [1]
    assert matched[0]["_match_fields"] == ["error"]
