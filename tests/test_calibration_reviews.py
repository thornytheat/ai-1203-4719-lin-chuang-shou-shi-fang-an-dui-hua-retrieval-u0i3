from __future__ import annotations

import json
import math
import tempfile
import threading
import unittest
from pathlib import Path

from clinical_trial_rag.blinded_role_guard import (
    BlindedRoleGuardService,
    BlindedTier,
    ProtocolSiteRegistry,
    RoleGrant,
)
from clinical_trial_rag.calibration_reviews import (
    BatchAlreadyWithdrawnError,
    CalibrationReviewService,
    ReviewBatchConflictError,
    ReviewBatchInput,
    ReviewSampleInput,
    UnknownReviewBatchError,
)
from clinical_trial_rag.crc_query_ledger import CrcQueryLedgerService
from clinical_trial_rag.evidence_brief_builder import (
    CalibrationPolicy,
    EvidenceBriefBuilderService,
    calibrate_logit,
)
from clinical_trial_rag.citation_expiry_check import CitationExpiryReport
from clinical_trial_rag.eligibility_retriever import ClauseEvidenceHit, RetrievalOutcome

QUERY = "肾功能 eGFR 筛选阈值是多少？"


def _samples(prefix: str, count: int, verdict: str, raw_logit: float = 2.4) -> tuple[ReviewSampleInput, ...]:
    return tuple(
        ReviewSampleInput(
            sample_id=f"{prefix}-{idx}",
            query=QUERY,
            raw_logit=raw_logit,
            system_decision="GROUNDED_BRIEF_READY",
            verdict=verdict,
            receipt_id=f"RCP-{prefix}-{idx}",
        )
        for idx in range(count)
    )


def _batch(batch_id: str, site_id: str, samples: tuple[ReviewSampleInput, ...]) -> ReviewBatchInput:
    return ReviewBatchInput(
        batch_id=batch_id,
        site_id=site_id,
        protocol_id="ONCO-2026-III",
        tier="SITE_BLINDED",
        reviewer="reviewer_01",
        reviewed_at="2026-11-20T00:00:00Z",
        samples=samples,
    )


def _make_outcome(protocol_id: str, site_id: str) -> RetrievalOutcome:
    hit = ClauseEvidenceHit(
        protocol_id=protocol_id,
        amendment_id="AMD-3.0",
        clause_id="INC-02",
        section="入选标准",
        blinded_tier="SITE_BLINDED",
        title="肾功能阈值（3.0）",
        text="筛选期肌酐清除率 eGFR 下限调整为 ≥50 mL/min。",
        text_sha256="sha_v3",
        bm25_score=3.9,
        lexical_overlap=0.55,
        matched_terms=("egfr", "肾功能"),
    )
    return RetrievalOutcome(
        protocol_id=protocol_id,
        site_id=site_id,
        user_id="crc_lin_01",
        as_of_utc="2026-11-16T01:30:00Z",
        active_amendment_id="AMD-3.0",
        revision_digest="rev_30",
        acl_digest="acl_01",
        status_code="OK",
        total_candidate_clauses=4,
        authorized_clause_count=3,
        denied_clause_count=1,
        denied_reasons={"BLINDED_TIER_DENIED": 1},
        excluded_future_amendments=(),
        hits=(hit,),
    )


def _expiry(session_id: str) -> CitationExpiryReport:
    return CitationExpiryReport(
        session_id=session_id,
        checked_at_utc="2026-11-16T01:30:00Z",
        requires_re_retrieval=True,
        cache_hit=False,
        cache_key="ck_demo",
        active_amendment_id="AMD-3.0",
        current_revision_digest="rev_30",
        current_acl_digest="acl_01",
    )


class TestCalibrationReviewService(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "cal.sqlite3"
        self.policy = CalibrationPolicy(min_calibration_samples=2, min_form_review_samples=3)
        self.service = CalibrationReviewService(
            db_path=self.db_path,
            policy=self.policy,
            acl_tier_resolver=lambda protocol_id, site_id, user_id: "SITE_BLINDED",
        )

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_review_batch_fits_site_and_shared_versions_with_metrics(self) -> None:
        result = self.service.apply_review_batch(_batch("B-SH", "SITE-SH-02", _samples("SH", 3, "CORRECT")))
        self.assertTrue(result.applied)
        self.assertFalse(result.replay)
        self.assertEqual(result.site_sample_count, 3)
        self.assertEqual(result.shared_sample_count, 3)
        self.assertIsNotNone(result.site_version_id)
        self.assertIsNotNone(result.shared_version_id)
        self.assertEqual(result.site_metrics["sample_count"], 3)
        self.assertLess(result.site_metrics["calibrated_ece"], result.site_metrics["raw_ece"] + 1e-9)
        site_version = self.service.get_version(result.site_version_id)  # type: ignore[arg-type]
        self.assertIsNotNone(site_version)
        self.assertEqual(site_version.scope, "SITE")  # type: ignore[union-attr]
        self.assertEqual((site_version.source_batch_ids), ("B-SH",))  # type: ignore[union-attr]

    def test_replaying_same_review_batch_takes_effect_only_once(self) -> None:
        batch = _batch("B-REPLAY", "SITE-BJ-01", _samples("BJ", 2, "CORRECT"))
        first = self.service.apply_review_batch(batch)
        second = self.service.apply_review_batch(batch)
        self.assertTrue(first.applied)
        self.assertFalse(second.applied)
        self.assertTrue(second.replay)
        self.assertEqual(second.reason_code, "REPLAY_IDENTICAL_BATCH_NO_EFFECT")
        self.assertEqual(second.site_version_id, first.site_version_id)
        versions = self.service.list_versions(site_id="SITE-BJ-01")
        self.assertEqual(len(versions), 1)
        self.assertEqual(versions[0].status, "ACTIVE")
        samples = self.service.list_samples(site_id="SITE-BJ-01")
        self.assertEqual(len(samples), 2)

    def test_same_batch_id_with_different_payload_is_rejected(self) -> None:
        self.service.apply_review_batch(_batch("B-CONFLICT", "SITE-BJ-01", _samples("BJ", 2, "CORRECT")))
        conflicting = _batch("B-CONFLICT", "SITE-BJ-01", _samples("BJ", 2, "MISJUDGED"))
        with self.assertRaises(ReviewBatchConflictError):
            self.service.apply_review_batch(conflicting)

    def test_second_batch_supersedes_previous_site_version_and_records_predecessor(self) -> None:
        first = self.service.apply_review_batch(_batch("B1", "SITE-BJ-01", _samples("B1", 2, "CORRECT")))
        second = self.service.apply_review_batch(_batch("B2", "SITE-BJ-01", _samples("B2", 2, "MISJUDGED")))
        self.assertNotEqual(first.site_version_id, second.site_version_id)
        old_version = self.service.get_version(first.site_version_id)  # type: ignore[arg-type]
        self.assertEqual(old_version.status, "SUPERSEDED")  # type: ignore[union-attr]
        new_version = self.service.get_version(second.site_version_id)  # type: ignore[arg-type]
        self.assertEqual(new_version.predecessor_version_id, first.site_version_id)  # type: ignore[union-attr]
        self.assertEqual(new_version.source_batch_ids, ("B1", "B2"))  # type: ignore[union-attr]

    def test_withdrawal_revokes_dependent_versions_and_forces_refit(self) -> None:
        first = self.service.apply_review_batch(_batch("B-W1", "SITE-SH-02", _samples("W1", 3, "CORRECT")))
        second = self.service.apply_review_batch(_batch("B-W2", "SITE-GZ-03", _samples("W2", 3, "CORRECT")))
        self.assertIn("B-W2", self.service.get_version(second.shared_version_id).source_batch_ids)  # type: ignore[arg-type]

        withdraw = self.service.withdraw_review_batch("B-W2", reason="复核结论撤回")
        self.assertTrue(withdraw.withdrawn)
        self.assertIn(second.site_version_id, withdraw.revoked_version_ids)
        self.assertIn(second.shared_version_id, withdraw.revoked_version_ids)

        revoked_shared = self.service.get_version(second.shared_version_id)  # type: ignore[arg-type]
        self.assertEqual(revoked_shared.status, "REVOKED")  # type: ignore[union-attr]
        self.assertEqual(revoked_shared.revocation_reason, "PROVENANCE_REVIEW_BATCH_WITHDRAWN")  # type: ignore[union-attr]

        # Shared calibration is rebuilt from the surviving site only; it can never reintroduce B-W2.
        active_shared = [
            version
            for version in self.service.list_versions(protocol_id="ONCO-2026-III", tier="SITE_BLINDED")
            if version.scope == "SHARED" and version.status == "ACTIVE"
        ]
        self.assertTrue(active_shared)
        self.assertNotIn("B-W2", active_shared[0].source_batch_ids)
        self.assertIn("B-W1", active_shared[0].source_batch_ids)

        # Site GZ-03 had its only evidence withdrawn, so it loses its own active version entirely.
        active_gz = [
            version
            for version in self.service.list_versions(site_id="SITE-GZ-03")
            if version.status == "ACTIVE"
        ]
        self.assertEqual(active_gz, [])

    def test_withdrawing_unknown_or_already_withdrawn_batch_raises(self) -> None:
        with self.assertRaises(UnknownReviewBatchError):
            self.service.withdraw_review_batch("B-MISSING")
        self.service.apply_review_batch(_batch("B-DONE", "SITE-SH-02", _samples("D", 2, "CORRECT")))
        self.service.withdraw_review_batch("B-DONE")
        with self.assertRaises(BatchAlreadyWithdrawnError):
            self.service.withdraw_review_batch("B-DONE")

    def test_validation_rejects_empty_batch_and_duplicate_samples(self) -> None:
        with self.assertRaises(ValueError):
            _batch("B-EMPTY", "SITE-BJ-01", ())
        duplicate = _samples("DUP", 1, "CORRECT") + _samples("DUP", 1, "CORRECT")
        with self.assertRaises(ValueError):
            _batch("B-DUP", "SITE-BJ-01", duplicate)

    def test_site_with_insufficient_samples_rides_shared_calibration(self) -> None:
        self.service.apply_review_batch(_batch("B-SH5", "SITE-SH-02", _samples("SH5", 5, "CORRECT")))
        # BJ-01 has no local samples; it must borrow the shared version.
        context = self.service.build_calibration_context(
            protocol_id="ONCO-2026-III", site_id="SITE-BJ-01", user_id="crc_lin_01", query=QUERY
        )
        self.assertEqual(context.snapshot.selection_reason, "SHARED_VERSION_LOCAL_SAMPLES_INSUFFICIENT")
        self.assertTrue(context.applicability.shared_calibration_used)
        self.assertFalse(context.applicability.deferred)
        self.assertEqual(context.applicability.status, "SHARED_CALIBRATION_UPHELD")

    def test_shared_calibration_defers_frequently_misjudged_local_form(self) -> None:
        # SH-02 keeps the shared pool alive with clean samples.
        self.service.apply_review_batch(_batch("B-CLEAN", "SITE-SH-02", _samples("C", 4, "CORRECT")))
        # BJ-01 has only one local review on this form, and it was a misjudgment:
        # below the site-fit quorum, but enough to show the shared answer is suspect here.
        self.service.apply_review_batch(_batch("B-LOCAL-BAD", "SITE-BJ-01", _samples("LB", 1, "MISJUDGED")))
        context = self.service.build_calibration_context(
            protocol_id="ONCO-2026-III", site_id="SITE-BJ-01", user_id="crc_lin_01", query=QUERY
        )
        self.assertTrue(context.applicability.shared_calibration_used)
        self.assertTrue(context.applicability.deferred)
        self.assertEqual(context.applicability.site_form_samples, 1)
        self.assertEqual(context.applicability.site_form_misjudgments, 1)
        self.assertIn("MISJUDGMENT", context.applicability.reason_code)

    def test_local_form_above_misjudgment_rate_defers_even_with_some_clean_samples(self) -> None:
        self.service.apply_review_batch(_batch("B-CLEAN2", "SITE-SH-02", _samples("C2", 4, "CORRECT")))
        local = _samples("BAD", 2, "MISJUDGED") + _samples("OK", 1, "CORRECT")
        # Give BJ-01 two local samples so it cannot fit its own version (min_calibration_samples=2
        # would fit, so force the quorum higher for this test via a separate service below).
        self.service.policy = CalibrationPolicy(min_calibration_samples=4, min_form_review_samples=3)
        self.service.apply_review_batch(_batch("B-MIX", "SITE-BJ-01", local))
        context = self.service.build_calibration_context(
            protocol_id="ONCO-2026-III", site_id="SITE-BJ-01", user_id="crc_lin_01", query=QUERY
        )
        self.assertTrue(context.applicability.shared_calibration_used)
        self.assertTrue(context.applicability.deferred)
        self.assertEqual(context.applicability.status, "DEFERRED_LOCAL_FORM_FREQUENT_MISJUDGMENT")
        self.assertGreater(context.applicability.site_form_misjudgment_rate, 0.5)

    def test_own_site_calibration_does_not_borrow_shared(self) -> None:
        self.service.apply_review_batch(_batch("B-SHX", "SITE-SH-02", _samples("SHX", 4, "CORRECT")))
        # BJ-01 reaches the site quorum of 5, so it fits and uses its own version.
        self.service.apply_review_batch(_batch("B-BJX", "SITE-BJ-01", _samples("BJX", 5, "MISJUDGED")))
        context = self.service.build_calibration_context(
            protocol_id="ONCO-2026-III", site_id="SITE-BJ-01", user_id="crc_lin_01", query=QUERY
        )
        self.assertEqual(context.snapshot.selection_reason, "ACTIVE_SITE_VERSION")
        self.assertFalse(context.applicability.shared_calibration_used)
        self.assertFalse(context.applicability.deferred)
        self.assertEqual(context.applicability.status, "SITE_OR_BASELINE_CALIBRATION")

    def test_baseline_fallback_when_no_versions_exist(self) -> None:
        context = self.service.build_calibration_context(
            protocol_id="ONCO-2026-III", site_id="SITE-BJ-01", user_id="crc_lin_01", query=QUERY
        )
        self.assertEqual(context.snapshot.version_id, self.policy.baseline_calibration_version_id)
        self.assertEqual(context.snapshot.selection_reason, "BASELINE_FALLBACK")
        self.assertFalse(context.applicability.shared_calibration_used)
        self.assertFalse(context.applicability.deferred)


class TestBriefUsesBoundCalibration(unittest.TestCase):
    def setUp(self) -> None:
        self.builder = EvidenceBriefBuilderService(policy=CalibrationPolicy())

    def test_deferred_applicability_refuses_without_falling_back_to_shared_answer(self) -> None:
        from clinical_trial_rag.evidence_brief_builder import CalibrationApplicability, CalibrationSnapshot

        snapshot = CalibrationSnapshot(
            version_id="CALV-SHARED-ALL-X",
            temperature=2.0,
            policy_version="cal-2026.12-v1",
            min_calibrated_confidence=0.52,
            ood_energy_threshold=-0.35,
            ood_lexical_overlap_floor=0.08,
        )
        applicability = CalibrationApplicability(
            status="DEFERRED_LOCAL_FORM_FREQUENT_MISJUDGMENT",
            shared_calibration_used=True,
            deferred=True,
            reason_code="LOCAL_MISJUDGMENT_RATE_EXCEEDS_THRESHOLD",
            form_key="fk",
            form_normalized="fn",
            site_review_samples=2,
            global_review_samples=10,
            site_form_samples=2,
            site_form_misjudgments=2,
            global_form_samples=8,
            global_form_misjudgments=1,
            site_form_misjudgment_rate=1.0,
            global_form_misjudgment_rate=0.125,
            min_site_review_samples=5,
            min_form_review_samples=3,
            max_form_misjudgment_rate=0.5,
        )
        brief = self.builder.build_brief(
            session_id="S-DEF",
            turn_no=1,
            raw_query=QUERY,
            outcome=_make_outcome("ONCO-2026-III", "SITE-BJ-01"),
            expiry_report=_expiry("S-DEF"),
            calibration=snapshot,
            applicability=applicability,
        )
        self.assertTrue(brief.refused)
        self.assertEqual(brief.decision_code, "REFUSED_DEFERRED_LOCAL_CALIBRATION")
        self.assertEqual(brief.calibration_version_id, "CALV-SHARED-ALL-X")
        self.assertIn("判定=REFUSED", brief.decision_basis)
        self.assertIn("CALV-SHARED-ALL-X", brief.decision_basis)

    def test_revoked_calibration_snapshot_is_never_released(self) -> None:
        from clinical_trial_rag.evidence_brief_builder import CalibrationSnapshot

        snapshot = CalibrationSnapshot(
            version_id="CALV-REVOKED",
            temperature=1.65,
            policy_version="cal-2026.12-v1",
            min_calibrated_confidence=0.52,
            ood_energy_threshold=-0.35,
            ood_lexical_overlap_floor=0.08,
            revoked=True,
        )
        brief = self.builder.build_brief(
            session_id="S-REV",
            turn_no=1,
            raw_query=QUERY,
            outcome=_make_outcome("ONCO-2026-III", "SITE-BJ-01"),
            expiry_report=_expiry("S-REV"),
            calibration=snapshot,
        )
        self.assertTrue(brief.refused)
        self.assertEqual(brief.decision_code, "REFUSED_CALIBRATION_VERSION_REVOKED")
        self.assertEqual(brief.citations, ())

    def test_receipt_confidence_and_verdict_use_one_version(self) -> None:
        from clinical_trial_rag.evidence_brief_builder import CalibrationSnapshot

        snapshot = CalibrationSnapshot(
            version_id="CALV-TEMP-3",
            temperature=3.0,
            policy_version="cal-2026.12-v1",
            min_calibrated_confidence=0.52,
            ood_energy_threshold=-0.35,
            ood_lexical_overlap_floor=0.08,
        )
        brief = self.builder.build_brief(
            session_id="S-ONE",
            turn_no=1,
            raw_query=QUERY,
            outcome=_make_outcome("ONCO-2026-III", "SITE-BJ-01"),
            expiry_report=_expiry("S-ONE"),
            calibration=snapshot,
        )
        self.assertEqual(brief.temperature_used, 3.0)
        self.assertEqual(brief.calibration_used["temperature"], 3.0)
        raw_logit = math.log(brief.raw_confidence / (1.0 - brief.raw_confidence))
        self.assertAlmostEqual(
            brief.calibrated_confidence,
            calibrate_logit(raw_logit, brief.temperature_used),
            places=6,
        )


class TestPipelineReviewIntegration(unittest.TestCase):
    def setUp(self) -> None:
        from clinical_trial_rag.config import load_runtime_config
        from clinical_trial_rag.pipeline import ClinicalTrialRagPipeline

        self.tmpdir = tempfile.TemporaryDirectory()
        self.config = load_runtime_config(data_dir=Path(self.tmpdir.name) / "data", config_dir=Path("configs"))
        self.pipeline = ClinicalTrialRagPipeline(self.config)
        self.pipeline.load_sample_directory(Path("sample_data"))

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_each_ask_receipt_reports_verdict_and_calibration_basis(self) -> None:
        result = self.pipeline.ask_turn(
            session_id="SES-CAL",
            protocol_id="ONCO-2026-III",
            site_id="SITE-BJ-01",
            user_id="crc_lin_01",
            query=QUERY,
            asked_at="2026-11-16T09:00:00+08:00",
        )
        brief = result["brief"]
        self.assertEqual(brief["calibration_version_id"], "CAL-BASELINE-v1")
        self.assertIn("判定=ANSWERED", brief["decision_basis"])
        self.assertIn("校准版本=CAL-BASELINE-v1", brief["decision_basis"])
        receipt = self.pipeline.ledger.get_receipt(result["receipt_id"])
        self.assertIsNotNone(receipt)
        self.assertEqual(receipt.calibration_version_id, "CAL-BASELINE-v1")  # type: ignore[union-attr]
        self.assertTrue(receipt.decision_basis)  # type: ignore[union-attr]
        self.assertTrue(receipt.calibration_applicability_json)  # type: ignore[union-attr]

    def test_applied_review_updates_confidence_for_subsequent_receipts(self) -> None:
        apply_result = self.pipeline.apply_review_batch(
            _batch("B-PIPE", "SITE-BJ-01", _samples("P", 5, "CORRECT"))
        )
        self.assertTrue(apply_result["applied"])
        version_id = apply_result["site_version_id"]
        result = self.pipeline.ask_turn(
            session_id="SES-CAL2",
            protocol_id="ONCO-2026-III",
            site_id="SITE-BJ-01",
            user_id="crc_lin_01",
            query=QUERY,
            asked_at="2026-11-16T09:00:00+08:00",
        )
        self.assertEqual(result["brief"]["calibration_version_id"], version_id)
        self.assertIn(f"校准版本={version_id}", result["brief"]["decision_basis"])
        self.assertEqual(result["calibration_tier"], "SITE_BLINDED")

    def test_withdrawn_review_version_is_not_released_on_next_ask(self) -> None:
        apply_result = self.pipeline.apply_review_batch(
            _batch("B-REVOKE", "SITE-BJ-01", _samples("RV", 5, "CORRECT"))
        )
        version_id = apply_result["site_version_id"]
        result_before = self.pipeline.ask_turn(
            session_id="SES-BEFORE",
            protocol_id="ONCO-2026-III",
            site_id="SITE-BJ-01",
            user_id="crc_lin_01",
            query=QUERY,
            asked_at="2026-11-16T09:00:00+08:00",
        )
        self.assertEqual(result_before["brief"]["calibration_version_id"], version_id)

        withdrawal = self.pipeline.withdraw_review_batch("B-REVOKE", reason="复核结论撤回")
        self.assertIn(version_id, withdrawal["revoked_version_ids"])

        result_after = self.pipeline.ask_turn(
            session_id="SES-AFTER",
            protocol_id="ONCO-2026-III",
            site_id="SITE-BJ-01",
            user_id="crc_lin_01",
            query=QUERY,
            asked_at="2026-11-16T09:00:00+08:00",
        )
        self.assertNotEqual(result_after["brief"]["calibration_version_id"], version_id)
        self.assertNotEqual(result_after["brief"]["calibration_used"]["version_id"], version_id)
        revoked = self.pipeline.calibration_reviews.get_version(version_id)
        self.assertEqual(revoked.status, "REVOKED")  # type: ignore[union-attr]

    def test_deferred_form_is_refused_by_ask_but_other_forms_still_answer(self) -> None:
        # SH-02 keeps the shared pool healthy; BJ-01 has only 1 local misjudged sample on QUERY.
        self.pipeline.apply_review_batch(_batch("B-KEEP", "SITE-SH-02", _samples("K", 5, "CORRECT")))
        self.pipeline.apply_review_batch(_batch("B-BAD", "SITE-BJ-01", _samples("BAD", 1, "MISJUDGED")))

        deferred = self.pipeline.ask_turn(
            session_id="SES-DEFER",
            protocol_id="ONCO-2026-III",
            site_id="SITE-BJ-01",
            user_id="crc_lin_01",
            query=QUERY,
            asked_at="2026-11-16T09:00:00+08:00",
        )
        self.assertTrue(deferred["brief"]["refused"])
        self.assertEqual(deferred["brief"]["decision_code"], "REFUSED_DEFERRED_LOCAL_CALIBRATION")
        self.assertTrue(deferred["brief"]["calibration_applicability"]["deferred"])

        other = self.pipeline.ask_turn(
            session_id="SES-OTHER",
            protocol_id="ONCO-2026-III",
            site_id="SITE-BJ-01",
            user_id="crc_lin_01",
            query="年龄和 ECOG 体能评分入组要求是什么？",
            asked_at="2026-11-16T09:00:00+08:00",
        )
        self.assertFalse(other["brief"]["refused"])
        self.assertEqual(other["brief"]["decision_code"], "GROUNDED_BRIEF_READY")
        self.assertFalse(other["brief"]["calibration_applicability"]["deferred"])

    def test_concurrent_switch_and_ask_never_mixes_versions_within_a_receipt(self) -> None:
        stop = threading.Event()
        receipts: list[dict] = []
        lock = threading.Lock()

        def asker(idx: int) -> None:
            for turn in range(8):
                result = self.pipeline.ask_turn(
                    session_id=f"SES-T{idx}",
                    protocol_id="ONCO-2026-III",
                    site_id="SITE-SH-02",
                    user_id="crc_wang_03",
                    query=QUERY,
                    asked_at="2026-11-16T09:00:00+08:00",
                )
                with lock:
                    receipts.append(result)

        def switcher() -> None:
            batch_no = 0
            while not stop.is_set():
                batch_no += 1
                if batch_no > 6:
                    stop.set()
                    break
                samples = (
                    _samples(f"CNT{batch_no}", 3, "CORRECT")
                    if batch_no % 2 == 0
                    else _samples(f"CNT{batch_no}", 3, "MISJUDGED")
                )
                self.pipeline.apply_review_batch(_batch(f"B-CNT-{batch_no}", "SITE-SH-02", samples))
                try:
                    self.pipeline.withdraw_review_batch(f"B-CNT-{batch_no}", reason="并发撤回")
                except Exception:
                    pass

        threads = [threading.Thread(target=asker, args=(i,)) for i in range(4)]
        switcher_thread = threading.Thread(target=switcher)
        for thread in threads:
            thread.start()
        switcher_thread.start()
        for thread in threads:
            thread.join(timeout=20)
        switcher_thread.join(timeout=20)

        self.assertGreater(len(receipts), 0)
        for result in receipts:
            brief = result["brief"]
            version_id = brief["calibration_version_id"]
            used = brief["calibration_used"]
            self.assertEqual(used["version_id"], version_id)
            self.assertEqual(brief["temperature_used"], used["temperature"])
            self.assertIn(f"校准版本={version_id}", brief["decision_basis"])
            self.assertIn(f"温度={brief['temperature_used']:.4f}", brief["decision_basis"])
            receipt = self.pipeline.ledger.get_receipt(result["receipt_id"])
            self.assertEqual(receipt.calibration_version_id, version_id)  # type: ignore[union-attr]
            self.assertEqual(
                receipt, self.pipeline.ledger.get_receipt(result["receipt_id"])  # hash chain intact shape
            )

        self.assertTrue(self.pipeline.ledger.verify_ledger_integrity().intact)


if __name__ == "__main__":
    unittest.main()


class TestCalibrationCli(unittest.TestCase):
    def setUp(self) -> None:
        from clinical_trial_rag.config import load_runtime_config

        self.tmpdir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmpdir.name) / "data"
        self.config = load_runtime_config(data_dir=self.data_dir, config_dir=Path("configs"))

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def _run(self, argv: list[str]) -> dict:
        import io
        from contextlib import redirect_stdout

        from clinical_trial_rag.cli import main as cli_main

        buf = io.StringIO()
        with redirect_stdout(buf):
            exit_code = cli_main(["--data-dir", str(self.data_dir), "--config-dir", "configs", *argv])
        self.assertEqual(exit_code, 0)
        return json.loads(buf.getvalue())

    def test_cli_apply_review_is_idempotent_and_withdraw_revokes(self) -> None:
        batch_file = Path("sample_data") / "calibration_review_batch.json"
        first = self._run(["apply-review", "--batch-file", str(batch_file)])
        second = self._run(["apply-review", "--batch-file", str(batch_file)])
        self.assertTrue(first["result"]["applied"])
        self.assertTrue(second["result"]["replay"])
        self.assertEqual(second["result"]["reason_code"], "REPLAY_IDENTICAL_BATCH_NO_EFFECT")
        self.assertEqual(first["result"]["site_version_id"], second["result"]["site_version_id"])

        withdraw = self._run([
            "withdraw-review",
            "--batch-id",
            "B-SH02-20261120",
            "--reason",
            "复核结论撤回",
        ])
        self.assertIn(first["result"]["site_version_id"], withdraw["result"]["revoked_version_ids"])

        summary = self._run(["calibration-summary", "--protocol-id", "ONCO-2026-III"])
        revoked_ids = {
            version["version_id"]
            for version in summary["versions"]
            if version["status"] == "REVOKED"
        }
        self.assertIn(first["result"]["site_version_id"], revoked_ids)
