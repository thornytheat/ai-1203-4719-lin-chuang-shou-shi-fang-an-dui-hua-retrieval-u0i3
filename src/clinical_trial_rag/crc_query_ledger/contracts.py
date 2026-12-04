from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class QueryReceiptRecord:
    receipt_id: str
    session_id: str
    turn_no: int
    protocol_id: str
    site_id: str
    user_id: str
    as_of_utc: str
    raw_query: str
    rewritten_query: str
    active_amendment_id: str | None
    revision_digest: str
    acl_digest: str
    config_hash: str
    code_version: str
    cache_key: str
    cache_hit: bool
    refused: bool
    decision_code: str
    raw_confidence: float
    calibrated_confidence: float
    temperature_used: float
    ood_energy: float
    calibration_version_id: str
    calibration_used_json: dict[str, Any]
    calibration_applicability_json: dict[str, Any]
    decision_basis: str
    answer_summary: str
    citations: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    expired_citations: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    prev_receipt_sha256: str = ""
    receipt_sha256: str = ""
    recorded_at_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "receipt_id": self.receipt_id,
            "session_id": self.session_id,
            "turn_no": self.turn_no,
            "protocol_id": self.protocol_id,
            "site_id": self.site_id,
            "user_id": self.user_id,
            "as_of_utc": self.as_of_utc,
            "raw_query": self.raw_query,
            "rewritten_query": self.rewritten_query,
            "active_amendment_id": self.active_amendment_id,
            "revision_digest": self.revision_digest,
            "acl_digest": self.acl_digest,
            "config_hash": self.config_hash,
            "code_version": self.code_version,
            "cache_key": self.cache_key,
            "cache_hit": self.cache_hit,
            "refused": self.refused,
            "decision_code": self.decision_code,
            "raw_confidence": round(self.raw_confidence, 6),
            "calibrated_confidence": round(self.calibrated_confidence, 6),
            "temperature_used": round(self.temperature_used, 6),
            "ood_energy": round(self.ood_energy, 6),
            "calibration_version_id": self.calibration_version_id,
            "calibration_used": dict(self.calibration_used_json),
            "calibration_applicability": dict(self.calibration_applicability_json),
            "decision_basis": self.decision_basis,
            "answer_summary": self.answer_summary,
            "citations": list(self.citations),
            "expired_citations": list(self.expired_citations),
            "prev_receipt_sha256": self.prev_receipt_sha256,
            "receipt_sha256": self.receipt_sha256,
            "recorded_at_utc": self.recorded_at_utc,
        }


@dataclass(frozen=True)
class LedgerExportSummary:
    output_path: str
    exported_records: int
    snapshot_sha256: str
    exported_at_utc: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "output_path": self.output_path,
            "exported_records": self.exported_records,
            "snapshot_sha256": self.snapshot_sha256,
            "exported_at_utc": self.exported_at_utc,
        }


@dataclass(frozen=True)
class LedgerIntegrityReport:
    intact: bool
    total_records: int
    broken_receipt_ids: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "intact": self.intact,
            "total_records": self.total_records,
            "broken_receipt_ids": list(self.broken_receipt_ids),
        }
