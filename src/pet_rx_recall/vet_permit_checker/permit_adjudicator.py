"""Core permit rule precedence and half-open effective window overlap engine."""

from __future__ import annotations

from typing import Sequence

from pet_rx_recall.core.vet_store_db import parse_utc_iso
from pet_rx_recall.vet_permit_checker.contracts import (
    DEFAULT_RULE_PRIORITIES,
    OverlapWindowConflict,
    PermitAdjudication,
    VetPermitRecord,
)


BLOCKING_RULE_TYPES = frozenset(
    {
        "NATIONAL_REVOCATION",
        "EPIDEMIC_EMERGENCY_BAN",
        "PERMIT_EXPIRED",
        "WINDOW_OVERLAP_CONFLICT",
        "SPECIES_CONTRAINDICATION",
    }
)

APPROVAL_RULE_TYPES = frozenset({"APPROVED_ACTIVE", "CONDITIONAL_VET_RX"})


def detect_window_overlaps(records: Sequence[VetPermitRecord]) -> list[OverlapWindowConflict]:
    """Detect overlapping half-open [valid_from, valid_until) intervals for same-SKU permits."""
    by_sku: dict[str, list[VetPermitRecord]] = {}
    for rec in records:
        if rec.rule_type in APPROVAL_RULE_TYPES:
            by_sku.setdefault(rec.sku_id, []).append(rec)

    conflicts: list[OverlapWindowConflict] = []
    for sku_id in sorted(by_sku):
        group = sorted(
            by_sku[sku_id],
            key=lambda r: (parse_utc_iso(r.valid_from), parse_utc_iso(r.valid_until), r.permit_id),
        )
        for i in range(len(group)):
            rec_a = group[i]
            start_a = parse_utc_iso(rec_a.valid_from)
            end_a = parse_utc_iso(rec_a.valid_until)
            if end_a <= start_a:
                continue
            for j in range(i + 1, len(group)):
                rec_b = group[j]
                start_b = parse_utc_iso(rec_b.valid_from)
                end_b = parse_utc_iso(rec_b.valid_until)
                if end_b <= start_b:
                    continue
                overlap_start = max(start_a, start_b)
                overlap_end = min(end_a, end_b)
                # Half-open intervals [a1, a2) and [b1, b2) overlap iff max(a1, b1) < min(a2, b2)
                if overlap_start < overlap_end:
                    conflicts.append(
                        OverlapWindowConflict(
                            sku_id=sku_id,
                            permit_a=rec_a.permit_id,
                            permit_b=rec_b.permit_id,
                            overlap_start=overlap_start.isoformat().replace("+00:00", "Z"),
                            overlap_end=overlap_end.isoformat().replace("+00:00", "Z"),
                            rule_type=f"{rec_a.rule_type}/{rec_b.rule_type}",
                        )
                    )
    return conflicts


class PermitAdjudicator:
    """Order-independent rule adjudication engine with explicit priority lattice."""

    def __init__(
        self,
        priority_table: dict[str, int] | None = None,
        block_on_overlap_conflict: bool = True,
    ) -> None:
        self._priorities = dict(DEFAULT_RULE_PRIORITIES)
        if priority_table:
            for key, val in priority_table.items():
                self._priorities[str(key).upper()] = int(val)
        self._block_on_overlap = block_on_overlap_conflict

    def _rule_priority(self, rule_type: str) -> int:
        return self._priorities.get(rule_type.upper(), 50)

    def adjudicate_sku(
        self,
        sku_id: str,
        species: str,
        eval_timestamp: str,
        sku_permits: Sequence[VetPermitRecord],
    ) -> PermitAdjudication:
        """ & Evaluate all matching rules strictly by priority, invariant to input order."""
        target_species = species.lower().strip()
        eval_dt = parse_utc_iso(eval_timestamp)

        if not sku_permits:
            return PermitAdjudication(
                sku_id=sku_id,
                species=target_species,
                eval_timestamp=eval_timestamp,
                allowed=False,
                decision_code="NO_PERMIT_REGISTERED",
                winning_permit_id=None,
                winning_priority=self._rule_priority("PERMIT_EXPIRED"),
                requires_vet_rx=False,
                rule_conflicts=(),
                overlap_conflicts=(),
                reason="未查到有效兽药/处方粮批文记录，执行无批文停售拦截",
            )

        overlaps = detect_window_overlaps(sku_permits)
        active_overlaps = [
            ov
            for ov in overlaps
            if parse_utc_iso(ov.overlap_start) <= eval_dt < parse_utc_iso(ov.overlap_end)
        ]

        # Collect all fired candidate verdicts (priority, rule_type, permit_id, reason)
        fired: list[tuple[int, str, str | None, str]] = []
        expired_seen: list[VetPermitRecord] = []

        # Sort deterministically by permit_id first so tie-breaks never depend on input order
        for rec in sorted(sku_permits, key=lambda r: r.permit_id):
            start_dt = parse_utc_iso(rec.valid_from)
            end_dt = parse_utc_iso(rec.valid_until)
            if not (start_dt <= eval_dt < end_dt):
                expired_seen.append(rec)
                continue

            if rec.rule_type in {"NATIONAL_REVOCATION", "EPIDEMIC_EMERGENCY_BAN"}:
                fired.append(
                    (
                        self._rule_priority(rec.rule_type),
                        rec.rule_type,
                        rec.permit_id,
                        rec.note or f"命中监管拦截规则 {rec.rule_type}",
                    )
                )
                continue

            if rec.allowed_species and target_species not in rec.allowed_species:
                fired.append(
                    (
                        self._rule_priority("SPECIES_CONTRAINDICATION"),
                        "SPECIES_CONTRAINDICATION",
                        rec.permit_id,
                        f"批文适用物种 {list(rec.allowed_species)} 与目标物种 {target_species} 不匹配",
                    )
                )
                continue

            fired.append(
                (
                    self._rule_priority(rec.rule_type),
                    rec.rule_type,
                    rec.permit_id,
                    rec.note or f"命中有效批文规则 {rec.rule_type}",
                )
            )

        if active_overlaps and self._block_on_overlap:
            first_ov = active_overlaps[0]
            fired.append(
                (
                    self._rule_priority("WINDOW_OVERLAP_CONFLICT"),
                    "WINDOW_OVERLAP_CONFLICT",
                    f"{first_ov.permit_a}+{first_ov.permit_b}",
                    f"检测到同一 SKU 批文生效窗重叠 ({first_ov.permit_a} 与 {first_ov.permit_b})",
                )
            )

        if not fired:
            expired_ids = ",".join(sorted(r.permit_id for r in expired_seen))
            return PermitAdjudication(
                sku_id=sku_id,
                species=target_species,
                eval_timestamp=eval_timestamp,
                allowed=False,
                decision_code="PERMIT_EXPIRED",
                winning_permit_id=expired_seen[0].permit_id if expired_seen else None,
                winning_priority=self._rule_priority("PERMIT_EXPIRED"),
                requires_vet_rx=False,
                rule_conflicts=(),
                overlap_conflicts=tuple(overlaps),
                reason=f"所有批文均不在有效半开区间内 ({expired_ids})",
            )

        # Deterministic selection: highest priority first, then rule_type, then permit_id
        fired.sort(key=lambda item: (-item[0], item[1], item[2] or ""))
        win_prio, win_rule, win_permit, win_reason = fired[0]

        conflict_notes: list[str] = []
        distinct_rules = sorted({item[1] for item in fired})
        if len(distinct_rules) > 1:
            conflict_notes.append(
                "MULTI_RULE_CONFLICT:" + ">".join(
                    f"{item[1]}({item[0]}:{item[2]})" for item in fired
                )
            )
        for ov in overlaps:
            conflict_notes.append(
                f"OVERLAP_WINDOW:{ov.permit_a}<->{ov.permit_b}[{ov.overlap_start},{ov.overlap_end})"
            )

        allowed = win_rule not in BLOCKING_RULE_TYPES
        requires_rx = win_rule == "CONDITIONAL_VET_RX"
        return PermitAdjudication(
            sku_id=sku_id,
            species=target_species,
            eval_timestamp=eval_timestamp,
            allowed=allowed,
            decision_code=win_rule,
            winning_permit_id=win_permit,
            winning_priority=win_prio,
            requires_vet_rx=requires_rx,
            rule_conflicts=tuple(conflict_notes),
            overlap_conflicts=tuple(overlaps),
            reason=win_reason,
        )
