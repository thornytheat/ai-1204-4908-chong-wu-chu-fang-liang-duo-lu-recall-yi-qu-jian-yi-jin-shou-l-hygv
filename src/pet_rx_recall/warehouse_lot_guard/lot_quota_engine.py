"""Core near-expiry lot screening and Largest Remainder Method quota allocator."""

from __future__ import annotations

import datetime as dt
import math
from typing import Sequence

from pet_rx_recall.core.vet_store_db import parse_utc_iso
from pet_rx_recall.warehouse_lot_guard.contracts import (
    DepotAllocationLine,
    LotBlockRecord,
    WarehouseLotSpec,
)


def compute_remaining_shelf_days(expiry_date: str, eval_timestamp: str) -> int:
    """Compute remaining whole shelf-life days between eval UTC date and lot expiry date."""
    eval_day = parse_utc_iso(eval_timestamp).date()
    exp_day = dt.date.fromisoformat(expiry_date.strip()[:10])
    return (exp_day - eval_day).days


def allocate_largest_remainder(
    eligible_lots: Sequence[tuple[WarehouseLotSpec, int]],
    requested_units: int,
    max_depots: int = 4,
) -> tuple[list[DepotAllocationLine], int]:
    """Hamilton / Largest Remainder apportionment with capacity caps and exact conservation."""
    if requested_units <= 0 or not eligible_lots:
        return [], 0

    ranked_pool = sorted(
        eligible_lots,
        key=lambda item: (-item[0].priority_weight * item[0].available_units, item[0].depot_id, item[0].lot_code),
    )[: max(1, max_depots)]

    total_capacity = sum(lot.available_units for lot, _ in ranked_pool)
    target = min(int(requested_units), total_capacity)
    if target <= 0:
        return [], 0

    # Iterative water-filling + Largest Remainder so per-depot capacity caps never break conservation
    remaining_target = target
    allocated: dict[str, int] = {f"{lot.depot_id}:{lot.lot_code}": 0 for lot, _ in ranked_pool}
    exact_shares: dict[str, float] = {f"{lot.depot_id}:{lot.lot_code}": 0.0 for lot, _ in ranked_pool}
    remainders: dict[str, float] = {f"{lot.depot_id}:{lot.lot_code}": 0.0 for lot, _ in ranked_pool}

    active = list(ranked_pool)
    while remaining_target > 0 and active:
        weight_sum = sum(lot.available_units * lot.priority_weight for lot, _ in active)
        if weight_sum <= 0.0:
            break

        # Check if any active depot exceeds its remaining cap at raw exact share
        capped_any = False
        next_active: list[tuple[WarehouseLotSpec, int]] = []
        for lot, shelf_days in active:
            key = f"{lot.depot_id}:{lot.lot_code}"
            cap_left = lot.available_units - allocated[key]
            raw_share = remaining_target * ((lot.available_units * lot.priority_weight) / weight_sum)
            if raw_share >= cap_left:
                allocated[key] += cap_left
                exact_shares[key] += cap_left
                remainders[key] = 0.0
                remaining_target -= cap_left
                capped_any = True
            else:
                next_active.append((lot, shelf_days))

        if capped_any:
            active = next_active
            continue

        # No depot hits its cap -> apply single-pass Largest Remainder Method
        step_floors: list[tuple[str, WarehouseLotSpec, int, float, int, float]] = []
        floor_total = 0
        for lot, shelf_days in active:
            key = f"{lot.depot_id}:{lot.lot_code}"
            share = remaining_target * ((lot.available_units * lot.priority_weight) / weight_sum)
            base_qty = int(math.floor(share))
            frac = share - base_qty
            floor_total += base_qty
            step_floors.append((key, lot, shelf_days, share, base_qty, frac))

        leftover = remaining_target - floor_total
        # Deterministic Largest Remainder ordering: highest fractional part, then depot_id, then lot_code
        step_floors.sort(key=lambda row: (-row[5], row[1].depot_id, row[1].lot_code))

        for idx, (key, _lot, _days, share, base_qty, frac) in enumerate(step_floors):
            bonus = 1 if idx < leftover else 0
            allocated[key] += base_qty + bonus
            exact_shares[key] += share
            remainders[key] = frac

        remaining_target = 0

    lines: list[DepotAllocationLine] = []
    for lot, shelf_days in sorted(ranked_pool, key=lambda item: (item[0].depot_id, item[0].lot_code)):
        key = f"{lot.depot_id}:{lot.lot_code}"
        lines.append(
            DepotAllocationLine(
                depot_id=lot.depot_id,
                lot_code=lot.lot_code,
                region_code=lot.region_code,
                available_units=lot.available_units,
                exact_share=exact_shares[key],
                remainder=remainders[key],
                allocated_units=allocated[key],
                remaining_days=shelf_days,
            )
        )

    total_assigned = sum(line.allocated_units for line in lines)
    if total_assigned != target:
        raise AssertionError(f"配额守恒断言失败: sum={total_assigned} != target={target}")
    return lines, target


def screen_shelf_life(
    lots: Sequence[WarehouseLotSpec],
    eval_timestamp: str,
    min_remaining_shelf_days: int,
) -> tuple[list[tuple[WarehouseLotSpec, int]], list[LotBlockRecord]]:
    """Separate fresh lots from near-expiry or zero-inventory lots."""
    passed: list[tuple[WarehouseLotSpec, int]] = []
    blocked: list[LotBlockRecord] = []

    for lot in lots:
        days_left = compute_remaining_shelf_days(lot.expiry_date, eval_timestamp)
        if lot.available_units <= 0:
            blocked.append(
                LotBlockRecord(
                    depot_id=lot.depot_id,
                    lot_code=lot.lot_code,
                    region_code=lot.region_code,
                    block_code="OUT_OF_STOCK",
                    remaining_days=days_left,
                    reason="可用库存为 0，跳过该仓批",
                )
            )
            continue
        if days_left < min_remaining_shelf_days:
            blocked.append(
                LotBlockRecord(
                    depot_id=lot.depot_id,
                    lot_code=lot.lot_code,
                    region_code=lot.region_code,
                    block_code="NEAR_EXPIRY_BLOCKED",
                    remaining_days=days_left,
                    reason=f"剩余效期 {days_left} 天低于安全阈值 {min_remaining_shelf_days} 天",
                )
            )
            continue
        passed.append((lot, days_left))

    return passed, blocked
