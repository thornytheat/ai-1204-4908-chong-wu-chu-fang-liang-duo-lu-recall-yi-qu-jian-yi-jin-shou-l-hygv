"""M3: Veterinary approval permit validity, overlap conflict, and priority adjudication."""

from pet_rx_recall.vet_permit_checker.contracts import (
    OverlapWindowConflict,
    PermitAdjudication,
    PermitEpochInfo,
    VetPermitRecord,
)
from pet_rx_recall.vet_permit_checker.service import VetPermitCheckerService

__all__ = [
    "OverlapWindowConflict",
    "PermitAdjudication",
    "PermitEpochInfo",
    "VetPermitCheckerService",
    "VetPermitRecord",
]
