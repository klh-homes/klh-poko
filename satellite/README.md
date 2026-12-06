# klh-poko-satellite

The Rust satellite runs the three openWakeWord ONNX models on the microphone device. A room keeps its authenticated control WebSocket connected to Poko while listening locally for the wake word (default **Hey Jarvis**). A detection starts Live. The client buffers the end of the wake phrase and subsequent speech during connection setup so that a command can follow the name immediately.

## Running on a Linux PC or Raspberry Pi 5

Use a 64-bit Linux OS and an ALSA input/output device such as a USB conference speakerphone with echo cancellation. The container accepts 16 kHz mono input and plays 24 kHz mono output. Install Docker Engine and its Compose plugin. Deploy a Poko server that understands the satellite's `standby` hello mode.

Download the satellite's `compose.yaml` from the [matching server release](https://github.com/klh-homes/klh-poko/releases). For a source checkout, run the satellite Compose commands below from the `satellite/` directory. Configure the following environment variables alongside that Compose file (Compose also reads a local `.env` file).

| Variable | Value |
| --- | --- |
| `POKO_WS_URL` | The server endpoint, for example `wss://poko.klh.homes/ws/audio` |
| `POKO_SATELLITE_ID` | A stable device name, for example `living-room` |
| `POKO_SATELLITE_TOKEN` | The server's satellite bearer token. The server grants owner voice permissions by default. Set `POKO_SATELLITE_ROLE=guest` on the server for shared guest access. Console management requires its own owner credential. |
| `POKO_SATELLITE_VERSION` | The exact release tag, for example `v0.1.0` |
| `POKO_WAKE_MODEL` | Optional ONNX wake classifier, relative to the satellite asset directory or an absolute mounted path. Defaults to `hey_jarvis_v0.1.onnx`. |
| `AUDIO_GID` | Numeric group owning the audio device, e.g. from `stat -c %g /dev/snd/controlC0` |

Before starting the service, run `docker compose run --rm klh-poko-satellite --devices`. Set `POKO_INPUT_DEVICE` and `POKO_OUTPUT_DEVICE` to the printed numeric IDs or exact device names when the defaults are unsuitable. Then run `docker compose up -d`. Verify capture and playback on the same speakerphone and again after reboot. For the couch-distance, echo and timeout checks, follow the [3A room acceptance checklist](../docs/PHASE_3_HANDOFF.md).

The release image includes both linux/amd64 and linux/arm64. For a preview build, run `docker build -f satellite/Dockerfile -t ghcr.io/klh-homes/klh-poko-satellite:local .` **from the repository root**, then use `POKO_SATELLITE_VERSION=local` with the satellite Compose file. Set `POKO_WAKE_THRESHOLD` to a value strictly between 0 and 1 to tune sensitivity (default 0.5).

## Conversation

Say “Hey Jarvis” followed by the command. If several room satellites hear the wake, they can submit a short band-energy signature with their confidence. The selected room sends its buffered command. A suppressed satellite discards the buffer and rearms. Use a distinct satellite ID per room. Manual Console wakes and older satellites without signatures work independently.

During a reply, the client detects speech for local playback interruption and sends a barge-in event. The server tracks actual played sample positions and the end of playback. By default it allows 30 seconds for a follow-up. Microphone energy alone has a bounded three-second grace at the deadline. A user transcription or further playback renews the interval. TV dialogue can sound like user speech, so test placement and echo cancellation in the intended room.

On timeout or an explicit request to rest, the server closes Live and sends a local farewell notice to the satellite. A running 小蝸 task selects the alternate farewell. The same LAN connection can wake again and receive any retained results.

## Select a wake model

The custom classifier must accept the bundled openWakeWord embeddings as float32 input of shape `[1, 16, 96]` and return one float32 probability. The bundled mel and embedding models are shared. To use a custom classifier on a running satellite, put the following in `compose.override.yaml` alongside the satellite Compose file, place your readable ONNX file in `./models/`, and run `docker compose up -d`. The same setting applies to live listening, replay and batch evaluation.

```yaml
services:
  klh-poko-satellite:
    volumes:
      - ./models:/models:ro
    environment:
      POKO_WAKE_MODEL: /models/hey_poko.onnx
```

## Offline wake evaluation

Use one short mono 16 kHz PCM16 WAV per intended wake in the positive set. In the negative set, include continuous TV, room noise, conversation and similar words. For a room-specific result, use a manifest for that room. Keep the final evaluation recordings separate from training and threshold tuning.

On a Linux laptop with Python 3.9+ and ALSA's `arecord` (Debian/Ubuntu package `alsa-utils`), run this from the checkout. Choose **1 喚醒詞** for a single wake or **2 背景音** for a background recording, then press Enter when ready.

```bash
python3 satellite/record.py ~/poko-recordings
```

Each completed take is saved as a mono 16 kHz PCM16 WAV alongside `~/poko-recordings/set.json`. Wake clips default to 4 seconds; background clips default to 60. For a specific device or duration, use e.g. `python3 satellite/record.py ~/poko-recordings --label negative --seconds 120 --device default`. Run `arecord -L` for device names. Keep the dataset local. Mount this directory at `/eval` in the evaluation command below, for example with `-v "$HOME/poko-recordings:/eval:ro"`. Run the offline evaluator as your own UID to read the private recordings.

You can also prepare a manifest manually. For example, create `recordings/set.json` with paths relative to that file:

```json
{
  "positive": ["near-01.wav", "far-01.wav"],
  "negative": ["tv.wav", "conversation.wav"]
}
```

From the repository root, build the satellite once and compare several thresholds. Input files and JSON results remain local. No microphone, server or credentials are required.

```bash
docker build -f satellite/Dockerfile -t poko-satellite:local .
docker run --rm --network none --user "$(id -u):$(id -g)" -v "$PWD/recordings:/eval:ro" poko-satellite:local \
  --evaluate /eval/set.json --thresholds 0.3,0.5,0.7
```

This command uses Hey Jarvis. For your own model, add `-v "$PWD/models:/models:ro" -e POKO_WAKE_MODEL=/models/hey_poko.onnx` before the image name. With no `--thresholds` argument, evaluation uses `POKO_WAKE_THRESHOLD` (default `0.5`).

Each row of the JSON report shows the threshold, positive clips detected (`hits`) or missed (`misses`), background activations (`false_wakes`) and their rate per hour. The detector starts fresh for each clip. A positive clip counts at most once. On continuous background, scores above or equal to the threshold count as one activation until over one second has elapsed since the last such score. The rate uses the exact background duration; a positive-only run reports `null` for that rate. More representative background hours give a more reliable estimate.

Each threshold row includes `missed_clips` (positive filenames) and `background_triggers`. Each background entry identifies the file and its `offsets_ms`, measured from the start of that file to the end of the first audio frame that triggered each wake episode. For example, `{"clip":"tv.wav","offsets_ms":[192000]}` means a trigger at 03:12. Replay just before that point to hear what the model heard. Filenames match the manifest.

## Model and release

The satellite runs a native Rust executable with ONNX Runtime and PortAudio. The final image includes the shared libraries, three wake-word model files and two Mandarin farewell recordings. Wake-word detection and farewell playback happen on-device. During an awake conversation the Poko server streams speech to Gemini Live. To check detection with a recording, mount a mono 16 kHz PCM16 WAV file and pass `--replay /path/to/clip.wav` to the container.

Publishing a GitHub Release with a `v` tag builds both native satellite images and the amd64 server image. During the build the Rust session test checks command buffering, framing and rearming. CI then runs `--replay` in each finished satellite image to check that the packaged detector recognizes the fixture. The room test checks the microphone, speaker and acoustics with the same release.

The bundled pretrained models are from [David Scripka's openWakeWord v0.5.1 release](https://github.com/dscripka/openWakeWord/releases/tag/v0.5.1), distributed under [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/). The model files are distributed unmodified. The replay fixture contains a synthetic “Hey Jarvis, what time is it?” generated with [the Piper LJSpeech voice](https://huggingface.co/rhasspy/piper-voices/tree/main/en/en_US/ljspeech/medium), converted to mono 16 kHz PCM with silence padding.
