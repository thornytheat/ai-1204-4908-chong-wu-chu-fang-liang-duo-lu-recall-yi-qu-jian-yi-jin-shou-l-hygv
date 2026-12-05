"""M2: Multi-channel RRF/quantile fusion, temperature scaling, OOD rejection, and stable LogSumExp."""

from pet_rx_recall.diet_score_calibrator.contracts import (
    CalibratedDietCandidate,
    CalibrationConfig,
    CalibrationFitSummary,
    CalibrationFusionResult,
)
from pet_rx_recall.diet_score_calibrator.service import DietScoreCalibratorService

__all__ = [
    "CalibratedDietCandidate",
    "CalibrationConfig",
    "CalibrationFitSummary",
    "CalibrationFusionResult",
    "DietScoreCalibratorService",
]
