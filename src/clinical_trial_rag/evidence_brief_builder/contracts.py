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

    def __post_init__(self) -> None:
        if self.default_temperature <= 0.0:
            raise ValueError("default_temperature must be > 0")
        if self.ece_num_bins < 2:
            raise ValueError("ece_num_bins must be >= 2")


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
        }
