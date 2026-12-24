"""Cross-family aggregation for EasyCat's audio-provider catalogs.

Provider-family modules import only :mod:`easycat._internal.provider_catalog`, which
contains the registration primitive. Consumers that need a global view use
this module so STT, TTS, and VAD remain independent import families.
"""

from __future__ import annotations

from easycat._internal.provider_catalog import ProviderCatalog, ProviderSpec


def stt_tts_catalogs() -> tuple[ProviderCatalog, ProviderCatalog]:
    """Return the discovered STT and TTS catalogs."""
    from easycat.stt.factory import _CATALOG as stt_catalog
    from easycat.tts.factory import _CATALOG as tts_catalog

    stt_catalog.discover()
    tts_catalog.discover()
    return (stt_catalog, tts_catalog)


def provider_catalogs() -> tuple[ProviderCatalog, ...]:
    """Return every discovered provider catalog across the audio pipeline."""
    from easycat.audio.echo_cancellation import _CATALOG as echo_canceller_catalog
    from easycat.audio.noise_reduction import _CATALOG as noise_reducer_catalog
    from easycat.vad.factory import _CATALOG as vad_catalog

    catalogs = (
        *stt_tts_catalogs(),
        vad_catalog,
        noise_reducer_catalog,
        echo_canceller_catalog,
    )
    for catalog in catalogs:
        catalog.discover()
    return catalogs


def _provider_specs() -> dict[str, ProviderSpec]:
    """Provider name → spec, where an STT/TTS name wins over an audio-stage one."""
    stt, tts, *audio_stages = provider_catalogs()
    specs: dict[str, ProviderSpec] = {}
    for catalog in (*audio_stages, stt, tts):
        specs.update(catalog.specs)
    return specs


def provider_env_vars() -> dict[str, str]:
    """Provider → the environment variable holding its API key."""
    return {name: spec.env_var for name, spec in _provider_specs().items() if spec.env_var}


def provider_extras() -> dict[str, str]:
    """Provider → install extra."""
    return {name: spec.extra for name, spec in _provider_specs().items() if spec.extra}


def provider_probe_urls() -> dict[str, str]:
    """Provider → URL that ``easycat doctor`` requests to check the network."""
    return {name: spec.probe_url for name, spec in _provider_specs().items() if spec.probe_url}


def provider_probe_modules() -> dict[str, str]:
    """Install extra → module to look for when checking that it is installed."""
    return {
        spec.extra: spec.probe_module
        for catalog in provider_catalogs()
        for spec in catalog.specs.values()
        if spec.extra and spec.probe_module
    }


def credential_env_vars() -> dict[str, str]:
    """Provider → environment variable, one provider per variable."""
    by_variable: dict[str, str] = {}
    for provider, env_var in sorted(provider_env_vars().items()):
        by_variable.setdefault(env_var, provider)
    return {provider: env_var for env_var, provider in by_variable.items()}
