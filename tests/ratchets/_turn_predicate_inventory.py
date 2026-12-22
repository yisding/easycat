"""Location-free inventory of synchronous turn-liveness predicates."""

from __future__ import annotations

import ast
from pathlib import Path

from tests.ratchets._ast_digest import ast_digest
from tests.ratchets._structural_sites import Candidate, Finding, scan_sites

TARGETS = frozenset(
    {
        "session/_stt_committer.py",
        "session/_tts_scheduler.py",
        "session/_turn_runner.py",
    }
)


def scan_turn_predicates(source_root: Path) -> list[Finding]:
    return scan_sites(source_root, _TurnPredicateVisitor, targets=TARGETS)


class _TurnPredicateVisitor(ast.NodeVisitor):
    def __init__(self, relative_path: str) -> None:
        self.relative_path = relative_path
        self.candidates: list[Candidate] = []
        self._scope: list[str] = []

    @property
    def qualname(self) -> str:
        return ".".join(self._scope) or "<module>"

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._visit_scope(node.name, node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_scope(node.name, node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_scope(node.name, node)

    def visit_Compare(self, node: ast.Compare) -> None:
        expression = ast.unparse(node)
        category = _compare_category(expression)
        if category is not None:
            self._record(category, expression, node)
        # Relevant comparison attributes are classified as one atomic site;
        # do not recurse and double-count their component reads.

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if node.attr == "is_cancelled":
            self._record("token_cancellation_predicate", ast.unparse(node), node)
        self.generic_visit(node)

    def _visit_scope(
        self,
        name: str,
        node: ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef,
    ) -> None:
        self._scope.append(name)
        self.generic_visit(node)
        self._scope.pop()

    def _record(self, category: str, construct: str, surrounding: ast.AST) -> None:
        ast_hash = ast_digest(surrounding)
        self.candidates.append(
            Candidate(
                category=category,
                path=self.relative_path,
                qualname=self.qualname,
                construct=construct,
                ast_hash=ast_hash,
                line=getattr(surrounding, "lineno", 0),
            )
        )


def _compare_category(expression: str) -> str | None:
    if "_preemptive_finalized_generation" in expression:
        return "phase_latch_predicate"
    if "_turn_manager.state" in expression:
        return "activity_state_predicate"
    if ".generation" in expression or "_turn.generation" in expression:
        return "identity_generation_predicate"
    if "_turn.current" in expression or "_current_turn()" in expression:
        return "identity_pointer_predicate"
    if "cancel_token" in expression or ".token" in expression:
        return "token_ownership_predicate"
    if "_no_turn" in expression or _is_optional_turn_comparison(expression):
        return "null_object_predicate"
    return None


def _is_optional_turn_comparison(expression: str) -> bool:
    return expression in {
        "turn is None",
        "turn is not None",
        "st.turn is None",
        "st.turn is not None",
    }
