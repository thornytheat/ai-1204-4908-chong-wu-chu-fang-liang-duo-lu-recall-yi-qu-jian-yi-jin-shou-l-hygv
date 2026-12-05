"""Data contracts for M4 epidemic quarantine region gate and versioned epoch tracking."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


class RegionHierarchyCycleError(ValueError):
    """Raised when an administrative region parent map contains a dependency cycle."""

    def __init__(self, cycle_path: list[str]) -> None:
        self.cycle_path = list(cycle_path)
        super().__init__("区域层级存在循环依赖: " + " -> ".join(cycle_path))


@dataclass(frozen=True)
class QuarantineRestriction:
    """Single epidemic quarantine movement/sale restriction notice."""

    notice_id: str
    disease_code: str
    region_code: str
    scope: str
    banned_protein_sources: tuple[str, ...]
    banned_species: tuple[str, ...]
    severity: str
    effective_from: str
    effective_until: str
    reason: str

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> QuarantineRestriction:
        return cls(
            notice_id=str(raw["notice_id"]).strip(),
            disease_code=str(raw["disease_code"]).strip(),
            region_code=str(raw["region_code"]).strip(),
            scope=str(raw.get("scope", "ORIGIN_AND_TRANSIT")).upper().strip(),
            banned_protein_sources=tuple(
                str(item).lower().strip() for item in raw.get("banned_protein_sources", [])
            ),
            banned_species=tuple(
                str(item).lower().strip() for item in raw.get("banned_species", [])
            ),
            severity=str(raw.get("severity", "HARD_BLOCK")).upper().strip(),
            effective_from=str(raw["effective_from"]).strip(),
            effective_until=str(raw["effective_until"]).strip(),
            reason=str(raw.get("reason", "")).strip(),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "notice_id": self.notice_id,
            "disease_code": self.disease_code,
            "region_code": self.region_code,
            "scope": self.scope,
            "banned_protein_sources": list(self.banned_protein_sources),
            "banned_species": list(self.banned_species),
            "severity": self.severity,
            "effective_from": self.effective_from,
            "effective_until": self.effective_until,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class QuarantineEpoch:
    """Immutable snapshot of active quarantine restrictions and region hierarchy."""

    epoch_id: str
    published_at: str
    content_hash: str
    region_hierarchy: dict[str, str]
    restrictions: tuple[QuarantineRestriction, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "epoch_id": self.epoch_id,
            "published_at": self.published_at,
            "content_hash": self.content_hash,
            "region_hierarchy": dict(self.region_hierarchy),
            "restrictions": [item.to_dict() for item in self.restrictions],
        }


@dataclass(frozen=True)
class QuarantineDecision:
    """Evaluation outcome for a shipment/depot against the active quarantine epoch."""

    origin_region: str
    destination_region: str
    epoch_id: str
    epoch_hash: str
    blocked: bool
    triggered_notices: tuple[str, ...]
    matched_protein_sources: tuple[str, ...]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "origin_region": self.origin_region,
            "destination_region": self.destination_region,
            "epoch_id": self.epoch_id,
            "epoch_hash": self.epoch_hash,
            "blocked": self.blocked,
            "triggered_notices": list(self.triggered_notices),
            "matched_protein_sources": list(self.matched_protein_sources),
            "reason": self.reason,
        }
