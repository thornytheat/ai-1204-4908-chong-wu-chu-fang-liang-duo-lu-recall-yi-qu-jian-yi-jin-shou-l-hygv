"""Concurrency and adjudication tests for M5 prescription-order lot reservation.

Covers the task's hard invariants:
* 寻源空查（preview）不锁定仓批，避免空查占满近效期批号；
* 多诊所并发分配同一仓批绝不超出实际可用件数（内存库 + 文件 WAL 库双形态）；
* 重试同一张处方单幂等，不重复扣减仓批（含并发同键重试）；
* 疫区封控新版本生效后，已占配额同步失效并释放回可用库存（含部分命中）；
* 占批 TTL 清扫、确认/取消生命周期与 HTTP 入口/真实 ThreadingHTTPServer 并发。
"""

from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from pet_rx_recall.api import PetRxRuntime, create_http_server, dispatch
from pet_rx_recall.core.vet_store_db import VetStoreDB
from pet_rx_recall.quarantine_region_gate.contracts import QuarantineRestriction
from pet_rx_recall.quarantine_region_gate.service import QuarantineRegionGateService
from pet_rx_recall.warehouse_lot_guard.contracts import (
    ORDER_QUARANTINE_CANCELLED,
    RESERVATION_HELD,
    RESERVATION_QUARANTINE_CANCELLED,
    OrderIdentityRequiredError,
    OrderStateConflictError,
    WarehouseLotSpec,
)
from pet_rx_recall.warehouse_lot_guard.service import WarehouseLotGuardService

DATA_DIR = Path(__file__).resolve().parents[1] / "sample_data"

EVAL_TS = "2026-12-04T08:00:00Z"


def _load_v2_epoch() -> dict:
    with (DATA_DIR / "quarantine_restrictions.json").open("r", encoding="utf-8") as handle:
        return json.load(handle)["updated_epoch"]


class ReservationTestBase(unittest.TestCase):
    def build_services(self, db_path: str | Path = ":memory:") -> tuple[VetStoreDB, QuarantineRegionGateService, WarehouseLotGuardService]:
        store = VetStoreDB(db_path)
        quarantine_svc = QuarantineRegionGateService(store=store)
        warehouse_svc = WarehouseLotGuardService(
            store=store,
            quarantine_service=quarantine_svc,
            min_remaining_shelf_days=45,
            max_depots_per_order=4,
        )
        return store, quarantine_svc, warehouse_svc

    def publish_epoch_dict(self, q_svc: QuarantineRegionGateService, block: dict) -> None:
        q_svc.publish_epoch(
            epoch_id=str(block["epoch_id"]),
            region_hierarchy=dict(block.get("region_hierarchy", {})),
            restrictions=[QuarantineRestriction.from_dict(item) for item in block.get("restrictions", [])],
            published_at=block.get("published_at"),
        )


class TestPreviewNeverHolds(ReservationTestBase):
    def test_preview_queries_create_no_reservations_or_inventory(self) -> None:
        store, q_svc, w_svc = self.build_services()
        try:
            q_svc.load_epoch_from_file(DATA_DIR / "quarantine_restrictions.json", section="initial_epoch")
            lots = [
                WarehouseLotSpec("WH-GZ-02", "CN-440100", "LOT-GZ", 10, "2027-04-20", 1.1),
                WarehouseLotSpec("WH-SH-01", "CN-310000", "LOT-SH", 10, "2027-06-15", 1.4),
            ]
            # 大量“空查”寻源推演：即使反复请求近效期/高权重批号，也不得产生任何占批。
            for i in range(50):
                plan = w_svc.evaluate_and_allocate(
                    sku_id="RX-PREVIEW",
                    lots=lots,
                    destination_region="CN-310000",
                    species="canine",
                    protein_sources=["poultry_hydrolysate"],
                    requested_units=6,
                    eval_timestamp=EVAL_TS,
                    run_id=f"preview-{i}",
                )
                self.assertTrue(plan.conserved)
            self.assertEqual(w_svc.inventory_snapshot(), [])
            self.assertEqual(w_svc.list_reservations(), [])
            self.assertEqual(w_svc.list_orders(), [])
        finally:
            store.close()

    def test_http_allocate_without_identity_remains_preview_shape(self) -> None:
        runtime = PetRxRuntime.bootstrap(db_path=":memory:")
        try:
            payload = {
                "sku_id": "RX-CAN-RENAL-01",
                "requested_units": 10,
                "lots": [
                    {"depot_id": "WH-SH-01", "region_code": "CN-310000", "lot_code": "LOT-1",
                     "available_units": 20, "expiry_date": "2027-09-01", "priority_weight": 1.0}
                ],
                "protein_sources": ["poultry_hydrolysate"],
            }
            code, body = dispatch("POST", "/api/warehouse/allocate", payload, runtime=runtime)
            self.assertEqual(code, 200)
            self.assertTrue(body["conserved"])
            self.assertEqual(body["allocated_total"], 10)
            self.assertNotIn("reservations", body)
            self.assertEqual(runtime.warehouse_svc.list_reservations(), [])

            # 显式 intent=order 但缺少处方身份 -> 400，且不产生占批。
            bad = dict(payload, intent="order")
            code2, body2 = dispatch("POST", "/api/warehouse/allocate", bad, runtime=runtime)
            self.assertEqual(code2, 400)
            self.assertEqual(body2["error"], "ORDER_IDENTITY_REQUIRED")
            self.assertEqual(runtime.warehouse_svc.list_reservations(), [])
        finally:
            runtime.close()


class TestConcurrentLotCapacity(ReservationTestBase):
    def _concurrent_orders(self, w_svc: WarehouseLotGuardService, db_label: str) -> None:
        lot = [WarehouseLotSpec("WH-LOCK", "CN-310000", "LOT-LOCK", 100, "2027-08-01", 1.0)]
        n_clinics = 20
        qty = 5
        barrier = threading.Barrier(n_clinics)

        def place(idx: int) -> dict:
            barrier.wait()
            result = w_svc.allocate_order(
                sku_id=f"RX-CONC-{db_label}",
                lots=lot,
                requested_units=qty,
                destination_region="CN-310000",
                species="canine",
                protein_sources=["egg_powder"],
                eval_timestamp=EVAL_TS,
                prescription_id=f"RX-{db_label}-{idx:03d}",
                clinic_id=f"CLINIC-{idx % 4}",
            )
            return {"idx": idx, "status": result.status, "qty": result.allocated_total,
                    "replay": result.idempotent_replay}

        with ThreadPoolExecutor(max_workers=n_clinics) as pool:
            outcomes = list(pool.map(place, range(n_clinics)))

        # 需求总量 100 == 仓批实际 100：所有处方单均应足额锁定 5 件。
        self.assertEqual(sum(o["qty"] for o in outcomes), 100)
        self.assertTrue(all(o["qty"] == qty for o in outcomes), outcomes)
        self.assertTrue(all(o["status"] == RESERVATION_HELD for o in outcomes))
        self.assertTrue(all(not o["replay"] for o in outcomes))

        rows = w_svc.list_reservations(lot_key=f"RX-CONC-{db_label}::WH-LOCK::LOT-LOCK",
                                       status=RESERVATION_HELD)
        self.assertEqual(sum(int(r["units"]) for r in rows), 100)
        inventory = [i for i in w_svc.inventory_snapshot(f"RX-CONC-{db_label}")]
        self.assertEqual(len(inventory), 1)
        self.assertEqual(inventory[0]["total_units"], 100)
        self.assertEqual(inventory[0]["reserved_units"], 100)
        self.assertEqual(inventory[0]["available_units"], 0)

    def test_memory_store_concurrent_orders_never_oversell(self) -> None:
        store, _q, w_svc = self.build_services(":memory:")
        try:
            self._concurrent_orders(w_svc, "mem")
        finally:
            store.close()

    def test_file_wal_store_concurrent_orders_never_oversell(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "concurrency.sqlite3"
            store, _q, w_svc = self.build_services(db_file)
            try:
                self.assertEqual(store.journal_mode(), "wal")
                self._concurrent_orders(w_svc, "file")
            finally:
                store.close()

    def test_oversubscription_leaves_exact_available_and_zero_holds_for_losers(self) -> None:
        store, _q, w_svc = self.build_services(":memory:")
        try:
            lot = [WarehouseLotSpec("WH-LOCK", "CN-310000", "LOT-TIGHT", 10, "2027-08-01", 1.0)]
            n = 10
            barrier = threading.Barrier(n)

            def place(idx: int):
                barrier.wait()
                return w_svc.allocate_order(
                    sku_id="RX-TIGHT", lots=lot, requested_units=2,
                    destination_region="CN-310000", species="canine",
                    protein_sources=["egg_powder"], eval_timestamp=EVAL_TS,
                    prescription_id=f"RX-TIGHT-{idx:02d}",
                )

            with ThreadPoolExecutor(max_workers=n) as pool:
                results = list(pool.map(place, range(n)))
            held_total = sum(r.allocated_total for r in results)
            self.assertEqual(held_total, 10)  # 实际可用 10，绝不超分
            winners = [r for r in results if r.allocated_total > 0]
            losers = [r for r in results if r.allocated_total == 0]
            self.assertEqual(sum(r.allocated_total for r in winners), 10)
            self.assertTrue(all(r.status == "UNFULFILLABLE" for r in losers))
            rows = w_svc.list_reservations(lot_key="RX-TIGHT::WH-LOCK::LOT-TIGHT")
            self.assertEqual(sum(r["units"] for r in rows if r["status"] == RESERVATION_HELD), 10)
        finally:
            store.close()


class TestPrescriptionIdempotency(unittest.TestCase):
    def setUp(self) -> None:
        self.store = VetStoreDB(":memory:")
        self.q_svc = QuarantineRegionGateService(store=self.store)
        self.w_svc = WarehouseLotGuardService(
            store=self.store, quarantine_service=self.q_svc,
            min_remaining_shelf_days=45, max_depots_per_order=4,
        )
        self.lots = [
            WarehouseLotSpec("WH-SH-01", "CN-310000", "LOT-SH", 30, "2027-09-01", 1.0),
            WarehouseLotSpec("WH-GZ-02", "CN-440100", "LOT-GZ", 30, "2027-09-01", 1.0),
        ]

    def tearDown(self) -> None:
        self.store.close()

    def _place(self, pid: str = "RX-DUP-1"):
        return self.w_svc.allocate_order(
            sku_id="RX-IDEM", lots=self.lots, requested_units=7,
            destination_region="CN-310000", species="canine",
            protein_sources=["poultry_hydrolysate"], eval_timestamp=EVAL_TS,
            prescription_id=pid, clinic_id="CLINIC-9",
        )

    def test_sequential_retry_returns_same_manifest_without_double_deduction(self) -> None:
        first = self._place()
        self.assertFalse(first.idempotent_replay)
        first_ids = [r.reservation_id for r in first.reservations]
        second = self._place()
        self.assertTrue(second.idempotent_replay)
        self.assertEqual([r.reservation_id for r in second.reservations], first_ids)
        self.assertEqual(second.allocated_total, first.allocated_total)
        # 订单主行只有一条，占批明细件数不变。
        self.assertEqual(len(self.w_svc.list_orders()), 1)
        rows = self.w_svc.list_reservations(order_key="RX-DUP-1")
        self.assertEqual(sum(r["units"] for r in rows), first.allocated_total)
        inventory = {i["lot_code"]: i for i in self.w_svc.inventory_snapshot("RX-IDEM")}
        self.assertEqual(sum(i["reserved_units"] for i in inventory.values()),
                         first.allocated_total)

    def test_concurrent_same_prescription_retries_deduct_exactly_once(self) -> None:
        n = 12
        barrier = threading.Barrier(n)

        def retry(_idx: int) -> bool:
            barrier.wait()
            return self._place().idempotent_replay

        with ThreadPoolExecutor(max_workers=n) as pool:
            replays = list(pool.map(retry, range(n)))
        self.assertEqual(replays.count(False), 1)
        self.assertEqual(replays.count(True), n - 1)
        self.assertEqual(len(self.w_svc.list_orders()), 1)
        rows = self.w_svc.list_reservations(order_key="RX-DUP-1")
        self.assertEqual(sum(r["units"] for r in rows), 7)
        self.assertEqual(sum(r["units"] for r in rows if r["status"] == RESERVATION_HELD), 7)

    def test_same_key_different_payload_rejected(self) -> None:
        self._place()
        with self.assertRaises(Exception):
            self.w_svc.allocate_order(
                sku_id="RX-IDEM", lots=self.lots, requested_units=99,
                destination_region="CN-310000", species="canine",
                protein_sources=["poultry_hydrolysate"], eval_timestamp=EVAL_TS,
                prescription_id="RX-DUP-1",
            )


class TestQuarantineLockdownRelease(ReservationTestBase):
    def _fresh_with_baseline(self):
        store, q_svc, w_svc = self.build_services(":memory:")
        # 空限运基线版本：GZ 禽源仓批可正常占批（层级留空，避免自环）。
        q_svc.publish_epoch(
            epoch_id="Q-BASE", region_hierarchy={},
            restrictions=[], published_at="2026-12-01T00:00:00Z",
        )
        return store, q_svc, w_svc

    def test_lockdown_publish_synchronously_cancels_holds_and_restores_stock(self) -> None:
        store, q_svc, w_svc = self._fresh_with_baseline()
        try:
            gz = WarehouseLotSpec("WH-GZ-02", "CN-440100", "LOT-GZ", 12, "2027-04-20", 1.1)
            order = w_svc.allocate_order(
                sku_id="RX-Q", lots=[gz], requested_units=5,
                destination_region="CN-310000", species="canine",
                protein_sources=["poultry_hydrolysate"], eval_timestamp=EVAL_TS,
                prescription_id="RX-Q-1",
            )
            self.assertEqual(order.status, RESERVATION_HELD)
            self.assertEqual(order.allocated_total, 5)
            self.assertEqual(w_svc.inventory_snapshot("RX-Q")[0]["reserved_units"], 5)

            lockdown = {
                "epoch_id": "Q-HPAI-V1",
                "published_at": "2026-12-04T06:00:00Z",
                "region_hierarchy": {"CN-440100": "CN-440000"},
                "restrictions": [{
                    "notice_id": "EPI-HPAI-2026-02",
                    "disease_code": "HPAI_H5N1_ZONE",
                    "region_code": "CN-440000",
                    "scope": "ORIGIN_ONLY",
                    "banned_protein_sources": ["poultry_hydrolysate", "poultry_meal"],
                    "banned_species": [],
                    "severity": "HARD_BLOCK",
                    "effective_from": "2026-12-04T00:00:00Z",
                    "effective_until": "2027-01-31T00:00:00Z",
                    "reason": "华南禽流感检疫区禁止禽源调出",
                }],
            }
            self.publish_epoch_dict(q_svc, lockdown)

            report = w_svc.last_quarantine_release_report
            self.assertIsNotNone(report)
            self.assertEqual(report.epoch_id, "Q-HPAI-V1")
            self.assertEqual(report.released_reservation_count, 1)
            self.assertEqual(report.released_units, 5)
            self.assertEqual(report.cancelled_order_ids, ("RX-Q-1",))
            self.assertIn("EPI-HPAI-2026-02", report.items[0].triggered_notices)

            refreshed = w_svc.get_order_allocation("RX-Q-1")
            self.assertEqual(refreshed.status, ORDER_QUARANTINE_CANCELLED)
            self.assertEqual(refreshed.reservations[0].status, RESERVATION_QUARANTINE_CANCELLED)
            self.assertTrue(refreshed.reservations[0].release_reason.startswith("QUARANTINE_LOCKDOWN"))

            inv = w_svc.inventory_snapshot("RX-Q")[0]
            self.assertEqual(inv["reserved_units"], 0)
            self.assertEqual(inv["available_units"], 12)

            # 释放回库的件数可被合规新单（非禁用蛋白源）再次锁定；禽源同路由仍被拦截。
            ok = w_svc.allocate_order(
                sku_id="RX-Q", lots=[gz], requested_units=4,
                destination_region="CN-310000", species="canine",
                protein_sources=["egg_powder"], eval_timestamp=EVAL_TS,
                prescription_id="RX-Q-2",
            )
            self.assertEqual(ok.allocated_total, 4)
            blocked = w_svc.allocate_order(
                sku_id="RX-Q", lots=[gz], requested_units=3,
                destination_region="CN-310000", species="canine",
                protein_sources=["poultry_hydrolysate"], eval_timestamp=EVAL_TS,
                prescription_id="RX-Q-3",
            )
            self.assertFalse(blocked.fulfillable)
            self.assertEqual(blocked.allocated_total, 0)
            self.assertTrue(any(b.block_code == "QUARANTINE_REGION_BLOCKED" for b in blocked.blocked_lots))
        finally:
            store.close()

    def test_partial_lockdown_releases_only_blocked_lot_lines(self) -> None:
        store, q_svc, w_svc = self._fresh_with_baseline()
        try:
            gz = WarehouseLotSpec("WH-GZ-02", "CN-440100", "LOT-GZ", 10, "2027-04-20", 1.0)
            sh = WarehouseLotSpec("WH-SH-01", "CN-310000", "LOT-SH", 10, "2027-06-15", 1.0)
            order = w_svc.allocate_order(
                sku_id="RX-PART", lots=[gz, sh], requested_units=8,
                destination_region="CN-310000", species="canine",
                protein_sources=["poultry_hydrolysate"], eval_timestamp=EVAL_TS,
                prescription_id="RX-PART-1",
            )
            gz_qty = next(r.units for r in order.reservations if r.depot_id == "WH-GZ-02")
            sh_qty = next(r.units for r in order.reservations if r.depot_id == "WH-SH-01")
            self.assertEqual(gz_qty + sh_qty, 8)

            lockdown = {
                "epoch_id": "Q-HPAI-PART",
                "published_at": "2026-12-04T06:00:00Z",
                "region_hierarchy": {"CN-440100": "CN-440000"},
                "restrictions": [{
                    "notice_id": "EPI-HPAI-2026-02",
                    "disease_code": "HPAI",
                    "region_code": "CN-440000",
                    "scope": "ORIGIN_ONLY",
                    "banned_protein_sources": ["poultry_hydrolysate"],
                    "banned_species": [],
                    "severity": "HARD_BLOCK",
                    "effective_from": "2026-12-04T00:00:00Z",
                    "effective_until": "2027-01-31T00:00:00Z",
                    "reason": "华南禽源限运",
                }],
            }
            self.publish_epoch_dict(q_svc, lockdown)

            report = w_svc.last_quarantine_release_report
            self.assertEqual(report.released_units, gz_qty)
            # 订单仍有 SH 有效占批 -> 订单保持 HELD，不整单撤销。
            self.assertEqual(report.cancelled_order_ids, ())
            refreshed = w_svc.get_order_allocation("RX-PART-1")
            self.assertEqual(refreshed.status, RESERVATION_HELD)
            by_lot = {r.lot_code: r for r in refreshed.reservations}
            self.assertEqual(by_lot["LOT-GZ"].status, RESERVATION_QUARANTINE_CANCELLED)
            self.assertEqual(by_lot["LOT-SH"].status, RESERVATION_HELD)

            inv = {i["lot_code"]: i for i in w_svc.inventory_snapshot("RX-PART")}
            self.assertEqual(inv["LOT-GZ"]["reserved_units"], 0)
            self.assertEqual(inv["LOT-SH"]["reserved_units"], sh_qty)
        finally:
            store.close()

    def test_api_publish_returns_synchronous_release_summary(self) -> None:
        runtime = PetRxRuntime.bootstrap(db_path=":memory:")
        try:
            payload = {
                "sku_id": "RX-API-Q",
                "destination_region": "CN-310000",
                "species": "canine",
                "protein_sources": ["poultry_hydrolysate"],
                "eval_timestamp": EVAL_TS,
                "requested_units": 6,
                "prescription_id": "RX-API-Q-1",
                "clinic_id": "CLINIC-B",
                "lots": [
                    {"depot_id": "WH-GZ-02", "region_code": "CN-440100", "lot_code": "LOT-GZ",
                     "available_units": 10, "expiry_date": "2027-04-20", "priority_weight": 1.1},
                    {"depot_id": "WH-SH-01", "region_code": "CN-310000", "lot_code": "LOT-SH",
                     "available_units": 10, "expiry_date": "2027-06-15", "priority_weight": 1.4},
                ],
            }
            code, order_body = dispatch("POST", "/api/warehouse/orders", payload, runtime=runtime)
            self.assertEqual(code, 200)
            gz_qty = sum(r["units"] for r in order_body["reservations"] if r["lot_code"] == "LOT-GZ")

            code_pub, pub = dispatch("POST", "/api/quarantine/publish", _load_v2_epoch(), runtime=runtime)
            self.assertEqual(code_pub, 200)
            release = pub["quarantine_hold_release"]
            self.assertEqual(release["epoch_id"], "QRN-202612-V2")
            self.assertEqual(release["released_reservation_count"], 1)
            self.assertEqual(release["released_units"], gz_qty)

            code_get, got = dispatch("GET", "/api/warehouse/orders/RX-API-Q-1", runtime=runtime)
            self.assertEqual(code_get, 200)
            gz_line = next(r for r in got["reservations"] if r["lot_code"] == "LOT-GZ")
            self.assertEqual(gz_line["status"], RESERVATION_QUARANTINE_CANCELLED)
        finally:
            runtime.close()


class TestHoldTtlAndLifecycle(ReservationTestBase):
    def test_ttl_expiry_reaps_holds_and_restores_capacity(self) -> None:
        store, _q, w_svc = self.build_services(":memory:")
        try:
            lot = [WarehouseLotSpec("WH-SH-01", "CN-310000", "LOT-TTL", 8, "2027-09-01", 1.0)]
            order = w_svc.allocate_order(
                sku_id="RX-TTL", lots=lot, requested_units=3,
                destination_region="CN-310000", species="canine",
                protein_sources=["egg_powder"], eval_timestamp=EVAL_TS,
                prescription_id="RX-TTL-1", hold_ttl_seconds=60,
            )
            self.assertIsNotNone(order.hold_expires_at)
            self.assertEqual(w_svc.inventory_snapshot("RX-TTL")[0]["reserved_units"], 3)

            # 未到期不清扫
            early = w_svc.reap_expired_holds(now_timestamp="2026-12-05T19:00:00Z")
            self.assertEqual(early["reaped_reservations"], 0)
            # 推进到 TTL 之后
            later = w_svc.reap_expired_holds(now_timestamp="2099-01-01T00:00:00Z")
            self.assertEqual(later["reaped_reservations"], 1)
            self.assertEqual(later["released_units"], 3)
            row = w_svc.list_reservations(order_key="RX-TTL-1")[0]
            self.assertEqual(row["status"], "EXPIRED")
            self.assertEqual(row["release_reason"], "HOLD_TTL_EXPIRED")
            self.assertEqual(w_svc.inventory_snapshot("RX-TTL")[0]["reserved_units"], 0)

            # 释放后同仓批可被新单再次锁定
            new_order = w_svc.allocate_order(
                sku_id="RX-TTL", lots=lot, requested_units=8,
                destination_region="CN-310000", species="canine",
                protein_sources=["egg_powder"], eval_timestamp=EVAL_TS,
                prescription_id="RX-TTL-2",
            )
            self.assertEqual(new_order.allocated_total, 8)
        finally:
            store.close()

    def test_confirm_occupies_and_cancel_releases(self) -> None:
        store, _q, w_svc = self.build_services(":memory:")
        try:
            lot = [WarehouseLotSpec("WH-SH-01", "CN-310000", "LOT-LC", 10, "2027-09-01", 1.0)]
            w_svc.allocate_order(
                sku_id="RX-LC", lots=lot, requested_units=4,
                destination_region="CN-310000", species="canine",
                protein_sources=["egg_powder"], eval_timestamp=EVAL_TS,
                prescription_id="RX-LC-1",
            )
            confirmed = w_svc.confirm_order("RX-LC-1")
            self.assertEqual(confirmed.status, "CONFIRMED")
            self.assertTrue(all(r.status == "CONFIRMED" for r in confirmed.reservations))
            # 确认后仍占用容量
            self.assertEqual(w_svc.inventory_snapshot("RX-LC")[0]["reserved_units"], 4)
            # 已确认出库不能直接取消占批
            with self.assertRaises(OrderStateConflictError):
                w_svc.cancel_order("RX-LC-1")

            w_svc.allocate_order(
                sku_id="RX-LC", lots=lot, requested_units=2,
                destination_region="CN-310000", species="canine",
                protein_sources=["egg_powder"], eval_timestamp=EVAL_TS,
                prescription_id="RX-LC-2",
            )
            cancelled = w_svc.cancel_order("RX-LC-2")
            self.assertEqual(cancelled.status, "CANCELLED")
            self.assertEqual(cancelled.reservations[0].status, "RELEASED")
            # RX-LC-1 的 4 件确认占用仍在，RX-LC-2 的 2 件回补
            inv = w_svc.inventory_snapshot("RX-LC")[0]
            self.assertEqual(inv["reserved_units"], 4)
            self.assertEqual(inv["available_units"], 6)
        finally:
            store.close()

    def test_http_cancel_confirmed_returns_409(self) -> None:
        runtime = PetRxRuntime.bootstrap(db_path=":memory:")
        try:
            payload = {
                "sku_id": "RX-LC-HTTP",
                "requested_units": 2,
                "prescription_id": "RX-LC-HTTP-1",
                "confirm": True,
                "lots": [{"depot_id": "WH-SH-01", "region_code": "CN-310000", "lot_code": "LOT-X",
                          "available_units": 5, "expiry_date": "2027-09-01"}],
                "protein_sources": ["egg_powder"],
            }
            code, _ = dispatch("POST", "/api/warehouse/orders", payload, runtime=runtime)
            self.assertEqual(code, 200)
            code2, body2 = dispatch("POST", "/api/warehouse/orders/RX-LC-HTTP-1/cancel", {}, runtime=runtime)
            self.assertEqual(code2, 409)
            self.assertEqual(body2["error"], "ORDER_STATE_CONFLICT")
            code3, body3 = dispatch("GET", "/api/warehouse/orders/MISSING", runtime=runtime)
            self.assertEqual(code3, 404)
            self.assertEqual(body3["error"], "ORDER_NOT_FOUND")
        finally:
            runtime.close()


class TestThreadedHttpServerConcurrency(unittest.TestCase):
    def test_real_threading_http_server_concurrent_clinic_orders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "http_concurrency.sqlite3"
            runtime = PetRxRuntime.bootstrap(db_path=str(db_file))
            server = create_http_server(host="127.0.0.1", port=0, runtime=runtime)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{server.server_port}"
                # 显式绕过环境代理，保证回环并发压测直连本进程服务器。
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                lot = [{
                    "depot_id": "WH-HTTP", "region_code": "CN-310000", "lot_code": "LOT-HTTP",
                    "available_units": 30, "expiry_date": "2027-09-01", "priority_weight": 1.0,
                }]
                n_clinics = 15
                barrier = threading.Barrier(n_clinics)

                def post_order(idx: int) -> int:
                    barrier.wait()
                    body = {
                        "sku_id": "RX-HTTP-CONC",
                        "requested_units": 2,
                        "destination_region": "CN-310000",
                        "species": "canine",
                        "protein_sources": ["egg_powder"],
                        "eval_timestamp": EVAL_TS,
                        "prescription_id": f"RX-HTTP-{idx:03d}",
                        "clinic_id": f"CLINIC-{idx % 5}",
                        "lots": lot,
                    }
                    req = urllib.request.Request(
                        f"{base}/api/warehouse/orders",
                        data=json.dumps(body).encode("utf-8"),
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with opener.open(req, timeout=20) as resp:
                        return json.loads(resp.read().decode("utf-8"))["allocated_total"]

                with ThreadPoolExecutor(max_workers=n_clinics) as pool:
                    totals = list(pool.map(post_order, range(n_clinics)))
                self.assertEqual(sum(totals), 30)  # 15 院 x 2 = 30 恰好不超
                with opener.open(
                    f"{base}/api/warehouse/inventory?sku_id=RX-HTTP-CONC", timeout=10
                ) as resp:
                    inv = json.loads(resp.read().decode("utf-8"))["inventory"]
                self.assertEqual(inv[0]["reserved_units"], 30)
                self.assertEqual(inv[0]["available_units"], 0)

                # 同处方单经 HTTP 重试不重复扣减（载荷与并发中的 RX-HTTP-000 完全一致）
                retry_body = json.dumps({
                    "sku_id": "RX-HTTP-CONC", "requested_units": 2,
                    "destination_region": "CN-310000", "species": "canine",
                    "protein_sources": ["egg_powder"], "eval_timestamp": EVAL_TS,
                    "prescription_id": "RX-HTTP-000",
                    "clinic_id": "CLINIC-0",
                    "lots": lot,
                }).encode("utf-8")
                req = urllib.request.Request(
                    f"{base}/api/warehouse/orders", data=retry_body,
                    headers={"Content-Type": "application/json"}, method="POST",
                )
                with opener.open(req, timeout=10) as resp:
                    retry_payload = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(retry_payload["idempotent_replay"])
                with opener.open(
                    f"{base}/api/warehouse/inventory?sku_id=RX-HTTP-CONC", timeout=10
                ) as resp:
                    inv2 = json.loads(resp.read().decode("utf-8"))["inventory"]
                self.assertEqual(inv2[0]["reserved_units"], 30)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
                runtime.close()


if __name__ == "__main__":
    unittest.main()
