from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from clinical_trial_rag.protocol_amend_vault import (
    AmendmentValidationError,
    ProtocolAmendVaultService,
    normalize_to_utc,
    utc_bucket_key,
)


class TestProtocolAmendVault(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "vault.sqlite3"
        self.vault = ProtocolAmendVaultService(self.db_path)
        self.vault.ingest_amendment(
            protocol_id="ONCO-2026-III",
            amendment_id="AMD-2.0",
            ethics_approval_no="EC-2026-02",
            effective_at="2026-11-01T08:00:00+08:00",
            summary="v2 baseline",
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
        self.vault.ingest_amendment(
            protocol_id="ONCO-2026-III",
            amendment_id="AMD-3.0",
            ethics_approval_no="EC-2026-03",
            effective_at="2026-11-15T00:00:00Z",
            supersedes="AMD-2.0",
            summary="v3 amendment",
            clauses_payload=[
                {
                    "clause_id": "INC-02",
                    "section": "入选标准",
                    "blinded_tier": "SITE_BLINDED",
                    "site_scope": ["SITE-BJ-01"],
                    "title": "肾功能阈值（3.0）",
                    "text": "eGFR ≥50 mL/min。",
                }
            ],
        )

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_trap11_mixed_z_and_plus0800_collapse_to_same_utc_bucket(self) -> None:
        """TRAP-11: equivalent Z and +08:00 timestamps produce identical UTC iso, epoch, and bucket."""
        utc_a, epoch_a = normalize_to_utc("2026-11-15T00:15:00Z")
        utc_b, epoch_b = normalize_to_utc("2026-11-15T08:15:00+08:00")
        self.assertEqual(utc_a, utc_b)
        self.assertEqual(epoch_a, epoch_b)
        self.assertEqual(
            utc_bucket_key("2026-11-15T00:15:00Z", 60),
            utc_bucket_key("2026-11-15T08:15:00+08:00", 60),
        )

    def test_trap11_rejects_naive_timestamp_without_timezone(self) -> None:
        """TRAP-11: naive timestamps without offset must raise AmendmentValidationError."""
        with self.assertRaises(AmendmentValidationError):
            normalize_to_utc("2026-11-15T08:00:00")

    def test_trap11_group_mixed_timezone_amendments_into_same_bucket(self) -> None:
        """TRAP-11: two protocols/amendments written in Z and +08:00 land in the exact same UTC bucket."""
        self.vault.ingest_amendment(
            protocol_id="ONCO-2026-III",
            amendment_id="AMD-3.1",
            ethics_approval_no="EC-2026-03B",
            effective_at="2026-11-15T08:30:00+08:00",
            supersedes="AMD-3.0",
            summary="v3.1 same UTC hour as v3.0",
            clauses_payload=[
                {
                    "clause_id": "INC-02",
                    "section": "入选标准",
                    "blinded_tier": "SITE_BLINDED",
                    "title": "肾功能",
                    "text": "eGFR ≥50 mL/min 且允许复测。",
                }
            ],
        )
        buckets = self.vault.group_amendments_by_utc_bucket("ONCO-2026-III", bucket_minutes=60)
        bucket_map = {item.bucket_utc: item.amendment_ids for item in buckets}
        self.assertEqual(bucket_map["2026-11-15T00:00:00Z"], ("AMD-3.0", "AMD-3.1"))

    def test_trap42_effective_snapshot_strictly_blocks_future_amendment(self) -> None:
        """TRAP-42: adding a future amendment does not alter historical snapshots before its effective time."""
        before = self.vault.get_effective_snapshot("ONCO-2026-III", "2026-11-14T23:59:59Z")
        self.assertEqual(before.active_amendment.amendment_id, "AMD-2.0")
        self.vault.ingest_amendment(
            protocol_id="ONCO-2026-III",
            amendment_id="AMD-4.0-FUTURE",
            ethics_approval_no="EC-2026-04",
            effective_at="2026-12-20T08:00:00+08:00",
            supersedes="AMD-3.0",
            summary="future draft",
            clauses_payload=[
                {
                    "clause_id": "INC-99",
                    "section": "探索队列",
                    "blinded_tier": "PUBLIC_PROTOCOL",
                    "title": "未来队列",
                    "text": "ctDNA-MRD-2027 必检。",
                }
            ],
        )
        after = self.vault.get_effective_snapshot("ONCO-2026-III", "2026-11-14T23:59:59Z")
        self.assertEqual(before.revision_digest, after.revision_digest)
        self.assertEqual(after.active_amendment.amendment_id, "AMD-2.0")
        self.assertIn("AMD-4.0-FUTURE", after.excluded_future_amendment_ids)
        self.assertIn("AMD-3.0", after.excluded_future_amendment_ids)

    def test_snapshot_boundary_exact_effective_moment_switches_version(self) -> None:
        at_boundary = self.vault.get_effective_snapshot("ONCO-2026-III", "2026-11-15T08:00:00+08:00")
        self.assertIsNotNone(at_boundary.active_amendment)
        self.assertEqual(at_boundary.active_amendment.amendment_id, "AMD-3.0")
        self.assertEqual(at_boundary.superseded_amendment_ids, ("AMD-2.0",))

    def test_diff_amendments_detects_modified_clause(self) -> None:
        diff = self.vault.diff_amendments("ONCO-2026-III", "AMD-2.0", "AMD-3.0")
        self.assertEqual(diff.modified_clause_ids, ("INC-02",))
        self.assertEqual(diff.added_clause_ids, ())
        self.assertEqual(diff.removed_clause_ids, ())


if __name__ == "__main__":
    unittest.main()
