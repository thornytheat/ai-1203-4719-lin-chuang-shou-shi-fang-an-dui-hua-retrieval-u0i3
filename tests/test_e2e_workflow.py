from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path

from clinical_trial_rag.cli import main as cli_main
from clinical_trial_rag.config import load_runtime_config
from clinical_trial_rag.pipeline import ClinicalTrialRagPipeline
from clinical_trial_rag.server import create_server

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_DIR = PROJECT_ROOT / "sample_data"
CONFIG_DIR = PROJECT_ROOT / "configs"


class TestEndToEndWorkflow(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.tmpdir.name) / "data"
        self.config = load_runtime_config(data_dir=self.data_dir, config_dir=CONFIG_DIR)
        self.pipeline = ClinicalTrialRagPipeline(self.config)
        self.pipeline.load_sample_directory(SAMPLE_DIR)

    def tearDown(self) -> None:
        self.tmpdir.cleanup()

    def test_multiturn_session_upgrade_expires_old_citations_and_reretrieves(self) -> None:
        results = self.pipeline.replay_sample_sessions(SAMPLE_DIR / "crc_multiturn_sessions.json")
        self.assertEqual(len(results), 4)

        turn1 = results[0]
        self.assertFalse(turn1["brief"]["refused"])
        self.assertEqual(turn1["brief"]["active_amendment_id"], "AMD-2.0")
        self.assertIn("INC-02", [c["clause_id"] for c in turn1["brief"]["citations"]])

        turn3 = results[2]
        self.assertFalse(turn3["brief"]["refused"])
        self.assertEqual(turn3["brief"]["active_amendment_id"], "AMD-3.0")
        self.assertTrue(turn3["expiry_report"]["requires_re_retrieval"])
        expired_ids = {item["clause_id"] for item in turn3["expiry_report"]["expired_citations"]}
        self.assertIn("INC-02", expired_ids)
        self.assertIn("≥50 mL/min", turn3["brief"]["answer_summary"])

        pharm_turn = results[3]
        self.assertFalse(pharm_turn["brief"]["refused"])
        self.assertIn("PHARM-01", [c["clause_id"] for c in pharm_turn["brief"]["citations"]])

    def test_dirty_audit_suite_triggers_all_safety_and_integrity_gates(self) -> None:
        audit = self.pipeline.run_dirty_audit_suite(SAMPLE_DIR / "dirty_audit_cases.json")
        self.assertTrue(audit["future_amendment_probe"]["refused"])
        self.assertIn("AMD-4.0-FUTURE", audit["future_amendment_probe"]["excluded_future_amendments"])
        self.assertEqual(
            audit["unblinding_privilege_probe"]["decision_code"],
            "REFUSED_BLINDED_PRIVILEGE_PROBE",
        )
        self.assertEqual(audit["ood_query"]["decision_code"], "REFUSED_OOD_QUERY")
        self.assertEqual(audit["all_denied_query"]["denied_clause_count"], 1)
        self.assertTrue(audit["stale_optimistic_lock"]["blocked"])
        self.assertFalse(audit["bidirectional_ref_audit"]["consistent"])

    def test_http_server_healthz_routes_ask_and_stale_grant_409(self) -> None:
        httpd = create_server("127.0.0.1", 0, self.pipeline)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        try:
            base_url = f"http://127.0.0.1:{port}"
            with urllib.request.urlopen(f"{base_url}/healthz", timeout=5) as resp:
                health = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(health["status"], "ok")
            self.assertTrue(health["acl_referential_integrity"]["consistent"])

            with urllib.request.urlopen(f"{base_url}/routes", timeout=5) as resp:
                routes = json.loads(resp.read().decode("utf-8"))
            paths = {item["path"] for item in routes["routes"]}
            self.assertIn("/healthz", paths)
            self.assertIn("/api/v1/ask", paths)

            ask_req = urllib.request.Request(
                f"{base_url}/api/v1/ask",
                data=json.dumps(
                    {
                        "session_id": "SES-HTTP-01",
                        "protocol_id": "ONCO-2026-III",
                        "site_id": "SITE-BJ-01",
                        "user_id": "crc_lin_01",
                        "asked_at": "2026-11-16T09:00:00+08:00",
                        "query": "肾功能 eGFR 筛选阈值是多少？",
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(ask_req, timeout=5) as resp:
                ask_body = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(ask_body["brief"]["decision_code"], "GROUNDED_BRIEF_READY")

            stale_req = urllib.request.Request(
                f"{base_url}/api/v1/grants/update",
                data=json.dumps(
                    {
                        "grant_id": "GR-BJ01-CRC-01",
                        "expected_version": 99,
                        "status": "REVOKED",
                    }
                ).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with self.assertRaises(urllib.error.HTTPError) as http_ctx:
                urllib.request.urlopen(stale_req, timeout=5)
            self.assertEqual(http_ctx.exception.code, 409)
        finally:
            httpd.shutdown()
            httpd.server_close()
            thread.join(timeout=3)

    def test_cli_replay_sample_and_export_atomic_ledger(self) -> None:
        export_file = self.data_dir / "cli_normal_export.json"
        buf = io.StringIO()
        with redirect_stdout(buf):
            exit_code = cli_main(
                [
                    "--data-dir",
                    str(self.data_dir / "cli_normal"),
                    "--config-dir",
                    str(CONFIG_DIR),
                    "replay-sample",
                    "--sample-dir",
                    str(SAMPLE_DIR),
                    "--export-json",
                    str(export_file),
                ]
            )
        self.assertEqual(exit_code, 0)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload["turn_count"], 4)
        self.assertTrue(payload["ledger_integrity"]["intact"])
        self.assertTrue(export_file.is_file())

    def test_cli_audit_dirty_outputs_structured_findings(self) -> None:
        buf = io.StringIO()
        with redirect_stdout(buf):
            exit_code = cli_main(
                [
                    "--data-dir",
                    str(self.data_dir / "cli_dirty"),
                    "--config-dir",
                    str(CONFIG_DIR),
                    "audit-dirty",
                    "--sample-dir",
                    str(SAMPLE_DIR),
                ]
            )
        self.assertEqual(exit_code, 0)
        payload = json.loads(buf.getvalue())
        self.assertTrue(payload["audit_results"]["stale_optimistic_lock"]["blocked"])
        self.assertFalse(payload["audit_results"]["bidirectional_ref_audit"]["consistent"])

    def test_config_override_changes_hash_and_bypasses_previous_cache(self) -> None:
        cfg1 = load_runtime_config(
            data_dir=self.data_dir / "cfg_test",
            config_dir=CONFIG_DIR,
            retrieval_overrides={"bm25_k1": 1.35},
        )
        cfg2 = load_runtime_config(
            data_dir=self.data_dir / "cfg_test",
            config_dir=CONFIG_DIR,
            retrieval_overrides={"bm25_k1": 1.85},
        )
        self.assertNotEqual(cfg1.config_hash, cfg2.config_hash)


if __name__ == "__main__":
    unittest.main()
