# Extending EasyCat

Every part of the pipeline can be your own. EasyCat looks for methods, not for a base class, so a provider is a class
with the right ones:

| Part | Page | Protocol |
|---|---|---|
| Speech to text | [stt.md](stt.md) | `STTProvider` |
| Text to speech | [tts.md](tts.md) | `TTSProvider` |
| Voice activity detection | [vad.md](vad.md) | `VADProvider` |
| A connection to the caller | [transport.md](transport.md) | `Transport` |
| An agent framework | [agent-bridge.md](agent-bridge.md) | `AgentBridge` |

The protocols are in `easycat.providers`, and `AgentBridge` is in `easycat.agents`. Noise reduction and echo cancellation
work the same way, with `NoiseReducer` and `EchoCanceller`: one `async process(chunk)` that returns the cleaned chunk.

Each page has a complete example. What they share is here.

## Use it

Pass your class to the app:

```python
from easycat import VoiceApp

VoiceApp(agent, stt=MySTT).run("browser")
```

EasyCat makes one provider for each caller and closes it afterwards. An object, `stt=MySTT(url="...")`, also works, for
one conversation. If your class needs arguments, pass a function that makes the object, such as
`lambda: MySTT(url="...")`, or [give it a name](#give-it-a-name).

## Start from a project

```bash
uv run easycat init my-stt --template provider-stt
```

`provider-stt`, `provider-tts` and `provider-vad` each make a package with a provider that works offline, its name, its
tests, and comments where your service goes.

## Give it a name

A name makes `stt="acme/large"` work, and lets `easycat doctor` check the key. EasyCat then makes the provider from a
config:

```python
from dataclasses import dataclass, field

from easycat.stt import register_stt_provider


@dataclass
class AcmeSTTConfig:
    model: str = "small"
    api_key: str = field(default="", repr=False)


class AcmeSTT:
    def __init__(self, config: AcmeSTTConfig) -> None:
        self._config = config

    ...  # the methods of the protocol


def register() -> None:
    register_stt_provider(
        "acme",
        AcmeSTT,
        AcmeSTTConfig,
        env_var="ACME_API_KEY",
        api_domains=("acme.example.com",),
    )
```

The part after the slash goes into `model`, and the value of `env_var` into `api_key`. Leave out `env_var` and `api_key`
if there is no key. If the config has a field `event_bus: EventBus | None = None`, it gets the event bus of the session.

| Function | Module | Entry point group |
|---|---|---|
| `register_stt_provider` | `easycat.stt` | `easycat.stt_providers` |
| `register_tts_provider` | `easycat.tts` | `easycat.tts_providers` |
| `register_vad_provider` | `easycat.vad` | `easycat.vad_providers` |
| `register_noise_reducer_provider` | `easycat.audio.noise_reduction` | `easycat.noise_reducer_providers` |
| `register_echo_canceller_provider` | `easycat.audio.echo_cancellation` | `easycat.echo_canceller_providers` |

They all take these, and none is required:

| Argument | What it is for |
|---|---|
| `env_var` | the key, for `"acme"` as a name and for `easycat doctor` |
| `api_domains` | hosts whose addresses are removed from recordings |
| `probe_url` | an address that `easycat doctor` tries to reach |
| `extra` with `probe_module` | an extra of EasyCat and the module that it installs, for the providers in this repository |
| `capabilities`, `capability_resolver` | what a [speech recognizer](stt.md#recognizers-that-decide-when-the-turn-ends) does itself |

Call `register()` before you use the name. Or let EasyCat find it: a package that names the function in its
`pyproject.toml` works as soon as it is installed.

```toml
[project.entry-points."easycat.stt_providers"]
acme = "easycat_acme:register"
```

## Test it

`easycat.testing` has a suite of tests for each protocol. Subclass it, and pytest runs them all, without a network:

```python
from easycat.testing import STTProviderContractSuite


class TestAcmeSTT(STTProviderContractSuite):
    provider_factory = AcmeSTT
```

`provider_factory` is anything that returns a provider when it is called without arguments. For a second class that calls
the real service, set `live = True` and `credential_env_var = "ACME_API_KEY"`. It is skipped when the key is missing.

`isinstance(provider, STTProvider)` only compares method names. It does not replace these tests.

## What every provider should do

- **Never block.** The methods run on the event loop that moves the sound of all callers.
- **Stop quickly.** The caller interrupts, and `cancel()` or `stop()` must take effect at once, without raising.
- **Clean up.** If you hold a socket or an HTTP client, have an `async def aclose(self)`. The session calls it.
- **Report trouble.** Raise an exception and the session sends an `Error` event. To send events yourself, have a method
  `set_event_bus(event_bus)`. The session calls it before any work starts.
- **Say who you are.** An optional `version_info()` returns the strings `provider`, `model`, `api_version` and
  `sdk_version`, and recordings then show them. Never put a key in it.

`async def warmup(self)` is optional too. It runs before the conversation, for connections that take a while to open.
