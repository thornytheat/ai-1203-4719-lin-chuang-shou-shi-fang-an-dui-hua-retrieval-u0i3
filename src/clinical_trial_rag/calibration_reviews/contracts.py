from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


VALID_REVIEW_VERDICTS = frozenset({"CORRECT", "MISJUDGED"})
VALID_VERSION_STATUSES = frozenset({"ACTIVE", "SUPERSEDED", "REVOKED"})
VALID_VERSION_SCOPES = frozenset({"SITE", "SHARED"})


class CalibrationReviewError(ValueError):
    """Raised when a review batch or withdrawal payload fails validation."""


class UnknownReviewBatchError(CalibrationReviewError):
    """Raised when withdrawing a batch that has never been applied."""

    def __init__(self, batch_id: str) -> None:
        self.batch_id = batch_id
        super().__init__(f"Review batch '{batch_id}' was never applied")


class ReviewBatchConflictError(CalibrationReviewError):
    """Raised when the same batch_id is replayed with different content."""

    def __init__(self, batch_id: str, existing_fingerprint: str, incoming_fingerprint: str) -> None:
        self.batch_id = batch_id
        self.existing_fingerprint = existing_fingerprint
        self.incoming_fingerprint = incoming_fingerprint
        super().__init__(
            f"Review batch '{batch_id}' already exists with a different fingerprint "
            f"({existing_fingerprint[:12]} != {incoming_fingerprint[:12]})"
        )


class BatchAlreadyWithdrawnError(CalibrationReviewError):
    """Raised when withdrawing a batch that is already withdrawn."""

    def __init__(self, batch_id: str) -> None:
        self.batch_id = batch_id
        super().__init__(f"Review batch '{batch_id}' is already withdrawn")


@dataclass(frozen=True)
class ReviewSampleInput:
    sample_id: str
    query: str
    raw_logit: float
    system_decision: str
    verdict: str
    receipt_id: str = ""
    form_key: str = ""
    form_normalized: str = ""
    reviewer_note: str = ""

    def __post_init__(self) -> None:
        if not self.sample_id.strip():
            raise CalibrationReviewError("sample_id must not be empty")
        if not self.query.strip():
            raise CalibrationReviewError(f"sample '{self.sample_id}' query must not be empty")
        verdict_upper = self.verdict.strip().upper()
        if verdict_upper not in VALID_REVIEW_VERDICTS:
            raise CalibrationReviewError(
                f"sample '{self.sample_id}' verdict must be one of {sorted(VALID_REVIEW_VERDICTS)}"
            )
        object.__setattr__(self, "verdict", verdict_upper)
        if not -30.0 <= float(self.raw_logit) <= 30.0:
            raise CalibrationReviewError(f"sample '{self.sample_id}' raw_logit out of range")

    @property
    def label(self) -> int:
        return 1 if self.verdict == "CORRECT" else 0

    @property
    def misjudged(self) -> bool:
        return self.verdict == "MISJUDGED"

    def to_dict(self) -> dict[str, Any]:
        return {
            "sample_id": self.sample_id,
            "receipt_id": self.receipt_id,
            "query": self.query,
            "raw_logit": round(self.raw_logit, 6),
            "system_decision": self.system_decision,
            "verdict": self.verdict,
            "label": self.label,
            "form_key": self.form_key,
            "form_normalized": self.form_normalized,
            "reviewer_note": self.reviewer_note,
        }


@dataclass(frozen=True)
class ReviewBatchInput:
    batch_id: str
    site_id: str
    protocol_id: str
    tier: str
    reviewer: str
    reviewed_at: str
    samples: tuple[ReviewSampleInput, ...]

    def __post_init__(self) -> None:
        for name in ("batch_id", "site_id", "protocol_id", "tier", "reviewer", "reviewed_at"):
            if not str(getattr(self, name)).strip():
                raise CalibrationReviewError(f"review batch field '{name}' must not be empty")
        if not self.samples:
            raise CalibrationReviewError(f"review batch '{self.batch_id}' must contain at least one sample")
        sample_ids = [sample.sample_id for sample in self.samples]
        if len(set(sample_ids)) != len(sample_ids):
            raise CalibrationReviewError(f"review batch '{self.batch_id}' contains duplicate sample_id values")

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "site_id": self.site_id,
            "protocol_id": self.protocol_id,
            "tier": self.tier,
            "reviewer": self.reviewer,
            "reviewed_at": self.reviewed_at,
            "samples": [sample.to_dict() for sample in self.samples],
        }


@dataclass(frozen=True)
class ReviewSampleRecord:
    batch_id: str
    sample_id: str
    site_id: str
    protocol_id: str
    tier: str
    query: str
    form_key: str
    form_normalized: str
    raw_logit: float
    system_decision: str
    verdict: str
    label: int
    reviewer: str
    reviewed_at: str
    withdrawn: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "sample_id": self.sample_id,
            "site_id": self.site_id,
            "protocol_id": self.protocol_id,
            "tier": self.tier,
            "query": self.query,
            "form_key": self.form_key,
            "form_normalized": self.form_normalized,
            "raw_logit": round(self.raw_logit, 6),
            "system_decision": self.system_decision,
            "verdict": self.verdict,
            "label": self.label,
            "reviewer": self.reviewer,
            "reviewed_at": self.reviewed_at,
            "withdrawn": self.withdrawn,
        }


@dataclass(frozen=True)
class CalibrationVersionRecord:
    version_id: str
    scope: str
    site_id: str | None
    protocol_id: str
    tier: str
    status: str
    temperature: float
    sample_count: int
    metrics: dict[str, Any]
    source_batch_ids: tuple[str, ...]
    policy_version: str
    predecessor_version_id: str | None
    version_seq: int
    created_at: str
    revoked_at: str | None = None
    revocation_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "version_id": self.version_id,
            "scope": self.scope,
            "site_id": self.site_id,
            "protocol_id": self.protocol_id,
            "tier": self.tier,
            "status": self.status,
            "temperature": round(self.temperature, 6),
            "sample_count": self.sample_count,
            "metrics": dict(self.metrics),
            "source_batch_ids": list(self.source_batch_ids),
            "policy_version": self.policy_version,
            "predecessor_version_id": self.predecessor_version_id,
            "version_seq": self.version_seq,
            "created_at": self.created_at,
            "revoked_at": self.revoked_at,
            "revocation_reason": self.revocation_reason,
        }


@dataclass(frozen=True)
class ReviewBatchRecord:
    batch_id: str
    fingerprint: str
    site_id: str
    protocol_id: str
    tier: str
    reviewer: str
    reviewed_at: str
    sample_count: int
    applied_versions: dict[str, Any]
    created_at: str
    withdrawn: bool = False
    withdrawn_at: str | None = None
    withdrawal_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "fingerprint": self.fingerprint,
            "site_id": self.site_id,
            "protocol_id": self.protocol_id,
            "tier": self.tier,
            "reviewer": self.reviewer,
            "reviewed_at": self.reviewed_at,
            "sample_count": self.sample_count,
            "applied_versions": dict(self.applied_versions),
            "created_at": self.created_at,
            "withdrawn": self.withdrawn,
            "withdrawn_at": self.withdrawn_at,
            "withdrawal_reason": self.withdrawal_reason,
        }


@dataclass(frozen=True)
class ReviewBatchApplyResult:
    batch_id: str
    fingerprint: str
    applied: bool
    replay: bool
    reason_code: str
    site_version_id: str | None
    shared_version_id: str | None
    site_sample_count: int
    shared_sample_count: int
    version_status: str
    revoked_version_ids: tuple[str, ...] = field(default_factory=tuple)
    site_metrics: dict[str, Any] = field(default_factory=dict)
    shared_metrics: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "fingerprint": self.fingerprint,
            "applied": self.applied,
            "replay": self.replay,
            "reason_code": self.reason_code,
            "site_version_id": self.site_version_id,
            "shared_version_id": self.shared_version_id,
            "site_sample_count": self.site_sample_count,
            "shared_sample_count": self.shared_sample_count,
            "version_status": self.version_status,
            "revoked_version_ids": list(self.revoked_version_ids),
            "site_metrics": dict(self.site_metrics),
            "shared_metrics": dict(self.shared_metrics),
        }

@dataclass(frozen=True)
class ReviewWithdrawalResult:
    batch_id: str
    withdrawn: bool
    already_withdrawn: bool
    revoked_version_ids: tuple[str, ...]
    affected_site_ids: tuple[str, ...]
    reason_code: str
    withdrawal_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "withdrawn": self.withdrawn,
            "already_withdrawn": self.already_withdrawn,
            "revoked_version_ids": list(self.revoked_version_ids),
            "affected_site_ids": list(self.affected_site_ids),
            "reason_code": self.reason_code,
            "withdrawal_reason": self.withdrawal_reason,
        }


@dataclass(frozen=True)
class CalibrationContext:
    snapshot: Any  # CalibrationSnapshot from evidence_brief_builder
    applicability: Any  # CalibrationApplicability from evidence_brief_builder
    calibration_tier: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "calibration_tier": self.calibration_tier,
            "snapshot": self.snapshot.to_dict(),
            "applicability": self.applicability.to_dict(),
        }
