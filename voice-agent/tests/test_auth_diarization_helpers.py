"""Hermetic coverage for the pure diarization segmentation helpers.

The helpers under test (``_merge_segments``, ``_split_into_chunks``,
``_build_timeline`` and ``_segment_audio_fallback``) operate only on the values
passed to them. No VAD model, speaker embedder, audio file, network or credentials
are involved, so the tests run with just numpy and pytest installed.
"""

from __future__ import annotations

import numpy as np

from voice_agent.auth.diarization import (
    _build_timeline,
    _merge_segments,
    _segment_audio_fallback,
    _split_into_chunks,
)


def test_merge_segments_combines_overlaps_and_nearby_gaps() -> None:
    segments = [
        {"start": 0.0, "end": 1.0},
        {"start": 0.8, "end": 1.4},
        {"start": 1.6, "end": 2.0},  # 0.2s gap: close enough to absorb
        {"start": 3.0, "end": 3.5},  # 1.0s gap: stays separate
    ]
    snapshot = [dict(s) for s in segments]

    merged = _merge_segments(segments, 0.3)

    assert merged == [
        {"start": 0.0, "end": 2.0},
        {"start": 3.0, "end": 3.5},
    ]
    assert segments == snapshot  # inputs are never mutated


def test_merge_segments_handles_empty_and_single_inputs() -> None:
    assert _merge_segments([], 0.3) == []
    only = [{"start": 2.0, "end": 4.0}]
    result = _merge_segments(only, 0.3)
    assert result == only
    assert result is not only


def test_split_into_chunks_passes_short_segments_through() -> None:
    segments = [{"start": 1.0, "end": 1.4}]
    assert _split_into_chunks(np.zeros(10), 10, segments, 1.5) == segments


def test_split_into_chunks_partitions_long_segments() -> None:
    segments = [{"start": 0.0, "end": 6.0}, {"start": 10.0, "end": 10.5}]
    chunks = _split_into_chunks(np.zeros(100), 10, segments, 2.0)

    assert len(chunks) == 4
    assert chunks[:3] == [
        {"start": 0.0, "end": 2.0},
        {"start": 2.0, "end": 4.0},
        {"start": 4.0, "end": 6.0},
    ]
    assert chunks[3] == {"start": 10.0, "end": 10.5}


def test_split_into_chunks_drops_unfinished_tail_window() -> None:
    # 2.8s / 1.5s gives one window; the non-integral tail is not emitted.
    chunks = _split_into_chunks(np.zeros(100), 10, [{"start": 0.0, "end": 2.8}], 1.5)
    assert chunks == [{"start": 0.0, "end": 1.5}]


def test_build_timeline_groups_speakers_and_keeps_max_confidence() -> None:
    chunks = [
        {"start": 0.0, "end": 1.0},
        {"start": 1.0, "end": 2.0},
        {"start": 2.0, "end": 3.0},
        {"start": 3.0, "end": 3.2},
    ]
    labels = np.array([0, 0, 1, 1])
    confidences = np.array([0.8, 0.91234, 0.6, 0.7])

    timeline = _build_timeline(chunks, labels, confidences, 0.5)

    assert timeline == [
        {"start": 0.0, "end": 2.0, "speaker": 0, "cluster_confidence": 0.9123},
        {"start": 2.0, "end": 3.2, "speaker": 1, "cluster_confidence": 0.7},
    ]


def test_build_timeline_drops_segments_shorter_than_minimum() -> None:
    chunks = [
        {"start": 0.0, "end": 1.0},
        {"start": 1.0, "end": 1.2},
        {"start": 1.2, "end": 2.2},
    ]
    labels = np.array([0, 1, 0])
    confidences = np.array([1.0, 0.5, 1.0])

    timeline = _build_timeline(chunks, labels, confidences, 0.5)

    assert [(s["start"], s["end"], s["speaker"]) for s in timeline] == [
        (0.0, 1.0, 0),
        (1.2, 2.2, 0),
    ]


def test_build_timeline_preserves_unknown_speaker_and_falls_back() -> None:
    unknown = _build_timeline(
        [{"start": 0.0, "end": 1.0}], np.array([-1]), np.array([0.25]), 0.5
    )
    assert unknown == [
        {"start": 0.0, "end": 1.0, "speaker": -1, "cluster_confidence": 0.25}
    ]

    # When every run is too short, emit a single neutral fallback segment.
    fallback = _build_timeline(
        [{"start": 0.126, "end": 0.2}, {"start": 0.2, "end": 0.3}],
        np.array([0, 1]),
        np.array([1.0, 1.0]),
        0.5,
    )
    assert fallback == [
        {"start": 0.13, "end": 0.3, "speaker": 0, "cluster_confidence": 1.0}
    ]
    assert _build_timeline([], np.array([]), np.array([]), 0.5) == []


def test_segment_audio_fallback_ignores_silence_and_short_audio() -> None:
    sr = 100  # deliberately tiny sample rate keeps the test fast
    assert _segment_audio_fallback(np.zeros(4 * sr), sr) == []
    assert _segment_audio_fallback(np.ones(10), sr) == []


def test_segment_audio_fallback_finds_and_merges_voiced_region() -> None:
    sr = 100
    audio = np.zeros(4 * sr, dtype=np.float32)
    audio[1 * sr : 2 * sr] = 0.5

    segments = _segment_audio_fallback(audio, sr)

    assert len(segments) == 1
    assert segments[0]["start"] == 0.75
    assert segments[0]["end"] == 2.25
