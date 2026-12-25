"""Search in journal records, for the debugger page and ``easycat grep``."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from re import _parser as re_parser  # type: ignore[attr-defined]
from typing import Any

# The most records that one search reads. Callers say so when there are more.
_SEARCH_SCAN_LIMIT = 50000

_SEARCH_MAX_QUERY_LEN = 500


def _search_records(
    records: list[dict[str, Any]],
    *,
    query: str,
    use_regex: bool = False,
    errors_only: bool = False,
) -> tuple[list[dict[str, Any]], bool]:
    """Return copies of the records that contain *query*, and whether some were not searched.

    ``_match_fields`` of a copy names the fields that contain it. Upper and lower case are the
    same. A regular expression that does not compile, or that could take forever, is a
    ValueError.
    """
    if len(query) > _SEARCH_MAX_QUERY_LEN:
        raise ValueError("search query too long")
    if not query:
        return [], False
    found_in: Callable[[str], object]
    if use_regex:
        found_in = _compile_search_regex(query).search
    else:
        lower = query.lower()

        def found_in(text: str) -> bool:
            return lower in text.lower()

    matches = []
    for record in records[:_SEARCH_SCAN_LIMIT]:
        if errors_only and not record.get("error"):
            continue
        fields = [name for name, text in _texts(record).items() if found_in(text)]
        if fields:
            matches.append({**record, "_match_fields": fields})
    return matches, len(records) > _SEARCH_SCAN_LIMIT


def _texts(record: dict[str, Any]) -> dict[str, str]:
    """Return the text of each field that is searched."""
    error = record.get("error")
    if not isinstance(error, dict):
        error = {}
    return {
        "name": str(record.get("name") or ""),
        "turn_id": str(record.get("turn_id") or ""),
        "data": json.dumps(record.get("data") or {}, default=str),
        "error": "\n".join(
            str(error.get(key) or "") for key in ("type", "message", "traceback", "notes")
        ),
    }


# ── Regular expressions ──────────────────────────────────────────


def _compile_search_regex(query: str) -> re.Pattern[str]:
    try:
        parsed = re_parser.parse(query, 0)
        pattern = re.compile(query, re.IGNORECASE)
    except re.error as exc:
        raise ValueError("invalid regex") from exc
    if _regex_tree_has_unsafe_backtracking(parsed.data):
        raise ValueError("unsafe regex")
    return pattern


_REGEX_REPEAT_OPS = frozenset({"MAX_REPEAT", "MIN_REPEAT", "POSSESSIVE_REPEAT"})
_REGEX_FIXED_WIDTH_OPS = frozenset({"LITERAL", "NOT_LITERAL", "IN", "ANY"})
# Category pairs that can never match the same character, so two adjacent
# repeats over them have exactly one way to split any input.
_REGEX_DISJOINT_CATEGORIES = frozenset(
    {
        frozenset({"CATEGORY_SPACE", "CATEGORY_DIGIT"}),
        frozenset({"CATEGORY_SPACE", "CATEGORY_WORD"}),
    }
)


class _RepeatScope:
    """Repeat bookkeeping for one sibling sequence of regex tokens."""

    __slots__ = ("consumed", "leading_open", "optional_repeats", "pending_required")

    def __init__(self) -> None:
        self.optional_repeats = 0
        # The category of the last repeat like ``a+`` that no fixed token has separated from
        # what follows: ``""`` when it is not a known one, ``None`` without such a repeat.
        self.pending_required: str | None = None
        # Whether a token that always takes a character was seen, and whether a repeat like
        # ``a+`` came before the first of them. Then it can share input with what precedes.
        self.consumed = False
        self.leading_open = False

    def mandatory(self) -> None:
        self.pending_required = None
        self.consumed = True


def _regex_min_width(tokens: Any) -> int:
    try:
        return int(tokens.getwidth()[0])
    except (AttributeError, TypeError, ValueError):
        return 0


def _regex_repeat_category(child: Any) -> str:
    """Return the lone character category a repeat's body matches, else ``""``."""
    if len(child) != 1:
        return ""
    op, arg = child[0]
    if str(op) != "IN" or len(arg) != 1 or str(arg[0][0]) != "CATEGORY":
        return ""
    return str(arg[0][1])


def _regex_repeat_is_unsafe(
    min_repeat: int, max_repeat: int, child: Any, scope: _RepeatScope
) -> bool:
    """Record one top-level repeat in *scope*; true when it makes the sequence unsafe."""
    if min_repeat == max_repeat:
        # An empty body (``(?:){1}``) consumes nothing and separates nothing.
        if min_repeat and _regex_min_width(child) >= 1:
            scope.mandatory()
        return False
    if min_repeat == 0:
        scope.optional_repeats += 1
        return scope.optional_repeats > 1
    category = _regex_repeat_category(child)
    previous = scope.pending_required
    scope.pending_required = category
    if not scope.consumed:
        scope.leading_open = True
    scope.consumed = True
    if previous is None:
        return False
    return frozenset({previous, category}) not in _REGEX_DISJOINT_CATEGORIES


def _regex_branch_is_unsafe(branches: Any, scope: _RepeatScope, *, inside_repeat: bool) -> bool:
    """Check each alternative, and what it means for the tokens around the alternation.

    One like ``(?:a+|b+)`` starts and ends with a repeat, so it does not separate the repeats
    on its two sides.
    """
    leading = trailing = False
    for branch in branches:
        sub = _RepeatScope()
        if _regex_tree_has_unsafe_backtracking(branch, inside_repeat=inside_repeat, scope=sub):
            return True
        leading = leading or sub.leading_open
        trailing = trailing or sub.pending_required is not None
    if leading:
        if scope.pending_required is not None:
            return True
        if not scope.consumed:
            scope.leading_open = True
    if all(_regex_min_width(branch) >= 1 for branch in branches):
        scope.mandatory()
    if trailing:
        scope.pending_required = ""
    return False


def _regex_tree_has_unsafe_backtracking(
    tokens: Any,
    *,
    inside_repeat: bool = False,
    repeated_token: bool = False,
    scope: _RepeatScope | None = None,
) -> bool:
    """Return whether Python's ``re`` could need exponential time for these tokens.

    Refused are repeats in a repeat, repeated alternations, backreferences, lookarounds, and
    in one sequence:

    * two optional repeats, such as ``a?a?``: the engine tries each with and without a match;
    * two repeats like ``a+a+`` with no fixed token between them: it tries every way to share
      the input. ``\\w+\\s+\\w+`` is fine, because a character fits only one of the two.

    A group belongs to the sequence it is in, so it gets the same *scope*.
    """
    if scope is None:
        scope = _RepeatScope()
    for op, arg in tokens:
        op_name = str(op)
        if op_name in {"GROUPREF", "GROUPREF_EXISTS", "ASSERT", "ASSERT_NOT"}:
            return True
        if op_name in _REGEX_FIXED_WIDTH_OPS:
            scope.mandatory()
        elif op_name == "BRANCH":
            _none, branches = arg
            if repeated_token:
                return True
            if _regex_branch_is_unsafe(branches, scope, inside_repeat=inside_repeat):
                return True
        elif op_name in _REGEX_REPEAT_OPS:
            min_repeat, max_repeat, child = arg
            if inside_repeat or _regex_repeat_is_unsafe(min_repeat, max_repeat, child, scope):
                return True
            if _regex_tree_has_unsafe_backtracking(child, inside_repeat=True, repeated_token=True):
                return True
        elif op_name == "SUBPATTERN" and _regex_tree_has_unsafe_backtracking(
            arg[-1],
            inside_repeat=inside_repeat,
            repeated_token=repeated_token,
            scope=scope,
        ):
            return True
    return False
