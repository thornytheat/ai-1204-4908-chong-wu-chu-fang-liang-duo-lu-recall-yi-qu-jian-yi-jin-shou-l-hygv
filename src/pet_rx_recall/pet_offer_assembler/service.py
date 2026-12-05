"""Public service facade for M6 offer assembly with SQLite WAL version-keyed cache invalidation."""

from __future__ import annotations

import datetime as dt
import json
from typing import Any

from pet_rx_recall.core.vet_store_db import VetStoreDB, canonical_sha256
from pet_rx_recall.diet_score_calibrator.service import DietScoreCalibratorService
from pet_rx_recall.pet_offer_assembler.contracts import AssembledOfferResult
from pet_rx_recall.pet_offer_assembler.offer_synthesizer import (
    summarize_block_reasons,
    synthesize_offers,
)
from pet_rx_recall.quarantine_region_gate.service import QuarantineRegionGateService
from pet_rx_recall.symptom_channel_recall.contracts import PetDietRecord, PetSymptomQuery
from pet_rx_recall.symptom_channel_recall.service import SymptomChannelRecallService
from pet_rx_recall.vet_permit_checker.service import VetPermitCheckerService
from pet_rx_recall.warehouse_lot_guard.contracts import WarehouseLotSpec
from pet_rx_recall.warehouse_lot_guard.service import WarehouseLotGuardService


class PetOfferAssemblerService:
    """Assembles compliant offers and automatically invalidates stale cache on upstream version changes."""

    def __init__(
        self,
        store: VetStoreDB,
        recall_service: SymptomChannelRecallService,
        calibrator_service: DietScoreCalibratorService,
        permit_service: VetPermitCheckerService,
        quarantine_service: QuarantineRegionGateService,
        warehouse_service: WarehouseLotGuardService,
        policy: dict[str, Any] | None = None,
    ) -> None:
        self._store = store
        self._recall = recall_service
        self._calibrator = calibrator_service
        self._permit = permit_service
        self._quarantine = quarantine_service
        self._warehouse = warehouse_service
        self._policy = dict(policy or {})
        self._code_version = str(self._policy.get("code_version", "0.1.0"))
        self._policy_hash = str(self._policy.get("_policy_hash") or canonical_sha256(self._policy))

    def _query_signature(self, query: PetSymptomQuery, enable_ips: bool) -> str:
        return canonical_sha256(
            {
                "query": query.to_dict(),
                "enable_ips": enable_ips,
                "temperature": round(self._calibrator.config.temperature, 6),
                "rrf_k": round(self._calibrator.config.rrf_k, 6),
            }
        )

    def _read_cache(self, query_signature: str) -> tuple[str, dict[str, Any]] | None:
        with self._store.transaction() as conn:
            row = conn.execute(
                """
                SELECT composite_version_hash, payload_json
                FROM recall_offer_cache
                WHERE query_signature = ?
                """,
                (query_signature,),
            ).fetchone()
        if row is None:
            return None
        return str(row["composite_version_hash"]), json.loads(str(row["payload_json"]))

    def _write_cache(self, query_signature: str, composite_hash: str, result: AssembledOfferResult) -> None:
        now_iso = dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
        with self._store.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO recall_offer_cache (
                    query_signature, composite_version_hash, payload_json, updated_at
                ) VALUES (?, ?, ?, ?)
                """,
                (
                    query_signature,
                    composite_hash,
                    json.dumps(result.to_dict(), ensure_ascii=False),
                    now_iso,
                ),
            )

    def assemble(
        self,
        query: PetSymptomQuery,
        run_id: str | None = None,
        use_cache: bool = True,
        enable_ips: bool = True,
        scale_override: dict[str, float] | None = None,
    ) -> AssembledOfferResult:
        """Assemble compliant prescription diet offers with  cache invalidation."""
        permit_epoch = self._permit.get_active_epoch()
        quarantine_epoch = self._quarantine.get_active_epoch()
        query_sig = self._query_signature(query, enable_ips=enable_ips)
        composite_hash = self._quarantine.build_cache_key(
            code_version=self._code_version,
            policy_hash=self._policy_hash,
            permit_epoch_hash=permit_epoch.content_hash,
            quarantine_epoch_hash=quarantine_epoch.content_hash,
            query_signature=query_sig,
        )

        cache_status = "BYPASSED"
        if use_cache and scale_override is None:
            cached = self._read_cache(query_sig)
            if cached is not None:
                cached_hash, cached_payload = cached
                if cached_hash == composite_hash:
                    cached_payload["cache_status"] = "CACHE_HIT"
                    if run_id:
                        cached_payload["run_id"] = run_id
                    return AssembledOfferResult.from_dict(cached_payload)
                cache_status = "INVALIDATED_RECOMPUTED"
            else:
                cache_status = "CACHE_MISS_COMPUTED"

        effective_run_id = run_id or f"run-{query.query_id}-{composite_hash[:8]}"
        recall_bundle = self._recall.recall(query, scale_override=scale_override)
        calibration_result = self._calibrator.fuse_bundle(recall_bundle, enable_ips=enable_ips)

        diet_lookup: dict[str, PetDietRecord] = {}
        permit_results = {}
        warehouse_plans = {}

        if not calibration_result.ood_rejected and calibration_result.candidates:
            for cand in calibration_result.candidates:
                diet = self._recall.get_diet(cand.sku_id)
                if diet is not None:
                    diet_lookup[cand.sku_id] = diet
                adjudication = self._permit.adjudicate(
                    sku_id=cand.sku_id,
                    species=query.species,
                    eval_timestamp=query.eval_timestamp,
                )
                permit_results[cand.sku_id] = adjudication

                if adjudication.allowed and diet is not None:
                    lots = [WarehouseLotSpec.from_dict(lot) for lot in diet.warehouse_lots]
                    plan = self._warehouse.evaluate_and_allocate(
                        sku_id=cand.sku_id,
                        lots=lots,
                        destination_region=query.destination_region,
                        species=query.species,
                        protein_sources=diet.protein_sources,
                        requested_units=query.requested_units,
                        eval_timestamp=query.eval_timestamp,
                        run_id=effective_run_id,
                        epoch_override=quarantine_epoch,
                    )
                    warehouse_plans[cand.sku_id] = plan

        assembled = synthesize_offers(
            run_id=effective_run_id,
            query=query,
            recall_bundle=recall_bundle,
            calibration_result=calibration_result,
            diet_lookup=diet_lookup,
            permit_results=permit_results,
            warehouse_plans=warehouse_plans,
            permit_epoch=permit_epoch,
            quarantine_epoch=quarantine_epoch,
            composite_version_hash=composite_hash,
            cache_status=cache_status,
        )

        if use_cache and scale_override is None:
            self._write_cache(query_sig, composite_hash, assembled)
        return assembled

    @staticmethod
    def block_breakdown(result: AssembledOfferResult) -> dict[str, int]:
        return summarize_block_reasons(result.blocked_items)
