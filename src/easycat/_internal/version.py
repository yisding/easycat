"""The version of the installed ``easycat`` distribution."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version

try:
    __version__ = version("easycat")
except PackageNotFoundError:  # A source checkout that was never installed.
    __version__ = "0+unknown"
