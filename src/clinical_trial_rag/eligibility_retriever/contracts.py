from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class RetrievalPolicy:
    policy_version: str = "ret-2026.12-v1"
    bm25_k1: float = 1.35
    bm25_b: float = 0.72
    top_k: int = 5
    min_score: float = 0.12
    cjk_bigram_weight: float = 0.85
    exact_symbol_boost: float = 1.4
    empty_query_status: str = "EMPTY_HIT_NO_AUTHORIZED_CLAUSE"
    all_denied_status: str = "ALL_CANDIDATES_BLINDED_DENIED"

    def __post_init__(self) -> None:
        if self.bm25_k1 < 0.0:
            raise ValueError("bm25_k1 must be >= 0.0")
        if not 0.0 <= self.bm25_b <= 1.0:
            raise ValueError("bm25_b must be within [0.0, 1.0]")
        if self.top_k < 1:
            raise ValueError("top_k must be >= 1")


@dataclass(frozen=True)
class ClauseEvidenceHit:
    protocol_id: str
    amendment_id: str
    clause_id: str
    section: str
    blinded_tier: str
    title: str
    text: str
    text_sha256: str
    bm25_score: float
    lexical_overlap: float
    matched_terms: tuple[str, ...]
    matched_spans: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol_id": self.protocol_id,
            "amendment_id": self.amendment_id,
            "clause_id": self.clause_id,
            "section": self.section,
            "blinded_tier": self.blinded_tier,
            "title": self.title,
            "text": self.text,
            "text_sha256": self.text_sha256,
            "bm25_score": round(self.bm25_score, 6),
            "lexical_overlap": round(self.lexical_overlap, 6),
            "matched_terms": list(self.matched_terms),
            "matched_spans": list(self.matched_spans),
        }


@dataclass(frozen=True)
class RetrievalOutcome:
    protocol_id: str
    site_id: str
    user_id: str
    as_of_utc: str
    active_amendment_id: str | None
    revision_digest: str
    acl_digest: str
    status_code: str
    total_candidate_clauses: int
    authorized_clause_count: int
    denied_clause_count: int
    denied_reasons: dict[str, int]
    excluded_future_amendments: tuple[str, ...]
    hits: tuple[ClauseEvidenceHit, ...]
    idf_snapshot: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol_id": self.protocol_id,
            "site_id": self.site_id,
            "user_id": self.user_id,
            "as_of_utc": self.as_of_utc,
            "active_amendment_id": self.active_amendment_id,
            "revision_digest": self.revision_digest,
            "acl_digest": self.acl_digest,
            "status_code": self.status_code,
            "total_candidate_clauses": self.total_candidate_clauses,
            "authorized_clause_count": self.authorized_clause_count,
            "denied_clause_count": self.denied_clause_count,
            "denied_reasons": dict(self.denied_reasons),
            "excluded_future_amendments": list(self.excluded_future_amendments),
            "hits": [hit.to_dict() for hit in self.hits],
        }


@dataclass(frozen=True)
class EvaluatedQuerySample:
    query_id: str
    ranked_clause_ids: tuple[str, ...]
    ranked_scores: tuple[float, ...]
    relevant_clause_ids: frozenset[str]
    predicted_positive_ids: frozenset[str]


@dataclass(frozen=True)
class RetrievalBatchMetrics:
    status_code: str
    evaluated_queries: int
    valid_positive_queries: int
    empty_positive_queries: int
    zero_hit_queries: int
    mean_ndcg_at_k: float
    mean_mrr: float
    macro_f1: float
    micro_f1: float
    pr_auc: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "status_code": self.status_code,
            "evaluated_queries": self.evaluated_queries,
            "valid_positive_queries": self.valid_positive_queries,
            "empty_positive_queries": self.empty_positive_queries,
            "zero_hit_queries": self.zero_hit_queries,
            "mean_ndcg_at_k": round(self.mean_ndcg_at_k, 6),
            "mean_mrr": round(self.mean_mrr, 6),
            "macro_f1": round(self.macro_f1, 6),
            "micro_f1": round(self.micro_f1, 6),
            "pr_auc": round(self.pr_auc, 6),
        }
