#!/usr/bin/env python3
"""Collect labelled local WAV recordings for the satellite's --evaluate command."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import wave
from contextlib import contextmanager
from pathlib import Path

LABELS = ("positive", "negative")
SAMPLE_RATE = 16_000


@contextmanager
def directory_lock(directory: Path):
    # Lock a stable inode: set.json is replaced atomically after every take.
    import fcntl

    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def add_to_manifest(path: Path, label: str) -> None:
    manifest = path.parent / "set.json"
    with directory_lock(path.parent):
        try:
            data = json.loads(manifest.read_text(encoding="utf-8"))
        except FileNotFoundError:
            data = {}
        if (
            not isinstance(data, dict)
            or set(data).difference(LABELS)
            or any(
                not isinstance(paths, list) or any(not isinstance(item, str) for item in paths)
                for paths in data.values()
            )
        ):
            raise ValueError(f"無法更新 {manifest}，請檢查 positive / negative 清單")
        data.setdefault(label, []).append(path.name)
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as temp:
            pending = Path(temp.name)
        try:
            pending.write_text(
                json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
            )
            pending.replace(manifest)
        finally:
            pending.unlink(missing_ok=True)


def record(directory: Path, label: str, seconds: int, device: str) -> None:
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        dir=directory, prefix=f"{label}-", suffix=".wav", delete=False
    ) as temp:
        path = Path(temp.name)
    try:
        print(f"開始錄音（{seconds} 秒）", flush=True)
        subprocess.run(
            [
                "arecord",
                "-q",
                "-D",
                device,
                "-t",
                "wav",
                "-f",
                "S16_LE",
                "-r",
                str(SAMPLE_RATE),
                "-c",
                "1",
                "-d",
                str(seconds),
                str(path),
            ],
            check=True,
            umask=0o077,
        )
        with wave.open(str(path), "rb") as wav:
            if (wav.getnchannels(), wav.getsampwidth(), wav.getframerate()) != (1, 2, SAMPLE_RATE):
                raise ValueError("錄音裝置未產生 16 kHz 單聲道 PCM16 WAV")
            if wav.getnframes() != seconds * SAMPLE_RATE:
                raise ValueError("錄音長度不足")
            wav.setpos(wav.getnframes() - 1)
            if len(wav.readframes(1)) != 2:
                raise ValueError("WAV 音訊不完整")
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    try:
        add_to_manifest(path, label)
    except (OSError, ValueError) as exc:
        raise ValueError(f"清單更新失敗，已保留完整錄音 {path}：{exc}") from exc
    print(f"已加入 {directory / 'set.json'}：{path.name}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="local dataset directory")
    parser.add_argument("--label", choices=LABELS, help="record one take without prompts")
    parser.add_argument(
        "--seconds", type=int, help="duration (default: 4 for wake, 60 for background)"
    )
    parser.add_argument("--device", default="default", help="ALSA capture device (arecord -L)")
    args = parser.parse_args()
    if args.seconds is not None and args.seconds < 1:
        parser.error("--seconds must be positive")
    while True:
        label = args.label
        if label is None:
            choice = input("1 喚醒詞　2 背景音　q 結束：").strip().lower()
            if choice == "q":
                return
            if choice not in ("1", "2"):
                continue
            label = LABELS[int(choice) - 1]
            input("按 Enter 開始錄音…")
        record(
            args.directory, label, args.seconds or (4 if label == "positive" else 60), args.device
        )
        if args.label:
            return


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        sys.exit("錄音已結束")
    except (OSError, ValueError, wave.Error, subprocess.CalledProcessError) as error:
        sys.exit(str(error))
