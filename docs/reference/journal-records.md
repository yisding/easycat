# Journal records

EasyCat writes down what happens in a session, one record after another: the journal. This page lists every kind of
record. [Observability](../observability.md) shows the commands that read them, and `session.journal.read()` returns
them in Python.

| Field | Type | What it is |
|---|---|---|
| `sequence` | `int` | The place in the journal, counted from 1. |
| `session_id` | `str` | The session. |
| `turn_id` | `str or null` | The turn, if the record belongs to one. |
| `name` | `str` | What happened: a name from the tables below. |
| `kind` | `JournalRecordKind` | The sort of record. |
| `timing` | `TimingInfo` | Three clocks in nanoseconds: the time of day, a clock that only goes forward, and CPU time. |
| `data` | `dict[str, Any]` | The details, as listed below. |
| `error` | `ErrorInfo or null` | The exception, if there was one. |
| `input_ref`, `output_ref` | `str or null` | The sound or the state that belongs to the record, stored apart from it. |

A required key is always there. An optional key is missing when nobody knows the value. Redaction replaces a value and
keeps its key.

## Pipeline Records

All stages use the names `stage_start`, `stage_complete` and `stage_error`. The optional keys depend on the stage.

| Name | Kind | Required `data` keys | Optional or variant `data` keys |
|---|---|---|---|
| `aec_reference_frame` | `EVENT` | `stage: str`, `audio_bytes: int` | `sample_rate: int`, `channels: int`, `sample_width: int`, `encoding: str`, `duration_ms: number` |
| `agent_failure_fallback` | `EVENT` | `text: str`, `error_type: str` | - |
| `agent_usage` | `EVENT` | `run_id: str`; at least one token-count key | `provider: str`, `model: str`, `input_tokens: int`, `output_tokens: int`, `cached_input_tokens: int` |
| `interruption_note` | `EVENT` | `stage: str`, `note: str` | - |
| `markdown_stripped` | `EVENT` | `phase: str`, `changed: bool`, `original_text: str`, `stripped_text: str` | - |
| `provider_versions` | `EVENT` | - | Dynamic provider-role keys such as `stt`, `tts`, `transport`, `vad`, `noise_reducer`, `echo_canceller`, and `agent`; each value is a version-info mapping. |
| `replace_last_assistant_text` | `EVENT` | `stage: str`, `text: str` | - |
| `stage_complete` | `EVENT` | `stage: str` | `state_before: str`, `state_after: str`, `elapsed_ms: number`, `response: str`, `audio_bytes: int`, audio-format keys, `delivered: bool`, `events: list`, `prediction: Any`, `probability: number`, `frame_count: int`, `total_bytes: int` |
| `stage_error` | `EVENT` | `stage: str`, `error: str`, `elapsed_ms: number` | `state_before: str`, `input_sequence: int`, `input_record_ref: str` |
| `stage_start` | `EVENT` | `stage: str` | `state_before: str`, `input: Any`, `input_format: str`, `audio_bytes: int`, `sample_rate: int`, `channels: int`, `sample_width: int`, `encoding: str` |
| `stt_segment_commit_requested` | `EVENT` | `segment_index: int`, `transcript_text: str`, `pending_commit_bytes: int or null` | - |
| `stt_segment_commit_result` | `EVENT` | `segment_index: int`, `committed: bool`, `transcript_text: str` | - |
| `stt_segment_final` | `EVENT` | `segment_index: int`, `text: str`, `track: str or null`, `transcript_text: str` | `confidence: number`, `word_timestamps: list` |
| `text_turn_latency_ms` | `METRIC` | `value: number`, `surface: str` | - |
| `tts_frame` | `EVENT` | `stage: str`, `audio_bytes: int`, `frame_index: int` | `sample_rate: int`, `channels: int`, `sample_width: int`, `encoding: str`, `duration_ms: number` |
| `tts_payload_prepared` | `EVENT` | `is_streaming: bool`, `is_final: bool`, `changed: bool`, `original_text: str`, `original_format: str`, `prepared_text: str`, `prepared_format: str`, `processors: list[str]`, `ssml_downgraded: bool` | - |
| `turn_total_latency_ms` | `METRIC` | `value: number`, `from: str`, `to: str` | - |

## Session Event Records

Most of the [events](events.md) of a session are also records.

| Name | Kind | Required `data` keys | Optional or variant `data` keys |
|---|---|---|---|
| `agent_delta` | `EVENT` | - | Text form: `text: str` and optional `type: str`, `part_index: int`, `replacement: bool`; tool form: `type: str`, `tool_name: str`, `call_id: str`, or `result: Any`. |
| `agent_final` | `EVENT` | `text: str` | `structured_output: Any` |
| `agent_request_started` | `EVENT` | - | - |
| `bot_started_speaking` | `EVENT` | - | - |
| `bot_stopped_speaking` | `EVENT` | - | - |
| `call_answered` | `EVENT` | `call_sid: str` | `answered_by: str` |
| `call_ended` | `EVENT` | `call_sid: str` | `duration_s: number`, `disposition: str`, `number: str` |
| `call_failed` | `EVENT` | `call_sid: str`, `reason: str` | `sip_code: int`, `number: str` |
| `call_screening` | `EVENT` | `call_sid: str`, `platform: str` | - |
| `error` | `EVENT` | `stage: str`; top-level `error` is present | `provider: str`, `code: str`, `elapsed_ms: number`, `sequence: int`, `record_ref: str` |
| `interruption` | `CONTROL` | - | - |
| `playback_mark_ack` | `EVENT` | - | `mark_name: str` |
| `session_action_completed` | `EVENT` | `action: object`, `executor: str`, `result: object` | Sensitive action/result values can be redacted. |
| `session_action_failed` | `EVENT` | `action: object`, `error: str` | `executor: str`; sensitive action values can be redacted. |
| `session_action_requested` | `EVENT` | `action: object` | Sensitive action values can be redacted. |
| `session_action_started` | `EVENT` | `action: object`, `executor: str` | Sensitive action values can be redacted. |
| `stt_final` | `EVENT` | `text: str` | `track: str` |
| `stt_partial` | `EVENT` | `text: str` | `track: str` |
| `supervisor_listener_attached` | `EVENT` | `listener_id: int`, `queue_size: int` | - |
| `supervisor_listener_detached` | `EVENT` | `listener_id: int`, `dropped_frames: int`, `reason: str` | - |
| `tool_call_delta` | `EVENT` | `call_id: str`, `delta: str` | - |
| `tool_call_result` | `EVENT` | `call_id: str`, `result: str` | - |
| `tool_call_started` | `EVENT` | `tool_name: str`, `call_id: str` | - |
| `transport_degraded` | `EVENT` or `CONTROL` | `reason: str`, `detail: str`, `fatal: bool` | `provider: str`. A fatal one is a `CONTROL` record. |
| `tts_audio` | `EVENT` | `audio_bytes: int`, `duration_ms: number`, `sample_rate: int`, `channels: int`, `sample_width: int`, `encoding: str`, `bypass_gate: bool` | - |
| `tts_markers` | `EVENT` | `markers: list` | - |
| `turn_ended` | `EVENT` | - | - |
| `turn_started` | `EVENT` | - | - |
| `vad_start_speaking` | `EVENT` | - | - |
| `vad_stop_speaking` | `EVENT` | - | - |
| `ws_reconnect_attempt` | `EVENT` | - | `provider: str`, `attempt: int` |
| `ws_reconnect_failure` | `EVENT` | - | `provider: str`, `error: str` |
| `ws_reconnect_success` | `EVENT` | - | `provider: str` |

## Runtime Control Records

| Name | Kind | Required `data` keys | Optional or variant `data` keys |
|---|---|---|---|
| `assistant_interruption_notified` | `EVENT` | `source: str`, `mode: str`, `text_spoken: str`, `notified: bool` | - |
| `audio_queue_drop` | `EVENT` | `queue: str`, `kind: str`, `queue_len: int`, `total_drops: int` | - |
| `dtmf_tones_completed` | `EVENT` | `mark_name: str or null`, `outcome: str` | `outcome` is `played`, `timeout`, `disconnected` or `estimated`. The digits are never recorded. |
| `dtmf_tones_sent` | `EVENT` | `tone_count: int`, `duration_ms: int`, `mark_name: str or null`, `transport_kind: str`, `fence: bool` | `tone_count` leaves out the pauses `w` and `W`. The digits are never recorded. |
| `pipeline_heartbeat` | `EVENT` | `interval_ms: int`, `loop_lag_ms: number`, `outbound_queue_len: int`, `outbound_queue_drops: int` | - |
| `task_cancelled` | `EVENT` | `task_name: str` | - |
| `task_completed` | `EVENT` | `task_name: str` | - |
| `task_raised` | `EVENT` | `task_name: str`, `exc_type: str` | - |
| `task_rejected` | `EVENT` | `task_name: str`, `reason: str` | - |
| `task_scheduled` | `EVENT` | `task_name: str` | - |
| `turn_state_changed` | `EVENT` | `from: str`, `to: str`, `reason: str or null` | - |
| `warmup_completed` | `EVENT` | `elapsed_ms: number`, `components: list[object]` | Each component has `component: str` and `elapsed_ms: number`. |
| `warmup_failed` | `CONTROL` | `component: str`, `elapsed_ms: number`, `exc_type: str` | - |

## Agent Bridge Records

| Name | Kind | Required `data` keys | Optional or variant `data` keys |
|---|---|---|---|
| `cancellation_boundary` | `FRAMEWORK_TRANSITION` | `run_id: str`, `cancellation_mode: str`, `boundary_reason: str or null` | - |
| `framework_error` | `FRAMEWORK_TRANSITION` | `run_id: str`; top-level `error` is present | - |
| `framework_handoff` | `FRAMEWORK_TRANSITION` | `run_id: str`, `from_unit: str or null`, `to_unit: str`, `handoff_reason: str or null` | - |
| `interruption_apply_failed` | `FRAMEWORK_TRANSITION` | `run_id: str`, `mutation_kind: str`, `pre_state_ref: str or null`, `post_state_ref: str or null` | Top-level `error` can be present. |
| `state_committed` | `FRAMEWORK_TRANSITION` | `run_id: str`, `mutation_kind: str`, `pre_state_ref: str or null`, `post_state_ref: str or null`, `direction: str` | - |
| `state_snapshot` | `FRAMEWORK_TRANSITION` | `run_id: str`, `state_ref: str` | `output_ref` is the stored snapshot. |
| `tool_phase_changed` | `FRAMEWORK_TRANSITION` | `run_id: str`, `phase: str`, `tool_name: str`, `args_ref: str or null`, `result_ref: str or null`, `call_id: str or null` | - |
| `unit_entered` | `FRAMEWORK_TRANSITION` | `run_id: str`, `unit_id: str`, `unit_kind: str`, `display_name: str`, `parent_unit_id: str or null`, `committable: bool`, `direction: str` | - |
| `unit_exited` | `FRAMEWORK_TRANSITION` | `run_id: str`, `unit_id: str`, `unit_kind: str`, `display_name: str`, `committable: bool`, `exit_reason: str or null`, `direction: str` | - |

## Records of the Journal Itself

| Name | Kind | Required `data` keys | Optional or variant `data` keys |
|---|---|---|---|
| `buffer_overflow` | `CONTROL` | `dropped_from: str` | `gap: int`, when `session.journal.follow()` was too slow |
| `journal_degraded` | `DEGRADED` | `error_type: str`, `error_message: str` | The journal itself failed. Its `sequence` is `-1`. `session.journal.degraded` tells you while the session runs. |
| `recovered_session` | `RECOVERY` | `recovered_record_count: int`, `original_session_id: str` | The program died during this session, and the recording was repaired later. Its `sequence` is `0`. |

## Records of Your Own

`session.record("app.order_found", data={"order": "42"})` adds a record. Its name must start with `app.`, and `data` holds
what JSON can hold. It belongs to the current turn unless you pass `turn_id`, where `None` means no turn. The records are
redacted like all others. After `session.stop()` the journal can only be read, so `record` raises a `RuntimeError`.

## Contract Guard

`easycat.journal.record_contracts` names every record with its kinds and its required keys, and
`tests/journal/test_journal_record_contract.py` compares it with the source and with this page. When you add a record,
change all three.
