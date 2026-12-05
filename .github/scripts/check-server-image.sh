#!/usr/bin/env bash
set -euo pipefail

# Exercise the shipped entrypoint with an empty state volume and no external providers.
id=$(docker run -d --network none --mount type=volume,dst=/state \
    -e POKO_OWNER_TOKEN=image-smoke-test -e POKO_BRAIN_ADAPTER=codex "$1")
trap 'docker rm -fv "$id" >/dev/null' EXIT
docker exec "$id" sh -ec '
    test "$(id -u)" = 1000
    test -w /state
    test ! -w /persona
    test ! -w /persona/persona.yaml
    test ! -w /app
    test -s /persona/skills/home-assistant-best-practices/SKILL.md
    test -d /persona/skills/home-assistant-best-practices/references
    test -s /persona/skills/poko-family-memory/SKILL.md
    codex --version
    codex-acp --version
    agy --version
    agy acp --help >/dev/null 2>&1
'
for _ in {1..20}; do
    if docker exec "$id" python -c \
        'import json, urllib.request; assert json.load(urllib.request.urlopen("http://127.0.0.1:8765/healthz", timeout=2))["status"] == "ok"' \
        2>/dev/null; then
        exit 0
    fi
    sleep 1
done
docker logs "$id" >&2
exit 1
