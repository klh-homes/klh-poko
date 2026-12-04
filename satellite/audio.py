"""PortAudio full-duplex device I/O with acknowledged 24 kHz playout."""

import asyncio
import threading
import time
from collections import deque

from klh_poko.audio.protocol import INPUT_FRAME_SAMPLES, OUTPUT_FRAME_BYTES, OUTPUT_FRAME_SAMPLES


class Speakerphone:
    def __init__(self, input_device=None, output_device=None):
        import sounddevice as sd

        self.loop = asyncio.get_running_loop()
        self.capture = asyncio.Queue(maxsize=50)
        self.lock = threading.Lock()
        self.queue = deque()
        self.dac_queue = deque()
        self.played = 0
        self.epoch = 0
        self.mute_wake_until = 0.0
        self.was_active = False
        self.ack_callback = None
        self.output = sd.RawOutputStream(
            device=output_device,
            channels=1,
            dtype="int16",
            samplerate=24000,
            blocksize=OUTPUT_FRAME_SAMPLES,
            latency="low",
            callback=self._render,
        )
        try:
            self.input = sd.RawInputStream(
                device=input_device,
                channels=1,
                dtype="int16",
                samplerate=16000,
                blocksize=INPUT_FRAME_SAMPLES,
                latency="low",
                callback=self._record,
            )
        except BaseException:
            self.output.close()
            raise

    def __enter__(self):
        try:
            self.output.start()
            self.input.start()
        except BaseException:
            self.__exit__(None, None, None)
            raise
        return self

    def __exit__(self, *_):
        self.input.close()
        self.output.close()

    def _record(self, data, frames, timing, status):
        self.loop.call_soon_threadsafe(self._capture, bytes(data))

    def _capture(self, data):
        if self.capture.full():
            self.capture.get_nowait()
        self.capture.put_nowait(data)

    def enqueue(self, pcm, end_pos=None):
        with self.lock:
            # Refuse excessive latency rather than silently losing acknowledged audio.
            if len(self.queue) >= 1500:
                raise BufferError("Speaker is more than 30 seconds behind")
            self.queue.append((pcm, end_pos))

    def _render(self, out, frames, timing, status):
        out[:] = bytes(len(out))
        with self.lock:
            previous = self.played
            while self.dac_queue and self.dac_queue[0][0] <= timing.currentTime:
                _, pos = self.dac_queue.popleft()
                self.played = pos
            if self.queue:
                pcm, pos = self.queue.popleft()
                out[: len(pcm)] = pcm
                if pos is None:  # Local farewell. Suppress its acoustic tail on the microphone.
                    delay = max(0, timing.outputBufferDacTime - timing.currentTime)
                    self.mute_wake_until = time.monotonic() + delay + 0.25
                else:
                    self.dac_queue.append((timing.outputBufferDacTime + frames / 24000, pos))
            active = bool(self.dac_queue)
            if self.ack_callback and (
                active != self.was_active
                or (self.played != previous and self.played // 4800 != previous // 4800)
            ):
                self.loop.call_soon_threadsafe(self.ack_callback, self.epoch, self.played, active)
            self.was_active = active

    @property
    def playing(self):
        with self.lock:
            return self.was_active or bool(self.queue)

    def flush(self, epoch):
        self.output.abort()
        with self.lock:
            self.queue.clear()
            self.dac_queue.clear()
            self.epoch = epoch
            self.was_active = False
        self.output.start()

    def farewell(self, pcm):
        for offset in range(0, len(pcm), OUTPUT_FRAME_BYTES):
            self.enqueue(pcm[offset : offset + OUTPUT_FRAME_BYTES])
