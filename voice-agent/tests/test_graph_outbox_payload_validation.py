"""Hermetic coverage for the pure graph outbox payload validator."""

from __future__ import annotations

import pytest

from voice_agent.auth import neo4j_ingest
from voice_agent.server.graph_outbox import (
    GraphOutbox,
    replay_graph_outbox_items,
    validate_outbox_payload,
)

VALID_CAPTURE = {
    "user_id": "scott",
    "capture_id": "cap-1",
    "transcript": "hello",
    "audio_path": "/tmp/cap-1.webm",
    "content_type": "audio/webm",
    "duration_ms": 1200,
    "metadata": {"source": "test"},
    "context": {},
}
VALID_MEETING = {
    "meeting_id": "mtg-1",
    "transcript": "hello world",
    "segments": [{"speaker": "scott", "text": "hello world"}],
    "duration_s": 3.5,
    "num_speakers": 1,
    "summary": "greeting",
}


@pytest.mark.parametrize(
    ("kind", "payload"),
    [
        ("capture", VALID_CAPTURE),
        ("capture", {"user_id": "u", "capture_id": "c"}),
        ("meeting", VALID_MEETING),
        ("meeting", {"meeting_id": "m"}),
    ],
)
def test_valid_payloads_have_no_errors(kind, payload) -> None:
    assert validate_outbox_payload(kind, payload) == []


def test_validation_does_not_mutate_payload() -> None:
    payload = dict(VALID_CAPTURE)

    assert validate_outbox_payload("capture", payload) == []
    assert payload == VALID_CAPTURE


@pytest.mark.parametrize(
    ("kind", "payload", "expected"),
    [
        ("unknown", VALID_CAPTURE, "Unsupported graph outbox kind"),
        ("capture", ["not", "a", "dict"], "mapping"),
        ("capture", {}, "'user_id'"),
        ("capture", {"user_id": "u"}, "'capture_id'"),
        ("capture", {"user_id": "  ", "capture_id": "c"}, "'user_id'"),
        ("capture", {"user_id": 7, "capture_id": "c"}, "'user_id'"),
        ("meeting", {"meeting_id": ""}, "'meeting_id'"),
        ("capture", dict(VALID_CAPTURE, transcript=42), "'transcript'"),
        ("capture", dict(VALID_CAPTURE, metadata=[]), "'metadata'"),
        ("capture", dict(VALID_CAPTURE, context="oops"), "'context'"),
        ("capture", dict(VALID_CAPTURE, duration_ms="1200"), "'duration_ms'"),
        ("capture", dict(VALID_CAPTURE, duration_ms=True), "'duration_ms'"),
        ("meeting", dict(VALID_MEETING, segments={}), "'segments'"),
        ("meeting", dict(VALID_MEETING, summary=123), "'summary'"),
        ("meeting", dict(VALID_MEETING, num_speakers=1.5), "'num_speakers'"),
    ],
)
def test_invalid_payloads_report_expected_error(kind, payload, expected) -> None:
    errors = validate_outbox_payload(kind, payload)

    assert errors
    assert any(expected in error for error in errors)


def test_explicit_none_optional_fields_are_accepted() -> None:
    assert validate_outbox_payload("capture", dict(VALID_CAPTURE, duration_ms=None, context=None)) == []
    assert validate_outbox_payload("meeting", dict(VALID_MEETING, summary=None, segments=None)) == []


def test_replay_marks_invalid_payload_failed_without_calling_neo4j(tmp_path, monkeypatch) -> None:
    def forbidden_write(*args, **kwargs):
        raise AssertionError("Neo4j writer must not be called for an invalid payload")

    monkeypatch.setattr(neo4j_ingest, "save_capture_to_neo4j", forbidden_write)
    monkeypatch.setattr(neo4j_ingest, "save_meeting_to_neo4j", forbidden_write)
    outbox = GraphOutbox(tmp_path / "graph_outbox.sqlite")
    outbox.enqueue(kind="capture", idempotency_key="capture:bad", payload={"user_id": "scott"})

    result = replay_graph_outbox_items(
        outbox,
        neo4j_uri="bolt://example:7687",
        neo4j_user="neo4j",
        neo4j_password="pw",
    )

    assert result["ok"] is False
    assert result["processed"] == 1
    assert result["succeeded"] == 0
    assert result["failed"] == 1
    assert "capture_id" in result["errors"][0]["error"]
    stored = outbox.get_by_key("capture:bad")
    assert stored is not None
    assert stored.status == "retry"
    assert "capture_id" in stored.last_error


def test_replay_still_succeeds_for_valid_payload(tmp_path, monkeypatch) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(neo4j_ingest, "save_capture_to_neo4j", lambda *a, **kw: calls.append(kw))
    outbox = GraphOutbox(tmp_path / "graph_outbox.sqlite")
    outbox.enqueue(kind="capture", idempotency_key="capture:ok", payload=VALID_CAPTURE)

    result = replay_graph_outbox_items(
        outbox,
        neo4j_uri="bolt://example:7687",
        neo4j_user="neo4j",
        neo4j_password="pw",
    )

    assert result["ok"] is True
    assert result["succeeded"] == 1
    assert result["failed"] == 0
    assert calls[0]["capture_id"] == "cap-1"
    stored = outbox.get_by_key("capture:ok")
    assert stored is not None
    assert stored.status == "succeeded"
