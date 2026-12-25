"""Chapter 11: Check the settings and signals a production server relies on.

No server is started. ``crash.py`` tests what a journal keeps after a crash.

Dependencies:
    uv sync --group dev

Run:
    uv run python docs/using-easycat/11-production-ops/main.py
    uv run python docs/using-easycat/11-production-ops/main.py \
        --data-dir .easycat/tutorial/ch11
"""

from __future__ import annotations

import argparse
import json
import os
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory

from websockets.datastructures import Headers
from websockets.http11 import Request

from easycat import VoiceApp
from easycat.journal import (
    JournalRecordKind,
    ReadonlySqliteJournal,
    SqliteJournal,
    sweep_crashed_journals,
)
from easycat.server import BearerTokenAuth, CapacityGate, WebSocketServerConfig
from easycat.server import metrics as server_metrics
from easycat.server.health import OperationalEndpoints
from easycat.testing import ScriptedAgent, ScriptedSTT, ScriptedTTS, ScriptedVAD

SESSION_ID = "chapter-11-ops-checkpoint"


def parse_data_dir() -> Path | None:
    parser = argparse.ArgumentParser(description="Run the offline production-ops checkpoint.")
    parser.add_argument(
        "--data-dir",
        type=Path,
        help="Keep the SQLite journal under this EasyCat data directory.",
    )
    return parser.parse_args().data_dir


def check_process_policy() -> WebSocketServerConfig:
    # Scripted parts, so that the check is about the server and needs no key.
    app = VoiceApp(ScriptedAgent, stt=ScriptedSTT, tts=ScriptedTTS, vad=ScriptedVAD)
    config = WebSocketServerConfig(
        host="0.0.0.0",
        port=8080,
        serve_token="offline-checkpoint-token",
        max_sessions=2,
        drain_timeout_s=20.0,
    )
    # ``app.run`` makes the same check before it opens the port.
    assert app.check(config).ok
    os.environ.pop("EASYCAT_SERVE_TOKEN", None)  # Pretend that somebody forgot the token.
    open_to_all = app.check(replace(config, serve_token=None))
    assert [problem.kind for problem in open_to_all.problems] == ["unsafe-bind"]
    print("PASS policy: a public server has a token, a limit of callers, and time to drain")
    return config


def check_health_and_metrics(config: WebSocketServerConfig) -> None:
    gate: CapacityGate[int] = CapacityGate(config.max_sessions)
    endpoints = OperationalEndpoints(gate, auth=BearerTokenAuth(token=config.serve_token))

    def ask(path: str, headers: Headers | None = None) -> tuple[int, dict[str, object]]:
        """Ask what a running WebSocket server would answer to this GET request."""
        response = endpoints.answer_handshake(Request(path, headers or Headers()))
        assert response is not None
        return response.status_code, json.loads(response.body)

    assert ask("/health/ready") == (200, {"status": "ok"})
    assert gate.try_acquire() and gate.try_acquire()
    assert ask("/health/ready") == (503, {"status": "not_ready", "reasons": ["at_capacity"]})
    gate.release()
    gate.start_draining()
    assert ask("/health/ready") == (503, {"status": "not_ready", "reasons": ["draining"]})
    # A server that is only full or draining must not be restarted.
    assert ask("/health/live") == (200, {"status": "ok"})

    assert ask("/metrics")[0] == 401
    status, counts = ask("/metrics", Headers(Authorization=f"Bearer {config.serve_token}"))
    assert (status, counts["active_sessions"]) == (200, 1)
    try:
        server_metrics.record_request(
            "/health/ready?token=secret",
            duration_s=0.01,
            server_state="serving",
        )
    except ValueError as exc:
        assert "enumerated route template" in str(exc)
    else:
        raise AssertionError("a raw path reached the metric-label surface")
    print("PASS health: draining fails readiness and raw metric paths are rejected")


def check_durable_postmortem(data_dir: Path) -> Path:
    journal = SqliteJournal(SESSION_ID, data_dir=data_dir)
    journal.append(
        kind=JournalRecordKind.EVENT,
        name="deployment_started",
        session_id=SESSION_ID,
        data={"revision": "offline-demo", "environment": "test"},
    )
    journal.append(
        kind=JournalRecordKind.METRIC,
        name="readiness_checked",
        session_id=SESSION_ID,
        data={"ready": True, "active_sessions": 2},
    )
    db_path = journal.db_path
    journal.close()

    postmortem = ReadonlySqliteJournal(db_path)
    records = postmortem.read()
    assert [record.name for record in records] == ["deployment_started", "readiness_checked"]
    assert postmortem.degraded is False
    assert sweep_crashed_journals(data_dir) == 0
    assert (
        postmortem.append(
            kind=JournalRecordKind.EVENT,
            name="late_write",
            session_id=SESSION_ID,
        )
        == -1
    )
    print("PASS durability: clean SQLite journal reopened as a read-only postmortem")
    return db_path


def checkpoint(data_dir: Path | None) -> None:
    context = TemporaryDirectory(prefix="easycat-ch11-") if data_dir is None else nullcontext()
    with context as temporary:
        root = data_dir or Path(temporary)
        config = check_process_policy()
        check_health_and_metrics(config)
        db_path = check_durable_postmortem(root)
        if data_dir is not None:
            print(f"Journal: {db_path}")


def main() -> None:
    checkpoint(parse_data_dir())


if __name__ == "__main__":
    main()
