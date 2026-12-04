FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    POKO_PERSONA_DIR=/persona \
    POKO_STATE_DIR=/state \
    PATH="/app/.venv/bin:/usr/local/bin:$PATH"

COPY --from=ghcr.io/astral-sh/uv:0.13 /uv /usr/local/bin/uv

# Optional build arg to install Node-based ACP CLIs (e.g. codex-acp) or supply agy
# via a deployment layer / host bind mount (see compose.yaml and README.md).
WORKDIR /app

COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
COPY web ./web

RUN uv sync --frozen --no-dev --no-editable

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/healthz')"

CMD ["klh-poko"]
