"""Reading and editing LangChain messages.

The LangChain and LangGraph bridges receive messages as typed
``langchain_core`` objects, as ``{"role", "content"}`` dicts, and as
duck-typed stand-ins from custom providers. These helpers accept all three, so
neither bridge needs ``langchain_core`` to be importable.
"""

from __future__ import annotations

from typing import Any

from easycat.integrations.agents._helpers import split_replacement_by_original_parts

# LangChain names message types after who wrote them; EasyCat uses chat roles.
_ROLE_BY_MESSAGE_TYPE = {"ai": "assistant", "human": "user"}


def message_role(msg: Any) -> str:
    """Return the chat role of *msg*, or ``""`` when it carries none."""
    if isinstance(msg, dict):
        role = msg.get("role") or msg.get("type")
    else:
        role = getattr(msg, "type", None)
        if role not in ("ai", "human", "system", "tool"):
            role = getattr(msg, "role", None)
    return _ROLE_BY_MESSAGE_TYPE.get(str(role), str(role)) if role else ""


def message_content(msg: Any) -> Any:
    if isinstance(msg, dict):
        return msg.get("content", "")
    return getattr(msg, "content", "")


def set_message_content(msg: Any, value: Any) -> None:
    if isinstance(msg, dict):
        msg["content"] = value
        return
    try:
        msg.content = value
    except (AttributeError, TypeError):
        object.__setattr__(msg, "content", value)


def message_text(msg: Any) -> str:
    """Flatten a message, or a streamed chunk of one, to its spoken text.

    ``AIMessage.text`` is the framework-provided shortcut that flattens
    ``content_blocks`` to text-only. It normalizes Anthropic ``thinking``,
    OpenAI ``reasoning``, and multimodal blocks across providers, so it is
    preferred; raw ``content`` is only parsed for duck-typed messages (tests,
    custom providers) that don't implement the property.
    """
    text = getattr(msg, "text", None)
    if isinstance(text, str) and text:
        return text
    content = message_content(msg)
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, str):
                parts.append(block)
            elif isinstance(block, dict) and block.get("type") == "text":
                parts.append(str(block.get("text", "")))
        return "".join(parts)
    return ""


def replace_message_text(msg: Any, replacement: str) -> None:
    """Rewrite the text of *msg* in place, keeping any non-text parts.

    The replacement is split across the text parts of list content; plain or
    empty content is overwritten.
    """
    content = message_content(msg)
    if isinstance(content, list):
        text_parts = [p for p in content if isinstance(p, dict) and p.get("type") == "text"]
        if text_parts:
            originals = [str(p.get("text", "")) for p in text_parts]
            splits = split_replacement_by_original_parts(originals, replacement)
            for part, text in zip(text_parts, splits, strict=True):
                part["text"] = text
            return
    set_message_content(msg, replacement)


def message_summary(msg: Any) -> dict[str, Any]:
    """Return *msg* as a ``{"role", "content"}`` dict."""
    return {"role": message_role(msg), "content": message_content(msg)}


def context_to_message(item: dict[str, str]) -> Any:
    """Convert a normalized ``{"role", "content"}`` dict to a LangChain message.

    Falls back to the dict itself when ``langchain_core`` is not
    importable — LangChain prompt templates accept both shapes for the
    placeholder-history pattern, and tests run without ``langchain_core``
    installed.
    """
    role = item.get("role", "system")
    content = item.get("content", "")
    try:
        from langchain_core.messages import (
            AIMessage,
            HumanMessage,
            SystemMessage,
            ToolMessage,
        )
    except ImportError:
        return {"role": role, "content": content}
    if role == "system" or role == "developer":
        return SystemMessage(content=content)
    if role == "user" or role == "human":
        return HumanMessage(content=content)
    if role == "assistant" or role == "ai":
        return AIMessage(content=content)
    if role == "tool":
        return ToolMessage(content=content, tool_call_id="")
    return SystemMessage(content=content)
