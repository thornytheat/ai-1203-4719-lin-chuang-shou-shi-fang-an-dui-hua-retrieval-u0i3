from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from clinical_trial_rag.blinded_role_guard import (
    BlindedRoleGuardService,
    BlindedTier,
    GrantUpdateRequest,
    GrantValidationError,
    ProtocolSiteRegistry,
    RoleGrant,
    StaleGrantVersionError,
)


class TestBlindedRoleGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "guard.sqlite3"
        self.service = BlindedRoleGuardService(self.db_path)
        self.service.register_protocol(
            ProtocolSiteRegistry(
                protocol_id="ONCO-2026-III",
                study_title="NSCLC Phase III",
                sponsor_code="SP-01",
                authorized_sites=("SITE-BJ-01", "SITE-SH-02"),
            )
        )
        self.service.upsert_grant(
            RoleGrant(
                grant_id="GR-BJ-CRC",
                site_id="SITE-BJ-01",
                protocol_id="ONCO-2026-III",
                user_id="crc_lin",
                role_name="BLINDED_CRC",
                allowed_tiers=(BlindedTier.PUBLIC_PROTOCOL, BlindedTier.SITE_BLINDED),
                status="ACTIVE",
                version=1,
            )
        )
        self.service.upsert_grant(
            RoleGrant(
                grant_id="GR-SH-CRC",
                site_id="SITE-SH-02",
                protocol_id="ONCO-2026-III",
                user_id="crc_wang",
                role_name="BLINDED_CRC",
                allowed_tiers=(BlindedTier.PUBLIC_PROTOCOL,),
                status="ACTIVE",
                version=1,
            )
        )

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_trap21_bidirectional_reference_consistent_baseline(self) -> None:
        """TRAP-21 baseline: matched protocol sites and active site grants pass integrity check."""
        report = self.service.audit_bidirectional_references()
        self.assertTrue(report.consistent)
        self.assertEqual(len(report.protocol_missing_site_grants), 0)
        self.assertEqual(len(report.orphan_grants_without_protocol_site), 0)

    def test_trap21_bidirectional_reference_detects_both_half_edges(self) -> None:
        """TRAP-21: detect both protocol-without-grant and orphan-grant-without-protocol."""
        self.service.add_protocol_site_link("ONCO-2026-III", "SITE-GZ-99")
        self.service.upsert_grant(
            RoleGrant(
                grant_id="GR-ORPHAN-88",
                site_id="SITE-UNLISTED-88",
                protocol_id="ONCO-2026-III",
                user_id="crc_ghost",
                role_name="BLINDED_CRC",
                allowed_tiers=(BlindedTier.PUBLIC_PROTOCOL,),
                status="ACTIVE",
                version=1,
            )
        )
        report = self.service.audit_bidirectional_references()
        self.assertFalse(report.consistent)
        missing_sites = {item["site_id"] for item in report.protocol_missing_site_grants}
        orphan_sites = {item["site_id"] for item in report.orphan_grants_without_protocol_site}
        self.assertIn("SITE-GZ-99", missing_sites)
        self.assertIn("SITE-UNLISTED-88", orphan_sites)

    def test_trap26_optimistic_lock_rejects_stale_version_overwrite(self) -> None:
        """TRAP-26: stale expected_version update is rejected instead of overwriting v2."""
        updated = self.service.update_grant_optimistic(
            GrantUpdateRequest(
                grant_id="GR-BJ-CRC",
                expected_version=1,
                allowed_tiers=(BlindedTier.PUBLIC_PROTOCOL,),
            )
        )
        self.assertEqual(updated.version, 2)
        with self.assertRaises(StaleGrantVersionError) as ctx:
            self.service.update_grant_optimistic(
                GrantUpdateRequest(
                    grant_id="GR-BJ-CRC",
                    expected_version=1,
                    status="REVOKED",
                )
            )
        self.assertEqual(ctx.exception.expected_version, 1)
        self.assertEqual(ctx.exception.actual_version, 2)
        current = self.service.get_grant("GR-BJ-CRC")
        self.assertIsNotNone(current)
        self.assertEqual(current.status, "ACTIVE")
        self.assertEqual(current.version, 2)

    def test_blinded_tier_and_site_scope_isolation(self) -> None:
        allow_site = self.service.evaluate_clause_access(
            protocol_id="ONCO-2026-III",
            site_id="SITE-BJ-01",
            user_id="crc_lin",
            required_tier=BlindedTier.SITE_BLINDED,
            clause_site_scope=("SITE-BJ-01",),
        )
        self.assertTrue(allow_site.allowed)
        deny_pharmacy = self.service.evaluate_clause_access(
            protocol_id="ONCO-2026-III",
            site_id="SITE-BJ-01",
            user_id="crc_lin",
            required_tier=BlindedTier.UNBLINDED_PHARMACY,
            clause_site_scope=("SITE-BJ-01",),
        )
        self.assertFalse(deny_pharmacy.allowed)
        self.assertEqual(deny_pharmacy.reason_code, "BLINDED_TIER_DENIED")
        deny_scope = self.service.evaluate_clause_access(
            protocol_id="ONCO-2026-III",
            site_id="SITE-BJ-01",
            user_id="crc_lin",
            required_tier=BlindedTier.SITE_BLINDED,
            clause_site_scope=("SITE-SH-02",),
        )
        self.assertFalse(deny_scope.allowed)
        self.assertEqual(deny_scope.reason_code, "CLAUSE_OUTSIDE_SITE_SCOPE")

    def test_revoke_grant_changes_acl_digest_and_blocks_access(self) -> None:
        digest_before = self.service.compute_acl_digest("ONCO-2026-III", "SITE-BJ-01", "crc_lin")
        revoked = self.service.revoke_grant("GR-BJ-CRC", expected_version=1)
        self.assertEqual(revoked.status, "REVOKED")
        self.assertEqual(revoked.version, 2)
        digest_after = self.service.compute_acl_digest("ONCO-2026-III", "SITE-BJ-01", "crc_lin")
        self.assertNotEqual(digest_before, digest_after)
        decision = self.service.evaluate_clause_access(
            protocol_id="ONCO-2026-III",
            site_id="SITE-BJ-01",
            user_id="crc_lin",
            required_tier=BlindedTier.PUBLIC_PROTOCOL,
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.reason_code, "GRANT_REVOKED")

    def test_invalid_tier_and_unknown_grant_validation(self) -> None:
        with self.assertRaises(GrantValidationError):
            BlindedTier.parse("OPEN_LABEL_FAKE")
        with self.assertRaises(GrantValidationError):
            self.service.update_grant_optimistic(
                GrantUpdateRequest(grant_id="GR-NOT-FOUND", expected_version=1, status="REVOKED")
            )


if __name__ == "__main__":
    unittest.main()
