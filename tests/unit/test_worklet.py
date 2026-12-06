"""L1 Unit tests executing the actual `web/worklet.js` AudioWorkletProcessor in Node.js.

Verifies:
1. Playback ACK sample offsets stay aligned with server `sample_pos` across partial flush.
2. Replacement worklet initialized via `processorOptions` accepts the current epoch immediately.
3. StreamingResampler preserves fractional phase across 4 seconds of 128-sample render blocks.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

WORKLET_PATH = Path(__file__).resolve().parents[2] / "web" / "worklet.js"


def test_worklet_server_sample_pos_across_flush_and_resampler_phase() -> None:
    node_bin = shutil.which("node")
    if node_bin is None:
        pytest.skip("node binary not available on PATH")

    script = r"""
const fs = require("fs");
const vm = require("vm");

let registeredCtor = null;
const sandbox = {
  sampleRate: 24000,
  Float32Array,
  Number,
  Math,
  AudioWorkletProcessor: class {
    constructor() {
      this.messages = [];
      this.port = {
        onmessage: null,
        postMessage: (m) => this.messages.push(m),
      };
    }
  },
  registerProcessor: (_name, ctor) => {
    registeredCtor = ctor;
  },
};

const src = fs.readFileSync(process.argv[1], "utf8");
vm.runInNewContext(src, sandbox);

// 1. Milestone sequence: play 240 of 480 samples (pos 0..480), flush to epoch 1,
//    then play 480 samples starting at server samplePos 480 -> final ACK MUST be 960.
const p1 = new registeredCtor({ processorOptions: { streamEpoch: 0, playedSamplePos: 0 } });
p1.port.onmessage({
  data: {
    type: "audio",
    streamEpoch: 0,
    samplePos: 0,
    serverSamples: 480,
    samples: new Float32Array(480).fill(0.5),
  },
});
// Render 240 samples (half the frame)
const out240 = new Float32Array(240);
p1.process([[]], [[out240]]);
const posBeforeFlush = p1.playedSamplePos;

// Flush to epoch 1 and render one silent block -> must emit flush_rendered
p1.port.onmessage({ data: { type: "flush", streamEpoch: 1 } });
const silentBlock = new Float32Array(128);
p1.process([[]], [[silentBlock]]);
const flushRendered = p1.messages.find((m) => m.type === "flush_rendered");

// Queue next frame at server samplePos=480 in epoch 1 and render all 480 samples
p1.port.onmessage({
  data: {
    type: "audio",
    streamEpoch: 1,
    samplePos: 480,
    serverSamples: 480,
    samples: new Float32Array(480).fill(0.25),
  },
});
p1.process([[]], [[new Float32Array(480)]]);
const acks = p1.messages.filter((m) => m.type === "playback_ack");
const finalAck = acks[acks.length - 1];

// 2. Restarted worklet initialized at epoch 1 MUST accept epoch-1 audio immediately.
const p2 = new registeredCtor({ processorOptions: { streamEpoch: 1, playedSamplePos: 960 } });
p2.port.onmessage({
  data: {
    type: "audio",
    streamEpoch: 1,
    samplePos: 960,
    serverSamples: 480,
    samples: new Float32Array(480).fill(0.75),
  },
});
const outRestart = new Float32Array(128);
p2.process([[]], [[outRestart]]);

// 3. Phase-continuous capture resampling: 4 seconds at 24kHz (750 blocks of 128 samples = 96000)
//    MUST yield 64000 samples at 16kHz (not ~63750).
const p3 = new registeredCtor({ processorOptions: { streamEpoch: 0, playedSamplePos: 0 } });
let capturedTotal = 0;
for (let b = 0; b < 750; b++) {
  p3.process([[new Float32Array(128).fill(0.1)]], [[new Float32Array(128)]]);
}
for (const m of p3.messages) {
  if (m.type === "capture") capturedTotal += m.samples.length;
}

// 4. Reconnect flush resets streamEpoch and playedSamplePos back to 0 so new session
//    audio at samplePos=0 renders and acknowledges accurately.
p1.port.onmessage({ data: { type: "flush", streamEpoch: 0, playedSamplePos: 0 } });
p1.process([[]], [[new Float32Array(128)]]);
p1.port.onmessage({
  data: {
    type: "audio",
    streamEpoch: 0,
    samplePos: 0,
    serverSamples: 480,
    samples: new Float32Array(480).fill(0.4),
  },
});
const outReconnected = new Float32Array(480);
p1.process([[]], [[outReconnected]]);
const reconnectAcks = p1.messages.filter((m) => m.type === "playback_ack");
const reconnectFinalAck = reconnectAcks[reconnectAcks.length - 1];

console.log(JSON.stringify({
  posBeforeFlush,
  flushRenderedEpoch: flushRendered ? flushRendered.streamEpoch : null,
  finalAck,
  restartedFirstSample: outRestart[0],
  capturedTotal,
  reconnectedFirstSample: outReconnected[0],
  reconnectFinalAck,
}));
"""
    proc = subprocess.run(
        [node_bin, "-e", script, str(WORKLET_PATH)],
        capture_output=True,
        text=True,
        check=True,
    )
    data = json.loads(proc.stdout)
    assert data["posBeforeFlush"] == 240
    assert data["flushRenderedEpoch"] == 1
    assert data["finalAck"]["streamEpoch"] == 1
    assert data["finalAck"]["playedSamplePos"] == 960
    assert data["finalAck"]["playbackActive"] is False
    assert data["restartedFirstSample"] == pytest.approx(0.75)
    assert data["capturedTotal"] == 64_000
    assert data["reconnectedFirstSample"] == pytest.approx(0.4)
    assert data["reconnectFinalAck"]["streamEpoch"] == 0
    assert data["reconnectFinalAck"]["playedSamplePos"] == 480
    assert data["reconnectFinalAck"]["playbackActive"] is False
