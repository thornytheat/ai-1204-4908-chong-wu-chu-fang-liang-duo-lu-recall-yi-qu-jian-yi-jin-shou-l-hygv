"""Unit tests for M1 symptom_channel_recall including  empty-hit safe metrics."""

from __future__ import annotations

import unittest
from pathlib import Path

from pet_rx_recall.symptom_channel_recall.contracts import PetSymptomQuery
from pet_rx_recall.symptom_channel_recall.service import SymptomChannelRecallService

DATA_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestSymptomChannelRecall(unittest.TestCase):
    def setUp(self) -> None:
        self.service = SymptomChannelRecallService.from_catalog_file(DATA_DIR / "rx_diet_catalog.json")

    def test_canine_renal_three_channel_retrieval(self) -> None:
        query = PetSymptomQuery(
            query_id="Q-T1",
            species="canine",
            weight_kg=12.0,
            weight_tier="medium",
            symptoms=("polydipsia", "polyuria", "elevated_creatinine", "renal", "low_phosphorus"),
            target_nutrients={"low_phosphorus": 0.95, "restricted_protein": 0.85},
            destination_region="CN-310000",
            ground_truth_skus=("RX-CAN-RENAL-01", "RX-CAN-RENAL-02"),
        )
        bundle = self.service.recall(query)
        self.assertEqual(bundle.status_code, "OK")
        self.assertTrue(bundle.species_supported)
        self.assertIn("RX-CAN-RENAL-01", bundle.union_skus)
        self.assertEqual(bundle.channels["symptom_bm25"][0].sku_id, "RX-CAN-RENAL-01")
        self.assertGreater(len(bundle.channels["nutrient_semantic"]), 0)
        self.assertGreater(len(bundle.channels["clinic_repurchase"]), 0)
        self.assertEqual(bundle.eval_report.status_code, "OK")
        self.assertAlmostEqual(bundle.eval_report.recall_at_k or 0.0, 1.0, places=4)

    def test_species_isolation_prevents_feline_canine_bleed(self) -> None:
        query = PetSymptomQuery(
            query_id="Q-T2",
            species="feline",
            weight_kg=4.2,
            weight_tier="small",
            symptoms=("dysuria", "hematuria", "struvite", "urinary"),
            target_nutrients={"urinary_acidifier": 0.96},
            destination_region="CN-440100",
        )
        bundle = self.service.recall(query)
        self.assertEqual(bundle.status_code, "OK")
        for sku in bundle.union_skus:
            self.assertTrue(sku.startswith("RX-FEL-"), msg=f"Unexpected non-feline SKU {sku}")

    def test_empty_ground_truth_and_zero_hits_no_zero_division(self) -> None:
        """Empty hits and empty ground truth return explicit status codes without ZeroDivisionError."""
        query = PetSymptomQuery(
            query_id="Q-EMPTY-GUARD_43",
            species="canine",
            weight_kg=10.0,
            weight_tier="medium",
            symptoms=("nonexistent_quantum_symptom", "alien_rash"),
            target_nutrients={},
            destination_region="CN-310000",
            ground_truth_skus=(),
        )
        bundle = self.service.recall(query)
        self.assertEqual(bundle.status_code, "ZERO_HITS")
        self.assertEqual(bundle.union_skus, ())
        self.assertEqual(bundle.eval_report.status_code, "EMPTY_GROUND_TRUTH_AND_ZERO_HITS")
        self.assertIsNone(bundle.eval_report.ndcg_at_k)
        self.assertEqual(bundle.eval_report.empty_query_count, 1)

    def test_all_negative_bucket_refuses_fake_perfect_score(self) -> None:
        """All-negative ground truth with non-empty retrieval never reports fake 1.0 score."""
        report = self.service.evaluate_ranking(
            ranked_skus=["RX-CAN-RENAL-01", "RX-CAN-RENAL-02"],
            relevant_skus=[],
            k=5,
        )
        self.assertEqual(report.status_code, "ALL_NEGATIVE_BUCKET")
        self.assertIsNone(report.recall_at_k)
        self.assertIsNone(report.pr_auc)
        self.assertEqual(report.retrieved_count, 2)
        self.assertEqual(report.empty_query_count, 1)

    def test_zero_hits_with_positives_returns_zero_metrics(self) -> None:
        """Positive ground truth with empty retrieved list returns 0.0 metrics cleanly."""
        report = self.service.evaluate_ranking(
            ranked_skus=[],
            relevant_skus=["RX-CAN-RENAL-01"],
            k=5,
        )
        self.assertEqual(report.status_code, "ZERO_HITS")
        self.assertEqual(report.recall_at_k, 0.0)
        self.assertEqual(report.ndcg_at_k, 0.0)
        self.assertEqual(report.mrr, 0.0)
        self.assertEqual(report.pr_auc, 0.0)
        self.assertEqual(report.empty_query_count, 1)

    def test_unsupported_exotic_species_sets_flag_and_zero_coverage(self) -> None:
        query = PetSymptomQuery(
            query_id="Q-EXOTIC",
            species="axolotl",
            weight_kg=0.2,
            weight_tier="exotic",
            symptoms=("gill_necrosis", "buoyancy_loss"),
            target_nutrients={"low_phosphorus": 0.1},
            destination_region="CN-310000",
        )
        bundle = self.service.recall(query)
        self.assertEqual(bundle.status_code, "UNSUPPORTED_SPECIES")
        self.assertFalse(bundle.species_supported)
        self.assertEqual(bundle.symptom_vocab_coverage, 0.0)
        self.assertEqual(bundle.union_skus, ())


if __name__ == "__main__":
    unittest.main()
