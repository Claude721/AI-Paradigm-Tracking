"""技术范式、证据与跨周交付状态的 SQLite 存储。"""

from __future__ import annotations

import hashlib
import copy
import json
import logging
import re
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path

import config
from database import origin_state
from paradigms.landscape import load_landscape
from paradigms.models import (
    EvidenceType,
    ORIGIN_EVIDENCE_TYPES,
    ParadigmCandidate,
    TechnicalEvidence,
    candidate_from_dict,
    scrub_ephemeral_evidence,
    technical_evidence_from_dict,
)
from paradigms.researcher_identity import merge_researcher_profiles
from paradigms.mechanism_links import active_hints, index_tokens, mechanism_match, split_key
from paradigms.completion import ResearchNotCompleteError, require_completed_research
from paradigms.report_paper_history import (
    adds_weekly_event, carry_paper_support, mixed_report_route,
)

logger = logging.getLogger(__name__)

DEEP_SYNTHESIS_CHECKPOINT_VERSION = 3
DEEP_TRAJECTORY_CHECKPOINT_VERSION = 2
DEEP_SYNTHESIS_CHECKPOINT_MAX_AGE = timedelta(hours=48)


@dataclass
class ReportOutboxJob:
    delivery_key: str
    report_date: str
    report_name: str
    status: str
    candidates: list[ParadigmCandidate]
    stats: dict
    report_content: str = ""
    attempt_count: int = 0
    render_attempt_count: int = 0
    last_error: str = ""
    failure_kind: str = ""
    quarantined_at: str = ""


@dataclass
class EvidenceCheckpointResult:
    """Result of a loss-contained evidence persistence checkpoint."""

    accepted: list[TechnicalEvidence]
    rejected_count: int = 0
    rejection_sources: dict[str, int] = field(default_factory=dict)
    stale_revision_count: int = 0

    @property
    def written_count(self) -> int:
        return len(self.accepted)


class RouteHistoryIndex:
    """Run-local matching view, updated only after an origin transaction commits.

    Include ordered mechanism phrases, comparison terms and work identity.
    A posting is a retrieval hint, never a source association receipt.
    """

    def __init__(self, historical: list[tuple[str, ParadigmCandidate]], *, mechanism_history=None):
        self.mechanism_history = mechanism_history
        self._routes: dict[str, ParadigmCandidate] = {}
        self._postings: dict[str, set[str]] = {}
        self._tokens: dict[str, set[str]] = {}
        self._origins: dict[str, set[str]] = {}
        self._origin_tokens: dict[str, set[str]] = {}
        self._order: dict[str, int] = {}
        for key, candidate in historical:
            self.upsert(candidate, key=key)

    def contains(self, key: str) -> bool:
        return key in self._routes

    def get(self, key: str) -> ParadigmCandidate | None:
        return self._routes.get(key)

    def relevant(self, candidate: ParadigmCandidate) -> list[tuple[str, ParadigmCandidate]]:
        counts: dict[str, int] = {}
        for token in _candidate_route_tokens(candidate) | index_tokens(candidate):
            for key in self._postings.get(token, ()):
                counts[key] = counts.get(key, 0) + 1
        origin_matches = set().union(*(self._origins.get(identity, set())
                                     for identity in _ordinary_origin_ids(candidate)))
        keys = sorted(
            {key for key, count in counts.items() if count >= 2} | origin_matches,
            key=self._order.__getitem__,
        )
        return [(key, self._routes[key]) for key in keys]

    def upsert(self, candidate: ParadigmCandidate, *, key: str | None = None) -> None:
        route_key = key or candidate.key
        for identity in self._origin_tokens.get(route_key, ()):
            self._origins.get(identity, set()).discard(route_key)
        for token in self._tokens.get(route_key, ()):
            posting = self._postings[token]
            posting.discard(route_key)
            if not posting:
                del self._postings[token]
        if candidate.status == "rejected":
            self._routes.pop(route_key, None)
            self._tokens.pop(route_key, None)
            self._origin_tokens.pop(route_key, None)
            return
        tokens = _candidate_route_tokens(candidate) | index_tokens(candidate)
        if route_key not in self._order:
            self._order[route_key] = len(self._order)
        self._routes[route_key] = candidate
        self._tokens[route_key] = tokens
        for token in tokens:
            self._postings.setdefault(token, set()).add(route_key)
        origins = _ordinary_origin_ids(candidate)
        self._origin_tokens[route_key] = origins
        for identity in origins:
            self._origins.setdefault(identity, set()).add(route_key)


class ParadigmStore:
    def __init__(self, db_path: Path | str | None = None):
        self.db_path = Path(db_path) if db_path else config.PARADIGM_DB_PATH
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._transaction_context = threading.local()
        self._init_db()
        from database.research_campaign import CampaignStore
        self.campaigns = CampaignStore(self)
        from database.provider_budget import ProviderBudgetStore
        self.provider_budgets = ProviderBudgetStore(self)

    @contextmanager
    def _connect(self):
        active = getattr(self._transaction_context, "connection", None)
        if active is not None:
            yield active
            return
        connection = sqlite3.connect(self.db_path, timeout=30)
        connection.execute("PRAGMA busy_timeout=30000")
        try:
            yield connection
            connection.commit()
        finally:
            connection.close()

    @contextmanager
    def transaction(self):
        """Nest store operations into one atomic, version-checked checkpoint."""
        if getattr(self._transaction_context, "connection", None) is not None:
            yield
            return
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self._transaction_context.connection = conn
            try:
                yield
            finally:
                self._transaction_context.connection = None

    def _init_db(self) -> None:
        # Serialize schema inspection and every migration on the database,
        # including cold starts from independent processes. executescript()
        # would implicitly commit and release this lock between migrations.
        with self.transaction(), self._connect() as conn:
            for statement in (
                """CREATE TABLE IF NOT EXISTS work_reviews (
                    campaign TEXT NOT NULL, fingerprint TEXT NOT NULL, revision TEXT NOT NULL,
                    reviewed TEXT NOT NULL, outcome TEXT NOT NULL, author_id TEXT NOT NULL,
                    work_id TEXT NOT NULL, domains TEXT NOT NULL, receipt TEXT NOT NULL,
                    PRIMARY KEY(campaign, fingerprint))""",
                "CREATE INDEX IF NOT EXISTS work_review_rotation ON work_reviews(fingerprint,reviewed)",
                """
                CREATE TABLE IF NOT EXISTS evidence_state (
                    fingerprint TEXT PRIMARY KEY,
                    content_signature TEXT NOT NULL,
                    source TEXT NOT NULL,
                    evidence_type TEXT NOT NULL,
                    url TEXT,
                    payload_json TEXT NOT NULL,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    last_analyzed_at TEXT
                );
                """,
                """
                CREATE TABLE IF NOT EXISTS paradigms (
                    paradigm_key TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    total_score REAL NOT NULL,
                    payload_json TEXT NOT NULL,
                    first_seen_at TEXT NOT NULL,
                    last_seen_at TEXT NOT NULL,
                    last_refresh_attempt_at TEXT,
                    last_reported_signature TEXT,
                    last_reported_at TEXT
                );
                """,
                """
                CREATE TABLE IF NOT EXISTS report_deliveries (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    paradigm_key TEXT NOT NULL,
                    report_signature TEXT NOT NULL,
                    report_path TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    delivered_at TEXT NOT NULL,
                    report_kind TEXT NOT NULL,
                    delivery_key TEXT NOT NULL DEFAULT '',
                    UNIQUE(paradigm_key, report_signature)
                );
                """,
                """
                CREATE TABLE IF NOT EXISTS report_outbox (
                    delivery_key TEXT PRIMARY KEY,
                    report_date TEXT NOT NULL,
                    report_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    candidate_payload_json TEXT NOT NULL,
                    stats_json TEXT NOT NULL,
                    report_content TEXT NOT NULL DEFAULT '',
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    render_attempt_count INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT NOT NULL DEFAULT '',
                    failure_kind TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    delivered_at TEXT,
                    quarantined_at TEXT
                );
                """,
                """
                CREATE TABLE IF NOT EXISTS report_render_fragments (
                    delivery_key TEXT NOT NULL,
                    fragment_key TEXT NOT NULL,
                    content TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(delivery_key, fragment_key)
                );
                """,
                """
                CREATE TABLE IF NOT EXISTS paradigm_evidence (
                    paradigm_key TEXT NOT NULL,
                    fingerprint TEXT NOT NULL,
                    first_linked_at TEXT NOT NULL,
                    PRIMARY KEY(paradigm_key, fingerprint)
                );
                """,
                """
                CREATE TABLE IF NOT EXISTS radar_meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_evidence_last_seen
                    ON evidence_state(last_seen_at DESC);
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_paradigm_score
                    ON paradigms(total_score DESC);
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_report_outbox_status
                    ON report_outbox(status, created_at);
                """,
                """
                CREATE INDEX IF NOT EXISTS idx_report_fragments_delivery
                    ON report_render_fragments(delivery_key);
                """
            ):
                conn.execute(statement)
            # Version 3 adds a delivery identifier to legacy delivery rows.
            # CREATE TABLE IF NOT EXISTS does not add columns to an existing table.
            delivery_columns = {
                str(row[1])
                for row in conn.execute("PRAGMA table_info(report_deliveries)")
            }
            if "delivery_key" not in delivery_columns:
                conn.execute(
                    "ALTER TABLE report_deliveries "
                    "ADD COLUMN delivery_key TEXT NOT NULL DEFAULT ''"
                )
            paradigm_columns = {
                str(row[1])
                for row in conn.execute("PRAGMA table_info(paradigms)")
            }
            if "last_refresh_attempt_at" not in paradigm_columns:
                conn.execute(
                    "ALTER TABLE paradigms ADD COLUMN last_refresh_attempt_at TEXT"
                )
            outbox_columns = {
                str(row[1])
                for row in conn.execute("PRAGMA table_info(report_outbox)")
            }
            if "render_attempt_count" not in outbox_columns:
                conn.execute(
                    "ALTER TABLE report_outbox ADD COLUMN "
                    "render_attempt_count INTEGER NOT NULL DEFAULT 0"
                )
            if "failure_kind" not in outbox_columns:
                conn.execute(
                    "ALTER TABLE report_outbox ADD COLUMN "
                    "failure_kind TEXT NOT NULL DEFAULT ''"
                )
            if "quarantined_at" not in outbox_columns:
                conn.execute(
                    "ALTER TABLE report_outbox ADD COLUMN quarantined_at TEXT"
                )
            origin_state.initialize(conn)
            from database.research_campaign import initialize as initialize_campaigns
            initialize_campaigns(conn)
            from database.provider_budget import initialize as initialize_budgets
            initialize_budgets(conn)

    def is_bootstrap_required(self) -> bool:
        """空状态或覆盖地图升级时使用较长发现窗口。"""
        current_landscape = str(load_landscape()["version"])
        with self._connect() as conn:
            evidence = conn.execute(
                """
                SELECT 1 FROM evidence_state
                WHERE evidence_type IN (
                    'primary_paper', 'technical_blog',
                    'concept_essay', 'original_implementation'
                )
                LIMIT 1
                """
            ).fetchone()
            paradigm = conn.execute("SELECT 1 FROM paradigms LIMIT 1").fetchone()
            landscape = conn.execute(
                "SELECT value FROM radar_meta WHERE key='frontier_landscape_version'"
            ).fetchone()
        return (
            (evidence is None and paradigm is None)
            or landscape is None
            or str(landscape[0]) != current_landscape
        )

    def work_queue_snapshot(self, *, reference_time: datetime) -> dict[str, int]:
        """Count durable unfinished work without deserializing the backlog."""
        with self._connect() as conn:
            origins = conn.execute(
                """
                SELECT COUNT(*), MIN(first_seen_at) FROM evidence_state
                WHERE last_analyzed_at IS NULL
                  AND evidence_type IN (
                      'primary_paper', 'technical_blog',
                      'concept_essay', 'original_implementation'
                  )
                """
            ).fetchone()
            deep = conn.execute(
                """
                SELECT COUNT(*), MIN(first_seen_at) FROM paradigms
                WHERE status='pending_deep'
                """
            ).fetchone()

        def age_days(value: str | None) -> int:
            if not value:
                return 0
            try:
                seen = datetime.fromisoformat(value.replace("Z", "+00:00"))
                if seen.tzinfo is None:
                    seen = seen.replace(tzinfo=timezone.utc)
                return max(int((reference_time - seen).total_seconds() // 86400), 0)
            except ValueError:
                return 0

        origin_count, origin_oldest = origins
        deep_count, deep_oldest = deep
        return {
            "pending_origin_count": int(origin_count),
            "pending_deep_count": int(deep_count),
            "pending_total_count": int(origin_count + deep_count),
            "oldest_pending_age_days": max(
                age_days(origin_oldest), age_days(deep_oldest)
            ),
        }

    def mark_landscape_version(self, version: str = "") -> None:
        """只在本轮完整研究成功后登记覆盖基线版本。"""
        value = version or str(load_landscape()["version"])
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO radar_meta (key, value, updated_at)
                VALUES ('frontier_landscape_version', ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value=excluded.value,
                    updated_at=excluded.updated_at
                """,
                (value, now),
            )

    def completed_origin_revisions(self, origins):
        """Preview only exact source-version hits before spending a selection slot."""
        revisions = {}
        keys = sorted({item.fingerprint for item in origins})
        with self._connect() as conn:
            for offset in range(0, len(keys), 400):
                chunk = keys[offset:offset + 400]
                marks = ",".join("?" for _ in chunk)
                revisions.update(conn.execute(f"""SELECT e.fingerprint,o.source_signature
                    FROM evidence_state e JOIN origin_research_state o USING(fingerprint)
                    WHERE e.last_analyzed_at IS NOT NULL AND e.fingerprint IN ({marks})""", chunk))
        return revisions

    def plan_origins(
        self, origins: list[TechnicalEvidence]
    ) -> tuple[list[TechnicalEvidence], dict[str, int]]:
        """只让新论文或正文实质变化的论文再次进入 LLM。"""
        if not origins:
            return [], {"new": 0, "changed": 0, "unchanged_skip": 0}
        fingerprints = [item.fingerprint for item in origins]
        placeholders = ",".join("?" for _ in fingerprints)
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT fingerprint, content_signature, last_analyzed_at, payload_json "
                f"FROM evidence_state "
                f"WHERE fingerprint IN ({placeholders})",
                fingerprints,
            ).fetchall()
        existing = {
            fingerprint: (signature, last_analyzed_at, payload_json)
            for fingerprint, signature, last_analyzed_at, payload_json in rows
        }
        with self._connect() as conn:
            source_states = {item.fingerprint: origin_state.read(conn, item.fingerprint) for item in origins}
        selected = []
        stats = {"new": 0, "changed": 0, "unchanged_skip": 0}
        for item in origins:
            signature = _content_signature(item)
            previous = existing.get(item.fingerprint)
            source_state = source_states.get(item.fingerprint)
            unchanged = bool(previous and (
                origin_state.same_source(item, source_state) if source_state else previous[0] == signature
            ))
            item.source_revision = source_state[0] if unchanged and source_state else ""
            if previous is None:
                selected.append(item)
                stats["new"] += 1
            elif previous[1] is None:
                if unchanged:
                    if source_state:
                        origin_state.apply_checkpoint(item, json.loads(source_state[2]))
                    else:
                        _restore_execution_metadata(item, previous[2])
                selected.append(item)
                stats["new"] += 1
            elif not unchanged:
                selected.append(item)
                stats["changed"] += 1
            else:
                stats["unchanged_skip"] += 1
        return selected, stats

    def observe_origins(self, origins):
        """Register all fresh source snapshots, returning only work needing analysis."""
        valid = []
        rejected_sources: dict[str, int] = {}
        for item in origins:
            try:
                canonical = technical_evidence_from_dict(item.to_dict())
                json.dumps(canonical.to_dict())
                canonical.fingerprint
                valid.append(canonical)
            except (AttributeError, TypeError, ValueError, OverflowError):
                source = re.sub(r"[^A-Za-z0-9_.:-]+", "_", str(getattr(item, "source", "unknown")))[:64]
                rejected_sources[source] = rejected_sources.get(source, 0) + 1
        with self.transaction():
            # A new dated propagation event can reopen an unlinked, previously
            # screened origin without pretending that the source changed.
            with self._connect() as conn:
                recall_stale = 0
                current = []
                for item in valid:
                    recall = item.raw.get("event_recall_key", "")
                    if not isinstance(recall, str) or not re.fullmatch(r"[0-9a-f]{64}", recall):
                        current.append(item)
                        continue
                    state = origin_state.read(conn, item.fingerprint)
                    if item.source_revision and (state is None or item.source_revision != state[0]):
                        recall_stale += 1
                        continue  # A stored recall is not a fresh network observation.
                    current.append(item)
                    previous = conn.execute("SELECT payload_json FROM evidence_state WHERE fingerprint=? AND content_signature=?",
                                            (item.fingerprint, _content_signature(item))).fetchone()
                    if previous and json.loads(previous[0]).get("raw", {}).get("event_recall_key") != recall:
                        conn.execute("UPDATE evidence_state SET last_analyzed_at=NULL WHERE fingerprint=? AND content_signature=?",
                                     (item.fingerprint, _content_signature(item)))
                valid = current
            selected, stats = self.plan_origins(valid)
            selected_keys = {item.fingerprint for item in selected}
            checkpoint = self.mark_evidence(valid, source_observation=True)
            checkpoint.stale_revision_count += recall_stale
        for source, count in rejected_sources.items():
            checkpoint.rejection_sources[source] = checkpoint.rejection_sources.get(source, 0) + count
            checkpoint.rejected_count += count
        selected = [item for item in checkpoint.accepted if item.fingerprint in selected_keys]
        return selected, stats, checkpoint

    def mark_evidence(
        self, evidence: list[TechnicalEvidence], analyzed: bool = False,
        *, source_observation: bool = False, enrichment_only: bool = False,
    ) -> EvidenceCheckpointResult:
        """Validate every evidence object before opening the write transaction.

        One malformed external record must not poison the SQLite state or roll
        back healthy peers.  Nullable optional values are normalized by the
        domain model; remaining structural violations are excluded from this
        checkpoint and reported by source without logging external content.
        """

        accepted: list[TechnicalEvidence] = []
        prepared: list[tuple[TechnicalEvidence, str, str]] = []
        rejection_sources: dict[str, int] = {}
        for item in evidence:
            raw_source = getattr(item, "source", "")
            source = raw_source.strip() if isinstance(raw_source, str) else ""
            source = re.sub(r"[^A-Za-z0-9_.:-]+", "_", source)[:64] or "unknown"
            try:
                canonical = technical_evidence_from_dict(item.to_dict())
                scrub_ephemeral_evidence(canonical)
                payload = json.dumps(
                    canonical.to_dict(),
                    ensure_ascii=False,
                    sort_keys=True,
                )
                signature = _content_signature(canonical)
                # Compute the fingerprint before the transaction as well; a
                # malformed required scalar must not leave a partial batch.
                canonical.fingerprint
            except (AttributeError, TypeError, ValueError, OverflowError) as exc:
                rejection_sources[source] = rejection_sources.get(source, 0) + 1
                logger.error(
                    "证据持久化契约拒绝一条记录 source=%s error=%s",
                    source,
                    type(exc).__name__,
                )
                continue
            accepted.append(canonical)
            prepared.append((canonical, payload, signature))

        if source_observation and enrichment_only:
            raise ValueError("来源观察与研究增强必须分别提交")
        if analyzed and (source_observation or enrichment_only):
            raise ValueError("来源观察或研究增强不能提交原点完成标记")
        now = datetime.now(timezone.utc).isoformat()
        written = []
        stale_count = 0
        state_rejected = 0
        with self._connect() as conn:
            if not conn.in_transaction:
                conn.execute("BEGIN IMMEDIATE")
            for item, payload, signature in prepared:
                invalidates_analysis = False
                if item.evidence_type in ORIGIN_EVIDENCE_TYPES:
                    try:
                        resolved = origin_state.write(
                            conn, item, source_observation=source_observation,
                            enrichment_only=enrichment_only,
                        )
                    except (TypeError, ValueError, OverflowError):
                        source = re.sub(r"[^A-Za-z0-9_.:-]+", "_", item.source)[:64] or "unknown"
                        rejection_sources[source] = rejection_sources.get(source, 0) + 1
                        state_rejected += 1
                        continue
                    if resolved is None:
                        stale_count += 1
                        continue
                    item, signature, invalidates_analysis = resolved
                    payload = json.dumps(item.to_dict(), ensure_ascii=False, sort_keys=True)
                else:
                    previous = conn.execute("SELECT content_signature FROM evidence_state WHERE fingerprint=?", (item.fingerprint,)).fetchone()
                    invalidates_analysis = bool(previous and previous[0] != signature)
                analyzed_at = now if analyzed else None
                conn.execute(
                    """
                    INSERT INTO evidence_state (
                        fingerprint, content_signature, source, evidence_type,
                        url, payload_json, first_seen_at, last_seen_at, last_analyzed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(fingerprint) DO UPDATE SET
                        content_signature=excluded.content_signature,
                        source=excluded.source,
                        evidence_type=excluded.evidence_type,
                        url=excluded.url,
                        payload_json=excluded.payload_json,
                        last_seen_at=excluded.last_seen_at,
                        last_analyzed_at=CASE
                            WHEN excluded.last_analyzed_at IS NOT NULL
                                THEN excluded.last_analyzed_at
                            WHEN ?
                                THEN NULL
                            ELSE evidence_state.last_analyzed_at
                        END
                    """,
                    (
                        item.fingerprint,
                        signature,
                        item.source,
                        item.evidence_type.value,
                        item.url,
                        payload,
                        now,
                        now,
                        analyzed_at,
                        invalidates_analysis,
                    ),
                )
                written.append(item)
        return EvidenceCheckpointResult(
            accepted=written,
            rejected_count=len(evidence) - len(accepted) + state_rejected,
            rejection_sources=rejection_sources,
            stale_revision_count=stale_count,
        )

    def paper_history(self, before, registry):
        from database.research_campaign import paper_history
        with self._connect() as conn:
            return paper_history(conn, before, registry)

    def recent_queries(self, before, days):
        from database.research_campaign import recent_queries
        with self._connect() as conn:
            return recent_queries(conn, before, days)

    def work_memory(self, before):
        """Only earlier snapshots; a title/name is never a person identifier."""
        with self._connect() as conn:
            return self.read_work_memory(conn, before)

    @staticmethod
    def read_work_memory(conn, before):
        """Shared with offline replay; do not backfill fabricated review rows."""
        from paradigms.research_agenda import collaboration_keys, roster_hints, team_key, work_key, work_domains
        from paradigms.paper_author_gate import openalex_authorship, presentation_proof, team_proofs
        from sources.direction_signal_source import REGISTRY
        registry = json.loads(REGISTRY.read_text(encoding="utf-8"))
        from paradigms.evidence_association import countable_evidence
        visited, authors = {}, {}
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='work_reviews'").fetchone():
            rows = conn.execute("""SELECT fingerprint, revision, reviewed, author_id, work_id, domains,
                outcome, receipt FROM work_reviews WHERE julianday(reviewed) < julianday(?)
                ORDER BY julianday(reviewed)""", (before.isoformat(),))
            for fp, revision, reviewed, author, work, domains, outcome, receipt in rows:
                if outcome not in {"identity_wait", "opportunity_wait"}:
                    visited[(fp, revision)] = reviewed
                review = json.loads(receipt)
                keys = [author, *review.get("team_author_ids", []),
                        *review.get("collaboration_keys", []), review.get("roster_hint"), *review.get("roster_hints", [])]
                if work and any(keys):
                    for domain in json.loads(domains):
                        for key in keys:
                            if key:
                                authors.setdefault((key, domain), set()).add(work)
        # Pre-agenda archives: only trust a retained paper with a verifiable
        # work/person binding. Never reuse the free-text biography or a name.
        for (payload,) in conn.execute("SELECT payload_json FROM report_deliveries WHERE julianday(delivered_at) < julianday(?)",
                                      (before.isoformat(),)):
            try:
                snapshot = candidate_from_dict(json.loads(payload))
                for item in snapshot.evidence:
                    if (item.evidence_type != EvidenceType.PRIMARY_PAPER
                            or not countable_evidence(snapshot, item)):
                        continue
                    domains = work_domains(item, registry)
                    proof = openalex_authorship(item) or presentation_proof(item)
                    if not proof or not domains:
                        continue
                    members = list(team_proofs(item, proof))
                    pairs = [key for p in members for key in collaboration_keys(item, p)]
                    keys = [*(team_key(item, p) for p in members), *pairs]
                    if pairs:
                        keys.extend(h for p in members for h in roster_hints(item, p["author"]))
                    for domain in domains:
                        if isinstance(domain, str) and domain:
                            for key in filter(None, keys):
                                authors.setdefault((key, domain), set()).add(work_key(item))
            except (TypeError, ValueError, KeyError, AttributeError):
                logger.warning("历史交付元数据不完整，跳过该记录的团队回溯")
        return visited, authors

    @staticmethod
    def _watched_origins(conn, incoming, excluded, before, slots):
        """Share rotation slots between new peers and oldest unverified proposals."""
        from paradigms.paper_history import _existing_terms, watch_terms
        from paradigms.research_agenda import work_key
        from sources.direction_signal_source import REGISTRY
        if slots <= 0:
            return []
        known = _existing_terms(json.loads(REGISTRY.read_text(encoding="utf-8")))
        peers = {}
        for item in incoming:
            for term in watch_terms(item, known):
                peers.setdefault(term, set()).add((work_key(item), " ".join(item.title.casefold().split())))
        rows = conn.execute("""WITH latest AS (
                SELECT fingerprint, MAX(reviewed) AS seen FROM work_reviews
                WHERE julianday(reviewed)<julianday(?) GROUP BY fingerprint)
            SELECT w.fingerprint, w.work_id, json_extract(w.receipt,'$.technical_watch')
            FROM latest l JOIN work_reviews w ON w.fingerprint=l.fingerprint AND w.reviewed=l.seen
            JOIN origin_research_state o ON o.fingerprint=w.fingerprint AND o.source_signature=w.revision
            JOIN evidence_state e ON e.fingerprint=w.fingerprint
            WHERE w.outcome IN ('identity_retry','identity_wait','opportunity_wait','watch')
              AND json_extract(w.receipt,'$.technical_watch.revision')=w.revision
              AND e.last_analyzed_at IS NULL AND NOT EXISTS
              (SELECT 1 FROM paradigm_evidence pe WHERE pe.fingerprint=w.fingerprint)
            ORDER BY l.seen,w.fingerprint""", (before.isoformat(),))
        matched, waiting = [], []
        for fp, work, payload in rows:
            if fp in excluded:
                continue
            lead = json.loads(payload)
            others = [title for term in lead.get("terms", ()) for key, title in peers.get(term, ())
                      if key != work]
            if (not others or len(matched) >= slots) and (not lead["basis"] or len(waiting) >= slots):
                continue
            raw, = conn.execute("SELECT source_payload_json FROM origin_research_state WHERE fingerprint=?", (fp,)).fetchone()
            item = technical_evidence_from_dict(json.loads(raw))
            if len(matched) < slots and any(title != " ".join(item.title.casefold().split()) for title in others):
                matched.append(item)
            elif lead["basis"] and len(waiting) < slots:
                waiting.append(item)
            if len(matched) >= slots and len(waiting) >= slots:
                break
        reserve = min(len(waiting), slots // 2)
        selected = matched[:slots-reserve]
        return selected + waiting[:slots-len(selected)]

    def revisit_origins(self, excluded, limit, *, reference_time=None, window_days=7,
                        work_hints=(), incoming=()):
        """Rotate unanalysed snapshots, without modifying first/last seen or publication dates."""
        if limit <= 0:
            return []
        with self._connect() as conn:
            base = """SELECT e.fingerprint,o.source_payload_json
                FROM evidence_state e JOIN origin_research_state o ON e.fingerprint=o.fingerprint
                LEFT JOIN (SELECT fingerprint, MAX(reviewed) AS seen FROM work_reviews GROUP BY fingerprint) r
                  ON r.fingerprint=e.fingerprint
                WHERE e.last_analyzed_at IS NULL AND NOT EXISTS
                    (SELECT 1 FROM paradigm_evidence pe WHERE pe.fingerprint=e.fingerprint)"""
            priority = []
            if reference_time and limit >= 3:
                # Older states have no agenda yet. Re-evaluate recent metadata
                # without pretending a stored article is a new publication.
                from paradigms.research_agenda import Agenda, work_key
                # Exact work links can locate an older observation outside
                # recent discovery. Share the existing priority allowance.
                # The index cannot reopen a completed judgment or set an event.
                if work_hints:
                    args = sorted(set(work_hints))
                    marks = ",".join("?" for _ in args)
                    matching = conn.execute(base + f"""
                        AND EXISTS (SELECT 1 FROM work_reviews w WHERE w.fingerprint=e.fingerprint
                            AND w.revision=o.source_signature AND w.reviewed<? AND w.work_id IN ({marks}))
                        ORDER BY r.seen ASC, e.fingerprint""", (reference_time.isoformat(), *args))
                    for fp, raw in matching:
                        if fp in excluded:
                            continue
                        item = technical_evidence_from_dict(json.loads(raw))
                        if work_key(item) in work_hints:
                            priority.append(item)
                            if len(priority) >= (limit // 3 + 1) // 2:
                                break
                priority += self._watched_origins(conn, incoming, set(excluded) | {i.fingerprint for i in priority},
                    reference_time, min((limit // 3 + 1) // 2, limit // 3 - len(priority)))
                recent = conn.execute(base + """
                    AND e.first_seen_at BETWEEN ? AND ?
                    ORDER BY r.seen ASC, e.first_seen_at DESC, e.fingerprint""",
                    ((reference_time - timedelta(days=window_days*3)).isoformat(), reference_time.isoformat()))
                skip = set(excluded) | {i.fingerprint for i in priority}
                items = [technical_evidence_from_dict(json.loads(raw)) for fp,raw in recent if fp not in skip]
                agenda = Agenda(items, options=dict(reference_time=reference_time, ordinary_days=window_days,
                    days=window_days*3, include_recent_arxiv_revisions=True), store=self)
                priority += [i for i in agenda.rank(items)
                            if {"named_project", "tracked_direction", "primary_report",
                                "trial_lead", "prior_roster_lead"}.intersection(
                                agenda.rows[i.fingerprint]["reasons"])][:limit//3-len(priority)]
            skip = set(excluded) | {i.fingerprint for i in priority}
            rows = conn.execute(base + """
                ORDER BY r.seen IS NOT NULL, r.seen ASC, e.first_seen_at ASC, e.fingerprint
                LIMIT ?""", (len(skip)+limit,))
            result = list(priority)
            for fp, value in rows:
                if fp in skip:
                    continue
                result.append(technical_evidence_from_dict(json.loads(value)))
                if len(result) >= limit:
                    break
            for item in result:
                item.raw["rotation_revision"] = item.source_revision
                for key in ("event_recall_key", "explicit_seed", "research_focus"):
                    item.raw.pop(key, None)
        return result

    def checkpoint_work_reviews(self, campaign, reviewed, rows):
        with self._connect() as conn:
            conn.executemany("""INSERT INTO work_reviews VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT(campaign,fingerprint) DO NOTHING""", [
                (campaign, fp, r["revision"], reviewed.isoformat(), r["outcome"], r["author_id"],
                 r["work_id"], json.dumps(r["domains"]), json.dumps(r, ensure_ascii=False))
                for fp, r in rows.items()])

    def load_pending_origins(
        self,
        exclude_fingerprints: set[str] | None = None,
        limit: int | None = None,
    ) -> list[TechnicalEvidence]:
        """恢复已发现但尚未做机制抽取的原始材料，避免跨出窗口后丢失。"""
        excluded = exclude_fingerprints or set()
        target_limit = limit if limit is not None and limit > 0 else None
        limit_sql = "LIMIT ?" if target_limit else ""
        params = (
            (target_limit + len(excluded),) if target_limit is not None else ()
        )
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT payload_json FROM evidence_state
                WHERE last_analyzed_at IS NULL
                  AND evidence_type IN (
                      'primary_paper', 'technical_blog',
                      'concept_essay', 'original_implementation'
                  )
                ORDER BY first_seen_at ASC
                {limit_sql}
                """,
                params,
            ).fetchall()
        results = []
        for row in rows:
            item = technical_evidence_from_dict(json.loads(row[0]))
            if item.fingerprint in excluded:
                continue
            results.append(item)
            if target_limit is not None and len(results) >= target_limit:
                break
        return results

    def load_origin_snapshots(self, fingerprints):
        keys = list(dict.fromkeys(fingerprints))
        results = []
        with self._connect() as conn:
            for offset in range(0, len(keys), 500):
                group = keys[offset:offset + 500]
                rows = conn.execute("SELECT payload_json FROM evidence_state WHERE fingerprint IN (" + ",".join("?" for _ in group) + ") AND last_analyzed_at IS NULL", group).fetchall()
                results.extend(technical_evidence_from_dict(json.loads(row[0])) for row in rows)
        return results

    def load_paper_author_receipts(self, fingerprints):
        """Read source-owned author metadata, rather than editing a saved route."""
        from paradigms.models import EvidenceType
        from paradigms.paper_author_gate import OPENALEX_AUTHORSHIP, openalex_authorship, graph_unobserved
        keys = list(dict.fromkeys(fingerprints))
        receipts = {}
        with self._connect() as conn:
            for offset in range(0, len(keys), 500):
                group = keys[offset:offset + 500]
                rows = conn.execute("SELECT fingerprint, source_signature, source_payload_json FROM origin_research_state WHERE fingerprint IN (" + ",".join("?" for _ in group) + ")", group)
                for fingerprint, revision, payload in rows:
                    origin = technical_evidence_from_dict(json.loads(payload))
                    if origin.evidence_type == EvidenceType.PRIMARY_PAPER:
                        if not graph_unobserved(origin) and (OPENALEX_AUTHORSHIP in origin.raw or origin.source == "openalex"):
                            receipts[(fingerprint, revision)] = openalex_authorship(origin)
        return receipts

    def prepare_report(
        self, candidates: list[ParadigmCandidate]
    ) -> list[ParadigmCandidate]:
        """同一范式+同一证据签名绝不跨周重复；有实质新证据时标为更新。"""
        selected = []
        with self._connect() as conn:
            # A verified SMTP receipt without its research snapshot proves only
            # exact delivery. It cannot supply evidence for a different version.
            recovered = {(r["key"], r["signature"]) for (raw,) in conn.execute(
                "SELECT value FROM radar_meta WHERE key GLOB 'delivery-receipt:*'")
                for r in json.loads(raw)["routes"]}
            for candidate in candidates:
                row = conn.execute(
                    "SELECT last_reported_signature FROM paradigms WHERE paradigm_key=?",
                    (candidate.key,),
                ).fetchone()
                previous = row[0] if row else None
                signature = candidate.report_signature
                if previous == signature or (candidate.key, signature) in recovered:
                    continue
                if previous:
                    if not config.PARADIGM_ALLOW_UPDATES:
                        continue
                    # The sealed rendering signature is not a novelty test.
                    # Compare events against ALL deliveries, including ordinary papers.
                    deliveries = conn.execute(
                        "SELECT payload_json FROM report_deliveries WHERE paradigm_key=?",
                        (candidate.key,),
                    )
                    history = [candidate_from_dict(json.loads(value[0])) for value in deliveries]
                    if not history or not adds_weekly_event(candidate, history):
                        continue
                    candidate.report_kind = "update"
                else:
                    candidate.report_kind = (
                        "update"
                        if candidate.freshness_assessment.get("classification")
                        == "historical_reactivated"
                        else "new"
                    )
                selected.append(candidate)
        return selected

    def enqueue_report(
        self,
        candidates: list[ParadigmCandidate],
        stats: dict,
        *,
        report_date: str,
    ) -> ReportOutboxJob:
        """Durably record research-ready material before report rendering.

        The delivery key is deterministic for a date and candidate-signature set.
        Retrying the same weekly result therefore reuses one outbox item instead of
        creating another email after a renderer or SMTP failure.
        """

        require_completed_research(stats, candidates=candidates)
        # Verify the durable queue too, not merely the caller's summary flags.
        with self.transaction():
            require_completed_research({
                **stats,
                "work_queue_after": self.work_queue_snapshot(reference_time=datetime.now(timezone.utc)),
            })
            if any(not self.candidate_inputs_current(item) for item in candidates):
                raise ResearchNotCompleteError(["候选一手来源版本与当前研究记录不一致"])
            campaign_id = (stats.get("research_campaign") or {}).get("campaign_id")
            active_campaign = self.campaigns.active(load_discovery=False)
            if active_campaign and campaign_id != active_campaign.campaign_id:
                raise ResearchNotCompleteError(["报告缺少当前活动研究批次的完成凭据"])
            if campaign_id:
                self.campaigns.require_ready(campaign_id, candidates)
                ledger = self.campaigns.reconcile(campaign_id)
                if ledger["pending_total_count"] and stats.get("delivery_contract_version") not in {4, 5}:
                    raise ResearchNotCompleteError(["研究批次任务清单未闭合"])
            elif stats.get("delivery_contract_version") in {2, 3, 4, 5}:
                raise ResearchNotCompleteError(["V0 交付缺少持久化本期研究批次"])
            job = self._enqueue_completed_report(candidates, stats, report_date=report_date)
            if campaign_id:
                self.campaigns.bind_delivery(campaign_id, job.delivery_key, delivered=job.status == "delivered")
            return job

    def _enqueue_completed_report(
        self, candidates: list[ParadigmCandidate], stats: dict, *, report_date: str,
    ) -> ReportOutboxJob:
        candidates = [_persistable_candidate(item) for item in candidates]

        report_name = f"paradigm_radar_{report_date}.md"
        identity = {
            "report_date": report_date,
            "candidates": sorted(
                (candidate.key, candidate.report_signature)
                for candidate in candidates
            ),
        }
        if stats.get("publication_recovery_parent"):
            # A recovery must not erase the original quarantined failure row.
            identity["publication_recovery_parent"] = stats["publication_recovery_parent"]
        # 完整空报告同样是一项研究结果；不同完整召回结果使用不同幂等键。
        if not candidates:
            identity["empty_result_basis"] = {
                key: stats.get(key)
                for key in (
                    "origin_count",
                    "planned_analysis_count",
                    "analysis_completed_count",
                    "pending_work_count",
                    "run_incomplete",
                    "frontier_coverage",
                )
            }
        delivery_key = hashlib.sha256(
            json.dumps(identity, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()
        candidate_payload = json.dumps(
            [candidate.to_dict() for candidate in candidates],
            ensure_ascii=False,
            sort_keys=True,
        )
        stats_payload = json.dumps(stats, ensure_ascii=False, sort_keys=True)
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO report_outbox (
                    delivery_key, report_date, report_name, status,
                    candidate_payload_json, stats_json, created_at, updated_at
                ) VALUES (?, ?, ?, 'pending_render', ?, ?, ?, ?)
                ON CONFLICT(delivery_key) DO UPDATE SET
                    candidate_payload_json=CASE
                        WHEN report_outbox.status = 'delivered'
                            THEN report_outbox.candidate_payload_json
                        ELSE excluded.candidate_payload_json
                    END,
                    stats_json=CASE
                        WHEN report_outbox.status = 'delivered'
                            THEN report_outbox.stats_json
                        ELSE excluded.stats_json
                    END,
                    status=CASE
                        WHEN report_outbox.status = 'delivered'
                            THEN report_outbox.status
                        ELSE 'pending_render'
                    END,
                    render_attempt_count=CASE
                        WHEN report_outbox.status = 'quarantined' THEN 0
                        ELSE report_outbox.render_attempt_count
                    END,
                    last_error=CASE
                        WHEN report_outbox.status = 'quarantined' THEN ''
                        ELSE report_outbox.last_error
                    END,
                    failure_kind=CASE
                        WHEN report_outbox.status = 'quarantined' THEN ''
                        ELSE report_outbox.failure_kind
                    END,
                    quarantined_at=CASE
                        WHEN report_outbox.status = 'quarantined' THEN NULL
                        ELSE report_outbox.quarantined_at
                    END,
                    updated_at=excluded.updated_at
                """,
                (
                    delivery_key,
                    report_date,
                    report_name,
                    candidate_payload,
                    stats_payload,
                    now,
                    now,
                ),
            )
        job = self.get_report_job(delivery_key)
        assert job is not None
        return job

    def get_report_job(self, delivery_key: str) -> ReportOutboxJob | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT delivery_key, report_date, report_name, status,
                       candidate_payload_json, stats_json, report_content,
                       attempt_count, render_attempt_count, last_error,
                       failure_kind, quarantined_at
                FROM report_outbox WHERE delivery_key=?
                """,
                (delivery_key,),
            ).fetchone()
        return _report_job_from_row(row) if row else None

    def load_pending_report_job(self) -> ReportOutboxJob | None:
        """Return the oldest research-ready report that is not yet delivered."""

        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT delivery_key, report_date, report_name, status,
                       candidate_payload_json, stats_json, report_content,
                       attempt_count, render_attempt_count, last_error,
                       failure_kind, quarantined_at
                FROM report_outbox
                WHERE status IN ('pending_render', 'rendered', 'sending')
                ORDER BY created_at ASC
                LIMIT 1
                """
            ).fetchone()
        return _report_job_from_row(row) if row else None

    def latest_completed_report_job(self) -> ReportOutboxJob | None:
        """Historical regeneration uses the original closed run, not today's stats."""
        with self._connect() as conn:
            rows = conn.execute(
                """SELECT delivery_key, report_date, report_name, status,
                       candidate_payload_json, stats_json, report_content,
                       attempt_count, render_attempt_count, last_error,
                       failure_kind, quarantined_at
                FROM report_outbox WHERE status='delivered'
                ORDER BY delivered_at DESC, created_at DESC"""
            ).fetchall()
        for row in rows:
            job = _report_job_from_row(row)
            try:
                require_completed_research(job.stats, content=job.report_content, candidates=job.candidates)
            except ResearchNotCompleteError:
                continue
            return job
        return None

    def save_rendered_report(self, delivery_key: str, content: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE report_outbox
                SET report_content=?, status='rendered', last_error='',
                    failure_kind='', updated_at=?
                WHERE delivery_key=?
                  AND status IN ('pending_render', 'rendered', 'sending')
                """,
                (content, now, delivery_key),
            )

    def invalidate_rendered_report(self, delivery_key: str, reason: str) -> None:
        """Return a stale rendered artifact to the renderer after contract changes."""

        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE report_outbox
                SET report_content='', status='pending_render', last_error=?,
                    failure_kind='stale_render_contract', updated_at=?
                WHERE delivery_key=?
                  AND status IN ('pending_render', 'rendered', 'sending')
                """,
                (_safe_error_text(reason), now, delivery_key),
            )

    def load_report_fragments(self, delivery_key: str) -> dict[str, str]:
        """恢复已通过路线级闸门的总编辑中间制品。"""

        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT fragment_key, content FROM report_render_fragments
                WHERE delivery_key=? ORDER BY fragment_key
                """,
                (delivery_key,),
            ).fetchall()
        return {str(key): str(content) for key, content in rows}

    def save_report_fragment(
        self,
        delivery_key: str,
        fragment_key: str,
        content: str,
    ) -> None:
        """单条路线起草成功后立即落盘，后续超时不重新消耗它。"""

        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO report_render_fragments (
                    delivery_key, fragment_key, content, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(delivery_key, fragment_key) DO UPDATE SET
                    content=excluded.content,
                    updated_at=excluded.updated_at
                """,
                (delivery_key, fragment_key, content, now, now),
            )

    def begin_delivery_attempt(self, delivery_key: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE report_outbox
                SET status='sending', attempt_count=attempt_count + 1,
                    last_error='', failure_kind='', updated_at=?
                WHERE delivery_key=?
                  AND status IN ('pending_render', 'rendered', 'sending')
                """,
                (now, delivery_key),
            )

    def begin_render_attempt(self, delivery_key: str) -> int:
        """Increment and return the durable renderer attempt counter."""

        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE report_outbox
                SET render_attempt_count=render_attempt_count + 1,
                    last_error='', failure_kind='', updated_at=?
                WHERE delivery_key=?
                  AND status IN ('pending_render', 'rendered', 'sending')
                """,
                (now, delivery_key),
            )
            row = conn.execute(
                "SELECT render_attempt_count FROM report_outbox "
                "WHERE delivery_key=?",
                (delivery_key,),
            ).fetchone()
        if row is None:
            raise ValueError(f"不存在交付任务: {delivery_key}")
        return int(row[0] or 0)

    def record_delivery_failure(
        self,
        delivery_key: str,
        error: Exception | str,
        *,
        rendered: bool,
        failure_kind: str = "delivery_transient",
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        retry_status = "rendered" if rendered else "pending_render"
        safe_error = _safe_error_text(error)
        with self._connect() as conn:
            conn.execute(
                """
                UPDATE report_outbox
                SET status=?, last_error=?, failure_kind=?, updated_at=?
                WHERE delivery_key=?
                  AND status IN ('pending_render', 'rendered', 'sending')
                """,
                (retry_status, safe_error, failure_kind, now, delivery_key),
            )

    def quarantine_report_job(
        self,
        delivery_key: str,
        error: Exception | str,
        *,
        failure_kind: str,
        requeue_candidates: bool = True,
    ) -> None:
        """Isolate an unrecoverable delivery, preserving v5 research and prose.

        A quarantined outbox item remains available for audit, but no longer
        blocks newer delivery work. Only historical pre-v5 contracts requeue
        research; current publication failures never own candidate state.
        """

        now = datetime.now(timezone.utc).isoformat()
        safe_error = _safe_error_text(error)
        with self._connect() as conn:
            row = conn.execute(
                "SELECT candidate_payload_json, stats_json FROM report_outbox "
                "WHERE delivery_key=?",
                (delivery_key,),
            ).fetchone()
            if row is None:
                raise ValueError(f"不存在交付任务: {delivery_key}")
            candidates = [
                _persistable_candidate(candidate_from_dict(value))
                for value in json.loads(row[0])
            ]
            weekly = json.loads(row[1]).get("delivery_contract_version") == 5
            # Publication is not research. Legacy contracts retain their old
            # migration semantics, but a v5 render defect owns no research row.
            if weekly:
                candidates = []
            for candidate in candidates:
                current = conn.execute("SELECT payload_json FROM paradigms WHERE paradigm_key=?", (candidate.key,)).fetchone()
                if not requeue_candidates and current is not None:
                    # Retiring an old partial delivery must not overwrite newer
                    # research. Recreate only an otherwise missing snapshot.
                    continue
                if current is not None:
                    # Delivery failure can request revalidation, but an old
                    # frozen job never owns a newer research snapshot.
                    candidate = _persistable_candidate(candidate_from_dict(json.loads(current[0])))
                candidate.status = "pending_deep"
                payload = json.dumps(
                    candidate.to_dict(),
                    ensure_ascii=False,
                    sort_keys=True,
                )
                conn.execute(
                    """
                    INSERT INTO paradigms (
                        paradigm_key, name, status, total_score, payload_json,
                        first_seen_at, last_seen_at
                    ) VALUES (?, ?, 'pending_deep', ?, ?, ?, ?)
                    ON CONFLICT(paradigm_key) DO UPDATE SET
                        name=excluded.name,
                        status='pending_deep',
                        total_score=excluded.total_score,
                        payload_json=excluded.payload_json,
                        last_seen_at=excluded.last_seen_at
                    """,
                    (
                        candidate.key,
                        candidate.name,
                        candidate.total_score,
                        payload,
                        now,
                        now,
                    ),
                )
                for evidence in candidate.evidence:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO paradigm_evidence (
                            paradigm_key, fingerprint, first_linked_at
                        ) VALUES (?, ?, ?)
                        """,
                        (
                            candidate.key,
                            evidence.fingerprint,
                            now,
                        ),
                    )
            conn.execute(
                """
                UPDATE report_outbox
                SET status='quarantined', last_error=?, failure_kind=?,
                    quarantined_at=?, updated_at=?
                WHERE delivery_key=? AND status != 'delivered'
                """,
                (safe_error, failure_kind, now, now, delivery_key),
            )
            conn.execute(
                "UPDATE research_campaigns SET status=?, delivery_key='', updated_at=? WHERE delivery_key=? AND status != 'delivered'",
                ("superseded" if weekly else "researching", now, delivery_key),
            )
            if not weekly:
                conn.execute("DELETE FROM report_render_fragments WHERE delivery_key=?", (delivery_key,))

    def replace_weekly_publication(self, job, candidates, stats, fragments):
        """Save the smaller checked delivery before retiring its old outbox.

        This is a publication-only transaction: no candidate, evidence, review,
        execution receipt or last-reported signature is rewritten.
        """
        if job.stats.get("delivery_contract_version") != 5:
            raise ValueError("只允许重封本周发表子集")
        allowed = {item.key: item.to_dict() for item in job.candidates}
        if any(allowed.get(item.key) != item.to_dict() for item in candidates):
            raise ValueError("替换交付不得引入或改写冻结研究")
        require_completed_research(stats, candidates=candidates)
        with self.transaction():
            previous = self.get_report_job(job.delivery_key)
            if previous is None or previous.status == "delivered":
                raise ValueError("交付任务已变更，不覆盖已投递结果")
            if previous.candidates != job.candidates or previous.stats != job.stats:
                raise ValueError("冻结交付快照已变化，不覆盖新快照")
            if any(not self.candidate_inputs_current(item) for item in candidates):
                raise ValueError("交付来源已换版，不覆盖新快照")
            campaign_id = stats["research_campaign"]["campaign_id"]
            if campaign_id != job.stats["research_campaign"]["campaign_id"]:
                raise ValueError("替代交付不属于原研究批次")
            if self.campaigns.snapshot(campaign_id) != stats["research_campaign"]:
                raise ValueError("研究执行账本已变化，不覆盖新快照")
            replacement = self._enqueue_completed_report(candidates, stats, report_date=job.report_date)
            if replacement.status != "delivered":
                for fragment_key, content in fragments.items():
                    self.save_report_fragment(replacement.delivery_key, fragment_key, content)
            # All downstream state exists now. Retire only the old publication.
            if replacement.delivery_key != job.delivery_key and previous.status != "quarantined":
                with self._connect() as conn:
                    conn.execute("UPDATE report_outbox SET status='quarantined', failure_kind='publication_superseded', "
                                 "last_error='已保存逐条复核后的替代交付', quarantined_at=?, updated_at=? "
                                 "WHERE delivery_key=? AND status != 'delivered'",
                                 (datetime.now(timezone.utc).isoformat(), datetime.now(timezone.utc).isoformat(), job.delivery_key))
            self.campaigns.save_stats(campaign_id, stats, ready=True)
            # The original completed research proof was checked above; there
            # is no reason to re-run MAIN or rewrite candidate status here.
            with self._connect() as conn:
                conn.execute("UPDATE research_campaigns SET delivery_key=?, status=? WHERE campaign_id=?",
                             (replacement.delivery_key, "delivered" if replacement.status == "delivered" else "waiting_delivery", campaign_id))
        return replacement

    def mark_delivery_delivered(
        self, delivery_key: str, report_path: Path
    ) -> None:
        """Atomically mark the outbox item and its route signatures delivered."""

        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT candidate_payload_json, stats_json, report_content FROM report_outbox
                WHERE delivery_key=?
                """,
                (delivery_key,),
            ).fetchone()
            if row is None:
                raise ValueError(f"不存在交付任务: {delivery_key}")
            candidates = [
                candidate_from_dict(value) for value in json.loads(row[0])
            ]
            require_completed_research(json.loads(row[1]), content=row[2], candidates=candidates)
            for candidate in candidates:
                self._mark_candidate_reported(
                    conn,
                    candidate,
                    report_path,
                    now,
                    delivery_key=delivery_key,
                )
            conn.execute(
                """
                UPDATE report_outbox
                SET status='delivered', delivered_at=?, updated_at=?,
                    last_error='', failure_kind='',
                    report_content=CASE WHEN json_extract(stats_json, '$.delivery_contract_version')=5
                                        THEN report_content ELSE '' END,
                    quarantined_at=NULL
                WHERE delivery_key=?
                """,
                (now, now, delivery_key),
            )
            conn.execute(
                "UPDATE research_campaigns SET status='delivered', updated_at=? WHERE delivery_key=?",
                (now, delivery_key),
            )
            conn.execute(
                "DELETE FROM report_render_fragments WHERE delivery_key=?",
                (delivery_key,),
            )

    def build_route_history_index(self) -> RouteHistoryIndex:
        """Read historical route identities once for a stream of origin commits."""
        from paradigms.mechanism_history import MechanismHistory
        from runtime_clock import research_now
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT paradigm_key, payload_json FROM paradigms
                WHERE status != 'rejected'
                """
            ).fetchall()
            history = MechanismHistory.load(conn, research_now())
        return RouteHistoryIndex([
            (key, candidate_from_dict(json.loads(payload)))
            for key, payload in rows
        ], mechanism_history=history)

    def attach_history(
        self,
        candidates: list[ParadigmCandidate],
        *,
        history_index: RouteHistoryIndex | None = None,
    ) -> list[ParadigmCandidate]:
        """先与跨周路线图对齐，再附回历史证据。

        先查同一工作，再比机制。新论文即使沿用旧名称，也不能仅凭名称继承历史。
        """
        index = history_index or self.build_route_history_index()
        previous_by_key = {}
        with self._connect() as conn:
            for candidate in candidates:
                if index.mechanism_history is not None:
                    candidate.mechanism_questions = index.mechanism_history.questions(candidate)
                relevant = dict(index.relevant(candidate))
                named = index.get(candidate.key)
                if named is not None:
                    relevant[candidate.key] = named
                matches = [(score, key) for key, item in relevant.items()
                           if (score := _route_similarity(candidate, item)) > _MatchRank.TOPIC]
                best = max((score for score, _ in matches), default=0)
                winners = [key for score, key in matches if score == best]
                previous = None
                if len(winners) == 1:
                    candidate.key = winners[0]
                    previous = relevant[candidate.key]
                elif named is not None or conn.execute(
                    "SELECT 1 FROM paradigms WHERE paradigm_key=?", (candidate.key,)
                ).fetchone():
                    # A conflicting or ambiguous label must neither overwrite
                    # its namesake nor inherit its evidence links at reload.
                    ids = sorted(item.fingerprint for item in candidate.evidence
                                 if item.evidence_type in ORIGIN_EVIDENCE_TYPES)
                    candidate.key = split_key(candidate.key, "|".join(ids))
                    previous = index.get(candidate.key)
                if previous is not None:
                    previous_by_key[candidate.key] = previous
                    candidate.mechanism_hints = {**active_hints(previous), **candidate.mechanism_hints}
                    candidate.lineage_path = list(
                        dict.fromkeys(
                            [
                                *previous.lineage_path,
                                *candidate.lineage_path,
                            ]
                        )
                    )
                    candidate.researchers = merge_researcher_profiles(
                        previous.researchers, candidate.researchers
                    )
                    existing = {item.fingerprint for item in candidate.evidence}
                    for evidence in previous.evidence:
                        if evidence.fingerprint not in existing:
                            retained = copy.deepcopy(evidence)
                            retained.raw["historical"] = True
                            candidate.evidence.append(retained)
                            existing.add(evidence.fingerprint)

            candidates = _merge_same_key_candidates(candidates)
            for candidate in candidates:
                rows = conn.execute(
                    """
                    SELECT e.payload_json
                    FROM paradigm_evidence pe
                    JOIN evidence_state e ON e.fingerprint = pe.fingerprint
                    WHERE pe.paradigm_key=?
                    ORDER BY pe.first_linked_at ASC
                    """,
                    (candidate.key,),
                ).fetchall()
                existing = {item.fingerprint for item in candidate.evidence}
                for row in rows:
                    item = technical_evidence_from_dict(json.loads(row[0]))
                    if item.fingerprint in existing:
                        continue
                    item.raw = {**item.raw, "historical": True}
                    candidate.evidence.append(item)
                    existing.add(item.fingerprint)
                self._restore_report_paper_support(conn, candidate, previous_by_key.get(candidate.key))
        return candidates

    @staticmethod
    def _restore_report_paper_support(conn, candidate, previous=None):
        if not mixed_report_route(candidate):
            return
        # The latest delivery can repair a legacy merged snapshot whose active
        # receipt names only the PDF. Neither that delivery nor the PDF's date
        # is modified. Do not resurrect papers previously set aside here.
        row = conn.execute(
            """SELECT payload_json FROM report_deliveries WHERE paradigm_key=?
               ORDER BY delivered_at DESC, id DESC LIMIT 1""", (candidate.key,),
        ).fetchone()
        baseline = (previous,) if previous is not None else (candidate,)
        if row:
            baseline += (candidate_from_dict(json.loads(row[0])),)
        blocked = {item.fingerprint for item in candidate.excluded_evidence}
        if previous is not None:
            blocked.update(item.fingerprint for item in previous.excluded_evidence)
        carry_paper_support(candidate, *baseline, blocked=blocked)

    def load_refresh_candidates(
        self,
        exclude_keys: set[str] | None = None,
        limit: int | None = None,
        *, include_pending: bool = False, include_rejected: bool = False,
    ) -> list[ParadigmCandidate]:
        """载入观察中/已报告路线，供本周新增讨论重新触发评估。"""
        excluded = exclude_keys or set()
        configured = config.PARADIGM_REFRESH_SAFETY_LIMIT
        target_limit = limit if limit is not None else configured
        target_limit = target_limit if target_limit and target_limit > 0 else None
        limit_sql = "LIMIT ?" if target_limit else ""
        params = (
            (target_limit + len(excluded),) if target_limit is not None else ()
        )
        omitted = (["rejected"] if not include_rejected else []) + (["pending_deep"] if not include_pending else [])
        status_filter = "status NOT IN (" + ",".join("'" + value + "'" for value in omitted) + ")" if omitted else "1=1"
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT payload_json FROM paradigms
                WHERE {status_filter}
                ORDER BY COALESCE(last_refresh_attempt_at, first_seen_at) ASC,
                         first_seen_at ASC
                {limit_sql}
                """,
                params,
            ).fetchall()
            candidates = []
            for row in rows:
                candidate = candidate_from_dict(json.loads(row[0]))
                if candidate.key in excluded:
                    continue
                self._restore_report_paper_support(conn, candidate)
                for evidence in candidate.evidence:
                    evidence.raw = {**evidence.raw, "historical": True}
                candidates.append(candidate)
                if target_limit is not None and len(candidates) >= target_limit:
                    break
        return candidates

    def load_event_recalled_origins(self, supporting, *, reference_time, window_days):
        """Revisit raw observations which never formed a durable route.

        A dated exact-work event is scheduling evidence, not a technical pass.
        Original source versions, past model judgments and delivery history stay.
        """
        from paradigms.propagation import recent_related_events, event_signature
        from paradigms.models import _evidence_datetime
        from types import SimpleNamespace
        cutoff = reference_time - timedelta(days=max(window_days, 1))
        late = {}
        with self._connect() as conn:
            # Work-specific preflight runs after discovery. An unprocessed
            # paper may need another visit even if a feed drops its headline.
            for fp, revision, raw in conn.execute("""SELECT fingerprint,revision,receipt FROM work_reviews
                    WHERE reviewed>=? AND reviewed<? AND outcome!='screen_out'
                      AND receipt LIKE '%"read_event_leads"%'""",
                    (cutoff.isoformat(), reference_time.isoformat())):
                try:
                    receipt = json.loads(raw)
                except (TypeError, ValueError):
                    continue
                if not isinstance(receipt, dict) or not isinstance(receipt.get("read_event_leads"), list):
                    continue
                for lead in receipt["read_event_leads"]:
                    if not isinstance(lead, dict):
                        continue
                    date = _evidence_datetime(lead.get("published_at"))
                    token = lead.get("event")
                    if (date and cutoff <= date <= reference_time and isinstance(token, str)
                            and re.fullmatch(r"[0-9a-f]{64}", token)):
                        late.setdefault((fp, revision), set()).add(token)
            if not supporting and not late:
                return []
            rows = conn.execute("""SELECT o.source_payload_json, e.payload_json, o.source_signature, e.last_analyzed_at FROM evidence_state e
                JOIN origin_research_state o ON o.fingerprint=e.fingerprint
                WHERE e.evidence_type IN ('primary_paper','technical_blog','concept_essay','original_implementation')
                  AND NOT EXISTS (SELECT 1 FROM paradigm_evidence pe WHERE pe.fingerprint=e.fingerprint)
                ORDER BY e.first_seen_at ASC""").fetchall()
        result = []
        for payload, read_view, revision, analyzed in rows:
            item = technical_evidence_from_dict(json.loads(payload))
            item.source_revision = revision
            previous = json.loads(read_view).get("raw", {}).get("event_recall_seen", [])
            seen = {x for x in previous if isinstance(x, str)} if isinstance(previous, list) else set()
            events = recent_related_events(SimpleNamespace(evidence=[item]), supporting,
                reference_time=reference_time, window_days=window_days)
            tokens = {event_signature(x) for x in events}
            if not analyzed:
                tokens.update(late.get((item.fingerprint, revision), ()))
            if tokens and (tokens - seen or not analyzed):
                item.raw["event_recall_key"] = hashlib.sha256(json.dumps(sorted(tokens)).encode()).hexdigest()
                item.raw["event_recall_seen"] = sorted(seen | tokens)
                result.append(item)
        return result

    def mark_refresh_attempted(self, candidates: list[ParadigmCandidate]) -> None:
        """Rotate bounded refresh work fairly without changing research facts."""

        keys = list(dict.fromkeys(candidate.key for candidate in candidates))
        if not keys:
            return
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            conn.executemany(
                """
                UPDATE paradigms SET last_refresh_attempt_at=?
                WHERE paradigm_key=?
                """,
                ((now, key) for key in keys),
            )

    def load_pending_deep_candidates(
        self,
        exclude_keys: set[str] | None = None,
        limit: int | None = None,
    ) -> list[ParadigmCandidate]:
        """按 FIFO 恢复已抽取、但尚未完成外部证据深挖的路线。"""
        excluded = exclude_keys or set()
        target_limit = limit if limit is not None and limit > 0 else None
        limit_sql = "LIMIT ?" if target_limit else ""
        params = (
            (target_limit + len(excluded),) if target_limit is not None else ()
        )
        with self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT payload_json FROM paradigms
                WHERE status = 'pending_deep'
                ORDER BY first_seen_at ASC
                {limit_sql}
                """,
                params,
            ).fetchall()
            results = []
            for row in rows:
                candidate = candidate_from_dict(json.loads(row[0]))
                if candidate.key in excluded:
                    continue
                self._restore_report_paper_support(conn, candidate)
                results.append(candidate)
                if target_limit is not None and len(results) >= target_limit:
                    break
        return results

    def reopen_failed_community_judgments(self, *, allow_partial_sources=False) -> int:
        """Reopen only explicit failed receipts, never all historical results.

        Invoked by an authorized research run, not by status/inspection reads.
        Delivery history and last_reported_signature remain untouched.
        """
        from paradigms.search_receipts import blocking_searches, record_search
        count = 0
        with self.transaction(), self._connect() as conn:
            rows = conn.execute("SELECT paradigm_key, payload_json FROM paradigms WHERE status != 'pending_deep'").fetchall()
            for key, payload in rows:
                candidate = candidate_from_dict(json.loads(payload))
                if candidate.key != key:
                    raise ValueError("历史候选身份与持久化记录不一致")
                pending = blocking_searches(candidate, allow_partial=allow_partial_sources)
                if not pending:
                    continue
                for provider in pending:
                    if provider not in candidate.community_search_receipts:
                        record_search(candidate, provider, "failed", reason="legacy_explicit_query_failure")
                candidate.status = "pending_deep"
                candidate.rubric_assessment = {}
                candidate.rejection_reason = ""
                candidate.deep_checkpoint_stage = ""
                candidate.deep_checkpoint_input_signature = ""
                candidate.deep_checkpoint_support_signature = ""
                candidate.deep_checkpoint_created_at = ""
                candidate.deep_checkpoint_trajectory_signature = ""
                candidate.deep_checkpoint_synthesis_rubric = {}
                conn.execute("UPDATE paradigms SET status='pending_deep', payload_json=? WHERE paradigm_key=?",
                    (json.dumps(candidate.to_dict(), ensure_ascii=False, sort_keys=True), key))
                count += 1
        return count

    def load_candidate_snapshots(self, keys: set[str]) -> list[ParadigmCandidate]:
        """Reload committed downstream inputs after a bounded origin visit."""
        if not keys:
            return []
        results = []
        ordered = sorted(keys)
        with self._connect() as conn:
            for offset in range(0, len(ordered), 400):
                chunk = ordered[offset:offset + 400]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"SELECT payload_json FROM paradigms WHERE paradigm_key IN ({placeholders})",
                    chunk,
                ).fetchall()
                results.extend(candidate_from_dict(json.loads(row[0])) for row in rows)
        return results

    def candidate_inputs_current(self, candidate: ParadigmCandidate) -> bool:
        """Check upstream source versions before paying for downstream work."""
        with self._connect() as conn:
            return _deep_origin_revisions_current(conn, candidate)

    def rebase_analyzed_candidate_inputs(
        self, key: str
    ) -> ParadigmCandidate | None:
        """Revalidate a pending hypothesis after its revised origins close.

        A revised origin can legitimately produce no new route. That must not
        strand an existing pending route on the old source revision forever.
        Only analyzed revisions can replace its inputs; their technical verdict
        is not inherited as a route verdict. Final synthesis must run again.
        """
        with self.transaction():
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT status, payload_json FROM paradigms WHERE paradigm_key=?",
                    (key,),
                ).fetchone()
                if row is None or row[0] != "pending_deep":
                    return None
                candidate = candidate_from_dict(json.loads(row[1]))
                revised = []
                changed = False
                for item in candidate.input_evidence:
                    state = origin_state.read(conn, item.fingerprint) if (
                        item.evidence_type in ORIGIN_EVIDENCE_TYPES
                    ) else None
                    if state is None:
                        if item.evidence_type in ORIGIN_EVIDENCE_TYPES and item.source_revision:
                            return None
                        revised.append(item)
                        continue
                    if item.source_revision == state[0]:
                        revised.append(item)
                        continue
                    view = conn.execute(
                        "SELECT last_analyzed_at, payload_json FROM evidence_state "
                        "WHERE fingerprint=?",
                        (item.fingerprint,),
                    ).fetchone()
                    if view is None or not view[0]:
                        return None
                    current = technical_evidence_from_dict(json.loads(view[1]))
                    if current.source_revision != state[0]:
                        return None
                    if item.raw.get("historical"):
                        current.raw["historical"] = True
                    revised.append(current)
                    changed = True
                if not changed:
                    return candidate
                # Keep the route's hypothesis, identity, other support and
                # verified people, but none of its old derived acceptance.
                pending = ParadigmCandidate(
                    key=candidate.key, name=candidate.name, thesis=candidate.thesis,
                    problem_shift=candidate.problem_shift, mechanism=candidate.mechanism,
                    route_family=candidate.route_family, keywords=candidate.keywords,
                    lineage_parent=candidate.lineage_parent, lineage_path=candidate.lineage_path,
                    evidence=revised, researchers=candidate.researchers,
                    status="pending_deep", report_kind=candidate.report_kind,
                    screening_rubric={"revalidation_reason": "一手材料已修订；旧假说需重新综合核验"},
                    execution_failure_count=candidate.execution_failure_count,
                    last_execution_failure_at=candidate.last_execution_failure_at,
                )
                self.save_candidates([pending])
                return pending

    def load_synthesized_checkpoint(
        self, candidate: ParadigmCandidate
    ) -> ParadigmCandidate | None:
        """Resume a closed synthesis or person stage for unchanged inputs."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT status, payload_json FROM paradigms WHERE paradigm_key=?",
                (candidate.key,),
            ).fetchone()
            if row is None or row[0] != "pending_deep":
                return None
            snapshot = candidate_from_dict(json.loads(row[1]))
            signature = _deep_checkpoint_input_signature(candidate)
            if (
                snapshot.deep_checkpoint_stage not in {"synthesized", "research_complete"}
                or snapshot.deep_checkpoint_input_signature != signature
                or not snapshot.deep_checkpoint_support_signature
                or _deep_checkpoint_input_signature(snapshot) != signature
                or snapshot.deep_checkpoint_synthesis_rubric.get("decision")
                not in {"report", "observe", "reject"}
                or not self._checkpoint_reusable(snapshot)
                or not _deep_origin_revisions_current(conn, snapshot)
                or (
                    snapshot.deep_checkpoint_stage == "research_complete"
                    and snapshot.deep_checkpoint_trajectory_signature
                    != _trajectory_checkpoint_policy_signature()
                )
            ):
                return None
            # Final scoring may have marked an otherwise complete synthesis as
            # pending due to a later objective/profile contract. Re-evaluate it
            # from the frozen technical answers, not that downstream verdict.
            snapshot.rubric_assessment = snapshot.deep_checkpoint_synthesis_rubric.copy()
            return snapshot

    def _checkpoint_reusable(self, candidate):
        if _deep_checkpoint_is_recent(candidate.deep_checkpoint_created_at):
            return True
        try:
            created = datetime.fromisoformat(candidate.deep_checkpoint_created_at)
            if created.tzinfo is None or created > datetime.now(timezone.utc):
                return False
        except ValueError:
            return False
        campaign = self.campaigns.active(load_discovery=False)
        return bool(campaign and candidate.key in self.campaigns.candidate_keys(campaign.campaign_id))

    def save_enrichment_checkpoint(self, original: ParadigmCandidate, progress: ParadigmCandidate) -> ParadigmCandidate:
        """CAS input progress, returning the exact next stage's expected base."""
        snapshot = _persistable_candidate(progress)
        snapshot.status = "pending_deep"
        if (original.key != snapshot.key or original.status != "pending_deep"
                or _deep_checkpoint_input_signature(original) != _deep_checkpoint_input_signature(snapshot)):
            raise ValueError("增强检查点身份或一手输入版本不一致")
        with self.transaction(), self._connect() as conn:
            row = conn.execute("SELECT status, payload_json FROM paradigms WHERE paradigm_key=?", (original.key,)).fetchone()
            reason = ("candidate_missing" if row is None else
                      "candidate_status_changed" if row[0] != "pending_deep" else
                      "candidate_snapshot_changed" if json.loads(row[1]) != original.to_dict() else
                      "origin_revision_changed" if not _deep_origin_revisions_current(conn, original) else "")
            if reason:
                raise ValueError("增强检查点与当前候选或一手版本冲突：" + reason)
            self.save_candidates([snapshot])
        return snapshot

    def save_synthesized_checkpoint(
        self, original: ParadigmCandidate, synthesized: ParadigmCandidate
    ) -> None:
        """Compare-and-swap a scrubbed, closed synthesis without losing newer work."""
        if original.key != synthesized.key or original.status != "pending_deep":
            raise ValueError("深挖检查点候选身份或状态不一致")
        if synthesized.rubric_assessment.get("decision") not in {"report", "observe", "reject"}:
            raise ValueError("最终 Rubric 未闭合，不能标记综合完成")
        if not synthesized.deep_checkpoint_support_signature:
            raise ValueError("深挖检查点缺少支持证据输入签名")
        signature = _deep_checkpoint_input_signature(original)
        if _deep_checkpoint_input_signature(synthesized) != signature:
            raise ValueError("深挖期间一手材料输入发生变化")
        if _persistable_candidate(synthesized).to_dict() != synthesized.to_dict():
            raise ValueError("深挖检查点包含未清除的社区用户正文")
        synthesized.status = "pending_deep"
        synthesized.deep_checkpoint_stage = "synthesized"
        synthesized.deep_checkpoint_input_signature = signature
        synthesized.deep_checkpoint_created_at = datetime.now(timezone.utc).isoformat()
        synthesized.deep_checkpoint_trajectory_signature = ""
        synthesized.deep_checkpoint_synthesis_rubric = (
            synthesized.rubric_assessment.copy()
        )
        synthesized = candidate_from_dict(synthesized.to_dict())
        with self.transaction():
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT status, payload_json FROM paradigms WHERE paradigm_key=?",
                    (original.key,),
                ).fetchone()
                if (
                    row is None or row[0] != "pending_deep"
                    or json.loads(row[1]) != original.to_dict()
                    or not _deep_origin_revisions_current(conn, original)
                ):
                    raise ValueError("深挖检查点与当前候选或一手材料版本冲突")
                self.save_candidates([synthesized])

    def save_completed_deep_checkpoint(
        self, synthesized: ParadigmCandidate, completed: ParadigmCandidate
    ) -> ParadigmCandidate:
        """Atomically retain completed person research before report assembly.

        The row stays pending_deep until the normal report/outbox path commits;
        a crash after this point can reuse the work without claiming delivery.
        """
        if (
            synthesized.key != completed.key
            or synthesized.deep_checkpoint_stage != "synthesized"
            or not synthesized.deep_checkpoint_support_signature
            or not self._checkpoint_reusable(synthesized)
            or completed.rubric_assessment.get("decision")
            not in {"report", "observe", "reject"}
        ):
            raise ValueError("人物研究检查点身份或 Rubric 未闭合")
        if _deep_checkpoint_input_signature(synthesized) != _deep_checkpoint_input_signature(completed):
            raise ValueError("人物研究期间一手材料输入发生变化")
        if _persistable_candidate(synthesized).to_dict() != synthesized.to_dict():
            raise ValueError("人物研究输入检查点包含未清除的社区用户正文")
        saved = _persistable_candidate(completed)
        saved.status = "pending_deep"
        saved.deep_checkpoint_stage = "research_complete"
        saved.deep_checkpoint_input_signature = synthesized.deep_checkpoint_input_signature
        saved.deep_checkpoint_support_signature = synthesized.deep_checkpoint_support_signature
        saved.deep_checkpoint_created_at = datetime.now(timezone.utc).isoformat()
        saved.deep_checkpoint_trajectory_signature = _trajectory_checkpoint_policy_signature()
        saved.deep_checkpoint_synthesis_rubric = synthesized.deep_checkpoint_synthesis_rubric.copy()
        with self.transaction():
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT status, payload_json FROM paradigms WHERE paradigm_key=?",
                    (synthesized.key,),
                ).fetchone()
                current_payload = json.loads(row[1]) if row is not None else {}
                # A later objective gate may have replaced only the final
                # verdict with "incomplete". The loader restores the closed
                # technical answers, so normalize that one derived field for
                # CAS without granting permission to overwrite other changes.
                current_payload["rubric_assessment"] = (
                    synthesized.deep_checkpoint_synthesis_rubric.copy()
                )
                if (
                    row is None or row[0] != "pending_deep"
                    or current_payload != synthesized.to_dict()
                    or not _deep_origin_revisions_current(conn, synthesized)
                ):
                    raise ValueError("人物研究检查点与当前候选或一手材料版本冲突")
                self.save_candidates([saved])
        return saved

    def save_candidates(self, candidates: list[ParadigmCandidate]) -> None:
        # Validate the same domain contract used by artifact recovery before any
        # write. A stage must never mark an origin complete with unreadable output.
        candidates = [_persistable_candidate(item) for item in candidates]
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            for candidate in candidates:
                payload = json.dumps(candidate.to_dict(), ensure_ascii=False, sort_keys=True)
                conn.execute(
                    """
                    INSERT INTO paradigms (
                        paradigm_key, name, status, total_score, payload_json,
                        first_seen_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(paradigm_key) DO UPDATE SET
                        name=excluded.name,
                        status=excluded.status,
                        total_score=excluded.total_score,
                        payload_json=excluded.payload_json,
                        last_seen_at=excluded.last_seen_at
                    """,
                    (
                        candidate.key,
                        candidate.name,
                        candidate.status,
                        candidate.total_score,
                        payload,
                        now,
                        now,
                    ),
                )
                for evidence in candidate.evidence:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO paradigm_evidence (
                            paradigm_key, fingerprint, first_linked_at
                        ) VALUES (?, ?, ?)
                        """,
                        (candidate.key, evidence.fingerprint, now),
                    )

    def mark_reported(
        self, candidates: list[ParadigmCandidate], report_path: Path
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._connect() as conn:
            for candidate in candidates:
                self._mark_candidate_reported(
                    conn, candidate, report_path, now, delivery_key=""
                )

    @staticmethod
    def _mark_candidate_reported(
        conn: sqlite3.Connection,
        candidate: ParadigmCandidate,
        report_path: Path,
        delivered_at: str,
        *,
        delivery_key: str,
    ) -> None:
        candidate = _persistable_candidate(candidate)
        conn.execute(
            """
            UPDATE paradigms
            SET last_reported_signature=?, last_reported_at=?
            WHERE paradigm_key=?
            """,
            (candidate.report_signature, delivered_at, candidate.key),
        )
        conn.execute(
            """
            INSERT OR IGNORE INTO report_deliveries (
                paradigm_key, report_signature, report_path, payload_json,
                delivered_at, report_kind, delivery_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                candidate.key,
                candidate.report_signature,
                str(report_path),
                json.dumps(candidate.to_dict(), ensure_ascii=False, sort_keys=True),
                delivered_at,
                candidate.report_kind,
                delivery_key,
            ),
        )

    def stats(self) -> dict[str, int]:
        with self._connect() as conn:
            paradigms = conn.execute("SELECT COUNT(*) FROM paradigms").fetchone()[0]
            evidence = conn.execute("SELECT COUNT(*) FROM evidence_state").fetchone()[0]
            deliveries = conn.execute("SELECT COUNT(*) FROM report_deliveries").fetchone()[0]
            pending_deliveries = conn.execute(
                "SELECT COUNT(*) FROM report_outbox "
                "WHERE status IN ('pending_render', 'rendered', 'sending')"
            ).fetchone()[0]
            quarantined_deliveries = conn.execute(
                "SELECT COUNT(*) FROM report_outbox WHERE status = 'quarantined'"
            ).fetchone()[0]
        return {
            "paradigms": paradigms,
            "evidence": evidence,
            "deliveries": deliveries,
            "pending_deliveries": pending_deliveries,
            "quarantined_deliveries": quarantined_deliveries,
        }

    def delivery_queue_snapshot(self, limit: int = 10) -> dict:
        """Return a redacted, read-only operational view of the outbox."""

        target = max(1, min(int(limit or 10), 50))
        with self._connect() as conn:
            status_counts = {
                str(status): int(count)
                for status, count in conn.execute(
                    "SELECT status, COUNT(*) FROM report_outbox GROUP BY status"
                )
            }
            rows = conn.execute(
                """
                SELECT delivery_key, report_date, status,
                       candidate_payload_json, attempt_count,
                       render_attempt_count, failure_kind, last_error,
                       created_at, updated_at, quarantined_at
                FROM report_outbox
                WHERE status != 'delivered'
                ORDER BY created_at ASC
                LIMIT ?
                """,
                (target,),
            ).fetchall()
        jobs = []
        for row in rows:
            try:
                candidate_count = len(json.loads(row[3]))
            except (json.JSONDecodeError, TypeError):
                candidate_count = -1
            jobs.append(
                {
                    "delivery_key": str(row[0])[:12],
                    "report_date": str(row[1]),
                    "status": str(row[2]),
                    "candidate_count": candidate_count,
                    "delivery_attempt_count": int(row[4] or 0),
                    "render_attempt_count": int(row[5] or 0),
                    "failure_kind": str(row[6] or ""),
                    "last_error": str(row[7] or "")[:500],
                    "created_at": str(row[8] or ""),
                    "updated_at": str(row[9] or ""),
                    "quarantined_at": str(row[10] or ""),
                }
            )
        return {"status_counts": status_counts, "jobs": jobs}

    def latest_reported_candidates(self, limit: int = 20) -> list[ParadigmCandidate]:
        with self._connect() as conn:
            latest = conn.execute(
                """
                SELECT delivery_key, report_path FROM report_deliveries
                ORDER BY delivered_at DESC LIMIT 1
                """
            ).fetchone()
            if latest is None:
                return []
            delivery_key, report_path = latest
            if delivery_key:
                rows = conn.execute(
                    """
                    SELECT payload_json FROM report_deliveries
                    WHERE delivery_key=?
                    ORDER BY delivered_at DESC LIMIT ?
                    """,
                    (delivery_key, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT payload_json FROM report_deliveries
                    WHERE report_path=?
                    ORDER BY delivered_at DESC LIMIT ?
                    """,
                    (report_path, limit),
                ).fetchall()
        return [candidate_from_dict(json.loads(row[0])) for row in rows]


def _report_job_from_row(row: tuple) -> ReportOutboxJob:
    return ReportOutboxJob(
        delivery_key=str(row[0]),
        report_date=str(row[1]),
        report_name=str(row[2]),
        status=str(row[3]),
        candidates=[candidate_from_dict(value) for value in json.loads(row[4])],
        stats=dict(json.loads(row[5]) or {}),
        report_content=str(row[6] or ""),
        attempt_count=int(row[7] or 0),
        render_attempt_count=int(row[8] or 0),
        last_error=str(row[9] or ""),
        failure_kind=str(row[10] or ""),
        quarantined_at=str(row[11] or ""),
    )


def _safe_error_text(error: Exception | str) -> str:
    if isinstance(error, BaseException):
        parts = []
        current: BaseException | None = error
        seen: set[int] = set()
        while current is not None and id(current) not in seen and len(parts) < 4:
            seen.add(id(current))
            detail = str(current).replace("\n", " ").strip()
            label = type(current).__name__
            parts.append(f"{label}: {detail}" if detail else label)
            current = current.__cause__ or current.__context__
        value = " <- ".join(parts)
    else:
        value = str(error).replace("\n", " ")
    for name in (
        "SUB_AGENT_LLM_API_KEY",
        "MAIN_AGENT_LLM_API_KEY",
        "OPENALEX_API_KEY",
        "SEMANTIC_SCHOLAR_API_KEY",
        "GITHUB_TOKEN",
        "TWITTER_BEARER_TOKEN",
        "TAVILY_API_KEY",
        "REDDIT_CLIENT_SECRET",
        "SMTP_PASSWORD",
    ):
        secret = str(getattr(config, name, "") or "")
        if len(secret) >= 6:
            value = value.replace(secret, "***")
    return value[:500]


def _content_signature(item: TechnicalEvidence) -> str:
    return origin_state.source_signature(item)


def _restore_execution_metadata(item: TechnicalEvidence, payload_json: str) -> None:
    """把 pending 重试元数据带到本周重新发现的同一内容上。"""
    try:
        previous = json.loads(payload_json)
        previous_raw = previous.get("raw") or {}
    except (AttributeError, TypeError, ValueError, json.JSONDecodeError):
        return
    for key in (
        "analysis_failure_count",
        "last_analysis_failure_at",
        "origin_eligibility_decision",
        "origin_eligibility_reason",
        "technical_report_checkpoint_version",
        "technical_report_mechanism_seeds",
        "technical_report_completed_mechanisms",
        "technical_report_mechanism_failure_counts",
        "technical_report_slice_pending",
        "technical_report_partial_failure",
    ):
        if key in previous_raw:
            item.raw[key] = previous_raw[key]


_ROUTE_STOPWORDS = {
    "model",
    "models",
    "learning",
    "method",
    "system",
    "framework",
    "approach",
    "using",
    "based",
    "technical",
    "intelligence",
    "neural",
    "training",
    "模型",
    "学习",
    "方法",
    "系统",
    "技术",
    "机制",
    "能力",
    "路线",
}


class _MatchRank(float, Enum):
    """Ordered identity evidence, never an additive score or technical verdict."""
    NONE = 0.0
    TOPIC = 0.2
    PHRASE = 0.4
    EXACT = 0.6
    AXES = 0.8
    SAME_WORK = 1.0


def _route_similarity(
    current: ParadigmCandidate, historical: ParadigmCandidate
) -> _MatchRank:
    current_reports = {
        item.fingerprint for item in current.evidence
        if item.raw.get("origin_kind") == "technical_report"
    }
    if any(item.fingerprint in current_reports for item in historical.evidence):
        return _MatchRank.SAME_WORK if current.key == historical.key else _MatchRank.NONE
    if _ordinary_origin_ids(current) & _ordinary_origin_ids(historical):
        return _MatchRank.SAME_WORK
    match = mechanism_match(current, historical)
    if match == "axes":
        return _MatchRank.AXES
    if match == "exact":
        return _MatchRank.EXACT
    if match == "phrase":
        return _MatchRank.PHRASE
    if current.key == historical.key:
        if not current.mechanism and not historical.mechanism:
            return _MatchRank.PHRASE  # Legacy profile-only snapshots.
        if (match == "partial" and current.route_family
                and current.route_family == historical.route_family and current.name == historical.name):
            return _MatchRank.PHRASE
    if len(_candidate_route_tokens(current) & _candidate_route_tokens(historical)) >= 2:
        return _MatchRank.TOPIC
    return _MatchRank.NONE


def _ordinary_origin_ids(candidate: ParadigmCandidate) -> set[str]:
    # Only a single-work hypothesis has this identity shortcut. An excluded
    # background article or broad multi-work cluster cannot merge other routes.
    # Full frozen inputs still own all source-revision/CAS validation.
    from paradigms.evidence_association import distinct_origins, supported_origins
    origins = (supported_origins(candidate) if candidate.mechanism_origin_support
               else distinct_origins(candidate.evidence))
    if len(origins) != 1 or origins[0].raw.get("origin_kind") == "technical_report":
        return set()
    return {origins[0].fingerprint}


def _candidate_route_tokens(candidate: ParadigmCandidate) -> set[str]:
    return _route_tokens(
        " ".join(
            [
                candidate.name,
                candidate.route_family,
                candidate.problem_shift,
                candidate.mechanism,
                candidate.lineage_parent,
                *candidate.keywords,
            ]
        )
    )


def _route_tokens(value: str) -> set[str]:
    latin = {
        token
        for token in re.findall(r"[a-z][a-z0-9-]{2,}", value.casefold())
        if token not in _ROUTE_STOPWORDS
    }
    chinese = {
        token
        for token in re.findall(r"[\u4e00-\u9fff]{2,8}", value)
        if token not in _ROUTE_STOPWORDS
    }
    return latin | chinese


def _merge_same_key_candidates(
    candidates: list[ParadigmCandidate],
) -> list[ParadigmCandidate]:
    by_key: dict[str, ParadigmCandidate] = {}
    for candidate in candidates:
        existing = by_key.get(candidate.key)
        if existing is None:
            by_key[candidate.key] = candidate
            continue
        by_fingerprint = {
            item.fingerprint: item
            for item in [*existing.evidence, *candidate.evidence]
        }
        existing.evidence = list(by_fingerprint.values())
        existing.mechanism_hints.update(candidate.mechanism_hints)
        existing.mechanism_questions.extend(candidate.mechanism_questions)
        existing.keywords = sorted(set(existing.keywords) | set(candidate.keywords))
        existing.innovation_types = sorted(
            set(existing.innovation_types) | set(candidate.innovation_types)
        )
        existing.researchers = merge_researcher_profiles(
            existing.researchers, candidate.researchers
        )
        existing.lineage_path = list(
            dict.fromkeys([*existing.lineage_path, *candidate.lineage_path])
        )
        if candidate.total_score > existing.total_score:
            existing.name = candidate.name
            existing.route_family = candidate.route_family
            existing.thesis = candidate.thesis
            existing.problem_shift = candidate.problem_shift
            existing.mechanism = candidate.mechanism
            existing.screening_rubric = candidate.screening_rubric
            existing.total_score = candidate.total_score
    return list(by_key.values())


def _deep_checkpoint_input_signature(candidate: ParadigmCandidate) -> str:
    """Stable across synthesis prose edits, sensitive to new origin versions."""
    root = Path(__file__).resolve().parents[1]
    policy = hashlib.sha256()
    for relative in (
        "skills/paradigm_synthesis/SKILL.md",
        "skills/technical-mental-model/SKILL.md",
        "skills/paper-mental-model/references/radar-brief.md",
        "skills/direction-momentum/SKILL.md",
        "rubrics/paradigm_rubric.json",
        "paradigms/evidence_association.py",
        "paradigms/mechanism_links.py",
        "paradigms/mechanism_evolution.py",
        "paradigms/mechanism_history.py",
        "paradigms/evidence_validation.py",
        "sources/secondary_page_source.py",
        "sources/direction_signal_source.py",
        "sources/work_evidence_cache.py",
        "sources/repository_trial_source.py",
        "sources/paradigm_evidence_source.py",
        "paradigms/search_receipts.py",
        "taxonomy/direction_channels.json",
        "taxonomy/frontier_landscape.json",
        "paradigms/propagation.py",
        "paradigms/scoring.py",
        "paradigms/research_focus.py",
        "paradigms/rubric.py",
        "sources/researcher_profile_source.py",
    ):
        policy.update(relative.encode("utf-8"))
        policy.update((root / relative).read_bytes())
    payload = {
        "policy_version": DEEP_SYNTHESIS_CHECKPOINT_VERSION,
        "direction_signals_enabled": config.PARADIGM_DIRECTION_SIGNALS_ENABLED,
        "research_focus_enabled": config.PARADIGM_RESEARCH_FOCUS_ENABLED,
        "evidence_association_version": 2,
        "policy_content_signature": policy.hexdigest(),
        "key": candidate.key,
        "origins": sorted(
            (item.fingerprint, item.source_revision)
            for item in candidate.input_evidence
            if item.evidence_type in ORIGIN_EVIDENCE_TYPES
        ),
        "screening_rubric": candidate.screening_rubric,
    }
    if candidate.mechanism_questions:
        payload["mechanism_questions"] = candidate.mechanism_questions
    if candidate.direction_opportunity:
        payload["direction_opportunity"] = candidate.direction_opportunity
    if candidate.prior_paper_support:
        payload["report_paper_continuity"] = {
            "prior_paper_support": candidate.prior_paper_support,
            "policy": hashlib.sha256((root / "paradigms/report_paper_history.py").read_bytes()).hexdigest(),
        }
    from agents.llm_utils import resolve_model, request_policy
    profile = resolve_model("main")
    payload["model_profile"] = [profile.provider, profile.model, profile.base_url]
    payload["request_policy"] = request_policy(profile)
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def _trajectory_checkpoint_policy_signature() -> str:
    root = Path(__file__).resolve().parents[1]
    policy = hashlib.sha256()
    from agents.llm_utils import resolve_model, request_policy
    profile = resolve_model("main")
    policy.update(json.dumps({"provider": profile.provider, "model": profile.model,
                             "base_url": profile.base_url, "request_policy": request_policy(profile)},
                            sort_keys=True).encode("utf-8"))
    policy.update(str(DEEP_TRAJECTORY_CHECKPOINT_VERSION).encode("ascii"))
    for relative in (
        "skills/researcher_trajectory/SKILL.md",
        "paradigms/authorship.py",
        "paradigms/researcher_identity.py",
        "sources/professional_identity.py",
        "sources/researcher_profile_source.py",
        "sources/semantic_scholar_source.py",
        "rubrics/paradigm_rubric.json",
    ):
        policy.update(relative.encode("utf-8"))
        policy.update((root / relative).read_bytes())
    return policy.hexdigest()


def _persistable_candidate(candidate: ParadigmCandidate) -> ParadigmCandidate:
    result = candidate_from_dict(candidate.to_dict())
    for evidence in result.input_evidence:
        scrub_ephemeral_evidence(evidence)
    return result


def _deep_checkpoint_is_recent(created_at: str) -> bool:
    try:
        created = datetime.fromisoformat(created_at)
    except ValueError:
        return False
    if created.tzinfo is None:
        return False
    age = datetime.now(timezone.utc) - created.astimezone(timezone.utc)
    return timedelta(0) <= age <= DEEP_SYNTHESIS_CHECKPOINT_MAX_AGE


def _deep_origin_revisions_current(conn: sqlite3.Connection, candidate: ParadigmCandidate) -> bool:
    for item in candidate.input_evidence:
        if item.evidence_type not in ORIGIN_EVIDENCE_TYPES:
            continue
        row = origin_state.read(conn, item.fingerprint)
        if row is None:
            if item.source_revision:
                return False
        elif item.source_revision != row[0]:
            return False
    return True
