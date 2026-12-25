"""The Docker image: what it installs, how it starts, and what keeps it safe."""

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

from easycat import VoiceApp

REPO_ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = (REPO_ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8")


def test_the_image_installs_what_its_example_needs() -> None:
    installed = re.search(r'^ARG EXTRAS="(.+)"$', DOCKERFILE, re.MULTILINE)
    ws_server = (REPO_ROOT / "examples" / "ws_server.py").read_text(encoding="utf-8")
    documented = re.search(r"uv sync (--extra .+) --group dev", ws_server)

    assert installed is not None
    assert documented is not None
    assert installed.group(1) == documented.group(1)


def test_ws_server_reads_the_settings_that_the_docker_image_documents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pytest.importorskip("agents")
    settings: dict[str, object] = {}
    monkeypatch.setattr(VoiceApp, "run", lambda _app, _where, **options: settings.update(options))
    ws_server = REPO_ROOT / "examples" / "ws_server.py"

    for name in ("HOST", "PORT", "MAX_SESSIONS", "ALLOW_QUERY_TOKEN"):
        monkeypatch.delenv(f"EASYCAT_WS_{name}", raising=False)
    runpy.run_path(str(ws_server), run_name="__main__")
    assert settings == {
        "host": "127.0.0.1",
        "port": 8765,
        "max_sessions": 64,
        "allow_query_token": False,
    }

    monkeypatch.setenv("EASYCAT_WS_HOST", "0.0.0.0")
    monkeypatch.setenv("EASYCAT_WS_PORT", "9000")
    monkeypatch.setenv("EASYCAT_WS_MAX_SESSIONS", "10")
    monkeypatch.setenv("EASYCAT_WS_ALLOW_QUERY_TOKEN", "1")
    runpy.run_path(str(ws_server), run_name="__main__")
    assert settings == {
        "host": "0.0.0.0",
        "port": 9000,
        "max_sessions": 10,
        "allow_query_token": True,
    }


def test_compose_binds_ws_port_to_loopback_and_requires_token() -> None:
    compose = (REPO_ROOT / "docker" / "compose.yaml").read_text()

    assert "EASYCAT_SERVE_TOKEN: ${EASYCAT_SERVE_TOKEN:?set EASYCAT_SERVE_TOKEN" in compose
    assert 'EASYCAT_WS_ALLOW_QUERY_TOKEN: "1"' in compose
    assert '"127.0.0.1:8765:8765"' in compose
    assert '- "8765:8765"' not in compose


@pytest.mark.parametrize("status, expected", [(204, True), (302, False), (503, False)])
async def test_healthcheck_http_requires_2xx(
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
def test_healthcheck_probes_the_running_server(
    monkeypatch: pytest.MonkeyPatch, environ: dict[str, str], url: str
) -> None:
    for name in ("EASYCAT_WS_HOST", "EASYCAT_WS_PORT", "EASYCAT_HEALTH_URL"):
        monkeypatch.delenv(name, raising=False)
    for name, value in environ.items():
        monkeypatch.setenv(name, value)
    healthcheck = runpy.run_path(str(REPO_ROOT / "docker" / "healthcheck.py"))

    assert healthcheck["_health_url"]() == url


@pytest.mark.integration_socket
async def test_healthcheck_does_not_use_the_containers_proxy(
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


async def test_entrypoint_warns_when_journals_cannot_be_saved(
    tmp_path: Path,
) -> None:
    parent = tmp_path / "read-only"
    parent.mkdir()
    parent.chmod(0o500)
    if os.access(parent, os.W_OK):
        pytest.skip("current user can write through read-only mode bits")

    env = {
        **os.environ,
        "EASYCAT_DATA_DIR": str(parent / "missing" / "data"),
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
    assert b"journals will not be saved" in stderr


def test_env_secret_file_is_ignored_but_templates_are_allowed() -> None:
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


def test_base_images_are_digest_pinned_and_tracked_by_dependabot() -> None:
    references = [line.split()[1] for line in DOCKERFILE.splitlines() if line.startswith("FROM ")]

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


def test_builder_and_runtime_use_the_same_python_minor() -> None:
    stages = {
        stage: version
        for version, stage in re.findall(
            r"^FROM python:(\d+\.\d+)-\S+ AS (builder|runtime)$",
            DOCKERFILE,
            re.MULTILINE,
        )
    }

    assert stages["builder"] == stages["runtime"]


def test_builder_pins_a_supported_uv_binary() -> None:
    match = re.search(
        r"^COPY --from=ghcr\.io/astral-sh/uv:(\d+\.\d+\.\d+)@sha256:([0-9a-f]{64}) "
        r"/uv /uvx /bin/$",
        DOCKERFILE,
        re.MULTILINE,
    )
    required = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))["tool"][
        "uv"
    ]["required-version"]

    assert match is not None
    assert Version(match.group(1)) in SpecifierSet(required)
