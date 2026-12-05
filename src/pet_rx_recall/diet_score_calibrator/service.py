"""Public service facade for M2 diet score calibration and multi-channel fusion."""

from __future__ import annotations

from typing import Any, Sequence

from pet_rx_recall.diet_score_calibrator.calibration_fusion import (
    compute_ece,
    compute_ips_factor,
    fit_temperature_scaling,
    fuse_and_calibrate,
    stable_logsumexp,
    stable_softmax,
)
from pet_rx_recall.diet_score_calibrator.contracts import (
    CalibrationConfig,
    CalibrationFitSummary,
    CalibrationFusionResult,
)
from pet_rx_recall.symptom_channel_recall.contracts import ChannelRecallBundle


class DietScoreCalibratorService:
    """Service coordinating scale-invariant fusion, temperature calibration, and OOD gating."""

    def __init__(self, config: CalibrationConfig | None = None) -> None:
        self._config = config or CalibrationConfig()

    @classmethod
    def from_policy(cls, policy: dict[str, Any] | None = None) -> DietScoreCalibratorService:
        return cls(config=CalibrationConfig.from_policy(policy))

    @property
    def config(self) -> CalibrationConfig:
        return self._config

    def calibrate_temperature(
        self,
        validation_pairs: Sequence[dict[str, Any]],
        update_active_temp: bool = True,
    ) -> CalibrationFitSummary:
        """Fit optimal temperature T on validation pairs to reduce calibration ECE."""
        logits_batch = [list(pair["logits"]) for pair in validation_pairs]
        labels = [int(pair["label_idx"]) for pair in validation_pairs]
        summary = fit_temperature_scaling(logits_batch, labels, num_bins=self._config.ece_bins)
        if update_active_temp and summary.sample_count > 0:
            self._config = CalibrationConfig(
                rrf_k=self._config.rrf_k,
                channel_weights=dict(self._config.channel_weights),
                quantile_blend_alpha=self._config.quantile_blend_alpha,
                ips_position_gamma=self._config.ips_position_gamma,
                ips_min_propensity=self._config.ips_min_propensity,
                temperature=summary.fitted_temperature,
                ood_energy_threshold=self._config.ood_energy_threshold,
                ood_min_coverage=self._config.ood_min_coverage,
                ece_bins=self._config.ece_bins,
            )
        return summary

    def fuse_bundle(
        self,
        bundle: ChannelRecallBundle,
        enable_ips: bool = True,
    ) -> CalibrationFusionResult:
        """Run scale-invariant RRF/quantile fusion + IPS + OOD energy rejection."""
        return fuse_and_calibrate(bundle=bundle, config=self._config, enable_ips=enable_ips)

    def aggregate_extreme_logits(
        self,
        sku_logits: Sequence[dict[str, Any]],
        temperature: float | None = None,
    ) -> dict[str, Any]:
        """Compute stable LogSumExp and Softmax over extreme logits without overflow."""
        temp = self._config.temperature if temperature is None else float(temperature)
        logits = [float(item["logit"]) for item in sku_logits]
        skus = [str(item["sku_id"]) for item in sku_logits]
        lse = stable_logsumexp([x / max(temp, 1e-6) for x in logits])
        probs = stable_softmax(logits, temperature=temp)
        return {
            "temperature": round(temp, 6),
            "logsumexp": round(lse, 6),
            "probabilities": [
                {"sku_id": sku, "logit": logit, "probability": round(prob, 8)}
                for sku, logit, prob in zip(skus, logits, probs)
            ],
        }

    @staticmethod
    def evaluate_ece(
        logits_batch: Sequence[Sequence[float]],
        labels: Sequence[int],
        temperature: float = 1.0,
        num_bins: int = 5,
    ) -> float:
        return compute_ece(logits_batch, labels, temperature=temperature, num_bins=num_bins)

    @staticmethod
    def preview_ips_factor(historical_pos: int, gamma: float = 0.65) -> float:
        return compute_ips_factor(historical_pos, gamma=gamma)
