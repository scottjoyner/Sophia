"""Hermetic coverage for the graph/Neo4j outbox replay CLI helpers.

The helpers here are the argument parsers and replay wrappers of the two replay
scripts. Nothing in this module touches the network, a model, or audio: config
loading, the replay call, and the outbox database are all isolated with
``monkeypatch`` / ``tmp_path``.

Earlier coverage is limited to the payload validator and a subprocess check for
a missing Neo4j password; the CLI parsing and wiring contracts below were not
covered.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from voice_agent.server.graph_outbox import GraphOutbox

_SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def _load_script(name: str):
    """Load a standalone script module without installing the package."""
    spec = importlib.util.spec_from_file_location(name, _SCRIPTS / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def replay():
    return _load_script("replay_graph_outbox")


@pytest.fixture(scope="module")
def worker():
    return _load_script("run_graph_outbox_worker")


def _fake_config(*, password: str = "pw", artifacts_dir: str = "/unused") -> SimpleNamespace:
    return SimpleNamespace(
        paths=SimpleNamespace(artifacts_dir=artifacts_dir),
        neo4j=SimpleNamespace(
            uri="bolt://example:7687",
            user="neo4j",
            password=password,
            database="neo4j",
        ),
    )


# --- replay_graph_outbox argument parsing ---------------------------------


def test_replay_parser_defaults(replay) -> None:
    args = replay.build_parser().parse_args([])

    assert args.config is None
    assert args.artifacts_dir is None
    assert args.limit == 25
    assert args.json is False


def test_replay_parser_accepts_all_overrides(replay) -> None:
    args = replay.build_parser().parse_args(
        ["--config", "configs/dev.yaml", "--artifacts-dir", "/data", "--limit", "7", "--json"]
    )

    assert args.config == "configs/dev.yaml"
    assert args.artifacts_dir == "/data"
    assert args.limit == 7
    assert isinstance(args.limit, int)
    assert args.json is True


def test_replay_parser_rejects_non_integer_limit(replay) -> None:
    with pytest.raises(SystemExit):
        replay.build_parser().parse_args(["--limit", "many"])


def test_replay_parser_help_states_outbox_contract(replay) -> None:
    help_text = replay.build_parser().format_help()

    assert "--artifacts-dir" in help_text
    assert "results.sqlite" in help_text
    assert "graph_outbox.sqlite" in help_text
    assert "Default: 25" in help_text


def test_replay_db_name_constants_contract(replay) -> None:
    assert replay.OUTBOX_DB_NAME == "results.sqlite"
    assert replay.LEGACY_OUTBOX_DB_NAME == "graph_outbox.sqlite"


# --- replay_graph_outbox.main wiring contract -----------------------------


def _stub_replay_main(replay, monkeypatch, tmp_path, *, db_names=("results.sqlite",)):
    """Patch out config/DB/replay and return capture dicts plus the real main."""
    for name in db_names:
        (tmp_path / name).write_text("stub")

    opened: list[Path] = []
    calls: list[dict] = []

    class StubOutbox:
        def __init__(self, db_path: Path) -> None:
            opened.append(Path(db_path))

        def counts(self) -> dict[str, int]:
            return {"pending": 1}

    def fake_replay(outbox, **kwargs):
        calls.append(kwargs)
        return {"ok": True, "reason": "stub", "processed": 1, "succeeded": 1, "failed": 0, "errors": []}

    monkeypatch.setattr(replay, "load_config", lambda _path: _fake_config(artifacts_dir=str(tmp_path)))
    monkeypatch.setattr(replay, "GraphOutbox", StubOutbox)
    monkeypatch.setattr(replay, "replay_graph_outbox_items", fake_replay)
    return opened, calls


def test_replay_main_uses_shared_artifacts_db(replay, monkeypatch, tmp_path, capsys) -> None:
    opened, calls = _stub_replay_main(replay, monkeypatch, tmp_path)
    cfg = _fake_config()

    code = replay.main(["--artifacts-dir", str(tmp_path), "--json"])

    assert code == 0
    assert opened == [tmp_path / "results.sqlite"]
    assert calls[0]["neo4j_uri"] == cfg.neo4j.uri
    assert calls[0]["neo4j_user"] == cfg.neo4j.user
    assert calls[0]["neo4j_password"] == cfg.neo4j.password
    assert calls[0]["neo4j_database"] == cfg.neo4j.database
    payload = json.loads(capsys.readouterr().out)
    assert payload["ok"] is True
    assert payload["before"] == {"pending": 1}
    assert payload["after"] == {"pending": 1}


def test_replay_main_falls_back_to_legacy_db(replay, monkeypatch, tmp_path) -> None:
    opened, _calls = _stub_replay_main(
        replay, monkeypatch, tmp_path, db_names=("graph_outbox.sqlite",)
    )

    assert replay.main(["--artifacts-dir", str(tmp_path), "--json"]) == 0
    assert opened == [tmp_path / "graph_outbox.sqlite"]


def test_replay_main_prefers_shared_db_over_legacy(replay, monkeypatch, tmp_path) -> None:
    opened, _calls = _stub_replay_main(
        replay, monkeypatch, tmp_path, db_names=("results.sqlite", "graph_outbox.sqlite")
    )

    assert replay.main(["--artifacts-dir", str(tmp_path), "--json"]) == 0
    assert opened == [tmp_path / "results.sqlite"]


def test_replay_main_missing_db_explains_artifacts_contract(
    replay, monkeypatch, tmp_path, capsys
) -> None:
    called: list = []
    monkeypatch.setattr(replay, "load_config", lambda _path: _fake_config())
    monkeypatch.setattr(replay, "replay_graph_outbox_items", lambda *a, **k: called.append(k))

    code = replay.main(["--artifacts-dir", str(tmp_path), "--json"])

    assert code == 1
    assert called == []
    assert "graph outbox not found" in capsys.readouterr().err


@pytest.mark.parametrize(("raw", "expected"), [("0", 1), ("-3", 1), ("7", 7), ("9999", 500)])
def test_replay_main_clamps_limit(replay, monkeypatch, tmp_path, raw, expected) -> None:
    _opened, calls = _stub_replay_main(replay, monkeypatch, tmp_path)

    assert replay.main(["--artifacts-dir", str(tmp_path), "--limit", raw, "--json"]) == 0
    assert calls[0]["limit"] == expected


def test_replay_main_exit_code_follows_replay_result(replay, monkeypatch, tmp_path, capsys) -> None:
    _stub_replay_main(replay, monkeypatch, tmp_path)
    monkeypatch.setattr(
        replay,
        "replay_graph_outbox_items",
        lambda *_a, **_k: {"ok": False, "reason": "Neo4j password not configured"},
    )

    assert replay.main(["--artifacts-dir", str(tmp_path), "--json"]) == 2
    assert json.loads(capsys.readouterr().out)["ok"] is False


# --- run_graph_outbox_worker argument parsing -----------------------------


def test_worker_parser_defaults(worker) -> None:
    args = worker.build_parser().parse_args([])

    assert args.config is None
    assert args.artifacts_dir is None
    assert args.limit == 25
    assert args.interval_seconds == 30.0
    assert args.once is False
    assert args.json is False
    assert args.prune_succeeded_days == 7.0


def test_worker_parser_accepts_all_overrides(worker) -> None:
    args = worker.build_parser().parse_args(
        [
            "--config",
            "configs/prod.yaml",
            "--artifacts-dir",
            "/data",
            "--limit",
            "3",
            "--interval-seconds",
            "1.5",
            "--once",
            "--json",
            "--prune-succeeded-days",
            "0",
        ]
    )

    assert args.config == "configs/prod.yaml"
    assert args.artifacts_dir == "/data"
    assert args.limit == 3
    assert args.interval_seconds == 1.5
    assert args.once is True
    assert args.json is True
    assert args.prune_succeeded_days == 0.0


@pytest.mark.parametrize(
    "argv",
    [["--interval-seconds", "soon"], ["--prune-succeeded-days", "never"]],
)
def test_worker_parser_rejects_non_numeric_values(worker, argv) -> None:
    with pytest.raises(SystemExit):
        worker.build_parser().parse_args(argv)


# --- run_graph_outbox_worker.replay_once contract -------------------------


def _enqueue_capture(outbox: GraphOutbox, key: str = "capture:cli") -> None:
    outbox.enqueue(
        kind="capture",
        idempotency_key=key,
        payload={"user_id": "scott", "capture_id": "cap-cli", "transcript": "hello"},
    )


def test_worker_replay_once_reports_envelope_without_neo4j(worker, tmp_path) -> None:
    outbox = GraphOutbox(tmp_path / "results.sqlite")
    _enqueue_capture(outbox)
    config = _fake_config(password="")

    result = worker.replay_once(config, outbox, limit=10)

    assert result["ok"] is False
    assert result["result"]["reason"] == "Neo4j password not configured"
    assert result["pruned_succeeded"] == 0
    assert isinstance(result["ts_ms"], int)
    for key in ("before", "after"):
        assert set(result[key]) == {"counts", "due", "pending_total", "healthy"}
    assert result["after"]["pending_total"] == 1
    assert outbox.summary()["healthy"] is False


@pytest.mark.parametrize(("raw", "expected"), [("0", 1), ("9999", 500), ("11", 11)])
def test_worker_replay_once_clamps_limit_contract(worker, monkeypatch, tmp_path, raw, expected) -> None:
    recorded: list[dict] = []
    monkeypatch.setattr(
        worker,
        "replay_graph_outbox_items",
        lambda _outbox, **kwargs: recorded.append(kwargs) or {"ok": True},
    )
    outbox = GraphOutbox(tmp_path / "results.sqlite")

    worker.replay_once(_fake_config(), outbox, limit=int(raw))

    assert recorded[0]["limit"] == expected
    assert outbox.summary()["healthy"] is True


def test_worker_replay_once_prune_zero_days_removes_all_succeeded(worker, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(
        worker,
        "replay_graph_outbox_items",
        lambda _outbox, **_kwargs: {"ok": True},
    )
    outbox = GraphOutbox(tmp_path / "results.sqlite")
    _enqueue_capture(outbox)
    item = outbox.get_by_key("capture:cli")
    assert item is not None
    outbox.mark_succeeded(item.id)
    # Use an unambiguously old timestamp so the 0-day cutoff is deterministic
    # even when mark_succeeded and prune run in the same millisecond.
    with outbox._connect() as conn:
        conn.execute("UPDATE pending_graph_writes SET updated_at_ms = 0 WHERE id = ?", (item.id,))

    result = worker.replay_once(_fake_config(), outbox, limit=10, prune_succeeded_days=0)

    assert result["pruned_succeeded"] == 1
    assert result["after"]["counts"] == {}
    assert result["after"]["healthy"] is True
