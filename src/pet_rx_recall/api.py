"""Stdlib ThreadingHTTPServer API and pure dispatch router for pet_rx_recall."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from pet_rx_recall.core.vet_store_db import (
    DEFAULT_DATA_DIR,
    DEFAULT_POLICY_PATH,
    VetStoreDB,
    load_policy_config,
)
from pet_rx_recall.diet_score_calibrator.service import DietScoreCalibratorService
from pet_rx_recall.pet_offer_assembler.contracts import AssembledOfferResult
from pet_rx_recall.pet_offer_assembler.service import PetOfferAssemblerService
from pet_rx_recall.quarantine_region_gate.contracts import QuarantineRestriction
from pet_rx_recall.quarantine_region_gate.service import QuarantineRegionGateService
from pet_rx_recall.symptom_channel_recall.contracts import PetSymptomQuery
from pet_rx_recall.symptom_channel_recall.service import SymptomChannelRecallService
from pet_rx_recall.vet_permit_checker.service import VetPermitCheckerService
from pet_rx_recall.vet_recall_audit.service import VetRecallAuditService
from pet_rx_recall.warehouse_lot_guard.contracts import (
    IdempotencyConflictError,
    LotCapacityExceededError,
    OrderAllocationRequest,
    OrderIdentityRequiredError,
    OrderNotFoundError,
    OrderStateConflictError,
    WarehouseLotSpec,
)
from pet_rx_recall.warehouse_lot_guard.service import WarehouseLotGuardService


ROUTE_CATALOG: tuple[dict[str, str], ...] = (
    {"method": "GET", "path": "/healthz", "summary": "Liveness probe and active SQLite epoch digest"},
    {"method": "GET", "path": "/routes", "summary": "List all registered veterinary recall HTTP endpoints"},
    {"method": "POST", "path": "/api/recall/channels", "summary": "M1 multi-channel symptom/nutrient/clinic recall"},
    {"method": "POST", "path": "/api/calibrator/fuse", "summary": "M2 RRF/quantile fusion, temperature calibration, and OOD gate"},
    {"method": "POST", "path": "/api/permits/adjudicate", "summary": "M3 veterinary permit rule priority & window overlap check"},
    {"method": "GET", "path": "/api/quarantine/active", "summary": "M4 active epidemic quarantine restriction epoch"},
    {"method": "POST", "path": "/api/quarantine/publish", "summary": "M4 publish new epidemic quarantine epoch and synchronously release held lots"},
    {"method": "POST", "path": "/api/warehouse/allocate", "summary": "M5 preview quota plan (no hold) or atomic order reservation when prescription identity provided"},
    {"method": "POST", "path": "/api/warehouse/orders", "summary": "M5 submit a multi-clinic prescription order and atomically lock lot quantities"},
    {"method": "POST", "path": "/api/warehouse/reserve", "summary": "M5 alias for POST /api/warehouse/orders"},
    {"method": "GET", "path": "/api/warehouse/orders", "summary": "M5 list persisted prescription order allocations"},
    {"method": "GET", "path": "/api/warehouse/orders/{key}", "summary": "M5 fetch one order allocation manifest by idempotency/order/prescription key"},
    {"method": "POST", "path": "/api/warehouse/orders/{key}/confirm", "summary": "M5 confirm held lots as outbound deduction"},
    {"method": "POST", "path": "/api/warehouse/orders/{key}/cancel", "summary": "M5 cancel an order and release held lots back to inventory"},
    {"method": "GET", "path": "/api/warehouse/reservations", "summary": "M5 list lot reservation ledger rows"},
    {"method": "GET", "path": "/api/warehouse/inventory", "summary": "M5 lot inventory totals / reserved / available"},
    {"method": "POST", "path": "/api/warehouse/release-quarantine", "summary": "M5 re-run epidemic lockdown hold release against active epoch"},
    {"method": "POST", "path": "/api/warehouse/reap-expired", "summary": "M5 release TTL-expired holds"},
    {"method": "POST", "path": "/api/offers/assemble", "summary": "M6 full compliance offer assembly with cache invalidation"},
    {"method": "POST", "path": "/api/audit/reconcile", "summary": "M7 reconcile candidate conservation and optionally export JSON"},
    {"method": "GET", "path": "/api/audit/ledger", "summary": "M7 query persisted SQLite WAL audit reconciliation ledger"},
)

_ORDER_KEY_ROUTE = re.compile(r"^/api/warehouse/orders/([^/]+)(?:/(confirm|cancel))?$")


@dataclass
class PetRxRuntime:
    """Wired runtime container holding all seven domain services and SQLite WAL store."""

    store: VetStoreDB
    policy: dict[str, Any]
    data_dir: Path
    recall_svc: SymptomChannelRecallService
    calibrator_svc: DietScoreCalibratorService
    permit_svc: VetPermitCheckerService
    quarantine_svc: QuarantineRegionGateService
    warehouse_svc: WarehouseLotGuardService
    assembler_svc: PetOfferAssemblerService
    audit_svc: VetRecallAuditService

    @classmethod
    def bootstrap(
        cls,
        db_path: str | Path = ":memory:",
        policy_path: str | Path | None = None,
        data_dir: str | Path | None = None,
        quarantine_section: str = "initial_epoch",
    ) -> PetRxRuntime:
        resolved_data = Path(data_dir) if data_dir else Path(os.environ.get("PET_RX_DATA_DIR", DEFAULT_DATA_DIR))
        resolved_policy = policy_path or os.environ.get("PET_RX_POLICY_PATH", DEFAULT_POLICY_PATH)
        policy = load_policy_config(resolved_policy)
        store = VetStoreDB(db_path=db_path)

        recall_svc = SymptomChannelRecallService.from_catalog_file(
            resolved_data / "rx_diet_catalog.json", policy=policy
        )
        calibrator_svc = DietScoreCalibratorService.from_policy(policy=policy)
        permit_svc = VetPermitCheckerService.from_policy(store=store, policy=policy)
        quarantine_svc = QuarantineRegionGateService(store=store)
        warehouse_svc = WarehouseLotGuardService.from_policy(
            store=store, quarantine_service=quarantine_svc, policy=policy
        )
        assembler_svc = PetOfferAssemblerService(
            store=store,
            recall_service=recall_svc,
            calibrator_service=calibrator_svc,
            permit_service=permit_svc,
            quarantine_service=quarantine_svc,
            warehouse_service=warehouse_svc,
            policy=policy,
        )
        audit_svc = VetRecallAuditService(store=store)

        permit_svc.load_registry_file(resolved_data / "vet_permit_registry.json")
        quarantine_svc.load_epoch_from_file(
            resolved_data / "quarantine_restrictions.json", section=quarantine_section
        )

        return cls(
            store=store,
            policy=policy,
            data_dir=resolved_data,
            recall_svc=recall_svc,
            calibrator_svc=calibrator_svc,
            permit_svc=permit_svc,
            quarantine_svc=quarantine_svc,
            warehouse_svc=warehouse_svc,
            assembler_svc=assembler_svc,
            audit_svc=audit_svc,
        )

    def close(self) -> None:
        self.store.close()


_IDENTITY_FIELDS = (
    "idempotency_key",
    "prescription_id",
    "order_id",
    "prescription_no",
    "rx_id",
    "order_no",
    "clinic_order_id",
)
_RESERVING_INTENTS = {"order", "commit", "reserve", "hold", "allocate_order"}
_RESERVE_FLAGS = ("reserve", "lock", "commit", "hold")


def _resolve_warehouse_inputs(
    body: dict[str, Any], rt: PetRxRuntime
) -> tuple[str, Any, list[WarehouseLotSpec], list[str]]:
    sku_id = str(body["sku_id"])
    diet = rt.recall_svc.get_diet(sku_id)
    raw_lots = body.get("lots")
    if raw_lots is not None:
        lots = [WarehouseLotSpec.from_dict(item) for item in raw_lots]
    elif diet is not None:
        lots = [WarehouseLotSpec.from_dict(item) for item in diet.warehouse_lots]
    else:
        lots = []
    proteins = body.get("protein_sources")
    if proteins is None:
        proteins = list(diet.protein_sources) if diet is not None else []
    return sku_id, diet, lots, [str(p) for p in proteins]


def _request_is_reserving(body: dict[str, Any], force_order: bool = False) -> bool:
    """Adjudicate whether a warehouse call is a real order (hold) vs an empty preview query."""
    if force_order:
        return True
    if str(body.get("intent", "")).strip().lower() in _RESERVING_INTENTS:
        return True
    if any(bool(body.get(flag)) for flag in _RESERVE_FLAGS):
        return True
    return any(str(body.get(field) or "").strip() for field in _IDENTITY_FIELDS)


def _handle_warehouse_allocate(
    body: dict[str, Any], rt: PetRxRuntime, *, force_order: bool = False
) -> tuple[int, dict[str, Any]]:
    sku_id, _diet, lots, proteins = _resolve_warehouse_inputs(body, rt)
    common: dict[str, Any] = {
        "sku_id": sku_id,
        "lots": lots,
        "destination_region": str(body.get("destination_region", "CN-310000")),
        "species": str(body.get("species", "canine")),
        "protein_sources": proteins,
        "requested_units": int(body.get("requested_units", 5)),
        "eval_timestamp": str(body.get("eval_timestamp", "2026-12-04T08:00:00Z")),
    }

    if _request_is_reserving(body, force_order=force_order):
        ttl_raw = body.get("hold_ttl_seconds")
        request = OrderAllocationRequest(
            sku_id=sku_id,
            lots=tuple(lots),
            requested_units=common["requested_units"],
            destination_region=common["destination_region"],
            species=common["species"],
            protein_sources=tuple(proteins),
            eval_timestamp=common["eval_timestamp"],
            prescription_id=(
                body.get("prescription_id") or body.get("prescription_no") or body.get("rx_id")
            ),
            order_id=(
                body.get("order_id") or body.get("order_no") or body.get("clinic_order_id")
            ),
            clinic_id=body.get("clinic_id") or body.get("clinic"),
            idempotency_key=body.get("idempotency_key") or body.get("idem_key"),
            run_id=body.get("run_id"),
            hold_ttl_seconds=None if ttl_raw is None else max(0, int(ttl_raw)),
            confirm=bool(body.get("confirm", False)),
        )
        result = rt.warehouse_svc.submit_order(request)
        return 200, result.to_dict()

    # 寻源/空查预览：只产出合规配货推演清单，不锁定任何仓批件数。
    plan = rt.warehouse_svc.evaluate_and_allocate(
        run_id=str(body.get("run_id", "api-alloc")), **common
    )
    return 200, plan.to_dict()


def dispatch(
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    runtime: PetRxRuntime | None = None,
) -> tuple[int, dict[str, Any]]:
    """Pure HTTP route dispatcher callable directly in tests or by ThreadingHTTPServer."""
    verb = method.upper().strip()
    parsed = urlparse(path)
    route = parsed.path.rstrip("/") or "/"
    query_params = parse_qs(parsed.query)
    body = dict(payload or {})

    owned_runtime = runtime is None
    rt = runtime if runtime is not None else PetRxRuntime.bootstrap(db_path=":memory:")
    try:
        if verb == "GET" and route == "/healthz":
            permit_ep = rt.permit_svc.get_active_epoch()
            quarantine_ep = rt.quarantine_svc.get_active_epoch()
            return 200, {
                "status": "ok",
                "service": "pet_rx_recall",
                "journal_mode": rt.store.journal_mode(),
                "policy_version": rt.policy.get("policy_version", "unknown"),
                "permit_epoch": permit_ep.epoch_id,
                "quarantine_epoch": quarantine_ep.epoch_id,
            }

        if verb == "GET" and route == "/routes":
            return 200, {"routes": list(ROUTE_CATALOG), "count": len(ROUTE_CATALOG)}

        if verb == "POST" and route == "/api/recall/channels":
            query = PetSymptomQuery.from_dict(body)
            top_k = int(body["top_k"]) if "top_k" in body else None
            scale_override = body.get("scale_override")
            bundle = rt.recall_svc.recall(query, top_k=top_k, scale_override=scale_override)
            return 200, bundle.to_dict()

        if verb == "POST" and route == "/api/calibrator/fuse":
            query = PetSymptomQuery.from_dict(body)
            enable_ips = bool(body.get("enable_ips", True))
            scale_override = body.get("scale_override")
            bundle = rt.recall_svc.recall(query, scale_override=scale_override)
            fused = rt.calibrator_svc.fuse_bundle(bundle, enable_ips=enable_ips)
            return 200, fused.to_dict()

        if verb == "POST" and route == "/api/permits/adjudicate":
            sku_id = str(body["sku_id"])
            species = str(body.get("species", "canine"))
            eval_ts = str(body.get("eval_timestamp", "2026-12-04T08:00:00Z"))
            verdict = rt.permit_svc.adjudicate(sku_id=sku_id, species=species, eval_timestamp=eval_ts)
            return 200, verdict.to_dict()

        if verb == "GET" and route == "/api/quarantine/active":
            return 200, rt.quarantine_svc.get_active_epoch().to_dict()

        if verb == "POST" and route == "/api/quarantine/publish":
            epoch_id = str(body["epoch_id"])
            hierarchy = dict(body.get("region_hierarchy", {}))
            restrictions = [
                QuarantineRestriction.from_dict(item) for item in body.get("restrictions", [])
            ]
            published = rt.quarantine_svc.publish_epoch(
                epoch_id=epoch_id,
                region_hierarchy=hierarchy,
                restrictions=restrictions,
                published_at=body.get("published_at"),
            )
            response = published.to_dict()
            # M5 监听器已在 publish_epoch 内同步执行疫区撤单与库存释放。
            release_report = rt.warehouse_svc.last_quarantine_release_report
            if release_report is not None and release_report.epoch_id == published.epoch_id:
                response["quarantine_hold_release"] = release_report.to_dict()
            return 200, response

        if verb == "POST" and route in ("/api/warehouse/allocate", "/api/warehouse/orders", "/api/warehouse/reserve"):
            return _handle_warehouse_allocate(
                body, rt, force_order=route != "/api/warehouse/allocate"
            )

        order_route_match = _ORDER_KEY_ROUTE.match(route)
        if order_route_match is not None:
            order_key = order_route_match.group(1)
            action = order_route_match.group(2)
            if verb == "GET" and action is None:
                order_result = rt.warehouse_svc.get_order_allocation(order_key)
                if order_result is None:
                    return 404, {"error": "ORDER_NOT_FOUND", "order_key": order_key}
                return 200, order_result.to_dict()
            if verb == "POST" and action == "confirm":
                return 200, rt.warehouse_svc.confirm_order(order_key).to_dict()
            if verb == "POST" and action == "cancel":
                reason = str(body.get("reason", "CLINIC_CANCELLED")) if body else "CLINIC_CANCELLED"
                return 200, rt.warehouse_svc.cancel_order(order_key, reason=reason).to_dict()

        if verb == "GET" and route == "/api/warehouse/orders":
            status = query_params.get("status", [None])[0]
            limit = int(query_params.get("limit", ["50"])[0])
            return 200, {"orders": rt.warehouse_svc.list_orders(status=status, limit=limit)}

        if verb == "GET" and route == "/api/warehouse/reservations":
            status = query_params.get("status", [None])[0]
            order_key = query_params.get("order_id", query_params.get("order_key", [None]))[0]
            lot_key = query_params.get("lot_key", [None])[0]
            return 200, {
                "reservations": rt.warehouse_svc.list_reservations(
                    status=status, order_key=order_key, lot_key=lot_key
                )
            }

        if verb == "GET" and route == "/api/warehouse/inventory":
            sku_id = query_params.get("sku_id", [None])[0]
            return 200, {"inventory": rt.warehouse_svc.inventory_snapshot(sku_id=sku_id)}

        if verb == "POST" and route == "/api/warehouse/release-quarantine":
            epoch_override = None
            if body.get("epoch"):
                from pet_rx_recall.quarantine_region_gate.contracts import QuarantineEpoch

                epoch_override = QuarantineEpoch(
                    epoch_id=str(body["epoch"].get("epoch_id", "MANUAL")),
                    published_at=str(body["epoch"].get("published_at", "")),
                    content_hash=str(body["epoch"].get("content_hash", "")),
                    region_hierarchy=dict(body["epoch"].get("region_hierarchy", {})),
                    restrictions=tuple(
                        QuarantineRestriction.from_dict(item)
                        for item in body["epoch"].get("restrictions", [])
                    ),
                )
            report = rt.warehouse_svc.release_quarantine_holds(
                epoch=epoch_override,
                eval_timestamp=body.get("eval_timestamp"),
            )
            return 200, report.to_dict()

        if verb == "POST" and route == "/api/warehouse/reap-expired":
            reaped = rt.warehouse_svc.reap_expired_holds(
                now_timestamp=body.get("now_timestamp")
            )
            return 200, {"reap_report": reaped}

        if verb == "POST" and route == "/api/offers/assemble":
            query = PetSymptomQuery.from_dict(body)
            use_cache = bool(body.get("use_cache", True))
            enable_ips = bool(body.get("enable_ips", True))
            assembled = rt.assembler_svc.assemble(
                query=query,
                run_id=body.get("run_id"),
                use_cache=use_cache,
                enable_ips=enable_ips,
            )
            return 200, assembled.to_dict()

        if verb == "POST" and route == "/api/audit/reconcile":
            if "assembled_offers" in body:
                assembled = AssembledOfferResult.from_dict(body["assembled_offers"])
            else:
                query = PetSymptomQuery.from_dict(body)
                assembled = rt.assembler_svc.assemble(query=query, run_id=body.get("run_id"))
            report = rt.audit_svc.reconcile_and_record(assembled)
            response: dict[str, Any] = {"audit_report": report.to_dict()}
            if body.get("export_path"):
                manifest = rt.audit_svc.export_report_atomic(
                    report=report,
                    export_path=str(body["export_path"]),
                    assembled=assembled,
                )
                response["export_manifest"] = manifest.to_dict()
            return 200, response

        if verb == "GET" and route == "/api/audit/ledger":
            run_id_vals = query_params.get("run_id")
            if run_id_vals:
                entry = rt.audit_svc.get_ledger_entry(run_id_vals[0])
                if entry is None:
                    return 404, {"error": "AUDIT_RUN_NOT_FOUND", "run_id": run_id_vals[0]}
                return 200, entry
            limit = int(query_params.get("limit", ["20"])[0])
            return 200, {"entries": rt.audit_svc.list_ledger_entries(limit=limit)}

        return 404, {"error": "ROUTE_NOT_FOUND", "method": verb, "path": route}
    except OrderNotFoundError as exc:
        return 404, {"error": "ORDER_NOT_FOUND", "detail": str(exc)}
    except OrderStateConflictError as exc:
        return 409, {"error": "ORDER_STATE_CONFLICT", "detail": str(exc)}
    except IdempotencyConflictError as exc:
        return 409, {"error": "IDEMPOTENCY_CONFLICT", "detail": str(exc)}
    except LotCapacityExceededError as exc:
        return 409, {"error": "LOT_CAPACITY_EXCEEDED", "detail": str(exc)}
    except OrderIdentityRequiredError as exc:
        return 400, {"error": "ORDER_IDENTITY_REQUIRED", "detail": str(exc)}
    except (KeyError, ValueError, TypeError) as exc:
        return 400, {"error": "INVALID_REQUEST", "detail": str(exc)}
    finally:
        if owned_runtime:
            rt.close()


def create_http_server(
    host: str = "0.0.0.0",
    port: int = 8000,
    runtime: PetRxRuntime | None = None,
) -> ThreadingHTTPServer:
    """Create a stdlib ThreadingHTTPServer bound to the PetRxRuntime instance."""
    shared_rt = runtime or PetRxRuntime.bootstrap(
        db_path=os.environ.get("PET_RX_DB_PATH", ":memory:")
    )

    class PetRxHTTPServer(ThreadingHTTPServer):
        # 多诊所并发下单时 15+ 连接在屏障后同时到达；默认 backlog=5 在 GIL 争用下
        # 可能让突发连接在接受队列溢出时被对端复位，这里放大接受队列并确保工作线程为守护线程。
        request_queue_size = 128
        daemon_threads = True
        allow_reuse_address = True

    class PetRxRequestHandler(BaseHTTPRequestHandler):
        def _send_json(self, status_code: int, body: dict[str, Any]) -> None:
            encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(status_code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(encoded)))
            self.end_headers()
            self.wfile.write(encoded)

        def do_GET(self) -> None:
            status, payload = dispatch("GET", self.path, None, runtime=shared_rt)
            self._send_json(status, payload)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            try:
                parsed_body = json.loads(raw.decode("utf-8")) if raw else {}
            except json.JSONDecodeError as exc:
                self._send_json(400, {"error": "MALFORMED_JSON", "detail": str(exc)})
                return
            status, payload = dispatch("POST", self.path, parsed_body, runtime=shared_rt)
            self._send_json(status, payload)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = PetRxHTTPServer((host, port), PetRxRequestHandler)
    return server


def main() -> None:
    host = os.environ.get("PET_RX_HOST", "0.0.0.0")
    port = int(os.environ.get("PET_RX_PORT", "8000"))
    db_path = os.environ.get("PET_RX_DB_PATH", ":memory:")
    runtime = PetRxRuntime.bootstrap(db_path=db_path)
    server = create_http_server(host=host, port=port, runtime=runtime)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        runtime.close()


if __name__ == "__main__":
    main()
