from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from clinical_trial_rag.citation_expiry_check import CitationExpiryReport
from clinical_trial_rag.evidence_brief_builder import EvidenceBrief

from .contracts import LedgerExportSummary, LedgerIntegrityReport, QueryReceiptRecord

GENESIS_HASH = "0" * 16


class CrcQueryLedgerService:
    """SQLite WAL query ledger with hash-chained receipts and atomic JSON snapshot export."""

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
            with conn:
                yield conn
        finally:
            conn.close()

    def _initialize_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS crc_query_receipts (
                    seq_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    receipt_id TEXT NOT NULL UNIQUE,
                    session_id TEXT NOT NULL,
                    turn_no INTEGER NOT NULL,
                    protocol_id TEXT NOT NULL,
                    site_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    as_of_utc TEXT NOT NULL,
                    raw_query TEXT NOT NULL,
                    rewritten_query TEXT NOT NULL,
                    active_amendment_id TEXT,
                    revision_digest TEXT NOT NULL,
                    acl_digest TEXT NOT NULL,
                    config_hash TEXT NOT NULL,
                    code_version TEXT NOT NULL,
                    cache_key TEXT NOT NULL,
                    cache_hit INTEGER NOT NULL,
                    refused INTEGER NOT NULL,
                    decision_code TEXT NOT NULL,
                    raw_confidence REAL NOT NULL,
                    calibrated_confidence REAL NOT NULL,
                    temperature_used REAL NOT NULL,
                    ood_energy REAL NOT NULL,
                    calibration_version_id TEXT NOT NULL,
                    calibration_used_json TEXT NOT NULL,
                    calibration_applicability_json TEXT NOT NULL,
                    decision_basis TEXT NOT NULL,
                    answer_summary TEXT NOT NULL,
                    citations_json TEXT NOT NULL,
                    expired_citations_json TEXT NOT NULL,
                    prev_receipt_sha256 TEXT NOT NULL,
                    receipt_sha256 TEXT NOT NULL,
                    recorded_at_utc TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_receipts_session
                ON crc_query_receipts (session_id, turn_no);

                CREATE INDEX IF NOT EXISTS idx_receipts_protocol
                ON crc_query_receipts (protocol_id, site_id, decision_code);
                """
            )

    @staticmethod
    def _utc_now_iso() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    @staticmethod
    def _compute_receipt_hash(payload: dict[str, Any], prev_hash: str) -> str:
        canonical = json.dumps({"prev": prev_hash, "payload": payload}, sort_keys=True, ensure_ascii=False)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]

    def append_receipt(
        self,
        brief: EvidenceBrief,
        expiry_report: CitationExpiryReport,
        raw_query: str,
        rewritten_query: str,
        config_hash: str,
        code_version: str,
    ) -> QueryReceiptRecord:
        receipt_id = f"RCP-{uuid.uuid4().hex[:12].upper()}"
        recorded_at = self._utc_now_iso()
        citations_list = [item.to_dict() for item in brief.citations]
        expired_list = [item.to_dict() for item in expiry_report.expired_citations]

        hash_payload = {
            "receipt_id": receipt_id,
            "session_id": brief.session_id,
            "turn_no": brief.turn_no,
            "protocol_id": brief.protocol_id,
            "site_id": brief.site_id,
            "user_id": brief.user_id,
            "as_of_utc": brief.as_of_utc,
            "active_amendment_id": brief.active_amendment_id,
            "revision_digest": brief.revision_digest,
            "acl_digest": brief.acl_digest,
            "config_hash": config_hash,
            "code_version": code_version,
            "cache_key": brief.cache_key,
            "decision_code": brief.decision_code,
            "refused": brief.refused,
            "raw_confidence": round(brief.raw_confidence, 6),
            "calibrated_confidence": round(brief.calibrated_confidence, 6),
            "temperature_used": round(brief.temperature_used, 6),
            "calibration_version_id": brief.calibration_version_id,
            "calibration_used": brief.calibration_used,
            "calibration_applicability": brief.calibration_applicability,
            "decision_basis": brief.decision_basis,
            "citations": citations_list,
            "expired_citations": expired_list,
        }

        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            last_row = conn.execute(
                "SELECT receipt_sha256 FROM crc_query_receipts ORDER BY seq_id DESC LIMIT 1"
            ).fetchone()
            prev_hash = str(last_row["receipt_sha256"]) if last_row is not None else GENESIS_HASH
            receipt_hash = self._compute_receipt_hash(hash_payload, prev_hash)
            conn.execute(
                """
                INSERT INTO crc_query_receipts (
                    receipt_id, session_id, turn_no, protocol_id, site_id, user_id,
                    as_of_utc, raw_query, rewritten_query, active_amendment_id,
                    revision_digest, acl_digest, config_hash, code_version,
                    cache_key, cache_hit, refused, decision_code,
                    raw_confidence, calibrated_confidence, temperature_used, ood_energy,
                    calibration_version_id, calibration_used_json, calibration_applicability_json,
                    decision_basis, answer_summary,
                    citations_json, expired_citations_json,
                    prev_receipt_sha256, receipt_sha256, recorded_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    receipt_id,
                    brief.session_id,
                    brief.turn_no,
                    brief.protocol_id,
                    brief.site_id,
                    brief.user_id,
                    brief.as_of_utc,
                    raw_query,
                    rewritten_query,
                    brief.active_amendment_id,
                    brief.revision_digest,
                    brief.acl_digest,
                    config_hash,
                    code_version,
                    brief.cache_key,
                    1 if brief.cache_hit else 0,
                    1 if brief.refused else 0,
                    brief.decision_code,
                    brief.raw_confidence,
                    brief.calibrated_confidence,
                    brief.temperature_used,
                    brief.ood_energy,
                    brief.calibration_version_id,
                    json.dumps(brief.calibration_used, ensure_ascii=False, sort_keys=True),
                    json.dumps(brief.calibration_applicability, ensure_ascii=False, sort_keys=True),
                    brief.decision_basis,
                    brief.answer_summary,
                    json.dumps(citations_list, ensure_ascii=False),
                    json.dumps(expired_list, ensure_ascii=False),
                    prev_hash,
                    receipt_hash,
                    recorded_at,
                ),
            )
        return self.get_receipt(receipt_id)  # type: ignore[return-value]

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> QueryReceiptRecord:
        return QueryReceiptRecord(
            receipt_id=str(row["receipt_id"]),
            session_id=str(row["session_id"]),
            turn_no=int(row["turn_no"]),
            protocol_id=str(row["protocol_id"]),
            site_id=str(row["site_id"]),
            user_id=str(row["user_id"]),
            as_of_utc=str(row["as_of_utc"]),
            raw_query=str(row["raw_query"]),
            rewritten_query=str(row["rewritten_query"]),
            active_amendment_id=str(row["active_amendment_id"]) if row["active_amendment_id"] is not None else None,
            revision_digest=str(row["revision_digest"]),
            acl_digest=str(row["acl_digest"]),
            config_hash=str(row["config_hash"]),
            code_version=str(row["code_version"]),
            cache_key=str(row["cache_key"]),
            cache_hit=bool(row["cache_hit"]),
            refused=bool(row["refused"]),
            decision_code=str(row["decision_code"]),
            raw_confidence=float(row["raw_confidence"]),
            calibrated_confidence=float(row["calibrated_confidence"]),
            temperature_used=float(row["temperature_used"]),
            ood_energy=float(row["ood_energy"]),
            calibration_version_id=str(row["calibration_version_id"]),
            calibration_used_json=json.loads(row["calibration_used_json"]),
            calibration_applicability_json=json.loads(row["calibration_applicability_json"]),
            decision_basis=str(row["decision_basis"]),
            answer_summary=str(row["answer_summary"]),
            citations=tuple(json.loads(row["citations_json"])),
            expired_citations=tuple(json.loads(row["expired_citations_json"])),
            prev_receipt_sha256=str(row["prev_receipt_sha256"]),
            receipt_sha256=str(row["receipt_sha256"]),
            recorded_at_utc=str(row["recorded_at_utc"]),
        )

    def get_receipt(self, receipt_id: str) -> QueryReceiptRecord | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM crc_query_receipts WHERE receipt_id = ?",
                (receipt_id,),
            ).fetchone()
        return self._row_to_record(row) if row is not None else None

    def list_receipts(
        self,
        session_id: str | None = None,
        protocol_id: str | None = None,
        only_refused: bool = False,
        limit: int = 200,
    ) -> list[QueryReceiptRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if session_id:
            clauses.append("session_id = ?")
            params.append(session_id)
        if protocol_id:
            clauses.append("protocol_id = ?")
            params.append(protocol_id)
        if only_refused:
            clauses.append("refused = 1")
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, limit))
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM crc_query_receipts {where_sql} ORDER BY seq_id ASC LIMIT ?",
                params,
            ).fetchall()
        return [self._row_to_record(row) for row in rows]

    def verify_ledger_integrity(self) -> LedgerIntegrityReport:
        with self._connect() as conn:
            rows = conn.execute("SELECT * FROM crc_query_receipts ORDER BY seq_id ASC").fetchall()
        expected_prev = GENESIS_HASH
        broken: list[str] = []
        for row in rows:
            record = self._row_to_record(row)
            payload = {
                "receipt_id": record.receipt_id,
                "session_id": record.session_id,
                "turn_no": record.turn_no,
                "protocol_id": record.protocol_id,
                "site_id": record.site_id,
                "user_id": record.user_id,
                "as_of_utc": record.as_of_utc,
                "active_amendment_id": record.active_amendment_id,
                "revision_digest": record.revision_digest,
                "acl_digest": record.acl_digest,
                "config_hash": record.config_hash,
                "code_version": record.code_version,
                "cache_key": record.cache_key,
                "decision_code": record.decision_code,
                "refused": record.refused,
                "raw_confidence": round(record.raw_confidence, 6),
                "calibrated_confidence": round(record.calibrated_confidence, 6),
                "temperature_used": round(record.temperature_used, 6),
                "calibration_version_id": record.calibration_version_id,
                "calibration_used": dict(record.calibration_used_json),
                "calibration_applicability": dict(record.calibration_applicability_json),
                "decision_basis": record.decision_basis,
                "citations": list(record.citations),
                "expired_citations": list(record.expired_citations),
            }
            recomputed = self._compute_receipt_hash(payload, expected_prev)
            if record.prev_receipt_sha256 != expected_prev or record.receipt_sha256 != recomputed:
                broken.append(record.receipt_id)
            expected_prev = record.receipt_sha256
        return LedgerIntegrityReport(
            intact=not broken,
            total_records=len(rows),
            broken_receipt_ids=tuple(broken),
        )

    def export_atomic_json(
        self,
        output_path: str | Path,
        session_id: str | None = None,
        protocol_id: str | None = None,
    ) -> LedgerExportSummary:
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        records = self.list_receipts(session_id=session_id, protocol_id=protocol_id, limit=10000)
        exported_at = self._utc_now_iso()
        integrity = self.verify_ledger_integrity()
        document = {
            "exported_at_utc": exported_at,
            "integrity": integrity.to_dict(),
            "record_count": len(records),
            "receipts": [record.to_dict() for record in records],
        }
        serialized = json.dumps(document, ensure_ascii=False, indent=2).encode("utf-8")
        snapshot_sha = hashlib.sha256(serialized).hexdigest()[:24]

        fd, temp_name = tempfile.mkstemp(prefix=".ledger_tmp_", suffix=".json", dir=str(target.parent))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(serialized)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_name, target)
        except Exception:
            if os.path.exists(temp_name):
                os.unlink(temp_name)
            raise
        return LedgerExportSummary(
            output_path=str(target),
            exported_records=len(records),
            snapshot_sha256=snapshot_sha,
            exported_at_utc=exported_at,
        )
