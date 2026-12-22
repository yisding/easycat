"""Location-free inventory of production listener bind capabilities."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from tests.ratchets._ast_digest import ast_digest
from tests.ratchets._structural_sites import Candidate, Finding, scan_sites

CLASSIFICATIONS = frozenset(
    {
        "authorized_capability",
        "generated_template",
        "guarded_embedding",
        "loopback_probe",
        "pending_migration",
    }
)

_WEBSOCKET_SERVE_APIS = frozenset(
    {
        "websockets.serve",
        "websockets.asyncio.server.serve",
        "websockets.legacy.server.serve",
    }
)


def scan_bind_sites(source_root: Path) -> list[Finding]:
    """Inventory socket-opening backends while following simple lexical aliases."""
    return scan_sites(source_root, _BindVisitor)


class _BindVisitor(ast.NodeVisitor):
    """Recognize listener APIs without treating every method named ``bind`` as a socket."""

    def __init__(self, relative_path: str) -> None:
        self.relative_path = relative_path
        self.candidates: list[Candidate] = []
        self._aliases: list[dict[str, str]] = [{}]
        self._qualnames: list[str] = []
        self._statements: list[ast.stmt] = []

    def visit(self, node: ast.AST) -> object:
        if not isinstance(node, ast.stmt):
            return super().visit(node)
        self._statements.append(node)
        try:
            return super().visit(node)
        finally:
            self._statements.pop()

    def visit_Import(self, node: ast.Import) -> None:
        for alias in node.names:
            bound = alias.asname or alias.name.split(".", maxsplit=1)[0]
            self._aliases[-1][bound] = alias.name

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module is None:
            return
        for alias in node.names:
            self._aliases[-1][alias.asname or alias.name] = f"{node.module}.{alias.name}"

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        with self._scope(node.name):
            self.generic_visit(node)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        with self._scope(node.name, arguments=node.args):
            self.generic_visit(node)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        with self._scope(node.name, arguments=node.args):
            self.generic_visit(node)

    def visit_Assign(self, node: ast.Assign) -> None:
        self.generic_visit(node)
        alias = self._alias_for_value(node.value)
        for target in node.targets:
            self._update_alias(target, alias)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self.generic_visit(node)
        if node.value is not None:
            self._update_alias(node.target, self._alias_for_value(node.value))

    def visit_Call(self, node: ast.Call) -> None:
        resolved = self._resolve(node.func)
        backend = _bind_backend(resolved)
        if backend is not None:
            self._record(backend, f"call {resolved}", node)
        self.generic_visit(node)

    @contextmanager
    def _scope(
        self,
        name: str,
        *,
        arguments: ast.arguments | None = None,
    ) -> Iterator[None]:
        aliases = dict(self._aliases[-1])
        if arguments is not None:
            for argument in (*arguments.posonlyargs, *arguments.args, *arguments.kwonlyargs):
                if _is_socket_annotation(self._resolve(argument.annotation)):
                    aliases[argument.arg] = "@socket"
        self._aliases.append(aliases)
        self._qualnames.append(name)
        try:
            yield
        finally:
            self._qualnames.pop()
            self._aliases.pop()

    def _resolve(self, node: ast.AST | None) -> str:
        if isinstance(node, ast.Name):
            return self._aliases[-1].get(node.id, node.id)
        if isinstance(node, ast.Attribute):
            base = self._resolve(node.value)
            return f"{base}.{node.attr}" if base else node.attr
        if isinstance(node, ast.Call) and self._resolve(node.func) == "socket.socket":
            return "@socket"
        return ""

    def _alias_for_value(self, value: ast.AST) -> str | None:
        if isinstance(value, (ast.Name, ast.Attribute)):
            return self._resolve(value) or None
        if isinstance(value, ast.Call) and self._resolve(value.func) == "socket.socket":
            return "@socket"
        return None

    def _update_alias(self, target: ast.AST, alias: str | None) -> None:
        if not isinstance(target, ast.Name):
            return
        if alias is None:
            self._aliases[-1].pop(target.id, None)
        else:
            self._aliases[-1][target.id] = alias

    def _record(self, backend: str, construct: str, node: ast.Call) -> None:
        surrounding = self._statements[-1] if self._statements else node
        self.candidates.append(
            Candidate(
                category=backend,
                path=self.relative_path,
                qualname=".".join(self._qualnames) or "<module>",
                construct=construct,
                ast_hash=ast_digest(surrounding),
                line=node.lineno,
            )
        )


def _bind_backend(resolved: str) -> str | None:
    if resolved in _WEBSOCKET_SERVE_APIS or (
        resolved.startswith("websockets.") and resolved.endswith(".serve")
    ):
        return "websockets_serve"
    if resolved.endswith(".TCPSite"):
        return "aiohttp_tcp_site"
    if resolved.endswith(".run_app"):
        return "aiohttp_run_app"
    if resolved == "@socket.bind" or _looks_like_socket_bind(resolved):
        return "socket_bind"
    base, separator, leaf = resolved.rpartition(".")
    if (
        separator
        and leaf == "serve"
        and (
            base in {"aioquic.asyncio", "aioquic.asyncio.server"}
            or base.rsplit(".", maxsplit=1)[-1] == "aioquic_server"
        )
    ):
        return "aioquic_serve"
    return None


def _is_socket_annotation(resolved: str) -> bool:
    return resolved in {"socket.socket", "socket.SocketType"}


def _looks_like_socket_bind(resolved: str) -> bool:
    base, separator, leaf = resolved.rpartition(".")
    if not separator or leaf != "bind":
        return False
    receiver = base.rsplit(".", maxsplit=1)[-1].lower()
    return receiver in {"probe", "sock", "socket"} or receiver.endswith(
        ("_probe", "_sock", "_socket")
    )
