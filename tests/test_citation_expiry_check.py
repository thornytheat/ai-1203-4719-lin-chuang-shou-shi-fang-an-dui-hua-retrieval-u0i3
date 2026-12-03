from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from clinical_trial_rag.blinded_role_guard import (
    BlindedRoleGuardService,
    BlindedTier,
    GrantUpdateRequest,
    ProtocolSiteRegistry,
    RoleGrant,
)
from clinical_trial_rag.citation_expiry_check import (
    CacheGraphCycleError,
    CitationExpiryCheckService,
    validate_stage_dag,
)
from clinical_trial_rag.dialog_coref_tracker import DialogCorefTrackerService
from clinical_trial_rag.eligibility_retriever import EligibilityRetrieverService, RetrievalPolicy
from clinical_trial_rag.protocol_amend_vault import ProtocolAmendVaultService


class TestCitationExpiryCheck(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        db_path = Path(self.tmpdir.name) / "expiry.sqlite3"
        self.role_guard = BlindedRoleGuardService(db_path)
        self.vault = ProtocolAmendVaultService(db_path)
        self.coref = DialogCorefTrackerService()
        self.retriever = EligibilityRetrieverService(
            role_guard=self.role_guard,
            amend_vault=self.vault,
            policy=RetrievalPolicy(min_score=0.05),
        )
        self.expiry = CitationExpiryCheckService(
            role_guard=self.role_guard,
            amend_vault=self.vault,
            code_version="2026.12.01",
        )
        self.role_guard.register_protocol(
            ProtocolSiteRegistry(
                protocol_id="ONCO-2026-III",
                study_title="NSCLC III",
                sponsor_code="SP-01",
                authorized_sites=("SITE-BJ-01",),
            )
        )
        self.role_guard.upsert_grant(
            RoleGrant(
                grant_id="GR-BJ-CRC",
                site_id="SITE-BJ-01",
                protocol_id="ONCO-2026-III",
                user_id="crc_lin",
                role_name="BLINDED_CRC",
                allowed_tiers=(BlindedTier.PUBLIC_PROTOCOL, BlindedTier.SITE_BLINDED),
                version=1,
            )
        )
        self.vault.ingest_amendment(
            protocol_id="ONCO-2026-III",
            amendment_id="AMD-2.0",
            ethics_approval_no="EC-02",
            effective_at="2026-11-01T00:00:00Z",
            summary="v2",
            clauses_payload=[
                {
                    "clause_id": "INC-02",
                    "section": "入选标准",
                    "blinded_tier": "SITE_BLINDED",
                    "site_scope": ["SITE-BJ-01"],
                    "title": "肾功能阈值",
                    "text": "eGFR ≥60 mL/min。",
                }
            ],
        )

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _seed_first_turn(self, config_hash: str = "cfg_hash_v1") -> str:
        resolved = self.coref.resolve_turn("SES-EXP", "肾功能 eGFR 要求", "2026-11-10T00:00:00Z")
        outcome = self.retriever.retrieve(
            protocol_id="ONCO-2026-III",
            site_id="SITE-BJ-01",
            user_id="crc_lin",
            as_of_timestamp="2026-11-10T00:00:00Z",
            resolved_query=resolved,
        )
        self.expiry.record_retrieval_and_pins(
            session_id="SES-EXP",
            turn_no=1,
            rewritten_query=resolved.rewritten_query,
            config_hash=config_hash,
            outcome=outcome,
        )
        return resolved.rewritten_query

    def test_trap54_cycle_in_stage_cache_graph_raises_explicit_cycle_path(self) -> None:
        """TRAP-54: cyclic multi-stage cache dependency graph raises CacheGraphCycleError with cycle path."""
        cyclic = {
            "dialog_coref": ("citation_expiry",),
            "eligibility_retrieval": ("dialog_coref",),
            "citation_expiry": ("eligibility_retrieval",),
        }
        with self.assertRaises(CacheGraphCycleError) as ctx:
            validate_stage_dag(cyclic)
        self.assertGreaterEqual(len(ctx.exception.cycle_path), 3)
        self.assertEqual(ctx.exception.cycle_path[0], ctx.exception.cycle_path[-1])

    def test_trap54_config_hash_change_invalidates_cache_and_pins(self) -> None:
        """TRAP-54: mutating config_hash forces cache miss and expires stale pins instead of reusing old cache."""
        query = self._seed_first_turn(config_hash="cfg_hash_v1")
        report_hit, cached = self.expiry.inspect_and_lookup_cache(
            session_id="SES-EXP",
            protocol_id="ONCO-2026-III",
            site_id="SITE-BJ-01",
            user_id="crc_lin",
            as_of_timestamp="2026-11-10T01:00:00Z",
            rewritten_query=query,
            config_hash="cfg_hash_v1",
        )
        self.assertTrue(report_hit.cache_hit)
        self.assertIsNotNone(cached)

        report_miss, cached_after = self.expiry.inspect_and_lookup_cache(
            session_id="SES-EXP",
            protocol_id="ONCO-2026-III",
            site_id="SITE-BJ-01",
            user_id="crc_lin",
            as_of_timestamp="2026-11-10T01:00:00Z",
            rewritten_query=query,
            config_hash="cfg_hash_v2_new_bm25",
        )
        self.assertFalse(report_miss.cache_hit)
        self.assertTrue(report_miss.requires_re_retrieval)
        self.assertIsNone(cached_after)
        self.assertIn("CONFIG_HASH_CHANGED", report_miss.invalidation_reasons)
        self.assertNotEqual(report_hit.cache_key, report_miss.cache_key)

    def test_trap54_code_version_change_invalidates_cache_key(self) -> None:
        """TRAP-54: bumping code_version changes fingerprint and invalidates prior pins."""
        query = self._seed_first_turn(config_hash="cfg_hash_v1")
        self.expiry.code_version = "2026.12.02"
        report, cached = self.expiry.inspect_and_lookup_cache(
            session_id="SES-EXP",
            protocol_id="ONCO-2026-III",
            site_id="SITE-BJ-01",
            user_id="crc_lin",
            as_of_timestamp="2026-11-10T02:00:00Z",
            rewritten_query=query,
            config_hash="cfg_hash_v1",
        )
        self.assertFalse(report.cache_hit)
        self.assertIsNone(cached)
        self.assertIn("CODE_VERSION_CHANGED", report.invalidation_reasons)

    def test_protocol_amendment_upgrade_expires_old_session_citations(self) -> None:
        query = self._seed_first_turn()
        self.vault.ingest_amendment(
            protocol_id="ONCO-2026-III",
            amendment_id="AMD-3.0",
            ethics_approval_no="EC-03",
            effective_at="2026-11-15T00:00:00Z",
            supersedes="AMD-2.0",
            summary="v3",
            clauses_payload=[
                {
                    "clause_id": "INC-02",
                    "section": "入选标准",
                    "blinded_tier": "SITE_BLINDED",
                    "site_scope": ["SITE-BJ-01"],
                    "title": "肾功能阈值 3.0",
                    "text": "eGFR ≥50 mL/min。",
                }
            ],
        )
        report, cached = self.expiry.inspect_and_lookup_cache(
            session_id="SES-EXP",
            protocol_id="ONCO-2026-III",
            site_id="SITE-BJ-01",
            user_id="crc_lin",
            as_of_timestamp="2026-11-16T00:00:00Z",
            rewritten_query=query,
            config_hash="cfg_hash_v1",
        )
        self.assertTrue(report.requires_re_retrieval)
        self.assertFalse(report.cache_hit)
        self.assertIsNone(cached)
        self.assertEqual(len(report.expired_citations), 1)
        self.assertEqual(report.expired_citations[0].expiry_reason, "PROTOCOL_AMENDMENT_SUPERSEDED")
        self.assertEqual(report.expired_citations[0].current_amendment_id, "AMD-3.0")

    def test_grant_downgrade_or_revocation_expires_session_citations(self) -> None:
        query = self._seed_first_turn()
        self.role_guard.update_grant_optimistic(
            GrantUpdateRequest(
                grant_id="GR-BJ-CRC",
                expected_version=1,
                allowed_tiers=(BlindedTier.PUBLIC_PROTOCOL,),
            )
        )
        report, cached = self.expiry.inspect_and_lookup_cache(
            session_id="SES-EXP",
            protocol_id="ONCO-2026-III",
            site_id="SITE-BJ-01",
            user_id="crc_lin",
            as_of_timestamp="2026-11-10T02:00:00Z",
            rewritten_query=query,
            config_hash="cfg_hash_v1",
        )
        self.assertTrue(report.requires_re_retrieval)
        self.assertIsNone(cached)
        self.assertIn("BLINDED_ACL_GRANT_CHANGED", report.invalidation_reasons)
        self.assertEqual(len(self.expiry.get_session_pins("SES-EXP")), 0)

    def test_valid_stage_dag_returns_deterministic_topological_order(self) -> None:
        order = self.expiry.stage_order
        self.assertLess(order.index("blinded_acl"), order.index("eligibility_retrieval"))
        self.assertLess(order.index("eligibility_retrieval"), order.index("citation_expiry"))
        self.assertLess(order.index("citation_expiry"), order.index("crc_ledger"))


if __name__ == "__main__":
    unittest.main()
