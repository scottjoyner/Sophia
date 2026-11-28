"""Smoke test for scripts/audit_voiceprint_data.py (read-only voiceprint audit)."""

import json
import subprocess
import sys
from pathlib import Path

import yaml

from voice_agent.auth.registry import VoiceprintRegistry

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "voice-agent" / "scripts" / "audit_voiceprint_data.py"


def _unit(seed: float) -> list[float]:
    """A deterministic 192-dim unit vector near `seed` on the first axis."""
    vector = [0.0] * 192
    vector[0] = seed
    vector[1] = (1.0 - seed) ** 0.5
    return vector


def _run(config_path: Path, *extra: str) -> dict:
    result = subprocess.run(
        [sys.executable, str(SCRIPT), "--config", str(config_path), "--json", *extra],
        cwd=REPO / "voice-agent",
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def test_audit_script_flags_bad_samples_and_reports_totals(tmp_path: Path) -> None:
    artifacts = tmp_path / "runs"
    config_path = tmp_path / "audit.yaml"
    config_path.write_text(
        yaml.safe_dump({"paths": {"artifacts_dir": str(artifacts)}}),
        encoding="utf-8",
    )

    registry = VoiceprintRegistry(artifacts / "results.sqlite")
    registry.save(
        "scott",
        _unit(0.99),
        {
            "samples": [
                {
                    "path": "/captures/dashcam_2025/clip.wav",
                    "sha256": "a" * 64,
                    "source": "dashcam_2025",
                    "duration_seconds": 4.0,
                    "embedding": _unit(0.99),
                },
                {
                    "path": "/captures/mic/clip.wav",
                    "sha256": "b" * 64,
                    "source": "mic",
                    "duration_seconds": 5.0,
                    "embedding": _unit(0.98),
                },
                {
                    "path": "/captures/mic/short.wav",
                    "sha256": "c" * 64,
                    "source": "mic",
                    "duration_seconds": 0.5,
                    "embedding": _unit(0.2),
                },
            ]
        },
        0.75,
    )

    report = _run(config_path, "--bad-source", "dashcam_2025", "--outlier-threshold", "0.9")

    identity = report["users"]["scott"]["identity"]
    assert identity["sample_count"] == 3
    reasons = {row["reason"] for row in identity["flagged"]}
    assert reasons == {"known_bad_source", "too_short"}
    assert report["totals"]["flagged"] == 2
    # The 0.2-axis sample disagrees with the 0.99/0.98-axis majority.
    similarities = [row["similarity"] for row in identity["outliers"]]
    assert similarities == sorted(similarities)
    assert "c" * 16 in {row["sha256"] for row in identity["outliers"]}
    assert report["totals"]["outliers"] == len(similarities)


def test_audit_script_is_read_only(tmp_path: Path) -> None:
    """Running the audit must not change the registry it reads."""
    artifacts = tmp_path / "runs"
    config_path = tmp_path / "audit.yaml"
    config_path.write_text(
        yaml.safe_dump({"paths": {"artifacts_dir": str(artifacts)}}),
        encoding="utf-8",
    )

    registry = VoiceprintRegistry(artifacts / "results.sqlite")
    registry.save("scott", _unit(0.9), {"samples": []}, 0.75)
    db = artifacts / "results.sqlite"
    before = db.read_bytes()

    _run(config_path)

    assert db.read_bytes() == before


def test_inspect_neo4j_voiceprints_script_refuses_without_credentials(tmp_path: Path) -> None:
    """The read-only inspector must fail loudly, not open an unauthenticated driver."""
    config_path = tmp_path / "no-neo4j.yaml"
    config_path.write_text(
        yaml.safe_dump({"paths": {"artifacts_dir": str(tmp_path / "runs")}}),
        encoding="utf-8",
    )

    result = subprocess.run(
        [
            sys.executable,
            str(REPO / "voice-agent" / "scripts" / "inspect_neo4j_voiceprints.py"),
            "--config",
            str(config_path),
        ],
        cwd=REPO / "voice-agent",
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "HOME": str(tmp_path)},
    )

    assert result.returncode != 0
    assert "NEO4J_PASSWORD" in result.stderr
