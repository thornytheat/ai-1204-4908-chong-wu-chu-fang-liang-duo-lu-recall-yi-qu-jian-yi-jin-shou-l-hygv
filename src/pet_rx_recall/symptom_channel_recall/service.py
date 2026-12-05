"""Public service facade for M1 multi-channel symptom recall."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Sequence

from pet_rx_recall.symptom_channel_recall.contracts import (
    ChannelRecallBundle,
    PetDietRecord,
    PetSymptomQuery,
    RecallEvalReport,
)
from pet_rx_recall.symptom_channel_recall.multi_channel_retriever import (
    MultiChannelRetriever,
    evaluate_recall_safe,
)


class SymptomChannelRecallService:
    """Loads veterinary diet catalog and executes multi-channel symptom recall."""

    def __init__(
        self,
        catalog: Sequence[PetDietRecord],
        top_k_per_channel: int = 8,
        bm25_k1: float = 1.35,
        bm25_b: float = 0.72,
        weight_tier_bonus: float = 0.18,
    ) -> None:
        self._catalog_list = list(catalog)
        self._catalog_by_sku = {item.sku_id: item for item in self._catalog_list}
        self._top_k = max(1, top_k_per_channel)
        self._retriever = MultiChannelRetriever(
            catalog=self._catalog_list,
            bm25_k1=bm25_k1,
            bm25_b=bm25_b,
            weight_tier_bonus=weight_tier_bonus,
        )

    @classmethod
    def from_catalog_file(
        cls,
        catalog_path: str | Path,
        policy: dict[str, Any] | None = None,
    ) -> SymptomChannelRecallService:
        with Path(catalog_path).open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        records = [PetDietRecord.from_dict(item) for item in payload.get("diets", [])]
        rc = (policy or {}).get("recall", {})
        return cls(
            catalog=records,
            top_k_per_channel=int(rc.get("top_k_per_channel", 8)),
            bm25_k1=float(rc.get("bm25_k1", 1.35)),
            bm25_b=float(rc.get("bm25_b", 0.72)),
            weight_tier_bonus=float(rc.get("weight_tier_bonus", 0.18)),
        )

    def get_diet(self, sku_id: str) -> PetDietRecord | None:
        return self._catalog_by_sku.get(sku_id)

    def list_diets(self) -> list[PetDietRecord]:
        return list(self._catalog_list)

    def recall(
        self,
        query: PetSymptomQuery,
        top_k: int | None = None,
        scale_override: dict[str, float] | None = None,
    ) -> ChannelRecallBundle:
        """Retrieve multi-channel candidates and compute empty-safe recall metrics."""
        limit = top_k if top_k is not None else self._top_k
        species_ok = query.species in self._retriever.known_species
        coverage = self._retriever.symptom_coverage(query)
        channels = self._retriever.retrieve_channels(query, top_k=limit, scale_override=scale_override)

        seen: list[str] = []
        for channel_name in ("symptom_bm25", "nutrient_semantic", "clinic_repurchase"):
            for cand in channels.get(channel_name, ()):
                if cand.sku_id not in seen:
                    seen.append(cand.sku_id)

        if not species_ok:
            status = "UNSUPPORTED_SPECIES"
        elif not seen:
            status = "ZERO_HITS"
        else:
            status = "OK"

        eval_report = evaluate_recall_safe(seen, query.ground_truth_skus, k=limit)
        return ChannelRecallBundle(
            query_id=query.query_id,
            status_code=status,
            species_supported=species_ok,
            symptom_vocab_coverage=coverage,
            channels=channels,
            union_skus=tuple(seen),
            eval_report=eval_report,
        )

    def evaluate_ranking(
        self,
        ranked_skus: Sequence[str],
        relevant_skus: Sequence[str],
        k: int = 5,
    ) -> RecallEvalReport:
        """Evaluate any ranked SKU list with  empty-safe semantics."""
        return evaluate_recall_safe(ranked_skus, relevant_skus, k=k)
