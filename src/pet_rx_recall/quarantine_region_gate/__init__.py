"""M4: Epidemic quarantine region restriction registry and upstream cache invalidation."""

from pet_rx_recall.quarantine_region_gate.contracts import (
    QuarantineDecision,
    QuarantineEpoch,
    QuarantineRestriction,
    RegionHierarchyCycleError,
)
from pet_rx_recall.quarantine_region_gate.service import QuarantineRegionGateService

__all__ = [
    "QuarantineDecision",
    "QuarantineEpoch",
    "QuarantineRegionGateService",
    "QuarantineRestriction",
    "RegionHierarchyCycleError",
]
