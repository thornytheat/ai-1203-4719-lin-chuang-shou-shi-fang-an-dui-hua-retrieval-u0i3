from __future__ import annotations

import hashlib
import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Iterator, Sequence

from .contracts import (
    AccessDecision,
    BlindedTier,
    GrantUpdateRequest,
    GrantValidationError,
    ProtocolSiteRegistry,
    ReferentialIntegrityReport,
    RoleGrant,
    StaleGrantVersionError,
)


class BlindedRoleGuardService:
    """SQLite WAL store for blinded site roles, bidirectional refs, and optimistic locks."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._initialize_schema()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            with conn:
                yield conn
        finally:
            conn.close()

    def _initialize_schema(self) -> None:
        with self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS protocol_registry (
                    protocol_id TEXT PRIMARY KEY,
                    study_title TEXT NOT NULL,
                    sponsor_code TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS protocol_site_links (
                    protocol_id TEXT NOT NULL,
                    site_id TEXT NOT NULL,
                    PRIMARY KEY (protocol_id, site_id)
                );

                CREATE TABLE IF NOT EXISTS site_role_grants (
                    grant_id TEXT PRIMARY KEY,
                    site_id TEXT NOT NULL,
                    protocol_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    role_name TEXT NOT NULL,
                    allowed_tiers_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_grants_lookup
                ON site_role_grants (protocol_id, site_id, user_id, status);

                CREATE TABLE IF NOT EXISTS acl_audit_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    grant_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    old_version INTEGER NOT NULL,
                    new_version INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    detail_json TEXT NOT NULL
                );
                """
            )

    @staticmethod
    def _utc_now_iso() -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def register_protocol(self, registry: ProtocolSiteRegistry) -> None:
        timestamp = self._utc_now_iso()
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO protocol_registry (protocol_id, study_title, sponsor_code, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(protocol_id) DO UPDATE SET
                    study_title = excluded.study_title,
                    sponsor_code = excluded.sponsor_code,
                    updated_at = excluded.updated_at
                """,
                (registry.protocol_id, registry.study_title, registry.sponsor_code, timestamp),
            )
            conn.execute("DELETE FROM protocol_site_links WHERE protocol_id = ?", (registry.protocol_id,))
            conn.executemany(
                "INSERT INTO protocol_site_links (protocol_id, site_id) VALUES (?, ?)",
                [(registry.protocol_id, site_id) for site_id in registry.authorized_sites],
            )

    def add_protocol_site_link(self, protocol_id: str, site_id: str) -> None:
        if not protocol_id.strip() or not site_id.strip():
            raise GrantValidationError("protocol_id and site_id must be non-empty")
        with self._connect() as conn:
            row = conn.execute(
                "SELECT protocol_id FROM protocol_registry WHERE protocol_id = ?",
                (protocol_id,),
            ).fetchone()
            if row is None:
                raise GrantValidationError(f"Unknown protocol_id '{protocol_id}'")
            conn.execute(
                "INSERT OR IGNORE INTO protocol_site_links (protocol_id, site_id) VALUES (?, ?)",
                (protocol_id.strip(), site_id.strip()),
            )

    def upsert_grant(self, grant: RoleGrant, allow_overwrite: bool = False) -> RoleGrant:
        timestamp = grant.updated_at or self._utc_now_iso()
        tiers_json = json.dumps([tier.value for tier in grant.allowed_tiers], ensure_ascii=False)
        with self._connect() as conn:
            existing = conn.execute(
                "SELECT version FROM site_role_grants WHERE grant_id = ?",
                (grant.grant_id,),
            ).fetchone()
            if existing is not None and not allow_overwrite:
                raise StaleGrantVersionError(
                    grant_id=grant.grant_id,
                    expected_version=grant.version,
                    actual_version=int(existing["version"]),
                )
            conn.execute(
                """
                INSERT INTO site_role_grants (
                    grant_id, site_id, protocol_id, user_id, role_name,
                    allowed_tiers_json, status, version, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(grant_id) DO UPDATE SET
                    site_id = excluded.site_id,
                    protocol_id = excluded.protocol_id,
                    user_id = excluded.user_id,
                    role_name = excluded.role_name,
                    allowed_tiers_json = excluded.allowed_tiers_json,
                    status = excluded.status,
                    version = excluded.version,
                    updated_at = excluded.updated_at
                """,
                (
                    grant.grant_id,
                    grant.site_id,
                    grant.protocol_id,
                    grant.user_id,
                    grant.role_name,
                    tiers_json,
                    grant.status,
                    grant.version,
                    timestamp,
                ),
            )
            conn.execute(
                """
                INSERT INTO acl_audit_events (grant_id, action, old_version, new_version, created_at, detail_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    grant.grant_id,
                    "UPSERT_GRANT",
                    int(existing["version"]) if existing is not None else 0,
                    grant.version,
                    timestamp,
                    json.dumps({"status": grant.status, "tiers": [t.value for t in grant.allowed_tiers]}),
                ),
            )
        return self.get_grant(grant.grant_id)  # type: ignore[return-value]

    def update_grant_optimistic(self, request: GrantUpdateRequest) -> RoleGrant:
        """TRAP-26 optimistic locking: reject stale expected_version instead of overwriting."""
        timestamp = request.updated_at or self._utc_now_iso()
        with self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute(
                "SELECT * FROM site_role_grants WHERE grant_id = ?",
                (request.grant_id,),
            ).fetchone()
            if row is None:
                raise GrantValidationError(f"Grant '{request.grant_id}' does not exist")
            current_version = int(row["version"])
            if current_version != request.expected_version:
                raise StaleGrantVersionError(
                    grant_id=request.grant_id,
                    expected_version=request.expected_version,
                    actual_version=current_version,
                )
            new_tiers = (
                [tier.value for tier in sorted(set(request.allowed_tiers), key=lambda item: item.value)]
                if request.allowed_tiers is not None
                else json.loads(row["allowed_tiers_json"])
            )
            new_status = request.status.strip().upper() if request.status is not None else str(row["status"])
            new_role = request.role_name.strip() if request.role_name is not None else str(row["role_name"])
            next_version = current_version + 1
            cursor = conn.execute(
                """
                UPDATE site_role_grants
                SET role_name = ?, allowed_tiers_json = ?, status = ?, version = ?, updated_at = ?
                WHERE grant_id = ? AND version = ?
                """,
                (
                    new_role,
                    json.dumps(new_tiers, ensure_ascii=False),
                    new_status,
                    next_version,
                    timestamp,
                    request.grant_id,
                    request.expected_version,
                ),
            )
            if cursor.rowcount != 1:
                raise StaleGrantVersionError(
                    grant_id=request.grant_id,
                    expected_version=request.expected_version,
                    actual_version=current_version,
                )
            conn.execute(
                """
                INSERT INTO acl_audit_events (grant_id, action, old_version, new_version, created_at, detail_json)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    request.grant_id,
                    "OPTIMISTIC_UPDATE",
                    current_version,
                    next_version,
                    timestamp,
                    json.dumps({"status": new_status, "tiers": new_tiers, "role_name": new_role}),
                ),
            )
        updated = self.get_grant(request.grant_id)
        if updated is None:
            raise GrantValidationError(f"Grant '{request.grant_id}' missing after update")
        return updated

    def revoke_grant(self, grant_id: str, expected_version: int, updated_at: str = "") -> RoleGrant:
        return self.update_grant_optimistic(
            GrantUpdateRequest(
                grant_id=grant_id,
                expected_version=expected_version,
                status="REVOKED",
                updated_at=updated_at,
            )
        )

    def _row_to_grant(self, row: sqlite3.Row) -> RoleGrant:
        raw_tiers = json.loads(row["allowed_tiers_json"])
        return RoleGrant(
            grant_id=str(row["grant_id"]),
            site_id=str(row["site_id"]),
            protocol_id=str(row["protocol_id"]),
            user_id=str(row["user_id"]),
            role_name=str(row["role_name"]),
            allowed_tiers=tuple(BlindedTier.parse(item) for item in raw_tiers),
            status=str(row["status"]),
            version=int(row["version"]),
            updated_at=str(row["updated_at"]),
        )

    def get_grant(self, grant_id: str) -> RoleGrant | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM site_role_grants WHERE grant_id = ?",
                (grant_id,),
            ).fetchone()
        return self._row_to_grant(row) if row is not None else None

    def list_grants(self, protocol_id: str | None = None, site_id: str | None = None) -> list[RoleGrant]:
        clauses: list[str] = []
        params: list[str] = []
        if protocol_id:
            clauses.append("protocol_id = ?")
            params.append(protocol_id)
        if site_id:
            clauses.append("site_id = ?")
            params.append(site_id)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM site_role_grants {where_sql} ORDER BY protocol_id, site_id, grant_id",
                params,
            ).fetchall()
        return [self._row_to_grant(row) for row in rows]

    def list_protocol_sites(self, protocol_id: str) -> tuple[str, ...]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT site_id FROM protocol_site_links WHERE protocol_id = ? ORDER BY site_id",
                (protocol_id,),
            ).fetchall()
        return tuple(str(row["site_id"]) for row in rows)

    def resolve_user_grant(self, protocol_id: str, site_id: str, user_id: str) -> RoleGrant | None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM site_role_grants
                WHERE protocol_id = ? AND site_id = ? AND user_id = ?
                ORDER BY CASE WHEN status = 'ACTIVE' THEN 0 ELSE 1 END, version DESC
                LIMIT 1
                """,
                (protocol_id, site_id, user_id),
            ).fetchone()
        return self._row_to_grant(row) if row is not None else None

    def resolve_calibration_tier(self, protocol_id: str, site_id: str, user_id: str) -> str:
        """Calibration tiers must never widen ACL: pick the most privileged tier the user may read.

        A user who can read SITE_BLINDED clauses calibrates at that tier; everyone else calibrates
        at the public tier, even if they hold elevated-but-unrelated grants.
        """
        grant = self.resolve_user_grant(protocol_id=protocol_id, site_id=site_id, user_id=user_id)
        if grant is not None and grant.status == "ACTIVE" and BlindedTier.SITE_BLINDED in grant.allowed_tiers:
            return BlindedTier.SITE_BLINDED.value
        return BlindedTier.PUBLIC_PROTOCOL.value

    def evaluate_clause_access(
        self,
        protocol_id: str,
        site_id: str,
        user_id: str,
        required_tier: BlindedTier | str,
        clause_site_scope: Sequence[str] = (),
    ) -> AccessDecision:
        tier = required_tier if isinstance(required_tier, BlindedTier) else BlindedTier.parse(required_tier)
        digest = self.compute_acl_digest(protocol_id=protocol_id, site_id=site_id, user_id=user_id)
        registered_sites = self.list_protocol_sites(protocol_id)
        if site_id not in registered_sites:
            return AccessDecision(
                allowed=False,
                reason_code="SITE_NOT_AUTHORIZED_FOR_PROTOCOL",
                site_id=site_id,
                protocol_id=protocol_id,
                user_id=user_id,
                required_tier=tier.value,
                grant_version=None,
                acl_digest=digest,
            )
        grant = self.resolve_user_grant(protocol_id=protocol_id, site_id=site_id, user_id=user_id)
        if grant is None:
            return AccessDecision(
                allowed=False,
                reason_code="NO_SITE_ROLE_GRANT",
                site_id=site_id,
                protocol_id=protocol_id,
                user_id=user_id,
                required_tier=tier.value,
                grant_version=None,
                acl_digest=digest,
            )
        if grant.status != "ACTIVE":
            return AccessDecision(
                allowed=False,
                reason_code=f"GRANT_{grant.status}",
                site_id=site_id,
                protocol_id=protocol_id,
                user_id=user_id,
                required_tier=tier.value,
                grant_version=grant.version,
                acl_digest=digest,
            )
        if clause_site_scope and site_id not in clause_site_scope:
            return AccessDecision(
                allowed=False,
                reason_code="CLAUSE_OUTSIDE_SITE_SCOPE",
                site_id=site_id,
                protocol_id=protocol_id,
                user_id=user_id,
                required_tier=tier.value,
                grant_version=grant.version,
                acl_digest=digest,
            )
        if not grant.allows(tier):
            return AccessDecision(
                allowed=False,
                reason_code="BLINDED_TIER_DENIED",
                site_id=site_id,
                protocol_id=protocol_id,
                user_id=user_id,
                required_tier=tier.value,
                grant_version=grant.version,
                acl_digest=digest,
            )
        return AccessDecision(
            allowed=True,
            reason_code="AUTHORIZED",
            site_id=site_id,
            protocol_id=protocol_id,
            user_id=user_id,
            required_tier=tier.value,
            grant_version=grant.version,
            acl_digest=digest,
        )

    def audit_bidirectional_references(self) -> ReferentialIntegrityReport:
        """TRAP-21: verify both Protocol->Site links and SiteGrant->Protocol links."""
        with self._connect() as conn:
            protocol_links = conn.execute(
                "SELECT protocol_id, site_id FROM protocol_site_links ORDER BY protocol_id, site_id"
            ).fetchall()
            grant_rows = conn.execute(
                """
                SELECT grant_id, protocol_id, site_id, user_id, status
                FROM site_role_grants
                ORDER BY protocol_id, site_id, grant_id
                """
            ).fetchall()
            protocol_count = int(conn.execute("SELECT COUNT(*) FROM protocol_registry").fetchone()[0])

        declared_pairs = {(str(row["protocol_id"]), str(row["site_id"])) for row in protocol_links}
        active_grant_pairs = {
            (str(row["protocol_id"]), str(row["site_id"]))
            for row in grant_rows
            if str(row["status"]) == "ACTIVE"
        }

        missing_grants = [
            {
                "protocol_id": protocol_id,
                "site_id": site_id,
                "issue": "PROTOCOL_SITE_WITHOUT_ACTIVE_GRANT",
            }
            for protocol_id, site_id in sorted(declared_pairs - active_grant_pairs)
        ]
        orphan_grants = [
            {
                "grant_id": str(row["grant_id"]),
                "protocol_id": str(row["protocol_id"]),
                "site_id": str(row["site_id"]),
                "user_id": str(row["user_id"]),
                "issue": "GRANT_WITHOUT_PROTOCOL_SITE_DECLARATION",
            }
            for row in grant_rows
            if (str(row["protocol_id"]), str(row["site_id"])) not in declared_pairs
        ]
        return ReferentialIntegrityReport(
            consistent=not missing_grants and not orphan_grants,
            protocol_missing_site_grants=tuple(missing_grants),
            orphan_grants_without_protocol_site=tuple(orphan_grants),
            checked_protocols=protocol_count,
            checked_grants=len(grant_rows),
        )

    def compute_acl_digest(
        self,
        protocol_id: str,
        site_id: str | None = None,
        user_id: str | None = None,
    ) -> str:
        with self._connect() as conn:
            site_rows = conn.execute(
                "SELECT site_id FROM protocol_site_links WHERE protocol_id = ? ORDER BY site_id",
                (protocol_id,),
            ).fetchall()
            clauses = ["protocol_id = ?"]
            params: list[str] = [protocol_id]
            if site_id is not None:
                clauses.append("site_id = ?")
                params.append(site_id)
            if user_id is not None:
                clauses.append("user_id = ?")
                params.append(user_id)
            grant_rows = conn.execute(
                f"""
                SELECT grant_id, site_id, user_id, role_name, allowed_tiers_json, status, version
                FROM site_role_grants
                WHERE {' AND '.join(clauses)}
                ORDER BY grant_id
                """,
                params,
            ).fetchall()
        payload = {
            "protocol_id": protocol_id,
            "declared_sites": [str(row["site_id"]) for row in site_rows],
            "grants": [dict(row) for row in grant_rows],
        }
        canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(canonical).hexdigest()[:16]

    def load_seed_payload(self, payload: dict[str, Iterable[dict[str, object]]]) -> dict[str, int]:
        protocol_count = 0
        grant_count = 0
        for item in payload.get("protocols", []):
            registry = ProtocolSiteRegistry(
                protocol_id=str(item["protocol_id"]),
                study_title=str(item["study_title"]),
                sponsor_code=str(item.get("sponsor_code", "UNKNOWN")),
                authorized_sites=tuple(str(site) for site in item.get("authorized_sites", [])),
            )
            self.register_protocol(registry)
            protocol_count += 1
        for item in payload.get("site_grants", []):
            grant = RoleGrant(
                grant_id=str(item["grant_id"]),
                site_id=str(item["site_id"]),
                protocol_id=str(item["protocol_id"]),
                user_id=str(item["user_id"]),
                role_name=str(item["role_name"]),
                allowed_tiers=tuple(BlindedTier.parse(str(tier)) for tier in item.get("allowed_tiers", [])),
                status=str(item.get("status", "ACTIVE")),
                version=int(item.get("version", 1)),
                updated_at=str(item.get("updated_at", "")),
            )
            self.upsert_grant(grant, allow_overwrite=True)
            grant_count += 1
        return {"protocols_loaded": protocol_count, "grants_loaded": grant_count}
