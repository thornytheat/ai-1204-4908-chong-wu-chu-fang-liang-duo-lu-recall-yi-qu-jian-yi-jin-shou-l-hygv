"""Unit tests for M7 vet_recall_audit covering conservation reconciliation and atomic JSON export."""

from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from pet_rx_recall.core.vet_store_db import VetStoreDB
from pet_rx_recall.pet_offer_assembler.contracts import (
    AssembledOfferResult,
    BlockedOfferNotice,
    CompliantDietOffer,
)
from pet_rx_recall.vet_recall_audit.service import VetRecallAuditService


def _make_assembled(
    recalled_count: int = 2,
    duplicate_in_blocked: bool = False,
    bad_quota_line: bool = False,
) -> AssembledOfferResult:
    offer = CompliantDietOffer(
        rank=1,
        sku_id="RX-CAN-RENAL-01",
        diet_name="犬肾脏处方粮低磷配方 2kg",
        fused_score=0.92,
        calibrated_prob=0.61,
        permit_decision="APPROVED_ACTIVE",
        winning_permit_id="VET-2026-0001",
        requires_vet_rx=False,
        quarantine_epoch_id="QRN-202612-V1",
        allocated_units=10,
        allocations=(
            {"depot_id": "WH-SH-01", "allocated_units": 6 if not bad_quota_line else 5},
            {"depot_id": "WH-GZ-02", "allocated_units": 4},
        ),
    )
    blk_sku = "RX-CAN-RENAL-01" if duplicate_in_blocked else "RX-CAN-RENAL-OLD"
    blocked = BlockedOfferNotice(
        sku_id=blk_sku,
        diet_name="犬旧版肾脏处方粮",
        fused_score=0.65,
        block_stage="PERMIT_GATE",
        block_code="WINDOW_OVERLAP_CONFLICT",
        reason="批文生效窗重叠",
        details={},
    )
    return AssembledOfferResult(
        run_id="run-audit-001",
        query_id="Q-AUDIT-1",
        status_code="OK",
        cache_status="CACHE_MISS_COMPUTED",
        composite_version_hash="comp-hash-1",
        permit_epoch_id="permit-reg-v1",
        permit_epoch_hash="perm-hash-1",
        quarantine_epoch_id="QRN-202612-V1",
        quarantine_epoch_hash="qrn-hash-1",
        ood_rejected=False,
        ood_reason="",
        recalled_count=recalled_count,
        compliant_offers=(offer,),
        blocked_items=(blocked,),
        recall_eval={"status_code": "OK"},
    )


class TestVetRecallAudit(unittest.TestCase):
    def setUp(self) -> None:
        self.store = VetStoreDB(":memory:")
        self.service = VetRecallAuditService(store=self.store)

    def tearDown(self) -> None:
        self.store.close()

    def test_conservation_passes_when_recalled_equals_compliant_plus_blocked(self) -> None:
        assembled = _make_assembled(recalled_count=2)
        report = self.service.reconcile_and_record(assembled)
        self.assertTrue(report.conserved)
        self.assertTrue(report.conservation.count_equation_holds)
        self.assertTrue(report.conservation.disjoint_skus_hold)
        self.assertTrue(report.conservation.quota_lines_consistent)
        self.assertEqual(report.total_allocated_units, 10)
        self.assertEqual(report.block_code_counts, {"WINDOW_OVERLAP_CONFLICT": 1})

    def test_conservation_fails_when_count_equation_broken(self) -> None:
        assembled = _make_assembled(recalled_count=5)
        report = self.service.reconcile_and_record(assembled)
        self.assertFalse(report.conserved)
        self.assertFalse(report.conservation.count_equation_holds)

    def test_conservation_fails_when_sku_appears_in_both_compliant_and_blocked(self) -> None:
        assembled = _make_assembled(recalled_count=2, duplicate_in_blocked=True)
        report = self.service.reconcile_and_record(assembled)
        self.assertFalse(report.conserved)
        self.assertFalse(report.conservation.disjoint_skus_hold)
        self.assertEqual(report.conservation.overlapping_skus, ("RX-CAN-RENAL-01",))

    def test_conservation_fails_when_depot_line_sum_mismatches_offer_total(self) -> None:
        assembled = _make_assembled(recalled_count=2, bad_quota_line=True)
        report = self.service.reconcile_and_record(assembled)
        self.assertFalse(report.conserved)
        self.assertFalse(report.conservation.quota_lines_consistent)
        self.assertEqual(report.conservation.quota_mismatch_skus, ("RX-CAN-RENAL-01",))

    def test_sqlite_wal_persists_and_retrieves_audit_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "audit.sqlite3"
            store = VetStoreDB(db_file)
            svc = VetRecallAuditService(store)
            report = svc.reconcile_and_record(_make_assembled(recalled_count=2))
            fetched = svc.get_ledger_entry(report.run_id)
            self.assertIsNotNone(fetched)
            self.assertEqual(fetched["ledger_hash"], report.ledger_hash)
            self.assertEqual(len(svc.list_ledger_entries()), 1)
            summary = svc.ledger_summary()
            self.assertTrue(summary["all_conserved"])
            self.assertEqual(summary["total_recalled"], 2)
            self.assertEqual(store.journal_mode(), "wal")
            store.close()

    def test_atomic_json_export_writes_valid_json_matching_sha256(self) -> None:
        assembled = _make_assembled(recalled_count=2)
        report = self.service.reconcile_and_record(assembled)
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "nested" / "ledger_export.json"
            manifest = self.service.export_report_atomic(report, target, assembled=assembled)
            self.assertTrue(target.is_file())
            raw_bytes = target.read_bytes()
            actual_sha = hashlib.sha256(raw_bytes).hexdigest()
            self.assertEqual(manifest.file_sha256, actual_sha)
            loaded = json.loads(raw_bytes.decode("utf-8"))
            self.assertEqual(loaded["audit_report"]["ledger_hash"], report.ledger_hash)
            self.assertEqual(loaded["assembled_offers"]["run_id"], assembled.run_id)


if __name__ == "__main__":
    unittest.main()
