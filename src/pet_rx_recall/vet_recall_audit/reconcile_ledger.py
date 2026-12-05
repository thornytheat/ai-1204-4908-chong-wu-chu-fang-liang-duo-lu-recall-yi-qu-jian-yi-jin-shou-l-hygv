"""Core candidate conservation verifier and audit ledger builder for M7."""

from __future__ import annotations

import datetime as dt
from collections import Counter
from typing import Any

from pet_rx_recall.core.vet_store_db import canonical_sha256
from pet_rx_recall.pet_offer_assembler.contracts import AssembledOfferResult
from pet_rx_recall.vet_recall_audit.contracts import (
    AuditReconciliationReport,
    ConservationCheckDetail,
)


def verify_candidate_conservation(assembled: AssembledOfferResult) -> ConservationCheckDetail:
    """Verify recalled_count == compliant_count + blocked_count, SKU disjointness, and depot sums."""
    compliant_skus = [item.sku_id for item in assembled.compliant_offers]
    blocked_skus = [item.sku_id for item in assembled.blocked_items]

    compliant_counts = Counter(compliant_skus)
    blocked_counts = Counter(blocked_skus)
    duplicates = sorted(
        {sku for sku, cnt in compliant_counts.items() if cnt > 1}
        | {sku for sku, cnt in blocked_counts.items() if cnt > 1}
    )
    overlaps = sorted(set(compliant_skus) & set(blocked_skus))

    quota_mismatches: list[str] = []
    for offer in assembled.compliant_offers:
        line_sum = sum(int(line.get("allocated_units", 0)) for line in offer.allocations)
        if line_sum != offer.allocated_units:
            quota_mismatches.append(offer.sku_id)

    compliant_n = len(assembled.compliant_offers)
    blocked_n = len(assembled.blocked_items)
    equation_ok = assembled.recalled_count == (compliant_n + blocked_n)
    disjoint_ok = (not duplicates) and (not overlaps)
    quota_ok = not quota_mismatches

    return ConservationCheckDetail(
        recalled_count=assembled.recalled_count,
        compliant_count=compliant_n,
        blocked_count=blocked_n,
        count_equation_holds=equation_ok,
        disjoint_skus_hold=disjoint_ok,
        quota_lines_consistent=quota_ok,
        duplicate_skus=tuple(duplicates),
        overlapping_skus=tuple(overlaps),
        quota_mismatch_skus=tuple(sorted(quota_mismatches)),
    )


def build_reconciliation_report(
    assembled: AssembledOfferResult,
    created_at: str | None = None,
) -> AuditReconciliationReport:
    """Assemble a tamper-evident reconciliation report from an M6 AssembledOfferResult."""
    ts = created_at or dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
    conservation = verify_candidate_conservation(assembled)

    stage_counts: dict[str, int] = {}
    code_counts: dict[str, int] = {}
    for blk in assembled.blocked_items:
        stage_counts[blk.block_stage] = stage_counts.get(blk.block_stage, 0) + 1
        code_counts[blk.block_code] = code_counts.get(blk.block_code, 0) + 1

    total_units = sum(offer.allocated_units for offer in assembled.compliant_offers)
    conserved = (
        conservation.count_equation_holds
        and conservation.disjoint_skus_hold
        and conservation.quota_lines_consistent
    )

    hash_basis: dict[str, Any] = {
        "run_id": assembled.run_id,
        "query_id": assembled.query_id,
        "permit_epoch_hash": assembled.permit_epoch_hash,
        "quarantine_epoch_hash": assembled.quarantine_epoch_hash,
        "composite_version_hash": assembled.composite_version_hash,
        "conservation": conservation.to_dict(),
        "block_stage_counts": stage_counts,
        "block_code_counts": code_counts,
        "total_allocated_units": total_units,
        "compliant_skus": [o.sku_id for o in assembled.compliant_offers],
        "blocked_skus": [b.sku_id for b in assembled.blocked_items],
    }
    ledger_hash = canonical_sha256(hash_basis)

    return AuditReconciliationReport(
        run_id=assembled.run_id,
        query_id=assembled.query_id,
        status_code=assembled.status_code,
        permit_epoch_id=assembled.permit_epoch_id,
        permit_epoch_hash=assembled.permit_epoch_hash,
        quarantine_epoch_id=assembled.quarantine_epoch_id,
        quarantine_epoch_hash=assembled.quarantine_epoch_hash,
        composite_version_hash=assembled.composite_version_hash,
        cache_status=assembled.cache_status,
        conserved=conserved,
        conservation=conservation,
        block_stage_counts=stage_counts,
        block_code_counts=code_counts,
        total_allocated_units=total_units,
        ledger_hash=ledger_hash,
        created_at=ts,
    )


def summarize_ledger_series(entries: list[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate conservation pass rate, interception totals, and epoch drift across ledger runs."""
    total_runs = len(entries)
    if total_runs == 0:
        return {
            "total_runs": 0,
            "conserved_runs": 0,
            "all_conserved": True,
            "total_recalled": 0,
            "total_compliant": 0,
            "total_blocked": 0,
            "distinct_quarantine_epochs": [],
            "distinct_permit_epochs": [],
        }

    conserved_runs = 0
    total_recalled = 0
    total_compliant = 0
    total_blocked = 0
    quarantine_epochs: set[str] = set()
    permit_epochs: set[str] = set()

    for row in entries:
        if row.get("conserved"):
            conserved_runs += 1
        cons = row.get("conservation") or {}
        total_recalled += int(cons.get("recalled_count", 0))
        total_compliant += int(cons.get("compliant_count", 0))
        total_blocked += int(cons.get("blocked_count", 0))
        if row.get("quarantine_epoch_id"):
            quarantine_epochs.add(str(row["quarantine_epoch_id"]))
        if row.get("permit_epoch_id"):
            permit_epochs.add(str(row["permit_epoch_id"]))

    return {
        "total_runs": total_runs,
        "conserved_runs": conserved_runs,
        "all_conserved": conserved_runs == total_runs,
        "total_recalled": total_recalled,
        "total_compliant": total_compliant,
        "total_blocked": total_blocked,
        "distinct_quarantine_epochs": sorted(quarantine_epochs),
        "distinct_permit_epochs": sorted(permit_epochs),
    }
