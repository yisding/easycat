"""Canonical defaults for bounded lifecycle cleanup.

Only concrete lifecycle-policy defaults belong here. Provider and transport
protocol bounds stay with their protocols, while publicly configurable
lifecycle fields import their default values from this module.
"""

from __future__ import annotations

from typing import Final

# Let an agent generator run its immediate post-``done`` cleanup without
# permitting a broken stream to hold turn finalization indefinitely.
AGENT_POST_DONE_STREAM_DRAIN_TIMEOUT_S: Final = 0.01

# A Llama WorkflowHandler has already received its normal cancellation request;
# this is the final safety net for a non-cooperative workflow step.
LLAMA_POST_CANCEL_AWAIT_TIMEOUT_S: Final = 2.0

# Close one MCP server that EasyCat connected for the OpenAI Agents SDK. The MCP
# client first gives a stdio server two seconds to exit after closing its stdin.
OPENAI_AGENTS_MCP_CLEANUP_TIMEOUT_S: Final = 5.0

# Give a terminal Remote Responses SSE stream a brief opportunity to reach EOF
# and close its nested line reader.
REMOTE_RESPONSES_COMPLETED_STREAM_DRAIN_TIMEOUT_S: Final = 0.05

# Wait for queued audio and the active transport write before turn teardown.
SESSION_AUDIO_DRAIN_TIMEOUT_S: Final = 2.0

# Extend local-speaker drain by a small scheduling/buffer margin.
SESSION_AUDIO_PLAYOUT_MARGIN_S: Final = 0.5

# Once the caller is cancelled, bound the protected first-frame transport send.
SESSION_INLINE_SEND_TIMEOUT_S: Final = 0.5

# Reap or terminate a cancelled inline send in short bounded stages.
SESSION_INLINE_SEND_CANCEL_GRACE_TIMEOUT_S: Final = 0.1

# A forced stop must not remain behind startup code that ignores cancellation.
SESSION_FORCE_START_LOCK_TIMEOUT_S: Final = 0.5

# Once the caller is cancelled, bound joining rejected-start STT cleanup. The
# join and cancel-grace budgets together must fit inside the force-start-lock
# timeout so rejected startup cannot outlive that ownership handoff.
SESSION_STT_REJECTION_CLEANUP_JOIN_TIMEOUT_S: Final = 0.4

# Reap a cancelled rejected-start STT cleanup task in one short bounded stage.
SESSION_STT_REJECTION_CLEANUP_CANCEL_GRACE_TIMEOUT_S: Final = 0.05

# Give a superseded graceful stop a bounded opportunity to unwind.
SESSION_SUPERSEDED_STOP_TIMEOUT_S: Final = 0.5

# Bound transport audio cutoff during barge-in cleanup.
SESSION_BARGE_IN_CUTOFF_TIMEOUT_S: Final = 0.4

# Drain a cancelled ``on_turn_ended`` before its successor runs the agent, so a
# cancellation-resistant predecessor cannot overlap the next turn's ``run()``.
SESSION_TURN_ENDED_PREDECESSOR_DRAIN_TIMEOUT_S: Final = 2.0

# Bound graceful prompt wait during session stop. A spoken prompt has finished
# once it has been heard, like any other reply.
SESSION_GRACEFUL_PROMPT_TIMEOUT_S: Final = 10.0

# Let the caller hear the reply in progress during a graceful session stop.
# Together with the prompt budget it stays inside ``SERVER_DRAIN_TIMEOUT_S``, so a
# draining server still closes the session cleanly instead of forcing it.
SESSION_GRACEFUL_SPOKEN_TURN_TIMEOUT_S: Final = 10.0

# Briefly drain a superseded application prompt before abandoning its cleanup.
SESSION_APPLICATION_PROMPT_CANCEL_DRAIN_TIMEOUT_S: Final = 0.1

# Let Litestream exit cleanly after SIGTERM before escalating to SIGKILL.
JOURNAL_LITESTREAM_TERMINATE_TIMEOUT_S: Final = 5.0

# Bound process reaping after Litestream is forcibly killed.
JOURNAL_LITESTREAM_KILL_TIMEOUT_S: Final = 2.0

# Join Litestream's stderr-drain thread before releasing its pipe.
JOURNAL_LITESTREAM_STDERR_JOIN_TIMEOUT_S: Final = 2.0

# Bound libSQL's background sync-thread shutdown before final synchronization.
JOURNAL_LIBSQL_SYNC_THREAD_JOIN_TIMEOUT_S: Final = 5.0

# Drain in-flight WebRTC delivery events before cancelling their worker.
WEBRTC_AUDIO_ACLOSE_TIMEOUT_S: Final = 5.0

# Bound cancellation of an active WebRTC offer during disconnect.
WEBRTC_OFFER_CANCEL_DRAIN_TIMEOUT_S: Final = 0.5

# Default grace period exposed by multi-session server configurations.
SERVER_DRAIN_TIMEOUT_S: Final = 30.0

# Default hard bound exposed by multi-session server configurations.
SERVER_FORCE_SHUTDOWN_TIMEOUT_S: Final = 10.0

# The standalone WebRTC helper historically uses a shorter hard-shutdown cap.
STANDALONE_WEBRTC_FORCE_SHUTDOWN_TIMEOUT_S: Final = 5.0
