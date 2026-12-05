"""Core epidemic region hierarchy DAG validation and cache-invalidation engine."""

from __future__ import annotations

from typing import Sequence

from pet_rx_recall.core.vet_store_db import canonical_sha256, parse_utc_iso
from pet_rx_recall.quarantine_region_gate.contracts import (
    QuarantineDecision,
    QuarantineEpoch,
    QuarantineRestriction,
    RegionHierarchyCycleError,
)


def validate_region_hierarchy_dag(hierarchy: dict[str, str]) -> None:
    """Verify administrative region parent links form an acyclic DAG before publishing."""
    state: dict[str, int] = {}
    for node in sorted(hierarchy):
        if state.get(node, 0) != 0:
            continue
        path: list[str] = []
        path_index: dict[str, int] = {}
        current: str | None = node
        while current is not None:
            if current in path_index:
                cycle = path[path_index[current] :] + [current]
                raise RegionHierarchyCycleError(cycle)
            if state.get(current, 0) == 2:
                break
            path_index[current] = len(path)
            path.append(current)
            state[current] = 1
            current = hierarchy.get(current)
        for visited in path:
            state[visited] = 2


def expand_region_ancestry(region_code: str, hierarchy: dict[str, str]) -> tuple[str, ...]:
    """Expand a city/district code into itself plus all enclosing province/zone ancestors."""
    validate_region_hierarchy_dag(hierarchy)
    chain: list[str] = []
    cur: str | None = region_code.strip()
    while cur:
        chain.append(cur)
        cur = hierarchy.get(cur)
    return tuple(chain)


def build_epoch_fingerprint(
    epoch_id: str,
    hierarchy: dict[str, str],
    restrictions: Sequence[QuarantineRestriction],
) -> str:
    """Compute a stable SHA-256 fingerprint for an epidemic quarantine epoch."""
    ordered_restrictions = [
        item.to_dict() for item in sorted(restrictions, key=lambda r: r.notice_id)
    ]
    return canonical_sha256(
        {
            "epoch_id": epoch_id,
            "region_hierarchy": dict(sorted(hierarchy.items())),
            "restrictions": ordered_restrictions,
        }
    )


def compute_composite_cache_key(
    code_version: str,
    policy_hash: str,
    permit_epoch_hash: str,
    quarantine_epoch_hash: str,
    query_signature: str,
) -> str:
    """Composite upstream dependency fingerprint driving automatic recall cache invalidation."""
    return canonical_sha256(
        {
            "code_version": code_version,
            "policy_hash": policy_hash,
            "permit_epoch_hash": permit_epoch_hash,
            "quarantine_epoch_hash": quarantine_epoch_hash,
            "query_signature": query_signature,
        }
    )


def evaluate_quarantine_gate(
    epoch: QuarantineEpoch,
    origin_region: str,
    destination_region: str,
    species: str,
    protein_sources: Sequence[str],
    eval_timestamp: str,
) -> QuarantineDecision:
    """Evaluate origin and destination regions against all active epidemic quarantine notices."""
    eval_dt = parse_utc_iso(eval_timestamp)
    origin_chain = set(expand_region_ancestry(origin_region, epoch.region_hierarchy))
    dest_chain = set(expand_region_ancestry(destination_region, epoch.region_hierarchy))
    src_proteins = {p.lower().strip() for p in protein_sources if p.strip()}
    target_species = species.lower().strip()

    triggered: list[str] = []
    matched_proteins: set[str] = set()
    reasons: list[str] = []

    for notice in sorted(epoch.restrictions, key=lambda n: n.notice_id):
        start_dt = parse_utc_iso(notice.effective_from)
        end_dt = parse_utc_iso(notice.effective_until)
        if not (start_dt <= eval_dt < end_dt):
            continue

        scope_match = False
        if notice.scope == "ORIGIN_ONLY":
            scope_match = notice.region_code in origin_chain
        elif notice.scope == "DESTINATION_ONLY":
            scope_match = notice.region_code in dest_chain
        else:
            scope_match = (notice.region_code in origin_chain) or (notice.region_code in dest_chain)

        if not scope_match:
            continue

        banned_p = set(notice.banned_protein_sources)
        banned_s = set(notice.banned_species)
        protein_hit = src_proteins & banned_p
        species_hit = bool(banned_s) and (target_species in banned_s)
        unconditional_hit = (not banned_p) and (not banned_s)

        if protein_hit or species_hit or unconditional_hit:
            triggered.append(notice.notice_id)
            matched_proteins.update(protein_hit)
            reasons.append(f"{notice.notice_id}({notice.disease_code}): {notice.reason}")

    blocked = bool(triggered)
    summary_reason = "；".join(reasons) if reasons else "未命中活跃疫区检疫限运公告"
    return QuarantineDecision(
        origin_region=origin_region,
        destination_region=destination_region,
        epoch_id=epoch.epoch_id,
        epoch_hash=epoch.content_hash,
        blocked=blocked,
        triggered_notices=tuple(triggered),
        matched_protein_sources=tuple(sorted(matched_proteins)),
        reason=summary_reason,
    )
