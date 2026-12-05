"""Data contracts for M5 warehouse near-expiry interception and quota conservation."""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any, Sequence


# --- 占批生命周期状态口径（系统裁定） -------------------------------------------------
# HELD：真实处方单已原子锁定仓批件数，计入占用容量；
# CONFIRMED：处方履约确认（出库/扣减），仍计入占用；
# RELEASED：诊所主动取消或重试前释放，件数回补可用库存；
# EXPIRED：占批超过 hold_ttl_seconds 未确认，定时/分配前清扫释放；
# QUARANTINE_CANCELLED：疫区封控新版本生效后，命中限运路由的已占配额同步失效并释放。
RESERVATION_HELD = "HELD"
RESERVATION_CONFIRMED = "CONFIRMED"
RESERVATION_RELEASED = "RELEASED"
RESERVATION_EXPIRED = "EXPIRED"
RESERVATION_QUARANTINE_CANCELLED = "QUARANTINE_CANCELLED"

ACTIVE_RESERVATION_STATUSES: frozenset[str] = frozenset(
    {RESERVATION_HELD, RESERVATION_CONFIRMED}
)
TERMINAL_RESERVATION_STATUSES: frozenset[str] = frozenset(
    {
        RESERVATION_RELEASED,
        RESERVATION_EXPIRED,
        RESERVATION_QUARANTINE_CANCELLED,
    }
)

# 处方单（幂等键）级状态
ORDER_HELD = "HELD"
ORDER_CONFIRMED = "CONFIRMED"
ORDER_CANCELLED = "CANCELLED"
ORDER_QUARANTINE_CANCELLED = "QUARANTINE_CANCELLED"
ORDER_UNFULFILLABLE = "UNFULFILLABLE"

# 撤单/释放原因码
RELEASE_REASON_CLINIC_CANCELLED = "CLINIC_CANCELLED"
RELEASE_REASON_HOLD_TTL_EXPIRED = "HOLD_TTL_EXPIRED"
RELEASE_REASON_QUARANTINE_LOCKDOWN = "QUARANTINE_LOCKDOWN"


class WarehouseAllocationError(RuntimeError):
    """Base class for M5 order allocation / reservation failures."""


class OrderIdentityRequiredError(WarehouseAllocationError):
    """A reserving order request lacks a prescription/order idempotency identity."""


class IdempotencyConflictError(WarehouseAllocationError):
    """Same idempotency key was reused with a different request fingerprint."""


class LotCapacityExceededError(WarehouseAllocationError):
    """Atomic lot capacity guard rejected a reservation because it would oversell."""


class OrderNotFoundError(WarehouseAllocationError):
    """No persisted prescription order matches the supplied key."""


class OrderStateConflictError(WarehouseAllocationError):
    """The order is in a terminal state that cannot transition as requested."""


def make_lot_key(sku_id: str, depot_id: str, lot_code: str) -> str:
    """Stable composite key for a SKU-scoped warehouse batch."""
    return f"{str(sku_id).strip()}::{str(depot_id).strip()}::{str(lot_code).strip()}"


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

    def lot_key(self, sku_id: str) -> str:
        return make_lot_key(sku_id, self.depot_id, self.lot_code)


@dataclass(frozen=True)
class LotBlockRecord:
    """Audit detail for a warehouse lot rejected due to near-expiry or epidemic restriction."""

    depot_id: str
    lot_code: str
    region_code: str
    block_code: str
    remaining_days: int
    reason: str

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> LotBlockRecord:
        return cls(
            depot_id=str(raw["depot_id"]),
            lot_code=str(raw["lot_code"]),
            region_code=str(raw["region_code"]),
            block_code=str(raw["block_code"]),
            remaining_days=int(raw.get("remaining_days", 0)),
            reason=str(raw.get("reason", "")),
        )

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
    total_units: int = 0
    reserved_units: int = 0

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> DepotAllocationLine:
        return cls(
            depot_id=str(raw["depot_id"]),
            lot_code=str(raw["lot_code"]),
            region_code=str(raw["region_code"]),
            available_units=int(raw.get("available_units", 0)),
            exact_share=float(raw.get("exact_share", 0.0)),
            remainder=float(raw.get("remainder", 0.0)),
            allocated_units=int(raw.get("allocated_units", 0)),
            remaining_days=int(raw.get("remaining_days", 0)),
            total_units=int(raw.get("total_units", 0)),
            reserved_units=int(raw.get("reserved_units", 0)),
        )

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
            "total_units": self.total_units,
            "reserved_units": self.reserved_units,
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

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> WarehouseAllocationPlan:
        return cls(
            sku_id=str(raw["sku_id"]),
            quarantine_epoch_id=str(raw.get("quarantine_epoch_id", "")),
            quarantine_epoch_hash=str(raw.get("quarantine_epoch_hash", "")),
            requested_units=int(raw.get("requested_units", 0)),
            target_allocatable_units=int(raw.get("target_allocatable_units", 0)),
            allocated_total=int(raw.get("allocated_total", 0)),
            conserved=bool(raw.get("conserved", False)),
            fulfillable=bool(raw.get("fulfillable", False)),
            allocations=tuple(
                DepotAllocationLine.from_dict(item) for item in raw.get("allocations", [])
            ),
            blocked_lots=tuple(
                LotBlockRecord.from_dict(item) for item in raw.get("blocked_lots", [])
            ),
        )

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


@dataclass(frozen=True)
class LotReservation:
    """One atomic lot hold line belonging to a prescription order."""

    reservation_id: str
    idempotency_key: str
    lot_key: str
    sku_id: str
    depot_id: str
    lot_code: str
    region_code: str
    units: int
    status: str
    quarantine_epoch_id: str
    created_at: str
    order_id: str | None = None
    prescription_id: str | None = None
    clinic_id: str | None = None
    expires_at: str | None = None
    released_at: str | None = None
    release_reason: str | None = None

    @classmethod
    def from_row(cls, row: Any) -> LotReservation:
        return cls(
            reservation_id=str(row["reservation_id"]),
            idempotency_key=str(row["idempotency_key"]),
            lot_key=str(row["lot_key"]),
            sku_id=str(row["sku_id"]),
            depot_id=str(row["depot_id"]),
            lot_code=str(row["lot_code"]),
            region_code=str(row["region_code"]),
            units=int(row["units"]),
            status=str(row["status"]),
            quarantine_epoch_id=str(row["quarantine_epoch_id"]),
            created_at=str(row["created_at"]),
            order_id=row["order_id"] if "order_id" in row.keys() else None,
            prescription_id=row["prescription_id"] if "prescription_id" in row.keys() else None,
            clinic_id=row["clinic_id"] if "clinic_id" in row.keys() else None,
            expires_at=row["expires_at"] if "expires_at" in row.keys() else None,
            released_at=row["released_at"] if "released_at" in row.keys() else None,
            release_reason=row["release_reason"] if "release_reason" in row.keys() else None,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "reservation_id": self.reservation_id,
            "idempotency_key": self.idempotency_key,
            "lot_key": self.lot_key,
            "sku_id": self.sku_id,
            "depot_id": self.depot_id,
            "lot_code": self.lot_code,
            "region_code": self.region_code,
            "units": self.units,
            "status": self.status,
            "quarantine_epoch_id": self.quarantine_epoch_id,
            "created_at": self.created_at,
            "order_id": self.order_id,
            "prescription_id": self.prescription_id,
            "clinic_id": self.clinic_id,
            "expires_at": self.expires_at,
            "released_at": self.released_at,
            "release_reason": self.release_reason,
        }


@dataclass(frozen=True)
class OrderAllocationRequest:
    """A real multi-clinic prescription order request that must lock lot quantities.

    Exploratory recall/query traffic must use ``WarehouseLotGuardService.evaluate_and_allocate``
    (preview, no holds); only requests carrying a prescription/order identity reach this
    reserving entry, which is the adjudicated 占批口径 against empty-query stock exhaustion.
    """

    sku_id: str
    lots: tuple[WarehouseLotSpec, ...]
    requested_units: int
    destination_region: str = "CN-310000"
    species: str = "canine"
    protein_sources: tuple[str, ...] = ()
    eval_timestamp: str = "2026-12-04T08:00:00Z"
    prescription_id: str | None = None
    order_id: str | None = None
    clinic_id: str | None = None
    idempotency_key: str | None = None
    run_id: str | None = None
    hold_ttl_seconds: int | None = None
    confirm: bool = False

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> OrderAllocationRequest:
        raw_lots = raw.get("lots") or []
        proteins = raw.get("protein_sources") or []
        ttl = raw.get("hold_ttl_seconds")
        return cls(
            sku_id=str(raw["sku_id"]),
            lots=tuple(WarehouseLotSpec.from_dict(item) for item in raw_lots),
            requested_units=int(raw.get("requested_units", 0)),
            destination_region=str(raw.get("destination_region", "CN-310000")),
            species=str(raw.get("species", "canine")),
            protein_sources=tuple(str(p) for p in proteins),
            eval_timestamp=str(raw.get("eval_timestamp", "2026-12-04T08:00:00Z")),
            prescription_id=cls._clean(raw.get("prescription_id") or raw.get("prescription_no") or raw.get("rx_id")),
            order_id=cls._clean(raw.get("order_id") or raw.get("order_no") or raw.get("clinic_order_id")),
            clinic_id=cls._clean(raw.get("clinic_id") or raw.get("clinic")),
            idempotency_key=cls._clean(raw.get("idempotency_key") or raw.get("idem_key")),
            run_id=cls._clean(raw.get("run_id")),
            hold_ttl_seconds=None if ttl is None else max(0, int(ttl)),
            confirm=bool(raw.get("confirm", False)),
        )

    @staticmethod
    def _clean(value: Any) -> str | None:
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    @property
    def resolved_idempotency_key(self) -> str | None:
        """Canonical retry key: explicit key > prescription id > order id."""
        return self.idempotency_key or self.prescription_id or self.order_id

    def fingerprint_payload(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "lots": [lot.to_dict() for lot in self.lots],
            "requested_units": self.requested_units,
            "destination_region": self.destination_region,
            "species": self.species,
            "protein_sources": list(self.protein_sources),
            "eval_timestamp": self.eval_timestamp,
            "prescription_id": self.prescription_id,
            "order_id": self.order_id,
            "clinic_id": self.clinic_id,
            "confirm": self.confirm,
        }


@dataclass(frozen=True)
class OrderAllocationResult:
    """Compliant allocation manifest plus the atomic reservation ledger rows."""

    idempotency_key: str
    status: str
    idempotent_replay: bool
    plan: WarehouseAllocationPlan
    reservations: tuple[LotReservation, ...]
    shortfall_units: int
    request_fingerprint: str
    created_at: str
    updated_at: str
    order_id: str | None = None
    prescription_id: str | None = None
    clinic_id: str | None = None
    hold_expires_at: str | None = None

    @property
    def allocations(self) -> tuple[DepotAllocationLine, ...]:
        return self.plan.allocations

    @property
    def blocked_lots(self) -> tuple[LotBlockRecord, ...]:
        return self.plan.blocked_lots

    @property
    def allocated_total(self) -> int:
        return self.plan.allocated_total

    @property
    def conserved(self) -> bool:
        return self.plan.conserved

    @property
    def fulfillable(self) -> bool:
        return self.plan.fulfillable

    @classmethod
    def from_persisted(
        cls,
        row: Any,
        reservation_rows: Sequence[Any] = (),
        *,
        idempotent_replay: bool = True,
    ) -> OrderAllocationResult:
        plan = WarehouseAllocationPlan.from_dict(json.loads(str(row["plan_json"])))
        reservations = tuple(LotReservation.from_row(r) for r in reservation_rows)
        return cls(
            idempotency_key=str(row["idempotency_key"]),
            status=str(row["status"]),
            idempotent_replay=idempotent_replay,
            plan=plan,
            reservations=reservations,
            shortfall_units=int(row["shortfall_units"]),
            request_fingerprint=str(row["request_fingerprint"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            order_id=row["order_id"],
            prescription_id=row["prescription_id"],
            clinic_id=row["clinic_id"],
            hold_expires_at=row["hold_expires_at"],
        )

    def to_dict(self) -> dict[str, Any]:
        payload = self.plan.to_dict()
        payload.update(
            {
                "allocation_kind": "ORDER_RESERVATION",
                "idempotency_key": self.idempotency_key,
                "order_id": self.order_id,
                "prescription_id": self.prescription_id,
                "clinic_id": self.clinic_id,
                "order_status": self.status,
                "status": self.status,
                "idempotent_replay": self.idempotent_replay,
                "shortfall_units": self.shortfall_units,
                "hold_expires_at": self.hold_expires_at,
                "request_fingerprint": self.request_fingerprint,
                "created_at": self.created_at,
                "updated_at": self.updated_at,
                "reservations": [item.to_dict() for item in self.reservations],
                "reserved_total_units": sum(item.units for item in self.reservations
                                          if item.status in ACTIVE_RESERVATION_STATUSES),
            }
        )
        return payload


@dataclass(frozen=True)
class QuarantineHoldReleaseItem:
    """One reservation invalidated by a newly active epidemic lockdown epoch."""

    reservation_id: str
    idempotency_key: str
    order_id: str | None
    depot_id: str
    lot_code: str
    region_code: str
    units: int
    triggered_notices: tuple[str, ...]
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "reservation_id": self.reservation_id,
            "idempotency_key": self.idempotency_key,
            "order_id": self.order_id,
            "depot_id": self.depot_id,
            "lot_code": self.lot_code,
            "region_code": self.region_code,
            "units": self.units,
            "triggered_notices": list(self.triggered_notices),
            "reason": self.reason,
        }


@dataclass(frozen=True)
class QuarantineHoldReleaseReport:
    """Synchronous adjudication result of epidemic-lockdown cancellation and stock release."""

    epoch_id: str
    epoch_hash: str
    eval_timestamp: str
    scanned_held_reservations: int
    released_reservation_count: int
    released_units: int
    cancelled_order_ids: tuple[str, ...]
    items: tuple[QuarantineHoldReleaseItem, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "report_kind": "QUARANTINE_HOLD_RELEASE",
            "epoch_id": self.epoch_id,
            "epoch_hash": self.epoch_hash,
            "eval_timestamp": self.eval_timestamp,
            "scanned_held_reservations": self.scanned_held_reservations,
            "released_reservation_count": self.released_reservation_count,
            "released_units": self.released_units,
            "cancelled_order_ids": list(self.cancelled_order_ids),
            "items": [item.to_dict() for item in self.items],
        }
