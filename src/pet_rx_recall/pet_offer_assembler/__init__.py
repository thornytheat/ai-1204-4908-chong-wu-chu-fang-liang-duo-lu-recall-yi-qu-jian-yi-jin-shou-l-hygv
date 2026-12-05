"""M6: Compliant prescription diet offer assembly with version-hash cache invalidation."""

from pet_rx_recall.pet_offer_assembler.contracts import (
    AssembledOfferResult,
    BlockedOfferNotice,
    CompliantDietOffer,
)
from pet_rx_recall.pet_offer_assembler.service import PetOfferAssemblerService

__all__ = [
    "AssembledOfferResult",
    "BlockedOfferNotice",
    "CompliantDietOffer",
    "PetOfferAssemblerService",
]
