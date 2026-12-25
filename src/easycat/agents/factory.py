"""Agent auto-detection and bridge construction."""

from __future__ import annotations

import inspect
import sys
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Any

from easycat.agents._helpers import merge_runnable_configs
from easycat.agents.base import AgentBridge, BridgeInputError


@dataclass(frozen=True, slots=True)
class _AgentDetector:
    predicate: Callable[[Any], bool]
    bridge_factory: Callable[[Any], AgentBridge]


#: Makes the bridge for an agent that was recognized.
_MakeBridge = Callable[[], AgentBridge]
#: Recognizes the agents of one framework, given the agent and the ``model`` setting.
#: It raises :class:`BridgeInputError` for an agent of the framework that cannot be used.
_AgentAdapter = Callable[[Any, str | None], _MakeBridge | None]


_AGENT_DETECTORS: list[_AgentDetector] = []


def register_agent_detector(
    predicate: Callable[[Any], bool],
    bridge_factory: Callable[[Any], AgentBridge],
) -> None:
    """Make ``VoiceApp`` accept an agent of your own framework.

    ``bridge_factory(agent)`` makes the bridge of each agent for which
    ``predicate(agent)`` is true. Your detectors run in the order of registration, and
    before the ones for the built-in frameworks.
    """
    _AGENT_DETECTORS.append(_AgentDetector(predicate, bridge_factory))


def clear_agent_detectors() -> None:
    """Remove all detectors registered via :func:`register_agent_detector`."""
    _AGENT_DETECTORS.clear()


def auto_adapt_agent(agent: Any, *, model: str | None = None) -> Any:
    """Return the bridge for an agent of a known framework.

    A bridge, an ``AgentRunner``, and an object with ``async def run(text)`` come back as
    they are. Raises :class:`BridgeInputError` for an agent of a known framework that
    cannot be used, such as a LangGraph graph without a checkpointer.
    """
    # An AgentRunner is a bridge itself, so this comes before the search for a bridge.
    # Otherwise ``AgentRunner(raw_framework_agent)`` would fail on the first turn, when
    # the runner calls ``run()`` of the framework's agent.
    from easycat.agents.runner import AgentRunner

    if isinstance(agent, AgentRunner):
        adapted_inner = auto_adapt_agent(agent._agent, model=model)
        if adapted_inner is not agent._agent:
            agent._agent = adapted_inner
            agent._is_bridge = isinstance(adapted_inner, AgentBridge)
        return agent

    make_bridge = _find_bridge(agent, model)
    return agent if make_bridge is None else make_bridge()


def why_not_an_agent(agent: Any) -> str | None:
    """Say why ``agent`` cannot answer in a conversation, or return ``None`` if it can.

    It makes no bridge and runs nothing, so that a bot can be checked before it starts.
    """
    if isinstance(agent, AgentBridge):
        return None
    try:
        if _find_bridge(agent, None) is not None:
            return None
    except BridgeInputError as error:
        return str(error)
    run = getattr(agent, "run", None)
    if inspect.iscoroutinefunction(run):
        return None
    name = type(agent).__name__
    if callable(run):
        return f"{name}.run must be async. Write it as `async def run(self, text)`."
    return (
        f"{name} is not an agent. Pass an agent of the OpenAI Agents SDK, PydanticAI, "
        "LangChain, LangGraph or LlamaIndex, a bridge from easycat.agents, or an object "
        "with `async def run(self, text)`."
    )


def _find_bridge(agent: Any, model: str | None) -> _MakeBridge | None:
    """Find what makes the bridge for ``agent``: ``None`` if it is one or needs none."""
    if isinstance(agent, AgentBridge):
        return None
    # Custom detectors retain precedence over every built-in framework.
    for adapter in (_adapt_url, _adapt_registered, *_BUILTIN_AGENT_ADAPTERS):
        make_bridge = adapter(agent, model)
        if make_bridge is not None:
            return make_bridge
    return None


def _adapt_registered(agent: Any, _model: str | None) -> _MakeBridge | None:
    for detector in _AGENT_DETECTORS:
        if detector.predicate(agent):
            return partial(_registered_bridge, detector, agent)
    return None


def _registered_bridge(detector: _AgentDetector, agent: Any) -> AgentBridge:
    bridge = detector.bridge_factory(agent)
    if not isinstance(bridge, AgentBridge):
        raise BridgeInputError(
            "registered agent detector bridge_factory must return "
            "an AgentBridge; got " + type(bridge).__name__
        )
    return bridge


def _adapt_url(agent: Any, model: str | None) -> _MakeBridge | None:
    if not isinstance(agent, str):
        return None

    from urllib.parse import urlparse

    parsed = urlparse(agent)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    if model is None:
        raise BridgeInputError(
            "A URL is not enough for an agent: its model is missing. Pass "
            "RemoteResponsesAPIBridge(base_url=..., model=...) from easycat.agents."
        )
    from easycat.agents.responses_api import RemoteResponsesAPIBridge

    return partial(RemoteResponsesAPIBridge, base_url=agent, model=model)


def _adapt_llama_workflow(agent: Any, _model: str | None) -> _MakeBridge | None:
    if not _is_llama_workflow(agent):
        return None
    from easycat.agents.llama_agents import LlamaAgentsBridge

    return partial(LlamaAgentsBridge, workflow=agent)


def _adapt_generic_workflow(agent: Any, _model: str | None) -> _MakeBridge | None:
    if not callable(getattr(agent, "on_user_turn", None)) or isinstance(agent, type):
        return None
    from easycat.agents.workflow import GenericWorkflowBridge, check_workflow

    check_workflow(agent)
    return partial(GenericWorkflowBridge, workflow=agent)


def _reject_pydantic_graph(agent: Any, _model: str | None) -> _MakeBridge | None:
    # Told by name, because importing ``Graph`` makes pydantic-graph print a warning.
    names = {(cls.__module__.partition(".")[0], cls.__name__) for cls in type(agent).__mro__}
    if ("pydantic_graph", "Graph") not in names:
        return None
    raise BridgeInputError(
        "pydantic_graph.Graph requires explicit bridge construction: "
        "PydanticAIBridge(graph=..., state_factory=..., initial_node_factory=...)"
    )


def _adapt_pydantic_agent(agent: Any, _model: str | None) -> _MakeBridge | None:
    if not _is_loaded_instance(agent, "pydantic_ai", "Agent"):
        return None
    from easycat.agents.pydantic_ai import PydanticAIBridge

    return partial(PydanticAIBridge, agent=agent)


def _adapt_openai_agent(agent: Any, _model: str | None) -> _MakeBridge | None:
    if not _is_loaded_instance(agent, "agents", "Agent"):
        return None
    from easycat.agents.openai_agents import OpenAIAgentsBridge

    return partial(OpenAIAgentsBridge, agent=agent)


def _adapt_langgraph(agent: Any, _model: str | None) -> _MakeBridge | None:
    compiled_graph = _unwrap_compiled_state_graph(agent)
    if compiled_graph is None:
        return None
    if getattr(compiled_graph, "checkpointer", None) is None:
        raise BridgeInputError(
            "LangGraph graphs must be compiled with a checkpointer "
            "to be auto-adapted. Call graph.compile("
            "checkpointer=InMemorySaver()) or construct "
            "LangGraphBridge(graph=..., ...) explicitly."
        )
    from easycat.agents.langgraph import LangGraphBridge

    return partial(LangGraphBridge, graph=compiled_graph)


def _adapt_langchain(agent: Any, _model: str | None) -> _MakeBridge | None:
    if not _is_loaded_instance(agent, "langchain_core.runnables", "Runnable"):
        return None
    from easycat.agents.langchain import LangChainBridge

    # Bare language models need a message sequence rather than the default
    # ``{"input": ..., "history": ...}`` mapping accepted by compositions.
    return lambda: LangChainBridge(runnable=agent, messages_input=_is_language_model(agent))


def _reject_realtime_agent(agent: Any, _model: str | None) -> _MakeBridge | None:
    cls_name = type(agent).__name__
    if "Realtime" in cls_name or hasattr(agent, f"create_{'realtime'}_session"):
        raise BridgeInputError(
            "Voice-to-voice / realtime API objects cannot be auto-adapted. "
            "EasyCat is a chained voice runtime; use the provider SDK directly "
            "for realtime speech-to-speech."
        )
    return None


# Order is policy: LangGraph must precede LangChain because a compiled graph is
# also a Runnable, while realtime rejection deliberately comes after every
# supported framework adapter.
_BUILTIN_AGENT_ADAPTERS: tuple[_AgentAdapter, ...] = (
    _adapt_llama_workflow,
    _adapt_generic_workflow,
    _reject_pydantic_graph,
    _adapt_pydantic_agent,
    _adapt_openai_agent,
    _adapt_langgraph,
    _adapt_langchain,
    _reject_realtime_agent,
)


# A runnable with one of these bound uses the same conversation in every session.
_CONVERSATION_PIN_KEYS = ("thread_id", "checkpoint_id", "session_id")


@dataclass(frozen=True, slots=True)
class _RunnableLayer:
    wrapper: Any
    preserves_graph_api: bool


def _runnable_pins_conversation(agent: Any) -> bool:
    """Whether ``with_config()`` bound the runnable to one conversation."""
    from easycat.agents.langgraph import _bound_config

    configurable = _bound_config(agent).get("configurable")
    if not isinstance(configurable, dict):
        return False
    return any(configurable.get(key) for key in _CONVERSATION_PIN_KEYS)


def is_reusable_agent_spec(agent: Any) -> bool:
    """Whether several calls can use *agent* at the same time.

    An agent of a framework is a description. The bridge, of which each session makes its
    own, holds the conversation, and a LangGraph bridge has its own thread. So one agent
    serves every caller of ``VoiceApp(Agent(...)).run("browser")``.

    A runnable that is bound to a conversation is not reusable, and neither is a bridge,
    an ``AgentRunner``, or any other object: they can hold a conversation themselves. For
    these, pass something that makes one, such as the class of the agent.
    """
    if _is_loaded_instance(agent, "agents", "Agent"):
        return True
    if _is_loaded_instance(agent, "pydantic_ai", "Agent"):
        return True
    # A compiled LangGraph graph is a ``Runnable`` too.
    if _is_loaded_instance(agent, "langchain_core.runnables", "Runnable"):
        return not _runnable_pins_conversation(agent)
    return _is_llama_workflow(agent)


def _is_llama_workflow(agent: Any) -> bool:
    modules = ("workflows", "llama_agents.workflows", "llama_index.core.workflow")
    return any(_is_loaded_instance(agent, module, "Workflow") for module in modules)


def _is_loaded_instance(agent: Any, module_name: str, class_name: str) -> bool:
    """Check for a framework's class without importing the framework."""
    framework_class = _loaded_class(module_name, class_name)
    return framework_class is not None and isinstance(agent, framework_class)


def _loaded_class(module_name: str, class_name: str) -> type[Any] | None:
    """Return a framework's class, if its module is loaded.

    It is when there is an instance of the class.
    """
    found = getattr(sys.modules.get(module_name), class_name, None)
    return found if isinstance(found, type) else None


def _unwrap_compiled_state_graph(agent: Any) -> Any | None:
    """Return what LangGraphBridge should run for a graph, with or without wrappers.

    ``bind()``, ``with_config()`` and ``with_listeners()`` wrap the graph in a
    ``RunnableBinding``, which passes the state methods on, so it is kept.
    ``with_retry()`` does not pass them on, and does not retry a stream either, so it is
    taken off. The config of the wrappers around it is applied again. Bound arguments or
    listeners around it cannot be, and raise :class:`BridgeInputError`.
    """
    runtime_types = _langgraph_runtime_types()
    if runtime_types is None:
        return None
    graph_type, binding_types, binding_base_types = runtime_types
    chain = _walk_compiled_graph_chain(
        agent,
        graph_type=graph_type,
        binding_types=binding_types,
        binding_base_types=binding_base_types,
    )
    if chain is None:
        return None
    graph, layers = chain
    target, peeled_layers = _select_graph_target(graph, layers)
    return _restore_peeled_wrapper_config(target, peeled_layers)


def _langgraph_runtime_types() -> (
    tuple[type[Any], tuple[type[Any], ...], tuple[type[Any], ...]] | None
):
    # A graph, and what LangChain wraps it in, can only exist once these are loaded.
    graph_type = _loaded_class("langgraph.graph.state", "CompiledStateGraph")
    if graph_type is None:
        return None
    binding = _loaded_class("langchain_core.runnables.base", "RunnableBinding")
    binding_base = _loaded_class("langchain_core.runnables.base", "RunnableBindingBase")
    if binding is None or binding_base is None:
        return graph_type, (), ()
    return graph_type, (binding,), (binding_base,)


def _walk_compiled_graph_chain(
    agent: Any,
    *,
    graph_type: type[Any],
    binding_types: tuple[type[Any], ...],
    binding_base_types: tuple[type[Any], ...],
) -> tuple[Any, list[_RunnableLayer]] | None:
    """Return the concrete graph and its outer-to-inner wrapper chain."""
    seen: set[int] = set()
    layers: list[_RunnableLayer] = []
    node = agent
    while node is not None and id(node) not in seen:
        seen.add(id(node))
        if isinstance(node, graph_type):
            return node, layers
        if isinstance(node, binding_base_types):
            layers.append(
                _RunnableLayer(
                    wrapper=node,
                    preserves_graph_api=isinstance(node, binding_types),
                )
            )
            node = getattr(node, "bound", None)
            continue
        break
    return None


def _select_graph_target(
    graph: Any,
    layers: list[_RunnableLayer],
) -> tuple[Any, list[_RunnableLayer]]:
    """Choose the deepest target with an intact graph-state API proxy."""
    # Of the bindings directly around the graph, the outermost one.
    target_index = len(layers)
    while target_index > 0 and layers[target_index - 1].preserves_graph_api:
        target_index -= 1
    target = layers[target_index].wrapper if target_index < len(layers) else graph
    return target, layers[:target_index]


def _restore_peeled_wrapper_config(target: Any, layers: list[_RunnableLayer]) -> Any:
    """Reject lost behavior and reapply config from wrappers that were peeled."""
    peeled_configs: list[dict[str, Any]] = []
    for layer in layers:
        wrapper = layer.wrapper
        if getattr(wrapper, "kwargs", None) or getattr(wrapper, "config_factories", None):
            raise BridgeInputError(
                "Cannot auto-adapt a LangGraph graph whose .bind(**kwargs) / "
                ".with_listeners(...) wrapper is interposed by .with_retry(): "
                "RunnableRetry neither exposes the graph's state API nor "
                "retries the streaming path the voice bridge drives, so the "
                "wrapper's behaviour would be silently dropped. Compile that "
                "behaviour into the graph (or drop the .with_retry()), or "
                "construct LangGraphBridge(graph=...) yourself and drive the "
                "wrapper explicitly."
            )
        cfg = getattr(wrapper, "config", None)
        if isinstance(cfg, dict) and cfg:
            peeled_configs.append(cfg)
    if not peeled_configs:
        return target
    return target.with_config(merge_runnable_configs(peeled_configs))


def _is_language_model(agent: Any) -> bool:
    """Whether the runnable starts with a LangChain language model.

    A model accepts only messages, not the dict that a chain gets. That is also true of a
    model with wrappers, and of a chain such as ``model | parser``.
    """
    try:
        from langchain_core.language_models import (
            BaseChatModel,
            BaseLLM,
        )
    except ImportError:
        return False
    try:
        from langchain_core.runnables.base import (
            RunnableBindingBase,
            RunnableSequence,
        )
    except ImportError:
        runnable_binding_base_types: tuple[type[Any], ...] = ()
        runnable_sequence_types: tuple[type[Any], ...] = ()
    else:
        runnable_binding_base_types = (RunnableBindingBase,)
        runnable_sequence_types = (RunnableSequence,)
    # Wrappers and chains can nest. ``seen`` ends a loop.
    seen: set[int] = set()
    while agent is not None and id(agent) not in seen:
        seen.add(id(agent))
        if isinstance(agent, runnable_binding_base_types):
            agent = getattr(agent, "bound", None)
            continue
        if isinstance(agent, runnable_sequence_types):
            first = getattr(agent, "first", None)
            if first is None:
                steps = getattr(agent, "steps", None)
                first = steps[0] if steps else None
            agent = first
            continue
        break
    return isinstance(agent, (BaseChatModel, BaseLLM))
