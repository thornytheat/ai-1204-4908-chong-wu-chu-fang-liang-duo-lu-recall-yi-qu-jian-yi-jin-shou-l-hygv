"""Public service facade for M5 warehouse lot screening, conserved allocation,
and concurrency-safe prescription-order lot reservation (占批) with quarantine
lockdown release and idempotent retry semantics.

Adjudicated holding policy (占批口径)
------------------------------------
1. 寻源/空查（``evaluate_and_allocate`` / preview）只做效期 + 疫区筛选与最大余额法
   配额推演，**不写任何占批台账**，因此空查不可能占满近效期批号。
2. 真实处方单入口（``submit_order`` / ``allocate_order``，必须携带
   prescription_id / order_id / idempotency_key）在单个 SQLite ``BEGIN IMMEDIATE``
   事务内重读已占容量、重算分摊，并通过
   ``UPDATE ... WHERE total_units - reserved_units >= ?`` 原子容量守卫逐仓批锁定，
   多诊所并发分配同一仓批绝不会超出实际可用件数。
3. 重试同一张处方单命中 ``warehouse_order_allocations.idempotency_key`` 主键，
   原样返回首次配货清单与占批明细（``idempotent_replay=True``），不重复扣减。
4. 占批可带 TTL；过期 HELD 由分配前清扫或 ``reap_expired_holds`` 释放回可用库存。
5. M4 发布新疫区封控版本时，监听器同步调用 ``release_quarantine_holds``：
   凡路由（发货仓区域 + 目的区域 + 物种 + 蛋白源 + 生效窗）命中新公告的 HELD 占批
   一律置 ``QUARANTINE_CANCELLED`` 并把件数回补 ``reserved_units``，订单级在全部
   占批失效后置 ``QUARANTINE_CANCELLED``；未命中的仓批占批继续有效。
"""

from __future__ import annotations

import datetime as dt
import json
from typing import Any, Sequence

from pet_rx_recall.core.vet_store_db import (
    VetStoreDB,
    canonical_sha256,
    parse_utc_iso,
)
from pet_rx_recall.quarantine_region_gate.contracts import QuarantineEpoch
from pet_rx_recall.quarantine_region_gate.service import QuarantineRegionGateService
from pet_rx_recall.warehouse_lot_guard.contracts import (
    ACTIVE_RESERVATION_STATUSES,
    ORDER_CANCELLED,
    ORDER_CONFIRMED,
    ORDER_HELD,
    ORDER_QUARANTINE_CANCELLED,
    ORDER_UNFULFILLABLE,
    RELEASE_REASON_CLINIC_CANCELLED,
    RELEASE_REASON_HOLD_TTL_EXPIRED,
    RELEASE_REASON_QUARANTINE_LOCKDOWN,
    RESERVATION_CONFIRMED,
    RESERVATION_EXPIRED,
    RESERVATION_HELD,
    RESERVATION_QUARANTINE_CANCELLED,
    RESERVATION_RELEASED,
    IdempotencyConflictError,
    LotBlockRecord,
    LotCapacityExceededError,
    LotReservation,
    OrderAllocationRequest,
    OrderAllocationResult,
    OrderIdentityRequiredError,
    OrderNotFoundError,
    OrderStateConflictError,
    QuarantineHoldReleaseItem,
    QuarantineHoldReleaseReport,
    WarehouseAllocationPlan,
    WarehouseLotSpec,
    make_lot_key,
)
from pet_rx_recall.warehouse_lot_guard.lot_quota_engine import (
    allocate_largest_remainder,
    screen_shelf_life,
)


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _normalize_ts(raw_ts: str) -> str:
    return parse_utc_iso(raw_ts).isoformat().replace("+00:00", "Z")


class WarehouseLotGuardService:
    """Checks depot eligibility against M4 active quarantine epoch and allocates conserved quotas."""

    def __init__(
        self,
        store: VetStoreDB,
        quarantine_service: QuarantineRegionGateService,
        min_remaining_shelf_days: int = 45,
        max_depots_per_order: int = 4,
        hold_ttl_seconds: int = 0,
    ) -> None:
        self._store = store
        self._quarantine = quarantine_service
        self._min_shelf_days = max(0, int(min_remaining_shelf_days))
        self._max_depots = max(1, int(max_depots_per_order))
        # 0 表示占批不过期（由取消/疫区撤单释放）；>0 时 HELD 超过该秒数自动释放。
        self._hold_ttl_seconds = max(0, int(hold_ttl_seconds or 0))
        self._last_release_report: QuarantineHoldReleaseReport | None = None
        # 订阅 M4 版本发布：疫区封控生效 -> 同步撤单并释放占批。
        self._quarantine.add_publish_listener(self._handle_quarantine_published)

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
            hold_ttl_seconds=int(cfg.get("hold_ttl_seconds", 0)),
        )

    @property
    def last_quarantine_release_report(self) -> QuarantineHoldReleaseReport | None:
        """Most recent synchronous quarantine-lockdown release report (listener-captured)."""
        return self._last_release_report

    # ------------------------------------------------------------------ #
    # Preview / sourcing path: no locks, no inventory mutation (空查不占批)
    # ------------------------------------------------------------------ #
    def _screen_and_route(
        self,
        sku_id: str,
        lots: Sequence[WarehouseLotSpec],
        destination_region: str,
        species: str,
        protein_sources: Sequence[str],
        eval_timestamp: str,
        active_epoch: QuarantineEpoch | None = None,
    ) -> tuple[list[tuple[WarehouseLotSpec, int]], list[LotBlockRecord], QuarantineEpoch]:
        epoch = active_epoch if active_epoch is not None else self._quarantine.get_active_epoch()
        fresh_lots, blocked = screen_shelf_life(lots, eval_timestamp, self._min_shelf_days)

        eligible: list[tuple[WarehouseLotSpec, int]] = []
        for lot, days_left in fresh_lots:
            q_decision = self._quarantine.evaluate_route(
                origin_region=lot.region_code,
                destination_region=destination_region,
                species=species,
                protein_sources=protein_sources,
                eval_timestamp=eval_timestamp,
                epoch_override=epoch,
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
        return eligible, blocked, epoch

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
        """Screen lots by shelf life & active M4 quarantine epoch, then allocate conserved quota.

        This is the **preview/寻源** entry: it never reserves stock. Multi-clinic order
        submission must go through :meth:`submit_order` so that lots are atomically held.
        """
        eligible, blocked, active_epoch = self._screen_and_route(
            sku_id=sku_id,
            lots=lots,
            destination_region=destination_region,
            species=species,
            protein_sources=protein_sources,
            eval_timestamp=eval_timestamp,
            active_epoch=epoch_override,
        )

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

    #: Explicit alias making the query/preview semantics discoverable.
    query_allocation = evaluate_and_allocate

    def _persist_allocation(self, run_id: str, plan: WarehouseAllocationPlan) -> None:
        now_iso = _now_iso()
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

    # ------------------------------------------------------------------ #
    # Inventory ledger registration
    # ------------------------------------------------------------------ #
    def register_lot_inventory(
        self,
        sku_id: str,
        lots: Sequence[WarehouseLotSpec],
        *,
        replace_total: bool = False,
    ) -> dict[str, int]:
        """Upsert authoritative on-hand totals for SKU lots.

        First-seen lots are seeded from the supplied snapshot; later snapshots never
        overwrite the persisted total unless ``replace_total=True`` (operator stock sync).
        Active reservations are preserved.
        """
        now_iso = _now_iso()
        inserted = 0
        updated = 0
        with self._store.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            for lot in lots:
                lot_key = lot.lot_key(sku_id)
                if replace_total:
                    cur = conn.execute(
                        """
                        INSERT INTO warehouse_lot_inventory
                            (lot_key, sku_id, depot_id, lot_code, region_code,
                             total_units, reserved_units, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, 0, ?)
                        ON CONFLICT(lot_key) DO UPDATE SET
                            total_units = excluded.total_units,
                            sku_id = excluded.sku_id,
                            depot_id = excluded.depot_id,
                            lot_code = excluded.lot_code,
                            region_code = excluded.region_code,
                            updated_at = excluded.updated_at
                        """,
                        (
                            lot_key,
                            sku_id,
                            lot.depot_id,
                            lot.lot_code,
                            lot.region_code,
                            lot.available_units,
                            now_iso,
                        ),
                    )
                    updated += 1 if cur.rowcount and cur.rowcount > 0 else 0
                else:
                    cur = conn.execute(
                        """
                        INSERT OR IGNORE INTO warehouse_lot_inventory
                            (lot_key, sku_id, depot_id, lot_code, region_code,
                             total_units, reserved_units, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, 0, ?)
                        """,
                        (
                            lot_key,
                            sku_id,
                            lot.depot_id,
                            lot.lot_code,
                            lot.region_code,
                            lot.available_units,
                            now_iso,
                        ),
                    )
                    inserted += int(cur.rowcount or 0)
        return {"inserted": inserted, "updated": updated}

    def inventory_snapshot(self, sku_id: str | None = None) -> list[dict[str, Any]]:
        """Return persisted lot inventory with total / reserved / currently available units."""
        sql = """
            SELECT lot_key, sku_id, depot_id, lot_code, region_code,
                   total_units, reserved_units,
                   (total_units - reserved_units) AS available_units, updated_at
            FROM warehouse_lot_inventory
        """
        params: tuple[Any, ...] = ()
        if sku_id:
            sql += " WHERE sku_id = ?"
            params = (sku_id,)
        sql += " ORDER BY sku_id, depot_id, lot_code"
        with self._store.transaction() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [dict(row) for row in rows]

    # ------------------------------------------------------------------ #
    # Order submission: atomic reservation + idempotent retry
    # ------------------------------------------------------------------ #
    def submit_order(self, request: OrderAllocationRequest) -> OrderAllocationResult:
        """Reserve lot quantities for one real prescription order (the concurrency entry)."""
        return self._allocate_order(request)

    #: Caller-convention aliases for the reserving entry.
    place_order = submit_order
    reserve_order = submit_order

    def allocate_order(
        self,
        *,
        sku_id: str,
        lots: Sequence[WarehouseLotSpec],
        requested_units: int,
        destination_region: str = "CN-310000",
        species: str = "canine",
        protein_sources: Sequence[str] = (),
        eval_timestamp: str = "2026-12-04T08:00:00Z",
        prescription_id: str | None = None,
        order_id: str | None = None,
        clinic_id: str | None = None,
        idempotency_key: str | None = None,
        run_id: str | None = None,
        hold_ttl_seconds: int | None = None,
        confirm: bool = False,
    ) -> OrderAllocationResult:
        request = OrderAllocationRequest(
            sku_id=sku_id,
            lots=tuple(lots),
            requested_units=int(requested_units),
            destination_region=destination_region,
            species=species,
            protein_sources=tuple(protein_sources),
            eval_timestamp=eval_timestamp,
            prescription_id=prescription_id,
            order_id=order_id,
            clinic_id=clinic_id,
            idempotency_key=idempotency_key,
            run_id=run_id,
            hold_ttl_seconds=hold_ttl_seconds,
            confirm=confirm,
        )
        return self._allocate_order(request)

    def _allocate_order(self, request: OrderAllocationRequest) -> OrderAllocationResult:
        idem_key = request.resolved_idempotency_key
        if not idem_key:
            raise OrderIdentityRequiredError(
                "正式处方下单必须提供 prescription_id / order_id / idempotency_key；"
                "寻源空查请调用 evaluate_and_allocate（预览不占批）"
            )

        now_dt = dt.datetime.now(dt.timezone.utc)
        now_iso = now_dt.isoformat().replace("+00:00", "Z")
        ttl = request.hold_ttl_seconds
        if ttl is None:
            ttl = self._hold_ttl_seconds
        expires_at: str | None = None
        if ttl and ttl > 0:
            expires_at = (now_dt + dt.timedelta(seconds=int(ttl))).isoformat().replace(
                "+00:00", "Z"
            )

        fingerprint = canonical_sha256(request.fingerprint_payload())

        # 筛选与疫区裁决在写事务外完成（纯读计算）；容量以事务内重读的台账为准。
        eligible, blocked, active_epoch = self._screen_and_route(
            sku_id=request.sku_id,
            lots=request.lots,
            destination_region=request.destination_region,
            species=request.species,
            protein_sources=request.protein_sources,
            eval_timestamp=request.eval_timestamp,
        )

        with self._store.transaction() as conn:
            # 立即获取写锁：多线程/多连接并发下单在此串行化，保证 read-capacity -> allocate -> guard 原子。
            conn.execute("BEGIN IMMEDIATE")

            existing = conn.execute(
                "SELECT * FROM warehouse_order_allocations WHERE idempotency_key = ?",
                (idem_key,),
            ).fetchone()
            if existing is not None:
                if str(existing["request_fingerprint"]) != fingerprint:
                    raise IdempotencyConflictError(
                        f"幂等键 {idem_key} 已用于不同的处方单请求，拒绝以同键重复扣减"
                    )
                rows = conn.execute(
                    """
                    SELECT * FROM warehouse_lot_reservations
                    WHERE idempotency_key = ?
                    ORDER BY depot_id, lot_code, reservation_id
                    """,
                    (idem_key,),
                ).fetchall()
                return OrderAllocationResult.from_persisted(
                    existing, rows, idempotent_replay=True
                )

            self._reap_expired_locked(conn, now_iso)
            self._ensure_inventory_locked(conn, request.sku_id, request.lots, now_iso)

            capacity_rows = conn.execute(
                """
                SELECT lot_key, total_units, reserved_units
                FROM warehouse_lot_inventory WHERE sku_id = ?
                """,
                (request.sku_id,),
            ).fetchall()
            capacity_map = {
                str(row["lot_key"]): (int(row["total_units"]), int(row["reserved_units"]))
                for row in capacity_rows
            }

            # 用台账剩余容量替换静态快照余量后再做最大余额法分摊。
            capacity_eligible: list[tuple[WarehouseLotSpec, int]] = []
            for lot, days_left in eligible:
                lot_key = lot.lot_key(request.sku_id)
                total_units, reserved_units = capacity_map.get(
                    lot_key, (lot.available_units, 0)
                )
                remaining_capacity = max(0, total_units - reserved_units)
                if remaining_capacity <= 0:
                    blocked.append(
                        LotBlockRecord(
                            depot_id=lot.depot_id,
                            lot_code=lot.lot_code,
                            region_code=lot.region_code,
                            block_code="LOT_CAPACITY_EXHAUSTED",
                            remaining_days=days_left,
                            reason=(
                                f"仓批 {lot.depot_id}/{lot.lot_code} 实际可用容量已被其他处方单占满"
                                f"（total={total_units}, reserved={reserved_units}）"
                            ),
                        )
                    )
                    continue
                capacity_eligible.append(
                    (self._with_available(lot, remaining_capacity), days_left)
                )

            lines, target = allocate_largest_remainder(
                eligible_lots=capacity_eligible,
                requested_units=request.requested_units,
                max_depots=self._max_depots,
            )
            allocated_total = sum(line.allocated_units for line in lines)
            shortfall = max(0, request.requested_units - allocated_total)
            order_status = (
                ORDER_CONFIRMED
                if request.confirm and allocated_total > 0
                else (ORDER_HELD if allocated_total > 0 else ORDER_UNFULFILLABLE)
            )

            plan = WarehouseAllocationPlan(
                sku_id=request.sku_id,
                quarantine_epoch_id=active_epoch.epoch_id,
                quarantine_epoch_hash=active_epoch.content_hash,
                requested_units=request.requested_units,
                target_allocatable_units=target,
                allocated_total=allocated_total,
                conserved=allocated_total == target,
                fulfillable=allocated_total > 0,
                allocations=tuple(lines),
                blocked_lots=tuple(blocked),
            )
            plan_json = json.dumps(plan.to_dict(), ensure_ascii=False)
            route_json = json.dumps(
                {
                    "destination_region": request.destination_region,
                    "species": request.species,
                    "protein_sources": list(request.protein_sources),
                },
                ensure_ascii=False,
            )

            # 先落订单主行（ reservations 外键依赖），再逐仓批做原子容量守卫与占批写入。
            conn.execute(
                """
                INSERT INTO warehouse_order_allocations (
                    idempotency_key, order_id, prescription_id, clinic_id, sku_id, status,
                    requested_units, allocated_total, shortfall_units, request_fingerprint,
                    plan_json, route_json, quarantine_epoch_id, quarantine_epoch_hash,
                    eval_timestamp, hold_expires_at, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    idem_key,
                    request.order_id,
                    request.prescription_id,
                    request.clinic_id,
                    request.sku_id,
                    order_status,
                    request.requested_units,
                    allocated_total,
                    shortfall,
                    fingerprint,
                    plan_json,
                    route_json,
                    active_epoch.epoch_id,
                    active_epoch.content_hash,
                    request.eval_timestamp,
                    expires_at,
                    now_iso,
                    now_iso,
                ),
            )

            reservations: list[LotReservation] = []
            for line in lines:
                if line.allocated_units <= 0:
                    continue
                lot_key = make_lot_key(request.sku_id, line.depot_id, line.lot_code)
                guard = conn.execute(
                    """
                    UPDATE warehouse_lot_inventory
                       SET reserved_units = reserved_units + ?, updated_at = ?
                     WHERE lot_key = ?
                       AND total_units - reserved_units >= ?
                    """,
                    (line.allocated_units, now_iso, lot_key, line.allocated_units),
                )
                if guard.rowcount != 1:
                    # 并发守卫兜底：任何情况下都不允许把同一仓批分到超出实际可用件数。
                    raise LotCapacityExceededError(
                        f"仓批 {line.depot_id}/{line.lot_code} 容量守卫拒绝锁定 "
                        f"{line.allocated_units} 件（并发竞争后实际余量不足）"
                    )

                reservation_id = "RSV-" + canonical_sha256(
                    {"idempotency_key": idem_key, "lot_key": lot_key}
                )[:24]
                reservation_status = (
                    RESERVATION_CONFIRMED if request.confirm else RESERVATION_HELD
                )
                conn.execute(
                    """
                    INSERT INTO warehouse_lot_reservations (
                        reservation_id, idempotency_key, order_id, prescription_id, clinic_id,
                        lot_key, sku_id, depot_id, lot_code, region_code, units, status,
                        quarantine_epoch_id, created_at, expires_at,
                        released_at, release_reason
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)
                    """,
                    (
                        reservation_id,
                        idem_key,
                        request.order_id,
                        request.prescription_id,
                        request.clinic_id,
                        lot_key,
                        request.sku_id,
                        line.depot_id,
                        line.lot_code,
                        line.region_code,
                        line.allocated_units,
                        reservation_status,
                        active_epoch.epoch_id,
                        now_iso,
                        expires_at,
                    ),
                )
                reservations.append(
                    LotReservation(
                        reservation_id=reservation_id,
                        idempotency_key=idem_key,
                        lot_key=lot_key,
                        sku_id=request.sku_id,
                        depot_id=line.depot_id,
                        lot_code=line.lot_code,
                        region_code=line.region_code,
                        units=line.allocated_units,
                        status=reservation_status,
                        quarantine_epoch_id=active_epoch.epoch_id,
                        created_at=now_iso,
                        order_id=request.order_id,
                        prescription_id=request.prescription_id,
                        clinic_id=request.clinic_id,
                        expires_at=expires_at,
                    )
                )

            # 兼容 M5 既有 plan 台账读取面（run_id 用幂等键，重试不会走到这里）。
            legacy_id = canonical_sha256(
                {
                    "run_id": request.run_id or f"order:{idem_key}",
                    "sku_id": request.sku_id,
                    "epoch": active_epoch.content_hash,
                }
            )[:20]
            conn.execute(
                """
                INSERT OR REPLACE INTO warehouse_lot_allocations (
                    allocation_id, run_id, sku_id, quarantine_epoch_id,
                    requested_units, allocated_units, plan_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    legacy_id,
                    request.run_id or f"order:{idem_key}",
                    request.sku_id,
                    active_epoch.epoch_id,
                    request.requested_units,
                    allocated_total,
                    plan_json,
                    now_iso,
                ),
            )

            return OrderAllocationResult(
                idempotency_key=idem_key,
                status=order_status,
                idempotent_replay=False,
                plan=plan,
                reservations=tuple(reservations),
                shortfall_units=shortfall,
                request_fingerprint=fingerprint,
                created_at=now_iso,
                updated_at=now_iso,
                order_id=request.order_id,
                prescription_id=request.prescription_id,
                clinic_id=request.clinic_id,
                hold_expires_at=expires_at,
            )

    @staticmethod
    def _with_available(lot: WarehouseLotSpec, available_units: int) -> WarehouseLotSpec:
        return WarehouseLotSpec(
            depot_id=lot.depot_id,
            region_code=lot.region_code,
            lot_code=lot.lot_code,
            available_units=available_units,
            expiry_date=lot.expiry_date,
            priority_weight=lot.priority_weight,
        )

    def _ensure_inventory_locked(
        self,
        conn: Any,
        sku_id: str,
        lots: Sequence[WarehouseLotSpec],
        now_iso: str,
    ) -> None:
        for lot in lots:
            conn.execute(
                """
                INSERT OR IGNORE INTO warehouse_lot_inventory (
                    lot_key, sku_id, depot_id, lot_code, region_code,
                    total_units, reserved_units, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, 0, ?)
                """,
                (
                    lot.lot_key(sku_id),
                    sku_id,
                    lot.depot_id,
                    lot.lot_code,
                    lot.region_code,
                    lot.available_units,
                    now_iso,
                ),
            )

    # ------------------------------------------------------------------ #
    # Order lookup / lifecycle transitions
    # ------------------------------------------------------------------ #
    def _find_order_row(self, conn: Any, key: str) -> Any:
        return conn.execute(
            """
            SELECT * FROM warehouse_order_allocations
            WHERE idempotency_key = ? OR order_id = ? OR prescription_id = ?
            ORDER BY CASE
                WHEN idempotency_key = ? THEN 0
                WHEN prescription_id = ? THEN 1
                ELSE 2
            END
            LIMIT 1
            """,
            (key, key, key, key, key),
        ).fetchone()

    def get_order_allocation(self, key: str) -> OrderAllocationResult | None:
        """Load a persisted prescription order manifest by idempotency/order/prescription key."""
        with self._store.transaction() as conn:
            row = self._find_order_row(conn, key)
            if row is None:
                return None
            rows = conn.execute(
                """
                SELECT * FROM warehouse_lot_reservations
                WHERE idempotency_key = ?
                ORDER BY depot_id, lot_code, reservation_id
                """,
                (str(row["idempotency_key"]),),
            ).fetchall()
            return OrderAllocationResult.from_persisted(row, rows, idempotent_replay=True)

    def list_orders(
        self, status: str | None = None, limit: int = 50
    ) -> list[dict[str, Any]]:
        with self._store.transaction() as conn:
            if status:
                rows = conn.execute(
                    """
                    SELECT * FROM warehouse_order_allocations
                    WHERE status = ? ORDER BY created_at DESC LIMIT ?
                    """,
                    (status, max(1, min(int(limit), 500))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM warehouse_order_allocations ORDER BY created_at DESC LIMIT ?",
                    (max(1, min(int(limit), 500)),),
                ).fetchall()
        return [
            {
                "idempotency_key": str(r["idempotency_key"]),
                "order_id": r["order_id"],
                "prescription_id": r["prescription_id"],
                "clinic_id": r["clinic_id"],
                "sku_id": r["sku_id"],
                "status": r["status"],
                "requested_units": r["requested_units"],
                "allocated_total": r["allocated_total"],
                "shortfall_units": r["shortfall_units"],
                "quarantine_epoch_id": r["quarantine_epoch_id"],
                "hold_expires_at": r["hold_expires_at"],
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]

    def list_reservations(
        self,
        status: str | None = None,
        order_key: str | None = None,
        lot_key: str | None = None,
    ) -> list[dict[str, Any]]:
        sql = "SELECT * FROM warehouse_lot_reservations WHERE 1=1"
        params: list[Any] = []
        if status:
            sql += " AND status = ?"
            params.append(status)
        if order_key:
            sql += (
                " AND (idempotency_key = ? OR order_id = ? OR prescription_id = ?)"
            )
            params.extend([order_key, order_key, order_key])
        if lot_key:
            sql += " AND lot_key = ?"
            params.append(lot_key)
        sql += " ORDER BY created_at DESC, reservation_id"
        with self._store.transaction() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [LotReservation.from_row(row).to_dict() for row in rows]

    def confirm_order(self, key: str) -> OrderAllocationResult:
        """Mark all still-HELD lot lines of a prescription order as confirmed (outbound)."""
        now_iso = _now_iso()
        with self._store.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._find_order_row(conn, key)
            if row is None:
                raise OrderNotFoundError(f"未找到处方单: {key}")
            idem_key = str(row["idempotency_key"])
            current_status = str(row["status"])
            if current_status in (ORDER_QUARANTINE_CANCELLED, ORDER_CANCELLED, ORDER_UNFULFILLABLE):
                raise OrderStateConflictError(
                    f"处方单 {key} 当前状态 {current_status}，不能确认出库"
                )
            conn.execute(
                """
                UPDATE warehouse_lot_reservations SET status = ?
                WHERE idempotency_key = ? AND status = ?
                """,
                (RESERVATION_CONFIRMED, idem_key, RESERVATION_HELD),
            )
            conn.execute(
                "UPDATE warehouse_order_allocations SET status = ?, updated_at = ? WHERE idempotency_key = ?",
                (ORDER_CONFIRMED, now_iso, idem_key),
            )
            rows = conn.execute(
                "SELECT * FROM warehouse_lot_reservations WHERE idempotency_key = ? ORDER BY depot_id, lot_code",
                (idem_key,),
            ).fetchall()
            return OrderAllocationResult.from_persisted(
                conn.execute(
                    "SELECT * FROM warehouse_order_allocations WHERE idempotency_key = ?",
                    (idem_key,),
                ).fetchone(),
                rows,
                idempotent_replay=True,
            )

    def cancel_order(
        self, key: str, reason: str = RELEASE_REASON_CLINIC_CANCELLED
    ) -> OrderAllocationResult:
        """Release all HELD lot lines of an order back to available inventory."""
        now_iso = _now_iso()
        with self._store.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = self._find_order_row(conn, key)
            if row is None:
                raise OrderNotFoundError(f"未找到处方单: {key}")
            idem_key = str(row["idempotency_key"])
            current_status = str(row["status"])
            if current_status == ORDER_CONFIRMED:
                raise OrderStateConflictError(
                    f"处方单 {key} 已确认出库（CONFIRMED），不能直接取消占批，请走退货/冲正流程"
                )
            if current_status in (ORDER_CANCELLED, ORDER_QUARANTINE_CANCELLED):
                rows = conn.execute(
                    "SELECT * FROM warehouse_lot_reservations WHERE idempotency_key = ? ORDER BY depot_id, lot_code",
                    (idem_key,),
                ).fetchall()
                return OrderAllocationResult.from_persisted(row, rows, idempotent_replay=True)

            held_rows = conn.execute(
                "SELECT reservation_id, lot_key, units FROM warehouse_lot_reservations "
                "WHERE idempotency_key = ? AND status = ?",
                (idem_key, RESERVATION_HELD),
            ).fetchall()
            for held in held_rows:
                conn.execute(
                    """
                    UPDATE warehouse_lot_reservations
                       SET status = ?, released_at = ?, release_reason = ?
                     WHERE reservation_id = ?
                    """,
                    (
                        RESERVATION_RELEASED,
                        now_iso,
                        reason,
                        str(held["reservation_id"]),
                    ),
                )
                conn.execute(
                    """
                    UPDATE warehouse_lot_inventory
                       SET reserved_units = MAX(0, reserved_units - ?), updated_at = ?
                     WHERE lot_key = ?
                    """,
                    (int(held["units"]), now_iso, str(held["lot_key"])),
                )
            conn.execute(
                "UPDATE warehouse_order_allocations SET status = ?, updated_at = ? WHERE idempotency_key = ?",
                (ORDER_CANCELLED, now_iso, idem_key),
            )
            rows = conn.execute(
                "SELECT * FROM warehouse_lot_reservations WHERE idempotency_key = ? ORDER BY depot_id, lot_code",
                (idem_key,),
            ).fetchall()
            fresh_row = conn.execute(
                "SELECT * FROM warehouse_order_allocations WHERE idempotency_key = ?",
                (idem_key,),
            ).fetchone()
            return OrderAllocationResult.from_persisted(fresh_row, rows, idempotent_replay=True)

    # ------------------------------------------------------------------ #
    # TTL reaping
    # ------------------------------------------------------------------ #
    def _reap_expired_locked(self, conn: Any, now_iso: str) -> int:
        candidates = conn.execute(
            """
            SELECT reservation_id, lot_key, units, expires_at
            FROM warehouse_lot_reservations
            WHERE status = ? AND expires_at IS NOT NULL
            """,
            (RESERVATION_HELD,),
        ).fetchall()
        now_dt = parse_utc_iso(now_iso)
        reaped = 0
        for row in candidates:
            if parse_utc_iso(str(row["expires_at"])) > now_dt:
                continue
            conn.execute(
                """
                UPDATE warehouse_lot_reservations
                   SET status = ?, released_at = ?, release_reason = ?
                 WHERE reservation_id = ?
                """,
                (
                    RESERVATION_EXPIRED,
                    now_iso,
                    RELEASE_REASON_HOLD_TTL_EXPIRED,
                    str(row["reservation_id"]),
                ),
            )
            conn.execute(
                """
                UPDATE warehouse_lot_inventory
                   SET reserved_units = MAX(0, reserved_units - ?), updated_at = ?
                 WHERE lot_key = ?
                """,
                (int(row["units"]), now_iso, str(row["lot_key"])),
            )
            reaped += 1
        return reaped

    def reap_expired_holds(self, now_timestamp: str | None = None) -> dict[str, int]:
        """Release HELD reservations whose TTL has elapsed; return reaped counts."""
        now_iso = _normalize_ts(now_timestamp) if now_timestamp else _now_iso()
        with self._store.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            reaped = self._reap_expired_locked(conn, now_iso)
            units_row = conn.execute(
                """
                SELECT COALESCE(SUM(units), 0) AS u FROM warehouse_lot_reservations
                WHERE status = ? AND release_reason = ? AND released_at = ?
                """,
                (RESERVATION_EXPIRED, RELEASE_REASON_HOLD_TTL_EXPIRED, now_iso),
            ).fetchone()
        return {"reaped_reservations": reaped, "released_units": int(units_row["u"])}

    # ------------------------------------------------------------------ #
    # Epidemic lockdown synchronous cancellation + release
    # ------------------------------------------------------------------ #
    def _handle_quarantine_published(self, epoch: QuarantineEpoch) -> None:
        self.release_quarantine_holds(epoch=epoch)

    def release_quarantine_holds(
        self,
        epoch: QuarantineEpoch | None = None,
        eval_timestamp: str | None = None,
    ) -> QuarantineHoldReleaseReport:
        """Invalidate HELD quotas routed through newly blocked epidemic regions and release stock.

        Synchronous and idempotent: only currently ``HELD`` lines are considered; lines
        already released/confirmed/cancelled are untouched. The report is also captured as
        ``last_quarantine_release_report`` for the HTTP publish response.
        """
        active_epoch = epoch if epoch is not None else self._quarantine.get_active_epoch()
        eval_ts = (
            _normalize_ts(eval_timestamp)
            if eval_timestamp
            else (_normalize_ts(active_epoch.published_at) if active_epoch.published_at else _now_iso())
        )
        now_iso = _now_iso()

        items: list[QuarantineHoldReleaseItem] = []
        cancelled_idems: set[str] = set()
        scanned = 0
        released_units = 0

        with self._store.transaction() as conn:
            conn.execute("BEGIN IMMEDIATE")
            # 先清扫过期占批，避免过期件仍被计入占用并参与撤单判定。
            self._reap_expired_locked(conn, now_iso)

            held_rows = conn.execute(
                """
                SELECT r.reservation_id, r.idempotency_key, r.order_id, r.lot_key,
                       r.depot_id, r.lot_code, r.region_code, r.units,
                       o.route_json
                FROM warehouse_lot_reservations r
                JOIN warehouse_order_allocations o
                  ON o.idempotency_key = r.idempotency_key
                WHERE r.status = ?
                ORDER BY r.idempotency_key, r.reservation_id
                """,
                (RESERVATION_HELD,),
            ).fetchall()
            scanned = len(held_rows)

            for row in held_rows:
                route = json.loads(str(row["route_json"]))
                decision = self._quarantine.evaluate_route(
                    origin_region=str(row["region_code"]),
                    destination_region=str(route.get("destination_region", "CN-310000")),
                    species=str(route.get("species", "canine")),
                    protein_sources=list(route.get("protein_sources", [])),
                    eval_timestamp=eval_ts,
                    epoch_override=active_epoch,
                )
                if not decision.blocked:
                    continue

                reason = (
                    f"{RELEASE_REASON_QUARANTINE_LOCKDOWN}: "
                    f"{','.join(decision.triggered_notices)} {decision.reason}"
                )
                conn.execute(
                    """
                    UPDATE warehouse_lot_reservations
                       SET status = ?, released_at = ?, release_reason = ?
                     WHERE reservation_id = ? AND status = ?
                    """,
                    (
                        RESERVATION_QUARANTINE_CANCELLED,
                        now_iso,
                        reason,
                        str(row["reservation_id"]),
                        RESERVATION_HELD,
                    ),
                )
                conn.execute(
                    """
                    UPDATE warehouse_lot_inventory
                       SET reserved_units = MAX(0, reserved_units - ?), updated_at = ?
                     WHERE lot_key = ?
                    """,
                    (int(row["units"]), now_iso, str(row["lot_key"])),
                )
                items.append(
                    QuarantineHoldReleaseItem(
                        reservation_id=str(row["reservation_id"]),
                        idempotency_key=str(row["idempotency_key"]),
                        order_id=row["order_id"],
                        depot_id=str(row["depot_id"]),
                        lot_code=str(row["lot_code"]),
                        region_code=str(row["region_code"]),
                        units=int(row["units"]),
                        triggered_notices=tuple(decision.triggered_notices),
                        reason=decision.reason,
                    )
                )
                released_units += int(row["units"])
                cancelled_idems.add(str(row["idempotency_key"]))

            cancelled_order_ids: list[str] = []
            for idem_key in sorted(cancelled_idems):
                remaining = conn.execute(
                    "SELECT COUNT(*) AS c FROM warehouse_lot_reservations "
                    "WHERE idempotency_key = ? AND status = ?",
                    (idem_key, RESERVATION_HELD),
                ).fetchone()["c"]
                if int(remaining) == 0:
                    conn.execute(
                        "UPDATE warehouse_order_allocations SET status = ?, updated_at = ? "
                        "WHERE idempotency_key = ?",
                        (ORDER_QUARANTINE_CANCELLED, now_iso, idem_key),
                    )
                    cancelled_order_ids.append(idem_key)
                else:
                    # 部分仓批命中撤单、其余仓批仍可履约：订单保持 HELD，清单以最新占批为准。
                    conn.execute(
                        "UPDATE warehouse_order_allocations SET updated_at = ? WHERE idempotency_key = ?",
                        (now_iso, idem_key),
                    )

        report = QuarantineHoldReleaseReport(
            epoch_id=active_epoch.epoch_id,
            epoch_hash=active_epoch.content_hash,
            eval_timestamp=eval_ts,
            scanned_held_reservations=scanned,
            released_reservation_count=len(items),
            released_units=released_units,
            cancelled_order_ids=tuple(cancelled_order_ids),
            items=tuple(items),
        )
        self._last_release_report = report
        return report


# Additional caller-convention aliases for the atomic reserving entry.
WarehouseLotGuardService.reserve_lots = WarehouseLotGuardService.allocate_order
WarehouseLotGuardService.lock_lots = WarehouseLotGuardService.allocate_order
WarehouseLotGuardService.allocate = WarehouseLotGuardService.allocate_order
