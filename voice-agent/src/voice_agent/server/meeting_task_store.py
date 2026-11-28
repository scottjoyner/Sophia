from __future__ import annotations

import json
import logging
import threading
import time
from pathlib import Path
from typing import Any

from ..util.db import Database

logger = logging.getLogger(__name__)

# Retention defaults (reliability plan §2 / P1.1). Both are overridable per
# deployment: a long meeting backlog is worth keeping for a day, not forever.
DEFAULT_TTL_MS = 24 * 60 * 60 * 1000
DEFAULT_MAX_RETAINED = 200

# Statuses that mean "a live worker owns this task". Anything left in one of
# these after a restart belonged to a process that no longer exists.
ACTIVE_STATUSES = ("queued", "processing")
TERMINAL_STATUSES = ("completed", "error", "failed", "interrupted")

INTERRUPTED_ERROR = "server restarted while this meeting was in flight; the staged upload was discarded"

# User-facing cancel (POST /meeting/cancel) settles a task through the *same*
# terminal conventions restart recovery uses — `interrupted` plus the reason on
# the record — rather than inventing a second settled vocabulary that every
# reader (both UIs, the websocket, retention) would then have to know. `step` is
# what distinguishes a cancel from a restart in the UI.
CANCELLED_STEP = "cancelled"
CANCELLED_ERROR = "cancelled by the user; processing stopped at the last checkpoint and the staged upload was discarded"

# Columns added after the first shipping schema; older databases are migrated in
# place so an existing artifacts volume keeps its task history.
_ADDED_COLUMNS: tuple[tuple[str, str], ...] = (
    ("created_at_ms", "INTEGER"),
    ("expires_at_ms", "INTEGER"),
    ("input_path", "TEXT"),
    # Set while the task is still live: the cancel is a *request*, honoured at
    # the next checkpoint, so the record has to carry it durably (a worker in
    # another process cannot be told through this process's memory).
    ("cancel_requested_at_ms", "INTEGER"),
)


class MeetingTaskStore:
    """SQLite-backed durable store for meeting processing tasks.

    Persists meeting task progress so it survives process restarts (LLD §3.1
    W-10). Completed meeting *memory* still lives in Neo4j; this store is
    runtime task_state (see docs/NEO4J_MEMORY_CONTRACT.md) and may be rebuilt
    from the graph if deleted.

    Records are bounded on two axes so the table cannot grow without limit:

    * ``ttl_ms`` — a record stops being visible once ``expires_at_ms`` passes.
      Every write slides the expiry forward, so an in-flight task never expires
      mid-meeting and a finished one is kept for a full TTL.
    * ``max_retained`` — beyond that many records the oldest terminal ones are
      dropped first, so pruning never sacrifices live work.
    """

    def __init__(
        self,
        db: Database,
        *,
        ttl_ms: int = DEFAULT_TTL_MS,
        max_retained: int = DEFAULT_MAX_RETAINED,
        staged_root: Path | None = None,
    ) -> None:
        self._db = db
        self.ttl_ms = int(ttl_ms)
        self.max_retained = int(max_retained)
        self.staged_root = Path(staged_root) if staged_root else None
        self._lock = threading.RLock()
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            cur = self._db.conn.cursor()
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS meeting_tasks (
                    task_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    step TEXT NOT NULL,
                    progress_pct INTEGER NOT NULL,
                    result_json TEXT,
                    error TEXT,
                    created_at_ms INTEGER,
                    expires_at_ms INTEGER,
                    input_path TEXT,
                    cancel_requested_at_ms INTEGER,
                    updated_at_ms INTEGER NOT NULL
                )
                """
            )
            existing = {row["name"] for row in cur.execute("PRAGMA table_info(meeting_tasks)")}
            for name, ddl in _ADDED_COLUMNS:
                if name not in existing:
                    cur.execute(f"ALTER TABLE meeting_tasks ADD COLUMN {name} {ddl}")
            # Pre-migration rows have no expiry: give them a TTL from their last
            # update instead of keeping (or deleting) them indefinitely.
            cur.execute(
                """
                UPDATE meeting_tasks
                SET created_at_ms = COALESCE(created_at_ms, updated_at_ms),
                    expires_at_ms = COALESCE(expires_at_ms, updated_at_ms + ?)
                """,
                (self.ttl_ms,),
            )
            cur.execute("CREATE INDEX IF NOT EXISTS idx_meeting_tasks_expiry ON meeting_tasks(expires_at_ms)")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_meeting_tasks_updated ON meeting_tasks(updated_at_ms)")
            self._db.conn.commit()

    def create(self, task_id: str, *, input_path: str | Path | None = None) -> None:
        now = _now_ms()
        with self._lock:
            cur = self._db.conn.cursor()
            cur.execute(
                """
                INSERT INTO meeting_tasks (
                    task_id, status, step, progress_pct, result_json, error,
                    created_at_ms, expires_at_ms, input_path, updated_at_ms
                ) VALUES (?, ?, ?, ?, NULL, NULL, ?, ?, ?, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    status=excluded.status, step=excluded.step,
                    progress_pct=excluded.progress_pct,
                    result_json=NULL, error=NULL,
                    created_at_ms=excluded.created_at_ms,
                    expires_at_ms=excluded.expires_at_ms,
                    input_path=excluded.input_path,
                    updated_at_ms=excluded.updated_at_ms
                """,
                (
                    task_id,
                    "queued",
                    "queued",
                    0,
                    now,
                    now + self.ttl_ms,
                    str(input_path) if input_path else None,
                    now,
                ),
            )
            self._db.conn.commit()

    def update(
        self,
        task_id: str,
        status: str,
        step: str,
        pct: int,
        result: Any = None,
        error: str | None = None,
    ) -> None:
        result_json = json.dumps(result, ensure_ascii=False, default=str) if result is not None else None
        now = _now_ms()
        with self._lock:
            cur = self._db.conn.cursor()
            cur.execute(
                """
                INSERT INTO meeting_tasks (
                    task_id, status, step, progress_pct, result_json, error,
                    created_at_ms, expires_at_ms, input_path, updated_at_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                ON CONFLICT(task_id) DO UPDATE SET
                    status=excluded.status, step=excluded.step,
                    progress_pct=excluded.progress_pct,
                    result_json=excluded.result_json, error=excluded.error,
                    expires_at_ms=excluded.expires_at_ms,
                    updated_at_ms=excluded.updated_at_ms
                """,
                (task_id, status, step, int(pct), result_json, error, now, now + self.ttl_ms, now),
            )
            self._db.conn.commit()

    def get(self, task_id: str) -> dict[str, Any] | None:
        """Return a live task, or ``None`` when missing or past its TTL."""
        with self._lock:
            cur = self._db.conn.cursor()
            row = cur.execute(
                "SELECT * FROM meeting_tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            if row is None:
                return None
            if row["expires_at_ms"] is not None and int(row["expires_at_ms"]) <= _now_ms():
                cur.execute("DELETE FROM meeting_tasks WHERE task_id = ?", (task_id,))
                self._db.conn.commit()
                return None
        return _row_to_dict(row)

    def list_recent(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.conn.execute(
                "SELECT * FROM meeting_tasks WHERE expires_at_ms > ? "
                "ORDER BY updated_at_ms DESC LIMIT ?",
                (_now_ms(), int(limit)),
            ).fetchall()
        return [_row_to_dict(row) for row in rows]

    # -- cancellation ------------------------------------------------------

    def request_cancel(self, task_id: str) -> tuple[dict[str, Any] | None, bool]:
        """Durably flag a task as cancel-requested, idempotently.

        Returns ``(record, requested_now)``:

        * ``(None, False)`` — no such row (never created, or aged out by the TTL:
          the same answer :meth:`get` gives). Nothing was written.
        * ``(record, True)`` — this call set the flag on a live task.
        * ``(record, False)`` — the task is already terminal, or a cancel is
          already in flight, so the row came back unchanged and the caller can say
          "nothing left to cancel" instead of pretending a settled task was stopped.

        Only the row named by ``task_id`` is written: a cancel can never touch
        another task's state, its staged upload, or its slot. The whole read-decide-
        write runs under the store lock, so two concurrent cancels cannot both
        report ``requested_now`` for the same task.
        """
        with self._lock:
            cur = self._db.conn.cursor()
            row = cur.execute(
                "SELECT * FROM meeting_tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
            if row is None:
                return None, False
            if row["expires_at_ms"] is not None and int(row["expires_at_ms"]) <= _now_ms():
                cur.execute("DELETE FROM meeting_tasks WHERE task_id = ?", (task_id,))
                self._db.conn.commit()
                return None, False
            if row["status"] not in ACTIVE_STATUSES or row["cancel_requested_at_ms"] is not None:
                return _row_to_dict(row), False
            now = _now_ms()
            cur.execute(
                "UPDATE meeting_tasks SET cancel_requested_at_ms = ?, expires_at_ms = ?, "
                "updated_at_ms = ? WHERE task_id = ?",
                (now, now + self.ttl_ms, now, task_id),
            )
            self._db.conn.commit()
            row = cur.execute(
                "SELECT * FROM meeting_tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        return _row_to_dict(row), True

    def is_cancel_requested(self, task_id: str) -> bool:
        """Whether a live task has been asked to stop. Read at every checkpoint."""
        with self._lock:
            row = self._db.conn.cursor().execute(
                "SELECT cancel_requested_at_ms FROM meeting_tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        return bool(row and row["cancel_requested_at_ms"] is not None)

    def settle_cancelled(self, task_id: str, *, pct: int | None = None) -> dict[str, Any] | None:
        """Settle a task as cancelled and delete its staged upload.

        Same terminal convention as :meth:`recover` (``interrupted`` + the reason
        on the record, ``step`` says it was a cancel), so every reader of a
        settled task keeps working. Returns the settled record, or ``None`` when
        the row is unknown or was already terminal — cancelling a finished
        meeting must not rewrite its result.

        The staged file is removed through :meth:`_discard_staged`, which only
        unlinks inside this server's own staging root, and only for the path
        recorded on *this* row.
        """
        with self._lock:
            row = self._db.conn.cursor().execute(
                "SELECT * FROM meeting_tasks WHERE task_id = ?", (task_id,)
            ).fetchone()
        if row is None or row["status"] not in ACTIVE_STATUSES:
            return None
        self._discard_staged(row["input_path"])
        self.update(
            task_id,
            "interrupted",
            CANCELLED_STEP,
            int(row["progress_pct"]) if pct is None else int(pct),
            error=CANCELLED_ERROR,
        )
        return self.get(task_id)

    def counts(self) -> dict[str, int]:
        now = _now_ms()
        with self._lock:
            cur = self._db.conn.cursor()
            total = cur.execute("SELECT count(*) AS n FROM meeting_tasks").fetchone()
            live = cur.execute(
                "SELECT count(*) AS n FROM meeting_tasks WHERE expires_at_ms > ?", (now,)
            ).fetchone()
            active = cur.execute(
                "SELECT count(*) AS n FROM meeting_tasks WHERE status IN (?, ?)", ACTIVE_STATUSES
            ).fetchone()
            expired = cur.execute(
                "SELECT count(*) AS n FROM meeting_tasks WHERE expires_at_ms <= ?", (now,)
            ).fetchone()
        return {
            "total": int(total["n"] if total else 0),
            "live": int(live["n"] if live else 0),
            "active": int(active["n"] if active else 0),
            "expired": int(expired["n"] if expired else 0),
        }

    def summary(self) -> dict[str, Any]:
        counts = self.counts()
        return {
            "counts": counts,
            "ttl_ms": self.ttl_ms,
            "max_retained": self.max_retained,
            "healthy": counts["active"] == 0 and counts["total"] <= self.max_retained,
        }

    def prune(self, *, max_retained: int | None = None) -> dict[str, int]:
        """Drop expired rows, then the oldest terminal rows above the cap.

        Live (queued/processing) rows are never pruned: a long meeting must not
        be evicted by unrelated churn.
        """
        limit = self.max_retained if max_retained is None else int(max_retained)
        now = _now_ms()
        with self._lock:
            cur = self._db.conn.cursor()
            expired = cur.execute(
                "DELETE FROM meeting_tasks WHERE expires_at_ms <= ?", (now,)
            ).rowcount
            overflow = 0
            if limit > 0:
                overflow = cur.execute(
                    """
                    DELETE FROM meeting_tasks WHERE task_id IN (
                        SELECT task_id FROM meeting_tasks
                        WHERE status NOT IN (?, ?)
                        ORDER BY updated_at_ms DESC
                        LIMIT -1 OFFSET ?
                    )
                    """,
                    (*ACTIVE_STATUSES, limit),
                ).rowcount
            self._db.conn.commit()
        return {"expired": max(int(expired), 0), "overflow": max(int(overflow), 0)}

    def recover(self) -> dict[str, Any]:
        """Reconcile state left behind by a previous process.

        Every task still marked queued/processing belonged to a worker that no
        longer exists, so it is marked interrupted (rather than left spinning
        forever) and its staged upload is deleted. Expired and over-cap rows are
        pruned in the same pass.
        """
        with self._lock:
            rows = self._db.conn.execute(
                "SELECT task_id, input_path, cancel_requested_at_ms FROM meeting_tasks "
                "WHERE status IN (?, ?)",
                ACTIVE_STATUSES,
            ).fetchall()
        reclaimed = 0
        for row in rows:
            if self._discard_staged(row["input_path"]):
                reclaimed += 1
            # A task the user had already asked to cancel keeps that reason: it
            # was not a restart that interrupted it, and the record should not
            # claim otherwise after the fact.
            cancelled = row["cancel_requested_at_ms"] is not None
            self.update(
                row["task_id"],
                "interrupted",
                CANCELLED_STEP if cancelled else "interrupted",
                0,
                error=CANCELLED_ERROR if cancelled else INTERRUPTED_ERROR,
            )
        pruned = self.prune()
        summary = self.summary()
        if rows:
            logger.warning(
                "recovered %d interrupted meeting task(s) on startup (%d staged uploads removed, pruned=%s)",
                len(rows),
                reclaimed,
                pruned,
            )
        return {"interrupted": len(rows), "staged_uploads_removed": reclaimed, "pruned": pruned, **summary}

    def _discard_staged(self, input_path: str | None) -> bool:
        """Delete a staged upload, but only one inside our own staging root."""
        if not input_path or self.staged_root is None:
            return False
        try:
            path = Path(input_path).resolve()
            root = self.staged_root.resolve()
            if path == root or root not in path.parents:
                return False
            path.unlink(missing_ok=True)
        except OSError as exc:  # pragma: no cover - defensive
            logger.warning("could not remove staged meeting upload %s: %s", input_path, exc)
            return False
        return True


def _row_to_dict(row) -> dict[str, Any]:
    return {
        "task_id": row["task_id"],
        "status": row["status"],
        "step": row["step"],
        "progress_pct": int(row["progress_pct"]),
        "result": json.loads(row["result_json"]) if row["result_json"] else None,
        "error": row["error"],
        "created_at_ms": int(row["created_at_ms"]) if row["created_at_ms"] is not None else None,
        "updated_at_ms": int(row["updated_at_ms"]),
        "expires_at_ms": int(row["expires_at_ms"]) if row["expires_at_ms"] is not None else None,
        # A live task the user asked to stop is still `queued`/`processing` while
        # the request travels to the next checkpoint, so the flag has to be on the
        # record for the UI to say "cancelling" instead of "processing".
        "cancel_requested": row["cancel_requested_at_ms"] is not None,
        "cancel_requested_at_ms": int(row["cancel_requested_at_ms"])
        if row["cancel_requested_at_ms"] is not None
        else None,
    }


def _now_ms() -> int:
    return int(time.time() * 1000)
