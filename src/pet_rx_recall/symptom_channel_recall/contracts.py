"""Data contracts for M1 multi-channel veterinary prescription diet recall."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class PetDietRecord:
    """Catalog entry for a veterinary prescription diet SKU."""

    sku_id: str
    name: str
    species: tuple[str, ...]
    weight_tiers: tuple[str, ...]
    indications: tuple[str, ...]
    symptom_tokens: tuple[str, ...]
    nutrient_vector: dict[str, float]
    protein_sources: tuple[str, ...]
    clinic_repurchase_count: int
    historical_exposure_pos: int
    base_logit: float
    warehouse_lots: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> PetDietRecord:
        return cls(
            sku_id=str(raw["sku_id"]).strip(),
            name=str(raw["name"]).strip(),
            species=tuple(str(item).lower().strip() for item in raw.get("species", [])),
            weight_tiers=tuple(str(item).lower().strip() for item in raw.get("weight_tiers", [])),
            indications=tuple(str(item).lower().strip() for item in raw.get("indications", [])),
            symptom_tokens=tuple(str(item).lower().strip() for item in raw.get("symptom_tokens", [])),
            nutrient_vector={str(k): float(v) for k, v in raw.get("nutrient_vector", {}).items()},
            protein_sources=tuple(str(item).lower().strip() for item in raw.get("protein_sources", [])),
            clinic_repurchase_count=int(raw.get("clinic_repurchase_count", 0)),
            historical_exposure_pos=max(1, int(raw.get("historical_exposure_pos", 1))),
            base_logit=float(raw.get("base_logit", 0.0)),
            warehouse_lots=tuple(dict(lot) for lot in raw.get("warehouse_lots", [])),
        )


@dataclass(frozen=True)
class PetSymptomQuery:
    """Structured clinical query submitted by a pet owner or veterinary clinician."""

    query_id: str
    species: str
    weight_kg: float
    weight_tier: str
    symptoms: tuple[str, ...]
    target_nutrients: dict[str, float]
    destination_region: str
    requested_units: int = 1
    eval_timestamp: str = "2026-12-04T08:00:00Z"
    ground_truth_skus: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> PetSymptomQuery:
        return cls(
            query_id=str(raw["query_id"]).strip(),
            species=str(raw["species"]).lower().strip(),
            weight_kg=float(raw.get("weight_kg", 5.0)),
            weight_tier=str(raw.get("weight_tier", "medium")).lower().strip(),
            symptoms=tuple(str(tok).lower().strip() for tok in raw.get("symptoms", []) if str(tok).strip()),
            target_nutrients={str(k): float(v) for k, v in raw.get("target_nutrients", {}).items()},
            destination_region=str(raw.get("destination_region", "CN-310000")).strip(),
            requested_units=max(1, int(raw.get("requested_units", 1))),
            eval_timestamp=str(raw.get("eval_timestamp", "2026-12-04T08:00:00Z")).strip(),
            ground_truth_skus=tuple(str(s).strip() for s in raw.get("ground_truth_skus", []) if str(s).strip()),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "species": self.species,
            "weight_kg": self.weight_kg,
            "weight_tier": self.weight_tier,
            "symptoms": list(self.symptoms),
            "target_nutrients": dict(self.target_nutrients),
            "destination_region": self.destination_region,
            "requested_units": self.requested_units,
            "eval_timestamp": self.eval_timestamp,
            "ground_truth_skus": list(self.ground_truth_skus),
        }


@dataclass(frozen=True)
class ChannelCandidate:
    """Single SKU hit produced by one retrieval channel."""

    sku_id: str
    channel: str
    raw_score: float
    rank: int
    matched_symptoms: tuple[str, ...]
    historical_exposure_pos: int
    base_logit: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "sku_id": self.sku_id,
            "channel": self.channel,
            "raw_score": round(self.raw_score, 6),
            "rank": self.rank,
            "matched_symptoms": list(self.matched_symptoms),
            "historical_exposure_pos": self.historical_exposure_pos,
            "base_logit": round(self.base_logit, 6),
        }


@dataclass(frozen=True)
class RecallEvalReport:
    """Empty-safe retrieval quality evaluation metrics."""

    status_code: str
    recall_at_k: float | None
    ndcg_at_k: float | None
    mrr: float | None
    pr_auc: float | None
    positive_count: int
    retrieved_count: int
    empty_query_count: int
    note: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "status_code": self.status_code,
            "recall_at_k": None if self.recall_at_k is None else round(self.recall_at_k, 6),
            "ndcg_at_k": None if self.ndcg_at_k is None else round(self.ndcg_at_k, 6),
            "mrr": None if self.mrr is None else round(self.mrr, 6),
            "pr_auc": None if self.pr_auc is None else round(self.pr_auc, 6),
            "positive_count": self.positive_count,
            "retrieved_count": self.retrieved_count,
            "empty_query_count": self.empty_query_count,
            "note": self.note,
        }


@dataclass(frozen=True)
class ChannelRecallBundle:
    """Aggregated multi-channel retrieval output for one pet clinical query."""

    query_id: str
    status_code: str
    species_supported: bool
    symptom_vocab_coverage: float
    channels: dict[str, tuple[ChannelCandidate, ...]]
    union_skus: tuple[str, ...]
    eval_report: RecallEvalReport

    def to_dict(self) -> dict[str, Any]:
        return {
            "query_id": self.query_id,
            "status_code": self.status_code,
            "species_supported": self.species_supported,
            "symptom_vocab_coverage": round(self.symptom_vocab_coverage, 6),
            "channels": {
                name: [cand.to_dict() for cand in cands]
                for name, cands in self.channels.items()
            },
            "union_skus": list(self.union_skus),
            "eval_report": self.eval_report.to_dict(),
        }
