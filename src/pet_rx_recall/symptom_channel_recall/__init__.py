"""M1: Pet symptom, weight, and species multi-channel recall with empty-hit safe metrics."""

from pet_rx_recall.symptom_channel_recall.contracts import (
    ChannelCandidate,
    ChannelRecallBundle,
    PetDietRecord,
    PetSymptomQuery,
    RecallEvalReport,
)
from pet_rx_recall.symptom_channel_recall.service import SymptomChannelRecallService

__all__ = [
    "ChannelCandidate",
    "ChannelRecallBundle",
    "PetDietRecord",
    "PetSymptomQuery",
    "RecallEvalReport",
    "SymptomChannelRecallService",
]
