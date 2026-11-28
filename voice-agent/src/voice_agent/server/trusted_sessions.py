from __future__ import annotations

import hashlib
import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# Reasons a status check can report. "active" is the only one that trusts.
STATUS_ACTIVE = "active"
STATUS_NOT_FOUND = "not_found"
STATUS_EXPIRED = "expired"
STATUS_REJECTED = "rejected"

DEFAULT_TTL_MS = 10 * 60 * 1000

# Identity fields are attacker-controlled; bound them so a session key (and the
# row it maps to) can never grow without limit.
_MAX_FIELD_CHARS = 256


def _norm(value: str | None) -> str:
    return (value or "").strip()[:_MAX_FIELD_CHARS]


@dataclass(frozen=True)
class TrustedSession:
    session_key: str
    user_id: str
    session_id: str
    device_id: str
    device_fingerprint: str
    score: float
    accepted: bool
    match_source: str
    voiceprint_version_id: str
    created_at_ms: int
    expires_at_ms: int
    last_seen_ms: int

    def remaining_ms(self, now_ms: int | None = None) -> int:
        """Milliseconds left before expiry, floored at zero."""
        now = TrustedSessionStore.now_ms() if now_ms is None else now_ms
        return max(0, int(self.expires_at_ms) - int(now))

    def expired(self, now_ms: int | None = None) -> bool:
        now = TrustedSessionStore.now_ms() if now_ms is None else now_ms
        return int(self.expires_at_ms) <= now

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_key": self.session_key,
            "user_id": self.user_id,
            "session_id": self.session_id,
            "device_id": self.device_id,
            "device_fingerprint": self.device_fingerprint,
            "score": self.score,
            "accepted": self.accepted,
            "match_source": self.match_source,
            "voiceprint_version_id": self.voiceprint_version_id,
            "created_at_ms": self.created_at_ms,
            "expires_at_ms": self.expires_at_ms,
            "last_seen_ms": self.last_seen_ms,
        }


@dataclass(frozen=True)
class TrustedSessionStatus:
    """Outcome of one trusted-session lookup.

    ``reason`` distinguishes "never existed" from "expired" / "rejected" so the
    caller can explain the miss; both of the latter mean the row is gone, since
    a lookup never leaves a dead row behind.
    """

    session: TrustedSession | None
    reason: str
    checked_at_ms: int
    pruned: int = 0

    @property
    def trusted(self) -> bool:
        return self.session is not None and bool(self.session.accepted)

    def to_dict(self, *, ttl_ms: int | None = None) -> dict[str, Any]:
        now = self.checked_at_ms
        return {
            "trusted": self.trusted,
            "reason": self.reason,
            "session": self.session.to_dict() if self.session else None,
            "expires_in_ms": self.session.remaining_ms(now) if self.session else 0,
            "ttl_ms": ttl_ms,
            "server_time_ms": now,
            "pruned": self.pruned,
        }


def _row_to_session(row: sqlite3.Row, *, last_seen_ms: int | None = None) -> TrustedSession:
    return TrustedSession(
        session_key=row["session_key"],
        user_id=row["user_id"],
        session_id=row["session_id"],
        device_id=row["device_id"] or "",
        device_fingerprint=row["device_fingerprint"] or "",
        score=float(row["score"]),
        accepted=bool(row["accepted"]),
        match_source=row["match_source"] or "",
        voiceprint_version_id=row["voiceprint_version_id"] or "",
        created_at_ms=int(row["created_at_ms"]),
        expires_at_ms=int(row["expires_at_ms"]),
        last_seen_ms=int(last_seen_ms if last_seen_ms is not None else row["last_seen_ms"]),
    )


class TrustedSessionStore:
    """Durable trusted voice-auth session store backed by SQLite.

    This is the *server-side source of truth* (reliability plan P0.1): the
    browser keeps an optimistic mirror in localStorage, but only a row here is
    trusted. Sessions are keyed by user + session + device, expire on a TTL, and
    a re-verify refreshes the existing row rather than accumulating rows.
    """

    def __init__(self, db_path: Path, ttl_ms: int = DEFAULT_TTL_MS) -> None:
        self.db_path = Path(db_path)
        self.ttl_ms = int(ttl_ms)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        return conn

    @contextmanager
    def _txn(self) -> Iterator[sqlite3.Connection]:
        """One connection per call, always committed and always closed.

        The status endpoint is hit per request, so leaking a connection (and its
        file handle) here would be a slow fd leak.
        """
        conn = self._connect()
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._txn() as conn:
            # WAL keeps reads (status checks from request threads) from blocking
            # the writer (verify) and survives a hard restart of the process.
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS trusted_voice_sessions (
                  session_key TEXT PRIMARY KEY,
                  user_id TEXT NOT NULL,
                  session_id TEXT NOT NULL,
                  device_id TEXT,
                  device_fingerprint TEXT,
                  score REAL NOT NULL,
                  accepted INTEGER NOT NULL,
                  match_source TEXT,
                  voiceprint_version_id TEXT,
                  created_at_ms INTEGER NOT NULL,
                  expires_at_ms INTEGER NOT NULL,
                  last_seen_ms INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_trusted_voice_sessions_expiry
                ON trusted_voice_sessions(expires_at_ms)
                """
            )
            conn.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_trusted_voice_sessions_pair
                ON trusted_voice_sessions(user_id, session_id)
                """
            )

    @staticmethod
    def now_ms() -> int:
        return int(time.time() * 1000)

    @staticmethod
    def make_key(user_id: str, session_id: str, device_id: str = "", device_fingerprint: str = "") -> str:
        raw = "|".join(
            [
                _norm(user_id) or "default",
                _norm(session_id) or "mobile",
                _norm(device_id),
                _norm(device_fingerprint),
            ]
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    def upsert(
        self,
        *,
        user_id: str,
        session_id: str,
        score: float,
        accepted: bool,
        device_id: str = "",
        device_fingerprint: str = "",
        match_source: str = "",
        voiceprint_version_id: str = "",
        ttl_ms: int | None = None,
    ) -> TrustedSession:
        """Write (or refresh) the trusted session for one identity."""
        return self.upsert_with_status(
            user_id=user_id,
            session_id=session_id,
            score=score,
            accepted=accepted,
            device_id=device_id,
            device_fingerprint=device_fingerprint,
            match_source=match_source,
            voiceprint_version_id=voiceprint_version_id,
            ttl_ms=ttl_ms,
        )[0]

    def upsert_with_status(
        self,
        *,
        user_id: str,
        session_id: str,
        score: float,
        accepted: bool,
        device_id: str = "",
        device_fingerprint: str = "",
        match_source: str = "",
        voiceprint_version_id: str = "",
        ttl_ms: int | None = None,
    ) -> tuple[TrustedSession, str]:
        """Write (or refresh) a trusted session, also reporting which it was.

        Refreshing keeps ``created_at_ms`` from the first acceptance and pushes
        ``expires_at_ms`` out, so an explicit re-verify *extends* trust instead
        of piling up rows. Returns ``(session, "created" | "refreshed")``.
        """
        now = self.now_ms()
        expires = now + max(0, self.ttl_ms if ttl_ms is None else int(ttl_ms))
        uid = _norm(user_id) or "default"
        sid = _norm(session_id) or "mobile"
        dev = _norm(device_id)
        fingerprint = _norm(device_fingerprint)
        key = self.make_key(uid, sid, dev, fingerprint)
        with self._txn() as conn:
            row = conn.execute(
                "SELECT created_at_ms FROM trusted_voice_sessions WHERE session_key = ?",
                (key,),
            ).fetchone()
            created = int(row["created_at_ms"]) if row else now
            conn.execute(
                """
                INSERT INTO trusted_voice_sessions (
                  session_key, user_id, session_id, device_id, device_fingerprint,
                  score, accepted, match_source, voiceprint_version_id,
                  created_at_ms, expires_at_ms, last_seen_ms
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(session_key) DO UPDATE SET
                  score = excluded.score,
                  accepted = excluded.accepted,
                  match_source = excluded.match_source,
                  voiceprint_version_id = excluded.voiceprint_version_id,
                  expires_at_ms = excluded.expires_at_ms,
                  last_seen_ms = excluded.last_seen_ms
                """,
                (
                    key,
                    uid,
                    sid,
                    dev,
                    fingerprint,
                    float(score),
                    1 if accepted else 0,
                    _norm(match_source),
                    _norm(voiceprint_version_id),
                    created,
                    expires,
                    now,
                ),
            )
        return TrustedSession(
            session_key=key,
            user_id=uid,
            session_id=sid,
            device_id=dev,
            device_fingerprint=fingerprint,
            score=float(score),
            accepted=bool(accepted),
            match_source=_norm(match_source),
            voiceprint_version_id=_norm(voiceprint_version_id),
            created_at_ms=created,
            expires_at_ms=expires,
            last_seen_ms=now,
        ), ("refreshed" if row is not None else "created")

    def status(
        self,
        *,
        user_id: str,
        session_id: str,
        device_id: str = "",
        device_fingerprint: str = "",
        any_device: bool = False,
    ) -> TrustedSessionStatus:
        """Look up a trusted session, deleting it if it is no longer usable.

        ``any_device=True`` ignores the device identity and answers with the
        newest valid session for the (user, session) pair, for clients that have
        no stable device id to send.
        """
        now = self.now_ms()
        uid = _norm(user_id) or "default"
        sid = _norm(session_id) or "mobile"
        if any_device:
            return self._status_any_device(uid, sid, now)
        key = self.make_key(uid, sid, device_id, device_fingerprint)
        with self._txn() as conn:
            row = conn.execute("SELECT * FROM trusted_voice_sessions WHERE session_key = ?", (key,)).fetchone()
            if row is None:
                return TrustedSessionStatus(None, STATUS_NOT_FOUND, now)
            reason = ""
            if int(row["expires_at_ms"]) <= now:
                reason = STATUS_EXPIRED
            elif not bool(row["accepted"]):
                reason = STATUS_REJECTED
            if reason:
                # Expired/unaccepted rows are removed on sight: a dead row that
                # lingers is a row a later reader could mistake for trust.
                conn.execute("DELETE FROM trusted_voice_sessions WHERE session_key = ?", (key,))
                return TrustedSessionStatus(None, reason, now, pruned=1)
            conn.execute(
                "UPDATE trusted_voice_sessions SET last_seen_ms = ? WHERE session_key = ?",
                (now, key),
            )
        return TrustedSessionStatus(_row_to_session(row, last_seen_ms=now), STATUS_ACTIVE, now)

    def _status_any_device(self, user_id: str, session_id: str, now: int) -> TrustedSessionStatus:
        with self._txn() as conn:
            pruned = conn.execute(
                """
                DELETE FROM trusted_voice_sessions
                WHERE user_id = ? AND session_id = ? AND (expires_at_ms <= ? OR accepted = 0)
                """,
                (user_id, session_id, now),
            ).rowcount
            row = conn.execute(
                """
                SELECT * FROM trusted_voice_sessions
                WHERE user_id = ? AND session_id = ? AND accepted = 1 AND expires_at_ms > ?
                ORDER BY expires_at_ms DESC, last_seen_ms DESC
                LIMIT 1
                """,
                (user_id, session_id, now),
            ).fetchone()
            if row is not None:
                conn.execute(
                    "UPDATE trusted_voice_sessions SET last_seen_ms = ? WHERE session_key = ?",
                    (now, row["session_key"]),
                )
        if row is None:
            return TrustedSessionStatus(None, STATUS_NOT_FOUND, now, pruned=max(0, pruned))
        return TrustedSessionStatus(_row_to_session(row, last_seen_ms=now), STATUS_ACTIVE, now, pruned=max(0, pruned))

    def get(self, *, user_id: str, session_id: str, device_id: str = "", device_fingerprint: str = "") -> TrustedSession | None:
        """Trusted session for one exact identity, or ``None``.

        Expired and unaccepted rows are deleted here, matching ``status``.
        """
        return self.status(
            user_id=user_id,
            session_id=session_id,
            device_id=device_id,
            device_fingerprint=device_fingerprint,
        ).session

    def clear(self, *, user_id: str, session_id: str, device_id: str = "", device_fingerprint: str = "") -> bool:
        """Forget one device's trusted session (``Forget trusted session``)."""
        key = self.make_key(user_id, session_id, device_id, device_fingerprint)
        with self._txn() as conn:
            cur = conn.execute("DELETE FROM trusted_voice_sessions WHERE session_key = ?", (key,))
            return cur.rowcount > 0

    def clear_session(self, *, user_id: str, session_id: str) -> int:
        """Forget every device bound to one (user, session) pair."""
        uid = _norm(user_id) or "default"
        sid = _norm(session_id) or "mobile"
        with self._txn() as conn:
            cur = conn.execute(
                "DELETE FROM trusted_voice_sessions WHERE user_id = ? AND session_id = ?",
                (uid, sid),
            )
            return max(0, cur.rowcount)

    def clear_user(self, *, user_id: str) -> int:
        """Forget every trusted session belonging to one user."""
        uid = _norm(user_id) or "default"
        with self._txn() as conn:
            cur = conn.execute("DELETE FROM trusted_voice_sessions WHERE user_id = ?", (uid,))
            return max(0, cur.rowcount)

    def prune_expired(self) -> int:
        """Drop every dead row. Called at startup so restarts do not resurrect trust."""
        now = self.now_ms()
        with self._txn() as conn:
            cur = conn.execute(
                "DELETE FROM trusted_voice_sessions WHERE expires_at_ms <= ? OR accepted = 0",
                (now,),
            )
            return max(0, cur.rowcount)

    def count(self) -> int:
        with self._txn() as conn:
            row = conn.execute("SELECT COUNT(*) AS n FROM trusted_voice_sessions").fetchone()
            return int(row["n"])

    def summary(self) -> dict[str, Any]:
        """Store counters for ``/status``-style diagnostics."""
        now = self.now_ms()
        with self._txn() as conn:
            row = conn.execute(
                """
                SELECT
                  COUNT(*) AS total,
                  SUM(CASE WHEN expires_at_ms > ? AND accepted = 1 THEN 1 ELSE 0 END) AS active,
                  MAX(expires_at_ms) AS latest_expiry_ms
                FROM trusted_voice_sessions
                """,
                (now,),
            ).fetchone()
        return {
            "db_path": str(self.db_path),
            "ttl_ms": self.ttl_ms,
            "total": int(row["total"] or 0),
            "active": int(row["active"] or 0),
            "latest_expiry_ms": int(row["latest_expiry_ms"] or 0),
            "server_time_ms": now,
        }
