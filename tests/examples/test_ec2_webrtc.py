"""``examples/ec2_webrtc``: the script that puts a browser bot on an EC2 machine."""

from __future__ import annotations

from pathlib import Path

EC2 = Path(__file__).resolve().parents[2] / "examples" / "ec2_webrtc"
DEPLOY = (EC2 / "deploy.sh").read_text(encoding="utf-8")


def test_keeps_browser_turn_credentials_opt_in() -> None:
    assert "WEBRTC_EXPOSE_ICE_CREDENTIALS=0" in DEPLOY


def test_turns_port_is_optional_until_certs_are_configured() -> None:
    coturn = (EC2 / "coturn.conf").read_text(encoding="utf-8")

    assert "TURN_SERVER_URL=turn:$EXTERNAL_IP:3478" in DEPLOY
    assert "# tls-listening-port=5349" in coturn
    assert "\ntls-listening-port=5349" not in coturn


def test_turn_template_handles_generated_password_characters() -> None:
    assert "openssl rand -base64 24" in DEPLOY
    assert 'sed -i "s/__TURN_PASSWORD__/$TURN_PASSWORD/"' not in DEPLOY
    assert 'sed -i "s/__EXTERNAL_IP__/$EXTERNAL_IP/"' not in DEPLOY
    assert "<<'PY' | sudo tee /etc/turnserver.conf" in DEPLOY
    assert '.replace("__TURN_PASSWORD__", sys.argv[3])' in DEPLOY


def test_generated_signaling_token_is_url_safe() -> None:
    assert "EASYCAT_SERVE_TOKEN:-$(openssl rand -hex 32)" in DEPLOY
    assert "EASYCAT_SERVE_TOKEN:-$(openssl rand -base64" not in DEPLOY


def test_enables_coturn_across_default_variants() -> None:
    assert "grep -Eq '^#?TURNSERVER_ENABLED='" in DEPLOY
    assert "s/^#?TURNSERVER_ENABLED=.*/TURNSERVER_ENABLED=1/" in DEPLOY
    assert "tee -a /etc/default/coturn" in DEPLOY
    assert "s/#TURNSERVER_ENABLED=1/TURNSERVER_ENABLED=1/" not in DEPLOY


def test_honors_manual_external_ip() -> None:
    assert 'EXTERNAL_IP="${EXTERNAL_IP:-$(detect_external_ip)}"' in DEPLOY
    assert "--max-time 2" in DEPLOY
    assert "export EXTERNAL_IP=1.2.3.4" in DEPLOY
    assert "EXTERNAL_IP=$(curl" not in DEPLOY


def test_detects_external_ip_with_imdsv2_first() -> None:
    assert "detect_external_ip()" in DEPLOY
    assert "latest/api/token" in DEPLOY
    assert "X-aws-ec2-metadata-token-ttl-seconds: 21600" in DEPLOY
    assert "X-aws-ec2-metadata-token: $token" in DEPLOY
    assert DEPLOY.count("latest/meta-data/public-ipv4") == 2


def test_does_not_copy_local_secret_or_cache_dirs() -> None:
    assert 'sudo cp -a "$REPO_ROOT/."' not in DEPLOY
    assert 'tar -C "$REPO_ROOT"' in DEPLOY
    for excluded in (
        "./.agents",
        "./.claude",
        "./.codex",
        "./.coverage",
        "./.coverage.*",
        "./.easycat",
        "./.env",
        "./.env.*",
        "./.git",
        "./.hypothesis",
        "./.mypy_cache",
        "./.pytest_cache",
        "./.ruff_cache",
        "./.uv-cache",
        "./.venv",
        "./coverage.xml",
        "./htmlcov",
        "./site",
        "__pycache__",
        "*.key",
        "*.pem",
        "*.pyc",
        "*.pyo",
    ):
        assert f"--exclude='{excluded}'" in DEPLOY
