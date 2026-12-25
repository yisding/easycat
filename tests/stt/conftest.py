"""Fixtures for the speech-to-text tests."""

from __future__ import annotations

from typing import Any

import pytest

from easycat.reconnecting_ws import ReconnectConfig


@pytest.fixture
def no_reconnects(monkeypatch: pytest.MonkeyPatch) -> None:
    """A socket that drops is gone. The provider does not try to replace it."""

    def no_retries(**settings: Any) -> ReconnectConfig:
        return ReconnectConfig(max_retries=0, **settings)

    monkeypatch.setattr("easycat.stt._websocket_base.ReconnectConfig", no_retries)
