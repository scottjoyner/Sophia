"""Incremental (live) diarization: speaker tracking over streaming PCM.

Heavy models (Silero VAD, SpeechBrain ECAPA-TDNN) are injected as callables so
this stays usable/testable without torch installed. In production, defaults
lazy-load SpeakerEmbedder and the Silero VAD from .diarization.
"""

from __future__ import annotations

from collections.abc import Callable

import numpy as np

EmbedderFn = Callable[[np.ndarray, int], np.ndarray]
VadFn = Callable[[np.ndarray, int], bool]


class LiveDiarizer:
    def __init__(
        self,
        sample_rate: int = 16000,
        window_s: float = 2.0,
        hop_s: float = 0.5,
        embedder: EmbedderFn | None = None,
        vad: VadFn | None = None,
        new_speaker_threshold: float = 0.70,
        speaker_labels: dict[int, str] | None = None,
    ) -> None:
        self.sample_rate = sample_rate
        self.window_s = window_s
        self.hop_s = hop_s
        self._embedder = embedder
        self._vad = vad
        self.new_speaker_threshold = new_speaker_threshold
        self._speaker_labels = dict(speaker_labels or {})
        self._buffer = np.zeros(0, dtype=np.float32)
        self._buffer_start_s = 0.0
        self._stream_pos_s = 0.0
        self._centroids: list[np.ndarray] = []
        self._counts: list[int] = []
        self._open_segment: dict | None = None
        self._emitted: list[dict] = []

    def label_for(self, speaker: int) -> str:
        """Human label for a speaker id (registry override, else Speaker N)."""
        if speaker in self._speaker_labels:
            return self._speaker_labels[speaker]
        return f"Speaker {speaker + 1}"

    def _default_embedder(self, chunk: np.ndarray, sr: int) -> np.ndarray:
        from .speaker_embedder import SpeakerEmbedder

        emb = SpeakerEmbedder().embed(chunk, sr)
        return np.asarray(emb, dtype=np.float32)

    def _default_vad(self, chunk: np.ndarray, sr: int) -> bool:
        from .diarization import _vad_segments

        return bool(_vad_segments(chunk, sr, 0.3, 0.3))

    def accept(self, pcm: bytes | np.ndarray) -> list[dict]:
        if isinstance(pcm, (bytes, bytearray, memoryview)):
            samples = np.frombuffer(bytes(pcm), dtype=np.int16).astype(np.float32) / 32768.0
        else:
            samples = np.asarray(pcm, dtype=np.float32)
        if samples.size == 0:
            return []
        self._buffer = np.concatenate([self._buffer, samples])
        events: list[dict] = []
        window_n = int(self.window_s * self.sample_rate)
        hop_n = int(self.hop_s * self.sample_rate)
        while len(self._buffer) >= window_n:
            chunk = self._buffer[:window_n]
            self._process_window(chunk, self._buffer_start_s, events)
            self._buffer = self._buffer[hop_n:]
            self._buffer_start_s += self.hop_s
        self._stream_pos_s += len(samples) / self.sample_rate
        return events

    def finish(self) -> list[dict]:
        events: list[dict] = []
        window_n = int(self.window_s * self.sample_rate)
        if len(self._buffer) >= window_n // 2:
            self._process_window(self._buffer[:window_n] if len(self._buffer) >= window_n else self._pad(self._buffer, window_n), self._buffer_start_s, events)
        self._buffer = np.zeros(0, dtype=np.float32)
        if self._open_segment is not None:
            events.append(self._finalize(self._open_segment))
            self._open_segment = None
        return events

    def _pad(self, chunk: np.ndarray, n: int) -> np.ndarray:
        out = np.zeros(n, dtype=np.float32)
        out[: len(chunk)] = chunk
        return out

    def _process_window(self, chunk: np.ndarray, start_s: float, events: list[dict]) -> None:
        vad = self._vad or self._default_vad
        try:
            speaking = vad(chunk, self.sample_rate)
        except Exception:
            speaking = True
        end_s = start_s + self.window_s
        if not speaking:
            self._close_open(events)
            return
        embedder = self._embedder or self._default_embedder
        try:
            emb = np.asarray(embedder(chunk, self.sample_rate), dtype=np.float32)
        except Exception:
            return
        norm = np.linalg.norm(emb)
        if norm < 1e-6:
            return
        emb = emb / norm
        speaker, confidence = self._assign(emb)
        if self._open_segment is not None and self._open_segment["speaker"] == speaker:
            self._open_segment["end"] = end_s
            self._open_segment["confidence"] = max(self._open_segment["confidence"], confidence)
        else:
            self._close_open(events)
            self._open_segment = {"start": start_s, "end": end_s, "speaker": speaker, "confidence": confidence}

    def _close_open(self, events: list[dict]) -> None:
        if self._open_segment is not None:
            events.append(self._finalize(self._open_segment))
            self._open_segment = None

    def _finalize(self, segment: dict) -> dict:
        """Stamp a human-readable speaker label on a segment and remember it."""
        out = dict(segment)
        out["speaker_label"] = self.label_for(int(out["speaker"]))
        confidence = out.get("confidence")
        out["confidence"] = None if confidence is None or confidence != confidence else round(float(confidence), 4)
        self._emitted.append(out)
        return out

    def _assign(self, emb: np.ndarray) -> tuple[int, float]:
        best = -1
        best_sim = -1.0
        for idx, centroid in enumerate(self._centroids):
            sim = float(emb @ centroid)
            if sim > best_sim:
                best, best_sim = idx, sim
        if best >= 0 and best_sim >= self.new_speaker_threshold:
            self._centroids[best] = (self._centroids[best] * self._counts[best] + emb) / (self._counts[best] + 1)
            self._counts[best] += 1
            self._centroids[best] = self._centroids[best] / np.linalg.norm(self._centroids[best])
            return best, best_sim
        self._centroids.append(emb.copy())
        self._counts.append(1)
        return len(self._centroids) - 1, float("nan") if best < 0 else best_sim

    def segments(self) -> list[dict]:
        """Every segment emitted so far, including the still-open one."""
        out = list(self._emitted)
        if self._open_segment is not None:
            out.append(dict(self._open_segment))
        return out

    @property
    def num_speakers(self) -> int:
        return len(self._centroids)
