"""The tokens that let a phone provider open one stream of audio."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import pytest

from easycat.telephony.stream_tokens import StreamTokenContext, StreamTokenStore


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


class TestStreamTokenStore:
    @pytest.mark.parametrize("ttl_s", [True, 0, -1, float("nan"), float("inf")])
    def test_rejects_invalid_ttl(self, ttl_s: float) -> None:
        with pytest.raises(ValueError, match="ttl_s must be a finite positive number"):
            StreamTokenStore(ttl_s=ttl_s)

    def test_consumes_token_once(self) -> None:
        store = StreamTokenStore()
        token = store.issue()

        assert store.consume(token)
        assert not store.consume(token)
        assert not store.consume(f"{token}x")

    def test_refuses_a_forged_or_malformed_token_and_keeps_the_real_one(self) -> None:
        store = StreamTokenStore()
        token = store.issue()

        for bad in (token[:-1], token[::-1], "", "é"):
            assert store.consume(bad) is False, bad
        assert store.consume(token)

    def test_consumes_fractional_ttl_without_rounding_down(self) -> None:
        current = 100.25
        store = StreamTokenStore(ttl_s=0.1, now=lambda: current)

        assert store.consume(store.issue())

    def test_rejects_expired_tokens(self) -> None:
        current = 1000.0

        def now() -> float:
            return current

        store = StreamTokenStore(ttl_s=1, now=now)
        token = store.issue()
        current = 1002.0

        assert not store.consume(token)

    def test_idempotent_webhook_retry_after_consumption_yields_fresh_grant(self) -> None:
        """A retried webhook authorizes its media stream; spent tokens stay dead."""
        store = StreamTokenStore()
        token = store.issue(idempotency_key="signed-request", claims={"CallSid": "CA1"})
        context = StreamTokenContext(
            token=token,
            call_sid="CA1",
            stream_sid="MZ1",
            parameters={},
        )

        # Unconsumed grant: retries return the same outstanding token.
        assert store.issue(idempotency_key="signed-request", claims={"CallSid": "CA1"}) == token

        assert store.consume_start(context)

        # Consumed grant: the retried webhook mints a fresh single-use token
        # bound to the same claims instead of returning the spent one.
        retry_token = store.issue(idempotency_key="signed-request", claims={"CallSid": "CA1"})
        assert retry_token != token
        assert not store.consume_start(context)
        assert store.consume_start(
            StreamTokenContext(
                token=retry_token,
                call_sid="CA1",
                stream_sid="MZ2",
                parameters={},
            )
        )
        assert not store.consume_start(context)
        assert not store.consume_start(
            StreamTokenContext(
                token=retry_token,
                call_sid="CA1",
                stream_sid="MZ2",
                parameters={},
            )
        )

    @pytest.mark.parametrize(
        ("call_sid", "direction"), [("CA2", "inbound"), (None, "inbound"), ("CA1", "outbound")]
    )
    def test_a_token_is_good_only_for_the_call_that_it_names(
        self, call_sid: str | None, direction: str
    ) -> None:
        store = StreamTokenStore()
        claims = {"CallSid": "CA1", "Direction": "inbound"}

        assert not store.consume_start(
            StreamTokenContext(
                token=store.issue(claims=claims),
                call_sid=call_sid,
                stream_sid="MZ1",
                parameters={"Direction": direction},
            )
        )
        assert not store.consume(store.issue(claims=claims)), "nobody has said which call it is"
