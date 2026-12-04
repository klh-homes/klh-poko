"""Single-room Poko satellite. Audio stays on-device until the local wake word fires."""

import asyncio
import json
import logging
import os
import socket
import time
import wave
from collections import deque
from pathlib import Path

import numpy as np
import webrtcvad
from audio import Speakerphone
from openwakeword.model import Model
from websockets.asyncio.client import connect
from websockets.exceptions import ConnectionClosed

from klh_poko.audio.protocol import (
    FRAME_KIND_CLIENT_PCM16K,
    FRAME_KIND_SERVER_PCM24K,
    INPUT_FRAME_BYTES,
    INPUT_FRAME_SAMPLES,
    AudioFrame,
    PcmAggregator,
    decode_audio_frame,
    encode_audio_frame,
)

LOG = logging.getLogger("poko.satellite")


class WakeDetector:
    def __init__(self, directory):
        self.model = Model(
            wakeword_models=[str(directory / "hey_jarvis_v0.1.onnx")],
            embedding_model_path=str(directory / "embedding_model.onnx"),
            melspec_model_path=str(directory / "melspectrogram.onnx"),
            inference_framework="onnx",
        )
        self.windows = PcmAggregator(INPUT_FRAME_BYTES * 4)

    def score(self, frame):
        chunks = self.windows.push(frame)
        if not chunks:
            return 0.0
        return max(self.model.predict(np.frombuffer(chunks[0], dtype="<i2")).values())

    def reset(self):
        self.windows.reset()
        self.model.reset()


class Satellite:
    def __init__(self, device, detector, threshold, farewells):
        self.device = device
        self.detector = detector
        self.threshold = threshold
        self.farewells = farewells
        self.vad = webrtcvad.Vad(3)
        self.mode = "standby"
        self.epoch = 0
        self.seq = 0
        self.waiting_flush = False
        self.speech_frames = 0
        self.preroll = deque(maxlen=12)
        self.buffer = deque()

    async def send_frame(self, ws, pcm):
        frame = AudioFrame(
            FRAME_KIND_CLIENT_PCM16K, self.epoch, self.seq, self.seq * INPUT_FRAME_SAMPLES, pcm
        )
        await ws.send(encode_audio_frame(frame))
        self.seq += 1

    async def capture(self, ws):
        while True:
            pcm = await self.device.capture.get()
            if self.mode == "standby":
                if self.device.playing or time.monotonic() < self.device.mute_wake_until:
                    continue
                self.preroll.append(pcm)
                score = self.detector.score(pcm)
                if score >= self.threshold:
                    self.mode = "connecting"
                    self.buffer.extend(self.preroll)
                    self.preroll.clear()
                    await ws.send(json.dumps({"type": "wake_detected", "confidence": float(score)}))
            elif self.mode == "connecting":
                if len(self.buffer) >= 500:
                    raise TimeoutError("Live wake handshake exceeded 10 seconds")
                self.buffer.append(pcm)
            elif self.mode == "awake":
                # This producer alone drains the pre-roll, preserving wire order.
                while self.buffer:
                    await self.send_frame(ws, self.buffer.popleft())
                if (
                    self.device.playing
                    and not self.waiting_flush
                    and self.vad.is_speech(pcm, 16000)
                ):
                    self.speech_frames += 1
                    if self.speech_frames >= 3:
                        self.waiting_flush = True
                        self.device.flush(self.epoch)
                        await ws.send(
                            json.dumps(
                                {"type": "barge_in", "played_sample_pos": self.device.played}
                            )
                        )
                else:
                    self.speech_frames = 0
                await self.send_frame(ws, pcm)

    async def receive(self, ws):
        async for message in ws:
            if isinstance(message, bytes):
                f = decode_audio_frame(message)
                if (
                    f.kind == FRAME_KIND_SERVER_PCM24K
                    and f.stream_epoch == self.epoch
                    and not self.waiting_flush
                ):
                    self.device.enqueue(f.pcm, f.sample_pos + f.sample_count)
                continue
            event = json.loads(message)
            if event["type"] == "flush":
                self.epoch = event["stream_epoch"]
                self.device.flush(self.epoch)
                self.waiting_flush = False
                self.speech_frames = 0
            elif event["type"] == "state" and event["awake"]:
                self.mode = "awake"
                self.epoch = event["stream_epoch"]
            elif event["type"] == "state" and self.mode == "awake":
                self.mode = "closing"
            elif event["type"] == "sleep_notice":
                self.mode = "standby"
                self.detector.reset()
                self.buffer.clear()
                self.preroll.clear()
                self.device.farewell(self.farewells[event["pending_tasks"]])

    async def communicate(self, ws, name):
        acks = asyncio.Queue()
        self.device.ack_callback = lambda *ack: acks.put_nowait(ack)

        async def send_acks():
            while True:
                epoch, pos, active = await acks.get()
                if epoch == self.epoch and self.mode == "awake":
                    await ws.send(
                        json.dumps(
                            {
                                "type": "playback_ack",
                                "stream_epoch": epoch,
                                "played_sample_pos": pos,
                                "playback_active": active,
                            }
                        )
                    )

        await ws.send(json.dumps({"type": "hello", "mode": "standby", "satellite_id": name}))
        tasks = [
            asyncio.create_task(coro) for coro in (self.capture(ws), self.receive(ws), send_acks())
        ]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        finally:
            self.device.ack_callback = None
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def load_farewells(directory):
    result = {}
    for busy, name in [(False, "sleep"), (True, "sleep-busy")]:
        with wave.open(str(directory / (name + ".wav")), "rb") as file:
            if (file.getframerate(), file.getnchannels(), file.getsampwidth()) != (24000, 1, 2):
                raise ValueError(f"{name} must be mono 24 kHz PCM16")
            result[busy] = file.readframes(file.getnframes())
    return result


async def main():
    url = os.environ["POKO_WS_URL"]
    token = os.environ["POKO_SATELLITE_TOKEN"]
    name = os.getenv("POKO_SATELLITE_ID") or socket.gethostname()
    threshold = float(os.getenv("POKO_WAKE_THRESHOLD", "0.5"))
    if not 0 < threshold < 1:
        raise ValueError("POKO_WAKE_THRESHOLD must be between 0 and 1")
    assets = Path(os.getenv("POKO_ASSET_DIR", "/opt/poko/assets"))
    detector = WakeDetector(assets)
    farewells = load_farewells(assets)
    async for ws in connect(
        url, additional_headers={"Authorization": f"Bearer {token}"}, open_timeout=10
    ):
        with Speakerphone(
            os.getenv("POKO_INPUT_DEVICE") or None, os.getenv("POKO_OUTPUT_DEVICE") or None
        ) as device:
            detector.reset()
            try:
                await Satellite(device, detector, threshold, farewells).communicate(ws, name)
            except (ConnectionClosed, OSError) as exc:
                LOG.warning("Reconnecting after %s", type(exc).__name__)
            finally:
                await ws.close()
        await asyncio.sleep(1)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
