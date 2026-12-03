from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Any

from clinical_trial_rag.eligibility_retriever import RetrievalOutcome


class CacheGraphCycleError(ValueError):
    """Raised when a multi-stage cache dependency graph contains a cycle (TRAP-54)."""

    def __init__(self, cycle_path: tuple[str, ...]) -> None:
        self.cycle_path = cycle_path
        super().__init__(f"Cache stage dependency cycle detected: {' -> '.join(cycle_path)}")


@dataclass(frozen=True)
class CacheFingerprint:
    code_version: str
    config_hash: str
    protocol_id: str
    site_id: str
    user_id: str
    revision_digest: str
    acl_digest: str
    query_key: str

    def key(self) -> str:
        payload = {
            "code_version": self.code_version,
            "config_hash": self.config_hash,
            "protocol_id": self.protocol_id,
            "site_id": self.site_id,
            "user_id": self.user_id,
            "revision_digest": self.revision_digest,
            "acl_digest": self.acl_digest,
            "query_key": self.query_key,
        }
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()[:24]

    def to_dict(self) -> dict[str, Any]:
        return {
            "cache_key": self.key(),
            "code_version": self.code_version,
            "config_hash": self.config_hash,
            "protocol_id": self.protocol_id,
            "site_id": self.site_id,
            "user_id": self.user_id,
            "revision_digest": self.revision_digest,
            "acl_digest": self.acl_digest,
        }


@dataclass(frozen=True)
class SessionCitationPin:
    session_id: str
    turn_no: int
    protocol_id: str
    site_id: str
    user_id: str
    amendment_id: str
    clause_id: str
    text_sha256: str
    blinded_tier: str
    revision_digest: str
    acl_digest: str
    config_hash: str
    code_version: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "turn_no": self.turn_no,
            "protocol_id": self.protocol_id,
            "amendment_id": self.amendment_id,
            "clause_id": self.clause_id,
            "text_sha256": self.text_sha256,
            "blinded_tier": self.blinded_tier,
            "revision_digest": self.revision_digest,
            "acl_digest": self.acl_digest,
            "config_hash": self.config_hash,
            "code_version": self.code_version,
        }


@dataclass(frozen=True)
class ExpiredCitationRecord:
    protocol_id: str
    amendment_id: str
    clause_id: str
    expiry_reason: str
    previous_sha256: str
    current_amendment_id: str | None
    current_sha256: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol_id": self.protocol_id,
            "amendment_id": self.amendment_id,
            "clause_id": self.clause_id,
            "expiry_reason": self.expiry_reason,
            "previous_sha256": self.previous_sha256,
            "current_amendment_id": self.current_amendment_id,
            "current_sha256": self.current_sha256,
        }


@dataclass(frozen=True)
class CitationExpiryReport:
    session_id: str
    checked_at_utc: str
    requires_re_retrieval: bool
    cache_hit: bool
    cache_key: str
    active_amendment_id: str | None
    current_revision_digest: str
    current_acl_digest: str
    retained_clause_ids: tuple[str, ...] = field(default_factory=tuple)
    expired_citations: tuple[ExpiredCitationRecord, ...] = field(default_factory=tuple)
    invalidation_reasons: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "checked_at_utc": self.checked_at_utc,
            "requires_re_retrieval": self.requires_re_retrieval,
            "cache_hit": self.cache_hit,
            "cache_key": self.cache_key,
            "active_amendment_id": self.active_amendment_id,
            "current_revision_digest": self.current_revision_digest,
            "current_acl_digest": self.current_acl_digest,
            "retained_clause_ids": list(self.retained_clause_ids),
            "expired_citations": [item.to_dict() for item in self.expired_citations],
            "invalidation_reasons": list(self.invalidation_reasons),
        }


@dataclass(frozen=True)
class CachedRetrievalEntry:
    cache_key: str
    fingerprint: CacheFingerprint
    outcome: RetrievalOutcome
    cached_at_utc: str
