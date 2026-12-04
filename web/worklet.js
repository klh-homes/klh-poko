// AudioWorkletProcessor handling 20ms PCM16 capture (16kHz) and epoch-guarded playback (24kHz).

class PokoAudioProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.streamEpoch = 0;
    this.playedSamplePos = 0;
    this.playQueue = [];
    this.playOffset = 0;
    this.port.onmessage = (event) => {
      const msg = event.data;
      if (msg.type === "flush") {
        this.streamEpoch = msg.streamEpoch;
        this.playQueue = [];
        this.playOffset = 0;
      } else if (msg.type === "audio") {
        if (msg.streamEpoch !== this.streamEpoch) {
          return; // Discard stale-epoch audio queued in transit
        }
        this.playQueue.push(msg.samples);
      }
    };
  }

  process(inputs, outputs) {
    const input = inputs[0]?.[0];
    if (input && input.length > 0) {
      this.port.postMessage({ type: "capture", samples: input.slice() });
    }

    const output = outputs[0]?.[0];
    if (output) {
      let outIdx = 0;
      while (outIdx < output.length && this.playQueue.length > 0) {
        const chunk = this.playQueue[0];
        const remaining = chunk.length - this.playOffset;
        const take = Math.min(remaining, output.length - outIdx);
        for (let i = 0; i < take; i++) {
          output[outIdx + i] = chunk[this.playOffset + i];
        }
        outIdx += take;
        this.playOffset += take;
        this.playedSamplePos += take;
        if (this.playOffset >= chunk.length) {
          this.playQueue.shift();
          this.playOffset = 0;
        }
      }
      for (; outIdx < output.length; outIdx++) {
        output[outIdx] = 0;
      }
    }
    return true;
  }
}

registerProcessor("poko-audio-processor", PokoAudioProcessor);
