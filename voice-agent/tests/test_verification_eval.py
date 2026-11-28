from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from voice_agent.auth.registry import VoiceprintRegistry
from voice_agent.auth.verification_eval import (
    ClipRecord,
    EmbeddingCache,
    EmbeddingUnavailable,
    EvalTrial,
    FrozenCalibrationRegistry,
    assign_splits,
    best_threshold,
    build_eval_config,
    compare_global_vs_adaptive,
    confusion_at,
    embedding_backend_status,
    equal_error_rate,
    format_summary,
    load_manifest,
    roc_auc,
    roc_points,
    run_evaluation,
    skipped_report,
    synthetic_embedding_cache,
    threshold_candidates,
    trials_csv,
)
from voice_agent.auth.verify import verify_audio_segment
from voice_agent.config import AppConfig, PathsConfig

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPT = REPO_ROOT / "voice-agent" / "scripts" / "eval_cross_mic_accuracy.py"


# --------------------------------------------------------------------------- #
# confusion matrix maths
# --------------------------------------------------------------------------- #


def test_confusion_at_counts_and_rates():
    scores = [0.9, 0.8, 0.4, 0.2]
    labels = [True, True, False, False]
    block = confusion_at(scores, labels, 0.75)
    assert (block["tp"], block["fn"], block["fp"], block["tn"]) == (2, 0, 0, 2)
    assert block["far"] == 0.0
    assert block["frr"] == 0.0
    assert block["balanced_accuracy"] == 1.0
    assert block["accept_rate"] == 0.5

    block = confusion_at(scores, labels, 0.35)
    assert (block["tp"], block["fn"], block["fp"], block["tn"]) == (2, 0, 1, 1)
    assert block["far"] == pytest.approx(0.5)
    assert block["balanced_accuracy"] == pytest.approx(0.75)

    block = confusion_at(scores, labels, 0.85)
    assert (block["tp"], block["fn"]) == (1, 1)
    assert block["frr"] == pytest.approx(0.5)


def test_confusion_at_accepts_on_equality_like_verify():
    # verify.py accepts when score >= threshold; the report must agree.
    block = confusion_at([0.6, 0.59], [True, False], 0.6)
    assert block["tp"] == 1
    assert block["tn"] == 1


def test_confusion_at_missing_class_returns_none():
    block = confusion_at([0.9, 0.8], [True, True], 0.6)
    assert block["far"] is None
    assert block["frr"] == 0.0
    assert block["balanced_accuracy"] is None
    assert block["accuracy"] == 1.0


def test_confusion_at_length_mismatch_raises():
    with pytest.raises(ValueError):
        confusion_at([0.5], [True, False], 0.6)


# --------------------------------------------------------------------------- #
# ROC / AUC / EER
# --------------------------------------------------------------------------- #


def test_roc_auc_perfect_and_inverted():
    assert roc_auc([0.9, 0.8, 0.2, 0.1], [True, True, False, False]) == 1.0
    assert roc_auc([0.1, 0.2, 0.8, 0.9], [True, True, False, False]) == 0.0
    assert roc_auc([0.5, 0.5, 0.5, 0.5], [True, True, False, False]) == 0.5


def test_roc_auc_ties_use_mid_ranks():
    # one target tied with one impostor, the other target clearly higher
    assert roc_auc([0.9, 0.5, 0.1], [True, False, False]) == 1.0
    assert roc_auc([0.5, 0.5, 0.1], [True, False, False]) == pytest.approx(0.75)
    assert roc_auc([0.9], [True]) is None


def test_roc_points_span_both_corners_and_are_monotonic():
    scores = [0.9, 0.7, 0.3, 0.1]
    labels = [True, True, False, False]
    points = roc_points(scores, labels)
    assert points[0]["far"] == 0.0 and points[0]["tpr"] == 0.0
    assert points[-1]["far"] == 1.0 and points[-1]["tpr"] == 1.0
    assert points[0]["threshold"] > points[-1]["threshold"]
    assert roc_points([0.5, 0.6], [True, True]) == []


def test_equal_error_rate_perfectly_separated_is_zero():
    result = equal_error_rate([0.9, 0.8, 0.2, 0.1], [True, True, False, False])
    assert result["eer"] == 0.0
    assert result["threshold"] is not None


def test_equal_error_rate_overlapping_is_between_zero_and_half():
    scores = [0.9, 0.8, 0.7, 0.75, 0.65, 0.2, 0.3, 0.85]
    labels = [True, True, True, True, True, False, False, False]
    result = equal_error_rate(scores, labels)
    assert 0.0 < float(result["eer"]) <= 0.5


def test_equal_error_rate_single_class_is_none():
    assert equal_error_rate([0.5, 0.6], [True, True]) == {"eer": None, "threshold": None}


# --------------------------------------------------------------------------- #
# threshold fitting
# --------------------------------------------------------------------------- #


def test_threshold_candidates_are_midpoints_plus_outer_bounds():
    candidates = threshold_candidates([0.1, 0.3, 0.9])
    assert len(candidates) == 4
    assert candidates[1] == pytest.approx(0.2)
    assert candidates[2] == pytest.approx(0.6)
    assert candidates[0] < 0.1
    assert candidates[-1] > 0.9


def test_best_threshold_picks_balanced_accuracy_optimum():
    # targets {0.9, 0.88}, impostors {0.8, 0.4}: any cut in (0.8, 0.88) is perfect
    fitted = best_threshold([0.9, 0.88, 0.8, 0.4], [True, True, False, False], prefer=0.6)
    assert fitted["balanced_accuracy"] == 1.0
    assert 0.8 < float(fitted["threshold"]) <= 0.88
    assert fitted["far"] == 0.0 and fitted["frr"] == 0.0


def test_best_threshold_breaks_ties_towards_preferred_value():
    # No threshold separates these, so two boundaries tie at the optimum.
    scores = [0.9, 0.8, 0.85, 0.75]
    labels = [True, True, False, False]
    assert best_threshold(scores, labels, prefer=0.6)["threshold"] == pytest.approx(0.775)
    assert best_threshold(scores, labels, prefer=1.0)["threshold"] == pytest.approx(0.875)
    fitted = best_threshold(scores, labels, prefer=0.6)
    assert fitted["n_tied_at_optimum"] == 2
    assert fitted["balanced_accuracy"] == pytest.approx(0.75)


def test_best_threshold_needs_both_classes():
    assert best_threshold([0.5, 0.6], [True, True], prefer=0.6)["threshold"] is None
    assert best_threshold([], [], prefer=0.6)["threshold"] is None


# --------------------------------------------------------------------------- #
# manifest + splits
# --------------------------------------------------------------------------- #


def test_load_manifest_jsonl_with_alias_columns(tmp_path: Path):
    path = tmp_path / "m.jsonl"
    path.write_text(
        "\n".join(
            [
                json.dumps({"audio_path": "/a.wav", "user_id": "scott", "mic": "phone", "subset": "train"}),
                json.dumps({"path": "/b.wav", "speaker": "bob", "device_id": "car", "split": "TEST"}),
            ]
        )
    )
    records = load_manifest(path)
    assert [(r.speaker, r.device_id, r.split) for r in records] == [
        ("scott", "phone", "enroll"),
        ("bob", "car", "eval"),
    ]
    assert records[0].clip_id.startswith("scott:phone")


def test_load_manifest_csv_and_digest_column(tmp_path: Path):
    path = tmp_path / "m.csv"
    path.write_text("path,speaker,device_id,sha256\na.wav,scott,phone," + "ab" * 32 + "\n")
    record = load_manifest(path)[0]
    assert record.digest == f"sha256:{'ab' * 32}"


def test_load_manifest_rejects_incomplete_rows(tmp_path: Path):
    path = tmp_path / "bad.jsonl"
    path.write_text(json.dumps({"path": "/a.wav"}))
    with pytest.raises(Exception) as excinfo:
        load_manifest(path)
    assert "speaker" in str(excinfo.value)

    missing = tmp_path / "nope.jsonl"
    with pytest.raises(Exception):
        load_manifest(missing)

    empty = tmp_path / "empty.jsonl"
    empty.write_text("")
    with pytest.raises(Exception):
        load_manifest(empty)


def test_assign_splits_is_deterministic_and_keeps_declared_splits():
    declared = [ClipRecord(f"d{i}", f"/d{i}.wav", "scott", "phone", split="eval") for i in range(20)]
    undeclared = [ClipRecord(f"u{i}", f"/u{i}.wav", "scott", "phone") for i in range(20)]
    records = declared + undeclared
    first = assign_splits(records, holdout_ratio=0.25, calib_ratio=0.25, seed=3)
    second = assign_splits(list(reversed(records)), holdout_ratio=0.25, calib_ratio=0.25, seed=3)
    assert [(r.clip_id, r.split) for r in first] == [(r.clip_id, r.split) for r in second]
    assert all(r.split == "eval" for r in first if r.clip_id.startswith("d"))
    counts = {split: sum(1 for r in first if r.split == split) for split in ("enroll", "calib", "eval")}
    assert counts == {"enroll": 10, "calib": 5, "eval": 25}  # 20 declared + 5 assigned


def test_assign_splits_validates_ratios():
    record = ClipRecord("c1", "/c1.wav", "scott")
    with pytest.raises(Exception):
        assign_splits([record], holdout_ratio=1.5)
    with pytest.raises(Exception):
        assign_splits([record], calib_ratio=-0.1)


# --------------------------------------------------------------------------- #
# embeddings cache + backend gating
# --------------------------------------------------------------------------- #


def test_embedding_cache_roundtrip_and_counters(tmp_path: Path):
    cache = EmbeddingCache.load(tmp_path / "missing.json")
    assert cache.entries == {}
    cache.put("sha256:aa", [0.1, 0.2], ClipRecord("c", "/c.wav", "s"))
    cache.metadata = {"source": "speaker_embedder", "model": "ecapa"}
    cache.save()

    reloaded = EmbeddingCache.load(tmp_path / "missing.json")
    assert reloaded.get("sha256:aa") == pytest.approx([0.1, 0.2])
    assert reloaded.get("sha256:bb") is None
    assert (reloaded.hits, reloaded.misses) == (1, 1)
    assert reloaded.provenance()["source"] == "speaker_embedder"


def test_embedding_cache_rejects_broken_json(tmp_path: Path):
    path = tmp_path / "broken.json"
    path.write_text("{not json")
    with pytest.raises(Exception):
        EmbeddingCache.load(path)


def test_synthetic_cache_is_labelled_unreliable(tmp_path: Path):
    records = [
        ClipRecord("a", "/a.wav", "scott", "phone", digest="sha256:a"),
        ClipRecord("b", "/b.wav", "scott", "car", digest="sha256:b"),
    ]
    cache = synthetic_embedding_cache(records, tmp_path / "c.json", dim=16, seed=1)
    assert cache.provenance()["source"] == "synthetic"
    first = np.asarray(cache.get("sha256:a"))
    second = np.asarray(cache.get("sha256:b"))
    assert first.shape == (16,) and second.shape == (16,)
    assert float(np.dot(first, second)) < 0.99  # per-device offset applied


def test_embedding_backend_status_flags_missing_model():
    class Stub:
        model = None

    status = embedding_backend_status(Stub())
    assert status["model_loaded"] is False
    assert status["reliable"] is False
    assert "ecapa" in status["reason"].lower()

    class Loaded:
        model = object()

    status = embedding_backend_status(Loaded())
    assert status["model_loaded"] is True
    assert status["reliable"] is True


# --------------------------------------------------------------------------- #
# calibration freezing + shared verification path
# --------------------------------------------------------------------------- #


def _config(tmp_path: Path, **auth) -> AppConfig:
    config = AppConfig(
        paths=PathsConfig(artifacts_dir=str(tmp_path / "runs"), workspace_dir=str(tmp_path / "ws"))
    )
    if auth:
        config.auth = config.auth.model_copy(update=auth)
    return config


def test_frozen_calibration_registry_reads_but_does_not_learn(tmp_path: Path):
    db = tmp_path / "vp.sqlite"
    live = VoiceprintRegistry(db, _config(tmp_path))
    live.record_device_outcome("phone", 0.9, True, alpha=0.5)
    frozen = FrozenCalibrationRegistry(db, _config(tmp_path))
    assert frozen.fetch_device_calibration("phone")["accepted_mean"] == pytest.approx(0.9)
    frozen.record_device_outcome("phone", 0.1, False, alpha=0.5)
    assert frozen.fetch_device_calibration("phone")["n_rejected"] == 0


def test_precomputed_embedding_uses_the_same_verify_path(tmp_path: Path):
    config = _config(tmp_path)
    registry = VoiceprintRegistry(tmp_path / "runs" / "results.sqlite", config)
    registry.save_device("scott", "phone", [1.0, 0.0, 0.0], {"samples": []}, 0.6)

    class StubEmbedder:
        def embed(self, samples, sample_rate):
            return [0.6, 0.8, 0.0]

    with_embedder = verify_audio_segment(
        config, "s", "scott", np.zeros(4, dtype=np.float32), 16000, registry=registry, embedder=StubEmbedder()
    )
    precomputed = verify_audio_segment(
        config,
        "s",
        "scott",
        np.zeros(0, dtype=np.float32),
        16000,
        registry=registry,
        precomputed_embedding=[0.6, 0.8, 0.0],
    )
    for key in ("score", "accepted", "threshold_used", "auth_state", "device_id"):
        assert with_embedder[key] == precomputed[key]
    assert precomputed["score"] == pytest.approx(0.6)


# --------------------------------------------------------------------------- #
# report assembly + threshold sweep
# --------------------------------------------------------------------------- #


def _trial(score: float, *, target: bool, threshold: float, accepted: bool, device: str = "d", clip: str = "c"):
    return EvalTrial(
        clip_id=clip,
        path=f"/{clip}.wav",
        speaker="scott" if target else "other",
        device_id=device,
        split="eval",
        is_target=target,
        cross_device=False,
        score=score,
        threshold_used=threshold,
        accepted=accepted,
    )


def test_compare_global_vs_adaptive_verdicts():
    # Holdout impostors sit above every global threshold the fit split could pick,
    # but below the adaptive (calibrated) one.
    fit = [
        _trial(0.9, target=True, threshold=0.9, accepted=True),
        _trial(0.88, target=True, threshold=0.9, accepted=True),
        _trial(0.3, target=False, threshold=0.9, accepted=False),
        _trial(0.1, target=False, threshold=0.9, accepted=False),
    ]
    holdout = [
        _trial(0.9, target=True, threshold=0.9, accepted=True),
        _trial(0.88, target=True, threshold=0.9, accepted=True),
        _trial(0.86, target=False, threshold=0.9, accepted=False),
        _trial(0.85, target=False, threshold=0.9, accepted=False),
    ]
    result = compare_global_vs_adaptive(fit, holdout, base_threshold=0.6, report_threshold=0.6)
    assert result["verdict"] == "adaptive_better"
    assert result["verdict_vs_deployed_base"] == "adaptive_better"
    assert result["holdout"]["global_base"]["far"] == pytest.approx(1.0)
    assert result["holdout"]["global_fitted"]["far"] == pytest.approx(1.0)
    assert result["adaptive_holdout"]["far"] == 0.0
    assert 0.3 < float(result["fit_split"]["fitted_global_threshold"]) <= 0.88

    # a single global threshold at the fitted value is as good as adaptive here
    even_fit = [
        _trial(0.9, target=True, threshold=0.9, accepted=True),
        _trial(0.88, target=True, threshold=0.9, accepted=True),
        _trial(0.865, target=False, threshold=0.9, accepted=False),
        _trial(0.5, target=False, threshold=0.9, accepted=False),
    ]
    result = compare_global_vs_adaptive(even_fit, holdout, base_threshold=0.6, report_threshold=0.6)
    assert result["verdict"] == "tie"
    assert result["holdout"]["global_fitted"]["balanced_accuracy"] == 1.0


def test_compare_global_vs_adaptive_handles_single_class_holdout():
    fit = [_trial(0.9, target=True, threshold=0.6, accepted=True)]
    holdout = [_trial(0.9, target=True, threshold=0.6, accepted=True)]
    result = compare_global_vs_adaptive(fit, holdout, base_threshold=0.6, report_threshold=0.6)
    assert result["verdict"] == "indeterminate"


def _corpus_records() -> list[ClipRecord]:
    records: list[ClipRecord] = []

    def add(clip_id: str, speaker: str, device: str, split: str) -> None:
        records.append(
            ClipRecord(
                clip_id=clip_id,
                path=f"/nonexistent/{clip_id}.wav",
                speaker=speaker,
                device_id=device,
                split=split,
                digest=f"key:{clip_id}",
            )
        )

    for index in range(3):
        add(f"phone-enroll-{index}", "scott", "phone", "enroll")
        add(f"car-enroll-{index}", "scott", "car-mic", "enroll")
    for index in range(4):
        add(f"phone-calib-{index}", "scott", "phone", "calib")
        add(f"car-calib-{index}", "scott", "car-mic", "calib")
        add(f"kitchen-calib-{index}", "other", "kitchen", "calib")
        add(f"phone-eval-{index}", "scott", "phone", "eval")
        add(f"car-eval-{index}", "scott", "car-mic", "eval")
        add(f"kitchen-eval-{index}", "other", "kitchen", "eval")
    return records


def test_run_evaluation_end_to_end_on_synthetic_cache(tmp_path: Path):
    records = _corpus_records()
    cache = synthetic_embedding_cache(
        records,
        tmp_path / "embeddings.json",
        dim=32,
        seed=11,
        device_penalties={"phone": 0.05, "car-mic": 0.30, "kitchen": 0.10},
        similar_speakers={"other": ("scott", 0.6)},
    )
    report = run_evaluation(
        records,
        config=_config(tmp_path),
        work_dir=tmp_path / "work",
        base_threshold=0.60,
        report_threshold=0.60,
        cache=cache,
        target_speaker="scott",
    )
    assert report["status"] == "ok"
    assert report["target_speaker"] == "scott"
    assert report["backend"]["cache_hits"] == len(records)
    assert report["dataset"]["enrolled_devices"] == ["car-mic", "phone"]
    assert report["counts"]["n_trials"] == 12  # 4 eval clips x 3 devices
    assert report["counts"]["n_target"] == 8
    assert report["counts"]["n_impostor"] == 4
    assert report["counts"]["n_cross_device"] == 0  # car-mic was enrolled here
    assert set(report["per_device"]) == {"phone", "car-mic", "kitchen"}
    assert report["pooled"]["auc"] is not None
    assert report["pooled"]["eer"] is not None
    assert report["confusion_at_report_threshold"]["threshold"] == 0.60
    assert report["threshold_sweep"]["fit_source"] == "calib"
    assert any("synthetic cache" in warning for warning in report["warnings"])

    calib_ids = {trial["clip_id"] for trial in report["calibration_trials"]}
    eval_ids = {trial["clip_id"] for trial in report["trials"]}
    assert calib_ids and eval_ids and not (calib_ids & eval_ids)

    # the adaptive threshold really came from verify.py, not a flat constant
    assert any(trial["threshold_used"] != 0.60 for trial in report["trials"])
    summary = format_summary(report)
    assert "CROSS-MIC SPEAKER VERIFICATION REPORT" in summary
    assert "PER DEVICE" in summary
    assert trials_csv(report["trials"]).splitlines()[0].startswith("clip_id,split,speaker")


def test_run_evaluation_flags_cross_device_clips(tmp_path: Path):
    # car-mic was never enrolled: its clips must be reported as cross-device.
    records = [r for r in _corpus_records() if not r.clip_id.startswith("car-enroll")]
    cache = synthetic_embedding_cache(records, tmp_path / "c.json", dim=32, seed=5)
    report = run_evaluation(
        records,
        config=_config(tmp_path),
        work_dir=tmp_path / "work",
        cache=cache,
        target_speaker="scott",
    )
    assert report["dataset"]["enrolled_devices"] == ["phone"]
    assert report["counts"]["n_cross_device"] == 4
    assert report["same_vs_cross_device"]["cross_device"]["n"] == 4
    assert report["same_vs_cross_device"]["same_device"]["n"] == 4
    cross_clips = {t["clip_id"] for t in report["trials"] if t["cross_device"]}
    assert cross_clips == {f"car-eval-{i}" for i in range(4)}


def test_run_evaluation_raises_when_embeddings_are_missing(tmp_path: Path):
    records = _corpus_records()
    empty = EmbeddingCache.load(tmp_path / "empty.json")
    with pytest.raises(EmbeddingUnavailable):
        run_evaluation(
            records,
            config=_config(tmp_path),
            work_dir=tmp_path / "work",
            cache=empty,
            target_speaker="scott",
        )


def test_run_evaluation_single_speaker_warns_about_missing_impostors(tmp_path: Path):
    records = [r for r in _corpus_records() if r.speaker == "scott"]
    cache = synthetic_embedding_cache(records, tmp_path / "c.json", dim=32, seed=2)
    report = run_evaluation(
        records, config=_config(tmp_path), work_dir=tmp_path / "work", cache=cache, target_speaker="scott"
    )
    assert any("impostor" in warning for warning in report["warnings"])
    assert report["counts"]["n_impostor"] == 0


def test_run_evaluation_without_model_skips_by_default(tmp_path: Path):
    if importlib.util.find_spec("torch") and importlib.util.find_spec("speechbrain"):
        pytest.skip("ECAPA-TDNN backend is installed in this environment")
    records = _corpus_records()
    with pytest.raises(EmbeddingUnavailable) as excinfo:
        run_evaluation(records, config=_config(tmp_path), work_dir=tmp_path / "work", target_speaker="scott")
    assert "speechbrain" in str(excinfo.value)


def test_run_evaluation_sub_splits_when_no_calibration_split(tmp_path: Path):
    # Everything is declared "eval": the sweep must carve its own fit/holdout split
    # rather than grading a threshold on the data it reports.
    records = [r.with_split("eval") for r in _corpus_records()]
    cache = synthetic_embedding_cache(records, tmp_path / "c.json", dim=32, seed=13)
    report = run_evaluation(
        records,
        config=_config(tmp_path),
        work_dir=tmp_path / "work",
        cache=cache,
        target_speaker="scott",
    )
    sweep = report["threshold_sweep"]
    assert sweep["fit_source"] == "eval_sub_split"
    assert sweep["fit_split"]["n"] + sweep["holdout_split"]["n"] == report["counts"]["n_trials"]
    assert sweep["fit_split"]["n"] > 0


def test_build_eval_config_isolates_graph_and_artifacts(tmp_path: Path):
    base = _config(tmp_path, adaptive_threshold_enabled=True)
    base.neo4j = base.neo4j.model_copy(update={"password": "secret"})
    base.auth.require_challenge = True
    config = build_eval_config(base, work_dir=tmp_path / "work", base_threshold=0.42, adaptive_enabled=False)
    assert config.neo4j.password is None
    assert config.paths.artifacts_dir == str(tmp_path / "work")
    assert config.auth.threshold == 0.42
    assert config.auth.require_challenge is False
    assert config.auth.adaptive_threshold_enabled is False
    assert base.paths.artifacts_dir != config.paths.artifacts_dir  # caller config untouched
    assert VoiceprintRegistry(tmp_path / "work" / "results.sqlite", config).graph is None


def test_skipped_report_is_explicit_about_missing_numbers():
    report = skipped_report("torch missing")
    assert report["status"] == "skipped"
    assert report["skip_reason"] == "torch missing"
    assert "never substitutes" in report["reliability_note"]
    summary = format_summary(report)
    assert "SKIPPED" in summary and "torch missing" in summary
    assert "FAR" not in summary


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def _write_demo_corpus(tmp_path: Path) -> tuple[Path, Path]:
    rows = []
    counter = 0
    plan = {
        "phone": ("scott", (3, 2, 3), 0.05, 0.04),
        "car-mic": ("scott", (0, 2, 3), 0.30, 0.10),
        "dashcam-2025": ("dashcam_copilot", (0, 2, 3), 0.12, 0.08),
    }
    for device, (speaker, (n_enroll, n_calib, n_eval), penalty, spread) in plan.items():
        for split, count in (("enroll", n_enroll), ("calib", n_calib), ("eval", n_eval)):
            for _ in range(count):
                counter += 1
                rows.append(
                    {
                        "clip_id": f"{device}-{split}-{counter:03d}",
                        "path": f"/nonexistent/{device}/{split}/{counter:03d}.wav",
                        "speaker": speaker,
                        "device_id": device,
                        "split": split,
                        "sha256": f"{counter:064x}",
                    }
                )
    manifest = tmp_path / "manifest.jsonl"
    manifest.write_text("\n".join(json.dumps(row) for row in rows) + "\n")
    cache = synthetic_embedding_cache(
        load_manifest(manifest),
        tmp_path / "embeddings.json",
        dim=32,
        seed=4,
        device_penalties={device: values[2] for device, values in plan.items()},
        device_spreads={device: values[3] for device, values in plan.items()},
        similar_speakers={"dashcam_copilot": ("scott", 0.65)},
    )
    cache.save()
    return manifest, cache.path


def test_cli_writes_summary_and_json(tmp_path: Path):
    manifest, cache_path = _write_demo_corpus(tmp_path)
    out_dir = tmp_path / "out"
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--manifest",
            str(manifest),
            "--out-dir",
            str(out_dir),
            "--embeddings-cache",
            str(cache_path),
            "--base-threshold",
            "0.60",
            "--report-threshold",
            "0.60",
            "--target-speaker",
            "scott",
        ],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads((out_dir / "cross_mic_report.json").read_text())
    summary = (out_dir / "cross_mic_summary.txt").read_text()
    trials = (out_dir / "cross_mic_trials.csv").read_text().splitlines()
    assert report["status"] == "ok"
    assert report["schema"] == "sophia.cross_mic_eval.v1"
    assert report["inputs"]["manifest"] == str(manifest.resolve())
    assert report["config"]["base_threshold"] == 0.60
    assert report["threshold_sweep"]["verdict"] in {"adaptive_better", "global_better", "tie", "indeterminate"}
    assert "CROSS-MIC SPEAKER VERIFICATION REPORT" in summary
    assert "PER DEVICE" in summary
    assert len(trials) == len(report["calibration_trials"]) + len(report["trials"]) + 1
    assert "CROSS-MIC SPEAKER VERIFICATION REPORT" in result.stdout
    assert not (out_dir / ".work").exists()


def test_cli_reports_missing_manifest(tmp_path: Path):
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--manifest", str(tmp_path / "nope.jsonl"), "--out-dir", str(tmp_path / "o")],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 2
    assert "Manifest error" in result.stderr


@pytest.mark.skipif(
    bool(importlib.util.find_spec("torch")) and bool(importlib.util.find_spec("speechbrain")),
    reason="ECAPA-TDNN backend is installed in this environment",
)
def test_cli_skips_without_backend_or_cache(tmp_path: Path):
    manifest, _ = _write_demo_corpus(tmp_path)
    out_dir = tmp_path / "out"
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--manifest", str(manifest), "--out-dir", str(out_dir)],
        capture_output=True,
        text=True,
    )
    assert result.returncode == 3
    report = json.loads((out_dir / "cross_mic_report.json").read_text())
    assert report["status"] == "skipped"
    assert "speechbrain" in report["skip_reason"]
    assert "FAR" not in (out_dir / "cross_mic_summary.txt").read_text()
