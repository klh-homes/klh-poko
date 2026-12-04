// AudioWorkletProcessor running at 24kHz native playback rate.
// - Downsamples captured mic input from context sampleRate -> 16kHz PCM.
// - Plays 24kHz server PCM frames at 1:1 rate (or resamples if OS ignores 24kHz hint).
// - Counts rendered samples accurately and emits playback_ack on progress and queue drain.

const TARGET_CAPTURE_RATE = 16000;
const SERVER_PLAYBACK_RATE = 24000;
const ACK_INTERVAL_SAMPLES = 4800; // ~200ms at 24kHz

function resampleLinear(input, inRate, outRate) {
  if (inRate === outRate || input.length === 0) {
    return input.slice();
  }
  const ratio = inRate / outRate;
  const outLen = Math.max(1, Math.floor(input.length / ratio));
  const out = new Float32Array(outLen);
  for (let i = 0; i < outLen; i++) {
    const pos = i * ratio;
    const idx = Math.floor(pos);
    const frac = pos - idx;
    const a = input[idx];
    const b = idx + 1 < input.length ? input[idx + 1] : a;
    out[i] = a + (b - a) * frac;
  }
  return out;
}

class PokoAudioProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.streamEpoch = 0;
    this.playedSamplePos = 0;
    this.samplesSinceAck = 0;
    this.wasPlaying = false;
    this.playQueue = [];
    this.playOffset = 0;

    this.port.onmessage = (event) => {
      const msg = event.data;
      if (msg.type === "flush") {
        this.streamEpoch = msg.streamEpoch;
        this.playQueue = [];
        this.playOffset = 0;
        if (this.wasPlaying) {
          this.wasPlaying = false;
          this.samplesSinceAck = 0;
          this.port.postMessage({
            type: "playback_ack",
            streamEpoch: this.streamEpoch,
            playedSamplePos: this.playedSamplePos,
            playbackActive: false,
          });
        }
      } else if (msg.type === "audio") {
        if (msg.streamEpoch !== this.streamEpoch) {
          return; // Discard stale-epoch audio queued in transit
        }
        const rendered = resampleLinear(msg.samples, SERVER_PLAYBACK_RATE, sampleRate);
        this.playQueue.push(rendered);
      }
    };
  }

  process(inputs, outputs) {
    const input = inputs[0]?.[0];
    if (input && input.length > 0) {
      const pcm16k = resampleLinear(input, sampleRate, TARGET_CAPTURE_RATE);
      this.port.postMessage({ type: "capture", samples: pcm16k });
    }

    const output = outputs[0]?.[0];
    if (output) {
      let outIdx = 0;
      let renderedThisBlock = 0;
      while (outIdx < output.length && this.playQueue.length > 0) {
        const chunk = this.playQueue[0];
        const remaining = chunk.length - this.playOffset;
        const take = Math.min(remaining, output.length - outIdx);
        for (let i = 0; i < take; i++) {
          output[outIdx + i] = chunk[this.playOffset + i];
        }
        outIdx += take;
        renderedThisBlock += take;
        this.playOffset += take;
        if (this.playOffset >= chunk.length) {
          this.playQueue.shift();
          this.playOffset = 0;
        }
      }
      for (; outIdx < output.length; outIdx++) {
        output[outIdx] = 0;
      }

      if (renderedThisBlock > 0) {
        // Normalize played sample count to the 24kHz server playback domain.
        const serverSamples = Math.round((renderedThisBlock * SERVER_PLAYBACK_RATE) / sampleRate);
        this.playedSamplePos += serverSamples;
        this.samplesSinceAck += serverSamples;
        this.wasPlaying = true;

        if (this.playQueue.length === 0) {
          this.wasPlaying = false;
          this.samplesSinceAck = 0;
          this.port.postMessage({
            type: "playback_ack",
            streamEpoch: this.streamEpoch,
            playedSamplePos: this.playedSamplePos,
            playbackActive: false,
          });
        } else if (this.samplesSinceAck >= ACK_INTERVAL_SAMPLES) {
          this.samplesSinceAck = 0;
          this.port.postMessage({
            type: "playback_ack",
            streamEpoch: this.streamEpoch,
            playedSamplePos: this.playedSamplePos,
            playbackActive: true,
          });
        }
      } else if (this.wasPlaying && this.playQueue.length === 0) {
        this.wasPlaying = false;
        this.samplesSinceAck = 0;
        this.port.postMessage({
          type: "playback_ack",
          streamEpoch: this.streamEpoch,
          playedSamplePos: this.playedSamplePos,
          playbackActive: false,
        });
      }
    }
    return true;
  }
}

registerProcessor("poko-audio-processor", PokoAudioProcessor);
