"""VAD configuration dataclass and the ``create_vad`` factory function."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal, TypeAlias

from easycat._internal.numeric import require_positive_int, require_probability
from easycat._internal.provider_catalog import ProviderCatalog
from easycat._internal.provider_instances import VAD_INSTANCE_METHODS
from easycat.providers import VADProvider
from easycat.vad.base import (
    _DEFAULT_VAD_SENSITIVITY,
    _VALID_VAD_BACKENDS,
    VADBackend,
    _validate_non_negative_ms,
    _validate_vad_backend,
)
from easycat.vad.funasr import _FUNASR_DEFAULT_CHUNK_MS, _FUNASR_DEFAULT_MODEL, FunASROnnxVAD
from easycat.vad.silero import SileroVAD
from easycat.vad.ten import _TEN_DEFAULT_SENSITIVITY, TenVAD

logger = logging.getLogger(__name__)

_ConcreteVADBackend: TypeAlias = Literal["silero", "funasr", "ten"]


@dataclass(slots=True)
class VADConfig:
    """Configuration for VAD factory."""

    # "silero", "funasr", "ten", or "auto" (tries them in that order)
    backend: VADBackend = "auto"
    # FunASR-specific
    funasr_model_dir: str = _FUNASR_DEFAULT_MODEL
    funasr_chunk_size_ms: int = _FUNASR_DEFAULT_CHUNK_MS
    funasr_device_id: str | int = "-1"
    funasr_quantize: bool = False
    funasr_intra_op_num_threads: int = 4
    # Shared VAD settings
    # min_speech_duration_ms doubles as the only barge-in debounce: a
    # confirmed VADStartSpeaking during bot playback cancels in-flight
    # TTS/agent work, so keep it high enough to reject residual echo,
    # coughs, and brief background noise.
    min_speech_duration_ms: int = 250
    min_silence_duration_ms: int = 50
    sensitivity: float | None = None

    def __post_init__(self) -> None:
        self.backend = _validate_vad_backend(self.backend)
        require_positive_int("funasr_chunk_size_ms", self.funasr_chunk_size_ms)
        require_positive_int("funasr_intra_op_num_threads", self.funasr_intra_op_num_threads)
        _validate_non_negative_ms("min_speech_duration_ms", self.min_speech_duration_ms)
        _validate_non_negative_ms("min_silence_duration_ms", self.min_silence_duration_ms)
        if self.sensitivity is not None:
            require_probability("sensitivity", self.sensitivity)


@dataclass(frozen=True, slots=True)
class _VADBackendSpec:
    name: _ConcreteVADBackend
    label: str
    factory: Callable[[VADConfig], VADProvider]
    default_sensitivity: float = _DEFAULT_VAD_SENSITIVITY


@dataclass(frozen=True, slots=True)
class _VADBackendFailure:
    backend: _VADBackendSpec
    error: RuntimeError | ImportError


def _build_silero(_config: VADConfig) -> VADProvider:
    return SileroVAD()


def _build_funasr(config: VADConfig) -> VADProvider:
    return FunASROnnxVAD(
        model_dir=config.funasr_model_dir,
        chunk_size_ms=config.funasr_chunk_size_ms,
        device_id=config.funasr_device_id,
        quantize=config.funasr_quantize,
        intra_op_num_threads=config.funasr_intra_op_num_threads,
    )


def _build_ten(_config: VADConfig) -> VADProvider:
    return TenVAD()


_AUTO_BACKENDS: tuple[_VADBackendSpec, ...] = (
    _VADBackendSpec("silero", "Silero", _build_silero),
    _VADBackendSpec("funasr", "FunASR", _build_funasr),
    _VADBackendSpec("ten", "TEN", _build_ten, _TEN_DEFAULT_SENSITIVITY),
)
_BACKEND_BY_NAME: dict[_ConcreteVADBackend, _VADBackendSpec] = {
    backend.name: backend for backend in _AUTO_BACKENDS
}


# The built-in backends share ``VADConfig``, so they are names here rather than
# specs. A registered backend has its own config class.
_CATALOG = ProviderCatalog(
    "VAD",
    instance_methods=VAD_INSTANCE_METHODS,
    entry_point_group="easycat.vad_providers",
    builtin_names=_VALID_VAD_BACKENDS,
    builtin_config=lambda name: VADConfig(backend=_validate_vad_backend(name)),
)

register_vad_provider = _CATALOG.register
available_vad_providers = _CATALOG.available_names
parse_vad_string = _CATALOG.parse_string


def is_vad_config(value: object) -> bool:
    """True when ``value`` is a built-in or registered VAD config."""
    return isinstance(value, VADConfig) or _CATALOG.is_config_instance(value)


def create_vad(config: Any = None) -> VADProvider:
    """Create the best available VAD provider.

    Selection order:
      1. If config.backend == "silero": use Silero (fail if unavailable)
      2. If config.backend == "ten": use TEN VAD (fail if unavailable)
      3. If config.backend == "funasr": use FunASR ONNX VAD (fail if unavailable)
      4. If config.backend == "auto" (default):
         - Try Silero first (permissively-licensed, bundled ONNX model)
         - Fall back to FunASR ONNX VAD
         - Fall back to TEN VAD (PyPI ``ten-vad`` if user installed it)

    Returns an object satisfying the VADProvider protocol.
    """
    if isinstance(config, str):
        config = parse_vad_string(config)
    if config is None:
        config = VADConfig()
    if not isinstance(config, VADConfig):
        return _CATALOG.create(config)
    backend = _validate_vad_backend(config.backend)
    if backend == "auto":
        return _create_first_available(config)
    return _create_backend(_BACKEND_BY_NAME[backend], config)


def _create_backend(backend: _VADBackendSpec, config: VADConfig) -> VADProvider:
    provider = backend.factory(config)
    sensitivity = (
        config.sensitivity if config.sensitivity is not None else backend.default_sensitivity
    )
    provider.configure(
        min_speech_duration_ms=config.min_speech_duration_ms,
        min_silence_duration_ms=config.min_silence_duration_ms,
        sensitivity=sensitivity,
    )
    return provider


def _create_first_available(config: VADConfig) -> VADProvider:
    failures: list[_VADBackendFailure] = []
    for index, backend in enumerate(_AUTO_BACKENDS):
        try:
            return _create_backend(backend, config)
        except (RuntimeError, ImportError) as exc:
            failures.append(_VADBackendFailure(backend, exc))
            next_backend = _AUTO_BACKENDS[index + 1] if index + 1 < len(_AUTO_BACKENDS) else None
            if next_backend is None:
                logger.info("%s VAD not available either", backend.label)
            else:
                logger.info(
                    "%s VAD not available, trying %s fallback",
                    backend.label,
                    next_backend.label,
                )

    cause = failures[-1].error if failures else None
    raise _no_backend_available(failures) from cause


def _no_backend_available(failures: list[_VADBackendFailure]) -> RuntimeError:
    error = RuntimeError(
        "No VAD backend available. Install Silero VAD with: "
        "uv add 'easycat[silero-vad]' (repo: uv sync --extra silero-vad --group dev), "
        "TEN VAD with: uv add 'easycat[ten-vad]' "
        "(repo: uv sync --extra ten-vad --group dev), or FunASR VAD with "
        "backend='funasr' and uv add 'easycat[funasr-vad]' "
        "(repo: uv sync --extra funasr-vad --group dev)."
    )
    for failure in failures:
        error.add_note(f"{failure.backend.label}: {type(failure.error).__name__}: {failure.error}")
    return error
