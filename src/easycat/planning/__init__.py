"""``easycat.planning`` — the provider/capability planner (M6b).

The planner is the static, side-effect-free counterpart to ``create_session``:
it resolves all seven pipeline roles (``stt`` / ``tts`` / ``vad`` / ``transport``
/ ``agent`` / ``noise_reducer`` / ``echo_canceller``) from an ``EasyConfig`` (or
a manifest ``VoiceProfile``) and reports missing env vars / missing optional
extras / incompatible combos WITHOUT instantiating any provider or importing a
heavy SDK. It feeds ``easycat plan --json``, the ``/plan`` endpoint, and the
M6b ``/health/ready`` manifest-loaded + plan-no-blocking-errors checks.

Metadata sourcing (per the M6b spec):

* **stt / tts** — REUSE the STT/TTS :class:`~easycat._provider_catalog.ProviderCatalog`.
* **vad / noise_reducer / echo_canceller** — use provider catalogs for
  third-party extensions and declarative built-in fallback metadata.
* **transport / agent** — use declarative built-in metadata in
  :mod:`easycat.planning.transport_registry`.

Every role is resolved exactly ONCE, in the private
:mod:`easycat.planning._resolution`, which returns a typed
``ResolvedConfiguration``; ``build_provider_plan`` is a pure projection of that
result into :class:`ProviderPlan`. The built-in decision path is genuinely pure,
but ``ProviderCatalog.discover()`` and ``probe_module_for_extra`` reach installed
entry points and therefore execute third-party module-level code — the one
documented side effect on the planning path.

A role ``create_session`` builds NOTHING for is reported ``provider="off"``
with ``capabilities={"disabled"}`` and no extra, so its install extra is not a
blocking gap. That covers a disabled ``noise_reducer``.

The ``vad`` role carries ``barge_in_only`` instead of ``endpointing`` when the
STT declares ``native_endpointing`` and nothing (smart turn, push-to-talk, the
voicemail detector) takes endpointing back from it
(:func:`easycat._pipeline_decisions.auto_turn_from_stt_final`). The session then
uses the VAD only to notice the caller interrupting the bot, and builds it best
effort, so a missing VAD extra or SDK is a degraded warning, not a blocking gap.

The planner-vs-``create_session`` PARITY TEST is the required gate: the
manifest/plan readiness checks may only ship once parity is green.

This is a *submodule* export (``import easycat.planning``); it does NOT count
against the top-level ``easycat.__all__`` cap (only top-level ``VoiceApp`` does).
Import weight stays light: provider catalogs are imported LAZILY inside
:func:`build_provider_plan`, so ``import easycat.planning`` pulls no aiohttp and
no heavy provider SDK.
"""

from __future__ import annotations

from easycat.planning.provider_plan import (
    ProviderPlan,
    ProviderSelection,
    Role,
    build_provider_plan,
    plan_to_dict,
    selection_to_dict,
)
from easycat.planning.selection import (
    build_manifest_plan,
    load_selected_profile,
    plan_issues,
    plan_selected_profile,
    selection_error,
    selection_issue,
)
from easycat.planning.transport_registry import (
    BUILTIN_BACKEND_ROLES,
    EXTRA_PROBE_MODULE,
    NON_CATALOG_ROLES,
    RoleBackend,
)

__all__ = [
    "BUILTIN_BACKEND_ROLES",
    "EXTRA_PROBE_MODULE",
    "NON_CATALOG_ROLES",
    "ProviderPlan",
    "ProviderSelection",
    "Role",
    "RoleBackend",
    "build_manifest_plan",
    "build_provider_plan",
    "load_selected_profile",
    "plan_issues",
    "plan_selected_profile",
    "plan_to_dict",
    "selection_error",
    "selection_issue",
    "selection_to_dict",
]
