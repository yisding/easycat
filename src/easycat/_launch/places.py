"""The places a bot can run: a microphone, a terminal, or a server.

A place is a word, such as ``"browser"``, or the settings object behind the word.
"""

from __future__ import annotations

import difflib
import importlib
from collections.abc import Callable, Iterable
from dataclasses import dataclass, fields
from typing import Any

from easycat.errors import EasyConfigError
from easycat.providers import Transport
from easycat.server.config import (
    BrowserServerConfig,
    ServerConfig,
    WebSocketServerConfig,
    WebTransportServerConfig,
)
from easycat.session._build import TRANSPORT_CONFIGS
from easycat.telephony.telnyx_server import TelnyxServerConfig
from easycat.telephony.twilio_server import TwilioServerConfig
from easycat.transports.local import LocalTransportConfig

#: Both the word and the value for a conversation without audio.
TEXT = "text"


@dataclass(frozen=True)
class Server:
    """One kind of server: the word for it, its settings, and the module that runs it."""

    word: str
    config: type[ServerConfig]
    #: Where ``async def serve(app, config, ...)`` is. It is imported only when it is needed.
    module: str
    #: Makes the settings from options. A phone server also reads the environment.
    configure: Callable[..., ServerConfig]


SERVERS = (
    Server("browser", BrowserServerConfig, "easycat.server.browser", BrowserServerConfig),
    Server("websocket", WebSocketServerConfig, "easycat.server.websocket", WebSocketServerConfig),
    Server(
        "webtransport",
        WebTransportServerConfig,
        "easycat.server.webtransport",
        WebTransportServerConfig,
    ),
    Server(
        "twilio",
        TwilioServerConfig,
        "easycat.telephony.twilio_server",
        TwilioServerConfig.from_env,
    ),
    Server(
        "telnyx",
        TelnyxServerConfig,
        "easycat.telephony.telnyx_server",
        TelnyxServerConfig.from_env,
    ),
)

WORDS = ("local", TEXT, *(server.word for server in SERVERS))
SETTINGS: tuple[type, ...] = (LocalTransportConfig, *(server.config for server in SERVERS))


def find_place(where: Any, options: dict[str, Any]) -> Any:
    """Return the settings that ``where`` and its options stand for, or ``"text"``."""
    if isinstance(where, SETTINGS):
        if options:
            raise EasyConfigError(
                f"Put {_listed(options)} into the {type(where).__name__} you pass, "
                "because options go with a word such as "
                f"{word_for(where)!r}."
            )
        return where
    if where == TEXT:
        _check_options(TEXT, options, ())
        return TEXT
    if where == "local":
        _check_options("local", options, _names(LocalTransportConfig))
        return LocalTransportConfig(**options)
    for server in SERVERS:
        if where == server.word:
            _check_options(server.word, options, _names(server.config))
            return server.configure(**options)
    raise _unknown_place(where)


def find_connection(where: Any) -> Any:
    """Return what one conversation at ``where`` talks through, or ``"text"``."""
    if where == TEXT:
        return TEXT
    if where == "local":
        return LocalTransportConfig()
    if isinstance(where, ServerConfig) or where in [server.word for server in SERVERS]:
        raise EasyConfigError(
            f"{word_for(where)!r} is a server, and app.session() makes one conversation. Use "
            f"app.run({word_for(where)!r}). To change or watch the session of each caller, "
            "pass per_session=."
        )
    is_transport = isinstance(where, Transport) and not isinstance(where, type)
    if is_transport or isinstance(where, TRANSPORT_CONFIGS):
        return where
    raise _unknown_place(where)


def server_for(place: ServerConfig) -> Any:
    """Import and return the module that runs this kind of server."""
    server = next(server for server in SERVERS if isinstance(place, server.config))
    return importlib.import_module(server.module)


def word_for(place: Any) -> str:
    """Return the word for a place, for a message."""
    if isinstance(place, str):
        return place
    if isinstance(place, LocalTransportConfig):
        return "local"
    for server in SERVERS:
        if isinstance(place, server.config):
            return server.word
    return type(place).__name__


def _names(config: type) -> tuple[str, ...]:
    return tuple(field.name for field in fields(config))


def _check_options(word: str, options: Iterable[str], valid: tuple[str, ...]) -> None:
    unknown = [name for name in options if name not in valid]
    if not unknown:
        return
    takes = f"It takes: {', '.join(valid)}." if valid else "It takes no options."
    close = difflib.get_close_matches(unknown[0], valid, n=1)
    hint = f" Did you mean {close[0]!r}?" if close else ""
    raise EasyConfigError(f"{word!r} has no option {_listed(unknown)}.{hint} {takes}")


def _unknown_place(where: Any) -> EasyConfigError:
    close = difflib.get_close_matches(where, WORDS, n=1) if isinstance(where, str) else ()
    hint = f" Did you mean {close[0]!r}?" if close else ""
    return EasyConfigError(
        f"There is no place {where!r} to run a bot.{hint} "
        f"Use {', '.join(map(repr, WORDS))}, or the settings object for one of them."
    )


def _listed(names: Iterable[str]) -> str:
    return ", ".join(f"{name}=" for name in names)
