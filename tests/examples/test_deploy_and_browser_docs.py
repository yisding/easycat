from __future__ import annotations

import asyncio
import os
import re
import runpy
import tomllib
from pathlib import Path
from typing import Self

import pytest
from packaging.specifiers import SpecifierSet
from packaging.version import Version
from websockets.datastructures import Headers

from tests.examples._examples_helpers import (
    REPO_ROOT,
    _dockerfile_default_extras,
    _uses_default_openai_providers,
)


def test_bundled_browser_playground_page_serves_transcript_and_latency_ui() -> None:
    """Served-page smoke: the bundled WebRTC client that ``easycat serve`` and
    ``examples/webrtc_server.py`` serve must ship the playground widgets —
    live transcript, interruption indicator, latency readout, the server →
    browser events data channel, and the debugger UI link."""
    client = (
        REPO_ROOT / "src" / "easycat" / "transports" / "static" / "webrtc_client.html"
    ).read_text(encoding="utf-8")

    assert 'pc.createDataChannel("events")' in client
    assert 'id="transcript"' in client
    assert 'id="latency"' in client
    assert 'id="interruption"' in client
    assert 'id="debuggerLink"' in client
    for message_type in (
        "stt_partial",
        "stt_final",
        "agent_delta",
        "agent_final",
        "turn_started",
        "interruption",
        "turn_latency",
    ):
        assert f'"{message_type}"' in client, f"client misses {message_type} handling"
    # Fragment bootstrap avoids sending the bearer token in the initial HTTP
    # request; a legacy query token is ignored and scrubbed rather than used.
    assert 'new URLSearchParams(current.hash.replace(/^#/, ""))' in client
    assert 'current.searchParams.has("token")' in client
    assert 'current.searchParams.get("token")' not in client
    assert "Ignoring ?token= bootstrap" in client
    assert 'history.replaceState(null, "",' in client
    assert '<meta name="referrer" content="no-referrer">' in client


def test_ec2_webrtc_deploy_keeps_browser_turn_credentials_opt_in() -> None:
    deploy = (REPO_ROOT / "examples" / "ec2_webrtc" / "deploy.sh").read_text(encoding="utf-8")

    assert "WEBRTC_EXPOSE_ICE_CREDENTIALS=0" in deploy


def test_ec2_webrtc_turns_port_is_optional_until_certs_are_configured() -> None:
    deploy = (REPO_ROOT / "examples" / "ec2_webrtc" / "deploy.sh").read_text(encoding="utf-8")
    coturn = (REPO_ROOT / "examples" / "ec2_webrtc" / "coturn.conf").read_text(encoding="utf-8")

    assert "TURN_SERVER_URL=turn:$EXTERNAL_IP:3478" in deploy
    assert "# tls-listening-port=5349" in coturn
    assert "\ntls-listening-port=5349" not in coturn


def test_ec2_webrtc_turn_template_handles_generated_password_characters() -> None:
    deploy = (REPO_ROOT / "examples" / "ec2_webrtc" / "deploy.sh").read_text(encoding="utf-8")

    assert "openssl rand -base64 24" in deploy
    assert 'sed -i "s/__TURN_PASSWORD__/$TURN_PASSWORD/"' not in deploy
    assert 'sed -i "s/__EXTERNAL_IP__/$EXTERNAL_IP/"' not in deploy
    assert "<<'PY' | sudo tee /etc/turnserver.conf" in deploy
    assert '.replace("__TURN_PASSWORD__", sys.argv[3])' in deploy


def test_ec2_webrtc_generated_signaling_token_is_url_safe() -> None:
    deploy = (REPO_ROOT / "examples" / "ec2_webrtc" / "deploy.sh").read_text(encoding="utf-8")

    assert "EASYCAT_SERVE_TOKEN:-$(openssl rand -hex 32)" in deploy
    assert "EASYCAT_SERVE_TOKEN:-$(openssl rand -base64" not in deploy


def test_ec2_webrtc_deploy_enables_coturn_across_default_variants() -> None:
    deploy = (REPO_ROOT / "examples" / "ec2_webrtc" / "deploy.sh").read_text(encoding="utf-8")

    assert "grep -Eq '^#?TURNSERVER_ENABLED='" in deploy
    assert "s/^#?TURNSERVER_ENABLED=.*/TURNSERVER_ENABLED=1/" in deploy
    assert "tee -a /etc/default/coturn" in deploy
    assert "s/#TURNSERVER_ENABLED=1/TURNSERVER_ENABLED=1/" not in deploy


def test_ec2_webrtc_deploy_honors_manual_external_ip() -> None:
    deploy = (REPO_ROOT / "examples" / "ec2_webrtc" / "deploy.sh").read_text(encoding="utf-8")

    assert 'EXTERNAL_IP="${EXTERNAL_IP:-$(detect_external_ip)}"' in deploy
    assert "--max-time 2" in deploy
    assert "export EXTERNAL_IP=1.2.3.4" in deploy
    assert "EXTERNAL_IP=$(curl" not in deploy


def test_ec2_webrtc_deploy_detects_external_ip_with_imdsv2_first() -> None:
    deploy = (REPO_ROOT / "examples" / "ec2_webrtc" / "deploy.sh").read_text(encoding="utf-8")

    assert "detect_external_ip()" in deploy
    assert "latest/api/token" in deploy
    assert "X-aws-ec2-metadata-token-ttl-seconds: 21600" in deploy
    assert "X-aws-ec2-metadata-token: $token" in deploy
    assert deploy.count("latest/meta-data/public-ipv4") == 2


def test_ec2_webrtc_deploy_does_not_copy_local_secret_or_cache_dirs() -> None:
    deploy = (REPO_ROOT / "examples" / "ec2_webrtc" / "deploy.sh").read_text(encoding="utf-8")

    assert 'sudo cp -a "$REPO_ROOT/."' not in deploy
    assert 'tar -C "$REPO_ROOT"' in deploy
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
        "./.pipecat-bench",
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
        assert f"--exclude='{excluded}'" in deploy


def test_ws_server_example_imports():
    from examples import ws_server

    assert callable(ws_server.main)


@pytest.mark.parametrize(
    ("configured", "expected"),
    [(None, False), ("0", False), ("false", False), ("1", True), ("TRUE", True)],
)
def test_ws_server_query_token_auth_requires_explicit_env_opt_in(
    monkeypatch: pytest.MonkeyPatch,
    configured: str | None,
    expected: bool,
) -> None:
    from examples import ws_server

    if configured is None:
        monkeypatch.delenv("EASYCAT_WS_ALLOW_QUERY_TOKEN", raising=False)
    else:
        monkeypatch.setenv("EASYCAT_WS_ALLOW_QUERY_TOKEN", configured)

    assert ws_server._allow_query_token_from_env() is expected


def test_ws_server_passes_browser_demo_opt_in_to_config_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from examples import ws_server

    observed: dict[str, object] = {}
    monkeypatch.setenv("OPENAI_API_KEY", "synthetic-test-key")
    monkeypatch.setenv("EASYCAT_WS_ALLOW_QUERY_TOKEN", "1")

    def fake_run(config, **kwargs):
        observed["config"] = config
        observed.update(kwargs)

    monkeypatch.setattr(ws_server, "run_websocket_config_server", fake_run)

    ws_server.main()

    assert callable(observed["config"])
    assert observed["allow_query_token"] is True


def test_ws_server_settings_default_to_loopback(monkeypatch: pytest.MonkeyPatch):
    from easycat.transports.websocket import websocket_session_server_config_from_env

    monkeypatch.delenv("EASYCAT_WS_HOST", raising=False)
    monkeypatch.delenv("EASYCAT_WS_PORT", raising=False)
    monkeypatch.delenv("EASYCAT_SERVE_TOKEN", raising=False)
    monkeypatch.delenv("EASYCAT_WS_MAX_SESSIONS", raising=False)

    settings = websocket_session_server_config_from_env()

    assert settings.host == "127.0.0.1"
    assert settings.port == 8765
    assert settings.auth_token is None
    assert settings.max_sessions == 10


def test_webtransport_server_example_imports():
    from examples import webtransport_server

    assert callable(webtransport_server.main)


def test_webtransport_browser_client_forwards_query_token_without_displaying_it() -> None:
    source = (REPO_ROOT / "examples" / "webtransport_browser_client.html").read_text(
        encoding="utf-8"
    )

    assert 'new URLSearchParams(location.search).get("token")' in source
    assert "encodeURIComponent(WT_TOKEN)" in source
    assert '"?token=<redacted>"' in source


def test_ws_server_authorizes_bearer_or_query_token():
    # The WebSocket handshake now authorizes through the UNIFIED
    # ``BearerTokenAuth``/``from_websocket`` path (the old
    # ``websocket_server_authorized`` helper was removed). Same contract.
    from easycat._internal.auth import BearerTokenAuth, from_websocket

    def authorized(headers: Headers, path: str, *, allow_query_token: bool = False) -> bool:
        auth = BearerTokenAuth(token="expected-token", allow_query_token=allow_query_token)
        return auth.authorize(from_websocket(headers, path)).allowed

    headers = Headers([("Authorization", "Bearer expected-token")])

    # Bearer-header auth works regardless of allow_query_token.
    assert authorized(headers, "/")
    # ?token= query auth is OFF by default (breaking change) and ON only when
    # allow_query_token=True (the loopback/dev opt-in for the browser client).
    assert not authorized(Headers(), "/?token=expected-token")
    assert authorized(Headers(), "/?token=expected-token", allow_query_token=True)
    assert not authorized(Headers(), "/")
    assert not authorized(Headers([("Authorization", "Bearer wrong")]), "/")


def test_docker_compose_binds_ws_port_to_loopback_and_requires_token():
    compose = (REPO_ROOT / "docker" / "compose.yaml").read_text()

    assert "EASYCAT_SERVE_TOKEN: ${EASYCAT_SERVE_TOKEN:?set EASYCAT_SERVE_TOKEN" in compose
    assert 'EASYCAT_WS_ALLOW_QUERY_TOKEN: "1"' in compose
    assert '"127.0.0.1:8765:8765"' in compose
    assert '- "8765:8765"' not in compose


@pytest.mark.parametrize("status, expected", [(204, True), (302, False), (503, False)])
async def test_docker_healthcheck_http_requires_2xx(
    monkeypatch: pytest.MonkeyPatch,
    status: int,
    expected: bool,
) -> None:
    healthcheck = await asyncio.to_thread(
        runpy.run_path,
        str(REPO_ROOT / "docker" / "healthcheck.py"),
    )

    class _Client:
        async def __aenter__(self) -> Self:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def get(self, _url: str) -> object:
            return type("Response", (), {"is_success": 200 <= status < 300})()

    monkeypatch.setattr(healthcheck["httpx"], "AsyncClient", lambda **_kwargs: _Client())

    assert await healthcheck["_check_http"]("http://127.0.0.1/health") is expected


@pytest.mark.parametrize(
    ("environ", "url"),
    [
        ({}, "http://127.0.0.1:8765/health/live"),
        # A wildcard bind address is no probe destination.
        (
            {"EASYCAT_WS_HOST": "0.0.0.0", "EASYCAT_WS_PORT": "9000"},
            "http://127.0.0.1:9000/health/live",
        ),
        ({"EASYCAT_WS_HOST": "::"}, "http://[::1]:8765/health/live"),
        (
            {"EASYCAT_WS_HOST": "0.0.0.0", "EASYCAT_HEALTH_URL": "http://127.0.0.1:8080/x"},
            "http://127.0.0.1:8080/x",
        ),
    ],
)
def test_docker_healthcheck_probes_the_running_server(
    monkeypatch: pytest.MonkeyPatch, environ: dict[str, str], url: str
) -> None:
    for name in ("EASYCAT_WS_HOST", "EASYCAT_WS_PORT", "EASYCAT_HEALTH_URL"):
        monkeypatch.delenv(name, raising=False)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    healthcheck = runpy.run_path(str(REPO_ROOT / "docker" / "healthcheck.py"))

    assert healthcheck["_health_url"]() == url


@pytest.mark.integration_socket
async def test_docker_healthcheck_does_not_use_the_containers_proxy(
    monkeypatch: pytest.MonkeyPatch, unused_tcp_port: int
) -> None:
    async def answer(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
        writer.close()

    for name in ("no_proxy", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
    for name in ("http_proxy", "HTTP_PROXY"):
        monkeypatch.setenv(name, f"http://127.0.0.1:{unused_tcp_port}")
    healthcheck = await asyncio.to_thread(
        runpy.run_path, str(REPO_ROOT / "docker" / "healthcheck.py")
    )

    async with await asyncio.start_server(answer, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        assert await healthcheck["_check_http"](f"http://127.0.0.1:{port}/health/live")


async def test_docker_entrypoint_warns_when_missing_data_dir_parent_is_unwritable(
    tmp_path: Path,
) -> None:
    parent = tmp_path / "read-only"
    parent.mkdir()
    parent.chmod(0o500)
    if os.access(parent, os.W_OK):
        pytest.skip("current user can write through read-only mode bits")

    env = {
        **os.environ,
        "OPENAI_API_KEY": "synthetic-test-key",
        "EASYCAT_DATA_DIR": str(parent / "missing" / "data"),
        "EASYCAT_WS_HOST": "127.0.0.1",
    }
    try:
        process = await asyncio.create_subprocess_exec(
            "bash",
            str(REPO_ROOT / "docker" / "entrypoint.sh"),
            "true",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        try:
            _, stderr = await asyncio.wait_for(process.communicate(), timeout=5.0)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise
    finally:
        parent.chmod(0o700)

    assert process.returncode == 0
    assert b"cannot be created; nearest existing ancestor" in stderr


def test_websocket_browser_client_clears_scheduled_audio_on_barge_in():
    client = (REPO_ROOT / "examples" / "ws_browser_client.html").read_text(encoding="utf-8")

    assert 'msg.type === "clear"' in client
    assert "scheduledSources.delete(src)" in client
    assert "src.stop()" in client


def test_docker_env_secret_file_is_ignored_but_templates_are_allowed():
    gitignore = (REPO_ROOT / ".gitignore").read_text(encoding="utf-8").splitlines()
    dockerignore = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()

    assert ".env" in gitignore
    assert ".env.*" in gitignore
    assert "!.env.example" in gitignore
    assert "**/.env" in dockerignore
    assert "**/.env.*" in dockerignore
    assert "!**/.env.example" in dockerignore
    assert "**/*.pem" in dockerignore
    assert "**/*.key" in dockerignore


def test_dockerignore_excludes_local_cache_and_agent_state() -> None:
    dockerignore = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()

    for pattern in (
        ".hypothesis/",
        ".mypy_cache/",
        ".pytest_cache/",
        ".ruff_cache/",
        ".uv-cache/",
        ".agents/",
        ".codex",
        ".codex/",
        ".claude/",
        ".pipecat-bench/",
        ".coverage",
        ".coverage.*",
        "coverage.xml",
        "htmlcov/",
        "site/",
    ):
        assert pattern in dockerignore


def test_dockerfile_default_extras_cover_ws_server_golden_path() -> None:
    extras = _dockerfile_default_extras()
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    ws_server = REPO_ROOT / "examples" / "ws_server.py"

    assert extras <= set(pyproject["project"]["optional-dependencies"])
    assert _uses_default_openai_providers(ws_server)
    assert "openai" in extras
    assert "openai-agents" in extras


def test_docker_base_images_are_digest_pinned_and_tracked_by_dependabot() -> None:
    dockerfile = (REPO_ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    references = [line.split()[1] for line in dockerfile.splitlines() if line.startswith("FROM ")]

    assert len(references) == 2
    for reference in references:
        tagged_image, separator, digest = reference.partition("@sha256:")
        assert separator
        assert ":" in tagged_image.rsplit("/", 1)[-1]
        assert len(digest) == 64
        assert all(character in "0123456789abcdef" for character in digest)

    dependabot = (REPO_ROOT / ".github" / "dependabot.yml").read_text(encoding="utf-8")
    docker_updates = dependabot.split('- package-ecosystem: "docker"', 1)[1].split(
        "\n  - package-ecosystem:", 1
    )[0]
    assert 'directory: "/docker"' in docker_updates
    assert 'interval: "weekly"' in docker_updates
    assert "default-days: 7" in docker_updates


def test_docker_builder_and_runtime_use_the_same_python_minor() -> None:
    dockerfile = (REPO_ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    stages = {
        stage: version
        for version, stage in re.findall(
            r"^FROM python:(\d+\.\d+)-\S+ AS (builder|runtime)$",
            dockerfile,
            re.MULTILINE,
        )
    }

    assert stages["builder"] == stages["runtime"]


def test_docker_builder_pins_a_supported_uv_binary() -> None:
    dockerfile = (REPO_ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")
    match = re.search(
        r"^COPY --from=ghcr\.io/astral-sh/uv:(\d+\.\d+\.\d+)@sha256:([0-9a-f]{64}) "
        r"/uv /uvx /bin/$",
        dockerfile,
        re.MULTILINE,
    )
    required = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"][
        "uv"
    ]["required-version"]

    assert match is not None
    assert Version(match.group(1)) in SpecifierSet(required)


def test_ws_supervisor_server_example_imports():
    from examples import ws_supervisor_server

    assert callable(ws_supervisor_server.main)


def test_ws_supervisor_server_defaults_to_loopback(monkeypatch: pytest.MonkeyPatch):
    from examples import ws_supervisor_server

    monkeypatch.delenv("EASYCAT_WS_CALLER_HOST", raising=False)
    monkeypatch.delenv("EASYCAT_WS_SUPERVISOR_HOST", raising=False)

    settings = ws_supervisor_server._load_settings()

    assert settings.caller_host == "127.0.0.1"
    assert settings.supervisor_host == "127.0.0.1"


def test_ws_supervisor_server_uses_configured_hosts(monkeypatch: pytest.MonkeyPatch):
    from examples import ws_supervisor_server

    monkeypatch.setenv("EASYCAT_WS_CALLER_HOST", "0.0.0.0")
    monkeypatch.setenv("EASYCAT_WS_SUPERVISOR_HOST", "127.0.0.1")

    settings = ws_supervisor_server._load_settings()

    assert settings.caller_host == "0.0.0.0"
    assert settings.supervisor_host == "127.0.0.1"


def test_ws_supervisor_client_supports_optional_token() -> None:
    html = (REPO_ROOT / "examples" / "ws_supervisor_client.html").read_text(encoding="utf-8")

    assert 'id="supervisorToken"' in html
    assert "auth_required" in html
    assert "subscribe.token = token" in html


def test_webrtc_observability_example_imports():
    pytest.importorskip("agents")
    import examples.webrtc_observability_server as webrtc_observability

    assert callable(webrtc_observability.main)


def test_webrtc_observability_debugger_url_is_validated():
    html = (REPO_ROOT / "examples/webrtc_static/webrtc_observability.html").read_text()

    assert "function safeDebuggerUrl(value)" in html
    assert 'parsed.protocol === "http:" || parsed.protocol === "https:"' in html
    assert "sameHost || loopbackPair" in html
    assert 'document.getElementById("debugger-frame").src = debuggerUrl' in html
    assert "const url = override ||" not in html


def test_webrtc_observability_client_forwards_signaling_token() -> None:
    client = (REPO_ROOT / "examples/webrtc_static/webrtc_client.html").read_text()
    observability = (REPO_ROOT / "examples/webrtc_static/webrtc_observability.html").read_text()

    assert 'new URLSearchParams(current.hash.replace(/^#/, ""))' in client
    assert 'current.searchParams.has("token")' in client
    assert 'current.searchParams.get("token")' not in client
    assert "Ignoring ?token= bootstrap" in client
    assert 'history.replaceState(null, "",' in client
    assert 'headers["Authorization"] = "Bearer " + authToken' in client
    assert 'fetch(baseUrl + "/config", { headers: authHeaders() })' in client
    assert 'headers: authHeaders({ "Content-Type": "application/json" })' in client
    assert 'const fragmentParams = new URLSearchParams(location.hash.replace(/^#/, ""))' in (
        observability
    )
    assert 'const signalingToken = fragmentParams.get("token") || ""' in observability
    assert 'const ignoredQueryToken = params.has("token")' in observability
    assert 'params.get("token")' not in observability
    assert 'webrtcFragment.set("token", signalingToken)' in observability
    assert "`#${webrtcHash}`" in observability
    assert 'document.getElementById("webrtc-frame").src =' in observability


@pytest.mark.parametrize(
    "path",
    ["webrtc_server.py", "webrtc_observability_server.py", "ec2_webrtc/deploy.sh"],
)
def test_webrtc_examples_show_the_signaling_token_only_in_the_url_fragment(path: str) -> None:
    """A query token would be sent to the server and written to access logs."""
    source = (REPO_ROOT / "examples" / path).read_text(encoding="utf-8")

    assert "#token=" in source
    assert "?token=" not in source
