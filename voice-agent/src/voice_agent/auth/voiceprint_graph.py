from __future__ import annotations

import json
import threading
import time
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Any, ClassVar

import numpy as np

from ..config import Neo4jConfig
from .neo4j_write_policy import (
    UNREACHABLE_CACHE_SECONDS,
    GraphWritePolicy,
    endpoint_unreachable,
    graph_driver,
    graph_query,
    guarded_graph_call,
    mark_endpoint_reachable,
    mark_endpoint_unreachable,
)

# Database resolution is a network round trip, and the store is constructed per
# request (``verify_audio_segment`` builds a registry every call). So the answer
# is cached: a resolution confirmed by a live graph is kept for the process, and a
# failed attempt is remembered for UNREACHABLE_CACHE_SECONDS so an outage is not
# paid for again on the next verify.
_DATABASE_CACHE_TTL_SECONDS = 3600.0
_resolved_databases: dict[tuple[str, str, str | None], tuple[float, str | None]] = {}
_resolved_lock = threading.Lock()


def _cached_database(uri: str, user: str, database: str | None) -> str | None | bool:
    """Cached ``SHOW DATABASES`` answer.

    Returns the resolved database name, ``None`` when a recent attempt failed
    (meaning "answer from config, do not touch the network"), or ``False`` when
    there is no cached answer and the caller must query.
    """
    key = (uri, user, database)
    with _resolved_lock:
        cached = _resolved_databases.get(key)
        if cached is None:
            return False
        seen_at, resolved = cached
        ttl = _DATABASE_CACHE_TTL_SECONDS if resolved is not None else UNREACHABLE_CACHE_SECONDS
        if time.monotonic() - seen_at >= ttl:
            return False
        return resolved


def _remember_database(uri: str, user: str, database: str | None, resolved: str | None) -> None:
    with _resolved_lock:
        _resolved_databases[(uri, user, database)] = (time.monotonic(), resolved)


@dataclass(slots=True)
class VoiceprintGraphRecord:
    user_id: str
    group_key: str
    scope: str
    device_id: str | None
    version_id: str
    embedding: list[float]
    samples: dict[str, Any]
    threshold: float
    sample_count: int
    source: str
    append: bool
    lineage_mode: str
    active: bool
    created_at: str | None = None


def _neo4j_json(value: object) -> object:
    """Make Neo4j temporal types JSON-serializable for FastAPI responses."""
    if value is None or isinstance(value, (str, int, float, bool, list, dict)):
        return value
    try:
        from neo4j.time import Date, DateTime, Time

        if isinstance(value, (DateTime, Date, Time)):
            return value.isoformat()
    except Exception:
        pass
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat()
        except Exception:
            return str(value)
    return value


def link_global_speaker_by_label(
    session,
    user_id: str,
    embedding: Sequence[float],
    *,
    policy: GraphWritePolicy | None = None,
) -> dict[str, Any] | None:
    """Bridge a VoiceIdentity to a global ``GlobalSpeaker`` node whose display label
    matches the owner's user_id (case-insensitive). This links the trained owner
    voiceprint embedding onto the canonical global speaker so diarization/linkage
    across the fleet can resolve to the same persona.

    Returns the linkage record, or ``None`` when no matching global speaker exists.
    """
    try:
        row = session.run(
            graph_query(
                """
            MATCH (gs:GlobalSpeaker)
            WHERE toLower(gs.display_label) = toLower($user_id)
            RETURN gs.id AS id, gs.display_label AS display_label
            LIMIT 1
            """,
                policy=policy,
            ),
            user_id=user_id,
        ).single()
        global_id = row["id"] if row else None
        created = False
        if not global_id:
            # The owner's global speaker may not yet exist (e.g. fresh fleet).
            # Create it so the trained owner voiceprint always lands in the
            # global pool instead of being silently dropped.
            import uuid as _uuid

            global_id = _uuid.uuid4().hex
            global_label = user_id
            created = True
            session.run(
                graph_query(
                    """
                MERGE (gs:GlobalSpeaker {id: $global_id})
                SET gs.display_label = $display_label,
                    gs.is_owner_voiceprint = true,
                    gs.created_at = datetime()
                """,
                    policy=policy,
                ),
                global_id=global_id,
                display_label=global_label,
            ).consume()
        global_label = global_id
        session.run(
            graph_query(
                """
            MERGE (identity:VoiceIdentity {user_id: $user_id})
            MERGE (gs:GlobalSpeaker {id: $global_id})
              ON CREATE SET gs.display_label = $display_label, gs.created_at = datetime()
            SET gs.embedding = $embedding, gs.is_owner_voiceprint = true, gs.updated_at = datetime()
            MERGE (identity)-[r:IS_GLOBAL_SPEAKER]->(gs)
            SET r.score = 1.0, r.method = 'label_match', r.linked_at = datetime()
            """,
                policy=policy,
            ),
            user_id=user_id,
            global_id=global_id,
            display_label=global_label,
            embedding=list(embedding),
        ).consume()
        return {
            "global_speaker_id": global_id,
            "display_label": global_label,
            "method": "label_match",
            "created": bool(created),
        }
    except Exception:
        return None


class VoiceprintGraphStore:
    EMBEDDING_DIMENSION: ClassVar[int] = 192
    _schema_lock: ClassVar[threading.Lock] = threading.Lock()
    _schema_bootstrapped: ClassVar[set[tuple[str, str, str | None]]] = set()

    def __init__(
        self,
        uri: str,
        user: str,
        password: str,
        database: str | None = None,
        *,
        policy: GraphWritePolicy | None = None,
    ):
        self.uri = uri
        self.user = user
        self.password = password
        self.policy = policy or GraphWritePolicy.from_config(Neo4jConfig())
        # Construction is on the request path (``verify_audio_segment`` builds a
        # registry every call), so the database probe and the schema bootstrap are
        # both short-circuited and bounded rather than open-ended network waits.
        self.resolve_error: str | None = None
        self.database = self._resolve_database(uri, user, password, database)
        self.schema_error: str | None = None
        self.ensure_schema()

    def _endpoint_key(self, kind: str) -> tuple[str, str, str, str | None]:
        # ``database`` is not assigned yet when the resolution probe runs.
        return (kind, self.uri, self.user, getattr(self, "database", None))

    def _resolve_database(self, uri: str, user: str, password: str, database: str | None) -> str | None:
        """Pick a database that actually exists.

        The configured database (often the legacy default ``memory``) may not exist
        on a given deployment. Fall back to ``neo4j`` or the first non-system user
        database so the voiceprint graph works without manual tuning.

        Answers are cached (see ``_cached_database``) and the probe is bounded by
        the write policy, so an unreachable graph costs at most the request ceiling
        and then answers from config instead of stalling every verify.
        """
        cached = _cached_database(uri, user, database)
        if cached is not False:
            return database if cached is None else cached

        def probe() -> list[str]:
            driver = graph_driver(uri, user, password, policy=self.policy)
            try:
                with driver.session() as session:
                    return [row["name"] for row in session.run(graph_query("SHOW DATABASES YIELD name", policy=self.policy))]
            finally:
                driver.close()

        outcome = guarded_graph_call(
            # Keyed on the *configured* database: this probe is what decides the
            # resolved one, and ``self.database`` does not exist yet.
            ("read", uri, user, database),
            probe,
            policy=self.policy,
            label="resolve database",
        )
        if not outcome.ok:
            _remember_database(uri, user, database, None)
            mark_endpoint_unreachable(("read", uri, user, database), outcome.error)
            self.resolve_error = outcome.error
            return database
        names = list(outcome.value or [])
        resolved = database
        if names:
            if database not in names:
                user_dbs = [name for name in names if name not in {"system"}]
                resolved = "neo4j" if "neo4j" in names else (user_dbs[0] if user_dbs else database)
        _remember_database(uri, user, database, resolved)
        mark_endpoint_reachable(("read", uri, user, database))
        return resolved

    @classmethod
    def from_config(cls, config: Neo4jConfig | None) -> VoiceprintGraphStore | None:
        if not config or not config.password:
            return None
        return cls(
            config.uri,
            config.user,
            config.password,
            config.database,
            policy=GraphWritePolicy.from_config(config),
        )

    @staticmethod
    def _group_key(user_id: str, device_id: str | None) -> str:
        if device_id:
            return f"{user_id}:device:{device_id}"
        return f"{user_id}:identity"

    @staticmethod
    def _scope(device_id: str | None) -> str:
        return "device" if device_id else "identity"

    def _driver(self):
        return graph_driver(self.uri, self.user, self.password, policy=self.policy)

    def _q(self, text: str) -> Any:
        """Cypher with the enforced server-side transaction timeout attached.

        Every write in this store goes through here so a runaway query is killed
        by the database, not just abandoned client-side.
        """
        return graph_query(text, policy=self.policy)

    def _run(self, kind: str, fn, *, label: str) -> Any:
        """Bounded, short-circuited graph call. Raises on any non-``saved`` outcome.

        Callers on the verify path already fall back to the local SQLite registry
        when this raises, so the contract stays "graph or nothing".
        """
        from .neo4j_write_policy import GraphWriteTimeout

        outcome = guarded_graph_call(
            self._endpoint_key(kind),
            fn,
            policy=self.policy,
            label=label,
        )
        if outcome.ok:
            return outcome.value
        if outcome.timed_out:
            raise GraphWriteTimeout(outcome.error or "graph call timed out")
        if outcome.exc is not None:
            raise outcome.exc
        raise RuntimeError(outcome.error or "graph call failed")

    def ensure_schema(self) -> None:
        bootstrap_key = (self.uri, self.user, self.database)
        if bootstrap_key in self._schema_bootstrapped:
            return
        # Skip the bootstrap entirely when this endpoint is already known to be
        # unreachable: the store is built per request, so paying the ceiling here
        # on every verify is exactly the stall this hardening removes.
        known_down = endpoint_unreachable(("read", self.uri, self.user, self.database)) or self.resolve_error
        if known_down:
            self.schema_error = known_down
            return
        with self._schema_lock:
            if bootstrap_key in self._schema_bootstrapped:
                return
            queries = [
                (
                    "voiceprint_version_embedding_idx",
                    f"""
                    CREATE VECTOR INDEX voiceprint_version_embedding_idx IF NOT EXISTS
                    FOR (n:VoiceprintVersion) ON (n.embedding)
                    OPTIONS {{indexConfig: {{
                        `vector.dimensions`: {self.EMBEDDING_DIMENSION},
                        `vector.similarity_function`: 'COSINE'
                    }}}}
                    """,
                ),
                (
                    "speaker_embedding_idx",
                    f"""
                    CREATE VECTOR INDEX speaker_embedding_idx IF NOT EXISTS
                    FOR (n:Speaker) ON (n.embedding)
                    OPTIONS {{indexConfig: {{
                        `vector.dimensions`: {self.EMBEDDING_DIMENSION},
                        `vector.similarity_function`: 'COSINE'
                    }}}}
                    """,
                ),
                (
                    "voice_identity_user_id_uniqueness",
                    "CREATE CONSTRAINT voice_identity_user_id_uniq IF NOT EXISTS "
                    "FOR (n:VoiceIdentity) REQUIRE n.user_id IS UNIQUE",
                ),
                (
                    "speaker_user_id_uniqueness",
                    "CREATE CONSTRAINT speaker_user_id_uniq IF NOT EXISTS "
                    "FOR (n:Speaker) REQUIRE n.user_id IS UNIQUE",
                ),
            ]
            driver = None

            def bootstrap() -> None:
                nonlocal driver
                driver = self._driver()
                with driver.session(database=self.database) as session:
                    for _, query in queries:
                        session.run(graph_query(query, policy=self.policy)).consume()

            try:
                # Bounded like every other graph call: a hung bootstrap must not
                # stall the request that happened to construct the store.
                outcome = guarded_graph_call(
                    self._endpoint_key("write"),
                    bootstrap,
                    policy=self.policy,
                    label="ensure schema",
                    # Consult the circuit (no point bootstrapping against a graph
                    # that just failed) but never trip it: a bootstrap failure is
                    # usually "this Neo4j cannot create that index", not "the graph
                    # is down", and it must not shunt the capture write path.
                    record=False,
                )
                if not outcome.ok:
                    raise outcome.exc or RuntimeError(outcome.error or "schema bootstrap failed")
                self._schema_bootstrapped.add(bootstrap_key)
                self.schema_error = None
            except Exception as exc:  # pragma: no cover - bootstrap should not block the app
                self.schema_error = f"{type(exc).__name__}: {exc}"
            finally:
                if driver is not None:
                    driver.close()

    @staticmethod
    def _parse_samples_json(samples_json: str | None) -> dict[str, Any]:
        if not samples_json:
            return {}
        try:
            data = json.loads(samples_json)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    @staticmethod
    def _record_from_row(row: dict[str, Any]) -> VoiceprintGraphRecord:
        samples = VoiceprintGraphStore._parse_samples_json(row.get("samples_json"))
        return VoiceprintGraphRecord(
            user_id=row["user_id"],
            group_key=row["group_key"],
            scope=row["scope"],
            device_id=row.get("device_id") or None,
            version_id=row["version_id"],
            embedding=list(row.get("embedding") or []),
            samples=samples,
            threshold=float(row.get("threshold") or 0.0),
            sample_count=int(row.get("sample_count") or len(samples.get("samples") or [])),
            source=str(row.get("source") or ""),
            append=bool(row.get("append")),
            lineage_mode=str(row.get("lineage_mode") or "initial"),
            active=bool(row.get("active", True)),
            created_at=str(row.get("created_at") or ""),
        )

    def _query_single(self, query: str, **params: Any):
        def run() -> Any:
            driver = self._driver()
            try:
                with driver.session(database=self.database) as session:
                    return session.run(graph_query(query, policy=self.policy), **params).single()
            finally:
                driver.close()

        return self._run("read", run, label="query single")

    def _query_all(self, query: str, **params: Any) -> list[dict[str, Any]]:
        def run() -> list[dict[str, Any]]:
            driver = self._driver()
            try:
                with driver.session(database=self.database) as session:
                    return [dict(row) for row in session.run(graph_query(query, policy=self.policy), **params)]
            finally:
                driver.close()

        return self._run("read", run, label="query all")

    @staticmethod
    def _candidate_id_from_row(row: dict[str, Any]) -> str:
        candidate_type = row.get("candidate_type") or "version"
        if candidate_type == "sample":
            sample_id = row.get("sample_id") or row.get("sample_sha256") or row.get("version_id")
            return f"sample:{row.get('version_id')}:{sample_id}"
        return f"version:{row.get('version_id')}"

    def _search_vector_candidates(
        self,
        *,
        user_id: str,
        embedding: Sequence[float],
        top_k: int,
    ) -> list[dict[str, Any]]:
        version_query = """
        CALL db.index.vector.queryNodes('voiceprint_version_embedding_idx', $limit, $embedding) YIELD node, score
        WITH node, score
        WHERE node.user_id = $user_id
        RETURN
            node.user_id AS user_id,
            node.group_key AS group_key,
            node.scope AS scope,
            node.device_id AS device_id,
            node.version_id AS version_id,
            node.version_id AS candidate_id_raw,
            'version' AS candidate_type,
            NULL AS sample_id,
            NULL AS sample_sha256,
            NULL AS sample_path,
            NULL AS sample_source,
            node.embedding AS embedding,
            node.threshold AS threshold,
            node.sample_count AS sample_count,
            node.source AS source,
            node.append AS append,
            node.lineage_mode AS lineage_mode,
            coalesce(node.active, true) AS active,
            node.created_at AS created_at,
            score AS score
        ORDER BY score DESC
        LIMIT $limit
        """
        sample_query = """
        CALL db.index.vector.queryNodes('voiceprint_sample_embedding_idx', $limit, $embedding) YIELD node, score
        WITH node, score
        WHERE node.user_id = $user_id
        RETURN
            node.user_id AS user_id,
            node.group_key AS group_key,
            CASE WHEN coalesce(node.device_id, '') = '' THEN 'identity' ELSE 'device' END AS scope,
            node.device_id AS device_id,
            node.version_id AS version_id,
            coalesce(node.sample_id, node.version_id) AS sample_id,
            'sample' AS candidate_type,
            coalesce(node.sha256, '') AS sample_sha256,
            coalesce(node.path, '') AS sample_path,
            coalesce(node.source, '') AS sample_source,
            node.embedding AS embedding,
            NULL AS threshold,
            NULL AS sample_count,
            coalesce(node.source, '') AS source,
            NULL AS append,
            NULL AS lineage_mode,
            true AS active,
            node.created_at AS created_at,
            score AS score
        ORDER BY score DESC
        LIMIT $limit
        """
        results: list[dict[str, Any]] = []

        def run() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
            driver = self._driver()
            try:
                with driver.session(database=self.database) as session:
                    version_rows = [
                        dict(row)
                        for row in session.run(
                            graph_query(version_query, policy=self.policy),
                            user_id=user_id,
                            embedding=list(embedding),
                            limit=top_k,
                        )
                    ]
                    sample_rows = [
                        dict(row)
                        for row in session.run(
                            graph_query(sample_query, policy=self.policy),
                            user_id=user_id,
                            embedding=list(embedding),
                            limit=top_k,
                        )
                    ]
            finally:
                driver.close()
            return version_rows, sample_rows

        version_rows, sample_rows = self._run("read", run, label="vector candidate search")
        combined: dict[str, dict[str, Any]] = {}
        for row in version_rows + sample_rows:
            candidate_id = self._candidate_id_from_row(row)
            row["candidate_id"] = candidate_id
            if candidate_id not in combined or float(row.get("score") or 0.0) > float(combined[candidate_id].get("score") or 0.0):
                combined[candidate_id] = row
        results = sorted(combined.values(), key=lambda row: float(row.get("score") or 0.0), reverse=True)
        return results[:top_k]

    def save_voiceprint(
        self,
        *,
        user_id: str,
        embedding_mean: Iterable[float],
        samples: dict[str, Any],
        threshold: float,
        source: str,
        append: bool,
        device_id: str | None = None,
        capture_id: str | None = None,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        group_key = self._group_key(user_id, device_id)
        scope = self._scope(device_id)
        version_id = uuid.uuid4().hex
        sample_rows = list(samples.get("samples") or [])
        active_query = """
        MATCH (g:VoiceprintGroup {group_key: $group_key})
        OPTIONAL MATCH (g)-[:ACTIVE_VERSION]->(v:VoiceprintVersion)
        RETURN v.version_id AS version_id
        LIMIT 1
        """
        current = self._query_single(active_query, group_key=group_key)
        current_version_id = current["version_id"] if current else None
        lineage_mode = "initial"
        if current_version_id:
            lineage_mode = "append" if append else "replace"

        def _work() -> None:
            driver = self._driver()
            try:
                with driver.session(database=self.database) as session:
                    session.run(
                        self._q(
                            """
                            MERGE (identity:VoiceIdentity {user_id: $user_id})
                              ON CREATE SET identity.created_at = datetime()
                            MERGE (group:VoiceprintGroup {group_key: $group_key})
                              ON CREATE SET group.created_at = datetime()
                            SET group.user_id = $user_id,
                                group.scope = $scope,
                                group.device_id = $device_id,
                                group.label = $group_label,
                                group.source = $source,
                                group.updated_at = datetime(),
                                group.deleted = false,
                                group.deleted_at = NULL,
                                group.last_source = $source,
                                group.last_sample_count = $sample_count,
                                group.current_version_id = $version_id
                            MERGE (identity)-[:HAS_GROUP]->(group)
                            """,
                        ),
                        user_id=user_id,
                        group_key=group_key,
                        scope=scope,
                        device_id=device_id or "",
                        group_label=device_id or user_id,
                        source=source,
                        sample_count=len(sample_rows),
                        version_id=version_id,
                    ).consume()
                    if sample_rows:
                        session.run(
                            self._q(
                                """
                                MATCH (group:VoiceprintGroup {group_key: $group_key})
                                MATCH (version:VoiceprintVersion {version_id: $version_id})
                                UNWIND $samples AS sample
                                CREATE (voice_sample:VoiceprintSample {
                                    sample_id: sample.sample_id,
                                    user_id: $user_id,
                                    group_key: $group_key,
                                    device_id: $device_id,
                                    version_id: $version_id,
                                    sha256: sample.sha256,
                                    path: sample.path,
                                    source: sample.source,
                                    sample_rate: sample.sample_rate,
                                    duration_seconds: sample.duration_seconds,
                                    energy: sample.energy,
                                    embedding: sample.embedding,
                                    added_ts_ms: sample.added_ts_ms,
                                    created_at: datetime()
                                })
                                MERGE (group)-[:HAS_SAMPLE]->(voice_sample)
                                MERGE (version)-[:HAS_SAMPLE]->(voice_sample)
                                """,
                            ),
                            user_id=user_id,
                            group_key=group_key,
                            device_id=device_id or "",
                            version_id=version_id,
                            samples=[
                                {
                                    "sample_id": uuid.uuid4().hex,
                                    "sha256": sample.get("sha256", ""),
                                    "path": sample.get("path", ""),
                                    "source": sample.get("source", source),
                                    "sample_rate": sample.get("sample_rate"),
                                    "duration_seconds": sample.get("duration_seconds"),
                                    "energy": sample.get("energy"),
                                    "embedding": sample.get("embedding"),
                                    "added_ts_ms": sample.get("added_ts_ms"),
                                }
                                for sample in sample_rows
                            ],
                        ).consume()
                    session.run(
                        self._q(
                            """
                            MATCH (group:VoiceprintGroup {group_key: $group_key})
                            CREATE (version:VoiceprintVersion {
                                version_id: $version_id
                            })
                            CREATE (group)-[:HAS_VERSION]->(version)
                            SET version.active = true
                            """,
                        ),
                        group_key=group_key,
                        version_id=version_id,
                    ).consume()
                    session.run(
                        self._q(
                            """
                            MATCH (group:VoiceprintGroup {group_key: $group_key})
                            MATCH (version:VoiceprintVersion {version_id: $version_id})
                            SET version.user_id = $user_id,
                                version.group_key = $group_key,
                                version.scope = $scope,
                                version.device_id = $device_id,
                                version.embedding = $embedding,
                                version.threshold = $threshold,
                                version.sample_count = $sample_count,
                                version.samples_json = $samples_json,
                                version.append = $append,
                                version.lineage_mode = $lineage_mode,
                                version.source = $source,
                                version.capture_id = $capture_id,
                                version.session_id = $session_id,
                                version.created_at = datetime(),
                                version.active = true
                            """,
                        ),
                        group_key=group_key,
                        version_id=version_id,
                        user_id=user_id,
                        scope=scope,
                        device_id=device_id or "",
                        embedding=list(embedding_mean),
                        threshold=threshold,
                        sample_count=len(sample_rows),
                        samples_json=json.dumps(samples, ensure_ascii=False),
                        append=append,
                        lineage_mode=lineage_mode,
                        source=source,
                        capture_id=capture_id or "",
                        session_id=session_id or "",
                    ).consume()
                    if current_version_id:
                        session.run(
                            self._q(
                                """
                                MATCH (group:VoiceprintGroup {group_key: $group_key})-[rel:ACTIVE_VERSION]->(prev:VoiceprintVersion {version_id: $prev_version_id})
                                DELETE rel
                                WITH prev
                                MATCH (version:VoiceprintVersion {version_id: $version_id})
                                MERGE (version)-[:DERIVED_FROM]->(prev)
                                SET prev.active = false,
                                    prev.superseded_at = datetime()
                                """,
                            ),
                            group_key=group_key,
                            prev_version_id=current_version_id,
                            version_id=version_id,
                        ).consume()
                    session.run(
                        self._q(
                            """
                            MATCH (group:VoiceprintGroup {group_key: $group_key})
                            MATCH (version:VoiceprintVersion {version_id: $version_id})
                            MERGE (group)-[:ACTIVE_VERSION]->(version)
                            SET group.active_version_id = $version_id,
                                group.updated_at = datetime(),
                                version.active = true
                            """,
                        ),
                        group_key=group_key,
                        version_id=version_id,
                    ).consume()
            finally:
                driver.close()

        self._run("write", _work, label="save voiceprint")
        record = {
            "user_id": user_id,
            "group_key": group_key,
            "scope": scope,
            "device_id": device_id,
            "version_id": version_id,
            "embedding": list(embedding_mean),
            "samples": samples,
            "threshold": threshold,
            "sample_count": len(sample_rows),
            "source": source,
            "append": append,
            "lineage_mode": lineage_mode,
            "active": True,
            "captured_in_graph": True,
        }
        if device_id is None:
            try:
                record["speaker_linkage"] = self.link_identity_to_global_speakers(
                    user_id, embedding_mean, match_threshold=threshold
                )
            except Exception as exc:
                record["speaker_linkage"] = {"linked": False, "error": f"{type(exc).__name__}: {exc}"}
        else:
            # Device-scope enrollments must also keep the owner's global Speaker
            # node current, otherwise the identity's speaker embedding is only
            # ever seeded from the first identity-scope enrollment.
            try:
                identity_record = self.get_active_record(user_id)
                identity_embedding = (identity_record or {}).get("embedding") or []
                if identity_embedding:
                    record["speaker_linkage"] = self.link_identity_to_global_speakers(
                        user_id, identity_embedding, match_threshold=threshold
                    )
                else:
                    record["speaker_linkage"] = self.link_identity_to_global_speakers(
                        user_id, embedding_mean, match_threshold=threshold
                    )
            except Exception as exc:
                record["speaker_linkage"] = {"linked": False, "error": f"{type(exc).__name__}: {exc}"}
        return record

    def link_identity_to_global_speakers(
        self,
        user_id: str,
        embedding: Sequence[float],
        *,
        match_threshold: float = 0.85,
    ) -> dict[str, Any]:
        """Resolve the owner's trained embedding into the global Speaker pool.

        If a global Speaker already carries an embedding that is a strong match
        (>= match_threshold), we cross-link the VoiceIdentity to that Speaker.
        Otherwise we ensure the owner has their own Speaker node (seeded with the
        embedding) and link to it. Either way the trained embedding becomes part
        of the global speaker graph so future diarization/linkage can find it.
        """
        import os

        if os.getenv("SOPHIA_GLOBAL_SPEAKER_LINK_ENABLED", "true").lower() not in {
            "1",
            "true",
            "yes",
            "on",
        }:
            return {"linked": False, "enabled": False, "reason": "disabled"}
        try:
            match_threshold = float(os.getenv("SOPHIA_GLOBAL_SPEAKER_LINK_THRESHOLD", str(match_threshold)))
        except (TypeError, ValueError):
            pass

        def _work() -> None:
            driver = self._driver()
            try:
                with driver.session(database=self.database) as session:
                    best_row = None
                    try:
                        rows = [
                            dict(row)
                            for row in session.run(
                                """
                                CALL db.index.vector.queryNodes('speaker_embedding_idx', 5, $embedding) YIELD node, score
                                WHERE node:Speaker
                                RETURN node.user_id AS speaker_user_id, score AS score
                                ORDER BY score DESC LIMIT 1
                                """,
                                embedding=list(embedding),
                            )
                        ]
                        if rows:
                            best_row = rows[0]
                    except Exception:
                        best_row = None

                    best_score = float(best_row["score"]) if best_row else 0.0
                    if best_row and str(best_row.get("speaker_user_id")) != str(user_id) and best_score >= match_threshold:
                        # Exclusive absorption guard: only cross-link the owner to a
                        # *foreign* Speaker when the match is clearly better than the
                        # owner's own embedding (never absorb a near-threshold foreign
                        # match that could mis-unify the owner's identity).
                        embed = np.asarray(embedding, dtype=float)
                        norm = float(np.linalg.norm(embed))
                        if norm:
                            embed = embed / norm
                        owner_rows = [
                            dict(r)
                            for r in session.run(
                                """
                                CALL db.index.vector.queryNodes('speaker_embedding_idx', 1, $embedding) YIELD node, score
                                WHERE node:Speaker AND toLower(node.user_id) = toLower($user_id)
                                RETURN score AS score
                                LIMIT 1
                                """,
                                embedding=list(embedding),
                                user_id=user_id,
                            )
                        ]
                        self_score = float(owner_rows[0]["score"]) if owner_rows else 0.0
                        if self_score >= best_score:
                            method = "embedding_match_existing_owner"
                            session.run(
                                self._q(
                                    """
                                    MERGE (speaker:Speaker {user_id: $user_id})
                                      ON CREATE SET speaker.name = $user_id, speaker.created_at = datetime()
                                    SET speaker.embedding = $embedding,
                                        speaker.is_owner_voiceprint = true,
                                        speaker.updated_at = datetime()
                                    WITH speaker
                                    MERGE (identity:VoiceIdentity {user_id: $user_id})
                                    MERGE (identity)-[r:IS_SPEAKER]->(speaker)
                                    SET r.score = 1.0, r.method = $method, r.linked_at = datetime()
                                    """,
                                ),
                                user_id=user_id,
                                embedding=list(embedding),
                                method=method,
                            ).consume()
                            global_link = link_global_speaker_by_label(session, user_id, embedding, policy=self.policy)
                            result = {
                                "linked": True,
                                "enabled": True,
                                "created": True,
                                "matched_speaker_user_id": user_id,
                                "score": 1.0,
                                "method": method,
                            }
                            if global_link:
                                result["global_speaker"] = global_link
                            return result

                        speaker_user_id = str(best_row["speaker_user_id"])
                        session.run(
                            self._q(
                                """
                                MERGE (identity:VoiceIdentity {user_id: $user_id})
                                MERGE (speaker:Speaker {user_id: $speaker_user_id})
                                  ON CREATE SET speaker.name = $speaker_user_id, speaker.created_at = datetime()
                                SET speaker.embedding = $embedding, speaker.last_matched_at = datetime()
                                MERGE (identity)-[r:IS_SPEAKER]->(speaker)
                                SET r.score = $score, r.method = 'embedding_match', r.linked_at = datetime()
                                """,
                            ),
                            user_id=user_id,
                            speaker_user_id=speaker_user_id,
                            embedding=list(embedding),
                            score=best_score,
                        ).consume()
                        global_link = link_global_speaker_by_label(session, user_id, embedding, policy=self.policy)
                        result = {
                            "linked": True,
                            "enabled": True,
                            "created": False,
                            "matched_speaker_user_id": speaker_user_id,
                            "score": best_score,
                            "method": "embedding_match",
                        }
                        if global_link:
                            result["global_speaker"] = global_link
                        return result

                    method = "owner_voiceprint_created"
                    if best_row and str(best_row.get("speaker_user_id")) == str(user_id):
                        method = "embedding_match_existing_owner"
                    session.run(
                        self._q(
                            """
                            MERGE (speaker:Speaker {user_id: $user_id})
                              ON CREATE SET speaker.name = $user_id, speaker.created_at = datetime()
                            SET speaker.embedding = $embedding,
                                speaker.is_owner_voiceprint = true,
                                speaker.updated_at = datetime()
                            WITH speaker
                            MERGE (identity:VoiceIdentity {user_id: $user_id})
                            MERGE (identity)-[r:IS_SPEAKER]->(speaker)
                            SET r.score = 1.0, r.method = $method, r.linked_at = datetime()
                            """,
                        ),
                        user_id=user_id,
                        embedding=list(embedding),
                        method=method,
                    ).consume()
                    global_link = link_global_speaker_by_label(session, user_id, embedding, policy=self.policy)
                    result = {
                        "linked": True,
                        "enabled": True,
                        "created": True,
                        "matched_speaker_user_id": user_id,
                        "score": 1.0,
                        "method": method,
                    }
                    if global_link:
                        result["global_speaker"] = global_link
                    return result
            finally:
                driver.close()

        return self._run("write", _work, label="link global speakers")

    def get_identity_linkage(self, user_id: str) -> list[dict[str, Any]]:
        query = """
        MATCH (identity:VoiceIdentity {user_id: $user_id})-[r:IS_SPEAKER]->(speaker:Speaker)
        RETURN speaker.user_id AS speaker_user_id,
               speaker.name AS speaker_name,
               coalesce(speaker.is_owner_voiceprint, false) AS is_owner,
               r.score AS score,
               r.method AS method,
               r.linked_at AS linked_at
        ORDER BY r.score DESC
        """
        return [
            {**dict(row), "linked_at": _neo4j_json(row.get("linked_at"))}
            for row in self._query_all(query, user_id=user_id)
        ]

    def backfill_global_speaker_embeddings(self, match_threshold: float | None = None) -> dict[str, Any]:
        """Re-run global-speaker linking for every enrolled identity.

        Use this to (re)populate the ``speaker_embedding_idx`` and bridge owner
        voiceprints to global ``Speaker``/``GlobalSpeaker`` nodes after a fresh
        database, a schema change, or enabling global linkage. Identity-scope
        voiceprints are linked; device-scope voiceprints are folded into the
        identity's speaker node automatically during enroll, so we only need the
        identity embeddings here.
        """
        if match_threshold is None:
            match_threshold = 0.85
        summary: dict[str, Any] = {"users": [], "linked": 0, "skipped": 0, "errors": 0}
        for user_id in self.list_user_ids():
            try:
                record = self.get_active_record(user_id)
                embedding = (record or {}).get("embedding") or []
                if not embedding:
                    summary["skipped"] += 1
                    summary["users"].append({"user_id": user_id, "status": "no_embedding"})
                    continue
                linkage = self.link_identity_to_global_speakers(user_id, embedding, match_threshold=match_threshold)
                if linkage.get("linked"):
                    summary["linked"] += 1
                else:
                    summary["skipped"] += 1
                summary["users"].append({"user_id": user_id, "status": "ok", "linkage": linkage})
            except Exception as exc:
                summary["errors"] += 1
                summary["users"].append({"user_id": user_id, "status": "error", "error": f"{type(exc).__name__}: {exc}"})
        return summary

    def get_active_records(self, user_id: str) -> list[dict[str, Any]]:
        query = """
        MATCH (identity:VoiceIdentity {user_id: $user_id})-[:HAS_GROUP]->(group:VoiceprintGroup)
        WHERE coalesce(group.deleted, false) = false
        OPTIONAL MATCH (group)-[:ACTIVE_VERSION]->(version:VoiceprintVersion)
        WHERE version.version_id IS NOT NULL AND coalesce(version.active, true) = true
        RETURN
            group.group_key AS group_key,
            group.scope AS scope,
            group.device_id AS device_id,
            version.version_id AS version_id,
            version.embedding AS embedding,
            version.samples_json AS samples_json,
            version.threshold AS threshold,
            version.sample_count AS sample_count,
            version.source AS source,
            version.append AS append,
            version.lineage_mode AS lineage_mode,
            version.active AS active,
            version.created_at AS created_at
        ORDER BY CASE WHEN group.scope = 'identity' THEN 0 ELSE 1 END, group.device_id
        """
        records = self._query_all(query, user_id=user_id)
        for record in records:
            record["user_id"] = user_id
            record["created_at"] = _neo4j_json(record.get("created_at"))
        return records

    def get_historical_candidates(self, user_id: str) -> list[dict[str, Any]]:
        query = """
        MATCH (identity:VoiceIdentity {user_id: $user_id})-[:HAS_GROUP]->(group:VoiceprintGroup)
        WHERE coalesce(group.deleted, false) = false
        MATCH (group)-[:HAS_VERSION]->(version:VoiceprintVersion)
        RETURN
            group.group_key AS group_key,
            group.scope AS scope,
            group.device_id AS device_id,
            version.version_id AS version_id,
            version.embedding AS embedding,
            version.samples_json AS samples_json,
            version.threshold AS threshold,
            version.sample_count AS sample_count,
            version.source AS source,
            version.append AS append,
            version.lineage_mode AS lineage_mode,
            version.active AS active,
            version.created_at AS created_at
        ORDER BY CASE WHEN coalesce(version.active, true) = true THEN 0 ELSE 1 END, version.created_at DESC
        """
        records = self._query_all(query, user_id=user_id)
        candidates: list[dict[str, Any]] = []
        for record in records:
            samples = self._parse_samples_json(record.get("samples_json"))
            base = dict(record)
            base["user_id"] = user_id
            base["candidate_id"] = f"version:{record['version_id']}"
            base["candidate_type"] = "version"
            candidates.append(base)
            for idx, sample in enumerate(samples.get("samples") or []):
                embedding = sample.get("embedding")
                if not isinstance(embedding, list) or not embedding:
                    continue
                sample_id = str(sample.get("sample_id") or sample.get("sha256") or f"{record['version_id']}:{idx}")
                candidates.append(
                    {
                        "user_id": user_id,
                        "group_key": record.get("group_key"),
                        "scope": record.get("scope"),
                        "device_id": record.get("device_id") or None,
                        "version_id": record.get("version_id"),
                        "candidate_id": f"sample:{record['version_id']}:{sample_id}",
                        "candidate_type": "sample",
                        "sample_id": sample_id,
                        "sample_sha256": sample.get("sha256"),
                        "sample_path": sample.get("path"),
                        "sample_source": sample.get("source") or record.get("source"),
                        "sample_rate": sample.get("sample_rate"),
                        "duration_seconds": sample.get("duration_seconds"),
                        "energy": sample.get("energy"),
                        "embedding": list(embedding),
                        "threshold": record.get("threshold"),
                        "sample_count": record.get("sample_count"),
                        "source": record.get("source"),
                        "append": record.get("append"),
                        "lineage_mode": record.get("lineage_mode"),
                        "active": bool(record.get("active", True)),
                        "created_at": record.get("created_at"),
                    }
                )
        return candidates

    def search_candidates(self, user_id: str, embedding: Sequence[float], top_k: int = 5) -> list[dict[str, Any]]:
        try:
            results = self._search_vector_candidates(user_id=user_id, embedding=embedding, top_k=top_k)
            if results:
                return results
        except Exception:
            pass
        historical = self.get_historical_candidates(user_id)
        scored: list[dict[str, Any]] = []
        embedding_array = list(embedding)
        if not embedding_array:
            return historical[:top_k]
        for row in historical:
            stored = row.get("embedding") or []
            if len(stored) != len(embedding_array):
                continue
            try:
                import numpy as np

                query = np.array(embedding_array, dtype=float)
                stored_vec = np.array(stored, dtype=float)
                denom = float(np.linalg.norm(query) * np.linalg.norm(stored_vec))
                score = float(np.dot(query, stored_vec) / denom) if denom else 0.0
            except Exception:
                continue
            candidate = dict(row)
            candidate["score"] = score
            candidate["candidate_id"] = candidate.get("candidate_id") or self._candidate_id_from_row(candidate)
            scored.append(candidate)
        scored.sort(key=lambda row: float(row.get("score") or 0.0), reverse=True)
        return scored[:top_k]

    def get_active_record(self, user_id: str) -> dict[str, Any] | None:
        records = self.get_active_records(user_id)
        for record in records:
            if record.get("scope") == "identity":
                return record
        return records[0] if records else None

    def get_device_record(self, user_id: str, device_id: str) -> dict[str, Any] | None:
        for record in self.get_active_records(user_id):
            if record.get("scope") == "device" and (record.get("device_id") or "") == device_id:
                return record
        return None

    def list_user_ids(self) -> list[str]:
        query = """
        MATCH (identity:VoiceIdentity)
        RETURN DISTINCT identity.user_id AS user_id
        ORDER BY identity.user_id
        """
        return [str(row["user_id"]) for row in self._query_all(query) if row.get("user_id")]

    def delete_device_voiceprint(self, user_id: str, device_id: str) -> bool:
        group_key = self._group_key(user_id, device_id)
        query = """
        MATCH (group:VoiceprintGroup {group_key: $group_key, user_id: $user_id})
        OPTIONAL MATCH (group)-[active_rel:ACTIVE_VERSION]->(version:VoiceprintVersion)
        DELETE active_rel
        SET group.deleted = true,
            group.deleted_at = datetime(),
            group.updated_at = datetime()
        WITH group, version
        FOREACH (_ IN CASE WHEN version IS NULL THEN [] ELSE [1] END |
          SET version.active = false,
              version.deleted = true,
              version.deleted_at = datetime()
        )
        RETURN group.group_key AS group_key
        """
        def _work() -> None:
            driver = self._driver()
            try:
                with driver.session(database=self.database) as session:
                    return session.run(
                        graph_query(query, policy=self.policy), group_key=group_key, user_id=user_id
                    ).single() is not None
            finally:
                driver.close()

        return bool(self._run("write", _work, label="delete device voiceprint"))
