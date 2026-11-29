"""Hermetic coverage for the pure template-loader helper.

``voice_agent.server.templates_loader.load_template`` only reads a UTF-8 file
from the package's ``templates`` directory and memoises the result. No server,
network, model, audio, or credentials are involved, so the suite runs with just
pytest installed.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from voice_agent.server import templates_loader
from voice_agent.server.templates_loader import load_template


@pytest.fixture(autouse=True)
def _clear_template_cache() -> Iterator[None]:
    """Keep the module-level lru_cache from leaking state between tests."""
    load_template.cache_clear()
    yield
    load_template.cache_clear()


def test_load_template_reads_package_template() -> None:
    html = load_template("index.html")
    assert isinstance(html, str)
    assert "<!doctype html>" in html.lower()
    assert "<title>Sophia</title>" in html


def test_load_template_matches_direct_file_read() -> None:
    template_path = Path(templates_loader.__file__).parent / "templates" / "index.html"
    assert load_template("index.html") == template_path.read_text(encoding="utf-8")


def test_load_template_is_cached() -> None:
    before = load_template.cache_info()
    first = load_template("index.html")
    after_first = load_template.cache_info()
    second = load_template("index.html")

    assert first is second
    assert after_first.currsize == before.currsize + 1
    assert load_template.cache_info().hits == after_first.hits + 1


def test_load_template_missing_file_raises() -> None:
    with pytest.raises(FileNotFoundError):
        load_template("__sophia_missing_template__.html")
