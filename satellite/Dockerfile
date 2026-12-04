FROM python:3.11-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PYTHONPATH=/opt/poko
WORKDIR /opt/poko
RUN apt-get update && apt-get install -y --no-install-recommends libportaudio2 libasound2-plugins espeak-ng ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --chmod=0444 satellite/requirements.txt ./
RUN pip install --no-cache-dir --only-binary=:all: -r requirements.txt
COPY --chmod=0444 satellite/prepare_assets.py satellite/README.md ./
RUN python prepare_assets.py
WORKDIR /opt/poko/klh_poko/audio
COPY --chmod=0444 src/klh_poko/audio/protocol.py ./
WORKDIR /opt/poko
COPY --chmod=0444 satellite/audio.py satellite/client.py ./
USER 65532:65532
CMD ["python", "client.py"]
