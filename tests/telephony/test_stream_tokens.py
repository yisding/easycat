"""The tokens that let a phone provider open one stream of audio."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import pytest

from easycat.telephony.stream_tokens import StreamTokenStore


@pytest.mark.parametrize(
    ("stream_url", "signed"),
    [
        ("wss://voice.example.com", "wss://voice.example.com/?EasyCatStreamToken="),
        ("wss://voice.example.com/media", "wss://voice.example.com/media?EasyCatStreamToken="),
        ("wss://voice.example.com/?a=1", "wss://voice.example.com/?a=1&EasyCatStreamToken="),
    ],
)
def test_a_signed_address_is_good_for_one_stream(stream_url: str, signed: str) -> None:
    tokens = StreamTokenStore()

    address = tokens.sign_url(stream_url)

    assert address.startswith(signed)
    [token] = parse_qs(urlsplit(address).query)["EasyCatStreamToken"]
    assert tokens.consume(token)
    assert not tokens.consume(token)
