"""Shared pytest configuration for the voice-agent suite."""

from __future__ import annotations

import pytest


@pytest.fixture
def anyio_backend() -> str:
    """Run async tests on the stdlib event loop; no pytest-asyncio required."""
    return "asyncio"
