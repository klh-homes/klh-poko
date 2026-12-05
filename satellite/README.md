# klh-poko-satellite

The Rust satellite runs the three openWakeWord ONNX models on the microphone device. A room keeps its authenticated control WebSocket connected to Poko while listening locally for **Hey Jarvis**. A detection starts Live. The client buffers the end of the wake phrase and subsequent speech during connection setup so that a command can follow the name immediately.

## Running on a Linux PC or Raspberry Pi 5

Use a 64-bit Linux OS and an ALSA input/output device such as a USB conference speakerphone with echo cancellation. The container accepts 16 kHz mono input and plays 24 kHz mono output. Install Docker Engine and its Compose plugin. Deploy a Poko server that understands the satellite's `standby` hello mode.

Download the satellite's `compose.yaml` from the [matching server release](https://github.com/klh-homes/klh-poko/releases). For a source checkout, run the satellite Compose commands below from the `satellite/` directory. Configure the following environment variables alongside that Compose file (Compose also reads a local `.env` file).

| Variable | Value |
| --- | --- |
| `POKO_WS_URL` | The server endpoint, for example `wss://poko.klh.homes/ws/audio` |
| `POKO_SATELLITE_ID` | A stable device name, for example `living-room` |
| `POKO_SATELLITE_TOKEN` | The server's satellite bearer token. The server grants the guest role, which can delegate tasks to 小蝸 by default. |
| `POKO_SATELLITE_VERSION` | The exact release tag, for example `v0.1.0` |
| `AUDIO_GID` | Numeric group owning the audio device, e.g. from `stat -c %g /dev/snd/controlC0` |

Before starting the service, run `docker compose run --rm klh-poko-satellite --devices`. Set `POKO_INPUT_DEVICE` and `POKO_OUTPUT_DEVICE` to the printed numeric IDs or exact device names when the defaults are unsuitable. Then run `docker compose up -d`. Verify capture and playback on the same speakerphone and again after reboot. For the couch-distance, echo and timeout checks, follow the [3A room acceptance checklist](../docs/PHASE_3_HANDOFF.md).

The release image includes both linux/amd64 and linux/arm64. For a preview build, run `docker build -f satellite/Dockerfile -t ghcr.io/klh-homes/klh-poko-satellite:local .` **from the repository root**, then use `POKO_SATELLITE_VERSION=local` with the satellite Compose file. Set `POKO_WAKE_THRESHOLD` to a value strictly between 0 and 1 to tune sensitivity (default 0.5).

## Conversation

Say “Hey Jarvis” followed by the command. If several room satellites hear the wake, they can submit a short band-energy signature with their confidence. The selected room sends its buffered command. A suppressed satellite discards the buffer and rearms. Use a distinct satellite ID per room. Manual Console wakes and older satellites without signatures work independently.

During a reply, the client detects speech for local playback interruption and sends a barge-in event. The server tracks actual played sample positions and the end of playback. By default it allows 30 seconds for a follow-up. Microphone energy alone has a bounded three-second grace at the deadline. A user transcription or further playback renews the interval. TV dialogue can sound like user speech, so test placement and echo cancellation in the intended room.

On timeout or an explicit request to rest, the server closes Live and sends a local farewell notice to the satellite. A running 小蝸 task selects the alternate farewell. The same LAN connection can wake again and receive any retained results.

## Model and release

The satellite runs a native Rust executable with ONNX Runtime and PortAudio. The final image includes the shared libraries, three wake-word model files and two Mandarin farewell recordings. Wake-word detection and farewell playback happen on-device. During an awake conversation the Poko server streams speech to Gemini Live. To check detection with a recording, mount a mono 16 kHz PCM16 WAV file and pass `--replay /path/to/clip.wav` to the container.

Publishing a GitHub Release with a `v` tag builds both native satellite images and the amd64 server image. During the build the Rust session test checks command buffering, framing and rearming. CI then runs `--replay` in each finished satellite image to check that the packaged detector recognizes the fixture. The room test checks the microphone, speaker and acoustics with the same release.

The bundled pretrained models are from [David Scripka's openWakeWord v0.5.1 release](https://github.com/dscripka/openWakeWord/releases/tag/v0.5.1), distributed under [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/). The model files are distributed unmodified. The replay fixture contains a synthetic “Hey Jarvis, what time is it?” generated with [the Piper LJSpeech voice](https://huggingface.co/rhasspy/piper-voices/tree/main/en/en_US/ljspeech/medium), converted to mono 16 kHz PCM with silence padding.
