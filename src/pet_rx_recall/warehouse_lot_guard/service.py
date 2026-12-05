"""Public service facade for M5 warehouse lot screening and conserved quota allocation."""

from __future__ import annotations

import datetime as dt
import json
from typing import Any, Sequence

from pet_rx_recall.core.vet_store_db import VetStoreDB, canonical_sha256
from pet_rx_recall.quarantine_region_gate.contracts import QuarantineEpoch
from pet_rx_recall.quarantine_region_gate.service import QuarantineRegionGateService
from pet_rx_recall.warehouse_lot_guard.contracts import (
    LotBlockRecord,
    WarehouseAllocationPlan,
    WarehouseLotSpec,
)
from pet_rx_recall.warehouse_lot_guard.lot_quota_engine import (
    allocate_largest_remainder,
    screen_shelf_life,
)


class WarehouseLotGuardService:
    """Checks depot eligibility against M4 active quarantine epoch and allocates conserved quotas."""

    def __init__(
        self,
        store: VetStoreDB,
        quarantine_service: QuarantineRegionGateService,
        min_remaining_shelf_days: int = 45,
        max_depots_per_order: int = 4,
    ) -> None:
        self._store = store
        self._quarantine = quarantine_service
        self._min_shelf_days = max(0, int(min_remaining_shelf_days))
        self._max_depots = max(1, int(max_depots_per_order))

    @classmethod
    def from_policy(
        cls,
        store: VetStoreDB,
        quarantine_service: QuarantineRegionGateService,
        policy: dict[str, Any] | None = None,
    ) -> WarehouseLotGuardService:
        cfg = (policy or {}).get("warehouse", {})
        return cls(
            store=store,
            quarantine_service=quarantine_service,
            min_remaining_shelf_days=int(cfg.get("min_remaining_shelf_days", 45)),
            max_depots_per_order=int(cfg.get("max_depots_per_order", 4)),
        )

    def evaluate_and_allocate(
        self,
        sku_id: str,
        lots: Sequence[WarehouseLotSpec],
        destination_region: str,
        species: str,
        protein_sources: Sequence[str],
        requested_units: int,
        eval_timestamp: str,
        run_id: str = "standalone",
        persist: bool = True,
        epoch_override: QuarantineEpoch | None = None,
    ) -> WarehouseAllocationPlan:
        """Screen lots by shelf life & active M4 quarantine epoch, then allocate conserved quota."""
        active_epoch = epoch_override if epoch_override is not None else self._quarantine.get_active_epoch()
        fresh_lots, blocked = screen_shelf_life(lots, eval_timestamp, self._min_shelf_days)

        eligible: list[tuple[WarehouseLotSpec, int]] = []
        for lot, days_left in fresh_lots:
            q_decision = self._quarantine.evaluate_route(
                origin_region=lot.region_code,
                destination_region=destination_region,
                species=species,
                protein_sources=protein_sources,
                eval_timestamp=eval_timestamp,
                epoch_override=active_epoch,
            )
            if q_decision.blocked:
                blocked.append(
                    LotBlockRecord(
                        depot_id=lot.depot_id,
                        lot_code=lot.lot_code,
                        region_code=lot.region_code,
                        block_code="QUARANTINE_REGION_BLOCKED",
                        remaining_days=days_left,
                        reason=q_decision.reason,
                    )
                )
            else:
                eligible.append((lot, days_left))

        lines, target = allocate_largest_remainder(
            eligible_lots=eligible,
            requested_units=requested_units,
            max_depots=self._max_depots,
        )
        allocated_total = sum(line.allocated_units for line in lines)
        conserved = allocated_total == target
        fulfillable = allocated_total > 0

        plan = WarehouseAllocationPlan(
            sku_id=sku_id,
            quarantine_epoch_id=active_epoch.epoch_id,
            quarantine_epoch_hash=active_epoch.content_hash,
            requested_units=requested_units,
            target_allocatable_units=target,
            allocated_total=allocated_total,
            conserved=conserved,
            fulfillable=fulfillable,
            allocations=tuple(lines),
            blocked_lots=tuple(blocked),
        )

        if persist:
            self._persist_allocation(run_id, plan)
        return plan

    def _persist_allocation(self, run_id: str, plan: WarehouseAllocationPlan) -> None:
        now_iso = dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
        alloc_id = canonical_sha256(
            {"run_id": run_id, "sku_id": plan.sku_id, "epoch": plan.quarantine_epoch_hash}
        )[:20]
        with self._store.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO warehouse_lot_allocations (
                    allocation_id, run_id, sku_id, quarantine_epoch_id,
                    requested_units, allocated_units, plan_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    alloc_id,
                    run_id,
                    plan.sku_id,
                    plan.quarantine_epoch_id,
                    plan.requested_units,
                    plan.allocated_total,
                    json.dumps(plan.to_dict(), ensure_ascii=False),
                    now_iso,
                ),
            )

    def list_persisted_allocations(self, run_id: str | None = None) -> list[dict[str, Any]]:
        """Read saved depot allocation plans from SQLite WAL."""
        with self._store.transaction() as conn:
            if run_id:
                rows = conn.execute(
                    "SELECT plan_json FROM warehouse_lot_allocations WHERE run_id = ? ORDER BY allocation_id",
                    (run_id,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT plan_json FROM warehouse_lot_allocations ORDER BY created_at DESC"
                ).fetchall()
        return [json.loads(str(row["plan_json"])) for row in rows]
