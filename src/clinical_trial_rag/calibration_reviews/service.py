from __future__ import annotations

import hashlib
import json
import sqlite3
import threading
import unicodedata
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from clinical_trial_rag.evidence_brief_builder import (
    CalibrationApplicability,
    CalibrationPolicy,
    CalibrationSnapshot,
    fit_temperature_scaler,
)

from .contracts import (
    BatchAlreadyWithdrawnError,
    CalibrationContext,
    CalibrationReviewError,
    CalibrationVersionRecord,
    ReviewBatchApplyResult,
    ReviewBatchConflictError,
    ReviewBatchInput,
    ReviewBatchRecord,
    ReviewSampleRecord,
    ReviewWithdrawalResult,
    UnknownReviewBatchError,
)


def _cjk_bigrams(text: str) -> list[str]:
    normalized = unicodedata.normalize("NFKC", text).lower()
    cleaned = "".join(ch if (ch.isalnum() or ch.isspace()) else " " for ch in normalized)
    tokens: list[str] = []
    buffer = ""
    for ch in cleaned:
        if "一" <= ch <= "鿿" or "㐀" <= ch <= "䶿":
            if buffer:
                tokens.append(buffer)
                buffer = ""
            tokens.append(ch)
        elif ch.isspace():
            if buffer:
                tokens.append(buffer)
                buffer = ""
        else:
            buffer += ch
    if buffer:
        tokens.append(buffer)
    bigrams: list[str] = []
    run: list[str] = []
    for token in tokens:
        if len(token) == 1:
            run.append(token)
            continue
        for idx in range(len(run) - 1):
            bigrams.append(run[idx] + run[idx + 1])
        if run:
            bigrams.append(run[-1] + token)
        run = []
        bigrams.append(token)
    for idx in range(len(run) - 1):
        bigrams.append(run[idx] + run[idx + 1])
    return sorted({bigram for bigram in bigrams if bigram})


def normalize_form(query: str) -> tuple[str, str]:
    """Map a question onto a stable form signature shared across sites and rephrasings."""
    bigrams = _cjk_bigrams(query)
    digest = hashlib.sha256(json.dumps(bigrams, ensure_ascii=False).encode("utf-8")).hexdigest()[:20]
    readable = " ".join(bigrams[:24])
    return digest, readable


class CalibrationReviewService:
    """Versioned review-driven recalibration with withdrawal invalidation and atomic per-receipt pinning."""

    def __init__(
        self,
        db_path: str | Path,
        policy: CalibrationPolicy | None = None,
        acl_tier_resolver: Callable[[str, str, str], str] | None = None,
    ) -> None:
        self.db_path = Path(db_path)
        self.policy = policy or CalibrationPolicy()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._acl_tier_resolver = acl_tier_resolver
        self._lock = threading.RLock()
        self._initialize_schema()

    # ---------------------------------------------------------------- sqlite plumbing
    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            with conn:
                yield conn
        finally:
            conn.close()

    def _initialize_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS calibration_review_batches (
                    batch_id TEXT PRIMARY KEY,
                    fingerprint TEXT NOT NULL,
                    site_id TEXT NOT NULL,
                    protocol_id TEXT NOT NULL,
                    tier TEXT NOT NULL,
                    reviewer TEXT NOT NULL,
                    reviewed_at TEXT NOT NULL,
                    sample_count INTEGER NOT NULL,
                    applied_versions_json TEXT NOT NULL DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    withdrawn INTEGER NOT NULL DEFAULT 0,
                    withdrawn_at TEXT,
                    withdrawal_reason TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_review_batches_scope
                ON calibration_review_batches (site_id, protocol_id, tier, withdrawn);

                CREATE TABLE IF NOT EXISTS calibration_review_samples (
                    batch_id TEXT NOT NULL,
                    sample_id TEXT NOT NULL,
                    site_id TEXT NOT NULL,
                    protocol_id TEXT NOT NULL,
                    tier TEXT NOT NULL,
                    query TEXT NOT NULL,
                    form_key TEXT NOT NULL,
                    form_normalized TEXT NOT NULL,
                    raw_logit REAL NOT NULL,
                    system_decision TEXT NOT NULL,
                    verdict TEXT NOT NULL,
                    label INTEGER NOT NULL,
                    reviewer TEXT NOT NULL,
                    reviewed_at TEXT NOT NULL,
                    withdrawn INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (batch_id, sample_id)
                );

                CREATE INDEX IF NOT EXISTS idx_review_samples_scope
                ON calibration_review_samples (site_id, protocol_id, tier, form_key, withdrawn);

                CREATE TABLE IF NOT EXISTS calibration_versions (
                    version_id TEXT PRIMARY KEY,
                    scope TEXT NOT NULL,
                    site_id TEXT,
                    protocol_id TEXT NOT NULL,
                    tier TEXT NOT NULL,
                    status TEXT NOT NULL,
                    temperature REAL NOT NULL,
                    sample_count INTEGER NOT NULL,
                    metrics_json TEXT NOT NULL,
                    source_batch_ids_json TEXT NOT NULL,
                    policy_version TEXT NOT NULL,
                    predecessor_version_id TEXT,
                    version_seq INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    revoked_at TEXT,
                    revocation_reason TEXT NOT NULL DEFAULT ''
                );

                CREATE INDEX IF NOT EXISTS idx_versions_scope
                ON calibration_versions (scope, site_id, protocol_id, tier, status, version_seq);

                CREATE TABLE IF NOT EXISTS calibration_review_audit (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    action TEXT NOT NULL,
                    batch_id TEXT NOT NULL,
                    detail_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                """
            )

    @staticmethod
    def _utc_now_iso() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    @staticmethod
    def _compute_fingerprint(batch: ReviewBatchInput) -> str:
        payload = {
            "site_id": batch.site_id,
            "protocol_id": batch.protocol_id,
            "tier": batch.tier,
            "reviewer": batch.reviewer,
            "reviewed_at": batch.reviewed_at,
            "samples": [
                {
                    "sample_id": sample.sample_id,
                    "query": sample.query,
                    "raw_logit": round(float(sample.raw_logit), 9),
                    "system_decision": sample.system_decision,
                    "verdict": sample.verdict,
                    "receipt_id": sample.receipt_id,
                }
                for sample in sorted(batch.samples, key=lambda item: item.sample_id)
            ],
        }
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]

    # ---------------------------------------------------------------- row mappers
    @staticmethod
    def _row_to_version(row: sqlite3.Row) -> CalibrationVersionRecord:
        return CalibrationVersionRecord(
            version_id=str(row["version_id"]),
            scope=str(row["scope"]),
            site_id=str(row["site_id"]) if row["site_id"] is not None else None,
            protocol_id=str(row["protocol_id"]),
            tier=str(row["tier"]),
            status=str(row["status"]),
            temperature=float(row["temperature"]),
            sample_count=int(row["sample_count"]),
            metrics=json.loads(row["metrics_json"]),
            source_batch_ids=tuple(json.loads(row["source_batch_ids_json"])),
            policy_version=str(row["policy_version"]),
            predecessor_version_id=(
                str(row["predecessor_version_id"]) if row["predecessor_version_id"] is not None else None
            ),
            version_seq=int(row["version_seq"]),
            created_at=str(row["created_at"]),
            revoked_at=str(row["revoked_at"]) if row["revoked_at"] is not None else None,
            revocation_reason=str(row["revocation_reason"]),
        )

    @staticmethod
    def _row_to_batch(row: sqlite3.Row) -> ReviewBatchRecord:
        return ReviewBatchRecord(
            batch_id=str(row["batch_id"]),
            fingerprint=str(row["fingerprint"]),
            site_id=str(row["site_id"]),
            protocol_id=str(row["protocol_id"]),
            tier=str(row["tier"]),
            reviewer=str(row["reviewer"]),
            reviewed_at=str(row["reviewed_at"]),
            sample_count=int(row["sample_count"]),
            applied_versions=json.loads(row["applied_versions_json"]),
            created_at=str(row["created_at"]),
            withdrawn=bool(row["withdrawn"]),
            withdrawn_at=str(row["withdrawn_at"]) if row["withdrawn_at"] is not None else None,
            withdrawal_reason=str(row["withdrawal_reason"]),
        )

    @staticmethod
    def _row_to_sample(row: sqlite3.Row) -> ReviewSampleRecord:
        return ReviewSampleRecord(
            batch_id=str(row["batch_id"]),
            sample_id=str(row["sample_id"]),
            site_id=str(row["site_id"]),
            protocol_id=str(row["protocol_id"]),
            tier=str(row["tier"]),
            query=str(row["query"]),
            form_key=str(row["form_key"]),
            form_normalized=str(row["form_normalized"]),
            raw_logit=float(row["raw_logit"]),
            system_decision=str(row["system_decision"]),
            verdict=str(row["verdict"]),
            label=int(row["label"]),
            reviewer=str(row["reviewer"]),
            reviewed_at=str(row["reviewed_at"]),
            withdrawn=bool(row["withdrawn"]),
        )

    # ---------------------------------------------------------------- public reads
    def list_versions(
        self,
        site_id: str | None = None,
        protocol_id: str | None = None,
        tier: str | None = None,
        include_revoked: bool = True,
    ) -> list[CalibrationVersionRecord]:
        clauses = ["1 = 1"]
        params: list[Any] = []
        if site_id is not None:
            clauses.append("site_id = ?")
            params.append(site_id)
        if protocol_id is not None:
            clauses.append("protocol_id = ?")
            params.append(protocol_id)
        if tier is not None:
            clauses.append("tier = ?")
            params.append(tier)
        if not include_revoked:
            clauses.append("status != 'REVOKED'")
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM calibration_versions WHERE {' AND '.join(clauses)} "
                "ORDER BY protocol_id, tier, scope, version_seq",
                params,
            ).fetchall()
        return [self._row_to_version(row) for row in rows]

    def get_version(self, version_id: str) -> CalibrationVersionRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM calibration_versions WHERE version_id = ?",
                (version_id,),
            ).fetchone()
        return self._row_to_version(row) if row is not None else None

    def list_batches(self, include_withdrawn: bool = True) -> list[ReviewBatchRecord]:
        with self._connect() as conn:
            sql = "SELECT * FROM calibration_review_batches"
            if not include_withdrawn:
                sql += " WHERE withdrawn = 0"
            rows = conn.execute(sql + " ORDER BY created_at, batch_id").fetchall()
        return [self._row_to_batch(row) for row in rows]

    def get_batch(self, batch_id: str) -> ReviewBatchRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM calibration_review_batches WHERE batch_id = ?",
                (batch_id,),
            ).fetchone()
        return self._row_to_batch(row) if row is not None else None

    def list_samples(
        self,
        site_id: str | None = None,
        protocol_id: str | None = None,
        tier: str | None = None,
        include_withdrawn: bool = False,
    ) -> list[ReviewSampleRecord]:
        clauses = ["1 = 1"]
        params: list[Any] = []
        if site_id is not None:
            clauses.append("site_id = ?")
            params.append(site_id)
        if protocol_id is not None:
            clauses.append("protocol_id = ?")
            params.append(protocol_id)
        if tier is not None:
            clauses.append("tier = ?")
            params.append(tier)
        if not include_withdrawn:
            clauses.append("withdrawn = 0")
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM calibration_review_samples WHERE {' AND '.join(clauses)} "
                "ORDER BY reviewed_at, batch_id, sample_id",
                params,
            ).fetchall()
        return [self._row_to_sample(row) for row in rows]

    def list_audit_events(self, batch_id: str | None = None) -> list[dict[str, Any]]:
        with self._connect() as conn:
            if batch_id is None:
                rows = conn.execute("SELECT * FROM calibration_review_audit ORDER BY event_id").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM calibration_review_audit WHERE batch_id = ? ORDER BY event_id",
                    (batch_id,),
                ).fetchall()
        return [
            {
                "event_id": int(row["event_id"]),
                "action": str(row["action"]),
                "batch_id": str(row["batch_id"]),
                "detail": json.loads(row["detail_json"]),
                "created_at": str(row["created_at"]),
            }
            for row in rows
        ]

    # ---------------------------------------------------------------- batch lifecycle
    def apply_review_batch(self, batch: ReviewBatchInput) -> ReviewBatchApplyResult:
        """Apply a review batch exactly once; byte-identical replays are inert, conflicts rejected."""
        fingerprint = self._compute_fingerprint(batch)
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                existing = conn.execute(
                    "SELECT * FROM calibration_review_batches WHERE batch_id = ?",
                    (batch.batch_id,),
                ).fetchone()
                if existing is not None:
                    record = self._row_to_batch(existing)
                    if record.fingerprint != fingerprint:
                        raise ReviewBatchConflictError(batch.batch_id, record.fingerprint, fingerprint)
                    return self._replay_result(conn, record)

                self._insert_batch_rows(conn, batch, fingerprint)
                applied = self._recompute_scope(conn, batch.site_id, batch.protocol_id, batch.tier)
                conn.execute(
                    "UPDATE calibration_review_batches SET applied_versions_json = ? WHERE batch_id = ?",
                    (json.dumps(applied, ensure_ascii=False), batch.batch_id),
                )
                created = tuple(v for v in applied.values() if v)
                result = self._build_apply_result(
                    conn, batch, fingerprint, applied=applied, replay=False, created_versions=created
                )
                self._audit(conn, "APPLY_REVIEW_BATCH", batch.batch_id, result.to_dict())
                return result

    def _insert_batch_rows(
        self,
        conn: sqlite3.Connection,
        batch: ReviewBatchInput,
        fingerprint: str,
    ) -> None:
        created_at = self._utc_now_iso()
        conn.execute(
            """
            INSERT INTO calibration_review_batches (
                batch_id, fingerprint, site_id, protocol_id, tier, reviewer,
                reviewed_at, sample_count, applied_versions_json, created_at,
                withdrawn, withdrawn_at, withdrawal_reason
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, '{}', ?, 0, NULL, '')
            """,
            (
                batch.batch_id,
                fingerprint,
                batch.site_id,
                batch.protocol_id,
                batch.tier,
                batch.reviewer,
                batch.reviewed_at,
                len(batch.samples),
                created_at,
            ),
        )
        for sample in batch.samples:
            form_key = sample.form_key or normalize_form(sample.query)[0]
            form_normalized = sample.form_normalized or normalize_form(sample.query)[1]
            conn.execute(
                """
                INSERT INTO calibration_review_samples (
                    batch_id, sample_id, site_id, protocol_id, tier, query,
                    form_key, form_normalized, raw_logit, system_decision, verdict,
                    label, reviewer, reviewed_at, withdrawn
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                """,
                (
                    batch.batch_id,
                    sample.sample_id,
                    batch.site_id,
                    batch.protocol_id,
                    batch.tier,
                    sample.query,
                    form_key,
                    form_normalized,
                    float(sample.raw_logit),
                    sample.system_decision,
                    sample.verdict,
                    sample.label,
                    batch.reviewer,
                    batch.reviewed_at,
                ),
            )

    def _recompute_scope(
        self,
        conn: sqlite3.Connection,
        site_id: str,
        protocol_id: str,
        tier: str,
    ) -> dict[str, str | None]:
        """Refit this site's own version (if viable) and the cross-site shared version."""
        site_samples = self._collect_samples(conn, protocol_id, tier, site_id=site_id)
        shared_samples = self._collect_samples(conn, protocol_id, tier, site_id=None)
        applied: dict[str, str | None] = {"site": None, "shared": None}
        if len(site_samples) >= self.policy.min_calibration_samples:
            applied["site"] = self._refit_scope(conn, "SITE", site_id, protocol_id, tier, site_samples)
        else:
            self._revoke_active_for_insufficiency(conn, "SITE", site_id, protocol_id, tier)
        if len(shared_samples) >= self.policy.min_calibration_samples:
            applied["shared"] = self._refit_scope(conn, "SHARED", None, protocol_id, tier, shared_samples)
        else:
            self._revoke_active_for_insufficiency(conn, "SHARED", None, protocol_id, tier)
        return applied

    def _collect_samples(
        self,
        conn: sqlite3.Connection,
        protocol_id: str,
        tier: str,
        site_id: str | None,
    ) -> list[ReviewSampleRecord]:
        clauses = ["protocol_id = ?", "tier = ?", "withdrawn = 0"]
        params: list[Any] = [protocol_id, tier]
        if site_id is not None:
            clauses.append("site_id = ?")
            params.append(site_id)
        rows = conn.execute(
            f"SELECT * FROM calibration_review_samples WHERE {' AND '.join(clauses)} "
            "ORDER BY reviewed_at, batch_id, sample_id",
            params,
        ).fetchall()
        return [self._row_to_sample(row) for row in rows]

    def _refit_scope(
        self,
        conn: sqlite3.Connection,
        scope: str,
        site_id: str | None,
        protocol_id: str,
        tier: str,
        samples: list[ReviewSampleRecord],
    ) -> str:
        active = self._active_version(conn, scope, site_id, protocol_id, tier)
        predecessor = active.version_id if active is not None else None
        if active is not None:
            conn.execute(
                "UPDATE calibration_versions SET status = 'SUPERSEDED' WHERE version_id = ?",
                (active.version_id,),
            )
        metrics = fit_temperature_scaler(
            logits=[sample.raw_logit for sample in samples],
            labels=[sample.label for sample in samples],
            min_temp=self.policy.min_temperature,
            max_temp=self.policy.max_temperature,
            num_bins=self.policy.ece_num_bins,
        ).to_dict()
        batch_ids = tuple(sorted({sample.batch_id for sample in samples}))
        seq = self._max_seq(conn, scope, site_id, protocol_id, tier) + 1
        version_id = f"CALV-{scope}-{site_id or 'ALL'}-{uuid.uuid4().hex[:8].upper()}"
        conn.execute(
            """
            INSERT INTO calibration_versions (
                version_id, scope, site_id, protocol_id, tier, status, temperature,
                sample_count, metrics_json, source_batch_ids_json, policy_version,
                predecessor_version_id, version_seq, created_at, revoked_at, revocation_reason
            ) VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?, ?, ?, ?, ?, ?, ?, ?, NULL, '')
            """,
            (
                version_id,
                scope,
                site_id,
                protocol_id,
                tier,
                float(metrics["temperature"]),
                len(samples),
                json.dumps(metrics, ensure_ascii=False, sort_keys=True),
                json.dumps(list(batch_ids), ensure_ascii=False),
                self.policy.policy_version,
                predecessor,
                seq,
                self._utc_now_iso(),
            ),
        )
        return version_id

    def _active_version(
        self,
        conn: sqlite3.Connection,
        scope: str,
        site_id: str | None,
        protocol_id: str,
        tier: str,
    ) -> CalibrationVersionRecord | None:
        sql = (
            "SELECT * FROM calibration_versions WHERE scope = ? AND protocol_id = ? AND tier = ? "
            "AND status = 'ACTIVE'"
        )
        params: list[Any] = [scope, protocol_id, tier]
        if site_id is not None:
            sql += " AND site_id = ?"
            params.append(site_id)
        else:
            sql += " AND site_id IS NULL"
        row = conn.execute(sql + " ORDER BY version_seq DESC LIMIT 1", params).fetchone()
        return self._row_to_version(row) if row is not None else None

    def _max_seq(
        self,
        conn: sqlite3.Connection,
        scope: str,
        site_id: str | None,
        protocol_id: str,
        tier: str,
    ) -> int:
        sql = "SELECT MAX(version_seq) FROM calibration_versions WHERE scope = ? AND protocol_id = ? AND tier = ?"
        params: list[Any] = [scope, protocol_id, tier]
        if site_id is not None:
            sql += " AND site_id = ?"
            params.append(site_id)
        else:
            sql += " AND site_id IS NULL"
        row = conn.execute(sql, params).fetchone()
        return int(row[0]) if row is not None and row[0] is not None else 0

    def _revoke_active_for_insufficiency(
        self,
        conn: sqlite3.Connection,
        scope: str,
        site_id: str | None,
        protocol_id: str,
        tier: str,
    ) -> None:
        active = self._active_version(conn, scope, site_id, protocol_id, tier)
        if active is None:
            return
        conn.execute(
            "UPDATE calibration_versions SET status = 'REVOKED', revoked_at = ?, revocation_reason = ? "
            "WHERE version_id = ?",
            (self._utc_now_iso(), "INSUFFICIENT_ACTIVE_REVIEW_SAMPLES", active.version_id),
        )

    def _replay_result(
        self, conn: sqlite3.Connection, record: ReviewBatchRecord
    ) -> ReviewBatchApplyResult:
        site = self._active_version(conn, "SITE", record.site_id, record.protocol_id, record.tier)
        shared = self._active_version(conn, "SHARED", None, record.protocol_id, record.tier)
        site_samples = self._collect_samples(conn, record.protocol_id, record.tier, site_id=record.site_id)
        shared_samples = self._collect_samples(conn, record.protocol_id, record.tier, site_id=None)
        return ReviewBatchApplyResult(
            batch_id=record.batch_id,
            fingerprint=record.fingerprint,
            applied=False,
            replay=True,
            reason_code="REPLAY_IDENTICAL_BATCH_NO_EFFECT",
            site_version_id=site.version_id if site is not None else None,
            shared_version_id=shared.version_id if shared is not None else None,
            site_sample_count=len(site_samples),
            shared_sample_count=len(shared_samples),
            version_status=site.status if site is not None else ("SHARED_ONLY" if shared else "NONE"),
            site_metrics=site.metrics if site is not None else {},
            shared_metrics=shared.metrics if shared is not None else {},
        )

    def _build_apply_result(
        self,
        conn: sqlite3.Connection,
        batch: ReviewBatchInput,
        fingerprint: str,
        *,
        applied: dict[str, str | None],
        replay: bool,
        created_versions: tuple[str, ...],
    ) -> ReviewBatchApplyResult:
        site = self._active_version(conn, "SITE", batch.site_id, batch.protocol_id, batch.tier)
        shared = self._active_version(conn, "SHARED", None, batch.protocol_id, batch.tier)
        site_samples = self._collect_samples(conn, batch.protocol_id, batch.tier, site_id=batch.site_id)
        shared_samples = self._collect_samples(conn, batch.protocol_id, batch.tier, site_id=None)
        return ReviewBatchApplyResult(
            batch_id=batch.batch_id,
            fingerprint=fingerprint,
            applied=not replay,
            replay=replay,
            reason_code="APPLIED_NEW_REVIEW_BATCH" if not replay else "REPLAY_IDENTICAL_BATCH_NO_EFFECT",
            site_version_id=applied.get("site") or (site.version_id if site is not None else None),
            shared_version_id=applied.get("shared") or (shared.version_id if shared is not None else None),
            site_sample_count=len(site_samples),
            shared_sample_count=len(shared_samples),
            version_status=site.status if site is not None else ("SHARED_ONLY" if shared is not None else "NONE"),
            revoked_version_ids=(),
            site_metrics=site.metrics if site is not None else {},
            shared_metrics=shared.metrics if shared is not None else {},
        )

    # ---------------------------------------------------------------- withdrawal
    def withdraw_review_batch(self, batch_id: str, reason: str = "") -> ReviewWithdrawalResult:
        """Withdraw a review batch; versions sourced from it are revoked and rebuilt from survivors."""
        with self._lock:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE;")
                row = conn.execute(
                    "SELECT * FROM calibration_review_batches WHERE batch_id = ?",
                    (batch_id,),
                ).fetchone()
                if row is None:
                    raise UnknownReviewBatchError(batch_id)
                record = self._row_to_batch(row)
                if record.withdrawn:
                    raise BatchAlreadyWithdrawnError(batch_id)

                withdrawn_at = self._utc_now_iso()
                conn.execute(
                    "UPDATE calibration_review_batches SET withdrawn = 1, withdrawn_at = ?, "
                    "withdrawal_reason = ? WHERE batch_id = ?",
                    (withdrawn_at, reason, batch_id),
                )
                conn.execute(
                    "UPDATE calibration_review_samples SET withdrawn = 1 WHERE batch_id = ?",
                    (batch_id,),
                )
                revoked, affected_sites = self._revoke_versions_from_batch(conn, batch_id, withdrawn_at)
                self._recompute_scope(conn, record.site_id, record.protocol_id, record.tier)
                result = ReviewWithdrawalResult(
                    batch_id=batch_id,
                    withdrawn=True,
                    already_withdrawn=False,
                    revoked_version_ids=tuple(sorted(revoked)),
                    affected_site_ids=tuple(sorted(affected_sites)),
                    reason_code="WITHDRAWN_REVOKED_PROVENANCE" if revoked else "WITHDRAWN_NO_VERSION_DEPENDED",
                    withdrawal_reason=reason,
                )
                self._audit(conn, "WITHDRAW_REVIEW_BATCH", batch_id, result.to_dict())
                return result

    def _revoke_versions_from_batch(
        self, conn: sqlite3.Connection, batch_id: str, at: str
    ) -> tuple[list[str], list[str]]:
        rows = conn.execute(
            "SELECT * FROM calibration_versions WHERE status != 'REVOKED' ORDER BY version_seq"
        ).fetchall()
        revoked: list[str] = []
        sites: list[str] = []
        for row in rows:
            version = self._row_to_version(row)
            if batch_id not in version.source_batch_ids:
                continue
            conn.execute(
                "UPDATE calibration_versions SET status = 'REVOKED', revoked_at = ?, revocation_reason = ? "
                "WHERE version_id = ?",
                (at, "PROVENANCE_REVIEW_BATCH_WITHDRAWN", version.version_id),
            )
            revoked.append(version.version_id)
            if version.site_id is not None:
                sites.append(version.site_id)
        return revoked, sites

    # ---------------------------------------------------------------- per-query calibration
    @contextmanager
    def calibrated_query(self) -> Iterator[None]:
        """Hold the calibration lock across snapshot capture and answer synthesis (no mid-receipt switch)."""
        with self._lock:
            yield

    def build_calibration_context(
        self,
        *,
        protocol_id: str,
        site_id: str,
        user_id: str,
        query: str,
    ) -> CalibrationContext:
        """Capture one immutable calibration snapshot + applicability ruling for this receipt."""
        with self._lock:
            with self._connect() as conn:
                tier = self._resolve_calibration_tier(protocol_id, site_id, user_id)
                snapshot, _selection = self._select_snapshot(conn, protocol_id, site_id, tier)
                applicability = self._evaluate_applicability(
                    conn,
                    protocol_id=protocol_id,
                    site_id=site_id,
                    tier=tier,
                    query=query,
                    shared_used=snapshot.selection_reason.startswith("SHARED_VERSION"),
                )
        return CalibrationContext(snapshot=snapshot, applicability=applicability, calibration_tier=tier)

    def _resolve_calibration_tier(self, protocol_id: str, site_id: str, user_id: str) -> str:
        if self._acl_tier_resolver is None:
            return "PUBLIC_PROTOCOL"
        try:
            resolved = str(self._acl_tier_resolver(protocol_id, site_id, user_id)).upper()
        except Exception:  # resolver failures must never widen access
            return "PUBLIC_PROTOCOL"
        if resolved not in {"PUBLIC_PROTOCOL", "SITE_BLINDED"}:
            return "PUBLIC_PROTOCOL"
        return resolved

    def _select_snapshot(
        self, conn: sqlite3.Connection, protocol_id: str, site_id: str, tier: str
    ) -> tuple[CalibrationSnapshot, str]:
        site_samples = self._collect_samples(conn, protocol_id, tier, site_id=site_id)
        site_version = self._active_version(conn, "SITE", site_id, protocol_id, tier)
        # A site only earns its own calibration once it has reviewed a real quorum of samples;
        # below that quorum it rides the shared pool (and is subject to the per-form ruling).
        if site_version is not None and len(site_samples) >= self.policy.min_site_review_samples:
            return self._to_snapshot(site_version, "ACTIVE_SITE_VERSION"), "ACTIVE_SITE_VERSION"
        shared_version = self._active_version(conn, "SHARED", None, protocol_id, tier)
        if shared_version is not None:
            return (
                self._to_snapshot(shared_version, "SHARED_VERSION_LOCAL_SAMPLES_INSUFFICIENT"),
                "SHARED_VERSION_LOCAL_SAMPLES_INSUFFICIENT",
            )
        return (
            CalibrationSnapshot(
                version_id=self.policy.baseline_calibration_version_id,
                temperature=self.policy.default_temperature,
                policy_version=self.policy.policy_version,
                min_calibrated_confidence=self.policy.min_calibrated_confidence,
                ood_energy_threshold=self.policy.ood_energy_threshold,
                ood_lexical_overlap_floor=self.policy.ood_lexical_overlap_floor,
                provenance_batch_ids=(),
                revoked=False,
                selection_reason="BASELINE_FALLBACK",
            ),
            "BASELINE_FALLBACK",
        )

    def _to_snapshot(self, version: CalibrationVersionRecord, reason: str) -> CalibrationSnapshot:
        return CalibrationSnapshot(
            version_id=version.version_id,
            temperature=version.temperature,
            policy_version=self.policy.policy_version,
            min_calibrated_confidence=self.policy.min_calibrated_confidence,
            ood_energy_threshold=self.policy.ood_energy_threshold,
            ood_lexical_overlap_floor=self.policy.ood_lexical_overlap_floor,
            provenance_batch_ids=version.source_batch_ids,
            revoked=version.status == "REVOKED",
            selection_reason=reason,
        )

    def _evaluate_applicability(
        self,
        conn: sqlite3.Connection,
        *,
        protocol_id: str,
        site_id: str,
        tier: str,
        query: str,
        shared_used: bool,
    ) -> CalibrationApplicability:
        form_key, form_normalized = normalize_form(query)
        local_samples = self._collect_samples(conn, protocol_id, tier, site_id=site_id)
        shared_samples = self._collect_samples(conn, protocol_id, tier, site_id=None)
        if shared_used:
            shared_samples = [s for s in shared_samples if s.site_id != site_id]
        local_form = [s for s in local_samples if s.form_key == form_key]
        pooled_form = [s for s in shared_samples if s.form_key == form_key]
        local_mis = sum(1 for s in local_form if s.label == 0)
        pooled_mis = sum(1 for s in pooled_form if s.label == 0)
        local_rate = (local_mis / len(local_form)) if local_form else 0.0
        pooled_rate = (pooled_mis / len(pooled_form)) if pooled_form else 0.0

        if not shared_used:
            status, deferred, reason = "SITE_OR_BASELINE_CALIBRATION", False, "NOT_USING_SHARED_CALIBRATION"
        elif not local_form:
            status, deferred, reason = (
                "SHARED_CALIBRATION_UPHELD",
                False,
                "NO_LOCAL_EVIDENCE_FOR_FORM_SHARED_SUSTAINS_ANSWER",
            )
        elif len(local_form) < self.policy.min_form_review_samples and local_mis > 0:
            status, deferred, reason = (
                "DEFERRED_LOCAL_FORM_MISJUDGMENT_UNPROVEN",
                True,
                "LOCAL_MISJUDGMENT_WITH_INSUFFICIENT_REVIEW_QUORUM",
            )
        elif local_rate > self.policy.max_form_misjudgment_rate:
            status, deferred, reason = (
                "DEFERRED_LOCAL_FORM_FREQUENT_MISJUDGMENT",
                True,
                "LOCAL_MISJUDGMENT_RATE_EXCEEDS_THRESHOLD",
            )
        elif local_mis > 0:
            # Some local misjudgments on this exact form, but not yet enough local reviews to fit a
            # site version — do not silently ride the shared calibration past a known local error.
            status, deferred, reason = (
                "DEFERRED_LOCAL_FORM_MISJUDGMENT_UNPROVEN",
                True,
                "LOCAL_MISJUDGMENT_WITH_INSUFFICIENT_REVIEW_QUORUM",
            )
        else:
            status, deferred, reason = (
                "SHARED_CALIBRATION_UPHELD",
                False,
                "LOCAL_FORM_REVIEW_WITHIN_TOLERANCE",
            )

        return CalibrationApplicability(
            status=status,
            shared_calibration_used=shared_used,
            deferred=deferred,
            reason_code=reason,
            form_key=form_key,
            form_normalized=form_normalized,
            site_review_samples=len(local_samples),
            global_review_samples=len(shared_samples),
            site_form_samples=len(local_form),
            site_form_misjudgments=local_mis,
            global_form_samples=len(pooled_form),
            global_form_misjudgments=pooled_mis,
            site_form_misjudgment_rate=local_rate,
            global_form_misjudgment_rate=pooled_rate,
            min_site_review_samples=self.policy.min_site_review_samples,
            min_form_review_samples=self.policy.min_form_review_samples,
            max_form_misjudgment_rate=self.policy.max_form_misjudgment_rate,
        )

    # ---------------------------------------------------------------- audit
    def _audit(
        self,
        conn: sqlite3.Connection,
        action: str,
        batch_id: str,
        detail: dict[str, Any],
    ) -> None:
        conn.execute(
            """
            INSERT INTO calibration_review_audit (action, batch_id, detail_json, created_at)
            VALUES (?, ?, ?, ?)
            """,
            (action, batch_id, json.dumps(detail, ensure_ascii=False, sort_keys=True), self._utc_now_iso()),
        )
