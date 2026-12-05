"""Command-line interface for pet_rx_recall emitting structured JSON reports."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from pet_rx_recall.api import PetRxRuntime
from pet_rx_recall.symptom_channel_recall.contracts import PetSymptomQuery
from pet_rx_recall.warehouse_lot_guard.contracts import WarehouseLotSpec


def _load_json(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as handle:
        return dict(json.load(handle))


def run_demo_workflow(db_path: str = ":memory:", data_dir: str | None = None) -> dict[str, Any]:
    """Execute end-to-end normal pet clinical recall, quarantine update, and audit reconciliation."""
    rt = PetRxRuntime.bootstrap(db_path=db_path, data_dir=data_dir)
    try:
        queries_doc = _load_json(rt.data_dir / "pet_owner_queries.json")
        runs: list[dict[str, Any]] = []
        for raw_q in queries_doc.get("queries", []):
            query = PetSymptomQuery.from_dict(raw_q)
            assembled = rt.assembler_svc.assemble(query=query)
            audit = rt.audit_svc.reconcile_and_record(assembled)
            runs.append(
                {
                    "query_id": query.query_id,
                    "status_code": assembled.status_code,
                    "cache_status": assembled.cache_status,
                    "compliant_count": len(assembled.compliant_offers),
                    "blocked_count": len(assembled.blocked_items),
                    "conserved": audit.conserved,
                    "top_offer": assembled.compliant_offers[0].to_dict() if assembled.compliant_offers else None,
                    "blocked_items": [item.to_dict() for item in assembled.blocked_items],
                    "ledger_hash": audit.ledger_hash,
                }
            )

        # Demonstrate cross-module version propagation: cache hit -> quarantine epoch bump -> cache invalidation
        probe_query = PetSymptomQuery.from_dict(queries_doc["queries"][0])
        hit_res = rt.assembler_svc.assemble(query=probe_query)
        new_epoch = rt.quarantine_svc.load_epoch_from_file(
            rt.data_dir / "quarantine_restrictions.json", section="updated_epoch"
        )
        recomputed_res = rt.assembler_svc.assemble(query=probe_query)
        recomputed_audit = rt.audit_svc.reconcile_and_record(recomputed_res)

        return {
            "mode": "demo",
            "policy_version": rt.policy.get("policy_version"),
            "permit_epoch": rt.permit_svc.get_active_epoch().to_dict(),
            "initial_runs": runs,
            "cache_propagation_check": {
                "query_id": probe_query.query_id,
                "before_update_cache_status": hit_res.cache_status,
                "updated_quarantine_epoch": new_epoch.epoch_id,
                "after_update_cache_status": recomputed_res.cache_status,
                "after_update_conserved": recomputed_audit.conserved,
                "after_update_compliant_skus": [o.sku_id for o in recomputed_res.compliant_offers],
            },
        }
    finally:
        rt.close()


def run_degraded_workflow(db_path: str = ":memory:", data_dir: str | None = None) -> dict[str, Any]:
    """Execute degraded edge-case scenarios covering all eight registered TRAPs."""
    rt = PetRxRuntime.bootstrap(db_path=db_path, data_dir=data_dir)
    try:
        degraded_doc = _load_json(rt.data_dir / "degraded_scenarios.json")
        queries_doc = _load_json(rt.data_dir / "pet_owner_queries.json")

        # 1. OOD exotic species rejection
        ood_query = PetSymptomQuery.from_dict(degraded_doc["ood_exotic_query"])
        ood_res = rt.assembler_svc.assemble(query=ood_query)

        # 2. Empty hit safe recall evaluation
        empty_query = PetSymptomQuery.from_dict(degraded_doc["empty_hit_query"])
        empty_bundle = rt.recall_svc.recall(empty_query)

        # 3. 500x channel scale distortion invariance
        base_query = PetSymptomQuery.from_dict(queries_doc["queries"][0])
        factor = float(degraded_doc.get("scale_distortion_factor", 500.0))
        normal_fused = rt.calibrator_svc.fuse_bundle(rt.recall_svc.recall(base_query))
        distorted_fused = rt.calibrator_svc.fuse_bundle(
            rt.recall_svc.recall(base_query, scale_override={"clinic_repurchase": factor})
        )
        normal_order = [c.sku_id for c in normal_fused.candidates]
        distorted_order = [c.sku_id for c in distorted_fused.candidates]

        # 4. Extreme logits ±350 LogSumExp stability
        extreme_summary = rt.calibrator_svc.aggregate_extreme_logits(degraded_doc["extreme_logits_case"])

        # 5. Temperature scaling ECE reduction
        fit_summary = rt.calibrator_svc.calibrate_temperature(
            degraded_doc["calibration_validation_pairs"], update_active_temp=False
        )

        # 6. Overlapping permit window & rule priority conflict
        overlap_verdict = rt.permit_svc.adjudicate("RX-CAN-RENAL-OLD", "canine", "2026-12-04T08:00:00Z")
        priority_verdict = rt.permit_svc.adjudicate("RX-CAN-HEPATIC-01", "canine", "2026-12-04T08:00:00Z")

        # 7. Fractional quota Largest Remainder conservation
        quota_case = degraded_doc["fractional_quota_case"]
        quota_lots = [WarehouseLotSpec.from_dict(item) for item in quota_case["depots"]]
        quota_plan = rt.warehouse_svc.evaluate_and_allocate(
            sku_id=str(quota_case["sku_id"]),
            lots=quota_lots,
            destination_region="CN-310000",
            species="canine",
            protein_sources=["poultry_hydrolysate"],
            requested_units=int(quota_case["requested_units"]),
            eval_timestamp="2026-12-04T08:00:00Z",
            run_id="degraded-quota",
        )

        return {
            "mode": "degraded",
            "ood_exotic_rejection": {
                "query_id": ood_query.query_id,
                "status_code": ood_res.status_code,
                "ood_rejected": ood_res.ood_rejected,
                "ood_reason": ood_res.ood_reason,
            },
            "empty_hit_eval": empty_bundle.eval_report.to_dict(),
            "scale_invariance_500x": {
                "distortion_factor": factor,
                "normal_order": normal_order,
                "distorted_order": distorted_order,
                "order_invariant": normal_order == distorted_order,
            },
            "extreme_logits_stability": extreme_summary,
            "temperature_calibration_fit": fit_summary.to_dict(),
            "permit_overlap_conflict": overlap_verdict.to_dict(),
            "permit_priority_conflict": priority_verdict.to_dict(),
            "fractional_quota_conservation": quota_plan.to_dict(),
        }
    finally:
        rt.close()


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pet_rx_recall",
        description="Veterinary prescription diet multi-channel recall & quarantine compliance CLI",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_demo = sub.add_parser("demo", help="Run end-to-end normal recall & cache invalidation workflow")
    p_demo.add_argument("--db", default=":memory:")
    p_demo.add_argument("--data-dir", default=None)

    p_deg = sub.add_parser("degraded", help="Run degraded boundary & TRAP regression workflow")
    p_deg.add_argument("--db", default=":memory:")
    p_deg.add_argument("--data-dir", default=None)

    p_perm = sub.add_parser("permit", help="Adjudicate veterinary approval permit for one SKU")
    p_perm.add_argument("--sku", required=True)
    p_perm.add_argument("--species", default="canine")
    p_perm.add_argument("--at", default="2026-12-04T08:00:00Z")
    p_perm.add_argument("--db", default=":memory:")

    p_rec = sub.add_parser("recall", help="Execute recall & compliance assembly for a clinical query")
    p_rec.add_argument("--species", default="canine")
    p_rec.add_argument("--weight-tier", default="medium")
    p_rec.add_argument("--symptoms", default="polydipsia,polyuria,elevated_creatinine,renal")
    p_rec.add_argument("--region", default="CN-310000")
    p_rec.add_argument("--quantity", type=int, default=6)
    p_rec.add_argument("--at", default="2026-12-04T08:00:00Z")
    p_rec.add_argument("--db", default=":memory:")

    p_aud = sub.add_parser("audit", help="Reconcile recall conservation ledger and optionally export JSON")
    p_aud.add_argument("--query-id", default="Q-CAN-RENAL-101")
    p_aud.add_argument("--export-path", default=None)
    p_aud.add_argument("--db", default=":memory:")

    p_ord = sub.add_parser(
        "alloc-order",
        help="Submit a real prescription order: atomically lock warehouse lots and emit the compliant manifest",
    )
    p_ord.add_argument("--sku", required=True)
    p_ord.add_argument("--prescription-id", required=True, help="Prescription order idempotency key; retries replay the same allocation")
    p_ord.add_argument("--order-id", default=None)
    p_ord.add_argument("--clinic-id", default=None)
    p_ord.add_argument("--region", default="CN-310000")
    p_ord.add_argument("--species", default="canine")
    p_ord.add_argument("--quantity", type=int, default=5)
    p_ord.add_argument("--at", default="2026-12-04T08:00:00Z")
    p_ord.add_argument("--ttl-seconds", type=int, default=None)
    p_ord.add_argument("--confirm", action="store_true", help="Mark held lots as confirmed outbound")
    p_ord.add_argument("--lots-file", default=None, help="Optional JSON file containing a lots list (or {'lots': [...]})")
    p_ord.add_argument("--db", default=":memory:")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "demo":
        output = run_demo_workflow(db_path=args.db, data_dir=args.data_dir)
    elif args.command == "degraded":
        output = run_degraded_workflow(db_path=args.db, data_dir=args.data_dir)
    elif args.command == "permit":
        rt = PetRxRuntime.bootstrap(db_path=args.db)
        try:
            verdict = rt.permit_svc.adjudicate(
                sku_id=args.sku, species=args.species, eval_timestamp=args.at
            )
            output = verdict.to_dict()
        finally:
            rt.close()
    elif args.command == "recall":
        rt = PetRxRuntime.bootstrap(db_path=args.db)
        try:
            symptoms = [tok.strip() for tok in args.symptoms.split(",") if tok.strip()]
            query = PetSymptomQuery(
                query_id="CLI-QUERY-001",
                species=args.species,
                weight_kg=10.0,
                weight_tier=args.weight_tier,
                symptoms=tuple(symptoms),
                target_nutrients={"low_phosphorus": 0.85, "omega3_epa_dha": 0.6},
                destination_region=args.region,
                requested_units=args.quantity,
                eval_timestamp=args.at,
            )
            assembled = rt.assembler_svc.assemble(query=query)
            output = assembled.to_dict()
        finally:
            rt.close()
    elif args.command == "audit":
        rt = PetRxRuntime.bootstrap(db_path=args.db)
        try:
            queries_doc = _load_json(rt.data_dir / "pet_owner_queries.json")
            matched = next(
                (q for q in queries_doc.get("queries", []) if q["query_id"] == args.query_id),
                queries_doc["queries"][0],
            )
            assembled = rt.assembler_svc.assemble(query=PetSymptomQuery.from_dict(matched))
            report = rt.audit_svc.reconcile_and_record(assembled)
            output = {"audit_report": report.to_dict()}
            if args.export_path:
                manifest = rt.audit_svc.export_report_atomic(
                    report=report, export_path=args.export_path, assembled=assembled
                )
                output["export_manifest"] = manifest.to_dict()
        finally:
            rt.close()
    elif args.command == "alloc-order":
        rt = PetRxRuntime.bootstrap(db_path=args.db)
        try:
            diet = rt.recall_svc.get_diet(args.sku)
            if args.lots_file:
                with Path(args.lots_file).open("r", encoding="utf-8") as handle:
                    raw_lots_doc = json.load(handle)
                if isinstance(raw_lots_doc, dict):
                    raw_list = raw_lots_doc.get("lots", [])
                    proteins = list(raw_lots_doc.get("protein_sources", []))
                else:
                    raw_list = raw_lots_doc
                    proteins = []
                lots = [WarehouseLotSpec.from_dict(item) for item in raw_list]
            elif diet is not None:
                lots = [WarehouseLotSpec.from_dict(item) for item in diet.warehouse_lots]
                proteins = list(diet.protein_sources)
            else:
                lots, proteins = [], []
            result = rt.warehouse_svc.allocate_order(
                sku_id=args.sku,
                lots=lots,
                requested_units=args.quantity,
                destination_region=args.region,
                species=args.species,
                protein_sources=proteins,
                eval_timestamp=args.at,
                prescription_id=args.prescription_id,
                order_id=args.order_id,
                clinic_id=args.clinic_id,
                hold_ttl_seconds=args.ttl_seconds,
                confirm=args.confirm,
            )
            output = result.to_dict()
        finally:
            rt.close()
    else:
        parser.error(f"Unknown command: {args.command}")
        return 2

    print(json.dumps(output, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
