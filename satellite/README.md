# klh-poko-satellite

The Rust satellite runs the three openWakeWord ONNX models on the microphone device. A room keeps its authenticated control WebSocket connected to Poko while listening locally for **Hey Jarvis**. A detection starts Live. The client buffers the end of the wake phrase and subsequent speech during connection setup so that a command can follow the name immediately.

## Running on a Linux PC or Raspberry Pi 5

Use a 64-bit Linux OS and an ALSA input/output device such as a USB conference speakerphone with echo cancellation. The container accepts 16 kHz mono input and plays 24 kHz mono output. Install Docker Engine and its Compose plugin. Deploy a Poko server that understands the satellite's `standby` hello mode.

Download `compose.yaml` from the matching `v*` GitHub Release. In the same directory configure the following environment variables (Compose also reads a local `.env` file).

| Variable | Value |
| --- | --- |
| `POKO_WS_URL` | The server endpoint, for example `wss://poko.klh.homes/ws/audio` |
| `POKO_SATELLITE_ID` | A stable device name, for example `living-room` |
| `POKO_SATELLITE_TOKEN` | The server's satellite bearer token. The server grants the guest role, which can delegate tasks to 小蝸 by default. |
| `POKO_SATELLITE_VERSION` | The exact release tag, for example `v0.1.0` |
| `AUDIO_GID` | Numeric group owning the audio device, e.g. from `stat -c %g /dev/snd/controlC0` |

Run `docker compose up -d`. The release image includes both linux/amd64 and linux/arm64. Preview builds from a checkout can use `docker build -f satellite/Dockerfile -t ghcr.io/klh-homes/klh-poko-satellite:local .` and `POKO_SATELLITE_VERSION=local`.

To inspect the devices exposed to the container, run `docker compose run --rm klh-poko-satellite --devices`. Set `POKO_INPUT_DEVICE` and `POKO_OUTPUT_DEVICE` to the printed numeric IDs or exact device names when the default device is unsuitable. Verify capture and playback on the same speakerphone and again after reboot. The wake confidence threshold is configurable with `POKO_WAKE_THRESHOLD` (default 0.5).

## Conversation

Say “Hey Jarvis” followed by the command. During a reply, the client detects speech for local playback interruption and sends a barge-in event. The server tracks actual played sample positions and the end of playback. By default it allows 30 seconds for a follow-up. Microphone energy alone has a bounded three-second grace at the deadline. A user transcription or further playback renews the interval. TV dialogue can sound like user speech, so test placement and echo cancellation in the intended room.

On timeout or an explicit request to rest, the server closes Live and sends a local farewell notice to the satellite. A running 小蝸 task selects the alternate farewell. The same LAN connection can wake again and receive any retained results.

## Model and release

The satellite runs a native Rust executable with ONNX Runtime and PortAudio. The final image includes the shared libraries, the three model files and two Mandarin farewell recordings. All inference and farewell playback happen on-device. To check detection with a recording, mount a mono 16 kHz PCM16 WAV file and pass `--replay /path/to/clip.wav` to the container.

Release tags beginning with `v` publish the dual-architecture satellite image and the amd64 server image under the same version after the native wake replays and server checks pass. Test recordings and a local audio-device test cover different aspects: the recording verifies wake inference, buffering and framing, while the device test establishes capture, playout and acoustic performance in the room.

The bundled pretrained models are from [David Scripka's openWakeWord v0.5.1 release](https://github.com/dscripka/openWakeWord/releases/tag/v0.5.1), distributed under [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/). The model files are distributed unmodified. The replay fixture contains a synthetic “Hey Jarvis, what time is it?” generated with [the Piper LJSpeech voice](https://huggingface.co/rhasspy/piper-voices/tree/main/en/en_US/ljspeech/medium), converted to mono 16 kHz PCM with silence padding.
