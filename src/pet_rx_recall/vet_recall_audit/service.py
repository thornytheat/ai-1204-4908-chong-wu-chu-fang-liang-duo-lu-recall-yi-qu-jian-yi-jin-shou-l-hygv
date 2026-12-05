"""Public service facade for M7 audit reconciliation, SQLite WAL persistence, and atomic JSON export."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from pet_rx_recall.core.vet_store_db import VetStoreDB, atomic_write_json
from pet_rx_recall.pet_offer_assembler.contracts import AssembledOfferResult
from pet_rx_recall.vet_recall_audit.contracts import (
    AuditExportManifest,
    AuditReconciliationReport,
)
from pet_rx_recall.vet_recall_audit.reconcile_ledger import (
    build_reconciliation_report,
    summarize_ledger_series,
)


class VetRecallAuditService:
    """Reconciles candidate conservation, records audit ledgers in SQLite WAL, and exports atomic JSON."""

    def __init__(self, store: VetStoreDB) -> None:
        self._store = store

    def reconcile_and_record(
        self,
        assembled: AssembledOfferResult,
        created_at: str | None = None,
    ) -> AuditReconciliationReport:
        """Compute conservation audit report and persist into SQLite WAL ledger table."""
        report = build_reconciliation_report(assembled, created_at=created_at)
        with self._store.transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO vet_audit_ledger (
                    run_id, query_id, permit_epoch_hash, quarantine_epoch_hash,
                    recalled_count, compliant_count, blocked_count, conserved,
                    ledger_hash, summary_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    report.run_id,
                    report.query_id,
                    report.permit_epoch_hash,
                    report.quarantine_epoch_hash,
                    report.conservation.recalled_count,
                    report.conservation.compliant_count,
                    report.conservation.blocked_count,
                    1 if report.conserved else 0,
                    report.ledger_hash,
                    json.dumps(report.to_dict(), ensure_ascii=False),
                    report.created_at,
                ),
            )
        return report

    def get_ledger_entry(self, run_id: str) -> dict[str, Any] | None:
        """Fetch one persisted reconciliation ledger report by run_id."""
        with self._store.transaction() as conn:
            row = conn.execute(
                "SELECT summary_json FROM vet_audit_ledger WHERE run_id = ?",
                (run_id,),
            ).fetchone()
        if row is None:
            return None
        return dict(json.loads(str(row["summary_json"])))

    def list_ledger_entries(self, limit: int = 20) -> list[dict[str, Any]]:
        """List recent reconciliation ledger entries stored in SQLite WAL."""
        with self._store.transaction() as conn:
            rows = conn.execute(
                """
                SELECT summary_json FROM vet_audit_ledger
                ORDER BY created_at DESC, run_id DESC
                LIMIT ?
                """,
                (max(1, int(limit)),),
            ).fetchall()
        return [dict(json.loads(str(row["summary_json"]))) for row in rows]

    def export_report_atomic(
        self,
        report: AuditReconciliationReport,
        export_path: str | Path,
        assembled: AssembledOfferResult | None = None,
    ) -> AuditExportManifest:
        """Atomically write reconciliation ledger (and optional offer payload) to JSON."""
        bundle: dict[str, Any] = {
            "audit_report": report.to_dict(),
        }
        if assembled is not None:
            bundle["assembled_offers"] = assembled.to_dict()
        file_sha = atomic_write_json(export_path, bundle)
        return AuditExportManifest(
            run_id=report.run_id,
            export_path=str(Path(export_path)),
            file_sha256=file_sha,
            ledger_hash=report.ledger_hash,
            conserved=report.conserved,
        )

    def ledger_summary(self, limit: int = 50) -> dict[str, Any]:
        """Return cross-run conservation and epoch-drift aggregate over persisted ledger rows."""
        return summarize_ledger_series(self.list_ledger_entries(limit=limit))
