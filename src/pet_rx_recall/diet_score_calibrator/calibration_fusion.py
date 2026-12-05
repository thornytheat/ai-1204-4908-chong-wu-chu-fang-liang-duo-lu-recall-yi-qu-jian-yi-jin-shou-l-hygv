"""Core calibration, RRF/quantile fusion, IPS debiasing, and LogSumExp math (/44/50)."""

from __future__ import annotations

import math
from typing import Sequence

from pet_rx_recall.diet_score_calibrator.contracts import (
    CalibratedDietCandidate,
    CalibrationConfig,
    CalibrationFitSummary,
    CalibrationFusionResult,
)
from pet_rx_recall.symptom_channel_recall.contracts import (
    ChannelCandidate,
    ChannelRecallBundle,
)


def stable_logsumexp(values: Sequence[float]) -> float:
    """Shift-invariant LogSumExp resilient to ±500 logits without overflow/underflow."""
    if not values:
        return float("-inf")
    peak = max(values)
    if math.isinf(peak):
        return peak
    shifted_sum = sum(math.exp(val - peak) for val in values)
    return peak + math.log(shifted_sum)


def stable_softmax(logits: Sequence[float], temperature: float = 1.0) -> list[float]:
    """Numerically stable temperature-scaled Softmax using max-shift reduction."""
    if not logits:
        return []
    safe_temp = max(float(temperature), 1e-6)
    scaled = [float(x) / safe_temp for x in logits]
    lse = stable_logsumexp(scaled)
    probs = [math.exp(val - lse) for val in scaled]
    total = sum(probs)
    if total <= 0.0 or not math.isfinite(total):
        return [1.0 / len(logits)] * len(logits)
    return [p / total for p in probs]


def compute_ece(
    logits_batch: Sequence[Sequence[float]],
    labels: Sequence[int],
    temperature: float = 1.0,
    num_bins: int = 5,
) -> float:
    """Compute Expected Calibration Error (ECE) over probability confidence bins."""
    if not logits_batch or len(logits_batch) != len(labels):
        return 0.0
    bin_count = max(2, num_bins)
    bins: list[list[tuple[float, float]]] = [[] for _ in range(bin_count)]

    for logits, label_idx in zip(logits_batch, labels):
        probs = stable_softmax(logits, temperature=temperature)
        pred_idx = max(range(len(probs)), key=lambda idx: probs[idx])
        conf = probs[pred_idx]
        correct = 1.0 if pred_idx == label_idx else 0.0
        bucket = min(bin_count - 1, int(conf * bin_count))
        bins[bucket].append((conf, correct))

    n_total = len(labels)
    ece = 0.0
    for bucket_items in bins:
        if not bucket_items:
            continue
        avg_conf = sum(c for c, _ in bucket_items) / len(bucket_items)
        avg_acc = sum(a for _, a in bucket_items) / len(bucket_items)
        ece += (len(bucket_items) / n_total) * abs(avg_acc - avg_conf)
    return ece


def compute_nll(
    logits_batch: Sequence[Sequence[float]],
    labels: Sequence[int],
    temperature: float = 1.0,
) -> float:
    """Compute mean negative log-likelihood for temperature scaling optimization."""
    if not logits_batch or len(logits_batch) != len(labels):
        return 0.0
    safe_temp = max(float(temperature), 1e-6)
    total_loss = 0.0
    for logits, label_idx in zip(logits_batch, labels):
        scaled = [float(x) / safe_temp for x in logits]
        lse = stable_logsumexp(scaled)
        total_loss += lse - scaled[label_idx]
    return total_loss / len(labels)


def fit_temperature_scaling(
    logits_batch: Sequence[Sequence[float]],
    labels: Sequence[int],
    num_bins: int = 5,
) -> CalibrationFitSummary:
    """Fit scalar temperature T minimizing NLL via coarse-to-fine grid search."""
    if not logits_batch or len(logits_batch) != len(labels):
        return CalibrationFitSummary(
            fitted_temperature=1.0,
            ece_before=0.0,
            ece_after=0.0,
            nll_before=0.0,
            nll_after=0.0,
            sample_count=0,
        )

    nll_before = compute_nll(logits_batch, labels, temperature=1.0)
    ece_before = compute_ece(logits_batch, labels, temperature=1.0, num_bins=num_bins)

    best_temp = 1.0
    best_nll = nll_before
    # Coarse sweep over [0.25, 6.0]
    for step in range(5, 121):
        cand_t = step * 0.05
        loss = compute_nll(logits_batch, labels, temperature=cand_t)
        if loss < best_nll:
            best_nll = loss
            best_temp = cand_t

    # Fine refinement around best_temp
    low = max(0.15, best_temp - 0.1)
    high = best_temp + 0.1
    for step in range(41):
        cand_t = low + (high - low) * (step / 40.0)
        loss = compute_nll(logits_batch, labels, temperature=cand_t)
        if loss < best_nll:
            best_nll = loss
            best_temp = cand_t

    ece_after = compute_ece(logits_batch, labels, temperature=best_temp, num_bins=num_bins)
    return CalibrationFitSummary(
        fitted_temperature=best_temp,
        ece_before=ece_before,
        ece_after=ece_after,
        nll_before=nll_before,
        nll_after=best_nll,
        sample_count=len(labels),
    )


def _empirical_quantiles(cands: Sequence[ChannelCandidate]) -> dict[str, float]:
    """Map strictly monotonic raw scores in one channel into scale-invariant [0, 1] quantiles."""
    n = len(cands)
    if n == 0:
        return {}
    if n == 1:
        return {cands[0].sku_id: 1.0}
    ordered = sorted(cands, key=lambda c: (c.raw_score, c.sku_id))
    result: dict[str, float] = {}
    for idx, cand in enumerate(ordered):
        result[cand.sku_id] = (idx + 1.0) / n
    return result


def compute_ips_factor(
    historical_pos: int,
    gamma: float = 0.65,
    min_propensity: float = 0.15,
) -> float:
    """Inverse Propensity Scoring correction factor for historical exposure position bias."""
    pos = max(1, int(historical_pos))
    propensity = max(min_propensity, 1.0 / (pos ** gamma))
    # Bounded mild uplift normalized around position 1
    raw_ips = 1.0 / propensity
    return 1.0 + 0.18 * math.log1p(raw_ips - 1.0)


def fuse_and_calibrate(
    bundle: ChannelRecallBundle,
    config: CalibrationConfig,
    enable_ips: bool = True,
) -> CalibrationFusionResult:
    """Fuse multi-channel hits via scale-invariant RRF+Quantile+IPS and apply OOD/temperature gating."""
    if not bundle.species_supported:
        return CalibrationFusionResult(
            query_id=bundle.query_id,
            status_code="OOD_REJECTED",
            ood_rejected=True,
            ood_reason="UNSUPPORTED_EXOTIC_SPECIES",
            energy_score=0.0,
            temperature_used=config.temperature,
            log_partition_z=float("-inf"),
            candidates=(),
        )

    if not bundle.union_skus:
        return CalibrationFusionResult(
            query_id=bundle.query_id,
            status_code="EMPTY_CANDIDATES",
            ood_rejected=bundle.symptom_vocab_coverage < config.ood_min_coverage,
            ood_reason="ZERO_CHANNEL_HITS_OOD"
            if bundle.symptom_vocab_coverage < config.ood_min_coverage
            else "NO_MATCHING_DIETS",
            energy_score=0.0,
            temperature_used=config.temperature,
            log_partition_z=float("-inf"),
            candidates=(),
        )

    channel_quantiles: dict[str, dict[str, float]] = {
        ch_name: _empirical_quantiles(cands)
        for ch_name, cands in bundle.channels.items()
    }

    sku_meta: dict[str, dict[str, object]] = {}
    for ch_name, cands in bundle.channels.items():
        ch_weight = config.channel_weights.get(ch_name, 0.2)
        q_map = channel_quantiles.get(ch_name, {})
        for cand in cands:
            entry = sku_meta.setdefault(
                cand.sku_id,
                {
                    "rrf": 0.0,
                    "quantile": 0.0,
                    "weight_sum": 0.0,
                    "pos": cand.historical_exposure_pos,
                    "base_logit": cand.base_logit,
                    "channels": [],
                    "ranks": {},
                },
            )
            entry["rrf"] = float(entry["rrf"]) + ch_weight / (config.rrf_k + cand.rank)
            entry["quantile"] = float(entry["quantile"]) + ch_weight * q_map.get(cand.sku_id, 0.0)
            entry["weight_sum"] = float(entry["weight_sum"]) + ch_weight
            channels_list = entry["channels"]
            if isinstance(channels_list, list):
                channels_list.append(ch_name)
            ranks_map = entry["ranks"]
            if isinstance(ranks_map, dict):
                ranks_map[ch_name] = cand.rank

    raw_rows: list[tuple[str, float, float, float, float, float, tuple[str, ...], dict[str, int]]] = []
    alpha = max(0.0, min(1.0, config.quantile_blend_alpha))
    rrf_norm_scale = config.rrf_k + 1.0

    for sku_id, meta in sku_meta.items():
        rrf_val = float(meta["rrf"]) * rrf_norm_scale
        q_val = float(meta["quantile"])
        blended = (1.0 - alpha) * rrf_val + alpha * q_val
        ips_factor = (
            compute_ips_factor(
                int(meta["pos"]),
                gamma=config.ips_position_gamma,
                min_propensity=config.ips_min_propensity,
            )
            if enable_ips
            else 1.0
        )
        fused = blended * ips_factor
        # Construct evidence logit combining fused score and base clinical prior
        logit = float(meta["base_logit"]) * 0.45 + fused * 3.2
        raw_rows.append(
            (
                sku_id,
                fused,
                rrf_val,
                q_val,
                ips_factor,
                logit,
                tuple(meta["channels"]),  # type: ignore[arg-type]
                dict(meta["ranks"]),  # type: ignore[arg-type]
            )
        )

    raw_rows.sort(key=lambda row: (-row[1], row[0]))
    logits = [row[5] for row in raw_rows]
    safe_temp = max(config.temperature, 1e-6)
    scaled_logits = [val / safe_temp for val in logits]
    log_z = stable_logsumexp(scaled_logits)
    energy = -safe_temp * log_z
    probs = stable_softmax(logits, temperature=safe_temp)

    ood_rejected = False
    ood_reason = ""
    if bundle.symptom_vocab_coverage < config.ood_min_coverage:
        ood_rejected = True
        ood_reason = f"LOW_SYMPTOM_COVERAGE({bundle.symptom_vocab_coverage:.2f}<{config.ood_min_coverage:.2f})"
    elif energy > config.ood_energy_threshold:
        ood_rejected = True
        ood_reason = f"HIGH_OOD_ENERGY({energy:.4f}>{config.ood_energy_threshold:.4f})"

    calibrated = tuple(
        CalibratedDietCandidate(
            sku_id=row[0],
            fused_score=row[1],
            rrf_component=row[2],
            quantile_component=row[3],
            ips_factor=row[4],
            calibrated_prob=prob,
            raw_logit=row[5],
            source_channels=row[6],
            channel_ranks=row[7],
        )
        for row, prob in zip(raw_rows, probs)
    )

    return CalibrationFusionResult(
        query_id=bundle.query_id,
        status_code="OOD_REJECTED" if ood_rejected else "OK",
        ood_rejected=ood_rejected,
        ood_reason=ood_reason,
        energy_score=energy,
        temperature_used=safe_temp,
        log_partition_z=log_z,
        candidates=() if ood_rejected else calibrated,
    )
