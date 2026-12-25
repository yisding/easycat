"""Pin a specific noise-reduction backend instead of auto-selection.

``NoiseReducerConfig.backend`` accepts ``"rnnoise"``, or ``"auto"``
(default; tries RNNoise, then passes audio through unchanged).

Setup: export OPENAI_API_KEY=...;
       uv sync --extra quickstart --extra rnnoise --group dev
       uv run easycat doctor
       uv run easycat doctor --env-file .env  # if keys live in .env
       uv run easycat doctor --env-file .env --json  # for parseable checks
Run:   uv run python examples/noise_reduction_backends.py --backend rnnoise
       uv run --env-file .env python examples/noise_reduction_backends.py --backend rnnoise
       # The other choice: --backend auto
"""

try:
    from agents import Agent  # type: ignore[import-untyped]
except ImportError as exc:
    raise SystemExit(
        "openai-agents is required. For an app, run: "
        "uv add 'easycat[quickstart,rnnoise]'. In this repo, run: "
        "uv sync --extra quickstart --extra rnnoise --group dev"
    ) from exc

from easycat.audio.noise_reduction import (
    NoiseReducerBackend,
    NoiseReducerConfig,
    create_noise_reducer,
)
from easycat.config import EasyConfig
from easycat.helpers import run


def main(backend: NoiseReducerBackend) -> None:
    # Probe so you can see which class actually resolved before the session starts.
    # Close the probe afterwards: the RNNoise reducer holds native resources,
    # and ``run()`` builds its own reducer from the same config.
    probe = create_noise_reducer(NoiseReducerConfig(backend=backend))
    print(f"[noise_reduction_backends] requested={backend!r} built={type(probe).__name__}")
    close = getattr(probe, "close", None)
    if callable(close):
        close()

    run(
        EasyConfig.mic(
            agent=Agent(name="assistant", instructions="You are a helpful voice assistant."),
            noise_reduction=NoiseReducerConfig(backend=backend),
        )
    )


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--backend", default="auto", choices=["auto", "rnnoise"])
    main(parser.parse_args().backend)
