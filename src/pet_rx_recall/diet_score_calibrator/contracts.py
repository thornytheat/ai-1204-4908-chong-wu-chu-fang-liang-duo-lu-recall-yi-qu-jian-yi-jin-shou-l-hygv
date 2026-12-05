"""Data contracts for M2 multi-channel score calibration, fusion, and OOD gating."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class CalibrationConfig:
    """Hyperparameters controlling RRF/quantile fusion, IPS, temperature scaling, and OOD gate."""

    rrf_k: float = 45.0
    channel_weights: dict[str, float] = field(
        default_factory=lambda: {
            "symptom_bm25": 0.44,
            "nutrient_semantic": 0.34,
            "clinic_repurchase": 0.22,
        }
    )
    quantile_blend_alpha: float = 0.45
    ips_position_gamma: float = 0.65
    ips_min_propensity: float = 0.15
    temperature: float = 1.45
    ood_energy_threshold: float = -0.55
    ood_min_coverage: float = 0.35
    ece_bins: int = 5

    @classmethod
    def from_policy(cls, policy: dict[str, Any] | None = None) -> CalibrationConfig:
        cfg = (policy or {}).get("calibration", {})
        weights = cfg.get(
            "channel_weights",
            {"symptom_bm25": 0.44, "nutrient_semantic": 0.34, "clinic_repurchase": 0.22},
        )
        return cls(
            rrf_k=float(cfg.get("rrf_k", 45.0)),
            channel_weights={str(k): float(v) for k, v in weights.items()},
            quantile_blend_alpha=float(cfg.get("quantile_blend_alpha", 0.45)),
            ips_position_gamma=float(cfg.get("ips_position_gamma", 0.65)),
            ips_min_propensity=float(cfg.get("ips_min_propensity", 0.15)),
            temperature=float(cfg.get("default_temperature", 1.45)),
            ood_energy_threshold=float(cfg.get("ood_energy_threshold", -0.55)),
            ood_min_coverage=float(cfg.get("ood_min_coverage", 0.35)),
            ece_bins=max(2, int(cfg.get("ece_bins", 5))),
        )


@dataclass(frozen=True)
class CalibratedDietCandidate:
    """Fused and probability-calibrated diet candidate produced by M2."""

    sku_id: str
    fused_score: float
    rrf_component: float
    quantile_component: float
    ips_factor: float
    calibrated_prob: float
    raw_logit: float
    source_channels: tuple[str, ...]
    channel_ranks: dict[str, int]

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "fused_score": round(self.fused_score, 6),
            "rrf_component": round(self.rrf_component, 6),
            "quantile_component": round(self.quantile_component, 6),
            "ips_factor": round(self.ips_factor, 6),
            "calibrated_prob": round(self.calibrated_prob, 6),
            "raw_logit": round(self.raw_logit, 6),
            "source_channels": list(self.source_channels),
            "channel_ranks": dict(self.channel_ranks),
        }


@dataclass(frozen=True)
class CalibrationFitSummary:
    """Summary of temperature scaling calibration before vs after fitting."""

    fitted_temperature: float
    ece_before: float
    ece_after: float
    nll_before: float
    nll_after: float
    sample_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "fitted_temperature": round(self.fitted_temperature, 6),
            "ece_before": round(self.ece_before, 6),
            "ece_after": round(self.ece_after, 6),
            "nll_before": round(self.nll_before, 6),
            "nll_after": round(self.nll_after, 6),
            "sample_count": self.sample_count,
        }


@dataclass(frozen=True)
class CalibrationFusionResult:
    """Complete calibrated candidate ranking plus OOD rejection status."""

    query_id: str
    status_code: str
    ood_rejected: bool
    ood_reason: str
    energy_score: float
    temperature_used: float
    log_partition_z: float
    candidates: tuple[CalibratedDietCandidate, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "status_code": self.status_code,
            "ood_rejected": self.ood_rejected,
            "ood_reason": self.ood_reason,
            "energy_score": round(self.energy_score, 6),
            "temperature_used": round(self.temperature_used, 6),
            "log_partition_z": round(self.log_partition_z, 6),
            "candidates": [cand.to_dict() for cand in self.candidates],
        }
