from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class TokenSpan:
    token: str
    normalized_token: str
    start: int
    end: int
    raw_slice: str
    kind: str

    def __post_init__(self) -> None:
        if self.start < 0 or self.end < self.start:
            raise ValueError(f"Invalid half-open offset [{self.start}, {self.end})")

    def to_dict(self) -> dict[str, Any]:
        return {
            "token": self.token,
            "normalized_token": self.normalized_token,
            "start": self.start,
            "end": self.end,
            "raw_slice": self.raw_slice,
            "kind": self.kind,
        }


@dataclass(frozen=True)
class NormalizedCharMap:
    raw_text: str
    normalized_text: str
    norm_to_raw_start: tuple[int, ...]
    norm_to_raw_end: tuple[int, ...]

    def project_span(self, norm_start: int, norm_end: int) -> tuple[int, int]:
        if norm_start < 0 or norm_end <= norm_start or norm_end > len(self.normalized_text):
            raise ValueError(f"Normalized span [{norm_start}, {norm_end}) out of bounds")
        raw_start = self.norm_to_raw_start[norm_start]
        raw_end = self.norm_to_raw_end[norm_end - 1]
        return raw_start, raw_end

    def slice_raw(self, norm_start: int, norm_end: int) -> str:
        raw_start, raw_end = self.project_span(norm_start, norm_end)
        return self.raw_text[raw_start:raw_end]


@dataclass(frozen=True)
class EntityMention:
    category: str
    canonical_value: str
    raw_text: str
    start: int
    end: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "category": self.category,
            "canonical_value": self.canonical_value,
            "raw_text": self.raw_text,
            "start": self.start,
            "end": self.end,
        }


@dataclass(frozen=True)
class CorefResolution:
    pronoun_text: str
    pronoun_start: int
    pronoun_end: int
    resolved_category: str
    resolved_values: tuple[str, ...]
    source_turn_no: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "pronoun_text": self.pronoun_text,
            "pronoun_start": self.pronoun_start,
            "pronoun_end": self.pronoun_end,
            "resolved_category": self.resolved_category,
            "resolved_values": list(self.resolved_values),
            "source_turn_no": self.source_turn_no,
        }


@dataclass(frozen=True)
class DialogTurnRecord:
    turn_no: int
    asked_at_utc: str
    raw_query: str
    mentions: tuple[EntityMention, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "turn_no": self.turn_no,
            "asked_at_utc": self.asked_at_utc,
            "raw_query": self.raw_query,
            "mentions": [item.to_dict() for item in self.mentions],
        }


@dataclass(frozen=True)
class ResolvedDialogQuery:
    session_id: str
    turn_no: int
    raw_query: str
    rewritten_query: str
    token_spans: tuple[TokenSpan, ...]
    mentions: tuple[EntityMention, ...]
    resolutions: tuple[CorefResolution, ...]
    active_context_terms: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": self.session_id,
            "turn_no": self.turn_no,
            "raw_query": self.raw_query,
            "rewritten_query": self.rewritten_query,
            "token_count": len(self.token_spans),
            "mentions": [item.to_dict() for item in self.mentions],
            "resolutions": [item.to_dict() for item in self.resolutions],
            "active_context_terms": list(self.active_context_terms),
        }
