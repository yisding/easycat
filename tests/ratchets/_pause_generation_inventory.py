"""Location-free inventory of pause identity ownership and correlation."""

from __future__ import annotations

import ast
from pathlib import Path

from tests.ratchets._ast_digest import ast_digest
from tests.ratchets._structural_sites import Candidate, Finding, scan_sites

TARGETS = frozenset({"session/_stt_committer.py", "turn_manager.py"})


def scan_pause_generation(source_root: Path) -> list[Finding]:
    return scan_sites(source_root, _PauseGenerationVisitor, targets=TARGETS)


class _PauseGenerationVisitor(ast.NodeVisitor):
    def __init__(self, relative_path: str) -> None:
        self.relative_path = relative_path
        self.candidates: list[Candidate] = []
        self._scope: list[str] = []

    @property
    def qualname(self) -> str:
        return ".".join(self._scope) or "<module>"

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._scope.append(node.name)
        self.generic_visit(node)
        self._scope.pop()

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._visit_function(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._visit_function(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        for target in node.targets:
            self._record_assignment(target, node)
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._record_assignment(node.target, node)
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        if _expression_path(node.target) == "self._pause_generation":
            self._record("owner_write", "increment self._pause_generation", node)
        self.generic_visit(node)

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if isinstance(node.ctx, ast.Load):
            path = _expression_path(node)
            if path == "self._pause_generation":
                self._record("owner_read", path, node)
            elif path.endswith(".pause_generation"):
                self._record("api_read", path, node)
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        call_path = _expression_path(node.func)
        if call_path == "self._pause_epoch.bump":
            self._record("epoch_bump", "advance pause epoch", node)
        elif call_path == "self._pause_epoch.capture":
            self._record("owner_capture", "capture pause lease", node)
        elif isinstance(node.func, ast.Attribute) and node.func.attr == "capture_pause":
            self._record("api_capture", "capture pause through public seam", node)
        elif (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "guard"
            and _expression_path(node.func.value) == "pause"
        ):
            self._record("lease_guard", "guard exact pause lease", node)
        if (
            isinstance(node.func, ast.Attribute)
            and node.func.attr == "pop"
            and _expression_path(node.func.value)
            in {"self._pause_by_future", "self._pause_generation_by_future"}
        ):
            self._record("future_map_take", "pop future correlation", node)
        self.generic_visit(node)

    def visit_keyword(self, node: ast.keyword) -> None:
        if node.arg == "pause_generation":
            self._record("generation_handoff", "keyword pause_generation", node)
        elif node.arg == "pause":
            self._record("lease_handoff", "keyword pause lease", node)
        self.generic_visit(node)

    def _visit_function(self, node: ast.FunctionDef | ast.AsyncFunctionDef) -> None:
        self._scope.append(node.name)
        for argument in (*node.args.posonlyargs, *node.args.args, *node.args.kwonlyargs):
            if argument.arg == "pause_generation":
                self._record("generation_receiver", "parameter pause_generation", argument)
            elif argument.arg == "pause":
                self._record("lease_receiver", "parameter pause lease", argument)
        self.generic_visit(node)
        self._scope.pop()

    def _record_assignment(self, target: ast.AST, surrounding: ast.AST) -> None:
        path = _expression_path(target)
        if path == "self._pause_generation":
            self._record("owner_write", "assign self._pause_generation", surrounding)
        elif path == "self._pause_epoch":
            self._record("epoch_owner", "assign pause epoch", surrounding)
        elif path in {"self._pause_by_future", "self._pause_generation_by_future"}:
            self._record("future_map_owner", "assign future correlation map", surrounding)
        elif isinstance(target, ast.Subscript) and _expression_path(target.value) in {
            "self._pause_by_future",
            "self._pause_generation_by_future",
        }:
            self._record("future_map_write", "store future correlation", surrounding)

    def _record(self, category: str, construct: str, node: ast.AST) -> None:
        ast_hash = ast_digest(node)
        self.candidates.append(
            Candidate(
                category=category,
                path=self.relative_path,
                qualname=self.qualname,
                construct=construct,
                ast_hash=ast_hash,
                line=getattr(node, "lineno", 0),
            )
        )


def _expression_path(node: ast.AST) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        prefix = _expression_path(node.value)
        return f"{prefix}.{node.attr}" if prefix else node.attr
    return ast.unparse(node)
