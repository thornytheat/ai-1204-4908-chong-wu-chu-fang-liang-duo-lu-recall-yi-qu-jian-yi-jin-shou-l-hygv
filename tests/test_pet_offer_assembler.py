"""Unit tests for M6 pet_offer_assembler covering  cache invalidation and compliance gating."""

from __future__ import annotations

import json
import unittest
from pathlib import Path

from pet_rx_recall.core.vet_store_db import VetStoreDB, load_policy_config
from pet_rx_recall.diet_score_calibrator.service import DietScoreCalibratorService
from pet_rx_recall.pet_offer_assembler.service import PetOfferAssemblerService
from pet_rx_recall.quarantine_region_gate.service import QuarantineRegionGateService
from pet_rx_recall.symptom_channel_recall.contracts import PetSymptomQuery
from pet_rx_recall.symptom_channel_recall.service import SymptomChannelRecallService
from pet_rx_recall.vet_permit_checker.service import VetPermitCheckerService
from pet_rx_recall.warehouse_lot_guard.service import WarehouseLotGuardService

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = PROJECT_ROOT / "sample_data"


class TestPetOfferAssembler(unittest.TestCase):
    def setUp(self) -> None:
        self.policy = load_policy_config(PROJECT_ROOT / "configs" / "vet_recall_policy.json")
        self.store = VetStoreDB(":memory:")
        self.recall_svc = SymptomChannelRecallService.from_catalog_file(
            DATA_DIR / "rx_diet_catalog.json", policy=self.policy
        )
        self.calibrator_svc = DietScoreCalibratorService.from_policy(self.policy)
        self.permit_svc = VetPermitCheckerService.from_policy(self.store, self.policy)
        self.quarantine_svc = QuarantineRegionGateService(self.store)
        self.warehouse_svc = WarehouseLotGuardService.from_policy(
            self.store, self.quarantine_svc, self.policy
        )
        self.permit_svc.load_registry_file(DATA_DIR / "vet_permit_registry.json")
        self.quarantine_svc.load_epoch_from_file(
            DATA_DIR / "quarantine_restrictions.json", section="initial_epoch"
        )
        self.assembler = PetOfferAssemblerService(
            store=self.store,
            recall_service=self.recall_svc,
            calibrator_service=self.calibrator_svc,
            permit_service=self.permit_svc,
            quarantine_service=self.quarantine_svc,
            warehouse_service=self.warehouse_svc,
            policy=self.policy,
        )
        with (DATA_DIR / "pet_owner_queries.json").open("r", encoding="utf-8") as handle:
            self.queries = [PetSymptomQuery.from_dict(q) for q in json.load(handle)["queries"]]

    def tearDown(self) -> None:
        self.store.close()

    def test_assembles_compliant_offers_and_blocks_overlapping_permit_sku(self) -> None:
        res = self.assembler.assemble(self.queries[0])
        self.assertEqual(res.status_code, "OK")
        self.assertEqual(res.cache_status, "CACHE_MISS_COMPUTED")
        compliant_skus = [o.sku_id for o in res.compliant_offers]
        blocked_map = {b.sku_id: b for b in res.blocked_items}
        self.assertIn("RX-CAN-RENAL-01", compliant_skus)
        self.assertIn("RX-CAN-RENAL-OLD", blocked_map)
        self.assertEqual(blocked_map["RX-CAN-RENAL-OLD"].block_code, "WINDOW_OVERLAP_CONFLICT")
        self.assertEqual(res.recalled_count, len(res.compliant_offers) + len(res.blocked_items))

    def test_cache_hit_when_upstream_epochs_unchanged(self) -> None:
        first = self.assembler.assemble(self.queries[0])
        second = self.assembler.assemble(self.queries[0])
        self.assertEqual(first.cache_status, "CACHE_MISS_COMPUTED")
        self.assertEqual(second.cache_status, "CACHE_HIT")
        self.assertEqual(first.composite_version_hash, second.composite_version_hash)

    def test_quarantine_epoch_update_invalidates_stale_recall_cache(self) -> None:
        """Updating M4 quarantine epoch invalidates M6 recall cache and recomputes depot allocations."""
        first = self.assembler.assemble(self.queries[0])
        self.assertEqual(first.quarantine_epoch_id, "QRN-202612-V1")
        first_offer = next(o for o in first.compliant_offers if o.sku_id == "RX-CAN-RENAL-01")
        depots_v1 = {line["depot_id"] for line in first_offer.allocations}
        self.assertIn("WH-GZ-02", depots_v1)

        # Publish V2 banning poultry_hydrolysate originating from CN-440100 (WH-GZ-02)
        self.quarantine_svc.load_epoch_from_file(
            DATA_DIR / "quarantine_restrictions.json", section="updated_epoch"
        )
        recomputed = self.assembler.assemble(self.queries[0])
        self.assertEqual(recomputed.cache_status, "INVALIDATED_RECOMPUTED")
        self.assertEqual(recomputed.quarantine_epoch_id, "QRN-202612-V2")
        self.assertNotEqual(first.composite_version_hash, recomputed.composite_version_hash)

        updated_offer = next(o for o in recomputed.compliant_offers if o.sku_id == "RX-CAN-RENAL-01")
        depots_v2 = {line["depot_id"] for line in updated_offer.allocations}
        self.assertNotIn("WH-GZ-02", depots_v2)

    def test_permit_registry_change_invalidates_stale_recall_cache(self) -> None:
        """Mutating M3 permit registry invalidates M6 cache and re-evaluates compliance."""
        first = self.assembler.assemble(self.queries[1])
        self.assertEqual(first.cache_status, "CACHE_MISS_COMPUTED")

        # Sync a reduced registry removing RX-FEL-URINARY-01
        reduced = [p for p in self.permit_svc.list_permits() if p.sku_id != "RX-FEL-URINARY-01"]
        self.permit_svc.sync_registry(reduced, epoch_id="permit-reg-v2-revoked")

        second = self.assembler.assemble(self.queries[1])
        self.assertEqual(second.cache_status, "INVALIDATED_RECOMPUTED")
        self.assertEqual(second.permit_epoch_id, "permit-reg-v2-revoked")
        blocked_skus = {b.sku_id for b in second.blocked_items}
        self.assertIn("RX-FEL-URINARY-01", blocked_skus)

    def test_ood_exotic_query_abstained_with_zero_offers(self) -> None:
        with (DATA_DIR / "degraded_scenarios.json").open("r", encoding="utf-8") as handle:
            ood_q = PetSymptomQuery.from_dict(json.load(handle)["ood_exotic_query"])
        res = self.assembler.assemble(ood_q)
        self.assertTrue(res.ood_rejected)
        self.assertEqual(res.status_code, "OOD_REJECTED")
        self.assertEqual(res.recalled_count, 0)
        self.assertEqual(res.compliant_offers, ())
        self.assertEqual(res.blocked_items, ())

    def test_revoked_hepatic_diet_intercepted_at_permit_gate(self) -> None:
        query = PetSymptomQuery(
            query_id="Q-HEP",
            species="canine",
            weight_kg=16.0,
            weight_tier="medium",
            symptoms=("jaundice", "elevated_alt", "liver", "hepatic", "copper"),
            target_nutrients={"hepatic_copper_low": 0.99},
            destination_region="CN-310000",
        )
        res = self.assembler.assemble(query)
        blocked_map = {b.sku_id: b for b in res.blocked_items}
        self.assertIn("RX-CAN-HEPATIC-01", blocked_map)
        self.assertEqual(blocked_map["RX-CAN-HEPATIC-01"].block_code, "NATIONAL_REVOCATION")
        breakdown = self.assembler.block_breakdown(res)
        self.assertGreaterEqual(breakdown.get("NATIONAL_REVOCATION", 0), 1)


if __name__ == "__main__":
    unittest.main()
