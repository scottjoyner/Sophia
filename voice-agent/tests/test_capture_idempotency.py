from voice_agent.server.capture_idempotency import CaptureIdempotencyStore


def test_capture_idempotency_store_replays_response(tmp_path):
    store = CaptureIdempotencyStore(tmp_path / "idempotency.sqlite")
    response = {"ok": True, "capture_id": "server-1", "graph_saved": True}

    store.put("client-1", "server-1", response)
    replay = store.get("client-1")

    assert replay is not None
    assert replay["ok"] is True
    assert replay["capture_id"] == "server-1"
    assert replay["client_capture_id"] == "client-1"
    assert replay["idempotent_replay"] is True


def test_capture_idempotency_ignores_empty_key(tmp_path):
    store = CaptureIdempotencyStore(tmp_path / "idempotency.sqlite")
    store.put("", "server-1", {"ok": True})
    assert store.get("") is None


def test_capture_idempotency_summary_counts_active_and_expired(tmp_path):
    active = CaptureIdempotencyStore(tmp_path / "active.sqlite")
    active.put("client-1", "server-1", {"ok": True, "capture_id": "server-1"})
    summary = active.summary()
    assert summary["counts"]["total"] == 1
    assert summary["counts"]["active"] == 1
    assert summary["counts"]["expired"] == 0
    assert summary["healthy"] is True

    expired = CaptureIdempotencyStore(tmp_path / "expired.sqlite", ttl_ms=-1)
    expired.put("client-2", "server-2", {"ok": True, "capture_id": "server-2"})
    expired_summary = expired.summary()
    assert expired_summary["counts"]["total"] == 1
    assert expired_summary["counts"]["expired"] == 1
    assert expired_summary["healthy"] is False


def test_capture_idempotency_expired_entry_is_removed(tmp_path):
    store = CaptureIdempotencyStore(tmp_path / "idempotency.sqlite", ttl_ms=-1)
    store.put("client-1", "server-1", {"ok": True, "capture_id": "server-1"})

    assert store.get("client-1") is None
    assert store.prune_expired() >= 0


def test_normalize_key_strips_and_truncates() -> None:
    assert CaptureIdempotencyStore.normalize_key("  client-1  ") == "client-1"
    assert CaptureIdempotencyStore.normalize_key("x" * 200) == "x" * 128
    assert len(CaptureIdempotencyStore.normalize_key("y" * 500)) == 128


def test_normalize_key_whitespace_only_is_empty() -> None:
    assert CaptureIdempotencyStore.normalize_key(None) == ""
    assert CaptureIdempotencyStore.normalize_key("   ") == ""


def test_capture_idempotency_long_key_is_truncated_consistently(tmp_path):
    store = CaptureIdempotencyStore(tmp_path / "idempotency.sqlite")
    long_key = "k" * 200
    store.put(long_key, "server-1", {"ok": True})

    replay = store.get(long_key)

    assert replay is not None
    assert replay["client_capture_id"] == "k" * 128


def test_normalize_key_unicode_whitespace_collision_is_fail_closed(tmp_path):
    # Injected Unicode whitespace around the same logical id must normalize to
    # one canonical key, so distinct raw inputs deliberately collide on replay.
    base = "client-9"
    variants = (
        "\u00a0" + base + "\u00a0",  # no-break space
        "\u2003" + base + "\u2003",  # em space
        "\u3000" + base + "\u3000",  # ideographic space
    )
    assert {CaptureIdempotencyStore.normalize_key(v) for v in variants} == {base}

    store = CaptureIdempotencyStore(tmp_path / "idempotency.sqlite")
    store.put(variants[0], "server-9", {"ok": True, "capture_id": "server-9"})
    replay = store.get(variants[2])
    assert replay is not None
    assert replay["client_capture_id"] == base
    assert replay["capture_id"] == "server-9"
    assert replay["idempotent_replay"] is True

    # Fail-closed: a key made only of Unicode whitespace normalizes to empty
    # and is never stored or replayed.
    whitespace_only = "\u00a0\u2003\u3000"
    assert CaptureIdempotencyStore.normalize_key(whitespace_only) == ""
    store.put(whitespace_only, "server-x", {"ok": True})
    assert store.get(whitespace_only) is None
    assert store.counts()["total"] == 1
