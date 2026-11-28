"""Cross-microphone / cross-device speaker-verification evaluation harness.

This module closes the PLAN.md Phase 6 gap "Evaluate cross-mic verification
accuracy". It answers two questions that cannot be answered by reading the code:

1. How accurate is the *deployed* verification path per recording device
   (accept rate, FAR/FRR at the effective threshold, ROC/AUC, EER)?
2. Does the adaptive per-device threshold (``AuthConfig.adaptive_threshold_*``)
   actually beat a single global threshold on held-out data?

Design rules (do not break them, the numbers are meaningless otherwise):

* Scoring goes through :func:`voice_agent.auth.verify.verify_audio_segment` on a
  :class:`voice_agent.auth.registry.VoiceprintRegistry`. Nothing here re-implements
  cosine similarity or the effective-threshold maths; ``verify.py`` is the single
  source of truth and this module only feeds it clips.
* Enrollment goes through ``VoiceprintRegistry.save_device`` using the same
  embedding-mean + outlier-pruning helpers that ``auth/enroll.py`` uses.
* Calibration for the adaptive threshold is seeded **only** from a calibration
  split, never from the evaluation split, and the evaluation pass runs against a
  registry whose ``record_device_outcome`` is frozen. Otherwise the run would
  self-grade: the threshold would adapt using the very outcomes being scored.
* Embeddings require ECAPA-TDNN (speechbrain + torch). When that backend is not
  available the harness refuses to invent numbers: it raises
  :class:`EmbeddingUnavailable` with the reason, unless the caller explicitly opts
  into ``SpeakerEmbedder``'s non-speaker-discriminative statistic fallback.
"""

from __future__ import annotations

import csv
import hashlib
import importlib.util
import json
import logging
import math
import random
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from ..config import AppConfig
from ..util.audio import read_wav
from ..util.time import now_ms
from .enroll import _prune_outlier_embeddings
from .registry import VoiceprintRegistry
from .speaker_embedder import SpeakerEmbedder
from .verify import verify_audio_segment

REPORT_SCHEMA = "sophia.cross_mic_eval.v1"
ECAPA_MODEL_SOURCE = "speechbrain/spkrec-ecapa-voxceleb"
FALLBACK_MODEL_SOURCE = "statistic-fallback"
SPLIT_ENROLL = "enroll"
SPLIT_CALIB = "calib"
SPLIT_EVAL = "eval"

_PATH_KEYS = ("path", "audio_path", "clip_path", "file", "filename", "audio")
_SPEAKER_KEYS = ("speaker", "user_id", "speaker_id", "target", "label_speaker")
_DEVICE_KEYS = ("device_id", "device", "microphone", "mic", "mic_id", "channel")
_SPLIT_KEYS = ("split", "subset", "partition", "fold", "role")
_CLIP_KEYS = ("clip_id", "id", "clip", "name")
_DIGEST_KEYS = ("digest", "sha256", "cache_key", "clip_key")

_PATH_ALIASES = "|".join(_PATH_KEYS)
_SPEAKER_ALIASES = "|".join(_SPEAKER_KEYS)


class ManifestError(ValueError):
    """The manifest is missing, unreadable, or semantically invalid."""


class EmbeddingUnavailable(RuntimeError):
    """ECAPA-TDNN embeddings cannot be produced and no cache covers them."""


@dataclass(frozen=True)
class ClipRecord:
    """One labelled row of the evaluation manifest."""

    clip_id: str
    path: str
    speaker: str
    device_id: str = "default"
    split: str = ""
    digest: str | None = None

    def with_split(self, split: str) -> ClipRecord:
        return ClipRecord(
            clip_id=self.clip_id,
            path=self.path,
            speaker=self.speaker,
            device_id=self.device_id,
            split=split,
            digest=self.digest,
        )


@dataclass(frozen=True)
class EvalTrial:
    """One verification attempt through the service verification path."""

    clip_id: str
    path: str
    speaker: str
    device_id: str
    split: str
    is_target: bool
    cross_device: bool
    score: float
    threshold_used: float
    accepted: bool
    matched_device_id: str | None = None
    auth_state: str | None = None
    adaptive_threshold: float | None = None


@dataclass
class EmbeddingCache:
    """Content-addressed cache of clip embeddings.

    Keys are ``sha256:<digest>`` so a cache stays valid when files are moved, and
    the cache may be used with no audio and no model present at all (threshold
    sweeps are then a pure re-scoring pass).
    """

    path: Path
    entries: dict[str, dict[str, Any]] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    hits: int = 0
    misses: int = 0

    @classmethod
    def load(cls, path: Path) -> EmbeddingCache:
        cache = cls(path=Path(path))
        if not cache.path.exists():
            return cache
        try:
            payload = json.loads(cache.path.read_text())
        except (OSError, json.JSONDecodeError) as exc:
            raise ManifestError(f"Could not read embeddings cache {cache.path}: {exc}") from exc
        cache.entries = dict(payload.get("embeddings") or {})
        cache.metadata = dict(payload.get("metadata") or {})
        return cache

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "schema": "sophia.cross_mic_eval.embeddings.v1",
            "metadata": self.metadata,
            "embeddings": self.entries,
        }
        self.path.write_text(json.dumps(payload, indent=2, sort_keys=True))

    def get(self, digest: str) -> list[float] | None:
        entry = self.entries.get(digest)
        if entry is None:
            self.misses += 1
            return None
        embedding = entry.get("embedding")
        if not isinstance(embedding, list) or not embedding:
            self.misses += 1
            return None
        self.hits += 1
        return [float(value) for value in embedding]

    def put(self, digest: str, embedding: Sequence[float], clip: ClipRecord) -> None:
        self.entries[digest] = {
            "embedding": [float(value) for value in embedding],
            "clip_id": clip.clip_id,
            "path": clip.path,
            "speaker": clip.speaker,
            "device_id": clip.device_id,
            "added_ts_ms": now_ms(),
        }

    def provenance(self) -> dict[str, Any]:
        return dict(self.metadata)


def synthetic_embedding_cache(
    records: Iterable[ClipRecord],
    path: Path,
    *,
    dim: int = 192,
    seed: int = 7,
    device_penalty: float = 0.12,
    device_penalties: dict[str, float] | None = None,
    speaker_spread: float = 0.05,
    device_spreads: dict[str, float] | None = None,
    similar_speakers: dict[str, tuple[str, float]] | None = None,
) -> EmbeddingCache:
    """Build a **synthetic** embeddings cache for tests and dry runs.

    Not a substitute for ECAPA-TDNN: it models only the shape of the problem (one
    cluster per speaker, per-device cosine offsets, impostor spread). Every entry
    is tagged ``synthetic`` so reports produced from it are flagged unreliable.
    ``device_penalties`` lets a caller model a bad mic (a large cosine offset from
    the speaker centroid), which is what the cross-mic question is about.
    ``similar_speakers`` maps an impostor label to ``(target_label, cosine)`` so
    tests can create overlapping target/impostor score distributions instead of a
    trivially separable one.
    """
    rng = random.Random(seed)
    speaker_dirs: dict[str, np.ndarray] = {}
    device_dirs: dict[str, np.ndarray] = {}
    cache = EmbeddingCache(path=Path(path))
    cache.metadata = {
        "source": "synthetic",
        "model": None,
        "dim": dim,
        "seed": seed,
        "note": "Synthetic test vectors, not ECAPA-TDNN. Reports built from this cache are NOT accuracy numbers.",
    }
    similarity = similar_speakers or {}

    def _unit(vec: np.ndarray) -> np.ndarray:
        norm = float(np.linalg.norm(vec))
        return vec / norm if norm else vec

    def _speaker_dir(speaker: str) -> np.ndarray:
        if speaker in speaker_dirs:
            return speaker_dirs[speaker]
        parent, cosine = similarity.get(speaker, (None, 0.0))
        if parent is not None and parent in speaker_dirs:
            perpendicular = _unit(np.array([rng.gauss(0.0, 1.0) for _ in range(dim)]))
            base = cosine * speaker_dirs[parent] + math.sqrt(max(1.0 - cosine**2, 0.0)) * perpendicular
        else:
            base = np.array([rng.gauss(0.0, 1.0) for _ in range(dim)])
        speaker_dirs[speaker] = _unit(base)
        return speaker_dirs[speaker]

    for record in records:
        base = _speaker_dir(record.speaker)
        if record.device_id not in device_dirs:
            device_dirs[record.device_id] = _unit(
                np.array([rng.gauss(0.0, 1.0) for _ in range(dim)])
            )
        offset = device_dirs[record.device_id]
        penalty = (device_penalties or {}).get(record.device_id, device_penalty)
        spread = (device_spreads or {}).get(record.device_id, speaker_spread)
        noise = np.array([rng.gauss(0.0, spread / math.sqrt(dim)) for _ in range(dim)])
        # Enrolled devices of the target speaker sit close to the speaker centroid;
        # any other device adds a systematic (device channel) rotation.
        mix = (1.0 - penalty) * base + penalty * offset + noise
        cache.put(_clip_digest(record), (mix / np.linalg.norm(mix)).tolist(), record)
    return cache


def _clip_digest(clip: ClipRecord) -> str:
    """Cache key for a clip: the manifest digest when given, else the file sha256."""
    if clip.digest:
        return clip.digest
    path = Path(clip.path)
    try:
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError as exc:
        raise ManifestError(f"Clip not readable: {clip.path} ({exc})") from exc
    return f"sha256:{digest}"


def _normalize_digest(value: str) -> str:
    text = value.strip().lower()
    if len(text) == 64 and all(char in "0123456789abcdef" for char in text):
        return f"sha256:{text}"
    return text


def _first_value(row: dict[str, Any], keys: Sequence[str]) -> str | None:
    for key in keys:
        value = row.get(key)
        if value is None:
            continue
        text = str(value).strip()
        if text:
            return text
    return None


def _normalize_split(value: str | None) -> str:
    if not value:
        return ""
    text = value.strip().lower()
    if text in {"enroll", "enrollment", "train", "dev", "reference"}:
        return SPLIT_ENROLL
    if text in {"calib", "calibration", "calibrate", "tune"}:
        return SPLIT_CALIB
    if text in {"eval", "evaluation", "test", "holdout", "held_out", "probe"}:
        return SPLIT_EVAL
    return text


def load_manifest(path: Path) -> list[ClipRecord]:
    """Load a JSONL/JSON/CSV manifest of ``(path, speaker, device_id)`` rows."""
    manifest_path = Path(path)
    if not manifest_path.exists():
        raise ManifestError(f"Manifest not found: {manifest_path}")
    suffix = manifest_path.suffix.lower()
    text = manifest_path.read_text()
    rows: list[dict[str, Any]] = []
    if suffix in {".csv", ".tsv"}:
        delimiter = "\t" if suffix == ".tsv" else ","
        rows = [dict(row) for row in csv.DictReader(text.splitlines(), delimiter=delimiter)]
    elif suffix == ".json":
        payload = json.loads(text)
        if isinstance(payload, dict):
            payload = payload.get("clips") or payload.get("items") or []
        rows = [dict(row) for row in payload]
    else:
        for lineno, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            try:
                rows.append(json.loads(stripped))
            except json.JSONDecodeError as exc:
                raise ManifestError(f"Manifest line {lineno} is not valid JSON: {exc}") from exc

    records: list[ClipRecord] = []
    for index, row in enumerate(rows):
        clip_path = _first_value(row, _PATH_KEYS)
        speaker = _first_value(row, _SPEAKER_KEYS)
        if not clip_path or not speaker:
            raise ManifestError(
                f"Manifest row {index + 1} needs a clip path ({_PATH_ALIASES}) and "
                f"a speaker label ({_SPEAKER_ALIASES}); got {sorted(row)}"
            )
        device_id = _first_value(row, _DEVICE_KEYS) or "default"
        clip_id = _first_value(row, _CLIP_KEYS) or f"{speaker}:{device_id}:{index:04d}"
        raw_digest = _first_value(row, _DIGEST_KEYS)
        records.append(
            ClipRecord(
                clip_id=clip_id,
                path=clip_path,
                speaker=speaker,
                device_id=device_id,
                split=_normalize_split(_first_value(row, _SPLIT_KEYS)),
                digest=_normalize_digest(raw_digest) if raw_digest else None,
            )
        )
    if not records:
        raise ManifestError(f"Manifest {manifest_path} contains no clips")
    return records


def assign_splits(
    records: Sequence[ClipRecord],
    *,
    holdout_ratio: float = 0.34,
    calib_ratio: float = 0.33,
    seed: int = 0,
) -> list[ClipRecord]:
    """Attach ``enroll`` / ``calib`` / ``eval`` splits.

    Rows that already declare a split keep it. The remainder are shuffled with a
    fixed seed (deterministic across runs, so reports are reproducible) and cut
    into enrollment (reference clips), calibration (seeds the adaptive threshold),
    and evaluation (never used to fit anything).
    """
    if not 0.0 <= holdout_ratio <= 1.0:
        raise ManifestError("holdout_ratio must be within [0, 1]")
    if not 0.0 <= calib_ratio <= 1.0:
        raise ManifestError("calib_ratio must be within [0, 1]")
    assigned = [record for record in records if record.split]
    unassigned = sorted((record for record in records if not record.split), key=lambda r: r.clip_id)
    rng = random.Random(seed)
    rng.shuffle(unassigned)
    total = len(unassigned)
    calib_count = int(round(total * calib_ratio))
    eval_count = int(round(total * holdout_ratio))
    calib_count = min(max(calib_count, 0), total)
    eval_count = min(max(eval_count, 0), total - calib_count)
    for index, record in enumerate(unassigned):
        if index < total - calib_count - eval_count:
            split = SPLIT_ENROLL
        elif index < total - eval_count:
            split = SPLIT_CALIB
        else:
            split = SPLIT_EVAL
        assigned.append(record.with_split(split))
    assigned.sort(key=lambda r: (r.split, r.speaker, r.device_id, r.clip_id))
    return assigned


def resolve_target_speaker(records: Sequence[ClipRecord], target_speaker: str | None = None) -> str:
    if target_speaker:
        return target_speaker
    enroll_counts: dict[str, int] = {}
    for record in records:
        if record.split == SPLIT_ENROLL:
            enroll_counts[record.speaker] = enroll_counts.get(record.speaker, 0) + 1
    if enroll_counts:
        return max(sorted(enroll_counts), key=lambda speaker: enroll_counts[speaker])
    counts: dict[str, int] = {}
    for record in records:
        counts[record.speaker] = counts.get(record.speaker, 0) + 1
    return max(sorted(counts), key=lambda speaker: counts[speaker])


def _ratio(numerator: float, denominator: float) -> float | None:
    return float(numerator) / float(denominator) if denominator else None


def confusion_at(
    scores: Sequence[float],
    labels: Sequence[bool],
    threshold: float,
) -> dict[str, Any]:
    """Confusion-style block for a single operating point.

    ``labels`` are ``True`` for genuine target-speaker trials. A trial is accepted
    when ``score >= threshold``, exactly as ``verify.py`` decides.
    """
    if len(scores) != len(labels):
        raise ValueError("scores and labels must have the same length")
    tp = fp = tn = fn = 0
    for score, is_target in zip(scores, labels, strict=True):
        accepted = float(score) >= float(threshold)
        if is_target:
            tp += int(accepted)
            fn += int(not accepted)
        else:
            fp += int(accepted)
            tn += int(not accepted)
    n_target = tp + fn
    n_impostor = fp + tn
    tpr = _ratio(tp, n_target)
    tnr = _ratio(tn, n_impostor)
    return {
        "threshold": float(threshold),
        "n": len(scores),
        "n_target": n_target,
        "n_impostor": n_impostor,
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "accept_rate": _ratio(tp + fp, len(scores)),
        "tpr": tpr,
        "frr": None if tpr is None else 1.0 - tpr,
        "far": None if tnr is None else 1.0 - tnr,
        "accuracy": _ratio(tp + tn, len(scores)),
        "balanced_accuracy": None
        if tpr is None or tnr is None
        else round((tpr + tnr) / 2.0, 6),
    }


def roc_auc(scores: Sequence[float], labels: Sequence[bool]) -> float | None:
    """AUC via the Mann-Whitney U statistic with mid-ranks for tied scores."""
    positives = [float(s) for s, label in zip(scores, labels, strict=True) if label]
    negatives = [float(s) for s, label in zip(scores, labels, strict=True) if not label]
    if not positives or not negatives:
        return None
    combined = [(float(s), label) for s, label in zip(scores, labels, strict=True)]
    order = sorted(range(len(combined)), key=lambda i: combined[i][0])
    ranks = [0.0] * len(combined)
    start = 0
    while start < len(order):
        end = start
        while end + 1 < len(order) and combined[order[end + 1]][0] == combined[order[start]][0]:
            end += 1
        mid_rank = (start + end) / 2.0 + 1.0
        for position in range(start, end + 1):
            ranks[order[position]] = mid_rank
        start = end + 1
    rank_sum = sum(rank for rank, (_, label) in zip(ranks, combined, strict=True) if label)
    n_pos = len(positives)
    n_neg = len(negatives)
    return (rank_sum - n_pos * (n_pos + 1) / 2.0) / (n_pos * n_neg)


def roc_points(scores: Sequence[float], labels: Sequence[bool]) -> list[dict[str, float]]:
    """ROC trace (including both corners) for plotting or CSV export.

    Points are ordered from "reject everything" to "accept everything", i.e.
    increasing FAR and decreasing FRR.
    """
    n_target = sum(1 for label in labels if label)
    n_impostor = sum(1 for label in labels if not label)
    if not n_target or not n_impostor:
        return []
    if not scores:
        return []
    candidates = sorted({float(s) for s in scores})
    span = max(candidates[-1] - candidates[0], 1e-6)
    # Descending, from "reject everything" (far=0, frr=1) to "accept everything".
    sweep = [candidates[-1] + span] + list(reversed(candidates)) + [candidates[0] - span]
    points: list[dict[str, float]] = []
    for threshold in sweep:
        block = confusion_at(scores, labels, threshold)
        points.append(
            {
                "threshold": float(threshold),
                "tpr": float(block["tpr"]),
                "far": float(block["far"]),
                "frr": float(block["frr"]),
            }
        )
    return points


def equal_error_rate(scores: Sequence[float], labels: Sequence[bool]) -> dict[str, float | None]:
    """Equal-error rate and the threshold where FAR == FRR (linearly interpolated)."""
    points = roc_points(scores, labels)
    if len(points) < 2:
        return {"eer": None, "threshold": None}
    # points are ordered from "reject everything" (far=0) to "accept everything".
    best: dict[str, float | None] = {"eer": None, "threshold": None}
    best_gap = math.inf
    for index in range(len(points) - 1):
        low, high = points[index], points[index + 1]
        low_diff = float(low["far"]) - float(low["frr"])
        high_diff = float(high["far"]) - float(high["frr"])
        if low_diff == 0.0:
            return {"eer": float(low["far"]), "threshold": float(low["threshold"])}
        if (low_diff < 0.0) != (high_diff < 0.0):
            span = high_diff - low_diff
            ratio = -low_diff / span if span else 0.0
            threshold = float(low["threshold"]) + ratio * (
                float(high["threshold"]) - float(low["threshold"])
            )
            far = float(low["far"]) + ratio * (float(high["far"]) - float(low["far"]))
            return {"eer": round(far, 6), "threshold": round(threshold, 6)}
        gap = min(abs(low_diff), abs(high_diff))
        if gap < best_gap:
            best_gap = gap
            best = {
                "eer": round(min(float(low["far"]), float(low["frr"])), 6),
                "threshold": float(low["threshold"]),
            }
    return best


def threshold_candidates(scores: Sequence[float]) -> list[float]:
    """Every decision boundary that can change a decision, plus its midpoint."""
    unique = sorted({float(score) for score in scores})
    if not unique:
        return []
    span = max(unique[-1] - unique[0], 1e-6)
    candidates = [unique[0] - span] + [
        (low + high) / 2.0 for low, high in zip(unique, unique[1:], strict=False)
    ]
    candidates.append(unique[-1] + span)
    return candidates


def best_threshold(
    scores: Sequence[float],
    labels: Sequence[bool],
    *,
    prefer: float | None = None,
) -> dict[str, Any]:
    """Threshold maximising balanced accuracy, fit on the given scores only.

    Ties are broken towards ``prefer`` (the deployed base threshold) and then
    towards the lower threshold, so the answer is deterministic and operationally
    boring rather than knife-edge.
    """
    candidates = threshold_candidates(scores)
    if not candidates:
        return {"threshold": None, "reason": "no scores"}
    scored: list[tuple[float, float, dict[str, Any]]] = []
    for threshold in candidates:
        block = confusion_at(scores, labels, threshold)
        if block["balanced_accuracy"] is None:
            continue
        scored.append((float(block["balanced_accuracy"]), -float(threshold), block))
    if not scored:
        return {
            "threshold": None,
            "reason": "need both a target and an impostor trial to fit a threshold",
        }
    best_ba = max(item[0] for item in scored)
    finalists = [item for item in scored if item[0] == best_ba]
    if prefer is not None:
        finalists.sort(key=lambda item: abs(float(item[2]["threshold"]) - float(prefer)))
    chosen = finalists[0][2]
    return {
        "threshold": round(float(chosen["threshold"]), 6),
        "balanced_accuracy": chosen["balanced_accuracy"],
        "accuracy": chosen["accuracy"],
        "tpr": chosen["tpr"],
        "far": chosen["far"],
        "frr": chosen["frr"],
        "n_candidates": len(candidates),
        "n_tied_at_optimum": len(finalists),
        "prefer": prefer,
    }


def group_trials(trials: Sequence[EvalTrial], key: Callable[[EvalTrial], str]) -> dict[str, list[EvalTrial]]:
    grouped: dict[str, list[EvalTrial]] = {}
    for trial in trials:
        grouped.setdefault(key(trial), []).append(trial)
    return grouped


def score_block(trials: Sequence[EvalTrial], thresholds: dict[str, float]) -> dict[str, Any]:
    """Score/far/frr/auc summary for one group of trials at several thresholds."""
    scores = [trial.score for trial in trials]
    labels = [trial.is_target for trial in trials]
    used = [trial.threshold_used for trial in trials]
    # The adaptive operating point is per-trial, so count the recorded decisions
    # directly instead of collapsing them onto a single threshold.
    tp = sum(1 for t in trials if t.is_target and t.accepted)
    fn = sum(1 for t in trials if t.is_target and not t.accepted)
    fp = sum(1 for t in trials if not t.is_target and t.accepted)
    tn = sum(1 for t in trials if not t.is_target and not t.accepted)
    n_target = tp + fn
    n_impostor = fp + tn
    tpr = _ratio(tp, n_target)
    tnr = _ratio(tn, n_impostor)
    return {
        "n": len(trials),
        "n_target": n_target,
        "n_impostor": n_impostor,
        "accept_rate": _ratio(tp + fp, len(trials)),
        "mean_score": round(float(np.mean(scores)), 6) if scores else None,
        "mean_score_target": round(
            float(np.mean([t.score for t in trials if t.is_target])), 6
        )
        if n_target
        else None,
        "mean_score_impostor": round(
            float(np.mean([t.score for t in trials if not t.is_target])), 6
        )
        if n_impostor
        else None,
        "auc": roc_auc(scores, labels),
        "eer": equal_error_rate(scores, labels)["eer"],
        "adaptive": {
            "accept_rate": _ratio(tp + fp, len(trials)),
            "tpr": tpr,
            "frr": None if tpr is None else round(1.0 - tpr, 6),
            "far": None if tnr is None else round(1.0 - tnr, 6),
            "accuracy": _ratio(tp + tn, len(trials)),
            "balanced_accuracy": None
            if tpr is None or tnr is None
            else round((tpr + tnr) / 2.0, 6),
            "mean_threshold_used": round(float(np.mean(used)), 6) if used else None,
            "min_threshold_used": round(float(np.min(used)), 6) if used else None,
            "max_threshold_used": round(float(np.max(used)), 6) if used else None,
        },
        "fixed_thresholds": {
            name: confusion_at(scores, labels, value) for name, value in sorted(thresholds.items())
        },
    }


def compare_global_vs_adaptive(
    fit_trials: Sequence[EvalTrial],
    holdout_trials: Sequence[EvalTrial],
    *,
    base_threshold: float,
    report_threshold: float,
    tolerance: float = 0.01,
) -> dict[str, Any]:
    """Fit one global threshold on ``fit_trials`` and compare it to adaptive on holdout."""
    fit_scores = [trial.score for trial in fit_trials]
    fit_labels = [trial.is_target for trial in fit_trials]
    fitted = best_threshold(fit_scores, fit_labels, prefer=base_threshold)
    min_eer = equal_error_rate(fit_scores, fit_labels)
    holdout_scores = [trial.score for trial in holdout_trials]
    holdout_labels = [trial.is_target for trial in holdout_trials]
    fitted_threshold = fitted.get("threshold")
    operating_points: dict[str, Any] = {
        "global_base": confusion_at(holdout_scores, holdout_labels, base_threshold),
        "global_report_default": confusion_at(holdout_scores, holdout_labels, report_threshold),
    }
    if isinstance(fitted_threshold, (int, float)):
        operating_points["global_fitted"] = confusion_at(
            holdout_scores, holdout_labels, float(fitted_threshold)
        )
    if isinstance(min_eer.get("threshold"), (int, float)):
        operating_points["global_min_eer"] = confusion_at(
            holdout_scores, holdout_labels, float(min_eer["threshold"])
        )
    adaptive = score_block(holdout_trials, {})["adaptive"]
    adaptive_ba = adaptive["balanced_accuracy"]
    comparison: dict[str, Any] = {}
    for name, block in operating_points.items():
        delta = None
        if adaptive_ba is not None and block["balanced_accuracy"] is not None:
            delta = round(float(adaptive_ba) - float(block["balanced_accuracy"]), 6)
        comparison[name] = {
            "threshold": block["threshold"],
            "accuracy": block["accuracy"],
            "balanced_accuracy": block["balanced_accuracy"],
            "far": block["far"],
            "frr": block["frr"],
            "accept_rate": block["accept_rate"],
            "adaptive_minus_balanced_accuracy": delta,
        }

    def _verdict(delta: float | None) -> str:
        if delta is None:
            return "indeterminate"
        if delta > tolerance:
            return "adaptive_better"
        if delta < -tolerance:
            return "global_better"
        return "tie"

    primary = comparison.get("global_fitted") or {}
    deployed = comparison.get("global_base") or {}
    return {
        "fit_split": {
            "n": len(fit_trials),
            "n_target": sum(1 for t in fit_trials if t.is_target),
            "n_impostor": sum(1 for t in fit_trials if not t.is_target),
            "fitted_global_threshold": fitted_threshold,
            "fit": fitted,
            "min_eer": min_eer,
        },
        "holdout_split": {"n": len(holdout_trials)},
        "holdout": comparison,
        "adaptive_holdout": adaptive,
        # Primary question: does the adaptive per-device threshold beat the best
        # single global threshold that could have been chosen from the fit split?
        "verdict": _verdict(primary.get("adaptive_minus_balanced_accuracy")),
        "verdict_vs_deployed_base": _verdict(deployed.get("adaptive_minus_balanced_accuracy")),
        "compared_against": "global_fitted" if "global_fitted" in comparison else "unavailable",
        "tolerance": tolerance,
    }


def embedding_backend_status(embedder: SpeakerEmbedder) -> dict[str, Any]:
    """Describe whether ``embedder`` is the real ECAPA-TDNN model or a stub."""
    model = getattr(embedder, "model", None)
    if model is not None:
        return {
            "model_loaded": True,
            "source": ECAPA_MODEL_SOURCE,
            "missing_packages": [],
            "reason": None,
            "reliable": True,
        }
    missing = [
        package for package in ("torch", "speechbrain") if importlib.util.find_spec(package) is None
    ]
    detail = f"missing packages: {', '.join(missing)}" if missing else "model import/download failed"
    return {
        "model_loaded": False,
        "source": FALLBACK_MODEL_SOURCE,
        "missing_packages": missing,
        "reason": (
            f"SpeakerEmbedder could not load {ECAPA_MODEL_SOURCE} ({detail}); it would emit "
            "3-value statistic vectors that carry no speaker identity"
        ),
        "reliable": False,
    }


class _WarningCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


class FrozenCalibrationRegistry(VoiceprintRegistry):
    """Registry that reports calibration but refuses to learn from new outcomes.

    Used for the evaluation pass so the adaptive threshold is exactly the one the
    calibration split produced and the held-out trials cannot nudge it.
    """

    def record_device_outcome(  # noqa: D102 - deliberate no-op
        self, device_id: str, score: float, accepted: bool, alpha: float = 0.1
    ) -> None:
        return None


@dataclass
class _Backend:
    factory: Callable[[], SpeakerEmbedder] | None = None
    embedder: SpeakerEmbedder | None = None
    status: dict[str, Any] = field(default_factory=dict)

    def get(self) -> SpeakerEmbedder:
        if self.embedder is None:
            logger = logging.getLogger("voice_agent.auth.speaker_embedder")
            capture = _WarningCapture()
            logger.addHandler(capture)
            try:
                self.embedder = (self.factory or SpeakerEmbedder)()
            finally:
                logger.removeHandler(capture)
            status = embedding_backend_status(self.embedder)
            if not status["model_loaded"] and capture.messages:
                status["reason"] = f"{status['reason']}; {capture.messages[-1]}"
            self.status = status
        return self.embedder


def build_eval_config(
    base: AppConfig,
    *,
    work_dir: Path,
    base_threshold: float,
    adaptive_enabled: bool | None = None,
) -> AppConfig:
    """Isolated config for the harness.

    * artifacts_dir points at a scratch dir, so the harness never touches the
      deployed ``results.sqlite`` / Neo4j graph and results are reproducible.
    * the Neo4j password is dropped: with no graph store there are no historical
      candidate fallbacks, so every decision is the active-head decision a device
      enrolment produces.
    * ``require_challenge`` is off: a challenge phrase has no effect on scoring.
    """
    config = base.model_copy(deep=True)
    config.paths = config.paths.model_copy(update={"artifacts_dir": str(work_dir)})
    config.neo4j = config.neo4j.model_copy(update={"password": None})
    auth_update: dict[str, Any] = {
        "threshold": float(base_threshold),
        "require_challenge": False,
    }
    if adaptive_enabled is not None:
        auth_update["adaptive_threshold_enabled"] = bool(adaptive_enabled)
    config.auth = config.auth.model_copy(update=auth_update)
    return config


def build_enrolments(
    records: Sequence[ClipRecord],
    *,
    registry: VoiceprintRegistry,
    base_threshold: float,
    embeddings: Callable[[ClipRecord], list[float]],
    prune_threshold: float = 0.5,
) -> list[dict[str, Any]]:
    """Enrol every ``(speaker, device)`` group exactly like ``auth/enroll.py`` does."""
    grouped: dict[tuple[str, str], list[ClipRecord]] = {}
    for record in records:
        grouped.setdefault((record.speaker, record.device_id), []).append(record)
    enrolled: list[dict[str, Any]] = []
    for key in sorted(grouped):
        clips = grouped[key]
        vectors: list[list[float]] = []
        samples_meta: list[dict[str, Any]] = []
        for record in clips:
            try:
                vectors.append(embeddings(record))
            except EmbeddingUnavailable as exc:
                raise EmbeddingUnavailable(f"enrolment clip {record.clip_id}: {exc}") from exc
            samples_meta.append(
                {
                    "path": record.path,
                    "clip_id": record.clip_id,
                    "source": "cross_mic_eval",
                    "added_ts_ms": now_ms(),
                    "embedding": vectors[-1],
                }
            )
        rejected: list[dict[str, Any]] = []
        if len(vectors) >= 3:
            vectors, samples_meta, rejected = _prune_outlier_embeddings(
                vectors, samples_meta, reference=None, threshold=prune_threshold
            )
        if not vectors:
            continue
        mean = np.mean(np.asarray(vectors, dtype=float), axis=0).tolist()
        metadata = {
            "samples": samples_meta,
            "sample_count": len(samples_meta),
            "append": False,
            "source": "cross_mic_eval",
            "updated_ts_ms": now_ms(),
            "rejected_outliers": [item.get("clip_id") for item in rejected],
        }
        saved = registry.save_device(
            key[0],
            key[1],
            mean,
            metadata,
            base_threshold,
            source="cross_mic_eval",
        )
        enrolled.append(
            {
                "speaker": key[0],
                "device_id": key[1],
                "n_clips": len(clips),
                "n_pruned_outliers": len(rejected),
                "embedding_dim": len(mean),
                "graph_saved": bool(saved.get("graph_saved")),
            }
        )
    return enrolled


def run_evaluation(
    records: Sequence[ClipRecord],
    *,
    config: AppConfig,
    work_dir: Path,
    base_threshold: float = 0.60,
    report_threshold: float = 0.60,
    target_speaker: str | None = None,
    cache: EmbeddingCache | None = None,
    allow_fallback_embeddings: bool = False,
    adaptive_enabled: bool | None = None,
    run_sweep: bool = True,
    tolerance: float = 0.01,
    seed: int = 0,
    holdout_ratio: float = 0.34,
    calib_ratio: float = 0.33,
    embedder_factory: Callable[[], SpeakerEmbedder] | None = SpeakerEmbedder,
) -> dict[str, Any]:
    """Run the full harness and return the machine-readable report."""
    target = resolve_target_speaker(records, target_speaker)
    assigned = assign_splits(
        records, holdout_ratio=holdout_ratio, calib_ratio=calib_ratio, seed=seed
    )
    warnings: list[str] = []
    speakers = sorted({record.speaker for record in assigned})
    if len(speakers) < 2:
        warnings.append(
            "only one speaker in the manifest: false-accept rate cannot be measured; "
            "add impostor clips from a second speaker"
        )

    work_path = Path(work_dir)
    work_path.mkdir(parents=True, exist_ok=True)
    eval_config = build_eval_config(
        config,
        work_dir=work_path / "runs",
        base_threshold=base_threshold,
        adaptive_enabled=adaptive_enabled,
    )
    backend = _Backend(factory=embedder_factory)
    cache_metadata: dict[str, Any] = {}
    if cache is not None:
        cache_metadata = cache.provenance()
        if cache_metadata.get("source") == "synthetic":
            warnings.append(
                "embeddings came from a synthetic cache (not ECAPA-TDNN): accuracy figures are "
                "pipeline smoke-test output, NOT measured speaker-verification accuracy"
            )
    if cache is None or not cache.entries:
        backend.get()
        if not backend.status.get("model_loaded") and not allow_fallback_embeddings:
            raise EmbeddingUnavailable(
                backend.status.get("reason")
                or "ECAPA-TDNN model unavailable; rerun with --allow-fallback-embeddings or an embeddings cache"
            )
        if not backend.status.get("model_loaded"):
            warnings.append(
                f"running on SpeakerEmbedder's {FALLBACK_MODEL_SOURCE} vectors: these carry no "
                "speaker identity, so FAR/FRR/AUC below are NOT accuracy measurements"
            )

    def embeddings_for(clip: ClipRecord) -> list[float]:
        digest: str | None = None
        if cache is not None:
            try:
                digest = _clip_digest(clip)
            except ManifestError:
                digest = None
            if digest is not None:
                cached = cache.get(digest)
                if cached is not None:
                    return cached
                if not Path(clip.path).exists():
                    raise EmbeddingUnavailable(
                        f"clip {clip.clip_id} is neither in the embeddings cache nor on disk ({clip.path})"
                    )
        else:
            digest = _clip_digest(clip)
        try:
            audio, sample_rate = read_wav(clip.path)
        except Exception as exc:
            raise EmbeddingUnavailable(
                f"clip {clip.clip_id} could not be read as audio ({clip.path}): "
                f"{type(exc).__name__}: {exc}"
            ) from exc
        embedding = [float(value) for value in backend.get().embed(audio, sample_rate)]
        if cache is not None and digest is not None:
            cache.put(digest, embedding, clip)
            cache.metadata = {
                "source": "speaker_embedder",
                "model": ECAPA_MODEL_SOURCE if backend.status.get("model_loaded") else FALLBACK_MODEL_SOURCE,
                "dim": len(embedding),
            }
        return embedding

    db_path = Path(eval_config.paths.artifacts_dir) / "results.sqlite"
    live_registry = VoiceprintRegistry(db_path, eval_config)
    enrolled = build_enrolments(
        [record for record in assigned if record.split == SPLIT_ENROLL],
        registry=live_registry,
        base_threshold=base_threshold,
        embeddings=embeddings_for,
    )
    enrolled_devices = sorted(
        {entry["device_id"] for entry in enrolled if entry["speaker"] == target}
    )
    if not any(entry["speaker"] == target for entry in enrolled):
        warnings.append(
            f"no enrolment clips for target speaker {target!r}; thresholds are measured "
            "without a same-speaker reference"
        )

    def run_trials(clips: Sequence[ClipRecord], registry: VoiceprintRegistry) -> list[EvalTrial]:
        trials: list[EvalTrial] = []
        for clip in clips:
            is_target = clip.speaker == target
            payload = verify_audio_segment(
                eval_config,
                "cross-mic-eval",
                target,
                np.zeros(0, dtype=np.float32),
                16000,
                registry=registry,
                precomputed_embedding=embeddings_for(clip),
            )
            matched = payload.get("device_id")
            trials.append(
                EvalTrial(
                    clip_id=clip.clip_id,
                    path=clip.path,
                    speaker=clip.speaker,
                    device_id=clip.device_id,
                    split=clip.split,
                    is_target=is_target,
                    cross_device=is_target and clip.device_id not in enrolled_devices,
                    score=float(payload.get("score") or 0.0),
                    threshold_used=float(payload.get("threshold_used") or base_threshold),
                    accepted=bool(payload.get("accepted")),
                    matched_device_id=str(matched) if matched else None,
                    auth_state=str(payload.get("auth_state")) if payload.get("auth_state") else None,
                    adaptive_threshold=(
                        float(payload["adaptive_threshold"])
                        if isinstance(payload.get("adaptive_threshold"), (int, float))
                        else None
                    ),
                )
            )
        return trials

    calib_clips = [record for record in assigned if record.split == SPLIT_CALIB]
    eval_clips = [record for record in assigned if record.split == SPLIT_EVAL]
    calib_trials = run_trials(calib_clips, live_registry) if calib_clips else []
    calibration_state = {
        entry["device_id"]: live_registry.fetch_device_calibration(entry["device_id"])
        for entry in enrolled
    }
    frozen = FrozenCalibrationRegistry(db_path, eval_config)
    eval_trials = run_trials(eval_clips, frozen)

    thresholds = {
        "base_global": base_threshold,
        "report_default": report_threshold,
    }
    report_trials = eval_trials or calib_trials
    if not eval_trials and calib_trials:
        warnings.append(
            "no eval-split clips in the manifest: reporting calibration-split results, which are "
            "in-sample because those clips seeded the adaptive thresholds"
        )

    pooled = score_block(report_trials, thresholds)
    per_device = {
        device: score_block(trials, thresholds)
        for device, trials in sorted(group_trials(report_trials, lambda t: t.device_id).items())
    }
    cross_split = {
        "same_device": score_block([t for t in report_trials if t.is_target and not t.cross_device], thresholds),
        "cross_device": score_block([t for t in report_trials if t.cross_device], thresholds),
    }

    sweep: dict[str, Any] | None = None
    if run_sweep:
        fit_trials = calib_trials
        holdout_trials = eval_trials
        fit_source = SPLIT_CALIB
        if not fit_trials or not any(t.is_target for t in fit_trials) or not any(
            not t.is_target for t in fit_trials
        ):
            # No usable calibration split: carve a deterministic fit sub-split out of eval.
            rng = random.Random(0)
            ordered = sorted(report_trials, key=lambda t: t.clip_id)
            rng.shuffle(ordered)
            cut = max(1, int(round(len(ordered) * 0.5)))
            fit_trials, holdout_trials = ordered[:cut], ordered[cut:]
            fit_source = f"{SPLIT_EVAL}_sub_split"
        sweep = compare_global_vs_adaptive(
            fit_trials,
            holdout_trials,
            base_threshold=base_threshold,
            report_threshold=report_threshold,
            tolerance=tolerance,
        )
        sweep["fit_source"] = fit_source

    cache_only = bool(cache is not None and cache.hits > 0 and cache.misses == 0)
    report: dict[str, Any] = {
        "schema": REPORT_SCHEMA,
        "status": "ok",
        "skip_reason": None,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "target_speaker": target,
        "backend": {
            "model_loaded": backend.status.get("model_loaded") if backend.status else None,
            "source": backend.status.get("source")
            if backend.status
            else (cache_metadata.get("model") or cache_metadata.get("source")),
            "reason": backend.status.get("reason") if backend.status else None,
            "missing_packages": backend.status.get("missing_packages", []) if backend.status else [],
            "allow_fallback_embeddings": allow_fallback_embeddings,
            "embeddings_cache": str(cache.path) if cache is not None else None,
            "cache_hits": cache.hits if cache is not None else 0,
            "cache_misses": cache.misses if cache is not None else 0,
            "cache_metadata": cache_metadata,
            "cache_only": cache_only,
            "synthetic_embeddings": cache_metadata.get("source") == "synthetic",
        },
        "config": {
            "base_threshold": base_threshold,
            "report_threshold": report_threshold,
            "adaptive_threshold_enabled": eval_config.auth.adaptive_threshold_enabled,
            "adaptive_threshold_min": eval_config.auth.adaptive_threshold_min,
            "adaptive_threshold_max": eval_config.auth.adaptive_threshold_max,
            "adaptive_threshold_margin": eval_config.auth.adaptive_threshold_margin,
            "adaptive_threshold_alpha": eval_config.auth.adaptive_threshold_alpha,
            "require_challenge": eval_config.auth.require_challenge,
            "artifacts_dir": str(eval_config.paths.artifacts_dir),
            "neo4j_enabled": False,
            "split_seed": seed,
            "holdout_ratio": holdout_ratio,
            "calib_ratio": calib_ratio,
        },
        "dataset": {
            "n_clips": len(assigned),
            "speakers": speakers,
            "devices": sorted({record.device_id for record in assigned}),
            "split_sizes": {
                split: sum(1 for record in assigned if record.split == split)
                for split in (SPLIT_ENROLL, SPLIT_CALIB, SPLIT_EVAL)
            },
            "enrolled": enrolled,
            "enrolled_devices": enrolled_devices,
            "device_calibration": {
                device_id: (state or None) for device_id, state in sorted(calibration_state.items())
            },
        },
        "counts": {
            "n_trials": len(report_trials),
            "n_target": sum(1 for t in report_trials if t.is_target),
            "n_impostor": sum(1 for t in report_trials if not t.is_target),
            "n_cross_device": sum(1 for t in report_trials if t.cross_device),
            "n_same_device": sum(1 for t in report_trials if t.is_target and not t.cross_device),
            "reported_split": report_trials[0].split if report_trials else None,
        },
        "pooled": pooled,
        "confusion_at_report_threshold": pooled["fixed_thresholds"]["report_default"],
        "roc_points": roc_points([t.score for t in report_trials], [t.is_target for t in report_trials]),
        "per_device": per_device,
        "same_vs_cross_device": cross_split,
        "threshold_sweep": sweep,
        "warnings": warnings,
        "trials": [asdict(trial) for trial in eval_trials],
        "calibration_trials": [asdict(trial) for trial in calib_trials],
    }
    if not backend.status.get("model_loaded") and not cache_metadata:
        report["status"] = "degraded"
        report["warnings"].append(
            "no ECAPA-TDNN model: scores came from SpeakerEmbedder's statistic fallback and "
            "must not be read as verification accuracy"
        )
    return report


def skipped_report(reason: str, *, manifest: str | None = None) -> dict[str, Any]:
    """Report skeleton used when the harness refuses to invent numbers."""
    return {
        "schema": REPORT_SCHEMA,
        "status": "skipped",
        "skip_reason": reason,
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "manifest": manifest,
        "reliability_note": (
            "No accuracy figures were produced. Fix the reason above and re-run; the harness "
            "never substitutes placeholder scores."
        ),
        "warnings": [reason],
    }


def trials_csv(trials: Sequence[EvalTrial | dict[str, Any]]) -> str:
    """Render trials as CSV for manual inspection."""
    fields = [
        "clip_id",
        "split",
        "speaker",
        "device_id",
        "is_target",
        "cross_device",
        "score",
        "threshold_used",
        "accepted",
        "matched_device_id",
        "auth_state",
        "path",
    ]
    buffer: list[str] = [",".join(fields)]
    for trial in trials:
        row = asdict(trial) if isinstance(trial, EvalTrial) else dict(trial)
        buffer.append(
            ",".join(
                f'"{str(row.get(field, ""))}"' if field == "path" else str(row.get(field, ""))
                for field in fields
            )
        )
    return "\n".join(buffer) + "\n"


def format_summary(report: dict[str, Any]) -> str:
    """Human-readable summary of a report (also used for the skipped case)."""
    if report.get("status") == "skipped":
        return "\n".join(
            [
                "CROSS-MIC EVALUATION: SKIPPED",
                f"  reason: {report.get('skip_reason')}",
                "  no accuracy numbers were produced (the harness does not fabricate scores)",
            ]
        )
    lines: list[str] = []
    backend = report.get("backend") or {}
    lines.append("CROSS-MIC SPEAKER VERIFICATION REPORT")
    lines.append(f"  schema            : {report.get('schema')}  ({report.get('generated_at')})")
    lines.append(f"  target speaker    : {report.get('target_speaker')}")
    backend_source = backend.get("source") or "unknown"
    lines.append(f"  embedding backend : {backend_source} (model_loaded={backend.get('model_loaded')})")
    if backend.get("reason"):
        lines.append(f"  backend note      : {backend['reason']}")
    if backend.get("cache_only"):
        lines.append(
            f"  embeddings cache  : {backend.get('embeddings_cache')} (cache-only run, "
            f"hits={backend.get('cache_hits')}, misses={backend.get('cache_misses')})"
        )
    elif backend.get("embeddings_cache"):
        lines.append(
            f"  embeddings cache  : {backend.get('embeddings_cache')} "
            f"(hits={backend.get('cache_hits')}, misses={backend.get('cache_misses')})"
        )
    dataset = report.get("dataset") or {}
    counts = report.get("counts") or {}
    config = report.get("config") or {}
    lines.append(
        f"  dataset           : {dataset.get('n_clips')} clips, {len(dataset.get('speakers') or [])} speakers, "
        f"devices={','.join(dataset.get('devices') or []) or '-'}"
    )
    lines.append(
        "  splits            : "
        + ", ".join(f"{split}={size}" for split, size in (dataset.get("split_sizes") or {}).items())
    )
    lines.append(
        f"  enrolled devices  : {','.join(dataset.get('enrolled_devices') or []) or '-'}"
    )
    lines.append(
        f"  trials scored     : {counts.get('n_trials')} (target={counts.get('n_target')}, "
        f"impostor={counts.get('n_impostor')}, cross-device={counts.get('n_cross_device')}, "
        f"same-device={counts.get('n_same_device')})"
    )
    lines.append(
        f"  thresholds        : base={config.get('base_threshold')} "
        f"adaptive_enabled={config.get('adaptive_threshold_enabled')} "
        f"(min={config.get('adaptive_threshold_min')}, max={config.get('adaptive_threshold_max')}, "
        f"margin={config.get('adaptive_threshold_margin')})"
    )

    def block_line(label: str, block: dict[str, Any] | None) -> str:
        if not block:
            return f"  {label:<22}: (no data)"
        ba = block.get("balanced_accuracy")
        return (
            f"  {label:<22}: FAR={_fmt(block.get('far'))} FRR={_fmt(block.get('frr'))} "
            f"BACC={_fmt(ba)} ACC={_fmt(block.get('accuracy'))} accept={_fmt(block.get('accept_rate'))}"
        )

    pooled = report.get("pooled") or {}
    lines.append("")
    lines.append("POOLED (reported split)")
    lines.append(block_line("effective/adaptive", pooled.get("adaptive")))
    for name, block in (pooled.get("fixed_thresholds") or {}).items():
        lines.append(block_line(f"global@{name}", block))
    lines.append(f"  {'AUC / EER':<22}: AUC={_fmt(pooled.get('auc'))} EER={_fmt(pooled.get('eer'))}")
    lines.append("")
    lines.append("PER DEVICE")
    header = (
        f"  {'device':<16} {'n':>4} {'tgt':>4} {'imp':>4} {'accept':>7} {'FAR':>7} {'FRR':>7} "
        f"{'BACC':>7} {'AUC':>7} {'meanThr':>8}"
    )
    lines.append(header)
    for device, block in (report.get("per_device") or {}).items():
        adaptive = block.get("adaptive") or {}
        lines.append(
            f"  {device:<16} {block.get('n', 0):>4} {block.get('n_target', 0):>4} "
            f"{block.get('n_impostor', 0):>4} {_fmt(adaptive.get('accept_rate')):>7} "
            f"{_fmt(adaptive.get('far')):>7} {_fmt(adaptive.get('frr')):>7} "
            f"{_fmt(adaptive.get('balanced_accuracy')):>7} {_fmt(block.get('auc')):>7} "
            f"{_fmt(adaptive.get('mean_threshold_used')):>8}"
        )
    same_cross = report.get("same_vs_cross_device") or {}
    lines.append("")
    lines.append("SAME-DEVICE vs CROSS-DEVICE (target clips only / cross clips)")
    for label in ("same_device", "cross_device"):
        lines.append(block_line(label, (same_cross.get(label) or {}).get("adaptive")))
    sweep = report.get("threshold_sweep")
    if sweep:
        lines.append("")
        lines.append(
            f"THRESHOLD SWEEP (fit={sweep.get('fit_source')}, "
            f"n_fit={sweep['fit_split']['n']}, n_holdout={sweep['holdout_split']['n']})"
        )
        fitted = sweep["fit_split"].get("fitted_global_threshold")
        lines.append(f"  best global threshold on fit split : {_fmt(fitted)}")
        min_eer = sweep["fit_split"].get("min_eer") or {}
        lines.append(
            f"  min-EER operating point on fit    : threshold={_fmt(min_eer.get('threshold'))} "
            f"EER={_fmt(min_eer.get('eer'))}"
        )
        for name, block in (sweep.get("holdout") or {}).items():
            lines.append(
                f"  holdout {name:<20}: BACC={_fmt(block['balanced_accuracy'])} "
                f"FAR={_fmt(block['far'])} FRR={_fmt(block['frr'])} "
                f"adaptive-BACC={_fmt(block['adaptive_minus_balanced_accuracy'])}"
            )
        lines.append(
            f"  VERDICT vs best single global  : {sweep.get('verdict')} "
            f"(compared_against={sweep.get('compared_against')})"
        )
        lines.append(f"  VERDICT vs deployed base       : {sweep.get('verdict_vs_deployed_base')}")
    warnings = report.get("warnings") or []
    if warnings:
        lines.append("")
        lines.append("WARNINGS")
        for warning in warnings:
            lines.append(f"  ! {warning}")
    return "\n".join(lines)


def _fmt(value: Any) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, float):
        return f"{value:.4f}"
    return str(value)
