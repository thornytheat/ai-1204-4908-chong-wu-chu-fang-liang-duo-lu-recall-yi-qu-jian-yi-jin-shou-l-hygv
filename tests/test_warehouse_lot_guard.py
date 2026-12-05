"""Unit tests for M5 warehouse_lot_guard covering  quota conservation and quarantine binding."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pet_rx_recall.core.vet_store_db import VetStoreDB
from pet_rx_recall.quarantine_region_gate.service import QuarantineRegionGateService
from pet_rx_recall.warehouse_lot_guard.contracts import WarehouseLotSpec
from pet_rx_recall.warehouse_lot_guard.service import WarehouseLotGuardService

DATA_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestWarehouseLotGuard(unittest.TestCase):
    def setUp(self) -> None:
        self.store = VetStoreDB(":memory:")
        self.quarantine_svc = QuarantineRegionGateService(store=self.store)
        self.quarantine_svc.load_epoch_from_file(
            DATA_DIR / "quarantine_restrictions.json", section="initial_epoch"
        )
        self.service = WarehouseLotGuardService(
            store=self.store,
            quarantine_service=self.quarantine_svc,
            min_remaining_shelf_days=45,
            max_depots_per_order=4,
        )

    def tearDown(self) -> None:
        self.store.close()

    def test_largest_remainder_exact_conservation_on_equal_thirds(self) -> None:
        """Allocating 10 units across 3 identical depots yields 4+3+3=10 with zero rounding drift."""
        lots = [
            WarehouseLotSpec("WH-CD-03", "CN-510100", "LOT-C", 9, "2027-07-01", 1.0),
            WarehouseLotSpec("WH-GZ-02", "CN-440100", "LOT-G", 9, "2027-07-01", 1.0),
            WarehouseLotSpec("WH-SH-01", "CN-310000", "LOT-S", 9, "2027-07-01", 1.0),
        ]
        plan = self.service.evaluate_and_allocate(
            sku_id="RX-CAN-RENAL-01",
            lots=lots,
            destination_region="CN-310000",
            species="canine",
            protein_sources=["poultry_hydrolysate"],
            requested_units=10,
            eval_timestamp="2026-12-04T08:00:00Z",
            run_id="t24-thirds",
        )
        self.assertTrue(plan.conserved)
        self.assertEqual(plan.allocated_total, 10)
        qty_by_depot = {line.depot_id: line.allocated_units for line in plan.allocations}
        self.assertEqual(sum(qty_by_depot.values()), 10)
        # Deterministic tie-break by depot_id gives WH-CD-03 the extra unit
        self.assertEqual(qty_by_depot, {"WH-CD-03": 4, "WH-GZ-02": 3, "WH-SH-01": 3})

    def test_capacity_capped_water_filling_preserves_total_quota(self) -> None:
        """When high-weight depot hits inventory cap, overflow redistributes with exact sum."""
        lots = [
            WarehouseLotSpec("WH-A", "CN-310000", "LOT-A", 3, "2027-08-01", 10.0),
            WarehouseLotSpec("WH-B", "CN-440100", "LOT-B", 10, "2027-08-01", 1.0),
            WarehouseLotSpec("WH-C", "CN-510100", "LOT-C", 10, "2027-08-01", 1.0),
        ]
        plan = self.service.evaluate_and_allocate(
            sku_id="RX-CAP",
            lots=lots,
            destination_region="CN-310000",
            species="canine",
            protein_sources=["soy_hydrolysate"],
            requested_units=14,
            eval_timestamp="2026-12-04T08:00:00Z",
            run_id="t24-cap",
        )
        self.assertTrue(plan.conserved)
        self.assertEqual(plan.allocated_total, 14)
        by_depot = {line.depot_id: line.allocated_units for line in plan.allocations}
        self.assertEqual(by_depot["WH-A"], 3)
        self.assertEqual(by_depot["WH-B"] + by_depot["WH-C"], 11)

    def test_near_expiry_lot_intercepted_before_allocation(self) -> None:
        lots = [
            WarehouseLotSpec("WH-HZ-05", "CN-330100", "LOT-EXP", 24, "2026-12-20", 2.0),
            WarehouseLotSpec("WH-SH-01", "CN-310000", "LOT-FRESH", 15, "2027-08-18", 1.0),
        ]
        plan = self.service.evaluate_and_allocate(
            sku_id="RX-FEL-URINARY-01",
            lots=lots,
            destination_region="CN-310000",
            species="feline",
            protein_sources=["poultry_meal"],
            requested_units=8,
            eval_timestamp="2026-12-04T08:00:00Z",
            run_id="t-expiry",
        )
        self.assertTrue(plan.fulfillable)
        self.assertEqual(plan.allocated_total, 8)
        self.assertEqual(len(plan.allocations), 1)
        self.assertEqual(plan.allocations[0].depot_id, "WH-SH-01")
        self.assertEqual(len(plan.blocked_lots), 1)
        self.assertEqual(plan.blocked_lots[0].block_code, "NEAR_EXPIRY_BLOCKED")

    def test_active_quarantine_epoch_blocks_epidemic_origin_depot(self) -> None:
        lots = [
            WarehouseLotSpec("WH-SY-04", "CN-210100", "LOT-SY", 30, "2027-07-01", 1.5),
            WarehouseLotSpec("WH-SH-01", "CN-310000", "LOT-SH", 12, "2027-07-01", 1.0),
        ]
        plan = self.service.evaluate_and_allocate(
            sku_id="RX-CAN-RENAL-02",
            lots=lots,
            destination_region="CN-310000",
            species="canine",
            protein_sources=["pork_plasma", "poultry_liver"],
            requested_units=10,
            eval_timestamp="2026-12-04T08:00:00Z",
            run_id="t-quarantine",
        )
        self.assertTrue(plan.fulfillable)
        self.assertEqual(plan.allocated_total, 10)
        self.assertEqual(len(plan.allocations), 1)
        self.assertEqual(plan.allocations[0].depot_id, "WH-SH-01")
        self.assertEqual(plan.blocked_lots[0].block_code, "QUARANTINE_REGION_BLOCKED")
        self.assertEqual(plan.blocked_lots[0].depot_id, "WH-SY-04")

    def test_all_depots_blocked_produces_non_fulfillable_conserved_zero_plan(self) -> None:
        lots = [
            WarehouseLotSpec("WH-SY-04", "CN-210100", "LOT-SY", 30, "2027-07-01", 1.0),
        ]
        plan = self.service.evaluate_and_allocate(
            sku_id="RX-BLOCKED",
            lots=lots,
            destination_region="CN-310000",
            species="canine",
            protein_sources=["pork_plasma"],
            requested_units=5,
            eval_timestamp="2026-12-04T08:00:00Z",
            run_id="t-all-blocked",
        )
        self.assertFalse(plan.fulfillable)
        self.assertTrue(plan.conserved)
        self.assertEqual(plan.allocated_total, 0)
        self.assertEqual(len(plan.blocked_lots), 1)

    def test_sqlite_wal_persists_allocation_plan(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "warehouse.sqlite3"
            store = VetStoreDB(db_file)
            q_svc = QuarantineRegionGateService(store)
            q_svc.load_epoch_from_file(DATA_DIR / "quarantine_restrictions.json", section="initial_epoch")
            w_svc = WarehouseLotGuardService(store, q_svc)
            lots = [WarehouseLotSpec("WH-SH-01", "CN-310000", "LOT-1", 20, "2027-09-01", 1.0)]
            w_svc.evaluate_and_allocate(
                sku_id="RX-CAN-RENAL-01",
                lots=lots,
                destination_region="CN-310000",
                species="canine",
                protein_sources=["poultry_hydrolysate"],
                requested_units=6,
                eval_timestamp="2026-12-04T08:00:00Z",
                run_id="wal-run-1",
            )
            saved = w_svc.list_persisted_allocations(run_id="wal-run-1")
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0]["allocated_total"], 6)
            self.assertEqual(store.journal_mode(), "wal")
            store.close()


if __name__ == "__main__":
    unittest.main()
