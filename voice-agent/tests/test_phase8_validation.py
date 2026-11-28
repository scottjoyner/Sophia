"""Tests for the Phase 8 real-world validation harnesses.

These cover the *skip-guard semantics* and the data-integrity guards, not the
real-world results: nobody can prove "real voice -> authenticated" without real
voice, real models and real credentials. What must never regress is that the
harnesses refuse to fabricate one:

* the dashcam corpus (a known DIFFERENT speaker) is rejected as target-speaker data,
* a missing prerequisite produces ``skipped`` + exit 3 and never a number,
* a synthetic/stub run is flagged ``phase8_evidence: false``,
* the WER really is a Levenshtein word error rate.

Scratch files are created under ``$SOPHIA_SCRATCH_DIR`` (or
``/media/scott/data/tmp-sophia`` when it exists) instead of ``tmp_path`` so the
tests never write to ``/tmp``.
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
PKG = REPO / "voice-agent"
SCRIPTS = PKG / "scripts"
FALLBACK_SCRIPT = SCRIPTS / "eval_fallback_candidate_search.py"
TTS_SCRIPT = SCRIPTS / "tts_quality_eval.py"
DISPATCH_SCRIPT = SCRIPTS / "dispatch_live_probe.py"
PHASE8_SCRIPT = SCRIPTS / "phase8_validation.py"

_SCRATCH_ROOT = Path(
    os.environ.get("SOPHIA_SCRATCH_DIR") or "/media/scott/data/tmp-sophia"
)
if not _SCRATCH_ROOT.is_dir():  # pragma: no cover - portability outside Scott's box
    _SCRATCH_ROOT = Path(tempfile.gettempdir())


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def work_dir():
    directory = Path(tempfile.mkdtemp(prefix="phase8-tests-", dir=_SCRATCH_ROOT))
    try:
        yield directory
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def _run(script: Path, args: list[str], env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    environment = os.environ.copy()
    environment.pop("NEO4J_PASSWORD", None)
    environment.pop("ASSISTX_VOICE_WEBHOOK_BASE_URL", None)
    environment.pop("ASSISTX_VOICE_WEBHOOK_SECRET", None)
    environment.pop("VOICE_WEBHOOK_SECRET", None)
    environment.update(env or {})
    return subprocess.run(  # noqa: S603
        [sys.executable, str(script), *args],
        cwd=PKG,
        capture_output=True,
        text=True,
        timeout=900,
        env=environment,
    )


def _manifest(path: Path, rows: list[dict[str, str]]) -> Path:
    path.write_text("\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# fallback candidate search
# --------------------------------------------------------------------------- #
def test_dashcam_guard_rejects_dashcam_labelled_as_the_target_speaker():
    module = _load("phase8_fallback_eval", FALLBACK_SCRIPT)
    from voice_agent.auth.verification_eval import ClipRecord

    records = [
        ClipRecord(
            clip_id="dashcam-2025-scott-001",
            path="/data/dashcam_2025/scott/live/001.wav",
            speaker="scott",
            device_id="dashcam-2025",
            split="enroll",
            digest="a" * 64,
        )
    ]
    with pytest.raises(Exception, match="KNOWN DIFFERENT SPEAKER"):
        module.assert_dashcam_not_target(records, "scott")


def test_dashcam_guard_allows_dashcam_as_an_impostor():
    module = _load("phase8_fallback_eval", FALLBACK_SCRIPT)
    from voice_agent.auth.verification_eval import ClipRecord

    records = [
        ClipRecord(
            clip_id="dashcam-2025-copilot-001",
            path="/data/dashcam_2025/copilot/live/001.wav",
            speaker="dashcam_copilot",
            device_id="dashcam-2025",
            split="eval",
            digest="b" * 64,
        )
    ]
    module.assert_dashcam_not_target(records, "scott")


def test_fallback_eval_exits_2_on_a_dashcam_mislabelled_manifest(work_dir):
    manifest = _manifest(
        work_dir / "manifest.jsonl",
        [
            {
                "clip_id": "dashcam-2025-scott-001",
                "path": "/data/dashcam_2025/scott/live/001.wav",
                "speaker": "scott",
                "device_id": "dashcam-2025",
                "split": "enroll",
                "sha256": "c" * 64,
            },
            {
                "clip_id": "live-scott-eval-001",
                "path": "/data/live/scott/eval/001.wav",
                "speaker": "scott",
                "device_id": "phone",
                "split": "eval",
                "sha256": "d" * 64,
            },
        ],
    )
    result = _run(
        FALLBACK_SCRIPT, ["--manifest", str(manifest), "--out-dir", str(work_dir / "out")]
    )
    assert result.returncode == 2, result.stdout + result.stderr
    assert "KNOWN DIFFERENT SPEAKER" in result.stderr


def test_fallback_eval_skips_without_a_neo4j_password(work_dir):
    manifest = _manifest(
        work_dir / "manifest.jsonl",
        [
            {
                "clip_id": "live-scott-enroll-001",
                "path": "/data/live/scott/live/001.wav",
                "speaker": "scott",
                "device_id": "phone",
                "split": "enroll",
                "sha256": "e" * 64,
            },
            {
                "clip_id": "live-scott-eval-001",
                "path": "/data/live/scott/eval/001.wav",
                "speaker": "scott",
                "device_id": "phone",
                "split": "eval",
                "sha256": "f" * 64,
            },
        ],
    )
    result = _run(
        FALLBACK_SCRIPT, ["--manifest", str(manifest), "--out-dir", str(work_dir / "out")]
    )
    assert result.returncode == 3, result.stdout + result.stderr
    report = json.loads((work_dir / "out" / "fallback_candidate_report.json").read_text())
    assert report["status"] == "skipped"
    assert report["phase8_evidence"] is False
    assert report["metrics"] == {}
    assert "NEO4J_PASSWORD" in "\n".join(report["fix"])


def test_fallback_eval_skips_without_embeddings_or_ecapa(work_dir):
    manifest = _manifest(
        work_dir / "manifest.jsonl",
        [
            {
                "clip_id": "live-scott-enroll-001",
                "path": "/data/live/scott/live/001.wav",
                "speaker": "scott",
                "device_id": "phone",
                "split": "enroll",
                "sha256": "1" * 64,
            },
            {
                "clip_id": "live-scott-eval-001",
                "path": "/data/live/scott/eval/001.wav",
                "speaker": "scott",
                "device_id": "phone",
                "split": "eval",
                "sha256": "2" * 64,
            },
        ],
    )
    # A password is set so the Neo4j guard passes; the graph itself is unreachable
    # from the test sandbox, which must also skip rather than invent numbers.
    result = _run(
        FALLBACK_SCRIPT,
        ["--manifest", str(manifest), "--out-dir", str(work_dir / "out")],
        env={"NEO4J_PASSWORD": "unit-test-not-a-real-password", "NEO4J_URI": "bolt://127.0.0.1:1"},
    )
    assert result.returncode == 3, result.stdout + result.stderr
    report = json.loads((work_dir / "out" / "fallback_candidate_report.json").read_text())
    assert report["status"] == "skipped"
    assert report["phase8_evidence"] is False


# --------------------------------------------------------------------------- #
# tts quality
# --------------------------------------------------------------------------- #
def test_tts_quality_eval_skips_on_the_placeholder_backend(work_dir):
    result = _run(TTS_SCRIPT, ["--out-dir", str(work_dir / "tts")])
    if result.returncode not in (0, 3):  # pragma: no cover - defensive
        raise AssertionError(result.stdout + result.stderr)
    report = json.loads((work_dir / "tts" / "tts_quality_report.json").read_text())
    if report["status"] == "skipped":
        assert result.returncode == 3
        assert report["phase8_evidence"] is False
        assert report["metrics"] == {}
        assert report["detail"]["real_backend"] is False
    else:  # a real backend is installed in this environment
        assert report["detail"]["real_backend"] is True


def test_tts_placeholder_run_reports_no_quality_metrics(work_dir):
    result = _run(
        TTS_SCRIPT,
        ["--out-dir", str(work_dir / "tts"), "--allow-placeholder-backend", "--max-phrases", "1"],
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads((work_dir / "tts" / "tts_quality_report.json").read_text())
    if report["detail"]["backend"]["loaded_class"] != "FallbackTTS":
        pytest.skip("a real TTS backend is installed; the placeholder path is not exercised")
    assert report["status"] == "degraded"
    assert report["phase8_evidence"] is False
    assert str(report["metrics"]["wer_mean"]).startswith("SKIPPED")
    assert str(report["metrics"]["mos"]).startswith("PLACEHOLDER")


def test_wer_is_a_real_levenshtein_word_error_rate():
    module = _load("phase8_tts_eval", TTS_SCRIPT)
    assert module._wer("the quick brown fox", "the quick brown fox") == 0.0
    assert module._wer("the quick brown fox", "the quick brown") == 0.25
    assert module._wer("the quick brown fox", "the quick red fox") == 0.25
    assert module._wer("the quick brown fox", "the brown quick fox") == 0.5
    assert module._wer("hello world", "") == 1.0
    assert module._wer("", "anything") is None


def test_spectral_distance_is_zero_for_identical_audio():
    module = _load("phase8_tts_eval", TTS_SCRIPT)
    import numpy as np

    tone = np.sin(2 * np.pi * 220 * np.arange(16000) / 16000).astype(np.float32)
    first = module._log_spectrum(tone, 16000)
    second = module._log_spectrum(tone, 16000)
    assert module._spectral_distance_db(first, second) == pytest.approx(0.0, abs=1e-6)


# --------------------------------------------------------------------------- #
# dispatch probe
# --------------------------------------------------------------------------- #
def test_dispatch_probe_skips_when_assistx_is_unconfigured(work_dir):
    result = _run(DISPATCH_SCRIPT, ["--out-dir", str(work_dir / "dispatch"), "--skip-server-check"])
    assert result.returncode == 3, result.stdout + result.stderr
    report = json.loads((work_dir / "dispatch" / "dispatch_live_probe.json").read_text())
    assert report["status"] == "skipped"
    assert report["phase8_evidence"] is False
    assert report["detail"] == {}  # no request was attempted


def test_dispatch_probe_fails_when_assistx_is_unreachable(work_dir):
    result = _run(
        DISPATCH_SCRIPT,
        [
            "--base-url",
            "http://127.0.0.1:1",
            "--secret",
            "unit-test-secret",
            "--out-dir",
            str(work_dir / "dispatch"),
            "--skip-server-check",
        ],
    )
    assert result.returncode == 1, result.stdout + result.stderr
    report = json.loads((work_dir / "dispatch" / "dispatch_live_probe.json").read_text())
    assert report["status"] == "failed"
    assert report["phase8_evidence"] is False


# --------------------------------------------------------------------------- #
# orchestrator
# --------------------------------------------------------------------------- #
def test_phase8_validation_reports_all_five_items_as_skipped(work_dir):
    result = _run(
        PHASE8_SCRIPT,
        ["--out-dir", str(work_dir / "phase8"), "--base-url", "http://127.0.0.1:1"],
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads((work_dir / "phase8" / "phase8_report.json").read_text())
    assert [item["item"] for item in report["items"]] == [
        "ws-auth",
        "meeting",
        "tts",
        "dispatch",
        "fallback",
    ]
    assert all(item["status"] == "skipped" for item in report["items"])
    assert report["summary"]["phase8_evidence_items"] == []
    assert report["conclusion"].startswith("NOT complete")
    for item in report["items"]:
        assert item["observed"], item["item"]
        assert item["phase8_evidence"] is False


def test_phase8_validation_strict_fails_on_skips(work_dir):
    result = _run(
        PHASE8_SCRIPT,
        [
            "--out-dir",
            str(work_dir / "phase8"),
            "--base-url",
            "http://127.0.0.1:1",
            "--item",
            "dispatch",
            "--strict",
        ],
    )
    assert result.returncode == 1, result.stdout + result.stderr


def test_phase8_validation_isolates_one_item(work_dir):
    result = _run(
        PHASE8_SCRIPT,
        ["--out-dir", str(work_dir / "phase8"), "--item", "fallback", "--base-url", "http://127.0.0.1:1"],
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads((work_dir / "phase8" / "phase8_report.json").read_text())
    assert [item["item"] for item in report["items"]] == ["fallback"]


def test_phase8_ws_auth_requires_a_passphrase_before_touching_the_server(work_dir):
    result = _run(
        PHASE8_SCRIPT,
        [
            "--out-dir",
            str(work_dir / "phase8"),
            "--item",
            "ws-auth",
            "--base-url",
            "http://127.0.0.1:1",
            "--enroll-wav",
            str(work_dir / "missing.wav"),
            "--verify-wav",
            str(work_dir / "missing.wav"),
            "--allow-enroll-side-effects",
        ],
        env={"SOPHIA_PASSPHRASE": ""},
    )
    assert result.returncode == 0, result.stdout + result.stderr
    report = json.loads((work_dir / "phase8" / "phase8_report.json").read_text())
    item = report["items"][0]
    assert item["status"] == "skipped"
    assert "no server answered" in item["observed"]


def _tiny_wav(path: Path) -> Path:
    import numpy as np

    from voice_agent.util.audio import write_wav

    samples = (0.05 * np.sin(2 * np.pi * 180 * np.arange(16000 * 3) / 16000)).astype("float32")
    write_wav(path, samples, 16000)
    return path


def test_phase8_ws_auth_refuses_to_enroll_without_the_side_effect_flag(work_dir):
    wav = _tiny_wav(work_dir / "a.wav")
    result = _run(
        PHASE8_SCRIPT,
        [
            "--out-dir",
            str(work_dir / "phase8"),
            "--item",
            "ws-auth",
            "--base-url",
            "http://127.0.0.1:8765",
            "--passphrase",
            "unit-test",
            "--enroll-wav",
            str(wav),
            "--verify-wav",
            str(wav),
        ],
    )
    assert result.returncode == 0, result.stdout + result.stderr
    item = json.loads((work_dir / "phase8" / "phase8_report.json").read_text())["items"][0]
    if item["observed"].startswith("no server answered"):
        pytest.skip("no Sophia server on :8765 in this environment")
    assert item["status"] == "skipped"
    assert "side effects were not confirmed" in item["observed"]


def test_phase8_collect_unwraps_event_envelopes():
    module = _load("phase8_validation", PHASE8_SCRIPT)
    collected: dict = {"auth_decisions": [], "transcripts": [], "tts": [], "events": []}
    module._collect(
        json.dumps(
            {
                "frame": {
                    "type": "event",
                    "payload": {
                        "type": "event",
                        "payload": {
                            "type": "auth_decision",
                            "payload": {"accepted": True, "score": 0.87},
                        },
                    },
                }
            }
        ),
        collected,
    )
    assert collected["auth_decisions"] == [{"accepted": True, "score": 0.87, "auth_state": None, "match_source": None, "fallback_used": None, "reason": None}]


def test_phase8_table_lists_every_item():
    module = _load("phase8_validation", PHASE8_SCRIPT)
    results = [
        module.ItemResult(item="ws-auth", title="t", status="ok", requirement="r", observed="fine", evidence=True),
        module.ItemResult(item="meeting", title="t", status="skipped", requirement="r", observed="no audio"),
    ]
    table = module._table(results)
    assert "ws-auth" in table and "meeting" in table
    assert "True" in table and "skipped" in table
