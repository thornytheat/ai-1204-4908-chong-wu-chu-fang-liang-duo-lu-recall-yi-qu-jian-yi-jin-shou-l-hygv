"""Unit tests for M3 vet_permit_checker covering , , and SQLite WAL persistence."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from pet_rx_recall.core.vet_store_db import VetStoreDB
from pet_rx_recall.vet_permit_checker.contracts import VetPermitRecord
from pet_rx_recall.vet_permit_checker.service import VetPermitCheckerService

DATA_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestVetPermitChecker(unittest.TestCase):
    def setUp(self) -> None:
        self.store = VetStoreDB(":memory:")
        self.service = VetPermitCheckerService(store=self.store)
        self.service.load_registry_file(DATA_DIR / "vet_permit_registry.json")

    def tearDown(self) -> None:
        self.store.close()

    def test_valid_active_permit_allows_matching_species(self) -> None:
        verdict = self.service.adjudicate("RX-CAN-RENAL-01", "canine", "2026-12-04T08:00:00Z")
        self.assertTrue(verdict.allowed)
        self.assertEqual(verdict.decision_code, "APPROVED_ACTIVE")
        self.assertEqual(verdict.winning_permit_id, "VET-2026-0001")
        self.assertFalse(verdict.requires_vet_rx)

    def test_rule_priority_order_invariance_revocation_beats_active(self) -> None:
        """Shuffling competing permit rules yields identical revocation decision and conflict log."""
        permits = self.service.list_permits("RX-CAN-HEPATIC-01")
        self.assertEqual(len(permits), 2)

        forward = self.service.adjudicate(
            "RX-CAN-HEPATIC-01", "canine", "2026-12-04T08:00:00Z", permits_override=permits
        )
        reversed_v = self.service.adjudicate(
            "RX-CAN-HEPATIC-01", "canine", "2026-12-04T08:00:00Z", permits_override=list(reversed(permits))
        )
        self.assertFalse(forward.allowed)
        self.assertEqual(forward.decision_code, "NATIONAL_REVOCATION")
        self.assertEqual(forward.to_dict(), reversed_v.to_dict())
        self.assertTrue(any("MULTI_RULE_CONFLICT" in c for c in forward.rule_conflicts))

    def test_overlapping_effective_window_detected_and_blocked(self) -> None:
        """Overlapping half-open [valid_from, valid_until) permit windows trigger conflict block."""
        verdict = self.service.adjudicate("RX-CAN-RENAL-OLD", "canine", "2026-12-04T08:00:00Z")
        self.assertFalse(verdict.allowed)
        self.assertEqual(verdict.decision_code, "WINDOW_OVERLAP_CONFLICT")
        self.assertEqual(len(verdict.overlap_conflicts), 1)
        ov = verdict.overlap_conflicts[0]
        self.assertEqual(ov.overlap_start, "2026-09-01T00:00:00Z")
        self.assertEqual(ov.overlap_end, "2027-03-01T00:00:00Z")

    def test_adjacent_half_open_windows_do_not_conflict(self) -> None:
        """Adjacent half-open windows [2026-01, 2026-07) and [2026-07, 2027-01) have zero overlap."""
        adj_records = [
            VetPermitRecord(
                permit_id="ADJ-1",
                sku_id="RX-ADJ",
                approval_code="兽药字A1",
                allowed_species=("canine",),
                rule_type="APPROVED_ACTIVE",
                valid_from="2026-01-01T00:00:00Z",
                valid_until="2026-07-01T00:00:00Z",
                issuer="MARA",
            ),
            VetPermitRecord(
                permit_id="ADJ-2",
                sku_id="RX-ADJ",
                approval_code="兽药字A2",
                allowed_species=("canine",),
                rule_type="APPROVED_ACTIVE",
                valid_from="2026-07-01T00:00:00Z",
                valid_until="2027-01-01T00:00:00Z",
                issuer="MARA",
            ),
        ]
        verdict = self.service.adjudicate(
            "RX-ADJ", "canine", "2026-07-01T00:00:00Z", permits_override=adj_records
        )
        self.assertTrue(verdict.allowed)
        self.assertEqual(verdict.winning_permit_id, "ADJ-2")
        self.assertEqual(verdict.overlap_conflicts, ())

    def test_species_contraindication_and_expired_boundary_intercepted(self) -> None:
        wrong_species = self.service.adjudicate("RX-FEL-URINARY-01", "canine", "2026-12-04T08:00:00Z")
        self.assertFalse(wrong_species.allowed)
        self.assertEqual(wrong_species.decision_code, "SPECIES_CONTRAINDICATION")

        at_end_exclusive = self.service.adjudicate("RX-CAN-RENAL-01", "canine", "2027-12-31T00:00:00Z")
        self.assertFalse(at_end_exclusive.allowed)
        self.assertEqual(at_end_exclusive.decision_code, "PERMIT_EXPIRED")

    def test_sqlite_wal_persistence_and_epoch_hash_change_on_sync(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "permits.sqlite3"
            disk_store = VetStoreDB(db_file)
            svc = VetPermitCheckerService(disk_store)
            ep1 = svc.load_registry_file(DATA_DIR / "vet_permit_registry.json")
            self.assertEqual(disk_store.journal_mode(), "wal")

            subset = svc.list_permits()[:3]
            ep2 = svc.sync_registry(subset, epoch_id="permit-reg-v2")
            self.assertNotEqual(ep1.content_hash, ep2.content_hash)
            self.assertEqual(svc.get_active_epoch().epoch_id, "permit-reg-v2")
            self.assertEqual(len(svc.list_permits()), 3)
            disk_store.close()


if __name__ == "__main__":
    unittest.main()
