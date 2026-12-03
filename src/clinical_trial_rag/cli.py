from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Sequence

from .config import load_runtime_config
from .pipeline import ClinicalTrialRagPipeline
from .server import create_server


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="clinical-trial-rag",
        description="Clinical trial blinded eligibility RAG and protocol amendment expiry CLI.",
    )
    parser.add_argument("--data-dir", default=os.environ.get("CTRAG_DATA_DIR", "./data"))
    parser.add_argument("--config-dir", default=os.environ.get("CTRAG_CONFIG_DIR", "./configs"))
    parser.add_argument("--code-version", default=os.environ.get("CTRAG_CODE_VERSION", "2026.12.01"))

    subparsers = parser.add_subparsers(dest="command", required=True)

    init_cmd = subparsers.add_parser("init-db", help="Initialize SQLite WAL database and load sample fixtures.")
    init_cmd.add_argument("--sample-dir", default="./sample_data")

    replay_cmd = subparsers.add_parser("replay-sample", help="Load normal sample bundle and replay CRC multi-turn sessions.")
    replay_cmd.add_argument("--sample-dir", default="./sample_data")
    replay_cmd.add_argument("--export-json", default="")

    dirty_cmd = subparsers.add_parser("audit-dirty", help="Run dirty-data audit cases (TRAP-21/26/42/43/44).")
    dirty_cmd.add_argument("--sample-dir", default="./sample_data")
    dirty_cmd.add_argument("--export-json", default="")

    ask_cmd = subparsers.add_parser("ask", help="Execute a single blinded eligibility query.")
    ask_cmd.add_argument("--session-id", required=True)
    ask_cmd.add_argument("--protocol-id", required=True)
    ask_cmd.add_argument("--site-id", required=True)
    ask_cmd.add_argument("--user-id", required=True)
    ask_cmd.add_argument("--asked-at", required=True)
    ask_cmd.add_argument("--query", required=True)

    export_cmd = subparsers.add_parser("export-ledger", help="Atomically export SQLite WAL query ledger to JSON.")
    export_cmd.add_argument("--output", required=True)

    serve_cmd = subparsers.add_parser("serve", help="Run pure-stdlib HTTP diagnostic and retrieval server.")
    serve_cmd.add_argument("--host", default=os.environ.get("CTRAG_HOST", "127.0.0.1"))
    serve_cmd.add_argument("--port", type=int, default=int(os.environ.get("CTRAG_PORT", "8000")))
    serve_cmd.add_argument("--sample-dir", default="./sample_data")
    serve_cmd.add_argument("--skip-seed", action="store_true")

    return parser


def _emit_json(payload: object) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    config = load_runtime_config(
        data_dir=args.data_dir,
        config_dir=args.config_dir,
        code_version=args.code_version,
    )
    pipeline = ClinicalTrialRagPipeline(config=config)

    if args.command == "init-db":
        stats = pipeline.load_sample_directory(args.sample_dir)
        _emit_json({"command": "init-db", "db_path": str(config.db_path), "stats": stats})
        return 0

    if args.command == "replay-sample":
        sample_dir = Path(args.sample_dir)
        load_stats = pipeline.load_sample_directory(sample_dir)
        turns = pipeline.replay_sample_sessions(sample_dir / "crc_multiturn_sessions.json")
        summary: dict[str, object] = {
            "command": "replay-sample",
            "load_stats": load_stats,
            "turn_count": len(turns),
            "turns": [
                {
                    "receipt_id": item["receipt_id"],
                    "session_id": item["brief"]["session_id"],
                    "turn_no": item["brief"]["turn_no"],
                    "active_amendment_id": item["brief"]["active_amendment_id"],
                    "decision_code": item["brief"]["decision_code"],
                    "refused": item["brief"]["refused"],
                    "calibrated_confidence": item["brief"]["calibrated_confidence"],
                    "expired_citations": item["expiry_report"]["expired_citations"],
                    "cited_clauses": [c["clause_id"] for c in item["brief"]["citations"]],
                }
                for item in turns
            ],
            "ledger_integrity": pipeline.ledger.verify_ledger_integrity().to_dict(),
        }
        if args.export_json:
            summary["export"] = pipeline.export_ledger(args.export_json).to_dict()
        _emit_json(summary)
        return 0

    if args.command == "audit-dirty":
        sample_dir = Path(args.sample_dir)
        pipeline.load_sample_directory(sample_dir)
        audit = pipeline.run_dirty_audit_suite(sample_dir / "dirty_audit_cases.json")
        output: dict[str, object] = {
            "command": "audit-dirty",
            "audit_results": audit,
            "ledger_integrity": pipeline.ledger.verify_ledger_integrity().to_dict(),
        }
        if args.export_json:
            output["export"] = pipeline.export_ledger(args.export_json).to_dict()
        _emit_json(output)
        return 0

    if args.command == "ask":
        result = pipeline.ask_turn(
            session_id=args.session_id,
            protocol_id=args.protocol_id,
            site_id=args.site_id,
            user_id=args.user_id,
            query=args.query,
            asked_at=args.asked_at,
        )
        _emit_json(result)
        return 0

    if args.command == "export-ledger":
        export_summary = pipeline.export_ledger(args.output)
        _emit_json(export_summary.to_dict())
        return 0

    if args.command == "serve":
        if not args.skip_seed and Path(args.sample_dir).is_dir():
            pipeline.load_sample_directory(args.sample_dir)
        httpd = create_server(args.host, args.port, pipeline)
        sys.stderr.write(f"clinical_trial_rag listening on http://{args.host}:{args.port}\n")
        try:
            httpd.serve_forever()
        finally:
            httpd.server_close()
        return 0

    parser.error(f"Unsupported command: {args.command}")
    return 2
