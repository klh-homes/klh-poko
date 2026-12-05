FROM python:3.11-slim-bookworm AS assets
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates curl espeak-ng sox \
    && rm -rf /var/lib/apt/lists/*
# The upstream wheel distributes the same native CPU library for both target architectures.
RUN pip install --no-cache-dir --no-deps --only-binary=:all: --target=/tmp/ort onnxruntime==1.32.0 \
    && mkdir -p /opt/poko/lib /opt/poko/licenses \
    && cp /tmp/ort/onnxruntime/capi/libonnxruntime.so.* /opt/poko/lib/libonnxruntime.so \
    && cp /tmp/ort/onnxruntime/LICENSE /tmp/ort/onnxruntime/ThirdPartyNotices.txt /opt/poko/licenses/
COPY satellite/prepare-assets.sh /tmp/
RUN sh /tmp/prepare-assets.sh

FROM rust:1-bookworm AS build
RUN rustup component add rustfmt
RUN apt-get update && apt-get install -y --no-install-recommends portaudio19-dev && rm -rf /var/lib/apt/lists/*
WORKDIR /src/satellite
COPY --from=assets /opt/poko /opt/poko
ENV ORT_DYLIB_PATH=/opt/poko/lib/libonnxruntime.so
COPY satellite/Cargo.toml satellite/Cargo.lock ./
COPY satellite/src ./src
COPY satellite/tests ./tests
COPY tests/fixtures/satellite /src/tests/fixtures/satellite
RUN cargo fmt --check && cargo test --locked --release && cargo build --locked --release

FROM debian:bookworm-slim AS satellite
RUN apt-get update && apt-get install -y --no-install-recommends libportaudio2 libasound2-plugins ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=assets /opt/poko /opt/poko
COPY --from=build /src/satellite/target/release/klh-poko-satellite /usr/local/bin/
ENV ORT_DYLIB_PATH=/opt/poko/lib/libonnxruntime.so
USER 65532:65532
ENTRYPOINT ["klh-poko-satellite"]
