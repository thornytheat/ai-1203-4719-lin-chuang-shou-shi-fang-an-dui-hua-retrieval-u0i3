from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


DEFAULT_UNBLINDING_TERMS: tuple[str, ...] = (
    "盲底",
    "揭盲",
    "解盲",
    "随机表",
    "分组对照表",
    "安慰剂编号",
    "试验药批号分配",
    "unblind",
    "randomization code",
    "treatment allocation",
)


@dataclass(frozen=True)
class CalibrationPolicy:
    policy_version: str = "cal-2026.12-v1"
    default_temperature: float = 1.65
    min_temperature: float = 0.5
    max_temperature: float = 6.0
    min_calibrated_confidence: float = 0.52
    ood_energy_threshold: float = -0.35
    ood_lexical_overlap_floor: float = 0.08
    ece_num_bins: int = 10
    unblinding_intent_terms: tuple[str, ...] = DEFAULT_UNBLINDING_TERMS
    refusal_code_ood: str = "REFUSED_OOD_QUERY"
    refusal_code_unblinding: str = "REFUSED_BLINDED_PRIVILEGE_PROBE"
    refusal_code_low_conf: str = "REFUSED_LOW_CALIBRATED_CONFIDENCE"
    # Review-driven recalibration governance.
    baseline_calibration_version_id: str = "CAL-BASELINE-v1"
    min_calibration_samples: int = 2
    min_site_review_samples: int = 5
    min_form_review_samples: int = 3
    max_form_misjudgment_rate: float = 0.5
    refusal_code_deferred_calibration: str = "REFUSED_DEFERRED_LOCAL_CALIBRATION"
    refusal_code_revoked_calibration: str = "REFUSED_CALIBRATION_VERSION_REVOKED"

    def __post_init__(self) -> None:
        if self.default_temperature <= 0.0:
            raise ValueError("default_temperature must be > 0")
        if self.ece_num_bins < 2:
            raise ValueError("ece_num_bins must be >= 2")
        if self.min_site_review_samples < 1 or self.min_form_review_samples < 1:
            raise ValueError("review sample minimums must be >= 1")
        if self.min_calibration_samples < 1:
            raise ValueError("min_calibration_samples must be >= 1")
        if not 0.0 <= self.max_form_misjudgment_rate <= 1.0:
            raise ValueError("max_form_misjudgment_rate must be within [0.0, 1.0]")


@dataclass(frozen=True)
class CalibrationSnapshot:
    """Immutable calibration view captured once per query so one receipt never mixes versions."""

    version_id: str
    temperature: float
    policy_version: str
    min_calibrated_confidence: float
    ood_energy_threshold: float
    ood_lexical_overlap_floor: float
    provenance_batch_ids: tuple[str, ...] = field(default_factory=tuple)
    revoked: bool = False
    selection_reason: str = "ACTIVE_VERSION"

    def to_dict(self) -> dict[str, Any]:
        return {
            "version_id": self.version_id,
            "temperature": round(self.temperature, 6),
            "policy_version": self.policy_version,
            "min_calibrated_confidence": self.min_calibrated_confidence,
            "ood_energy_threshold": self.ood_energy_threshold,
            "ood_lexical_overlap_floor": self.ood_lexical_overlap_floor,
            "provenance_batch_ids": list(self.provenance_batch_ids),
            "revoked": self.revoked,
            "selection_reason": self.selection_reason,
        }


@dataclass(frozen=True)
class CalibrationApplicability:
    """Per-query ruling: may this question form still ride the shared calibration or be held?"""

    status: str
    shared_calibration_used: bool
    deferred: bool
    reason_code: str
    form_key: str
    form_normalized: str
    site_review_samples: int
    global_review_samples: int
    site_form_samples: int
    site_form_misjudgments: int
    global_form_samples: int
    global_form_misjudgments: int
    site_form_misjudgment_rate: float
    global_form_misjudgment_rate: float
    min_site_review_samples: int
    min_form_review_samples: int
    max_form_misjudgment_rate: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "shared_calibration_used": self.shared_calibration_used,
            "deferred": self.deferred,
            "reason_code": self.reason_code,
            "form_key": self.form_key,
            "form_normalized": self.form_normalized,
            "site_review_samples": self.site_review_samples,
            "global_review_samples": self.global_review_samples,
            "site_form_samples": self.site_form_samples,
            "site_form_misjudgments": self.site_form_misjudgments,
            "global_form_samples": self.global_form_samples,
            "global_form_misjudgments": self.global_form_misjudgments,
            "site_form_misjudgment_rate": round(self.site_form_misjudgment_rate, 6),
            "global_form_misjudgment_rate": round(self.global_form_misjudgment_rate, 6),
            "min_site_review_samples": self.min_site_review_samples,
            "min_form_review_samples": self.min_form_review_samples,
            "max_form_misjudgment_rate": self.max_form_misjudgment_rate,
        }


@dataclass(frozen=True)
class CalibrationMetrics:
    temperature: float
    raw_ece: float
    calibrated_ece: float
    raw_nll: float
    calibrated_nll: float
    sample_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "temperature": round(self.temperature, 6),
            "raw_ece": round(self.raw_ece, 6),
            "calibrated_ece": round(self.calibrated_ece, 6),
            "raw_nll": round(self.raw_nll, 6),
            "calibrated_nll": round(self.calibrated_nll, 6),
            "sample_count": self.sample_count,
        }


@dataclass(frozen=True)
class CitationItem:
    protocol_id: str
    amendment_id: str
    clause_id: str
    section: str
    blinded_tier: str
    title: str
    excerpt: str
    text_sha256: str
    bm25_score: float
    matched_spans: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol_id": self.protocol_id,
            "amendment_id": self.amendment_id,
            "clause_id": self.clause_id,
            "section": self.section,
            "blinded_tier": self.blinded_tier,
            "title": self.title,
            "excerpt": self.excerpt,
            "text_sha256": self.text_sha256,
            "bm25_score": round(self.bm25_score, 6),
            "matched_spans": list(self.matched_spans),
        }


@dataclass(frozen=True)
class EvidenceBrief:
    session_id: str
    turn_no: int
    protocol_id: str
    site_id: str
    user_id: str
    as_of_utc: str
    active_amendment_id: str | None
    revision_digest: str
    acl_digest: str
    refused: bool
    decision_code: str
    answer_summary: str
    raw_confidence: float
    calibrated_confidence: float
    temperature_used: float
    ood_energy: float
    citations: tuple[CitationItem, ...] = field(default_factory=tuple)
    expired_notice: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    cache_hit: bool = False
    cache_key: str = ""
    calibration_version_id: str = ""
    calibration_used: dict[str, Any] = field(default_factory=dict)
    calibration_applicability: dict[str, Any] = field(default_factory=dict)
    decision_basis: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "turn_no": self.turn_no,
            "protocol_id": self.protocol_id,
            "site_id": self.site_id,
            "user_id": self.user_id,
            "as_of_utc": self.as_of_utc,
            "active_amendment_id": self.active_amendment_id,
            "revision_digest": self.revision_digest,
            "acl_digest": self.acl_digest,
            "refused": self.refused,
            "decision_code": self.decision_code,
            "answer_summary": self.answer_summary,
            "raw_confidence": round(self.raw_confidence, 6),
            "calibrated_confidence": round(self.calibrated_confidence, 6),
            "temperature_used": round(self.temperature_used, 6),
            "ood_energy": round(self.ood_energy, 6),
            "citations": [item.to_dict() for item in self.citations],
            "expired_notice": list(self.expired_notice),
            "cache_hit": self.cache_hit,
            "cache_key": self.cache_key,
            "calibration_version_id": self.calibration_version_id,
            "calibration_used": dict(self.calibration_used),
            "calibration_applicability": dict(self.calibration_applicability),
            "decision_basis": self.decision_basis,
        }
