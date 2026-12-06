# Reel Analyzer — CPU image for servers / VPS / any Docker host.
# GPU transcription isn't included (use a native install for that); CPU uses faster-whisper.
#
#   docker compose up -d          # see docker-compose.yml
#   docker compose exec reel-analyzer python server.py --print-token

FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg nodejs ca-certificates \
 && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.13.13 /uv /uvx /bin/

ENV UV_PROJECT_ENVIRONMENT=/opt/venv \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    REEL_ANALYZER_HOME=/data \
    REEL_HOST=0.0.0.0 \
    REEL_PORT=8765 \
    REEL_ENGINE=cpu \
    REEL_LOG_STDOUT=1

WORKDIR /app
COPY pyproject.toml uv.lock .python-version ./
RUN uv sync --frozen --no-dev --no-install-project
COPY *.py start.sh ./
RUN chmod +x start.sh && sed -i 's/\r$//' start.sh

VOLUME /data
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=6s --start-period=60s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/healthz', timeout=5)" || exit 1
CMD ["./start.sh"]
