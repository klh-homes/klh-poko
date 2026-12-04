"""L1 Unit tests for 20ms LAN PCM framing, epoch filtering, and 80ms aggregation."""

from __future__ import annotations

import pytest

from klh_poko.audio.protocol import (
    FRAME_KIND_CLIENT_PCM16K,
    FRAME_KIND_SERVER_PCM24K,
    HEADER_SIZE,
    INPUT_FRAME_BYTES,
    OUTPUT_FRAME_BYTES,
    AudioFrame,
    EpochAudioFilter,
    PcmAggregator,
    decode_audio_frame,
    encode_audio_frame,
    pcm16_rms,
)
from klh_poko.main import truncate_ws_close_reason


def test_encode_decode_20ms_audio_frame() -> None:
    pcm = b"\x01\x02" * (INPUT_FRAME_BYTES // 2)
    frame = AudioFrame(
        kind=FRAME_KIND_CLIENT_PCM16K,
        stream_epoch=7,
        seq=42,
        sample_pos=13_440,
        pcm=pcm,
    )
    raw = encode_audio_frame(frame)
    assert len(raw) == HEADER_SIZE + INPUT_FRAME_BYTES

    decoded = decode_audio_frame(raw)
    assert decoded == frame
    assert decoded.sample_count == 320


def test_epoch_filter_drops_stale_frames_after_flush() -> None:
    filt = EpochAudioFilter(initial_epoch=1)
    f_old = AudioFrame(
        kind=FRAME_KIND_SERVER_PCM24K,
        stream_epoch=1,
        seq=0,
        sample_pos=0,
        pcm=b"\x00" * OUTPUT_FRAME_BYTES,
    )
    assert filt.accept(f_old) is True

    new_epoch = filt.advance_epoch()
    assert new_epoch == 2
    assert filt.accept(f_old) is False

    f_new = AudioFrame(
        kind=FRAME_KIND_SERVER_PCM24K,
        stream_epoch=2,
        seq=0,
        sample_pos=0,
        pcm=b"\x00" * OUTPUT_FRAME_BYTES,
    )
    assert filt.accept(f_new) is True


def test_pcm_aggregator_batches_four_20ms_frames_into_80ms() -> None:
    agg = PcmAggregator(target_bytes=INPUT_FRAME_BYTES * 4)  # 80ms for openWakeWord
    chunk = b"\x11\x22" * (INPUT_FRAME_BYTES // 2)

    assert agg.push(chunk) == []
    assert agg.push(chunk) == []
    assert agg.push(chunk) == []
    windows = agg.push(chunk)
    assert len(windows) == 1
    assert len(windows[0]) == INPUT_FRAME_BYTES * 4


def test_decode_rejects_truncated_or_odd_payload() -> None:
    with pytest.raises(ValueError, match="too short"):
        decode_audio_frame(b"\x01\x00")

    bad_payload = encode_audio_frame(
        AudioFrame(kind=FRAME_KIND_CLIENT_PCM16K, stream_epoch=0, seq=0, sample_pos=0, pcm=b"")
    )
    with pytest.raises(ValueError, match="even"):
        decode_audio_frame(bad_payload + b"\x00")


def test_pcm16_rms_and_utf8_close_reason_truncation() -> None:
    assert pcm16_rms(b"\x00" * INPUT_FRAME_BYTES) == 0.0
    loud = b"\xe8\x03" * (INPUT_FRAME_BYTES // 2)  # int16 value +1000
    assert pcm16_rms(loud) == pytest.approx(1000.0)

    long_zh = "客廳燈光控制失敗原因說明" * 20
    truncated = truncate_ws_close_reason(long_zh)
    assert len(truncated.encode("utf-8")) <= 123
    assert truncated  # valid UTF-8 non-empty prefix
