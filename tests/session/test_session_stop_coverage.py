"""``Session.stop()`` behaviour that must always have a test, and where that test is.

``stop()`` runs against every other part of a session, so its tests are spread over
several files. Add a row when you add a guarantee. When you rename or move one of
these tests, update its row; do not delete the test without a replacement.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

# Test file -> {test: what stop() guarantees}.
STOP_COVERAGE = {
    "test_session_lifecycle_teardown.py": {
        "test_session_start_and_stop": "disconnects the transport of a started session",
        "test_session_stop_idempotent": "does nothing to a session that already stopped",
        "test_force_stop_cancels_in_progress_start_without_waiting_for_connect": (
            "force cancels a start that is still running"
        ),
        "test_force_stop_does_not_resurrect_after_cancel_resistant_connect": (
            "a start that ignores cancellation cannot bring the session back"
        ),
        "test_force_stop_preempts_hung_graceful_stop": (
            "force takes over from a graceful stop that hangs"
        ),
        "test_force_stop_from_runtime_owned_turn_task_closes_and_cancels_siblings": (
            "a stop called from inside a turn cancels the other work, not itself"
        ),
        "test_stop_join_propagates_cancellation_pending_before_entry": (
            "a caller that joins a running stop keeps its own cancellation"
        ),
        "test_cancelled_stop_blocks_restart_until_cleanup_retry": (
            "a cancelled stop blocks a restart until cleanup finishes"
        ),
        "test_failed_stop_blocks_restart_until_cleanup_retry": (
            "a failed stop blocks a restart until cleanup finishes"
        ),
        "test_session_teardown_closes_audio_providers": (
            "closes each owned audio provider, graceful or forced"
        ),
        "test_external_outbound_queue_survives_session_teardown": (
            "leaves an outbound queue that the caller owns open"
        ),
        "test_stop_unregisters_armed_emergency_export": "removes its emergency export hook",
        "test_graceful_stop_drains_barge_in_cleanup_before_provider_teardown": (
            "barge-in cleanup finishes while providers and the journal are still open"
        ),
        "test_session_teardown_finalizes_and_closes_journal": (
            "finalizes and closes the journal exactly once"
        ),
    },
    "test_session_stop_ordering.py": {
        "test_force_stop_signals_entire_task_cohort_before_awaiting_a_member": (
            "force signals every task before it waits for any of them"
        ),
        "test_stop_preserves_reviewed_partial_order": (
            "both modes keep the required order of the closing steps"
        ),
    },
    "test_session_streaming_behavior.py": {
        "test_graceful_stop_drains_application_prompt": "graceful lets a prompt finish",
        "test_graceful_stop_rejects_new_application_prompt_during_drain": (
            "graceful refuses a second prompt while it drains"
        ),
        "test_force_stop_cancels_application_prompt": "force cancels a running prompt",
    },
    "test_session_journal_accounting.py": {
        "test_stop_cancels_runtime_scoped_stt_pause_commit": (
            "graceful drains a delayed STT commit and records it"
        ),
        "test_force_stop_cancels_runtime_scoped_stt_pause_commit": (
            "force cancels a delayed STT commit and records it"
        ),
        "test_stop_keeps_sqlite_journal_and_bundle_readable": (
            "the journal and bundle export still work after a clean stop"
        ),
    },
    "test_session_event_bus_playback.py": {
        "test_failed_session_stop_releases_owned_event_handlers": (
            "a failed stop removes the session's own event handlers and no others"
        ),
    },
    "test_async_context_manager.py": {
        "test_aexit_calls_stop_force_true": "`async with` leaves through a forced stop",
        "test_wait_ended_wakes_when_session_shuts_down": (
            "wait_ended() returns once stop() has finished"
        ),
    },
    "test_preemptive.py": {
        "test_graceful_stop_cancels_preemptive_generation_before_agent_close": (
            "early agent work is cancelled before the agent closes"
        ),
    },
    "test_application_turns.py": {
        "test_send_text_rechecks_admission_after_waiting_for_prior_work": (
            "a text turn that waited checks again whether the session is stopping"
        ),
    },
}


@pytest.mark.parametrize("filename", STOP_COVERAGE)
def test_every_stop_guarantee_still_has_its_test(filename: str) -> None:
    source = Path(__file__).with_name(filename).read_text(encoding="utf-8")
    collected = set(re.findall(r"^(?:async )?def (test_\w+)", source, flags=re.MULTILINE))

    missing = {
        test: guarantee
        for test, guarantee in STOP_COVERAGE[filename].items()
        if test not in collected
    }
    assert not missing
