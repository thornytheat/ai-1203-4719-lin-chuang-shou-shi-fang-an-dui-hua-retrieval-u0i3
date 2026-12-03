from __future__ import annotations

import hashlib
from typing import Mapping, Sequence

from clinical_trial_rag.blinded_role_guard import BlindedRoleGuardService
from clinical_trial_rag.eligibility_retriever import RetrievalOutcome
from clinical_trial_rag.protocol_amend_vault import ProtocolAmendVaultService

from .contracts import (
    CacheFingerprint,
    CacheGraphCycleError,
    CachedRetrievalEntry,
    CitationExpiryReport,
    ExpiredCitationRecord,
    SessionCitationPin,
)

DEFAULT_STAGE_GRAPH: dict[str, tuple[str, ...]] = {
    "blinded_acl": (),
    "protocol_snapshot": (),
    "dialog_coref": (),
    "eligibility_retrieval": ("blinded_acl", "protocol_snapshot", "dialog_coref"),
    "citation_expiry": ("blinded_acl", "protocol_snapshot", "eligibility_retrieval"),
    "evidence_brief": ("eligibility_retrieval", "citation_expiry"),
    "crc_ledger": ("evidence_brief", "citation_expiry"),
}


def validate_stage_dag(stage_dependencies: Mapping[str, Sequence[str]]) -> tuple[str, ...]:
    """TRAP-54: verify multi-stage cache computation graph is acyclic and return topological order."""
    state: dict[str, int] = {}
    path: list[str] = []
    order: list[str] = []

    def dfs(node: str) -> None:
        state[node] = 1
        path.append(node)
        for dep in stage_dependencies.get(node, ()):
            dep_state = state.get(dep, 0)
            if dep_state == 1:
                idx = path.index(dep)
                raise CacheGraphCycleError(tuple(path[idx:] + [dep]))
            if dep_state == 0:
                dfs(dep)
        path.pop()
        state[node] = 2
        order.append(node)

    for stage in sorted(stage_dependencies):
        if state.get(stage, 0) == 0:
            dfs(stage)
    return tuple(order)


class CitationExpiryCheckService:
    """Detects protocol amendment / ACL / config drift, expires stale citations, and gates cache reuse."""

    def __init__(
        self,
        role_guard: BlindedRoleGuardService,
        amend_vault: ProtocolAmendVaultService,
        code_version: str = "2026.12.01",
        stage_dependencies: Mapping[str, Sequence[str]] | None = None,
    ) -> None:
        self.role_guard = role_guard
        self.amend_vault = amend_vault
        self.code_version = code_version
        self.stage_order = validate_stage_dag(stage_dependencies or DEFAULT_STAGE_GRAPH)
        self._session_pins: dict[str, list[SessionCitationPin]] = {}
        self._retrieval_cache: dict[str, CachedRetrievalEntry] = {}

    @staticmethod
    def build_query_key(rewritten_query: str) -> str:
        return hashlib.sha256(rewritten_query.strip().encode("utf-8")).hexdigest()[:16]

    def build_fingerprint(
        self,
        protocol_id: str,
        site_id: str,
        user_id: str,
        as_of_timestamp: str,
        rewritten_query: str,
        config_hash: str,
    ) -> tuple[CacheFingerprint, str | None, str]:
        snapshot = self.amend_vault.get_effective_snapshot(protocol_id, as_of_timestamp)
        acl_digest = self.role_guard.compute_acl_digest(
            protocol_id=protocol_id,
            site_id=site_id,
            user_id=user_id,
        )
        fingerprint = CacheFingerprint(
            code_version=self.code_version,
            config_hash=config_hash,
            protocol_id=protocol_id,
            site_id=site_id,
            user_id=user_id,
            revision_digest=snapshot.revision_digest,
            acl_digest=acl_digest,
            query_key=self.build_query_key(rewritten_query),
        )
        active_amend_id = snapshot.active_amendment.amendment_id if snapshot.active_amendment else None
        return fingerprint, active_amend_id, snapshot.as_of_utc

    def inspect_and_lookup_cache(
        self,
        session_id: str,
        protocol_id: str,
        site_id: str,
        user_id: str,
        as_of_timestamp: str,
        rewritten_query: str,
        config_hash: str,
    ) -> tuple[CitationExpiryReport, RetrievalOutcome | None]:
        """TRAP-54: invalidate stale session citations and bypass cache on any version/ACL/config drift."""
        snapshot = self.amend_vault.get_effective_snapshot(protocol_id, as_of_timestamp)
        acl_digest = self.role_guard.compute_acl_digest(
            protocol_id=protocol_id,
            site_id=site_id,
            user_id=user_id,
        )
        active_amend_id = snapshot.active_amendment.amendment_id if snapshot.active_amendment else None
        clause_map = {clause.clause_id: clause for clause in snapshot.clauses}

        prior_pins = self._session_pins.get(session_id, [])
        expired: list[ExpiredCitationRecord] = []
        retained: list[str] = []
        reasons: list[str] = []

        for pin in prior_pins:
            if pin.protocol_id != protocol_id:
                continue
            expiry_reason = ""
            current_clause = clause_map.get(pin.clause_id)
            if pin.code_version != self.code_version:
                expiry_reason = "CODE_VERSION_CHANGED"
            elif pin.config_hash != config_hash:
                expiry_reason = "CONFIG_HASH_CHANGED"
            elif pin.acl_digest != acl_digest:
                expiry_reason = "BLINDED_ACL_GRANT_CHANGED"
            elif active_amend_id is None:
                expiry_reason = "NO_EFFECTIVE_AMENDMENT"
            elif pin.amendment_id != active_amend_id:
                expiry_reason = "PROTOCOL_AMENDMENT_SUPERSEDED"
            elif current_clause is None:
                expiry_reason = "CLAUSE_REMOVED_IN_AMENDMENT"
            elif current_clause.text_sha256 != pin.text_sha256:
                expiry_reason = "CLAUSE_TEXT_MODIFIED"
            else:
                access = self.role_guard.evaluate_clause_access(
                    protocol_id=protocol_id,
                    site_id=site_id,
                    user_id=user_id,
                    required_tier=current_clause.blinded_tier,
                    clause_site_scope=current_clause.site_scope,
                )
                if not access.allowed:
                    expiry_reason = f"CLAUSE_ACCESS_REVOKED:{access.reason_code}"

            if expiry_reason:
                expired.append(
                    ExpiredCitationRecord(
                        protocol_id=pin.protocol_id,
                        amendment_id=pin.amendment_id,
                        clause_id=pin.clause_id,
                        expiry_reason=expiry_reason,
                        previous_sha256=pin.text_sha256,
                        current_amendment_id=active_amend_id,
                        current_sha256=current_clause.text_sha256 if current_clause else None,
                    )
                )
                if expiry_reason not in reasons:
                    reasons.append(expiry_reason)
            else:
                retained.append(pin.clause_id)

        if expired:
            expired_ids = {(item.amendment_id, item.clause_id) for item in expired}
            self._session_pins[session_id] = [
                pin
                for pin in prior_pins
                if (pin.amendment_id, pin.clause_id) not in expired_ids
            ]

        fingerprint = CacheFingerprint(
            code_version=self.code_version,
            config_hash=config_hash,
            protocol_id=protocol_id,
            site_id=site_id,
            user_id=user_id,
            revision_digest=snapshot.revision_digest,
            acl_digest=acl_digest,
            query_key=self.build_query_key(rewritten_query),
        )
        cache_key = fingerprint.key()
        cached_entry = self._retrieval_cache.get(cache_key)
        cache_hit = cached_entry is not None and not expired
        requires_re_retrieval = bool(expired) or not cache_hit

        report = CitationExpiryReport(
            session_id=session_id,
            checked_at_utc=snapshot.as_of_utc,
            requires_re_retrieval=requires_re_retrieval,
            cache_hit=cache_hit,
            cache_key=cache_key,
            active_amendment_id=active_amend_id,
            current_revision_digest=snapshot.revision_digest,
            current_acl_digest=acl_digest,
            retained_clause_ids=tuple(sorted(set(retained))),
            expired_citations=tuple(expired),
            invalidation_reasons=tuple(reasons),
        )
        return report, (cached_entry.outcome if cache_hit and cached_entry is not None else None)

    def record_retrieval_and_pins(
        self,
        session_id: str,
        turn_no: int,
        rewritten_query: str,
        config_hash: str,
        outcome: RetrievalOutcome,
    ) -> str:
        fingerprint = CacheFingerprint(
            code_version=self.code_version,
            config_hash=config_hash,
            protocol_id=outcome.protocol_id,
            site_id=outcome.site_id,
            user_id=outcome.user_id,
            revision_digest=outcome.revision_digest,
            acl_digest=outcome.acl_digest,
            query_key=self.build_query_key(rewritten_query),
        )
        cache_key = fingerprint.key()
        self._retrieval_cache[cache_key] = CachedRetrievalEntry(
            cache_key=cache_key,
            fingerprint=fingerprint,
            outcome=outcome,
            cached_at_utc=outcome.as_of_utc,
        )
        pins = self._session_pins.setdefault(session_id, [])
        existing_keys = {(pin.protocol_id, pin.amendment_id, pin.clause_id) for pin in pins}
        for hit in outcome.hits:
            pin_key = (hit.protocol_id, hit.amendment_id, hit.clause_id)
            if pin_key in existing_keys:
                continue
            pins.append(
                SessionCitationPin(
                    session_id=session_id,
                    turn_no=turn_no,
                    protocol_id=hit.protocol_id,
                    site_id=outcome.site_id,
                    user_id=outcome.user_id,
                    amendment_id=hit.amendment_id,
                    clause_id=hit.clause_id,
                    text_sha256=hit.text_sha256,
                    blinded_tier=hit.blinded_tier,
                    revision_digest=outcome.revision_digest,
                    acl_digest=outcome.acl_digest,
                    config_hash=config_hash,
                    code_version=self.code_version,
                )
            )
            existing_keys.add(pin_key)
        return cache_key

    def get_session_pins(self, session_id: str) -> tuple[SessionCitationPin, ...]:
        return tuple(self._session_pins.get(session_id, ()))

    def cache_size(self) -> int:
        return len(self._retrieval_cache)
