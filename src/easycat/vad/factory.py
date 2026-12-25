"""VAD configuration dataclass and the ``create_vad`` factory function."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any, get_args

from easycat._internal.choices import require_choice
from easycat._internal.numeric import (
    require_non_negative_number,
    require_positive_int,
    require_probability,
)
from easycat._internal.provider_catalog import ProviderCatalog
from easycat._internal.provider_instances import VAD_INSTANCE_METHODS
from easycat.providers import VADProvider
from easycat.vad.base import (
    DEFAULT_MIN_SILENCE_MS,
    DEFAULT_MIN_SPEECH_MS,
    DEFAULT_SENSITIVITY,
    VADBackend,
)
from easycat.vad.funasr import FUNASR_DEFAULT_CHUNK_MS, FUNASR_DEFAULT_MODEL, FunASROnnxVAD
from easycat.vad.silero import SileroVAD
from easycat.vad.ten import TEN_DEFAULT_SENSITIVITY, TenVAD

logger = logging.getLogger(__name__)

_BACKENDS: tuple[VADBackend, ...] = get_args(VADBackend)


@dataclass(slots=True)
class VADConfig:
    """Which model listens for speech, and when it reports a start and a stop."""

    # "auto" takes the first of silero, funasr and ten that can run here.
    backend: VADBackend = "auto"
    funasr_model_dir: str = FUNASR_DEFAULT_MODEL
    funasr_chunk_size_ms: int = FUNASR_DEFAULT_CHUNK_MS
    funasr_device_id: str | int = "-1"
    funasr_quantize: bool = False
    funasr_intra_op_num_threads: int = 4
    # Speech of this length also interrupts the bot, and nothing else filters it. Keep it
    # long enough that a cough or some echo does not count.
    min_speech_duration_ms: float = DEFAULT_MIN_SPEECH_MS
    min_silence_duration_ms: float = DEFAULT_MIN_SILENCE_MS
    # ``None`` is the default of the backend.
    sensitivity: float | None = None

    def __post_init__(self) -> None:
        require_choice("VADConfig.backend", self.backend, _BACKENDS)
        require_positive_int("funasr_chunk_size_ms", self.funasr_chunk_size_ms)
        require_positive_int("funasr_intra_op_num_threads", self.funasr_intra_op_num_threads)
        require_non_negative_number("min_speech_duration_ms", self.min_speech_duration_ms)
        require_non_negative_number("min_silence_duration_ms", self.min_silence_duration_ms)
        if self.sensitivity is not None:
            require_probability("sensitivity", self.sensitivity)


# The built-in backends share ``VADConfig``, so they are names here rather than
# specs. A registered backend has its own config class.
_CATALOG = ProviderCatalog(
    "VAD",
    instance_methods=VAD_INSTANCE_METHODS,
    entry_point_group="easycat.vad_providers",
    builtin_names=_BACKENDS,
    builtin_config=lambda name: VADConfig(backend=name),  # type: ignore[arg-type]
)

register_vad_provider = _CATALOG.register
available_vad_providers = _CATALOG.available_names


def create_vad(config: Any = None) -> VADProvider:
    """Build a VAD from a backend name, a config, or nothing for the best one installed.

    ``"auto"`` tries Silero, then FunASR, then TEN. Naming a backend raises
    ``RuntimeError`` when that one cannot run here.
    """
    if isinstance(config, str):
        config = _CATALOG.parse_string(config)
    if config is None:
        config = VADConfig()
    if not isinstance(config, VADConfig):
        return _CATALOG.create(config)
    require_choice("VADConfig.backend", config.backend, _BACKENDS)
    if config.backend != "auto":
        return _create_backend(config.backend, config)

    failures: dict[str, Exception] = {}
    for backend in ("silero", "funasr", "ten"):
        try:
            return _create_backend(backend, config)
        except (RuntimeError, ImportError) as exc:
            logger.info("The %s VAD cannot run here: %s", backend, exc)
            failures[backend] = exc
    raise _no_backend_available(failures) from failures["ten"]


def _create_backend(backend: str, config: VADConfig) -> VADProvider:
    default_sensitivity = DEFAULT_SENSITIVITY
    vad: VADProvider
    if backend == "funasr":
        vad = FunASROnnxVAD(
            model_dir=config.funasr_model_dir,
            chunk_size_ms=config.funasr_chunk_size_ms,
            device_id=config.funasr_device_id,
            quantize=config.funasr_quantize,
            intra_op_num_threads=config.funasr_intra_op_num_threads,
        )
    elif backend == "ten":
        vad = TenVAD()
        default_sensitivity = TEN_DEFAULT_SENSITIVITY
    else:
        vad = SileroVAD()
    vad.configure(
        min_speech_duration_ms=config.min_speech_duration_ms,
        min_silence_duration_ms=config.min_silence_duration_ms,
        sensitivity=default_sensitivity if config.sensitivity is None else config.sensitivity,
    )
    return vad


def _no_backend_available(failures: dict[str, Exception]) -> RuntimeError:
    error = RuntimeError(
        "No VAD backend available. Install Silero VAD with: "
        "uv add 'easycat[silero-vad]' (repo: uv sync --extra silero-vad --group dev), "
        "TEN VAD with: uv add 'easycat[ten-vad]' "
        "(repo: uv sync --extra ten-vad --group dev), or FunASR VAD with "
        "backend='funasr' and uv add 'easycat[funasr-vad]' "
        "(repo: uv sync --extra funasr-vad --group dev)."
    )
    for backend, exc in failures.items():
        error.add_note(f"{backend}: {type(exc).__name__}: {exc}")
    return error
