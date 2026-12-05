"""Public service facade for M3 veterinary permit validation with SQLite WAL persistence."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any, Sequence

from pet_rx_recall.core.vet_store_db import VetStoreDB, canonical_sha256
from pet_rx_recall.vet_permit_checker.contracts import (
    OverlapWindowConflict,
    PermitAdjudication,
    PermitEpochInfo,
    VetPermitRecord,
)
from pet_rx_recall.vet_permit_checker.permit_adjudicator import (
    PermitAdjudicator,
    detect_window_overlaps,
)


class VetPermitCheckerService:
    """Persists veterinary permits to SQLite WAL and performs deterministic rule adjudication."""

    def __init__(
        self,
        store: VetStoreDB,
        priority_table: dict[str, int] | None = None,
        block_on_overlap_conflict: bool = True,
    ) -> None:
        self._store = store
        self._adjudicator = PermitAdjudicator(
            priority_table=priority_table,
            block_on_overlap_conflict=block_on_overlap_conflict,
        )

    @classmethod
    def from_policy(
        cls,
        store: VetStoreDB,
        policy: dict[str, Any] | None = None,
    ) -> VetPermitCheckerService:
        cfg = (policy or {}).get("permit", {})
        return cls(
            store=store,
            priority_table=cfg.get("priority_table"),
            block_on_overlap_conflict=bool(cfg.get("block_on_overlap_conflict", True)),
        )

    def sync_registry(
        self,
        permits: Sequence[VetPermitRecord],
        epoch_id: str,
        activated_at: str | None = None,
    ) -> PermitEpochInfo:
        """Persist a full permit registry epoch to SQLite WAL and update active epoch hash."""
        now_iso = activated_at or dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
        ordered_dicts = [rec.to_dict() for rec in sorted(permits, key=lambda r: r.permit_id)]
        content_hash = canonical_sha256({"epoch_id": epoch_id, "permits": ordered_dicts})

        with self._store.transaction() as conn:
            conn.execute("DELETE FROM vet_permit_records")
            for rec in permits:
                conn.execute(
                    """
                    INSERT OR REPLACE INTO vet_permit_records (
                        permit_id, sku_id, approval_code, allowed_species_json,
                        rule_type, valid_from, valid_until, issuer, note,
                        registry_epoch, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        rec.permit_id,
                        rec.sku_id,
                        rec.approval_code,
                        json.dumps(list(rec.allowed_species), ensure_ascii=False),
                        rec.rule_type,
                        rec.valid_from,
                        rec.valid_until,
                        rec.issuer,
                        rec.note,
                        epoch_id,
                        now_iso,
                    ),
                )
            conn.execute("UPDATE vet_permit_epochs SET is_active = 0")
            conn.execute(
                """
                INSERT OR REPLACE INTO vet_permit_epochs (
                    epoch_id, content_hash, record_count, activated_at, is_active
                ) VALUES (?, ?, ?, ?, 1)
                """,
                (epoch_id, content_hash, len(permits), now_iso),
            )

        return PermitEpochInfo(
            epoch_id=epoch_id,
            content_hash=content_hash,
            record_count=len(permits),
            activated_at=now_iso,
        )

    def load_registry_file(self, registry_path: str | Path) -> PermitEpochInfo:
        """Load permits from JSON file and synchronize into SQLite WAL."""
        with Path(registry_path).open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        records = [VetPermitRecord.from_dict(item) for item in payload.get("permits", [])]
        epoch_id = str(payload.get("registry_version", "permit-reg-default"))
        return self.sync_registry(records, epoch_id=epoch_id)

    def get_active_epoch(self) -> PermitEpochInfo:
        """Return currently active permit epoch hash from SQLite WAL."""
        with self._store.transaction() as conn:
            row = conn.execute(
                """
                SELECT epoch_id, content_hash, record_count, activated_at
                FROM vet_permit_epochs
                WHERE is_active = 1
                ORDER BY activated_at DESC
                LIMIT 1
                """
            ).fetchone()
        if row is None:
            return PermitEpochInfo(
                epoch_id="UNINITIALIZED",
                content_hash=canonical_sha256([]),
                record_count=0,
                activated_at="",
            )
        return PermitEpochInfo(
            epoch_id=str(row["epoch_id"]),
            content_hash=str(row["content_hash"]),
            record_count=int(row["record_count"]),
            activated_at=str(row["activated_at"]),
        )

    def list_permits(self, sku_id: str | None = None) -> list[VetPermitRecord]:
        """Fetch persisted permits from SQLite WAL, optionally filtered by SKU."""
        with self._store.transaction() as conn:
            if sku_id:
                rows = conn.execute(
                    "SELECT * FROM vet_permit_records WHERE sku_id = ? ORDER BY permit_id",
                    (sku_id,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM vet_permit_records ORDER BY permit_id").fetchall()
        result: list[VetPermitRecord] = []
        for row in rows:
            result.append(
                VetPermitRecord(
                    permit_id=str(row["permit_id"]),
                    sku_id=str(row["sku_id"]),
                    approval_code=str(row["approval_code"]),
                    allowed_species=tuple(json.loads(str(row["allowed_species_json"]))),
                    rule_type=str(row["rule_type"]),
                    valid_from=str(row["valid_from"]),
                    valid_until=str(row["valid_until"]),
                    issuer=str(row["issuer"]),
                    note=str(row["note"]),
                )
            )
        return result

    def adjudicate(
        self,
        sku_id: str,
        species: str,
        eval_timestamp: str,
        permits_override: Sequence[VetPermitRecord] | None = None,
    ) -> PermitAdjudication:
        """Adjudicate whether a SKU has an unambiguous active veterinary permit."""
        records = list(permits_override) if permits_override is not None else self.list_permits(sku_id=sku_id)
        return self._adjudicator.adjudicate_sku(
            sku_id=sku_id,
            species=species,
            eval_timestamp=eval_timestamp,
            sku_permits=records,
        )

    def scan_all_overlaps(self) -> list[OverlapWindowConflict]:
        """Scan the entire persisted registry for overlapping permit validity windows."""
        return detect_window_overlaps(self.list_permits())
