from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any


class AmendmentValidationError(ValueError):
    """Raised when a protocol amendment or timestamp fails schema validation."""


@dataclass(frozen=True)
class ProtocolClause:
    protocol_id: str
    amendment_id: str
    clause_id: str
    section: str
    blinded_tier: str
    site_scope: tuple[str, ...]
    title: str
    text: str
    text_sha256: str = ""

    def __post_init__(self) -> None:
        if not self.protocol_id.strip() or not self.amendment_id.strip() or not self.clause_id.strip():
            raise AmendmentValidationError("protocol_id, amendment_id, and clause_id are required")
        if not self.text.strip():
            raise AmendmentValidationError(f"Clause '{self.clause_id}' text must not be empty")
        cleaned_scope = tuple(sorted({site.strip() for site in self.site_scope if site.strip()}))
        object.__setattr__(self, "site_scope", cleaned_scope)
        object.__setattr__(self, "blinded_tier", self.blinded_tier.strip().upper())
        digest = self.text_sha256 or hashlib.sha256(
            f"{self.title}\n{self.text}\n{self.blinded_tier}".encode("utf-8")
        ).hexdigest()[:16]
        object.__setattr__(self, "text_sha256", digest)

    @property
    def composite_key(self) -> str:
        return f"{self.protocol_id}:{self.amendment_id}:{self.clause_id}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol_id": self.protocol_id,
            "amendment_id": self.amendment_id,
            "clause_id": self.clause_id,
            "section": self.section,
            "blinded_tier": self.blinded_tier,
            "site_scope": list(self.site_scope),
            "title": self.title,
            "text": self.text,
            "text_sha256": self.text_sha256,
        }


@dataclass(frozen=True)
class ProtocolAmendment:
    protocol_id: str
    amendment_id: str
    ethics_approval_no: str
    effective_at_utc: str
    effective_epoch: int
    supersedes: str | None
    summary: str
    revision_digest: str
    clauses: tuple[ProtocolClause, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol_id": self.protocol_id,
            "amendment_id": self.amendment_id,
            "ethics_approval_no": self.ethics_approval_no,
            "effective_at_utc": self.effective_at_utc,
            "effective_epoch": self.effective_epoch,
            "supersedes": self.supersedes,
            "summary": self.summary,
            "revision_digest": self.revision_digest,
            "clause_count": len(self.clauses),
        }


@dataclass(frozen=True)
class EffectiveProtocolSnapshot:
    protocol_id: str
    as_of_utc: str
    as_of_epoch: int
    active_amendment: ProtocolAmendment | None
    superseded_amendment_ids: tuple[str, ...]
    excluded_future_amendment_ids: tuple[str, ...]
    clauses: tuple[ProtocolClause, ...]

    @property
    def revision_digest(self) -> str:
        if self.active_amendment is None:
            return "NO_EFFECTIVE_AMENDMENT"
        return self.active_amendment.revision_digest

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol_id": self.protocol_id,
            "as_of_utc": self.as_of_utc,
            "as_of_epoch": self.as_of_epoch,
            "active_amendment_id": self.active_amendment.amendment_id if self.active_amendment else None,
            "revision_digest": self.revision_digest,
            "superseded_amendment_ids": list(self.superseded_amendment_ids),
            "excluded_future_amendment_ids": list(self.excluded_future_amendment_ids),
            "clause_count": len(self.clauses),
        }


@dataclass(frozen=True)
class AmendmentDiffReport:
    protocol_id: str
    from_amendment_id: str
    to_amendment_id: str
    added_clause_ids: tuple[str, ...]
    removed_clause_ids: tuple[str, ...]
    modified_clause_ids: tuple[str, ...]
    unchanged_clause_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol_id": self.protocol_id,
            "from_amendment_id": self.from_amendment_id,
            "to_amendment_id": self.to_amendment_id,
            "added_clause_ids": list(self.added_clause_ids),
            "removed_clause_ids": list(self.removed_clause_ids),
            "modified_clause_ids": list(self.modified_clause_ids),
            "unchanged_clause_ids": list(self.unchanged_clause_ids),
        }


@dataclass(frozen=True)
class TimeBucketSummary:
    bucket_utc: str
    bucket_minutes: int
    amendment_ids: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "bucket_utc": self.bucket_utc,
            "bucket_minutes": self.bucket_minutes,
            "amendment_ids": list(self.amendment_ids),
        }
