"""The projects that ``easycat init`` can write, one directory in ``templates/`` for each."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from easycat.cli._bot_file import Place

_ROOT = Path(__file__).parent / "templates"
#: Files that every project gets.
_SHARED = _ROOT / "_shared"

_AGENTS = "openai-agents"
#: What a microphone and a speaker need: find the speech, judge when a turn is over, and keep
#: the bot from hearing itself.
_LOCAL = ("local", "silero-vad", "smart-turn", "aec")


@dataclass(frozen=True)
class ProjectTemplate:
    """What a template is for, and what its project needs."""

    description: str
    where: Place
    #: The parts of EasyCat to install.
    extras: tuple[str, ...]
    #: The environment variables without which it does not run.
    required_env: tuple[str, ...] = ("OPENAI_API_KEY",)
    #: Whether ``--config`` may choose the providers.
    takes_settings: bool = True


TEMPLATES: dict[str, ProjectTemplate] = {
    "openai-agents": ProjectTemplate(
        "Voice agent on the OpenAI Agents SDK, for your microphone and speaker.",
        "local",
        (_AGENTS, *_LOCAL),
    ),
    "webrtc-browser": ProjectTemplate(
        "Voice agent on the OpenAI Agents SDK, in the browser.",
        "browser",
        (_AGENTS, "browser", "silero-vad", "aec"),
    ),
    "text-chat": ProjectTemplate(
        "Chat with an agent in the terminal, to work on what it says.",
        "text",
        (_AGENTS,),
        takes_settings=False,
    ),
    "twilio-phone": ProjectTemplate(
        "Phone agent that answers a Twilio number.",
        "twilio",
        (_AGENTS, "twilio", "silero-vad"),
        ("OPENAI_API_KEY", "TWILIO_AUTH_TOKEN", "TWILIO_STREAM_URL"),
    ),
    "telnyx-phone": ProjectTemplate(
        "Phone agent that answers a Telnyx number.",
        "telnyx",
        (_AGENTS, "telnyx", "silero-vad"),
        ("OPENAI_API_KEY", "TELNYX_API_KEY", "TELNYX_PUBLIC_KEY", "TELNYX_STREAM_URL"),
    ),
    "pydantic-ai": ProjectTemplate(
        "Voice agent on PydanticAI, for your microphone and speaker.",
        "local",
        ("pydantic-ai", *_LOCAL),
    ),
    "pydantic-ai-workflow": ProjectTemplate(
        "Voice workflow that sends each turn to one of two PydanticAI agents.",
        "local",
        ("pydantic-ai", *_LOCAL),
    ),
    "provider-stt": ProjectTemplate(
        "Package that adds a speech recognizer to EasyCat.",
        "local",
        (_AGENTS, *_LOCAL),
        takes_settings=False,
    ),
    "provider-tts": ProjectTemplate(
        "Package that adds a speech synthesizer to EasyCat.",
        "local",
        (_AGENTS, *_LOCAL),
        takes_settings=False,
    ),
    "provider-vad": ProjectTemplate(
        "Package that adds a voice activity detector to EasyCat.",
        "local",
        (_AGENTS, "local", "smart-turn", "aec"),
        takes_settings=False,
    ),
}

_BUILD_DIRECTORIES = {"__pycache__", "build", "dist", "htmlcov", "site"}
_SECRET_OR_COMPILED = {".key", ".pem", ".pyc", ".pyo"}


def template_files(name: str) -> dict[str, Path]:
    """Return the files of a template: the path in the project, and where to read it."""
    return {
        file.relative_to(root).as_posix(): file
        for root in (_SHARED, _ROOT / name)
        for file in _files_in(root)
    }


def _files_in(root: Path) -> Iterator[Path]:
    """Yield the files of a template, without what running it in place leaves behind."""
    for path in sorted(root.rglob("*")):
        if path.is_file() and not _is_leftover(path.relative_to(root)):
            yield path


def _is_leftover(path: Path) -> bool:
    in_leftover_directory = any(
        directory.startswith(".")
        or directory in _BUILD_DIRECTORIES
        or directory.endswith(".egg-info")
        for directory in path.parts[:-1]
    )
    return (
        in_leftover_directory
        or path.suffix in _SECRET_OR_COMPILED
        or path.name == "coverage.xml"
        or (path.name.startswith((".env", ".coverage")) and path.name != ".env.example")
    )
