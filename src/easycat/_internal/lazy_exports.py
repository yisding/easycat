"""Packages that load a module only when one of its names is used.

``import easycat`` then takes no time, and a bot on the local microphone never loads the
phone code. Such a package lists its names twice: as imports for editors and type
checkers, and as a table for the interpreter::

    if TYPE_CHECKING:
        from easycat.app import VoiceApp as VoiceApp
    else:
        __getattr__, __dir__, __all__ = lazy_exports(__name__, {"VoiceApp": "easycat.app"})

``X as X`` tells a type checker that the package exports the name. It does not see the
``else`` branch, so that it reports a name that is misspelled. ``tests/test_public_api.py``
compares the two lists.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from importlib import import_module


def lazy_exports(
    package: str, modules: dict[str, str]
) -> tuple[Callable[[str], object], Callable[[], list[str]], list[str]]:
    """Return ``__getattr__``, ``__dir__`` and ``__all__`` for ``package``.

    ``modules`` says which module has each name. A name with a leading underscore, such as
    ``__version__``, is not part of ``__all__``.
    """

    def __getattr__(name: str) -> object:
        if name not in modules:
            raise AttributeError(f"module {package!r} has no attribute {name!r}")
        value = getattr(import_module(modules[name]), name)
        setattr(sys.modules[package], name, value)
        return value

    def __dir__() -> list[str]:
        return sorted(modules)

    return __getattr__, __dir__, [name for name in modules if not name.startswith("_")]
