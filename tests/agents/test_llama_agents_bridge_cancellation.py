"""LlamaAgents cancellation helper tests."""

from __future__ import annotations

from ._llama_agents_bridge_support import (
    asyncio,
    pytest,
)


@pytest.mark.asyncio
async def test_bounded_cancel_survivor_remains_scope_owned(monkeypatch):
    from easycat.agents import llama_agents as llama_module
    from easycat.agents.llama_agents import LlamaAgentsBridge

    monkeypatch.setattr(llama_module, "_POST_CANCEL_AWAIT_TIMEOUT", 0.01)
    bridge = LlamaAgentsBridge(workflow=object(), display_name="test")
    started = asyncio.Event()
    release = asyncio.Event()

    async def cleanup() -> None:
        started.set()
        await release.wait()

    await bridge._best_effort_cancel(
        cleanup(),
        task_name="easycat-llama-test-cancel",
    )

    assert started.is_set()
    owned = bridge._cancel_cleanup_task_scope.tasks()
    assert len(owned) == 1
    assert owned[0].get_name() == "easycat-llama-test-cancel"

    release.set()
    await asyncio.gather(*owned)
    await asyncio.sleep(0)
    assert bridge._cancel_cleanup_task_scope.tasks() == ()
