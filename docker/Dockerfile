# syntax=docker/dockerfile:1.7
# An image that runs examples/ws_server.py. docs/deployment/docker.md explains it.
#
# Build it from the root of the repository:
#   docker build -f docker/Dockerfile -t easycat:ws .
#
# EXTRAS holds what that example needs. Your own bot may need others.

# ── builder: install EasyCat into /app/.venv ─────────────────────────────────
# Python 3.14, because onnxruntime has no wheels for 3.15 and silero-vad needs it.
# Both stages need the same version.
FROM python:3.14-slim-bookworm@sha256:b295aff0442bf828c71e01c8e6f4eab2076635fd84acc31099132efda6baffb7 AS builder
COPY --from=ghcr.io/astral-sh/uv:0.13.15@sha256:9e1afff0fa28872489c48436636abdb8b81f1a7cb4ad2052e73cb28b834f0027 /uv /uvx /bin/
WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

ARG EXTRAS="--extra openai --extra openai-agents --extra silero-vad"

COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src

RUN uv sync --frozen --no-dev ${EXTRAS}

# ── runtime: the finished /app/.venv, without uv ─────────────────────────────
FROM python:3.14-slim-bookworm@sha256:b295aff0442bf828c71e01c8e6f4eab2076635fd84acc31099132efda6baffb7 AS runtime
WORKDIR /app

# onnxruntime needs libgomp1.
RUN apt-get update && apt-get install -y --no-install-recommends \
      ca-certificates \
      libgomp1 \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --system --uid 1000 --home-dir /app --shell /usr/sbin/nologin easycat

COPY --from=builder --chown=easycat:easycat /app /app
COPY --chown=easycat:easycat examples ./examples
COPY --chown=easycat:easycat docker/entrypoint.sh /usr/local/bin/entrypoint.sh
COPY --chown=easycat:easycat docker/healthcheck.py /usr/local/bin/healthcheck.py
# A bot with `debug="full"` saves its journals in /app/.easycat. A volume that is
# mounted there takes over the owner of this directory.
RUN chmod +x /usr/local/bin/entrypoint.sh /usr/local/bin/healthcheck.py \
 && mkdir -p /app/.easycat \
 && chown easycat:easycat /app/.easycat

USER easycat
ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

EXPOSE 8765

VOLUME ["/app/.easycat"]

HEALTHCHECK --interval=30s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "/usr/local/bin/healthcheck.py"]

ENTRYPOINT ["/usr/local/bin/entrypoint.sh"]
CMD ["python", "examples/ws_server.py"]
