"""Core offer synthesis combining calibrated recall, permit adjudication, and depot allocation."""

from __future__ import annotations

from typing import Sequence

from pet_rx_recall.diet_score_calibrator.contracts import CalibrationFusionResult
from pet_rx_recall.pet_offer_assembler.contracts import (
    AssembledOfferResult,
    BlockedOfferNotice,
    CompliantDietOffer,
)
from pet_rx_recall.quarantine_region_gate.contracts import QuarantineEpoch
from pet_rx_recall.symptom_channel_recall.contracts import (
    ChannelRecallBundle,
    PetDietRecord,
    PetSymptomQuery,
)
from pet_rx_recall.vet_permit_checker.contracts import PermitAdjudication, PermitEpochInfo
from pet_rx_recall.warehouse_lot_guard.contracts import WarehouseAllocationPlan


def synthesize_offers(
    run_id: str,
    query: PetSymptomQuery,
    recall_bundle: ChannelRecallBundle,
    calibration_result: CalibrationFusionResult,
    diet_lookup: dict[str, PetDietRecord],
    permit_results: dict[str, PermitAdjudication],
    warehouse_plans: dict[str, WarehouseAllocationPlan],
    permit_epoch: PermitEpochInfo,
    quarantine_epoch: QuarantineEpoch,
    composite_version_hash: str,
    cache_status: str,
) -> AssembledOfferResult:
    """Assemble compliant offers and interception notices preserving candidate conservation."""
    if calibration_result.ood_rejected:
        return AssembledOfferResult(
            run_id=run_id,
            query_id=query.query_id,
            status_code="OOD_REJECTED",
            cache_status=cache_status,
            composite_version_hash=composite_version_hash,
            permit_epoch_id=permit_epoch.epoch_id,
            permit_epoch_hash=permit_epoch.content_hash,
            quarantine_epoch_id=quarantine_epoch.epoch_id,
            quarantine_epoch_hash=quarantine_epoch.content_hash,
            ood_rejected=True,
            ood_reason=calibration_result.ood_reason,
            recalled_count=0,
            compliant_offers=(),
            blocked_items=(),
            recall_eval=recall_bundle.eval_report.to_dict(),
        )

    if not calibration_result.candidates:
        return AssembledOfferResult(
            run_id=run_id,
            query_id=query.query_id,
            status_code="ZERO_HITS",
            cache_status=cache_status,
            composite_version_hash=composite_version_hash,
            permit_epoch_id=permit_epoch.epoch_id,
            permit_epoch_hash=permit_epoch.content_hash,
            quarantine_epoch_id=quarantine_epoch.epoch_id,
            quarantine_epoch_hash=quarantine_epoch.content_hash,
            ood_rejected=False,
            ood_reason="",
            recalled_count=0,
            compliant_offers=(),
            blocked_items=(),
            recall_eval=recall_bundle.eval_report.to_dict(),
        )

    compliant: list[CompliantDietOffer] = []
    blocked: list[BlockedOfferNotice] = []
    offer_rank = 0

    for cand in calibration_result.candidates:
        diet = diet_lookup.get(cand.sku_id)
        diet_name = diet.name if diet else cand.sku_id
        adjudication = permit_results.get(cand.sku_id)

        if adjudication is None or not adjudication.allowed:
            blocked.append(
                BlockedOfferNotice(
                    sku_id=cand.sku_id,
                    diet_name=diet_name,
                    fused_score=cand.fused_score,
                    block_stage="PERMIT_GATE",
                    block_code=adjudication.decision_code if adjudication else "NO_PERMIT_REGISTERED",
                    reason=adjudication.reason if adjudication else "缺少批文核验结果",
                    details={
                        "winning_permit_id": adjudication.winning_permit_id if adjudication else None,
                        "rule_conflicts": list(adjudication.rule_conflicts) if adjudication else [],
                        "overlap_conflicts": (
                            [ov.to_dict() for ov in adjudication.overlap_conflicts]
                            if adjudication
                            else []
                        ),
                    },
                )
            )
            continue

        plan = warehouse_plans.get(cand.sku_id)
        if plan is None or not plan.fulfillable:
            block_codes = [blk.block_code for blk in plan.blocked_lots] if plan else ["NO_WAREHOUSE_LOT"]
            primary_code = (
                "QUARANTINE_REGION_BLOCKED"
                if "QUARANTINE_REGION_BLOCKED" in block_codes
                else (block_codes[0] if block_codes else "NO_ELIGIBLE_DEPOT")
            )
            reason_list = [f"{blk.depot_id}:{blk.reason}" for blk in plan.blocked_lots] if plan else ["无可用仓批"]
            blocked.append(
                BlockedOfferNotice(
                    sku_id=cand.sku_id,
                    diet_name=diet_name,
                    fused_score=cand.fused_score,
                    block_stage="QUARANTINE_OR_LOT_GATE",
                    block_code=primary_code,
                    reason="；".join(reason_list),
                    details={
                        "quarantine_epoch_id": quarantine_epoch.epoch_id,
                        "blocked_lots": [blk.to_dict() for blk in plan.blocked_lots] if plan else [],
                    },
                )
            )
            continue

        offer_rank += 1
        compliant.append(
            CompliantDietOffer(
                rank=offer_rank,
                sku_id=cand.sku_id,
                diet_name=diet_name,
                fused_score=cand.fused_score,
                calibrated_prob=cand.calibrated_prob,
                permit_decision=adjudication.decision_code,
                winning_permit_id=adjudication.winning_permit_id,
                requires_vet_rx=adjudication.requires_vet_rx,
                quarantine_epoch_id=plan.quarantine_epoch_id,
                allocated_units=plan.allocated_total,
                allocations=tuple(line.to_dict() for line in plan.allocations),
            )
        )

    recalled_count = len(calibration_result.candidates)
    status = "OK" if compliant else "ALL_BLOCKED"
    return AssembledOfferResult(
        run_id=run_id,
        query_id=query.query_id,
        status_code=status,
        cache_status=cache_status,
        composite_version_hash=composite_version_hash,
        permit_epoch_id=permit_epoch.epoch_id,
        permit_epoch_hash=permit_epoch.content_hash,
        quarantine_epoch_id=quarantine_epoch.epoch_id,
        quarantine_epoch_hash=quarantine_epoch.content_hash,
        ood_rejected=False,
        ood_reason="",
        recalled_count=recalled_count,
        compliant_offers=tuple(compliant),
        blocked_items=tuple(blocked),
        recall_eval=recall_bundle.eval_report.to_dict(),
    )


def summarize_block_reasons(blocked_items: Sequence[BlockedOfferNotice]) -> dict[str, int]:
    """Count blocked items by block_code for concise diagnostic reporting."""
    counts: dict[str, int] = {}
    for item in blocked_items:
        counts[item.block_code] = counts.get(item.block_code, 0) + 1
    return counts
