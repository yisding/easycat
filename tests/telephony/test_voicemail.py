"""Tests for voicemail detection and policy handling (Tasks 6.5, 6.6, 6.7)."""

from __future__ import annotations

import math
import struct
import time

import pytest

from easycat.events import (
    CallAnswered,
    CallInitiated,
    EventBus,
    VADStartSpeaking,
    VADStopSpeaking,
    VoicemailDetected,
)
from easycat.telephony.voicemail import (
    BeepDetectorConfig,
    VoicemailDetector,
    VoicemailDetectorConfig,
    parse_twilio_amd_webhook,
)

# ── Task 6.5: Twilio AMD result consumer ─────────────────────────


class TestParseTwilioAmdWebhook:
    """Tests for parse_twilio_amd_webhook."""

    def test_human_result(self) -> None:
        event = parse_twilio_amd_webhook({"AnsweredBy": "human"})
        assert event is not None
        assert event.result == "human"

    def test_machine_start(self) -> None:
        event = parse_twilio_amd_webhook({"AnsweredBy": "machine_start"})
        assert event is not None
        assert event.result == "machine"

    def test_machine_end_beep(self) -> None:
        event = parse_twilio_amd_webhook({"AnsweredBy": "machine_end_beep"})
        assert event is not None
        assert event.result == "machine"

    def test_machine_end_silence(self) -> None:
        event = parse_twilio_amd_webhook({"AnsweredBy": "machine_end_silence"})
        assert event is not None
        assert event.result == "machine"

    def test_machine_end_other(self) -> None:
        event = parse_twilio_amd_webhook({"AnsweredBy": "machine_end_other"})
        assert event is not None
        assert event.result == "machine"

    def test_fax_maps_to_machine(self) -> None:
        event = parse_twilio_amd_webhook({"AnsweredBy": "fax"})
        assert event is not None
        assert event.result == "machine"

    def test_unknown_result(self) -> None:
        event = parse_twilio_amd_webhook({"AnsweredBy": "unknown"})
        assert event is not None
        assert event.result == "unknown"

    def test_unrecognized_value_maps_to_unknown(self) -> None:
        event = parse_twilio_amd_webhook({"AnsweredBy": "something_new"})
        assert event is not None
        assert event.result == "unknown"

    def test_missing_answered_by(self) -> None:
        event = parse_twilio_amd_webhook({"CallSid": "CA123"})
        assert event is None

    def test_empty_answered_by(self) -> None:
        event = parse_twilio_amd_webhook({"AnsweredBy": ""})
        assert event is None

    def test_non_string_answered_by(self) -> None:
        event = parse_twilio_amd_webhook({"AnsweredBy": 42})
        assert event is None

    def test_case_insensitive(self) -> None:
        event = parse_twilio_amd_webhook({"AnsweredBy": "HUMAN"})
        assert event is not None
        assert event.result == "human"

    def test_typical_twilio_amd_payload(self) -> None:
        """Simulate a realistic Twilio AMD callback."""
        payload = {
            "AccountSid": "AC123",
            "ApiVersion": "2010-04-01",
            "CallSid": "CA456",
            "CallStatus": "in-progress",
            "Called": "+15551234567",
            "Caller": "+15559876543",
            "AnsweredBy": "machine_start",
            "MachineDetectionDuration": "3500",
        }
        event = parse_twilio_amd_webhook(payload)
        assert event is not None
        assert event.result == "machine"
        assert event.call_sid == "CA456"


# ── Task 6.6: Heuristic voicemail detection ──────────────────────


def _generate_tone(frequency: float, duration_s: float, sample_rate: int = 16000) -> bytes:
    """Generate a PCM16 sine wave tone."""
    num_samples = int(sample_rate * duration_s)
    samples = []
    for i in range(num_samples):
        t = i / sample_rate
        value = int(16000 * math.sin(2 * math.pi * frequency * t))
        samples.append(max(-32768, min(32767, value)))
    return struct.pack(f"<{len(samples)}h", *samples)


def _generate_silence(duration_s: float, sample_rate: int = 16000) -> bytes:
    """Generate silent PCM16 audio."""
    num_samples = int(sample_rate * duration_s)
    return b"\x00\x00" * num_samples


class TestVoicemailDetectorConfig:
    """Tests for voicemail detector configuration validation."""

    @pytest.mark.parametrize("monologue_threshold_s", [0.0, -0.1])
    def test_rejects_non_positive_monologue_threshold(self, monologue_threshold_s: float) -> None:
        with pytest.raises(ValueError, match="monologue_threshold_s"):
            VoicemailDetectorConfig(monologue_threshold_s=monologue_threshold_s)

    @pytest.mark.parametrize("monologue_threshold_s", [math.nan, math.inf])
    def test_rejects_non_finite_monologue_threshold(self, monologue_threshold_s: float) -> None:
        with pytest.raises(ValueError, match="monologue_threshold_s"):
            VoicemailDetectorConfig(monologue_threshold_s=monologue_threshold_s)

    @pytest.mark.parametrize("min_duration_ms", [0, -1])
    def test_rejects_non_positive_beep_duration(self, min_duration_ms: int) -> None:
        with pytest.raises(ValueError, match="min_duration_ms"):
            BeepDetectorConfig(min_duration_ms=min_duration_ms)

    @pytest.mark.parametrize("sample_rate", [0, -16000])
    def test_rejects_non_positive_beep_sample_rate(self, sample_rate: int) -> None:
        with pytest.raises(ValueError, match="sample_rate"):
            BeepDetectorConfig(sample_rate=sample_rate)

    def test_rejects_negative_beep_energy_threshold(self) -> None:
        with pytest.raises(ValueError, match="energy_threshold"):
            BeepDetectorConfig(energy_threshold=-0.1)

    @pytest.mark.parametrize("energy_threshold", [math.nan, math.inf])
    def test_rejects_non_finite_beep_energy_threshold(self, energy_threshold: float) -> None:
        with pytest.raises(ValueError, match="energy_threshold"):
            BeepDetectorConfig(energy_threshold=energy_threshold)

    def test_rejects_beep_energy_threshold_above_rms_range(self) -> None:
        with pytest.raises(ValueError, match="energy_threshold"):
            BeepDetectorConfig(energy_threshold=1.1)

    def test_rejects_inverted_beep_frequency_range(self) -> None:
        with pytest.raises(ValueError, match="min_frequency_hz"):
            BeepDetectorConfig(min_frequency_hz=1200.0, max_frequency_hz=800.0)


class TestVoicemailDetectorMonologue:
    """Tests for monologue-based voicemail detection."""

    async def test_long_monologue_detected(self) -> None:
        bus = EventBus()
        detected: list[VoicemailDetected] = []
        bus.subscribe(VoicemailDetected, lambda e: detected.append(e))

        detector = VoicemailDetector(bus, VoicemailDetectorConfig(monologue_threshold_s=5.0))
        detector.start()

        try:
            now = time.monotonic()
            # Simulate 6 seconds of continuous speech
            await bus.emit(VADStartSpeaking(timestamp=now))
            await bus.emit(VADStopSpeaking(timestamp=now + 6.0))

            assert len(detected) == 1
            assert detected[0].result == "machine"
        finally:
            detector.stop()

    async def test_short_speech_not_detected(self) -> None:
        bus = EventBus()
        detected: list[VoicemailDetected] = []
        bus.subscribe(VoicemailDetected, lambda e: detected.append(e))

        detector = VoicemailDetector(bus, VoicemailDetectorConfig(monologue_threshold_s=8.0))
        detector.start()

        try:
            now = time.monotonic()
            # Simulate 3 seconds of speech (well under threshold)
            await bus.emit(VADStartSpeaking(timestamp=now))
            await bus.emit(VADStopSpeaking(timestamp=now + 3.0))

            assert len(detected) == 0
        finally:
            detector.stop()

    async def test_emits_only_once(self) -> None:
        bus = EventBus()
        detected: list[VoicemailDetected] = []
        bus.subscribe(VoicemailDetected, lambda e: detected.append(e))

        detector = VoicemailDetector(bus, VoicemailDetectorConfig(monologue_threshold_s=2.0))
        detector.start()

        try:
            now = time.monotonic()
            # Two long monologues
            await bus.emit(VADStartSpeaking(timestamp=now))
            await bus.emit(VADStopSpeaking(timestamp=now + 5.0))
            await bus.emit(VADStartSpeaking(timestamp=now + 6.0))
            await bus.emit(VADStopSpeaking(timestamp=now + 12.0))

            # Should only emit once
            assert len(detected) == 1
        finally:
            detector.stop()

    async def test_reset_allows_re_detection(self) -> None:
        bus = EventBus()
        detected: list[VoicemailDetected] = []
        bus.subscribe(VoicemailDetected, lambda e: detected.append(e))

        detector = VoicemailDetector(bus, VoicemailDetectorConfig(monologue_threshold_s=2.0))
        detector.start()

        try:
            now = time.monotonic()
            await bus.emit(VADStartSpeaking(timestamp=now))
            await bus.emit(VADStopSpeaking(timestamp=now + 5.0))
            assert len(detected) == 1

            detector.reset()

            await bus.emit(VADStartSpeaking(timestamp=now + 10.0))
            await bus.emit(VADStopSpeaking(timestamp=now + 15.0))
            assert len(detected) == 2
        finally:
            detector.stop()

    async def test_resets_and_stamps_call_sid_across_sequential_calls(self) -> None:
        """CallInitiated re-arms the detector per call and stamps call_sid.

        Mirrors the per-call-reset convention of the peer detectors so a
        session placing multiple sequential calls keeps detecting monologues
        (rather than latching after the first), and so the emitted event
        carries the active call_sid for the state machine's stale-event guard.
        """
        bus = EventBus()
        detected: list[VoicemailDetected] = []
        bus.subscribe(VoicemailDetected, lambda e: detected.append(e))

        detector = VoicemailDetector(bus, VoicemailDetectorConfig(monologue_threshold_s=2.0))
        detector.start()

        try:
            now = time.monotonic()

            # First call.
            await bus.emit(CallInitiated(call_sid="CA1", to="+15551112222", from_="+15559998888"))
            await bus.emit(CallAnswered(call_sid="CA1"))
            await bus.emit(VADStartSpeaking(timestamp=now))
            await bus.emit(VADStopSpeaking(timestamp=now + 5.0))
            assert len(detected) == 1
            assert detected[0].call_sid == "CA1"

            # Second sequential call — CallInitiated re-arms the detector.
            await bus.emit(CallInitiated(call_sid="CA2", to="+15553334444", from_="+15559998888"))
            await bus.emit(CallAnswered(call_sid="CA2"))
            await bus.emit(VADStartSpeaking(timestamp=now + 10.0))
            await bus.emit(VADStopSpeaking(timestamp=now + 15.0))
            assert len(detected) == 2
            assert detected[1].call_sid == "CA2"
        finally:
            detector.stop()


class TestVoicemailDetectorBeep:
    """Tests for beep-based voicemail detection."""

    async def test_beep_detected(self) -> None:
        bus = EventBus()
        detected: list[VoicemailDetected] = []
        bus.subscribe(VoicemailDetected, lambda e: detected.append(e))

        config = VoicemailDetectorConfig(
            beep=BeepDetectorConfig(
                min_frequency_hz=800,
                max_frequency_hz=1200,
                min_duration_ms=100,
                energy_threshold=0.01,
                sample_rate=16000,
            )
        )
        detector = VoicemailDetector(bus, config)
        detector.start()

        try:
            # Generate a 1000Hz tone in chunks to simulate streaming
            # Each chunk is 50ms, we need >100ms total
            for _ in range(4):  # 200ms total
                chunk = _generate_tone(1000.0, 0.05, sample_rate=16000)
                result = await detector.process_audio(chunk)
                if result:
                    break

            assert len(detected) == 1
            assert detected[0].result == "machine"
        finally:
            detector.stop()

    async def test_silence_not_detected_as_beep(self) -> None:
        bus = EventBus()
        detected: list[VoicemailDetected] = []
        bus.subscribe(VoicemailDetected, lambda e: detected.append(e))

        config = VoicemailDetectorConfig(
            beep=BeepDetectorConfig(
                min_duration_ms=100,
                energy_threshold=0.01,
            )
        )
        detector = VoicemailDetector(bus, config)
        detector.start()

        try:
            silence = _generate_silence(0.5)
            await detector.process_audio(silence)
            assert len(detected) == 0
        finally:
            detector.stop()

    async def test_wrong_frequency_not_detected(self) -> None:
        bus = EventBus()
        detected: list[VoicemailDetected] = []
        bus.subscribe(VoicemailDetected, lambda e: detected.append(e))

        config = VoicemailDetectorConfig(
            beep=BeepDetectorConfig(
                min_frequency_hz=800,
                max_frequency_hz=1200,
                min_duration_ms=100,
                energy_threshold=0.01,
            )
        )
        detector = VoicemailDetector(bus, config)
        detector.start()

        try:
            # 200Hz is well outside the 800-1200Hz range
            for _ in range(4):
                chunk = _generate_tone(200.0, 0.05, sample_rate=16000)
                await detector.process_audio(chunk)

            assert len(detected) == 0
        finally:
            detector.stop()

    async def test_empty_audio(self) -> None:
        bus = EventBus()
        detector = VoicemailDetector(bus)
        detector.start()

        try:
            result = await detector.process_audio(b"")
            assert result is False
        finally:
            detector.stop()


class TestTelnyxAmdMap:
    """Tests for the TELNYX_AMD_MAP result-token mapping table."""

    def test_importable_from_voicemail_module(self) -> None:
        from easycat.telephony.voicemail import TELNYX_AMD_MAP

        assert set(TELNYX_AMD_MAP) <= {
            "human",
            "human_residence",
            "human_business",
            "machine",
            "machine_greeting",
            "machine_beep",
            "machine_silence",
            "fax",
            "fax_detected",
            "beep",
            "unknown",
        }

    @pytest.mark.parametrize(
        ("token", "expected"),
        [
            ("human", "human"),
            ("human_residence", "human"),
            ("human_business", "human"),
            ("machine", "machine"),
            ("machine_greeting", "machine"),
            ("machine_beep", "machine"),
            ("machine_silence", "machine"),
            ("fax", "machine"),
            ("beep", "machine"),
            ("unknown", "unknown"),
        ],
    )
    def test_result_tokens_map_to_neutral_results(self, token: str, expected: str) -> None:
        from easycat.telephony.voicemail import TELNYX_AMD_MAP

        assert TELNYX_AMD_MAP[token] == expected
        assert expected in {"human", "machine", "unknown"}

    def test_unknown_token_falls_back_like_twilio_map(self) -> None:
        from easycat.telephony.voicemail import TELNYX_AMD_MAP, TWILIO_AMD_MAP

        assert TELNYX_AMD_MAP.get("not-a-result") is None
        assert TWILIO_AMD_MAP.get("not-a-result") is None
