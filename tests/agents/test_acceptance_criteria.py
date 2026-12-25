"""WS2A acceptance criteria tests that don't require live SDK mocks.

AC2.13: FrameworkStateSnapshot safety and JSON-safety
AC2.17: Handoff record triple verification
AC2.18: FrameworkStateSnapshot safe-default write-filter enforcement
AC2.19: AgentTurnInput.from_text() direct invoke on bridges
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pytest

from easycat.agents.base import (
    ExecutionCursor,
    UnitKind,
)
from easycat.journal import InMemoryRingBuffer
from easycat.journal.records import JournalRecordKind
from tests.agents._recorder_support import make_recorder

# ── AC2.13: FrameworkStateSnapshot safety ────────────────────────


# ── AC2.17: Handoff record triple ────────────────────────────────


# ── AC2.19: AgentTurnInput.from_text() direct invoke ─────────────


class _SimpleWorkflow:
    async def on_user_turn(self, text: str) -> str:
        return f"Response: {text}"


class _DeepWorkflow:
    async def on_user_turn(
        self, text: str, *, recorder=None, cancel_token=None
    ) -> AsyncIterator[str]:
        yield f"Deep: {text}"


# ── AC2.6d: Graph mode convention validation ─────────────────────


class TestPydanticAIBridgeConventionValidation:
    """AC2.6d — construction-time BridgeConfigurationError."""

    def test_missing_convention_slot_raises(self):
        """State without _easycat_event_handler raises at construction."""
        from dataclasses import dataclass

        from easycat.agents.base import BridgeConfigurationError

        @dataclass
        class BadState:
            value: str = ""

        class MockGraph:
            pass

        with pytest.raises(BridgeConfigurationError, match="_easycat_event_handler"):
            from easycat.agents.pydantic_ai import PydanticAIBridge

            PydanticAIBridge(
                graph=MockGraph(),
                state_factory=BadState,
                initial_node_factory=lambda text, state: None,
            )


# ── AC2.18: FrameworkStateSnapshot safe-default write-filter ─────


class TestFrameworkSnapshotSafeDefaultPath:
    """AC2.18 — secret-named fields in data dicts are scrubbed before journal write."""

    def test_api_key_field_scrubbed_from_journal(self):
        """Inject an API-key-shaped field name and assert it doesn't reach the journal."""
        journal = InMemoryRingBuffer(capacity=1000)
        rec = make_recorder(journal)

        # Record a unit entry whose data we control, then manually
        # write a record with a secret-bearing field name via the
        # recorder's internal path.
        cursor = ExecutionCursor(
            unit_id="test-scrub",
            unit_kind=UnitKind.AGENT,
            display_name="TestAgent",
        )
        rec.record_unit_entered(cursor)
        rec.record_unit_exited(cursor, reason=None)

        # Now write a record with secret-shaped keys through _append.
        rec._append(
            kind=JournalRecordKind.FRAMEWORK_TRANSITION,
            name="state_snapshot",
            data={
                "state_ref": "state:test",
                "agent_name": "TestAgent",
                "api_key": "sk-secret-12345",
                "auth_header": "Bearer abc",
                "safe_field": "visible",
            },
        )

        records = journal.read()
        snapshot_records = [r for r in records if r.name == "state_snapshot"]
        assert len(snapshot_records) == 1

        data = snapshot_records[0].data
        assert "safe_field" in data
        assert "agent_name" in data
        assert "api_key" not in data
        assert "auth_header" not in data

    def test_secret_fragments_all_scrubbed(self):
        """All secret-adjacent fragment patterns are caught."""
        journal = InMemoryRingBuffer(capacity=1000)
        rec = make_recorder(journal)

        rec._append(
            kind=JournalRecordKind.FRAMEWORK_TRANSITION,
            name="test_scrub",
            data={
                "my_secret": "hidden",
                "access_token": "hidden",
                "db_password": "hidden",
                "credential_file": "hidden",
                "display_name": "visible",
            },
        )

        records = journal.read()
        data = records[0].data
        assert "display_name" in data
        assert "my_secret" not in data
        assert "access_token" not in data
        assert "db_password" not in data
        assert "credential_file" not in data
