"""Guard: the provider catalogs are the single source of provider metadata.

Doctor's checks, the scaffold's extras and env hints, and redaction's
sensitive-URL regex all read the STT/TTS ``ProviderSpec`` tables. This guard
keeps every built-in provider fully described.
"""

from __future__ import annotations

import pytest

from easycat import stt, tts
from easycat._internal.provider_domains import _BUILTIN_SENSITIVE_API_DOMAINS
from easycat._provider_registry import (
    credential_env_vars,
    provider_env_vars,
    provider_probe_urls,
    stt_tts_catalogs,
)

pytestmark = pytest.mark.contract


def test_every_built_in_speech_provider_is_fully_described() -> None:
    for catalog in stt_tts_catalogs():
        for provider, spec in catalog.specs.items():
            label = f"{catalog.kind} provider {provider!r}"
            assert spec.env_var, f"{label} has no credential env var"
            assert spec.api_domains, f"{label} has no API domains"
            assert all(spec.api_domains), f"{label} has an empty API domain"
            assert spec.probe_url, f"{label} has no URL for easycat doctor to probe"


def test_every_built_in_config_can_be_imported_from_its_package() -> None:
    for catalog, package in zip(stt_tts_catalogs(), (stt, tts), strict=True):
        for spec in catalog.specs.values():
            assert spec.config_cls.__name__ in package.__all__


def test_doctor_checks_each_credential_once() -> None:
    assert sorted(credential_env_vars().values()) == sorted(set(provider_env_vars().values()))
    assert set(credential_env_vars()) <= set(provider_probe_urls())


def test_redaction_knows_every_built_in_domain_before_a_catalog_is_imported() -> None:
    """Redaction must not import the providers, so it keeps its own copy of their domains."""
    domains = {
        domain
        for catalog in stt_tts_catalogs()
        for spec in catalog.specs.values()
        for domain in spec.api_domains
    }
    assert domains == set(_BUILTIN_SENSITIVE_API_DOMAINS)
