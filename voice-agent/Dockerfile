FROM python:3.11-slim

ARG INSTALL_VOICE_INSIGHT_DEPS=0

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    TORCH_HUB_TRUSTED_REPOS=snakers4/silero-vad \
    COQUI_TOS_AGREED=1

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends libsndfile1 curl ffmpeg \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md ./
COPY src ./src
COPY configs ./configs
COPY scripts ./scripts

RUN python -m pip install --no-cache-dir --upgrade pip \
    && python -m pip install --no-cache-dir -e . \
    && if [ "$INSTALL_VOICE_INSIGHT_DEPS" = "1" ]; then python -m pip install --no-cache-dir -e ".[insight]"; fi

VOLUME ["/data"]
EXPOSE 8765

# /readyz gates container health: it proves the artifacts/registry DB/capture
# dir are usable and the protocol + model config are valid, not just that
# uvicorn answers. The 90s start-period covers model/sqlite cold starts.
# Worker services that do not serve HTTP override this with healthcheck disable.
HEALTHCHECK --interval=30s --timeout=5s --start-period=90s --retries=3 \
  CMD curl -fsS http://127.0.0.1:8765/readyz || exit 1

CMD ["voice-agent", "serve", "--host", "0.0.0.0", "--port", "8765", "--config", "configs/container.yaml"]
