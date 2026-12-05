"""Core multi-channel retrieval engine (BM25 + nutrient cosine + clinic repurchase + )."""

from __future__ import annotations

import math
from collections import Counter
from typing import Iterable, Sequence

from pet_rx_recall.symptom_channel_recall.contracts import (
    ChannelCandidate,
    PetDietRecord,
    PetSymptomQuery,
    RecallEvalReport,
)


class MultiChannelRetriever:
    """Three-channel veterinary prescription diet retriever with safe imbalanced evaluation."""

    def __init__(
        self,
        catalog: Sequence[PetDietRecord],
        bm25_k1: float = 1.35,
        bm25_b: float = 0.72,
        weight_tier_bonus: float = 0.18,
    ) -> None:
        self._catalog: list[PetDietRecord] = list(catalog)
        self._by_sku: dict[str, PetDietRecord] = {item.sku_id: item for item in self._catalog}
        self._bm25_k1 = bm25_k1
        self._bm25_b = bm25_b
        self._weight_tier_bonus = weight_tier_bonus

        self._doc_tokens: dict[str, Counter[str]] = {}
        self._doc_lengths: dict[str, int] = {}
        self._doc_freq: Counter[str] = Counter()
        self._known_species: set[str] = set()
        self._known_symptoms: set[str] = set()

        for diet in self._catalog:
            combined = list(diet.symptom_tokens) + list(diet.indications)
            counts = Counter(combined)
            self._doc_tokens[diet.sku_id] = counts
            self._doc_lengths[diet.sku_id] = sum(counts.values())
            for term in counts:
                self._doc_freq[term] += 1
            self._known_species.update(diet.species)
            self._known_symptoms.update(combined)

        self._avg_doc_len = (
            sum(self._doc_lengths.values()) / len(self._catalog)
            if self._catalog
            else 1.0
        )

    @property
    def known_species(self) -> frozenset[str]:
        return frozenset(self._known_species)

    @property
    def known_symptoms(self) -> frozenset[str]:
        return frozenset(self._known_symptoms)

    def symptom_coverage(self, query: PetSymptomQuery) -> float:
        """Compute fraction of query symptom tokens recognized in the veterinary catalog."""
        if not query.symptoms:
            return 0.0
        hits = sum(1 for tok in query.symptoms if tok in self._known_symptoms)
        return hits / len(query.symptoms)

    def _idf(self, term: str) -> float:
        total_docs = len(self._catalog)
        df = self._doc_freq.get(term, 0)
        if total_docs == 0 or df == 0:
            return 0.0
        return math.log(1.0 + (total_docs - df + 0.5) / (df + 0.5))

    def _bm25_score(self, query: PetSymptomQuery, diet: PetDietRecord) -> tuple[float, tuple[str, ...]]:
        counts = self._doc_tokens.get(diet.sku_id, Counter())
        doc_len = self._doc_lengths.get(diet.sku_id, 0)
        if doc_len == 0 or not query.symptoms:
            return 0.0, ()

        score = 0.0
        matched: list[str] = []
        for term in dict.fromkeys(query.symptoms):
            tf = counts.get(term, 0)
            if tf <= 0:
                continue
            matched.append(term)
            idf = self._idf(term)
            denom = tf + self._bm25_k1 * (1.0 - self._bm25_b + self._bm25_b * (doc_len / max(self._avg_doc_len, 1e-9)))
            score += idf * (tf * (self._bm25_k1 + 1.0)) / max(denom, 1e-9)

        if score > 0.0 and query.weight_tier in diet.weight_tiers:
            score *= 1.0 + self._weight_tier_bonus
        return score, tuple(matched)

    @staticmethod
    def _cosine_similarity(vec_a: dict[str, float], vec_b: dict[str, float]) -> float:
        if not vec_a or not vec_b:
            return 0.0
        dot = sum(val * vec_b.get(key, 0.0) for key, val in vec_a.items())
        norm_a = math.sqrt(sum(val * val for val in vec_a.values()))
        norm_b = math.sqrt(sum(val * val for val in vec_b.values()))
        if norm_a <= 1e-12 or norm_b <= 1e-12:
            return 0.0
        return dot / (norm_a * norm_b)

    def retrieve_channels(
        self,
        query: PetSymptomQuery,
        top_k: int = 8,
        scale_override: dict[str, float] | None = None,
    ) -> dict[str, tuple[ChannelCandidate, ...]]:
        """Run symptom BM25, nutrient cosine, and clinic repurchase channels independently."""
        scales = scale_override or {}
        eligible = [diet for diet in self._catalog if query.species in diet.species]
        if not eligible:
            return {
                "symptom_bm25": (),
                "nutrient_semantic": (),
                "clinic_repurchase": (),
            }

        bm25_rows: list[tuple[float, PetDietRecord, tuple[str, ...]]] = []
        nutrient_rows: list[tuple[float, PetDietRecord, tuple[str, ...]]] = []
        clinic_rows: list[tuple[float, PetDietRecord, tuple[str, ...]]] = []

        bm25_scale = float(scales.get("symptom_bm25", 1.0))
        nutrient_scale = float(scales.get("nutrient_semantic", 1.0))
        clinic_scale = float(scales.get("clinic_repurchase", 1.0))

        for diet in eligible:
            bm25_val, matched = self._bm25_score(query, diet)
            if bm25_val > 0.0:
                bm25_rows.append((bm25_val * bm25_scale, diet, matched))

            cos_val = self._cosine_similarity(query.target_nutrients, diet.nutrient_vector)
            if cos_val > 0.0 and (bm25_val > 0.0 or len(query.target_nutrients) > 0):
                nutrient_rows.append((cos_val * nutrient_scale, diet, matched))

            if bm25_val > 0.0 or cos_val >= 0.45:
                affinity = math.log1p(max(0, diet.clinic_repurchase_count)) * (1.0 + 0.35 * len(matched))
                if query.weight_tier in diet.weight_tiers:
                    affinity *= 1.0 + 0.1 * self._weight_tier_bonus
                clinic_rows.append((affinity * clinic_scale, diet, matched))

        return {
            "symptom_bm25": self._pack_channel("symptom_bm25", bm25_rows, top_k),
            "nutrient_semantic": self._pack_channel("nutrient_semantic", nutrient_rows, top_k),
            "clinic_repurchase": self._pack_channel("clinic_repurchase", clinic_rows, top_k),
        }

    @staticmethod
    def _pack_channel(
        channel_name: str,
        rows: list[tuple[float, PetDietRecord, tuple[str, ...]]],
        top_k: int,
    ) -> tuple[ChannelCandidate, ...]:
        ordered = sorted(rows, key=lambda item: (-item[0], item[1].sku_id))[: max(1, top_k)]
        return tuple(
            ChannelCandidate(
                sku_id=diet.sku_id,
                channel=channel_name,
                raw_score=score,
                rank=idx,
                matched_symptoms=matched,
                historical_exposure_pos=diet.historical_exposure_pos,
                base_logit=diet.base_logit,
            )
            for idx, (score, diet, matched) in enumerate(ordered, start=1)
        )


def evaluate_recall_safe(
    ranked_skus: Sequence[str],
    relevant_skus: Iterable[str],
    k: int = 5,
) -> RecallEvalReport:
    """ safe ranking evaluator handling empty ground truth, zero hits, and all-negative buckets."""
    positives = set(relevant_skus)
    top_slice = list(ranked_skus[: max(1, k)])
    pos_count = len(positives)
    ret_count = len(top_slice)

    if pos_count == 0 and ret_count == 0:
        return RecallEvalReport(
            status_code="EMPTY_GROUND_TRUTH_AND_ZERO_HITS",
            recall_at_k=None,
            ndcg_at_k=None,
            mrr=None,
            pr_auc=None,
            positive_count=0,
            retrieved_count=0,
            empty_query_count=1,
            note="查询无标注正例且召回为空，跳过除零指标计算并返回显式空态码",
        )

    if pos_count == 0:
        return RecallEvalReport(
            status_code="ALL_NEGATIVE_BUCKET",
            recall_at_k=None,
            ndcg_at_k=None,
            mrr=None,
            pr_auc=None,
            positive_count=0,
            retrieved_count=ret_count,
            empty_query_count=1,
            note="全负样本查询无正例，拒绝输出虚假 1.0 准确率或除零异常",
        )

    if ret_count == 0:
        return RecallEvalReport(
            status_code="ZERO_HITS",
            recall_at_k=0.0,
            ndcg_at_k=0.0,
            mrr=0.0,
            pr_auc=0.0,
            positive_count=pos_count,
            retrieved_count=0,
            empty_query_count=1,
            note="召回通道命中为空，指标记 0.0 并累计空命中计数",
        )

    hits = 0
    dcg = 0.0
    mrr = 0.0
    ap_sum = 0.0
    for idx, sku in enumerate(top_slice, start=1):
        if sku in positives:
            hits += 1
            dcg += 1.0 / math.log2(idx + 1.0)
            if mrr == 0.0:
                mrr = 1.0 / idx
            ap_sum += hits / idx

    ideal_hits = min(pos_count, len(top_slice))
    idcg = sum(1.0 / math.log2(i + 1.0) for i in range(1, ideal_hits + 1))
    recall_k = hits / pos_count
    ndcg_k = dcg / idcg if idcg > 0.0 else 0.0
    pr_auc = ap_sum / pos_count

    return RecallEvalReport(
        status_code="OK",
        recall_at_k=recall_k,
        ndcg_at_k=ndcg_k,
        mrr=mrr,
        pr_auc=pr_auc,
        positive_count=pos_count,
        retrieved_count=ret_count,
        empty_query_count=0,
        note="正常完成多路召回排序评测",
    )
