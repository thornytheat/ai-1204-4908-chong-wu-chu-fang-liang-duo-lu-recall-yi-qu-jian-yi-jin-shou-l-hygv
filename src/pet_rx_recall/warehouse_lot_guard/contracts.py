"""Data contracts for M5 warehouse near-expiry interception and quota conservation."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class WarehouseLotSpec:
    """Single depot inventory lot for a veterinary prescription diet SKU."""

    depot_id: str
    region_code: str
    lot_code: str
    available_units: int
    expiry_date: str
    priority_weight: float = 1.0

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> WarehouseLotSpec:
        return cls(
            depot_id=str(raw["depot_id"]).strip(),
            region_code=str(raw["region_code"]).strip(),
            lot_code=str(raw["lot_code"]).strip(),
            available_units=max(0, int(raw.get("available_units", 0))),
            expiry_date=str(raw["expiry_date"]).strip(),
            priority_weight=max(0.01, float(raw.get("priority_weight", 1.0))),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "depot_id": self.depot_id,
            "region_code": self.region_code,
            "lot_code": self.lot_code,
            "available_units": self.available_units,
            "expiry_date": self.expiry_date,
            "priority_weight": self.priority_weight,
        }


@dataclass(frozen=True)
class LotBlockRecord:
    """Audit detail for a warehouse lot rejected due to near-expiry or epidemic restriction."""

    depot_id: str
    lot_code: str
    region_code: str
    block_code: str
    remaining_days: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "depot_id": self.depot_id,
            "lot_code": self.lot_code,
            "region_code": self.region_code,
            "block_code": self.block_code,
            "remaining_days": self.remaining_days,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class DepotAllocationLine:
    """Allocated fulfillment quantity assigned to one eligible warehouse lot."""

    depot_id: str
    lot_code: str
    region_code: str
    available_units: int
    exact_share: float
    remainder: float
    allocated_units: int
    remaining_days: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "depot_id": self.depot_id,
            "lot_code": self.lot_code,
            "region_code": self.region_code,
            "available_units": self.available_units,
            "exact_share": round(self.exact_share, 6),
            "remainder": round(self.remainder, 6),
            "allocated_units": self.allocated_units,
            "remaining_days": self.remaining_days,
        }


@dataclass(frozen=True)
class WarehouseAllocationPlan:
    """Complete warehouse eligibility and conserved quota plan for one SKU."""

    sku_id: str
    quarantine_epoch_id: str
    quarantine_epoch_hash: str
    requested_units: int
    target_allocatable_units: int
    allocated_total: int
    conserved: bool
    fulfillable: bool
    allocations: tuple[DepotAllocationLine, ...]
    blocked_lots: tuple[LotBlockRecord, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "quarantine_epoch_id": self.quarantine_epoch_id,
            "quarantine_epoch_hash": self.quarantine_epoch_hash,
            "requested_units": self.requested_units,
            "target_allocatable_units": self.target_allocatable_units,
            "allocated_total": self.allocated_total,
            "conserved": self.conserved,
            "fulfillable": self.fulfillable,
            "allocations": [line.to_dict() for line in self.allocations],
            "blocked_lots": [blk.to_dict() for blk in self.blocked_lots],
        }
