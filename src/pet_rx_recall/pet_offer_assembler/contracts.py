"""Data contracts for M6 compliant prescription diet offer assembly and block notices."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class CompliantDietOffer:
    """Fulfillable, permit-approved, quarantine-cleared prescription diet offer."""

    rank: int
    sku_id: str
    diet_name: str
    fused_score: float
    calibrated_prob: float
    permit_decision: str
    winning_permit_id: str | None
    requires_vet_rx: bool
    quarantine_epoch_id: str
    allocated_units: int
    allocations: tuple[dict[str, Any], ...]

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> CompliantDietOffer:
        return cls(
            rank=int(raw["rank"]),
            sku_id=str(raw["sku_id"]),
            diet_name=str(raw["diet_name"]),
            fused_score=float(raw["fused_score"]),
            calibrated_prob=float(raw["calibrated_prob"]),
            permit_decision=str(raw["permit_decision"]),
            winning_permit_id=raw.get("winning_permit_id"),
            requires_vet_rx=bool(raw.get("requires_vet_rx", False)),
            quarantine_epoch_id=str(raw["quarantine_epoch_id"]),
            allocated_units=int(raw["allocated_units"]),
            allocations=tuple(dict(item) for item in raw.get("allocations", [])),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "rank": self.rank,
            "sku_id": self.sku_id,
            "diet_name": self.diet_name,
            "fused_score": round(self.fused_score, 6),
            "calibrated_prob": round(self.calibrated_prob, 6),
            "permit_decision": self.permit_decision,
            "winning_permit_id": self.winning_permit_id,
            "requires_vet_rx": self.requires_vet_rx,
            "quarantine_epoch_id": self.quarantine_epoch_id,
            "allocated_units": self.allocated_units,
            "allocations": list(self.allocations),
        }


@dataclass(frozen=True)
class BlockedOfferNotice:
    """Interception record for a recalled SKU blocked by permit, quarantine, or near-expiry."""

    sku_id: str
    diet_name: str
    fused_score: float
    block_stage: str
    block_code: str
    reason: str
    details: dict[str, Any]

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> BlockedOfferNotice:
        return cls(
            sku_id=str(raw["sku_id"]),
            diet_name=str(raw["diet_name"]),
            fused_score=float(raw["fused_score"]),
            block_stage=str(raw["block_stage"]),
            block_code=str(raw["block_code"]),
            reason=str(raw["reason"]),
            details=dict(raw.get("details", {})),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "diet_name": self.diet_name,
            "fused_score": round(self.fused_score, 6),
            "block_stage": self.block_stage,
            "block_code": self.block_code,
            "reason": self.reason,
            "details": dict(self.details),
        }


@dataclass(frozen=True)
class AssembledOfferResult:
    """Full end-to-end assembled recall result with version provenance and cache status."""

    run_id: str
    query_id: str
    status_code: str
    cache_status: str
    composite_version_hash: str
    permit_epoch_id: str
    permit_epoch_hash: str
    quarantine_epoch_id: str
    quarantine_epoch_hash: str
    ood_rejected: bool
    ood_reason: str
    recalled_count: int
    compliant_offers: tuple[CompliantDietOffer, ...]
    blocked_items: tuple[BlockedOfferNotice, ...]
    recall_eval: dict[str, Any]

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> AssembledOfferResult:
        return cls(
            run_id=str(raw["run_id"]),
            query_id=str(raw["query_id"]),
            status_code=str(raw["status_code"]),
            cache_status=str(raw["cache_status"]),
            composite_version_hash=str(raw["composite_version_hash"]),
            permit_epoch_id=str(raw["permit_epoch_id"]),
            permit_epoch_hash=str(raw["permit_epoch_hash"]),
            quarantine_epoch_id=str(raw["quarantine_epoch_id"]),
            quarantine_epoch_hash=str(raw["quarantine_epoch_hash"]),
            ood_rejected=bool(raw.get("ood_rejected", False)),
            ood_reason=str(raw.get("ood_reason", "")),
            recalled_count=int(raw["recalled_count"]),
            compliant_offers=tuple(
                CompliantDietOffer.from_dict(item) for item in raw.get("compliant_offers", [])
            ),
            blocked_items=tuple(
                BlockedOfferNotice.from_dict(item) for item in raw.get("blocked_items", [])
            ),
            recall_eval=dict(raw.get("recall_eval", {})),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "query_id": self.query_id,
            "status_code": self.status_code,
            "cache_status": self.cache_status,
            "composite_version_hash": self.composite_version_hash,
            "permit_epoch_id": self.permit_epoch_id,
            "permit_epoch_hash": self.permit_epoch_hash,
            "quarantine_epoch_id": self.quarantine_epoch_id,
            "quarantine_epoch_hash": self.quarantine_epoch_hash,
            "ood_rejected": self.ood_rejected,
            "ood_reason": self.ood_reason,
            "recalled_count": self.recalled_count,
            "compliant_offers": [item.to_dict() for item in self.compliant_offers],
            "blocked_items": [item.to_dict() for item in self.blocked_items],
            "recall_eval": dict(self.recall_eval),
        }
