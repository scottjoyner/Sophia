"""The outbox replay script must read the same database the server writes.

Regression guard: the script used to open ``graph_outbox.sqlite`` while the
server builds its outbox over the artifacts database ``results.sqlite``. That
made the documented recovery tool replay an empty database and leave the real
backlog untouched, silently.
"""

from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "replay_graph_outbox.py"
APP_PY = REPO / "src" / "voice_agent" / "server" / "app.py"


def test_script_and_server_agree_on_outbox_database() -> None:
    from voice_agent.server.graph_outbox import OUTBOX_DB_NAME

    script_src = SCRIPT.read_text()
    app_src = APP_PY.read_text()

    # The script must no longer hardcode the standalone filename.
    assert "graph_outbox.sqlite" not in script_src

    # Both sides resolve the name through the shared constant.
    assert "OUTBOX_DB_NAME" in script_src
    assert "OUTBOX_DB_NAME" in app_src

    # The constant itself is the artifacts database the server already uses.
    assert OUTBOX_DB_NAME == "results.sqlite"


def test_app_outbox_is_built_from_the_shared_constant() -> None:
    """Structural check: the outbox path must not come from a string literal."""
    tree = ast.parse(APP_PY.read_text())
    offenders: list[int] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Call)
            and getattr(node.func, "id", None) == "GraphOutbox"
            and node.args
            and isinstance(node.args[0], ast.BinOp)
        ):
            # The right-hand side of `artifacts_dir / X` must be the constant.
            rhs = node.args[0].right
            if not (isinstance(rhs, ast.Name) and rhs.id == "OUTBOX_DB_NAME"):
                offenders.append(node.lineno)

    assert not offenders, (
        f"GraphOutbox() must derive its path from OUTBOX_DB_NAME (offending lines: {offenders})"
    )


def test_replay_script_reports_missing_outbox_instead_of_silently_succeeding(tmp_path) -> None:
    """A missing outbox must be a visible failure, not an empty successful replay."""
    completed = subprocess.run(
        [sys.executable, str(SCRIPT), "--artifacts-dir", str(tmp_path), "--json"],
        capture_output=True,
        text=True,
        timeout=180,
    )

    assert completed.returncode == 1
    assert "graph outbox not found" in completed.stderr


def test_replay_script_reads_the_outbox_when_present(tmp_path) -> None:
    """With the real database present the script must get past the existence guard."""
    from voice_agent.server.graph_outbox import OUTBOX_DB_NAME, GraphOutbox

    outbox = GraphOutbox(tmp_path / OUTBOX_DB_NAME)
    # An empty journal has no status rows at all.
    assert outbox.counts() == {}

    completed = subprocess.run(
        [sys.executable, str(SCRIPT), "--artifacts-dir", str(tmp_path), "--json"],
        capture_output=True,
        text=True,
        timeout=180,
    )

    # The point is that it found the database: no "not found" failure.
    assert "graph outbox not found" not in completed.stderr
    # No Neo4j credentials are available here, so the replay itself cannot
    # succeed; the script should still have emitted its before/after report.
    assert '"before"' in completed.stdout
    assert '"after"' in completed.stdout
