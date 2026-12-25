"""WebRTC transport configuration and conformance tests."""

from __future__ import annotations

import pytest

from easycat.audio.format import PCM16_MONO_16K, AudioFormat
from easycat.transports.webrtc import (
    ICEServer,
    WebRTCTransport,
    WebRTCTransportConfig,
    webrtc_ice_servers_from_env,
)


class TestWebRTCTransportConfig:
    def test_defaults(self):
        config = WebRTCTransportConfig()
        assert config.host == "127.0.0.1"
        assert config.port == 8080
        assert config.audio_format == PCM16_MONO_16K
        assert config.max_pending_chunks == 200
        assert config.static_dir == WebRTCTransportConfig._USE_BUNDLED
        assert len(config.ice_servers) == 1
        assert "stun:" in config.ice_servers[0].urls[0]
        assert config.cors_allowed_origins == ()
        assert config.stats_path is None

    @pytest.mark.parametrize(
        "audio_format",
        [
            AudioFormat(sample_rate=16_000, channels=2, sample_width=2),
            AudioFormat(sample_rate=16_000, channels=1, sample_width=1),
            AudioFormat(sample_rate=16_000, channels=1, sample_width=2, encoding="mulaw"),
        ],
    )
    def test_rejects_audio_geometry_the_mono_pcm16_boundary_cannot_represent(
        self,
        audio_format: AudioFormat,
    ) -> None:
        with pytest.raises(ValueError, match="audio_format"):
            WebRTCTransportConfig(audio_format=audio_format)

    async def test_non_loopback_bind_requires_auth_token(self):
        transport = WebRTCTransport(WebRTCTransportConfig(host="0.0.0.0"))

        with pytest.raises(ValueError, match="auth_token"):
            await transport.connect()

    async def test_non_loopback_bind_rejects_blank_auth_token(self):
        transport = WebRTCTransport(WebRTCTransportConfig(host="0.0.0.0", auth_token="   "))

        with pytest.raises(ValueError, match="auth_token"):
            await transport.connect()

    def test_stats_path_defaults_from_validation_env(self, monkeypatch):
        monkeypatch.setenv("EASYCAT_WEBRTC_STATS_PATH", "/tmp/easycat-webrtc-stats.jsonl")

        config = WebRTCTransportConfig()

        assert config.stats_path == "/tmp/easycat-webrtc-stats.jsonl"

    def test_custom_ice_servers(self):
        servers = [
            ICEServer(urls="stun:stun.example.com:3478"),
            ICEServer(
                urls=["turn:turn.example.com:3478", "turns:turn.example.com:5349"],
                username="user",
                credential="pass",
            ),
        ]
        config = WebRTCTransportConfig(ice_servers=servers)
        assert len(config.ice_servers) == 2
        assert config.ice_servers[1].username == "user"
        assert config.ice_servers[1].credential == "pass"

    def test_ice_server_single_url_normalized_to_list(self):
        srv = ICEServer(urls="stun:stun.l.google.com:19302")
        assert srv.urls == ["stun:stun.l.google.com:19302"]
        assert srv.username is None
        assert srv.credential is None

    def test_ice_server_multiple_urls(self):
        srv = ICEServer(urls=["turn:a.example.com:3478", "turn:b.example.com:3478"])
        assert isinstance(srv.urls, list)
        assert len(srv.urls) == 2

    def test_env_ice_server_helper_ignores_blank_turn_url(self, monkeypatch):
        monkeypatch.setenv("TURN_SERVER_URL", "   ")

        servers = webrtc_ice_servers_from_env()

        assert len(servers) == 1
        assert servers[0].urls == ["stun:stun.l.google.com:19302"]
