from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class BlindedTier(str, Enum):
    PUBLIC_PROTOCOL = "PUBLIC_PROTOCOL"
    SITE_BLINDED = "SITE_BLINDED"
    UNBLINDED_PHARMACY = "UNBLINDED_PHARMACY"
    DSMB_RESTRICTED = "DSMB_RESTRICTED"

    @classmethod
    def parse(cls, value: str) -> "BlindedTier":
        normalized = str(value).strip().upper()
        try:
            return cls(normalized)
        except ValueError as exc:
            valid = ", ".join(member.value for member in cls)
            raise GrantValidationError(f"Unsupported blinded tier '{value}'; expected one of: {valid}") from exc


VALID_GRANT_STATUSES = frozenset({"ACTIVE", "REVOKED", "SUSPENDED"})


class GrantValidationError(ValueError):
    """Raised when a protocol site binding or blinded role grant fails validation."""


class StaleGrantVersionError(RuntimeError):
    """Raised when an optimistic-lock update targets an outdated grant version."""

    def __init__(self, grant_id: str, expected_version: int, actual_version: int) -> None:
        self.grant_id = grant_id
        self.expected_version = expected_version
        self.actual_version = actual_version
        super().__init__(
            f"Stale version for grant '{grant_id}': expected v{expected_version}, actual v{actual_version}"
        )


@dataclass(frozen=True)
class ProtocolSiteRegistry:
    protocol_id: str
    study_title: str
    sponsor_code: str
    authorized_sites: tuple[str, ...]

    def __post_init__(self) -> None:
        if not self.protocol_id.strip():
            raise GrantValidationError("protocol_id must not be empty")
        if not self.study_title.strip():
            raise GrantValidationError("study_title must not be empty")
        cleaned = tuple(sorted({site.strip() for site in self.authorized_sites if site.strip()}))
        object.__setattr__(self, "authorized_sites", cleaned)

    def to_dict(self) -> dict[str, Any]:
        return {
            "protocol_id": self.protocol_id,
            "study_title": self.study_title,
            "sponsor_code": self.sponsor_code,
            "authorized_sites": list(self.authorized_sites),
        }


@dataclass(frozen=True)
class RoleGrant:
    grant_id: str
    site_id: str
    protocol_id: str
    user_id: str
    role_name: str
    allowed_tiers: tuple[BlindedTier, ...]
    status: str = "ACTIVE"
    version: int = 1
    updated_at: str = ""

    def __post_init__(self) -> None:
        if not self.grant_id.strip():
            raise GrantValidationError("grant_id must not be empty")
        if not self.site_id.strip() or not self.protocol_id.strip() or not self.user_id.strip():
            raise GrantValidationError("site_id, protocol_id, and user_id are required")
        status_upper = self.status.strip().upper()
        if status_upper not in VALID_GRANT_STATUSES:
            raise GrantValidationError(f"Unsupported grant status '{self.status}'")
        if self.version < 1:
            raise GrantValidationError("grant version must be >= 1")
        parsed_tiers = tuple(
            sorted(
                {BlindedTier.parse(tier.value if isinstance(tier, BlindedTier) else str(tier)) for tier in self.allowed_tiers},
                key=lambda item: item.value,
            )
        )
        object.__setattr__(self, "status", status_upper)
        object.__setattr__(self, "allowed_tiers", parsed_tiers)

    def allows(self, tier: BlindedTier) -> bool:
        return self.status == "ACTIVE" and tier in self.allowed_tiers

    def to_dict(self) -> dict[str, Any]:
        return {
            "grant_id": self.grant_id,
            "site_id": self.site_id,
            "protocol_id": self.protocol_id,
            "user_id": self.user_id,
            "role_name": self.role_name,
            "allowed_tiers": [tier.value for tier in self.allowed_tiers],
            "status": self.status,
            "version": self.version,
            "updated_at": self.updated_at,
        }


@dataclass(frozen=True)
class GrantUpdateRequest:
    grant_id: str
    expected_version: int
    allowed_tiers: tuple[BlindedTier, ...] | None = None
    status: str | None = None
    role_name: str | None = None
    updated_at: str = ""

    def __post_init__(self) -> None:
        if not self.grant_id.strip():
            raise GrantValidationError("grant_id must not be empty")
        if self.expected_version < 1:
            raise GrantValidationError("expected_version must be >= 1")
        if self.status is not None and self.status.strip().upper() not in VALID_GRANT_STATUSES:
            raise GrantValidationError(f"Invalid target status '{self.status}'")


@dataclass(frozen=True)
class AccessDecision:
    allowed: bool
    reason_code: str
    site_id: str
    protocol_id: str
    user_id: str
    required_tier: str
    grant_version: int | None = None
    acl_digest: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "allowed": self.allowed,
            "reason_code": self.reason_code,
            "site_id": self.site_id,
            "protocol_id": self.protocol_id,
            "user_id": self.user_id,
            "required_tier": self.required_tier,
            "grant_version": self.grant_version,
            "acl_digest": self.acl_digest,
        }


@dataclass(frozen=True)
class ReferentialIntegrityReport:
    consistent: bool
    protocol_missing_site_grants: tuple[dict[str, str], ...] = field(default_factory=tuple)
    orphan_grants_without_protocol_site: tuple[dict[str, str], ...] = field(default_factory=tuple)
    checked_protocols: int = 0
    checked_grants: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "consistent": self.consistent,
            "protocol_missing_site_grants": list(self.protocol_missing_site_grants),
            "orphan_grants_without_protocol_site": list(self.orphan_grants_without_protocol_site),
            "checked_protocols": self.checked_protocols,
            "checked_grants": self.checked_grants,
        }
