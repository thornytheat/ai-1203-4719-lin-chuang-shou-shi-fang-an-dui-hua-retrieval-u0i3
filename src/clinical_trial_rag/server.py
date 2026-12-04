from __future__ import annotations

import json
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from .blinded_role_guard import (
    BlindedTier,
    GrantUpdateRequest,
    GrantValidationError,
    StaleGrantVersionError,
)
from .calibration_reviews import (
    CalibrationReviewError,
    ReviewBatchConflictError,
    ReviewBatchInput,
    ReviewSampleInput,
    UnknownReviewBatchError,
)
from .pipeline import ClinicalTrialRagPipeline
from .protocol_amend_vault import AmendmentValidationError

ROUTE_CATALOG: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "summary": "Liveness, config hash, ACL & ledger integrity summary"},
    {"method": "GET", "path": "/routes", "summary": "List all registered HTTP routes"},
    {"method": "GET", "path": "/api/v1/grants", "summary": "List site blinded role grants"},
    {"method": "POST", "path": "/api/v1/grants/update", "summary": "Optimistic-lock grant update (TRAP-26)"},
    {"method": "GET", "path": "/api/v1/protocols", "summary": "Inspect protocol amendments and effective snapshot"},
    {"method": "POST", "path": "/api/v1/amendments", "summary": "Ingest ethics-approved protocol amendment"},
    {"method": "POST", "path": "/api/v1/ask", "summary": "Execute multi-turn blinded eligibility retrieval"},
    {"method": "GET", "path": "/api/v1/audit/integrity", "summary": "Bidirectional ACL & ledger chain integrity audit"},
    {"method": "GET", "path": "/api/v1/ledger", "summary": "List persisted CRC query receipts"},
    {"method": "GET", "path": "/api/v1/calibration/versions", "summary": "List review-driven calibration versions"},
    {"method": "POST", "path": "/api/v1/calibration/reviews", "summary": "Apply a review batch exactly once"},
    {"method": "POST", "path": "/api/v1/calibration/reviews/withdraw", "summary": "Withdraw a review batch and revoke its calibration versions"},
]


class ClinicalTrialRagHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], pipeline: ClinicalTrialRagPipeline) -> None:
        self.pipeline = pipeline
        super().__init__(server_address, ClinicalTrialRagRequestHandler)


class ClinicalTrialRagRequestHandler(BaseHTTPRequestHandler):
    server: ClinicalTrialRagHTTPServer

    def log_message(self, format: str, *args: object) -> None:
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length", "0").strip()
        try:
            content_length = int(raw_len)
        except ValueError as exc:
            raise ValueError("Invalid Content-Length header") from exc
        if content_length <= 0:
            return {}
        raw_bytes = self.rfile.read(content_length)
        parsed = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("Request body must be a JSON object")
        return parsed

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        query = parse_qs(parsed.query)
        pipeline = self.server.pipeline

        try:
            if path == "/healthz":
                self._send_json(HTTPStatus.OK, pipeline.health_summary())
                return
            if path == "/routes":
                self._send_json(HTTPStatus.OK, {"routes": ROUTE_CATALOG})
                return
            if path == "/api/v1/grants":
                protocol_id = query.get("protocol_id", [None])[0]
                site_id = query.get("site_id", [None])[0]
                grants = pipeline.role_guard.list_grants(protocol_id=protocol_id, site_id=site_id)
                self._send_json(
                    HTTPStatus.OK,
                    {"count": len(grants), "grants": [item.to_dict() for item in grants]},
                )
                return
            if path == "/api/v1/protocols":
                protocol_id = query.get("protocol_id", [""])[0]
                if not protocol_id:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "protocol_id query param is required"})
                    return
                as_of = query.get("as_of", [None])[0]
                amendments = pipeline.amend_vault.list_amendments(protocol_id)
                payload: dict[str, Any] = {
                    "protocol_id": protocol_id,
                    "amendments": [item.to_dict() for item in amendments],
                }
                if as_of:
                    snapshot = pipeline.amend_vault.get_effective_snapshot(protocol_id, as_of)
                    payload["effective_snapshot"] = snapshot.to_dict()
                self._send_json(HTTPStatus.OK, payload)
                return
            if path == "/api/v1/audit/integrity":
                acl_report = pipeline.role_guard.audit_bidirectional_references()
                ledger_report = pipeline.ledger.verify_ledger_integrity()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "acl_referential_integrity": acl_report.to_dict(),
                        "ledger_integrity": ledger_report.to_dict(),
                    },
                )
                return
            if path == "/api/v1/calibration/versions":
                payload = pipeline.calibration_summary(
                    protocol_id=query.get("protocol_id", [None])[0],
                    site_id=query.get("site_id", [None])[0],
                )
                self._send_json(HTTPStatus.OK, payload)
                return
            if path == "/api/v1/ledger":
                session_id = query.get("session_id", [None])[0]
                protocol_id = query.get("protocol_id", [None])[0]
                only_refused = query.get("only_refused", ["false"])[0].lower() in {"1", "true", "yes"}
                receipts = pipeline.ledger.list_receipts(
                    session_id=session_id,
                    protocol_id=protocol_id,
                    only_refused=only_refused,
                )
                self._send_json(
                    HTTPStatus.OK,
                    {"count": len(receipts), "receipts": [item.to_dict() for item in receipts]},
                )
                return
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {path}"})
        except (ValueError, AmendmentValidationError, GrantValidationError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"
        pipeline = self.server.pipeline

        try:
            body = self._read_json_body()
            if path == "/api/v1/ask":
                required_fields = ("session_id", "protocol_id", "site_id", "user_id", "query", "asked_at")
                missing = [field for field in required_fields if not str(body.get(field, "")).strip()]
                if missing:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": f"Missing required fields: {', '.join(missing)}"},
                    )
                    return
                result = pipeline.ask_turn(
                    session_id=str(body["session_id"]),
                    protocol_id=str(body["protocol_id"]),
                    site_id=str(body["site_id"]),
                    user_id=str(body["user_id"]),
                    query=str(body["query"]),
                    asked_at=str(body["asked_at"]),
                )
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/v1/grants/update":
                raw_tiers = body.get("allowed_tiers")
                parsed_tiers = (
                    tuple(BlindedTier.parse(str(item)) for item in raw_tiers)
                    if isinstance(raw_tiers, list)
                    else None
                )
                request = GrantUpdateRequest(
                    grant_id=str(body.get("grant_id", "")),
                    expected_version=int(body.get("expected_version", 0)),
                    allowed_tiers=parsed_tiers,
                    status=str(body["status"]) if "status" in body and body["status"] is not None else None,
                    role_name=str(body["role_name"]) if "role_name" in body and body["role_name"] is not None else None,
                    updated_at=str(body.get("updated_at", "")),
                )
                updated = pipeline.role_guard.update_grant_optimistic(request)
                self._send_json(HTTPStatus.OK, {"grant": updated.to_dict()})
                return

            if path == "/api/v1/calibration/reviews":
                samples_payload = body.get("samples")
                if not isinstance(samples_payload, list) or not samples_payload:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "samples must be a non-empty array"})
                    return
                samples = tuple(
                    ReviewSampleInput(
                        sample_id=str(item.get("sample_id", "")),
                        query=str(item.get("query", "")),
                        raw_logit=float(item.get("raw_logit", 0.0)),
                        system_decision=str(item.get("system_decision", "")),
                        verdict=str(item.get("verdict", "")),
                        receipt_id=str(item.get("receipt_id", "")),
                        form_key=str(item.get("form_key", "")),
                        form_normalized=str(item.get("form_normalized", "")),
                        reviewer_note=str(item.get("reviewer_note", "")),
                    )
                    for item in samples_payload
                    if isinstance(item, dict)
                )
                batch = ReviewBatchInput(
                    batch_id=str(body.get("batch_id", "")),
                    site_id=str(body.get("site_id", "")),
                    protocol_id=str(body.get("protocol_id", "")),
                    tier=str(body.get("tier", "")),
                    reviewer=str(body.get("reviewer", "")),
                    reviewed_at=str(body.get("reviewed_at", "")),
                    samples=samples,
                )
                result = pipeline.apply_review_batch(batch)
                status = HTTPStatus.CONFLICT if result.get("replay") is False and result.get("applied") is False else HTTPStatus.OK
                self._send_json(status, result)
                return

            if path == "/api/v1/calibration/reviews/withdraw":
                batch_id = str(body.get("batch_id", "")).strip()
                if not batch_id:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "batch_id is required"})
                    return
                reason = str(body.get("reason", ""))
                result = pipeline.withdraw_review_batch(batch_id, reason=reason)
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/v1/amendments":
                amendment = pipeline.amend_vault.ingest_amendment(
                    protocol_id=str(body.get("protocol_id", "")),
                    amendment_id=str(body.get("amendment_id", "")),
                    ethics_approval_no=str(body.get("ethics_approval_no", "")),
                    effective_at=str(body.get("effective_at", "")),
                    summary=str(body.get("summary", "")),
                    clauses_payload=body.get("clauses", []),
                    supersedes=body.get("supersedes"),
                )
                self._send_json(HTTPStatus.CREATED, {"amendment": amendment.to_dict()})
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Unknown route: {path}"})
        except StaleGrantVersionError as exc:
            self._send_json(
                HTTPStatus.CONFLICT,
                {
                    "error": str(exc),
                    "error_code": "STALE_GRANT_VERSION",
                    "grant_id": exc.grant_id,
                    "expected_version": exc.expected_version,
                    "actual_version": exc.actual_version,
                },
            )
        except ReviewBatchConflictError as exc:
            self._send_json(
                HTTPStatus.CONFLICT,
                {
                    "error": str(exc),
                    "error_code": "REVIEW_BATCH_CONFLICT",
                    "batch_id": exc.batch_id,
                    "existing_fingerprint": exc.existing_fingerprint,
                    "incoming_fingerprint": exc.incoming_fingerprint,
                },
            )
        except UnknownReviewBatchError as exc:
            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"error": str(exc), "error_code": "UNKNOWN_REVIEW_BATCH", "batch_id": exc.batch_id},
            )
        except (ValueError, json.JSONDecodeError, AmendmentValidationError, GrantValidationError, CalibrationReviewError) as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})


def create_server(host: str, port: int, pipeline: ClinicalTrialRagPipeline) -> ClinicalTrialRagHTTPServer:
    return ClinicalTrialRagHTTPServer((host, port), pipeline)
