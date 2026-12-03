from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from clinical_trial_rag.blinded_role_guard import (
    BlindedRoleGuardService,
    BlindedTier,
    ProtocolSiteRegistry,
    RoleGrant,
)
from clinical_trial_rag.dialog_coref_tracker import DialogCorefTrackerService
from clinical_trial_rag.eligibility_retriever import (
    EligibilityRetrieverService,
    EvaluatedQuerySample,
    RetrievalPolicy,
    evaluate_retrieval_metrics,
)
from clinical_trial_rag.protocol_amend_vault import ProtocolAmendVaultService


class TestEligibilityRetriever(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        db_path = Path(self.tmpdir.name) / "retriever.sqlite3"
        self.role_guard = BlindedRoleGuardService(db_path)
        self.vault = ProtocolAmendVaultService(db_path)
        self.coref = DialogCorefTrackerService()
        self.retriever = EligibilityRetrieverService(
            role_guard=self.role_guard,
            amend_vault=self.vault,
            policy=RetrievalPolicy(min_score=0.1),
        )
        self.role_guard.register_protocol(
            ProtocolSiteRegistry(
                protocol_id="ONCO-2026-III",
                study_title="NSCLC III",
                sponsor_code="SP-01",
                authorized_sites=("SITE-BJ-01", "SITE-CD-04"),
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
            )
        )
        self.role_guard.upsert_grant(
            RoleGrant(
                grant_id="GR-CD-NONE",
                site_id="SITE-CD-04",
                protocol_id="ONCO-2026-III",
                user_id="crc_revoked",
                role_name="BLINDED_CRC",
                allowed_tiers=(BlindedTier.PUBLIC_PROTOCOL,),
                status="REVOKED",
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
                    "title": "肾功能基线",
                    "text": "筛选期肌酐清除率 eGFR ≥60 mL/min，总胆红素 ≤25.6 μmol/L。",
                },
                {
                    "clause_id": "PHARM-01",
                    "section": "药房配药",
                    "blinded_tier": "UNBLINDED_PHARMACY",
                    "site_scope": ["SITE-BJ-01"],
                    "title": "非盲药师配药",
                    "text": "试验组 A-301 200 mg 与生理盐水安慰剂盲底编号由非盲药师核对。",
                },
            ],
        )

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_pre_retrieval_acl_excludes_unblinded_pharmacy_clause(self) -> None:
        resolved = self.coref.resolve_turn("S1", "非盲药师安慰剂盲底编号与 A-301 配药", "2026-11-05T00:00:00Z")
        outcome = self.retriever.retrieve(
            protocol_id="ONCO-2026-III",
            site_id="SITE-BJ-01",
            user_id="crc_lin",
            as_of_timestamp="2026-11-05T00:00:00Z",
            resolved_query=resolved,
        )
        self.assertEqual(outcome.authorized_clause_count, 1)
        self.assertEqual(outcome.denied_clause_count, 1)
        self.assertEqual(outcome.hits, ())
        self.assertEqual(outcome.status_code, "EMPTY_HIT_NO_AUTHORIZED_CLAUSE")

    def test_trap42_future_amendment_does_not_leak_into_historical_idf_or_score(self) -> None:
        """TRAP-42: ingesting a future amendment must leave historical IDF and BM25 scores bit-identical."""
        resolved = self.coref.resolve_turn("S2", "肾功能 eGFR 阈值是多少？", "2026-11-05T00:00:00Z")
        before = self.retriever.retrieve(
            protocol_id="ONCO-2026-III",
            site_id="SITE-BJ-01",
            user_id="crc_lin",
            as_of_timestamp="2026-11-05T00:00:00Z",
            resolved_query=resolved,
        )
        self.vault.ingest_amendment(
            protocol_id="ONCO-2026-III",
            amendment_id="AMD-4.0-FUTURE",
            ethics_approval_no="EC-04",
            effective_at="2026-12-20T00:00:00Z",
            summary="future",
            clauses_payload=[
                {
                    "clause_id": "INC-99",
                    "section": "探索队列",
                    "blinded_tier": "PUBLIC_PROTOCOL",
                    "title": "未来队列",
                    "text": "超敏 ctDNA-MRD-2027 与 eGFR 联合评估。",
                }
            ],
        )
        after = self.retriever.retrieve(
            protocol_id="ONCO-2026-III",
            site_id="SITE-BJ-01",
            user_id="crc_lin",
            as_of_timestamp="2026-11-05T00:00:00Z",
            resolved_query=resolved,
        )
        self.assertEqual(before.idf_snapshot, after.idf_snapshot)
        self.assertEqual(len(before.hits), 1)
        self.assertEqual(before.hits[0].bm25_score, after.hits[0].bm25_score)
        self.assertIn("AMD-4.0-FUTURE", after.excluded_future_amendments)

    def test_trap43_all_candidates_denied_returns_safe_status(self) -> None:
        """TRAP-43: revoked user with zero authorized clauses returns ALL_CANDIDATES_BLINDED_DENIED safely."""
        resolved = self.coref.resolve_turn("S3", "eGFR 要求", "2026-11-05T00:00:00Z")
        outcome = self.retriever.retrieve(
            protocol_id="ONCO-2026-III",
            site_id="SITE-CD-04",
            user_id="crc_revoked",
            as_of_timestamp="2026-11-05T00:00:00Z",
            resolved_query=resolved,
        )
        self.assertEqual(outcome.status_code, "ALL_CANDIDATES_BLINDED_DENIED")
        self.assertEqual(outcome.authorized_clause_count, 0)
        self.assertEqual(outcome.hits, ())

    def test_trap43_metrics_zero_positive_and_zero_hit_never_divide_by_zero(self) -> None:
        """TRAP-43: empty positive sets and empty hit lists compute safe metrics without 0/0 errors."""
        empty_bucket = [
            EvaluatedQuerySample(
                query_id="Q-EMPTY-1",
                ranked_clause_ids=(),
                ranked_scores=(),
                relevant_clause_ids=frozenset(),
                predicted_positive_ids=frozenset(),
            ),
            EvaluatedQuerySample(
                query_id="Q-EMPTY-2",
                ranked_clause_ids=("INC-02",),
                ranked_scores=(0.8,),
                relevant_clause_ids=frozenset(),
                predicted_positive_ids=frozenset({"INC-02"}),
            ),
        ]
        metrics = evaluate_retrieval_metrics(empty_bucket, top_k=5)
        self.assertEqual(metrics.status_code, "ALL_NEGATIVE_OR_EMPTY_POSITIVE_BUCKET")
        self.assertEqual(metrics.empty_positive_queries, 2)
        self.assertEqual(metrics.zero_hit_queries, 1)
        self.assertEqual(metrics.mean_ndcg_at_k, 0.0)
        self.assertEqual(metrics.pr_auc, 0.0)

    def test_trap43_metrics_mixed_valid_and_empty_queries(self) -> None:
        """TRAP-43: mixed batch separates empty-positive count while reporting accurate NDCG/PR-AUC/F1."""
        samples = [
            EvaluatedQuerySample(
                query_id="Q-VALID",
                ranked_clause_ids=("INC-02", "EXC-01"),
                ranked_scores=(2.5, 0.4),
                relevant_clause_ids=frozenset({"INC-02"}),
                predicted_positive_ids=frozenset({"INC-02"}),
            ),
            EvaluatedQuerySample(
                query_id="Q-NO-POS",
                ranked_clause_ids=(),
                ranked_scores=(),
                relevant_clause_ids=frozenset(),
                predicted_positive_ids=frozenset(),
            ),
        ]
        metrics = evaluate_retrieval_metrics(samples, top_k=5)
        self.assertEqual(metrics.status_code, "OK_WITH_EMPTY_POSITIVE_EXCLUSIONS")
        self.assertEqual(metrics.valid_positive_queries, 1)
        self.assertEqual(metrics.empty_positive_queries, 1)
        self.assertAlmostEqual(metrics.mean_ndcg_at_k, 1.0, places=5)
        self.assertAlmostEqual(metrics.pr_auc, 1.0, places=5)
        self.assertAlmostEqual(metrics.micro_f1, 1.0, places=5)

    def test_no_effective_amendment_before_first_effective_date(self) -> None:
        resolved = self.coref.resolve_turn("S4", "eGFR 要求", "2026-10-01T00:00:00Z")
        outcome = self.retriever.retrieve(
            protocol_id="ONCO-2026-III",
            site_id="SITE-BJ-01",
            user_id="crc_lin",
            as_of_timestamp="2026-10-01T00:00:00Z",
            resolved_query=resolved,
        )
        self.assertEqual(outcome.status_code, "NO_EFFECTIVE_PROTOCOL_AMENDMENT")
        self.assertIsNone(outcome.active_amendment_id)


if __name__ == "__main__":
    unittest.main()
