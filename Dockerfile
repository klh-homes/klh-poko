# syntax=docker/dockerfile:1.7
ARG PYTHON_VERSION=3.14.10
ARG NODE_VERSION=26.13.1
ARG UV_VERSION=0.13.10

FROM ghcr.io/astral-sh/uv:${UV_VERSION} AS uv

FROM node:${NODE_VERSION}-trixie-slim AS codex-tools
ARG CODEX_VERSION=0.172.0
ARG CODEX_ACP_VERSION=2.12.1
RUN npm install --prefix /opt/poko-codex --no-audit --no-fund \
    @openai/codex@${CODEX_VERSION} @agentclientprotocol/codex-acp@${CODEX_ACP_VERSION}

FROM scratch AS ha-skills
ARG HA_SKILLS_REV=b491ec0fc8329be1615459eb60fd49e9f2b91245
ADD https://github.com/homeassistant-ai/skills.git#${HA_SKILLS_REV} /upstream

FROM python:${PYTHON_VERSION}-slim AS app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    POKO_PERSONA_DIR=/persona \
    POKO_STATE_DIR=/state \
    PATH="/app/.venv/bin:/usr/local/bin:$PATH"

COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
COPY web ./web
RUN uv sync --frozen --no-dev --no-editable

EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/healthz')"
CMD ["klh-poko"]

FROM app AS server
ARG AGY_VERSION=1.5.24-5270640559783936
ENV PATH="/opt/poko-codex/node_modules/.bin:$PATH"
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl libatomic1 libstdc++6 tini \
    && rm -rf /var/lib/apt/lists/*
RUN set -eu; \
    tmp_dir="$(mktemp -d)"; \
    trap 'rm -rf "${tmp_dir}"' EXIT; \
    curl -fsSL "https://storage.googleapis.com/antigravity-public/antigravity-cli/${AGY_VERSION}/linux-x64/cli_linux_x64.tar.gz" \
      -o "${tmp_dir}/agy.tar.gz"; \
    tar -xzf "${tmp_dir}/agy.tar.gz" -C "${tmp_dir}" antigravity; \
    install -m 0755 "${tmp_dir}/antigravity" /usr/local/bin/agy; \
    ln -s agy /usr/local/bin/antigravity
COPY --from=codex-tools /usr/local/bin/node /usr/local/bin/node
COPY --from=codex-tools /opt/poko-codex /opt/poko-codex
COPY persona /persona
COPY --from=ha-skills /upstream/skills/home-assistant-best-practices /persona/skills/home-assistant-best-practices
COPY --from=ha-skills /upstream/LICENSE /usr/share/doc/home-assistant-best-practices/LICENSE
RUN useradd --uid 1000 --create-home --shell /bin/bash poko \
    && chmod -R a+rX,go-w /app /persona \
    && install -d -o poko -g poko /state
USER poko
ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["klh-poko"]

# Default local image for compose.yaml, which bind-mounts a development persona.
FROM app AS local
