"""Exercise the offline laptop recorder's CLI with a controlled ALSA input."""

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def test_recordings_and_manifest_survive_parallel_and_failed_takes(tmp_path: Path) -> None:
    arecord = tmp_path / "arecord"
    arecord.write_text(
        f"#!{sys.executable}\n"
        "import sys, wave\n"
        "args = sys.argv[1:]\n"
        "assert args[args.index('-f')+1] == 'S16_LE'\n"
        "with wave.open(args[-1], 'wb') as out:\n"
        "    out.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))\n"
        "    if args[args.index('-D')+1] != 'short': out.writeframes(bytes(32000))\n"
    )
    arecord.chmod(0o700)
    dataset = tmp_path / "recordings"
    env = dict(os.environ, PATH=f"{tmp_path}:{os.environ['PATH']}")

    def take(label: str, device: str = "default") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                str(ROOT / "satellite" / "record.py"),
                str(dataset),
                "--label",
                label,
                "--seconds",
                "1",
                "--device",
                device,
            ],
            capture_output=True,
            text=True,
            env=env,
        )

    with ThreadPoolExecutor(2) as pool:
        assert all(p.returncode == 0 for p in pool.map(take, ["positive", "negative"]))
    manifest = dataset / "set.json"
    recorded = json.loads(manifest.read_text())
    assert set(recorded) == {"positive", "negative"}
    names = {recorded[k][0] for k in recorded}
    assert names == {p.name for p in dataset.glob("*.wav")}
    assert len(names) == 2
    assert take("negative", "short").returncode != 0
    assert json.loads(manifest.read_text()) == recorded
    assert names == {p.name for p in dataset.glob("*.wav")}
    manifest.write_text("{broken")
    failed = take("positive")
    assert failed.returncode and "已保留完整錄音" in failed.stderr
    assert manifest.read_text() == "{broken"
    assert len(list(dataset.glob("*.wav"))) == 3
