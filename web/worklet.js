// AudioWorkletProcessor running at 24kHz native playback rate.
// - Downsamples captured mic input from context sampleRate -> 16kHz PCM while carrying
//   fractional phase across process() blocks (zero dropped samples).
// - Plays 24kHz server PCM frames at 1:1 rate (or phase-continuous resample if OS overrides).
// - Accepts initial streamEpoch & playedSamplePos via processorOptions so restarting mic
//   after an interrupt never silences valid audio.
// - Counts rendered samples accurately and emits playback_ack on progress and queue drain.

const TARGET_CAPTURE_RATE = 16000;
const SERVER_PLAYBACK_RATE = 24000;
const ACK_INTERVAL_SAMPLES = 4800; // ~200ms at 24kHz

class StreamingResampler {
  constructor(inRate, outRate) {
    this.inRate = inRate;
    this.outRate = outRate;
    this.ratio = inRate / outRate;
    this.phase = 0;
    this.prevSample = 0;
    this.hasPrev = false;
  }

  reset() {
    this.phase = 0;
    this.prevSample = 0;
    this.hasPrev = false;
  }

  process(input) {
    if (input.length === 0) {
      return new Float32Array(0);
    }
    if (this.inRate === this.outRate) {
      return input.slice();
    }

    const out = [];
    let pos = this.phase;
    while (pos < input.length) {
      const idx = Math.floor(pos);
      const frac = pos - idx;
      const a = idx < 0 ? this.prevSample : input[idx];
      const b = idx + 1 < input.length ? input[idx + 1] : a;
      out.push(a + (b - a) * frac);
      pos += this.ratio;
    }
    this.prevSample = input[input.length - 1];
    this.hasPrev = true;
    this.phase = pos - input.length;
    return Float32Array.from(out);
  }
}

class PokoAudioProcessor extends AudioWorkletProcessor {
  constructor(options) {
    super();
    const opts = options?.processorOptions || {};
    this.streamEpoch = Number(opts.streamEpoch || 0);
    this.playedSamplePos = Number(opts.playedSamplePos || 0);
    this.samplesSinceAck = 0;
    this.wasPlaying = false;
    this.playQueue = [];
    this.playOffset = 0;

    this.captureResampler = new StreamingResampler(sampleRate, TARGET_CAPTURE_RATE);
    this.playbackResampler = new StreamingResampler(SERVER_PLAYBACK_RATE, sampleRate);

    this.port.onmessage = (event) => {
      const msg = event.data;
      if (msg.type === "flush") {
        this.streamEpoch = msg.streamEpoch;
        this.playQueue = [];
        this.playOffset = 0;
        this.playbackResampler.reset();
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
        const rendered = this.playbackResampler.process(msg.samples);
        if (rendered.length > 0) {
          this.playQueue.push(rendered);
        }
      }
    };
  }

  process(inputs, outputs) {
    const input = inputs[0]?.[0];
    if (input && input.length > 0) {
      const pcm16k = this.captureResampler.process(input);
      if (pcm16k.length > 0) {
        this.port.postMessage({ type: "capture", samples: pcm16k });
      }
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
