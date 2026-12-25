"""What a class needs to be a provider: the methods, and no base class."""

from __future__ import annotations

import pytest

from easycat import providers
from tests import _fakes


@pytest.mark.parametrize(
    ("provider", "protocol"),
    [
        (_fakes.FakeSTT(), providers.STTProvider),
        (_fakes.FakeTTS(), providers.TTSProvider),
        (_fakes.FakeVAD(), providers.VADProvider),
        (_fakes.FakeTransport(), providers.Transport),
    ],
)
def test_the_fakes_are_real_providers(provider: object, protocol: type) -> None:
    assert isinstance(provider, protocol)


def test_a_transport_does_not_need_clear_audio() -> None:
    """The session looks for it, and a transport without a playback buffer has none."""
    needed = ("connect", "disconnect", "receive_audio", "send_audio")
    transport = type("Minimal", (), {name: lambda self: None for name in needed})()

    assert isinstance(transport, providers.Transport)


def test_version_info_is_optional_and_defaults_to_the_class_name() -> None:
    class Plain:
        pass

    class Versioned:
        def version_info(self) -> dict[str, str]:
            return {"provider": "acme", "model": "m1"}

    assert providers.provider_version_info(Plain()) == {"provider": "Plain"}
    assert providers.provider_version_info(Versioned()) == {"provider": "acme", "model": "m1"}
