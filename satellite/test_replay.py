"""Exercise real ONNX inference and the satellite wire protocol without audio hardware."""

import asyncio
import json
import os
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from audio import Speakerphone
from client import Satellite, WakeDetector

from klh_poko.audio.protocol import INPUT_FRAME_BYTES, decode_client_audio_frame

RECORDING = Path(__file__).resolve().parents[1] / "tests/fixtures/satellite/hey-jarvis-command.wav"


class Device:
    def __init__(self):
        self.capture = asyncio.Queue()
        self.playing = False
        self.mute_wake_until = 0.0
        self.played = 0
        self.farewells = []

    def flush(self, epoch):
        pass

    def farewell(self, pcm):
        self.farewells.append(pcm)


class Peer:
    def __init__(self):
        self.sent = []
        self.events = asyncio.Queue()

    async def send(self, msg):
        self.sent.append(msg)

    def __aiter__(self):
        return self

    async def __anext__(self):
        msg = await self.events.get()
        if msg is None:
            raise StopAsyncIteration
        return json.dumps(msg)


class WakeSessionTest(unittest.IsolatedAsyncioTestCase):
    async def test_ack_waits_for_dac_and_flush_discards_queued_audio(self):
        with patch.dict("sys.modules", {"sounddevice": Mock()}):
            device = Speakerphone()
        acks = []
        device.ack_callback = lambda *args: acks.append(args)
        frame = b"\x01\x02" * 480

        async def render(now):
            buf = bytearray(960)
            timing = SimpleNamespace(currentTime=now, outputBufferDacTime=now + 0.04)
            device._render(buf, 480, timing, None)
            await asyncio.sleep(0)
            return buf

        device.enqueue(frame, 480)
        self.assertEqual(await render(0), frame)
        self.assertEqual(acks, [(0, 0, True)])
        await render(0.02)
        self.assertEqual(device.played, 0)
        await render(0.061)
        self.assertEqual(acks[-1], (0, 480, False))

        device.enqueue(frame, 960)
        device.flush(1)
        self.assertEqual(await render(1), bytes(960))
        self.assertEqual(device.played, 480)
        device.farewell(frame)
        self.assertEqual(await render(2), frame)
        self.assertEqual(device.played, 480)
        self.assertEqual(len(acks), 2)

    async def test_recorded_command_and_sleep(self):
        device = Device()
        peer = Peer()
        detector = WakeDetector(Path(os.environ.get("POKO_ASSET_DIR", "/opt/poko/assets")))
        client = Satellite(device, detector, 0.5, {False: b"idle", True: b"busy"})
        with wave.open(str(RECORDING), "rb") as file:
            pcm = file.readframes(file.getnframes())
        chunks = [
            pcm[i : i + INPUT_FRAME_BYTES].ljust(INPUT_FRAME_BYTES, b"\0")
            for i in range(0, len(pcm), INPUT_FRAME_BYTES)
        ]
        run = asyncio.create_task(client.communicate(peer, "kitchen"))
        try:
            for block in chunks:
                device.capture.put_nowait(block)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            controls = [json.loads(m) for m in peer.sent]
            self.assertEqual([m["type"] for m in controls], ["hello", "wake_detected"])
            self.assertGreaterEqual(controls[1]["confidence"], 0.5)
            await peer.events.put({"type": "state", "awake": True, "stream_epoch": 0})
            await asyncio.sleep(0)
            await device.capture.put(bytes(INPUT_FRAME_BYTES))
            await asyncio.sleep(0)
            audio = [decode_client_audio_frame(m) for m in peer.sent if isinstance(m, bytes)]
            self.assertGreater(len(audio), 40)
            self.assertEqual([f.seq for f in audio], list(range(len(audio))))
            self.assertEqual([f.pcm for f in audio[:-1]], chunks[-len(audio) + 1 :])
            await peer.events.put({"type": "flush", "stream_epoch": 1})
            await peer.events.put({"type": "state", "awake": False, "stream_epoch": 1})
            await peer.events.put({"type": "sleep_notice", "pending_tasks": True})
            await asyncio.sleep(0)
            sent = len(peer.sent)
            for _ in range(20):
                device.capture.put_nowait(bytes(INPUT_FRAME_BYTES))
            await asyncio.sleep(0)
            self.assertEqual(sent, len(peer.sent))
            self.assertEqual(device.farewells, [b"busy"])
            self.assertEqual(client.mode, "standby")
        finally:
            await peer.events.put(None)
            await asyncio.wait_for(run, 3)


if __name__ == "__main__":
    unittest.main()
