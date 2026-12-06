// AudioWorkletProcessor running at 24kHz native playback rate.
// - Downsamples captured mic input from context sampleRate -> 16kHz PCM while carrying
//   fractional phase across process() blocks (zero dropped samples).
// - Tracks each server frame's exact ``startServerPos`` and ``serverSamples`` so
//   ``playedSamplePos`` matches server coordinates accurately across flushes & resampling.
// - Accepts initial streamEpoch & playedSamplePos via processorOptions so restarting mic
//   after an interrupt never silences valid audio.
// - Emits playback_ack on progress and queue drain, plus flush_rendered on first silent block.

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
    this.pendingFlushAckEpoch = null;
    this.playQueue = [];

    this.captureResampler = new StreamingResampler(sampleRate, TARGET_CAPTURE_RATE);
    this.playbackResampler = new StreamingResampler(SERVER_PLAYBACK_RATE, sampleRate);

    this.port.onmessage = (event) => {
      const msg = event.data;
      if (msg.type === "flush") {
        this.streamEpoch = msg.streamEpoch;
        if (typeof msg.playedSamplePos === "number") {
          this.playedSamplePos = msg.playedSamplePos;
          this.samplesSinceAck = 0;
        }
        this.playQueue = [];
        this.playbackResampler.reset();
        this.pendingFlushAckEpoch = this.streamEpoch;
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
          const serverSamples =
            typeof msg.serverSamples === "number" ? msg.serverSamples : msg.samples.length;
          const startServerPos =
            typeof msg.samplePos === "number" ? msg.samplePos : this.playedSamplePos;
          this.playQueue.push({
            samples: rendered,
            offset: 0,
            startServerPos,
            serverSamples,
          });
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
      let renderedAny = false;
      let prevPos = this.playedSamplePos;

      while (outIdx < output.length && this.playQueue.length > 0) {
        const chunk = this.playQueue[0];
        const remaining = chunk.samples.length - chunk.offset;
        const take = Math.min(remaining, output.length - outIdx);
        for (let i = 0; i < take; i++) {
          output[outIdx + i] = chunk.samples[chunk.offset + i];
        }
        outIdx += take;
        chunk.offset += take;
        renderedAny = true;

        const frac = chunk.samples.length > 0 ? chunk.offset / chunk.samples.length : 1;
        const chunkPos = chunk.startServerPos + Math.round(frac * chunk.serverSamples);
        if (chunkPos > this.playedSamplePos) {
          this.playedSamplePos = chunkPos;
        }

        if (chunk.offset >= chunk.samples.length) {
          this.playQueue.shift();
        }
      }
      for (; outIdx < output.length; outIdx++) {
        output[outIdx] = 0;
      }

      if (this.pendingFlushAckEpoch !== null && !renderedAny) {
        const epoch = this.pendingFlushAckEpoch;
        this.pendingFlushAckEpoch = null;
        this.port.postMessage({ type: "flush_rendered", streamEpoch: epoch });
      }

      if (renderedAny) {
        this.samplesSinceAck += Math.max(0, this.playedSamplePos - prevPos);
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
