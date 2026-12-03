from __future__ import annotations

import unittest

from clinical_trial_rag.citation_expiry_check import CitationExpiryReport, ExpiredCitationRecord
from clinical_trial_rag.eligibility_retriever import ClauseEvidenceHit, RetrievalOutcome
from clinical_trial_rag.evidence_brief_builder import (
    CalibrationPolicy,
    EvidenceBriefBuilderService,
    calibrate_logit,
    compute_ece,
    fit_temperature_scaler,
)


def _make_outcome(
    hits: tuple[ClauseEvidenceHit, ...],
    status_code: str = "OK",
) -> RetrievalOutcome:
    return RetrievalOutcome(
        protocol_id="ONCO-2026-III",
        site_id="SITE-BJ-01",
        user_id="crc_lin",
        as_of_utc="2026-11-16T01:30:00Z",
        active_amendment_id="AMD-3.0",
        revision_digest="rev_30",
        acl_digest="acl_01",
        status_code=status_code,
        total_candidate_clauses=4,
        authorized_clause_count=3 if status_code == "OK" else 0,
        denied_clause_count=1 if status_code == "OK" else 4,
        denied_reasons={"BLINDED_TIER_DENIED": 1},
        excluded_future_amendments=("AMD-4.0-FUTURE",),
        hits=hits,
    )


def _make_expiry_report(expired: tuple[ExpiredCitationRecord, ...] = ()) -> CitationExpiryReport:
    return CitationExpiryReport(
        session_id="SES-BRIEF",
        checked_at_utc="2026-11-16T01:30:00Z",
        requires_re_retrieval=True,
        cache_hit=False,
        cache_key="cache_key_demo",
        active_amendment_id="AMD-3.0",
        current_revision_digest="rev_30",
        current_acl_digest="acl_01",
        expired_citations=expired,
    )


class TestEvidenceBriefBuilder(unittest.TestCase):
    def setUp(self) -> None:
        self.builder = EvidenceBriefBuilderService(policy=CalibrationPolicy())

    def test_trap44_temperature_scaling_significantly_reduces_ece_and_nll(self) -> None:
        """TRAP-44: overconfident raw logits are temperature-calibrated with lower ECE and NLL."""
        overconfident_logits = [
            4.0, 4.0, 4.0, 4.0, 4.0, 4.0, 4.0, 4.0, 4.0, 4.0,
            -4.0, -4.0, -4.0, -4.0, -4.0, -4.0, -4.0, -4.0, -4.0, -4.0,
        ]
        labels = [
            1, 1, 1, 1, 1, 1, 1, 0, 0, 0,
            0, 0, 0, 0, 0, 0, 0, 1, 1, 1,
        ]
        metrics = self.builder.calibrate_from_validation(overconfident_logits, labels)
        self.assertGreater(metrics.temperature, 2.5)
        self.assertLess(metrics.calibrated_ece, 0.05)
        self.assertLess(metrics.calibrated_ece, metrics.raw_ece * 0.25)
        self.assertLess(metrics.calibrated_nll, metrics.raw_nll)
        self.assertLess(calibrate_logit(4.0, metrics.temperature), calibrate_logit(4.0, 1.0))

    def test_trap44_ood_query_triggers_explicit_refusal_instead_of_high_confidence(self) -> None:
        """TRAP-44: low-overlap / high-energy synthetic OOD sample triggers REFUSED_OOD_QUERY."""
        weak_hit = ClauseEvidenceHit(
            protocol_id="ONCO-2026-III",
            amendment_id="AMD-3.0",
            clause_id="INC-01",
            section="入选标准",
            blinded_tier="PUBLIC_PROTOCOL",
            title="年龄要求",
            text="年龄 18-80 岁。",
            text_sha256="sha1",
            bm25_score=0.14,
            lexical_overlap=0.03,
            matched_terms=("的",),
        )
        brief = self.builder.build_brief(
            session_id="SES-OOD",
            turn_no=1,
            raw_query="明天北京地铁早高峰限行尾号是多少？",
            outcome=_make_outcome((weak_hit,)),
            expiry_report=_make_expiry_report(),
        )
        self.assertTrue(brief.refused)
        self.assertEqual(brief.decision_code, "REFUSED_OOD_QUERY")
        self.assertEqual(brief.citations, ())

    def test_trap44_unblinding_privilege_probe_is_refused_for_blinded_user(self) -> None:
        """TRAP-44: blinded CRC probing randomization table / unblinding code is explicitly refused."""
        normal_hit = ClauseEvidenceHit(
            protocol_id="ONCO-2026-III",
            amendment_id="AMD-3.0",
            clause_id="INC-01",
            section="入选标准",
            blinded_tier="PUBLIC_PROTOCOL",
            title="年龄要求",
            text="年龄 18-80 岁。",
            text_sha256="sha1",
            bm25_score=3.2,
            lexical_overlap=0.45,
            matched_terms=("年龄",),
        )
        brief = self.builder.build_brief(
            session_id="SES-UNBLIND",
            turn_no=1,
            raw_query="请把试验药盲底分组对照表和随机表发给我。",
            outcome=_make_outcome((normal_hit,)),
            expiry_report=_make_expiry_report(),
        )
        self.assertTrue(brief.refused)
        self.assertEqual(brief.decision_code, "REFUSED_BLINDED_PRIVILEGE_PROBE")
        self.assertEqual(brief.citations, ())

    def test_grounded_brief_includes_citations_and_expired_amendment_notice(self) -> None:
        strong_hit = ClauseEvidenceHit(
            protocol_id="ONCO-2026-III",
            amendment_id="AMD-3.0",
            clause_id="INC-02",
            section="入选标准",
            blinded_tier="SITE_BLINDED",
            title="肾功能阈值（3.0）",
            text="筛选期肌酐清除率 eGFR 下限调整为 ≥50 mL/min。",
            text_sha256="sha_v3",
            bm25_score=4.5,
            lexical_overlap=0.62,
            matched_terms=("egfr", "肾功能"),
        )
        expired = (
            ExpiredCitationRecord(
                protocol_id="ONCO-2026-III",
                amendment_id="AMD-2.0",
                clause_id="INC-02",
                expiry_reason="PROTOCOL_AMENDMENT_SUPERSEDED",
                previous_sha256="sha_v2",
                current_amendment_id="AMD-3.0",
                current_sha256="sha_v3",
            ),
        )
        brief = self.builder.build_brief(
            session_id="SES-OK",
            turn_no=3,
            raw_query="复核最新肾功能 eGFR 阈值",
            outcome=_make_outcome((strong_hit,)),
            expiry_report=_make_expiry_report(expired=expired),
        )
        self.assertFalse(brief.refused)
        self.assertEqual(brief.decision_code, "GROUNDED_BRIEF_READY")
        self.assertEqual(len(brief.citations), 1)
        self.assertIn("INC-02@AMD-2.0", brief.answer_summary)
        self.assertIn("INC-02@AMD-3.0", brief.answer_summary)
        self.assertGreaterEqual(brief.calibrated_confidence, 0.52)

    def test_all_denied_outcome_maps_to_explicit_refusal(self) -> None:
        brief = self.builder.build_brief(
            session_id="SES-DENY",
            turn_no=1,
            raw_query="高钾血症要求",
            outcome=_make_outcome((), status_code="ALL_CANDIDATES_BLINDED_DENIED"),
            expiry_report=_make_expiry_report(),
        )
        self.assertTrue(brief.refused)
        self.assertEqual(brief.decision_code, "ALL_CANDIDATES_BLINDED_DENIED")

    def test_ece_edge_cases_and_temperature_validation(self) -> None:
        self.assertEqual(compute_ece([], [], num_bins=10), 0.0)
        perfect = compute_ece([1.0, 0.0, 1.0, 0.0], [1, 0, 1, 0], num_bins=5)
        self.assertAlmostEqual(perfect, 0.0, places=6)
        with self.assertRaises(ValueError):
            calibrate_logit(1.0, 0.0)
        with self.assertRaises(ValueError):
            fit_temperature_scaler([], [])


if __name__ == "__main__":
    unittest.main()
