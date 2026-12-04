"""Prepare the pinned reference model and local zh-TW sign-offs at image build time."""

import hashlib
import subprocess
import tempfile
import wave
from pathlib import Path
from urllib.request import urlopen

import numpy as np
from scipy.signal import resample_poly

MODELS = {
    "hey_jarvis_v0.1": "94a13cfe60075b132f6a472e7e462e8123ee70861bc3fb58434a73712ee0d2cb",
    "melspectrogram": "ba2b0e0f8b7b875369a2c89cb13360ff53bac436f2895cced9f479fa65eb176f",
    "embedding_model": "70d164290c1d095d1d4ee149bc5e00543250a7316b59f31d056cff7bd3075c1f",
}
FAREWELLS = {
    "sleep": "我先休息囉，需要我再叫我。",
    "sleep-busy": "小蝸還在忙，我先休息囉。下次叫我，我再跟你說結果。",
}


def prepare(directory):
    directory.mkdir(exist_ok=True, parents=True)
    for name, digest in MODELS.items():
        url = f"https://github.com/dscripka/openWakeWord/releases/download/v0.5.1/{name}.onnx"
        with urlopen(url, timeout=60) as response:
            data = response.read()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"Unexpected digest for {name}")
        (directory / f"{name}.onnx").write_bytes(data)
    with tempfile.TemporaryDirectory() as tmp:
        raw = Path(tmp) / "speech.wav"
        for name, sentence in FAREWELLS.items():
            subprocess.run(["espeak-ng", "-v", "cmn", "-w", str(raw), sentence], check=True)
            with wave.open(str(raw), "rb") as src:
                pcm = np.frombuffer(src.readframes(src.getnframes()), dtype="<i2").astype(float)
                audio = resample_poly(pcm, 24000, src.getframerate()).clip(-32768, 32767)
            with wave.open(str(directory / f"{name}.wav"), "wb") as dst:
                dst.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
                dst.writeframes(audio.astype("<i2").tobytes())


if __name__ == "__main__":
    prepare(Path("/opt/poko/assets"))
