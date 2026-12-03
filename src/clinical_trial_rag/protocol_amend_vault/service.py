from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator

from .contracts import (
    AmendmentDiffReport,
    AmendmentValidationError,
    EffectiveProtocolSnapshot,
    ProtocolAmendment,
    ProtocolClause,
    TimeBucketSummary,
)


def normalize_to_utc(timestamp_str: str) -> tuple[str, int]:
    """TRAP-11: parse mixed 'Z' and explicit offset timestamps into canonical UTC ISO & epoch."""
    raw = str(timestamp_str).strip()
    if not raw:
        raise AmendmentValidationError("Timestamp must not be empty")
    normalized_input = f"{raw[:-1]}+00:00" if raw.endswith(("Z", "z")) else raw
    try:
        parsed = datetime.fromisoformat(normalized_input)
    except ValueError as exc:
        raise AmendmentValidationError(f"Invalid ISO-8601 timestamp '{timestamp_str}'") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise AmendmentValidationError(
            f"Naive timestamp without explicit timezone offset is rejected: '{timestamp_str}'"
        )
    utc_dt = parsed.astimezone(timezone.utc)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ"), int(utc_dt.timestamp())


def utc_bucket_key(timestamp_str: str, bucket_minutes: int = 60) -> str:
    """TRAP-11: assign equivalent Z and +08:00 instants to the exact same UTC time bucket."""
    if bucket_minutes < 1 or 1440 % bucket_minutes != 0:
        raise AmendmentValidationError("bucket_minutes must divide 1440 cleanly and be >= 1")
    _, epoch = normalize_to_utc(timestamp_str)
    bucket_seconds = bucket_minutes * 60
    floored = (epoch // bucket_seconds) * bucket_seconds
    return datetime.fromtimestamp(floored, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ProtocolAmendVaultService:
    """SQLite WAL repository for ethics-approved protocol amendments and time-cut snapshots."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            with conn:
                yield conn
        finally:
            conn.close()

    def _initialize_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS protocol_amendments (
                    protocol_id TEXT NOT NULL,
                    amendment_id TEXT NOT NULL,
                    ethics_approval_no TEXT NOT NULL,
                    effective_at_utc TEXT NOT NULL,
                    effective_epoch INTEGER NOT NULL,
                    supersedes TEXT,
                    summary TEXT NOT NULL,
                    revision_digest TEXT NOT NULL,
                    PRIMARY KEY (protocol_id, amendment_id)
                );

                CREATE INDEX IF NOT EXISTS idx_amendments_effective
                ON protocol_amendments (protocol_id, effective_epoch);

                CREATE TABLE IF NOT EXISTS protocol_clauses (
                    protocol_id TEXT NOT NULL,
                    amendment_id TEXT NOT NULL,
                    clause_id TEXT NOT NULL,
                    section TEXT NOT NULL,
                    blinded_tier TEXT NOT NULL,
                    site_scope_json TEXT NOT NULL,
                    title TEXT NOT NULL,
                    text TEXT NOT NULL,
                    text_sha256 TEXT NOT NULL,
                    PRIMARY KEY (protocol_id, amendment_id, clause_id),
                    FOREIGN KEY (protocol_id, amendment_id)
                        REFERENCES protocol_amendments (protocol_id, amendment_id)
                        ON DELETE CASCADE
                );
                """
            )

    @staticmethod
    def _compute_revision_digest(
        protocol_id: str,
        amendment_id: str,
        effective_at_utc: str,
        clauses: Iterable[ProtocolClause],
    ) -> str:
        payload = {
            "protocol_id": protocol_id,
            "amendment_id": amendment_id,
            "effective_at_utc": effective_at_utc,
            "clauses": sorted(
                (
                    {
                        "clause_id": clause.clause_id,
                        "blinded_tier": clause.blinded_tier,
                        "site_scope": list(clause.site_scope),
                        "text_sha256": clause.text_sha256,
                    }
                    for clause in clauses
                ),
                key=lambda item: item["clause_id"],
            ),
        }
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]

    def ingest_amendment(
        self,
        protocol_id: str,
        amendment_id: str,
        ethics_approval_no: str,
        effective_at: str,
        summary: str,
        clauses_payload: Iterable[dict[str, Any]],
        supersedes: str | None = None,
    ) -> ProtocolAmendment:
        if not protocol_id.strip() or not amendment_id.strip():
            raise AmendmentValidationError("protocol_id and amendment_id must be non-empty")
        effective_utc, effective_epoch = normalize_to_utc(effective_at)
        parsed_clauses = tuple(
            ProtocolClause(
                protocol_id=protocol_id.strip(),
                amendment_id=amendment_id.strip(),
                clause_id=str(item["clause_id"]),
                section=str(item.get("section", "未分类")),
                blinded_tier=str(item.get("blinded_tier", "PUBLIC_PROTOCOL")),
                site_scope=tuple(str(site) for site in item.get("site_scope", [])),
                title=str(item.get("title", "")),
                text=str(item["text"]),
            )
            for item in clauses_payload
        )
        if not parsed_clauses:
            raise AmendmentValidationError(f"Amendment '{amendment_id}' must contain at least one clause")
        digest = self._compute_revision_digest(
            protocol_id=protocol_id.strip(),
            amendment_id=amendment_id.strip(),
            effective_at_utc=effective_utc,
            clauses=parsed_clauses,
        )
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO protocol_amendments (
                    protocol_id, amendment_id, ethics_approval_no, effective_at_utc,
                    effective_epoch, supersedes, summary, revision_digest
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(protocol_id, amendment_id) DO UPDATE SET
                    ethics_approval_no = excluded.ethics_approval_no,
                    effective_at_utc = excluded.effective_at_utc,
                    effective_epoch = excluded.effective_epoch,
                    supersedes = excluded.supersedes,
                    summary = excluded.summary,
                    revision_digest = excluded.revision_digest
                """,
                (
                    protocol_id.strip(),
                    amendment_id.strip(),
                    ethics_approval_no.strip(),
                    effective_utc,
                    effective_epoch,
                    supersedes.strip() if supersedes else None,
                    summary.strip(),
                    digest,
                ),
            )
            conn.execute(
                "DELETE FROM protocol_clauses WHERE protocol_id = ? AND amendment_id = ?",
                (protocol_id.strip(), amendment_id.strip()),
            )
            conn.executemany(
                """
                INSERT INTO protocol_clauses (
                    protocol_id, amendment_id, clause_id, section, blinded_tier,
                    site_scope_json, title, text, text_sha256
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        clause.protocol_id,
                        clause.amendment_id,
                        clause.clause_id,
                        clause.section,
                        clause.blinded_tier,
                        json.dumps(list(clause.site_scope), ensure_ascii=False),
                        clause.title,
                        clause.text,
                        clause.text_sha256,
                    )
                    for clause in parsed_clauses
                ],
            )
        return self.get_amendment(protocol_id.strip(), amendment_id.strip())  # type: ignore[return-value]

    def _fetch_clauses(self, conn: sqlite3.Connection, protocol_id: str, amendment_id: str) -> tuple[ProtocolClause, ...]:
        rows = conn.execute(
            """
            SELECT * FROM protocol_clauses
            WHERE protocol_id = ? AND amendment_id = ?
            ORDER BY clause_id
            """,
            (protocol_id, amendment_id),
        ).fetchall()
        return tuple(
            ProtocolClause(
                protocol_id=str(row["protocol_id"]),
                amendment_id=str(row["amendment_id"]),
                clause_id=str(row["clause_id"]),
                section=str(row["section"]),
                blinded_tier=str(row["blinded_tier"]),
                site_scope=tuple(json.loads(row["site_scope_json"])),
                title=str(row["title"]),
                text=str(row["text"]),
                text_sha256=str(row["text_sha256"]),
            )
            for row in rows
        )

    def _row_to_amendment(self, conn: sqlite3.Connection, row: sqlite3.Row) -> ProtocolAmendment:
        protocol_id = str(row["protocol_id"])
        amendment_id = str(row["amendment_id"])
        clauses = self._fetch_clauses(conn, protocol_id, amendment_id)
        return ProtocolAmendment(
            protocol_id=protocol_id,
            amendment_id=amendment_id,
            ethics_approval_no=str(row["ethics_approval_no"]),
            effective_at_utc=str(row["effective_at_utc"]),
            effective_epoch=int(row["effective_epoch"]),
            supersedes=str(row["supersedes"]) if row["supersedes"] is not None else None,
            summary=str(row["summary"]),
            revision_digest=str(row["revision_digest"]),
            clauses=clauses,
        )

    def get_amendment(self, protocol_id: str, amendment_id: str) -> ProtocolAmendment | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM protocol_amendments WHERE protocol_id = ? AND amendment_id = ?",
                (protocol_id, amendment_id),
            ).fetchone()
            if row is None:
                return None
            return self._row_to_amendment(conn, row)

    def list_amendments(self, protocol_id: str) -> list[ProtocolAmendment]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM protocol_amendments
                WHERE protocol_id = ?
                ORDER BY effective_epoch ASC, amendment_id ASC
                """,
                (protocol_id,),
            ).fetchall()
            return [self._row_to_amendment(conn, row) for row in rows]

    def get_effective_snapshot(self, protocol_id: str, as_of_timestamp: str) -> EffectiveProtocolSnapshot:
        """TRAP-42: strictly truncate amendments to effective_epoch <= as_of_epoch (no future leakage)."""
        as_of_utc, as_of_epoch = normalize_to_utc(as_of_timestamp)
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM protocol_amendments
                WHERE protocol_id = ?
                ORDER BY effective_epoch ASC, amendment_id ASC
                """,
                (protocol_id,),
            ).fetchall()
            effective_rows = [row for row in rows if int(row["effective_epoch"]) <= as_of_epoch]
            future_rows = [row for row in rows if int(row["effective_epoch"]) > as_of_epoch]
            if not effective_rows:
                return EffectiveProtocolSnapshot(
                    protocol_id=protocol_id,
                    as_of_utc=as_of_utc,
                    as_of_epoch=as_of_epoch,
                    active_amendment=None,
                    superseded_amendment_ids=(),
                    excluded_future_amendment_ids=tuple(str(row["amendment_id"]) for row in future_rows),
                    clauses=(),
                )
            active = self._row_to_amendment(conn, effective_rows[-1])
            superseded_ids = tuple(str(row["amendment_id"]) for row in effective_rows[:-1])
            future_ids = tuple(str(row["amendment_id"]) for row in future_rows)
        return EffectiveProtocolSnapshot(
            protocol_id=protocol_id,
            as_of_utc=as_of_utc,
            as_of_epoch=as_of_epoch,
            active_amendment=active,
            superseded_amendment_ids=superseded_ids,
            excluded_future_amendment_ids=future_ids,
            clauses=active.clauses,
        )

    def group_amendments_by_utc_bucket(
        self,
        protocol_id: str,
        bucket_minutes: int = 60,
    ) -> list[TimeBucketSummary]:
        """TRAP-11: group mixed-timezone amendments into canonical UTC buckets."""
        amendments = self.list_amendments(protocol_id)
        buckets: dict[str, list[str]] = {}
        for amendment in amendments:
            bucket = utc_bucket_key(amendment.effective_at_utc, bucket_minutes=bucket_minutes)
            buckets.setdefault(bucket, []).append(amendment.amendment_id)
        return [
            TimeBucketSummary(
                bucket_utc=bucket,
                bucket_minutes=bucket_minutes,
                amendment_ids=tuple(sorted(ids)),
            )
            for bucket, ids in sorted(buckets.items())
        ]

    def diff_amendments(
        self,
        protocol_id: str,
        from_amendment_id: str,
        to_amendment_id: str,
    ) -> AmendmentDiffReport:
        source = self.get_amendment(protocol_id, from_amendment_id)
        target = self.get_amendment(protocol_id, to_amendment_id)
        if source is None or target is None:
            raise AmendmentValidationError(
                f"Cannot diff missing amendments: {from_amendment_id} -> {to_amendment_id}"
            )
        source_map = {clause.clause_id: clause.text_sha256 for clause in source.clauses}
        target_map = {clause.clause_id: clause.text_sha256 for clause in target.clauses}
        added = tuple(sorted(set(target_map) - set(source_map)))
        removed = tuple(sorted(set(source_map) - set(target_map)))
        shared = sorted(set(source_map) & set(target_map))
        modified = tuple(cid for cid in shared if source_map[cid] != target_map[cid])
        unchanged = tuple(cid for cid in shared if source_map[cid] == target_map[cid])
        return AmendmentDiffReport(
            protocol_id=protocol_id,
            from_amendment_id=from_amendment_id,
            to_amendment_id=to_amendment_id,
            added_clause_ids=added,
            removed_clause_ids=removed,
            modified_clause_ids=modified,
            unchanged_clause_ids=unchanged,
        )

    def load_seed_payload(self, payload: dict[str, Any]) -> int:
        count = 0
        for item in payload.get("amendments", []):
            self.ingest_amendment(
                protocol_id=str(item["protocol_id"]),
                amendment_id=str(item["amendment_id"]),
                ethics_approval_no=str(item.get("ethics_approval_no", "EC-UNKNOWN")),
                effective_at=str(item["effective_at"]),
                summary=str(item.get("summary", "")),
                clauses_payload=item.get("clauses", []),
                supersedes=item.get("supersedes"),
            )
            count += 1
        return count
