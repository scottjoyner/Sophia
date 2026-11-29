"""Hermetic coverage for the pure HTTP-status -> LLMProviderError mapping.

These helpers translate upstream response status codes, headers and JSON bodies
into a structured error without performing I/O. Tests use tiny stand-in
response objects, so no inference endpoint or network is involved.
"""

from __future__ import annotations

from typing import Any

import pytest

from voice_agent.llm.openai_compat_provider import (
    LLMProviderError,
    _coerce_retry_after,
    _error_detail,
    _raise_for_http_error,
    _response_headers,
)


class _FakeResponse:
    """Minimal stand-in for the response objects the helper consumes."""

    def __init__(
        self,
        status_code: int = 200,
        payload: Any = None,
        headers: Any = None,
        *,
        json_raises: bool = False,
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self.headers = headers
        self._json_raises = json_raises
        self.raise_for_status_calls = 0

    def raise_for_status(self) -> None:
        self.raise_for_status_calls += 1

    def json(self) -> Any:
        if self._json_raises:
            raise ValueError("not json")
        return self._payload


@pytest.mark.parametrize("status_code", [200, 201, 399])
def test_success_status_delegates_to_raise_for_status(status_code: int) -> None:
    response = _FakeResponse(status_code=status_code)

    _raise_for_http_error(response)

    assert response.raise_for_status_calls == 1


def test_503_reports_strict_offline_capacity_failure() -> None:
    response = _FakeResponse(
        status_code=503,
        payload={"detail": "no admitted worker"},
        headers={"Retry-After": "7"},
    )

    with pytest.raises(LLMProviderError) as exc_info:
        _raise_for_http_error(response)

    error = exc_info.value
    assert "no admitted local capacity" in str(error)
    assert "request was not sent to a hosted provider" in str(error)
    assert "no admitted worker" in str(error)
    assert error.status_code == 503
    assert error.retry_after_seconds == 7
    assert error.metadata == {"retry_after_seconds": 7}
    assert response.raise_for_status_calls == 0


def test_429_reports_admission_saturation_with_retry_after() -> None:
    response = _FakeResponse(
        status_code=429,
        payload={"error": {"message": "too many requests"}},
        headers={"retry-after": "2.9"},
    )

    with pytest.raises(LLMProviderError) as exc_info:
        _raise_for_http_error(response)

    error = exc_info.value
    assert "admission is saturated" in str(error)
    assert "too many requests" in str(error)
    assert error.status_code == 429
    assert error.retry_after_seconds == 2


@pytest.mark.parametrize("status_code", [400, 401, 404, 500, 502])
def test_other_error_statuses_use_generic_message(status_code: int) -> None:
    response = _FakeResponse(status_code=status_code, payload={"detail": "bad input"})

    with pytest.raises(LLMProviderError) as exc_info:
        _raise_for_http_error(response)

    error = exc_info.value
    assert str(error) == f"LLM endpoint returned HTTP {status_code}: bad input"
    assert error.status_code == status_code
    assert error.retry_after_seconds is None
    assert error.metadata == {"retry_after_seconds": None}


def test_unparseable_or_non_mapping_body_uses_default_detail() -> None:
    for response in (
        _FakeResponse(status_code=500, json_raises=True),
        _FakeResponse(status_code=500, payload=["unexpected"]),
        _FakeResponse(status_code=500, payload={}),
    ):
        with pytest.raises(LLMProviderError) as exc_info:
            _raise_for_http_error(response)
        assert str(exc_info.value).endswith("upstream inference request failed")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("12", 12),
        ("2.9", 2),
        ("-3", 0),
        ("0", 0),
        (7, 7),
        ("", None),
        ("soon", None),
        (None, None),
    ],
)
def test_coerce_retry_after(raw: Any, expected: int | None) -> None:
    assert _coerce_retry_after(raw) == expected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"detail": "first", "error": "second"}, "first"),
        ({"error": "only error"}, "only error"),
        ({"error": {"message": "nested message"}}, "nested message"),
        ({"error": {"error": "nested error"}}, "nested error"),
        ({"error": {"detail": "nested detail"}}, "nested detail"),
        ({"detail": {}}, "upstream inference request failed"),
        (None, "upstream inference request failed"),
        ("plain string", "upstream inference request failed"),
    ],
)
def test_error_detail_precedence(payload: Any, expected: str) -> None:
    assert _error_detail(payload) == expected


def test_response_headers_are_normalized_to_lowercase_strings() -> None:
    response = _FakeResponse(headers={"Retry-After": 5, "X-Test": None})

    assert _response_headers(response) == {
        "retry-after": "5",
        "x-test": "None",
    }


@pytest.mark.parametrize("headers", [None, [], 42])
def test_response_headers_tolerates_unusable_header_objects(headers: Any) -> None:
    assert _response_headers(_FakeResponse(headers=headers)) == {}
