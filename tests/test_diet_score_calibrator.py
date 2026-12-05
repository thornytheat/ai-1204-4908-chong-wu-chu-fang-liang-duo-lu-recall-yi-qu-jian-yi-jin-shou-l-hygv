"""Unit tests for M2 diet_score_calibrator covering , , and ."""

from __future__ import annotations

import decimal
import json
import math
import unittest
from pathlib import Path

from pet_rx_recall.diet_score_calibrator.calibration_fusion import (
    stable_logsumexp,
    stable_softmax,
)
from pet_rx_recall.diet_score_calibrator.contracts import CalibrationConfig
from pet_rx_recall.diet_score_calibrator.service import DietScoreCalibratorService
from pet_rx_recall.symptom_channel_recall.contracts import (
    ChannelCandidate,
    ChannelRecallBundle,
    PetSymptomQuery,
    RecallEvalReport,
)
from pet_rx_recall.symptom_channel_recall.service import SymptomChannelRecallService

DATA_DIR = Path(__file__).resolve().parents[1] / "sample_data"


class TestDietScoreCalibrator(unittest.TestCase):
    def setUp(self) -> None:
        self.recall_svc = SymptomChannelRecallService.from_catalog_file(DATA_DIR / "rx_diet_catalog.json")
        self.calibrator = DietScoreCalibratorService(config=CalibrationConfig())
        with (DATA_DIR / "degraded_scenarios.json").open("r", encoding="utf-8") as handle:
            self.degraded = json.load(handle)

    def test_extreme_logits_logsumexp_and_softmax_decimal_parity(self) -> None:
        """Extreme logits ±350 and ±500 produce finite results matching Decimal oracle <1e-6."""
        logits = [500.0, 498.5, -500.0]
        lse = stable_logsumexp(logits)
        probs = stable_softmax(logits, temperature=1.0)
        self.assertTrue(math.isfinite(lse))
        self.assertTrue(all(math.isfinite(p) for p in probs))
        self.assertAlmostEqual(sum(probs), 1.0, places=9)

        # High-precision Decimal reference oracle
        with decimal.localcontext() as ctx:
            ctx.prec = 80
            shift = decimal.Decimal("500.0")
            exps = [(decimal.Decimal(str(x)) - shift).exp() for x in logits]
            ref_lse = float(shift + sum(exps).ln())
            ref_probs = [float(e / sum(exps)) for e in exps]

        self.assertLess(abs(lse - ref_lse), 1e-6)
        for p, rp in zip(probs, ref_probs):
            self.assertLess(abs(p - rp), 1e-6)

        agg = self.calibrator.aggregate_extreme_logits(self.degraded["extreme_logits_case"])
        self.assertTrue(math.isfinite(agg["logsumexp"]))
        self.assertAlmostEqual(sum(p["probability"] for p in agg["probabilities"]), 1.0, places=6)

    def test_channel_scale_distortion_500x_preserves_order(self) -> None:
        """Scaling one channel by 500x leaves RRF+quantile fused ranking strictly invariant."""
        query = PetSymptomQuery(
            query_id="Q-SCALE-500X",
            species="canine",
            weight_kg=14.0,
            weight_tier="medium",
            symptoms=("polydipsia", "polyuria", "elevated_creatinine", "renal"),
            target_nutrients={"low_phosphorus": 0.95, "restricted_protein": 0.85},
            destination_region="CN-310000",
        )
        base_bundle = self.recall_svc.recall(query)
        distorted_bundle = self.recall_svc.recall(query, scale_override={"clinic_repurchase": 500.0})

        base_fused = self.calibrator.fuse_bundle(base_bundle)
        distorted_fused = self.calibrator.fuse_bundle(distorted_bundle)

        self.assertEqual(
            [c.sku_id for c in base_fused.candidates],
            [c.sku_id for c in distorted_fused.candidates],
        )
        for c1, c2 in zip(base_fused.candidates, distorted_fused.candidates):
            self.assertAlmostEqual(c1.fused_score, c2.fused_score, places=6)

    def test_ips_debiasing_lifts_underexposed_tail_item(self) -> None:
        """IPS inverse propensity correction boosts high-efficacy diet buried at tail position."""
        dummy_eval = RecallEvalReport("OK", 1.0, 1.0, 1.0, 1.0, 1, 2, 0, "ok")
        cand_head = ChannelCandidate("RX-HEAD", "symptom_bm25", 10.0, 1, ("renal",), 1, 2.0)
        cand_tail = ChannelCandidate("RX-TAIL", "symptom_bm25", 9.8, 2, ("renal",), 12, 2.0)
        bundle = ChannelRecallBundle(
            query_id="Q-IPS",
            status_code="OK",
            species_supported=True,
            symptom_vocab_coverage=1.0,
            channels={
                "symptom_bm25": (cand_head, cand_tail),
                "nutrient_semantic": (
                    ChannelCandidate("RX-TAIL", "nutrient_semantic", 0.95, 1, ("renal",), 12, 2.0),
                    ChannelCandidate("RX-HEAD", "nutrient_semantic", 0.94, 2, ("renal",), 1, 2.0),
                ),
                "clinic_repurchase": (),
            },
            union_skus=("RX-HEAD", "RX-TAIL"),
            eval_report=dummy_eval,
        )
        no_ips = self.calibrator.fuse_bundle(bundle, enable_ips=False)
        with_ips = self.calibrator.fuse_bundle(bundle, enable_ips=True)
        ips_map = {c.sku_id: c.ips_factor for c in with_ips.candidates}
        self.assertGreater(ips_map["RX-TAIL"], ips_map["RX-HEAD"])
        self.assertEqual(with_ips.candidates[0].sku_id, "RX-TAIL")
        self.assertNotEqual(no_ips.candidates[0].fused_score, with_ips.candidates[0].fused_score)

    def test_temperature_scaling_reduces_calibration_ece(self) -> None:
        """Temperature scaling fit strictly reduces NLL and ECE on overconfident logits."""
        pairs = self.degraded["calibration_validation_pairs"]
        summary = self.calibrator.calibrate_temperature(pairs, update_active_temp=True)
        self.assertGreater(summary.fitted_temperature, 1.0)
        self.assertLess(summary.nll_after, summary.nll_before)
        self.assertLess(summary.ece_after, summary.ece_before)
        self.assertAlmostEqual(self.calibrator.config.temperature, summary.fitted_temperature, places=6)

    def test_ood_exotic_species_triggers_explicit_rejection(self) -> None:
        """Out-of-distribution exotic species triggers explicit OOD_REJECTED abstention."""
        ood_query = PetSymptomQuery.from_dict(self.degraded["ood_exotic_query"])
        bundle = self.recall_svc.recall(ood_query)
        result = self.calibrator.fuse_bundle(bundle)
        self.assertEqual(result.status_code, "OOD_REJECTED")
        self.assertTrue(result.ood_rejected)
        self.assertEqual(result.ood_reason, "UNSUPPORTED_EXOTIC_SPECIES")
        self.assertEqual(result.candidates, ())

    def test_low_symptom_coverage_triggers_ood_gate(self) -> None:
        """Known species with mostly unknown symptom vocabulary triggers coverage OOD rejection."""
        query = PetSymptomQuery(
            query_id="Q-LOW-COV",
            species="canine",
            weight_kg=10.0,
            weight_tier="medium",
            symptoms=("renal", "unknown_x1", "unknown_x2", "unknown_x3", "unknown_x4"),
            target_nutrients={"low_phosphorus": 0.9},
            destination_region="CN-310000",
        )
        bundle = self.recall_svc.recall(query)
        result = self.calibrator.fuse_bundle(bundle)
        self.assertTrue(result.ood_rejected)
        self.assertIn("LOW_SYMPTOM_COVERAGE", result.ood_reason)
        self.assertEqual(result.candidates, ())


if __name__ == "__main__":
    unittest.main()
