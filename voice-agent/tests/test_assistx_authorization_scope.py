"""Hermetic coverage for the pure voice-event authorization-scope helper.

``_authorize_event(event_type, auth_state, auto_dispatch)`` is a pure policy
function: it maps an event type plus an auth state onto a safe event type, a
dispatch flag, and an auditable authorization action. It reads no env vars,
opens no sockets, and touches no credentials. Earlier hermetic-coverage bursts
covered readiness, bench metrics, config env, outbox/replay, diarization,
protocol parsing, auth tokens, templates, relay CLI, heartbeat, HTTP error
mapping, state projection, trusted session keys, identifier quoting, sign
headers, relay rows and session status -- but never this authorization-scope
helper (the end-to-end taxonomy test only observes it indirectly).
"""

from __future__ import annotations

import pytest

from voice_agent.contracts_shim import (
    ADMIN_VOICE_OVERRIDE,
    AUTHENTICATED_SCOTT,
    REGISTERED_USER_UNVERIFIED,
    REJECTED,
    UNKNOWN_SPEAKER,
)
from voice_agent.server.assistx_dispatch import (
    ACTION_EVENT_TYPES,
    TRUSTED_AUTO_DISPATCH_STATES,
    _authorize_event,
)

TRUSTED_STATES = sorted(TRUSTED_AUTO_DISPATCH_STATES)
ACTION_EVENTS = sorted(ACTION_EVENT_TYPES)


@pytest.mark.parametrize("event_type", ["voice_auth", "meeting_started", "ping"])
@pytest.mark.parametrize(
    "auth_state",
    [AUTHENTICATED_SCOTT, UNKNOWN_SPEAKER, REGISTERED_USER_UNVERIFIED, REJECTED],
)
@pytest.mark.parametrize("auto_dispatch", [True, False])
def test_non_action_events_pass_through_unchanged(
    event_type: str, auth_state: str, auto_dispatch: bool
) -> None:
    """Events outside the executable action set are never rewritten."""
    assert _authorize_event(event_type, auth_state, auto_dispatch) == (
        event_type,
        auto_dispatch,
        "not_applicable",
    )


@pytest.mark.parametrize("event_type", ACTION_EVENTS)
@pytest.mark.parametrize("auth_state", TRUSTED_STATES)
def test_trusted_states_keep_event_and_dispatch_flag(event_type: str, auth_state: str) -> None:
    """Trusted states may auto-dispatch; when disabled they are record-only."""
    assert _authorize_event(event_type, auth_state, True) == (
        event_type,
        True,
        "auto_dispatch_allowed",
    )
    assert _authorize_event(event_type, auth_state, False) == (
        event_type,
        False,
        "record_only",
    )


@pytest.mark.parametrize("event_type", ACTION_EVENTS)
@pytest.mark.parametrize("auto_dispatch", [True, False])
def test_rejected_state_rewrites_to_audit_event(event_type: str, auto_dispatch: bool) -> None:
    """Rejected speakers never dispatch, even if the caller asks for it."""
    assert _authorize_event(event_type, REJECTED, auto_dispatch) == (
        "voice_action_rejected",
        False,
        "rejected",
    )


@pytest.mark.parametrize(
    ("event_type", "expected_type"),
    [
        ("task_created", "task_proposed"),
        ("meeting_transcript", "meeting_transcript_review"),
    ],
)
@pytest.mark.parametrize("auth_state", [UNKNOWN_SPEAKER, REGISTERED_USER_UNVERIFIED])
@pytest.mark.parametrize("auto_dispatch", [True, False])
def test_untrusted_states_force_review(
    event_type: str, expected_type: str, auth_state: str, auto_dispatch: bool
) -> None:
    """Untrusted states are downgraded to review events and never dispatched."""
    assert _authorize_event(event_type, auth_state, auto_dispatch) == (
        expected_type,
        False,
        "review_required",
    )


def test_authorization_scope_is_deterministic() -> None:
    """Pure function: repeated calls with identical inputs yield identical output."""
    args = ("task_created", UNKNOWN_SPEAKER, True)
    first = _authorize_event(*args)
    assert _authorize_event(*args) == first
    assert isinstance(first, tuple) and len(first) == 3
