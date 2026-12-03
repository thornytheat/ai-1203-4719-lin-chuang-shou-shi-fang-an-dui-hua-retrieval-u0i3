from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from clinical_trial_rag.citation_expiry_check import CitationExpiryReport
from clinical_trial_rag.crc_query_ledger import CrcQueryLedgerService
from clinical_trial_rag.evidence_brief_builder import CitationItem, EvidenceBrief


def _sample_brief(session_id: str, turn_no: int, refused: bool = False) -> EvidenceBrief:
    citation = CitationItem(
        protocol_id="ONCO-2026-III",
        amendment_id="AMD-3.0",
        clause_id="INC-02",
        section="入选标准",
        blinded_tier="SITE_BLINDED",
        title="肾功能阈值",
        excerpt="eGFR ≥50 mL/min。",
        text_sha256="sha_v3",
        bm25_score=3.8,
    )
    return EvidenceBrief(
        session_id=session_id,
        turn_no=turn_no,
        protocol_id="ONCO-2026-III",
        site_id="SITE-BJ-01",
        user_id="crc_lin",
        as_of_utc="2026-11-16T01:30:00Z",
        active_amendment_id="AMD-3.0",
        revision_digest="rev_30",
        acl_digest="acl_01",
        refused=refused,
        decision_code="REFUSED_OOD_QUERY" if refused else "GROUNDED_BRIEF_READY",
        answer_summary="已拒识" if refused else "[INC-02@AMD-3.0] eGFR ≥50 mL/min。",
        raw_confidence=0.1 if refused else 0.92,
        calibrated_confidence=0.1 if refused else 0.78,
        temperature_used=1.65,
        ood_energy=1.0 if refused else -2.1,
        citations=() if refused else (citation,),
        cache_hit=False,
        cache_key=f"ck_{session_id}_{turn_no}",
    )


def _sample_expiry(session_id: str) -> CitationExpiryReport:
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


class TestCrcQueryLedger(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "ledger.sqlite3"
        self.ledger = CrcQueryLedgerService(self.db_path)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_append_and_fetch_receipt_preserves_version_bindings(self) -> None:
        record = self.ledger.append_receipt(
            brief=_sample_brief("SES-L1", 1),
            expiry_report=_sample_expiry("SES-L1"),
            raw_query="eGFR 下限是多少？",
            rewritten_query="eGFR 下限是多少？",
            config_hash="cfg_01",
            code_version="2026.12.01",
        )
        fetched = self.ledger.get_receipt(record.receipt_id)
        self.assertIsNotNone(fetched)
        self.assertEqual(fetched.active_amendment_id, "AMD-3.0")
        self.assertEqual(fetched.acl_digest, "acl_01")
        self.assertEqual(fetched.revision_digest, "rev_30")
        self.assertEqual(fetched.config_hash, "cfg_01")

    def test_hash_chain_links_consecutive_receipts_and_verifies_intact(self) -> None:
        r1 = self.ledger.append_receipt(
            brief=_sample_brief("SES-L2", 1),
            expiry_report=_sample_expiry("SES-L2"),
            raw_query="q1",
            rewritten_query="q1",
            config_hash="cfg_01",
            code_version="2026.12.01",
        )
        r2 = self.ledger.append_receipt(
            brief=_sample_brief("SES-L2", 2, refused=True),
            expiry_report=_sample_expiry("SES-L2"),
            raw_query="q2",
            rewritten_query="q2",
            config_hash="cfg_01",
            code_version="2026.12.01",
        )
        self.assertEqual(r2.prev_receipt_sha256, r1.receipt_sha256)
        integrity = self.ledger.verify_ledger_integrity()
        self.assertTrue(integrity.intact)
        self.assertEqual(integrity.total_records, 2)

    def test_tampered_sqlite_row_breaks_hash_chain_verification(self) -> None:
        r1 = self.ledger.append_receipt(
            brief=_sample_brief("SES-TAMPER", 1),
            expiry_report=_sample_expiry("SES-TAMPER"),
            raw_query="q1",
            rewritten_query="q1",
            config_hash="cfg_01",
            code_version="2026.12.01",
        )
        with closing(sqlite3.connect(str(self.db_path))) as conn:
            with conn:
                conn.execute(
                    "UPDATE crc_query_receipts SET acl_digest = 'forged_acl' WHERE receipt_id = ?",
                    (r1.receipt_id,),
                )
        integrity = self.ledger.verify_ledger_integrity()
        self.assertFalse(integrity.intact)
        self.assertIn(r1.receipt_id, integrity.broken_receipt_ids)

    def test_list_receipts_filters_by_session_and_refused_flag(self) -> None:
        self.ledger.append_receipt(
            brief=_sample_brief("SES-A", 1, refused=False),
            expiry_report=_sample_expiry("SES-A"),
            raw_query="ok",
            rewritten_query="ok",
            config_hash="cfg_01",
            code_version="2026.12.01",
        )
        self.ledger.append_receipt(
            brief=_sample_brief("SES-B", 1, refused=True),
            expiry_report=_sample_expiry("SES-B"),
            raw_query="ood",
            rewritten_query="ood",
            config_hash="cfg_01",
            code_version="2026.12.01",
        )
        only_a = self.ledger.list_receipts(session_id="SES-A")
        self.assertEqual(len(only_a), 1)
        refused_only = self.ledger.list_receipts(only_refused=True)
        self.assertEqual(len(refused_only), 1)
        self.assertEqual(refused_only[0].session_id, "SES-B")

    def test_atomic_json_export_writes_valid_snapshot_and_cleans_temp_files(self) -> None:
        self.ledger.append_receipt(
            brief=_sample_brief("SES-EXP", 1),
            expiry_report=_sample_expiry("SES-EXP"),
            raw_query="eGFR",
            rewritten_query="eGFR",
            config_hash="cfg_01",
            code_version="2026.12.01",
        )
        out_path = Path(self.tmpdir.name) / "exports" / "ledger_snapshot.json"
        summary = self.ledger.export_atomic_json(out_path)
        self.assertEqual(summary.exported_records, 1)
        self.assertTrue(out_path.is_file())
        loaded = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertTrue(loaded["integrity"]["intact"])
        self.assertEqual(loaded["record_count"], 1)
        leftovers = list(out_path.parent.glob(".ledger_tmp_*"))
        self.assertEqual(leftovers, [])

    def test_sqlite_wal_mode_enabled_on_database(self) -> None:
        with closing(sqlite3.connect(str(self.db_path))) as conn:
            mode = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        self.assertEqual(str(mode).lower(), "wal")


if __name__ == "__main__":
    unittest.main()
