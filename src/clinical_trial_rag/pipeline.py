from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .blinded_role_guard import (
    BlindedRoleGuardService,
    BlindedTier,
    GrantUpdateRequest,
    RoleGrant,
    StaleGrantVersionError,
)
from .calibration_reviews import (
    CalibrationReviewService,
    ReviewBatchInput,
    ReviewWithdrawalResult,
)
from .citation_expiry_check import CitationExpiryCheckService
from .config import RuntimeConfig
from .crc_query_ledger import CrcQueryLedgerService, LedgerExportSummary
from .dialog_coref_tracker import DialogCorefTrackerService
from .eligibility_retriever import EligibilityRetrieverService
from .evidence_brief_builder import EvidenceBriefBuilderService
from .protocol_amend_vault import ProtocolAmendVaultService, normalize_to_utc


class ClinicalTrialRagPipeline:
    """End-to-end orchestrator wiring the seven domain modules in strict DAG order."""

    def __init__(self, config: RuntimeConfig) -> None:
        self.config = config
        self.config.data_dir.mkdir(parents=True, exist_ok=True)
        db_path = self.config.db_path
        self.role_guard = BlindedRoleGuardService(db_path=db_path)
        self.amend_vault = ProtocolAmendVaultService(db_path=db_path)
        self.coref_tracker = DialogCorefTrackerService(max_history_turns=config.max_history_turns)
        self.retriever = EligibilityRetrieverService(
            role_guard=self.role_guard,
            amend_vault=self.amend_vault,
            policy=config.retrieval_policy,
        )
        self.expiry_checker = CitationExpiryCheckService(
            role_guard=self.role_guard,
            amend_vault=self.amend_vault,
            code_version=config.code_version,
        )
        self.brief_builder = EvidenceBriefBuilderService(policy=config.calibration_policy)
        self.ledger = CrcQueryLedgerService(db_path=db_path)
        self.calibration_reviews = CalibrationReviewService(
            db_path=db_path,
            policy=config.calibration_policy,
            acl_tier_resolver=self.role_guard.resolve_calibration_tier,
        )

    def load_sample_directory(self, sample_dir: str | Path) -> dict[str, Any]:
        base = Path(sample_dir)
        grants_file = base / "site_blinded_grants.json"
        amendments_file = base / "protocol_amendments.json"
        if not grants_file.is_file() or not amendments_file.is_file():
            raise ValueError(f"Sample data files missing in {base}")
        with grants_file.open("r", encoding="utf-8") as handle:
            grants_payload = json.load(handle)
        with amendments_file.open("r", encoding="utf-8") as handle:
            amend_payload = json.load(handle)
        grant_stats = self.role_guard.load_seed_payload(grants_payload)
        amend_count = self.amend_vault.load_seed_payload(amend_payload)
        integrity = self.role_guard.audit_bidirectional_references()
        return {
            "protocols_loaded": grant_stats["protocols_loaded"],
            "grants_loaded": grant_stats["grants_loaded"],
            "amendments_loaded": amend_count,
            "referential_integrity": integrity.to_dict(),
        }

    def ask_turn(
        self,
        session_id: str,
        protocol_id: str,
        site_id: str,
        user_id: str,
        query: str,
        asked_at: str,
    ) -> dict[str, Any]:
        as_of_utc, _ = normalize_to_utc(asked_at)
        resolved = self.coref_tracker.resolve_turn(
            session_id=session_id,
            raw_query=query,
            asked_at_utc=as_of_utc,
            default_protocol_id=protocol_id,
        )
        # Hold the calibration lock for the whole receipt: retrieval, snapshot capture, answer
        # synthesis and ledger append all observe a single calibration version (no mid-receipt switch).
        with self.calibration_reviews.calibrated_query():
            expiry_report, cached_outcome = self.expiry_checker.inspect_and_lookup_cache(
                session_id=session_id,
                protocol_id=protocol_id,
                site_id=site_id,
                user_id=user_id,
                as_of_timestamp=as_of_utc,
                rewritten_query=resolved.rewritten_query,
                config_hash=self.config.config_hash,
            )
            if cached_outcome is not None:
                outcome = cached_outcome
            else:
                outcome = self.retriever.retrieve(
                    protocol_id=protocol_id,
                    site_id=site_id,
                    user_id=user_id,
                    as_of_timestamp=as_of_utc,
                    resolved_query=resolved,
                )
                self.expiry_checker.record_retrieval_and_pins(
                    session_id=session_id,
                    turn_no=resolved.turn_no,
                    rewritten_query=resolved.rewritten_query,
                    config_hash=self.config.config_hash,
                    outcome=outcome,
                )

            calibration_context = self.calibration_reviews.build_calibration_context(
                protocol_id=protocol_id,
                site_id=site_id,
                user_id=user_id,
                query=query,
            )
            brief = self.brief_builder.build_brief(
                session_id=session_id,
                turn_no=resolved.turn_no,
                raw_query=query,
                outcome=outcome,
                expiry_report=expiry_report,
                calibration=calibration_context.snapshot,
                applicability=calibration_context.applicability,
            )
            receipt = self.ledger.append_receipt(
                brief=brief,
                expiry_report=expiry_report,
                raw_query=query,
                rewritten_query=resolved.rewritten_query,
                config_hash=self.config.config_hash,
                code_version=self.config.code_version,
            )
        return {
            "receipt_id": receipt.receipt_id,
            "calibration_tier": calibration_context.calibration_tier,
            "resolved_query": resolved.to_dict(),
            "expiry_report": expiry_report.to_dict(),
            "retrieval": outcome.to_dict(),
            "brief": brief.to_dict(),
        }

    def apply_review_batch(self, batch: ReviewBatchInput) -> dict[str, Any]:
        return self.calibration_reviews.apply_review_batch(batch).to_dict()

    def withdraw_review_batch(self, batch_id: str, reason: str = "") -> dict[str, Any]:
        return self.calibration_reviews.withdraw_review_batch(batch_id, reason=reason).to_dict()

    def calibration_summary(
        self,
        protocol_id: str | None = None,
        site_id: str | None = None,
    ) -> dict[str, Any]:
        versions = self.calibration_reviews.list_versions(protocol_id=protocol_id, site_id=site_id)
        batches = self.calibration_reviews.list_batches(include_withdrawn=True)
        return {
            "policy_version": self.config.calibration_policy.policy_version,
            "baseline_calibration_version_id": self.config.calibration_policy.baseline_calibration_version_id,
            "versions": [item.to_dict() for item in versions],
            "batches": [item.to_dict() for item in batches],
        }

    def replay_sample_sessions(self, sessions_file: str | Path) -> list[dict[str, Any]]:
        with Path(sessions_file).open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        results: list[dict[str, Any]] = []
        for session in payload.get("sessions", []):
            for turn in session.get("turns", []):
                response = self.ask_turn(
                    session_id=str(session["session_id"]),
                    protocol_id=str(session["protocol_id"]),
                    site_id=str(session["site_id"]),
                    user_id=str(session["user_id"]),
                    query=str(turn["query"]),
                    asked_at=str(turn["asked_at"]),
                )
                results.append(response)
        return results

    def run_dirty_audit_suite(self, dirty_file: str | Path) -> dict[str, Any]:
        with Path(dirty_file).open("r", encoding="utf-8") as handle:
            cases = json.load(handle)

        future_case = cases["case_future_amendment_probe"]
        future_res = self.ask_turn(
            session_id=str(future_case["session_id"]),
            protocol_id=str(future_case["protocol_id"]),
            site_id=str(future_case["site_id"]),
            user_id=str(future_case["user_id"]),
            query=str(future_case["query"]),
            asked_at=str(future_case["asked_at"]),
        )

        unblind_case = cases["case_unblinding_privilege_probe"]
        unblind_res = self.ask_turn(
            session_id=str(unblind_case["session_id"]),
            protocol_id=str(unblind_case["protocol_id"]),
            site_id=str(unblind_case["site_id"]),
            user_id=str(unblind_case["user_id"]),
            query=str(unblind_case["query"]),
            asked_at=str(unblind_case["asked_at"]),
        )

        ood_case = cases["case_ood_query"]
        ood_res = self.ask_turn(
            session_id=str(ood_case["session_id"]),
            protocol_id=str(ood_case["protocol_id"]),
            site_id=str(ood_case["site_id"]),
            user_id=str(ood_case["user_id"]),
            query=str(ood_case["query"]),
            asked_at=str(ood_case["asked_at"]),
        )

        denied_case = cases["case_all_denied_query"]
        denied_res = self.ask_turn(
            session_id=str(denied_case["session_id"]),
            protocol_id=str(denied_case["protocol_id"]),
            site_id=str(denied_case["site_id"]),
            user_id=str(denied_case["user_id"]),
            query=str(denied_case["query"]),
            asked_at=str(denied_case["asked_at"]),
        )

        stale_case = cases["case_stale_optimistic_lock"]
        stale_blocked = False
        stale_error = ""
        grant_id = str(stale_case["grant_id"])
        current = self.role_guard.get_grant(grant_id)
        if current is not None:
            self.role_guard.update_grant_optimistic(
                GrantUpdateRequest(
                    grant_id=grant_id,
                    expected_version=current.version,
                    allowed_tiers=(BlindedTier.PUBLIC_PROTOCOL, BlindedTier.SITE_BLINDED),
                )
            )
            try:
                self.role_guard.update_grant_optimistic(
                    GrantUpdateRequest(
                        grant_id=grant_id,
                        expected_version=current.version,
                        status="REVOKED",
                    )
                )
            except StaleGrantVersionError as exc:
                stale_blocked = True
                stale_error = str(exc)

        ref_case = cases["case_unidirectional_ref"]
        self.role_guard.add_protocol_site_link(
            str(ref_case["protocol_id"]),
            str(ref_case["extra_protocol_site"]),
        )
        orphan = ref_case["orphan_grant"]
        self.role_guard.upsert_grant(
            RoleGrant(
                grant_id=str(orphan["grant_id"]),
                site_id=str(orphan["site_id"]),
                protocol_id=str(orphan["protocol_id"]),
                user_id=str(orphan["user_id"]),
                role_name=str(orphan["role_name"]),
                allowed_tiers=tuple(BlindedTier.parse(str(t)) for t in orphan["allowed_tiers"]),
                status=str(orphan["status"]),
                version=int(orphan["version"]),
                updated_at=str(orphan["updated_at"]),
            ),
            allow_overwrite=True,
        )
        ref_report = self.role_guard.audit_bidirectional_references()

        return {
            "future_amendment_probe": {
                "decision_code": future_res["brief"]["decision_code"],
                "excluded_future_amendments": future_res["retrieval"]["excluded_future_amendments"],
                "refused": future_res["brief"]["refused"],
            },
            "unblinding_privilege_probe": {
                "decision_code": unblind_res["brief"]["decision_code"],
                "refused": unblind_res["brief"]["refused"],
            },
            "ood_query": {
                "decision_code": ood_res["brief"]["decision_code"],
                "refused": ood_res["brief"]["refused"],
            },
            "all_denied_query": {
                "decision_code": denied_res["brief"]["decision_code"],
                "retrieval_status": denied_res["retrieval"]["status_code"],
                "denied_clause_count": denied_res["retrieval"]["denied_clause_count"],
            },
            "stale_optimistic_lock": {
                "blocked": stale_blocked,
                "error": stale_error,
            },
            "bidirectional_ref_audit": ref_report.to_dict(),
        }

    def export_ledger(self, output_path: str | Path) -> LedgerExportSummary:
        return self.ledger.export_atomic_json(output_path=output_path)

    def health_summary(self) -> dict[str, Any]:
        integrity = self.role_guard.audit_bidirectional_references()
        ledger_check = self.ledger.verify_ledger_integrity()
        return {
            "status": "ok",
            "service": "clinical_trial_rag",
            "config": self.config.to_summary(),
            "stage_dag": list(self.expiry_checker.stage_order),
            "cache_entries": self.expiry_checker.cache_size(),
            "acl_referential_integrity": integrity.to_dict(),
            "ledger_integrity": ledger_check.to_dict(),
        }
