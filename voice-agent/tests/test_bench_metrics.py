"""Hermetic tests for the pure benchmark metrics helper.

``compute_metrics`` only combines pure WER/CER/churn helpers; no audio,
network, graph, or model access is involved.
"""

from __future__ import annotations

import pytest

from voice_agent.bench.metrics import compute_metrics


def test_compute_metrics_returns_exact_key_set() -> None:
    result = compute_metrics("ref", "ref", "ref", [])
    assert set(result) == {
        "wer_final",
        "cer_final",
        "wer_refined",
        "cer_refined",
        "partial_churn",
    }


def test_compute_metrics_perfect_transcript_is_all_zero() -> None:
    result = compute_metrics(
        "the cat sat",
        "the cat sat",
        "the cat sat",
        ["the cat sat", "the cat sat", "the cat sat"],
    )
    assert result == {
        "wer_final": 0.0,
        "cer_final": 0.0,
        "wer_refined": 0.0,
        "cer_refined": 0.0,
        "partial_churn": 0.0,
    }


def test_compute_metrics_final_and_refined_errors_are_independent() -> None:
    # Reference has four tokens; final drops one token, refined swaps one.
    result = compute_metrics("a b c d", "a b c", "a b x d", ["abc"])
    assert result["wer_final"] == pytest.approx(1 / 4)
    assert result["cer_final"] == pytest.approx(1 / 4)
    assert result["wer_refined"] == pytest.approx(1 / 4)
    assert result["cer_refined"] == pytest.approx(1 / 4)
    assert result["partial_churn"] == 0.0


def test_compute_metrics_refined_can_recover_reference() -> None:
    # Refined output is perfect even though the final transcript is wrong.
    result = compute_metrics("a b c", "a b", "a b c", [])
    assert result["wer_final"] == pytest.approx(1 / 3)
    assert result["wer_refined"] == 0.0
    assert result["cer_refined"] == 0.0


def test_compute_metrics_none_refined_is_treated_as_empty() -> None:
    from_none = compute_metrics("a b c", "a b c", None, [])
    from_empty = compute_metrics("a b c", "a b c", "", [])
    assert from_none == from_empty
    assert from_none["wer_refined"] == 1.0
    assert from_none["cer_refined"] == 1.0


def test_compute_metrics_partial_churn_is_mean_edit_distance() -> None:
    # Distance("abc", "abd") == 1, distance("abd", "abd") == 0; mean == 0.5.
    result = compute_metrics("abc", "abc", "abc", ["abc", "abd", "abd"])
    assert result["partial_churn"] == pytest.approx(0.5)
    assert compute_metrics("abc", "abc", "abc", [])["partial_churn"] == 0.0


def test_compute_metrics_empty_reference_nonempty_outputs_score_one() -> None:
    result = compute_metrics("", "x", "y", [])
    assert result["wer_final"] == 1.0
    assert result["cer_final"] == 1.0
    assert result["wer_refined"] == 1.0
    assert result["cer_refined"] == 1.0
