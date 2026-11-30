"""Hermetic contract tests for ``voice_agent.llm.model_discovery._params_of``.

R63: pure regex parsing only -- no model load, no network probe, no enrollment.
Pin both the size-parsing rules and the fail-closed default.
"""

from __future__ import annotations

import pytest

from voice_agent.llm.model_discovery import _params_of


@pytest.mark.parametrize(
    ("model_id", "expected"),
    [
        # "b" means billions; case-insensitive; decimals preserved.
        ("llama-3-8b", 8.0),
        ("mistral-7B-Instruct", 7.0),
        ("gemma-2-27b-it", 27.0),
        ("Qwen2.5-0.5B", 0.5),
        # "m" means millions; scaled to billions (x0.001).
        ("foo-500m", 0.5),
        ("tiny-100M", 0.1),
        # Whitespace between the number and the unit is tolerated.
        ("7 b", 7.0),
        # When several sizes appear, the largest one wins.
        ("model-3b-500m", 3.0),
        ("1.5b-2b", 2.0),
    ],
)
def test_params_of_parses_size_suffixes(model_id: str, expected: float) -> None:
    assert _params_of(model_id) == expected


@pytest.mark.parametrize(
    "model_id",
    [
        "no-size",  # nothing parseable
        "phi-3-mini-4k",  # "k" is not a b/m suffix
        "0b",  # parsed but zero -> falls through to the default
        "",  # empty id
    ],
)
def test_params_of_fails_closed_to_default(model_id: str) -> None:
    assert _params_of(model_id) == 3.0
