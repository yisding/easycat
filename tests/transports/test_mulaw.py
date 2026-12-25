"""Unit tests for mulaw encode/decode roundtrip."""

from __future__ import annotations

import struct

from easycat.audio.g711 import (
    _mulaw_decode_sample,
    _mulaw_encode_sample,
    mulaw_to_pcm16,
    pcm16_to_mulaw,
)


class TestMulawRoundtrip:
    """Test that mulaw encode->decode preserves audio within tolerance."""

    def test_odd_length_pcm_data(self) -> None:
        """Odd-length PCM data should be handled (truncate last byte)."""
        pcm = bytes(321)
        mulaw = pcm16_to_mulaw(pcm, source_rate=8000)
        assert len(mulaw) == 160  # 320 bytes -> 160 mulaw samples

    def test_empty_data(self) -> None:
        mulaw = pcm16_to_mulaw(b"", source_rate=8000)
        assert mulaw == b""
        pcm = mulaw_to_pcm16(b"", target_rate=8000)
        assert pcm == b""


class TestMulawTableParity:
    """Pin the table-driven codec byte-for-byte against the reference formulas."""

    def test_decode_matches_reference_for_all_bytes(self) -> None:
        """Every mulaw byte decodes to the reference per-sample value."""
        decoded = mulaw_to_pcm16(bytes(range(256)), target_rate=8000)
        assert struct.unpack("<256h", decoded) == tuple(
            _mulaw_decode_sample(i) for i in range(256)
        )

    def test_encode_matches_reference_for_all_int16(self) -> None:
        """Every int16 PCM sample encodes to the reference mulaw byte."""
        samples = range(-32768, 32768)
        pcm = struct.pack(f"<{len(samples)}h", *samples)
        encoded = pcm16_to_mulaw(pcm, source_rate=8000)
        assert encoded == bytes(_mulaw_encode_sample(s) for s in samples)


class TestAudioConversion:
    """Tests for mulaw <-> PCM16 conversion helpers."""

    def test_mulaw_to_pcm16_with_upsampling(self):
        """mulaw 8kHz -> PCM16 16kHz produces the expected number of samples."""
        mulaw_data = bytes([0xFF] * 160)  # 20ms at 8kHz
        pcm = mulaw_to_pcm16(mulaw_data, target_rate=16000)
        # 20ms at 16kHz = 320 samples * 2 bytes = 640 bytes.
        assert len(pcm) == 640
