"""The ``easycat`` command line."""

from __future__ import annotations


def main() -> None:
    """Run the ``easycat`` command."""
    from easycat.cli._app import main as run

    run()


__all__ = ["main"]
