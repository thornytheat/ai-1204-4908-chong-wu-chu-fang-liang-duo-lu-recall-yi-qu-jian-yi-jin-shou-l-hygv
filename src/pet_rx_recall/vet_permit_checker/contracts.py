"""Data contracts for M3 veterinary prescription diet permit validation and rule precedence."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


DEFAULT_RULE_PRIORITIES: dict[str, int] = {
    "NATIONAL_REVOCATION": 100,
    "EPIDEMIC_EMERGENCY_BAN": 90,
    "PERMIT_EXPIRED": 80,
    "WINDOW_OVERLAP_CONFLICT": 75,
    "SPECIES_CONTRAINDICATION": 70,
    "CONDITIONAL_VET_RX": 40,
    "APPROVED_ACTIVE": 10,
}


@dataclass(frozen=True)
class VetPermitRecord:
    """Single veterinary drug/diet approval permit or regulatory ban record."""

    permit_id: str
    sku_id: str
    approval_code: str
    allowed_species: tuple[str, ...]
    rule_type: str
    valid_from: str
    valid_until: str
    issuer: str
    note: str = ""

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> VetPermitRecord:
        return cls(
            permit_id=str(raw["permit_id"]).strip(),
            sku_id=str(raw["sku_id"]).strip(),
            approval_code=str(raw["approval_code"]).strip(),
            allowed_species=tuple(str(s).lower().strip() for s in raw.get("allowed_species", [])),
            rule_type=str(raw["rule_type"]).upper().strip(),
            valid_from=str(raw["valid_from"]).strip(),
            valid_until=str(raw["valid_until"]).strip(),
            issuer=str(raw.get("issuer", "MARA_VET_BUREAU")).strip(),
            note=str(raw.get("note", "")).strip(),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "permit_id": self.permit_id,
            "sku_id": self.sku_id,
            "approval_code": self.approval_code,
            "allowed_species": list(self.allowed_species),
            "rule_type": self.rule_type,
            "valid_from": self.valid_from,
            "valid_until": self.valid_until,
            "issuer": self.issuer,
            "note": self.note,
        }


@dataclass(frozen=True)
class OverlapWindowConflict:
    """Recorded overlap between two half-open [valid_from, valid_until) permit intervals."""

    sku_id: str
    permit_a: str
    permit_b: str
    overlap_start: str
    overlap_end: str
    rule_type: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "permit_a": self.permit_a,
            "permit_b": self.permit_b,
            "overlap_start": self.overlap_start,
            "overlap_end": self.overlap_end,
            "rule_type": self.rule_type,
        }


@dataclass(frozen=True)
class PermitEpochInfo:
    """Persisted veterinary permit registry epoch snapshot metadata."""

    epoch_id: str
    content_hash: str
    record_count: int
    activated_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "epoch_id": self.epoch_id,
            "content_hash": self.content_hash,
            "record_count": self.record_count,
            "activated_at": self.activated_at,
        }


@dataclass(frozen=True)
class PermitAdjudication:
    """Deterministic compliance adjudication for a SKU at an evaluation timestamp."""

    sku_id: str
    species: str
    eval_timestamp: str
    allowed: bool
    decision_code: str
    winning_permit_id: str | None
    winning_priority: int
    requires_vet_rx: bool
    rule_conflicts: tuple[str, ...]
    overlap_conflicts: tuple[OverlapWindowConflict, ...]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "species": self.species,
            "eval_timestamp": self.eval_timestamp,
            "allowed": self.allowed,
            "decision_code": self.decision_code,
            "winning_permit_id": self.winning_permit_id,
            "winning_priority": self.winning_priority,
            "requires_vet_rx": self.requires_vet_rx,
            "rule_conflicts": list(self.rule_conflicts),
            "overlap_conflicts": [ov.to_dict() for ov in self.overlap_conflicts],
            "reason": self.reason,
        }
