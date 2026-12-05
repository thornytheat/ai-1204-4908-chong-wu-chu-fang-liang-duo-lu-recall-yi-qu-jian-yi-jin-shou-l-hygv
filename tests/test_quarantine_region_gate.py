"""Unit tests for M4 quarantine_region_gate covering  cache invalidation and DAG checks."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pet_rx_recall.core.vet_store_db import VetStoreDB
from pet_rx_recall.quarantine_region_gate.contracts import (
    QuarantineRestriction,
    RegionHierarchyCycleError,
)
from pet_rx_recall.quarantine_region_gate.service import QuarantineRegionGateService

DATA_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestQuarantineRegionGate(unittest.TestCase):
    def setUp(self) -> None:
        self.store = VetStoreDB(":memory:")
        self.service = QuarantineRegionGateService(store=self.store)
        self.initial_epoch = self.service.load_epoch_from_file(
            DATA_DIR / "quarantine_restrictions.json", section="initial_epoch"
        )

    def tearDown(self) -> None:
        self.store.close()

    def test_ancestor_province_quarantine_blocks_child_city_origin(self) -> None:
        # CN-210100 (Shenyang) rolls up to CN-210000 (Liaoning) where ASF bans pork_plasma
        decision = self.service.evaluate_route(
            origin_region="CN-210100",
            destination_region="CN-310000",
            species="canine",
            protein_sources=["pork_plasma", "poultry_liver"],
            eval_timestamp="2026-12-04T08:00:00Z",
        )
        self.assertTrue(decision.blocked)
        self.assertIn("EPI-ASF-2026-01", decision.triggered_notices)
        self.assertIn("pork_plasma", decision.matched_protein_sources)

    def test_unrestricted_protein_in_quarantine_zone_is_allowed(self) -> None:
        decision = self.service.evaluate_route(
            origin_region="CN-210100",
            destination_region="CN-310000",
            species="canine",
            protein_sources=["soy_hydrolysate", "egg_powder"],
            eval_timestamp="2026-12-04T08:00:00Z",
        )
        self.assertFalse(decision.blocked)
        self.assertEqual(decision.triggered_notices, ())

    def test_region_hierarchy_cycle_is_rejected_with_path(self) -> None:
        """Cyclic administrative region hierarchy raises RegionHierarchyCycleError."""
        cyclic_map = {
            "CN-A": "CN-B",
            "CN-B": "CN-C",
            "CN-C": "CN-A",
        }
        with self.assertRaises(RegionHierarchyCycleError) as ctx:
            self.service.publish_epoch("QRN-CYCLIC", cyclic_map, ())
        self.assertIn("CN-A", ctx.exception.cycle_path)
        self.assertEqual(ctx.exception.cycle_path[0], ctx.exception.cycle_path[-1])

    def test_epoch_update_mutates_hash_and_cache_invalidation_key(self) -> None:
        """Publishing an updated quarantine epoch changes both epoch hash and composite cache key."""
        key_v1 = self.service.build_cache_key(
            code_version="0.1.0",
            policy_hash="pol-1",
            permit_epoch_hash="perm-1",
            quarantine_epoch_hash=self.initial_epoch.content_hash,
            query_signature="q-sig-1",
        )
        updated = self.service.load_epoch_from_file(
            DATA_DIR / "quarantine_restrictions.json", section="updated_epoch"
        )
        key_v2 = self.service.build_cache_key(
            code_version="0.1.0",
            policy_hash="pol-1",
            permit_epoch_hash="perm-1",
            quarantine_epoch_hash=updated.content_hash,
            query_signature="q-sig-1",
        )
        self.assertNotEqual(self.initial_epoch.content_hash, updated.content_hash)
        self.assertNotEqual(key_v1, key_v2)

        # Updated epoch now blocks poultry_hydrolysate originating from CN-440100
        dec = self.service.evaluate_route(
            origin_region="CN-440100",
            destination_region="CN-310000",
            species="canine",
            protein_sources=["poultry_hydrolysate"],
            eval_timestamp="2026-12-04T08:00:00Z",
        )
        self.assertTrue(dec.blocked)
        self.assertIn("EPI-HPAI-2026-02", dec.triggered_notices)

    def test_origin_only_scope_does_not_block_destination_only_match(self) -> None:
        self.service.load_epoch_from_file(
            DATA_DIR / "quarantine_restrictions.json", section="updated_epoch"
        )
        # EPI-HPAI-2026-02 has scope=ORIGIN_ONLY on CN-440100
        dec = self.service.evaluate_route(
            origin_region="CN-310000",
            destination_region="CN-440100",
            species="canine",
            protein_sources=["poultry_hydrolysate"],
            eval_timestamp="2026-12-04T08:00:00Z",
        )
        self.assertFalse(dec.blocked)

    def test_sqlite_wal_persists_active_quarantine_epoch_across_reopen(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "quarantine.sqlite3"
            store1 = VetStoreDB(db_file)
            svc1 = QuarantineRegionGateService(store1)
            notice = QuarantineRestriction(
                notice_id="EPI-TEST-99",
                disease_code="FMD_ZONE",
                region_code="CN-510000",
                scope="ORIGIN_AND_TRANSIT",
                banned_protein_sources=("beef_meal",),
                banned_species=(),
                severity="HARD_BLOCK",
                effective_from="2026-12-01T00:00:00Z",
                effective_until="2027-01-01T00:00:00Z",
                reason="口蹄疫区限制牛源蛋白调出",
            )
            pub = svc1.publish_epoch("QRN-DISK-V1", {"CN-510100": "CN-510000"}, [notice])
            self.assertEqual(store1.journal_mode(), "wal")
            store1.close()

            store2 = VetStoreDB(db_file)
            svc2 = QuarantineRegionGateService(store2)
            loaded = svc2.get_active_epoch()
            self.assertEqual(loaded.epoch_id, "QRN-DISK-V1")
            self.assertEqual(loaded.content_hash, pub.content_hash)
            store2.close()


if __name__ == "__main__":
    unittest.main()
