"""Public service facade for M4 quarantine region gate with SQLite WAL persistence."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any, Callable, Sequence

from pet_rx_recall.core.vet_store_db import VetStoreDB
from pet_rx_recall.quarantine_region_gate.contracts import (
    QuarantineDecision,
    QuarantineEpoch,
    QuarantineRestriction,
)
from pet_rx_recall.quarantine_region_gate.quarantine_registry import (
    build_epoch_fingerprint,
    compute_composite_cache_key,
    evaluate_quarantine_gate,
    validate_region_hierarchy_dag,
)

EpochPublishedListener = Callable[[QuarantineEpoch], None]


class QuarantineRegionGateService:
    """Manages versioned epidemic quarantine lists in SQLite WAL and checks route compliance."""

    def __init__(self, store: VetStoreDB) -> None:
        self._store = store
        self._publish_listeners: list[EpochPublishedListener] = []

    def add_publish_listener(self, listener: EpochPublishedListener) -> None:
        """Register a synchronous callback invoked after a new epoch is committed.

        M5 warehouse lot guard uses this hook so that a lockdown publication
        immediately invalidates and releases every held quota bound to blocked routes.
        Listeners run in publication order inside the caller's thread; a failure
        propagates so the lockdown reconciliation cannot be silently skipped.
        """
        self._publish_listeners.append(listener)

    def _notify_epoch_published(self, epoch: QuarantineEpoch) -> None:
        for listener in list(self._publish_listeners):
            listener(epoch)

    def publish_epoch(
        self,
        epoch_id: str,
        region_hierarchy: dict[str, str],
        restrictions: Sequence[QuarantineRestriction],
        published_at: str | None = None,
    ) -> QuarantineEpoch:
        """Validate DAG acyclicity, compute epoch SHA-256, and activate in SQLite WAL."""
        validate_region_hierarchy_dag(region_hierarchy)
        ts = published_at or dt.datetime.now(dt.timezone.utc).isoformat().replace("+00:00", "Z")
        content_hash = build_epoch_fingerprint(epoch_id, region_hierarchy, restrictions)

        with self._store.transaction() as conn:
            conn.execute("UPDATE quarantine_epochs SET is_active = 0")
            conn.execute(
                """
                INSERT OR REPLACE INTO quarantine_epochs (
                    epoch_id, published_at, content_hash,
                    hierarchy_json, restrictions_json, is_active
                ) VALUES (?, ?, ?, ?, ?, 1)
                """,
                (
                    epoch_id,
                    ts,
                    content_hash,
                    json.dumps(region_hierarchy, ensure_ascii=False, sort_keys=True),
                    json.dumps([r.to_dict() for r in restrictions], ensure_ascii=False),
                ),
            )

        epoch = QuarantineEpoch(
            epoch_id=epoch_id,
            published_at=ts,
            content_hash=content_hash,
            region_hierarchy=dict(region_hierarchy),
            restrictions=tuple(restrictions),
        )
        # 同步通知下游（M5 占批台账）执行疫区撤单与库存释放；
        # 此时新版本已提交，监听器在独立事务中完成占批失效。
        self._notify_epoch_published(epoch)
        return epoch

    def load_epoch_from_file(
        self,
        quarantine_path: str | Path,
        section: str = "initial_epoch",
    ) -> QuarantineEpoch:
        """Load an epoch definition from sample JSON and publish as active."""
        with Path(quarantine_path).open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
        block = payload[section] if section in payload else payload
        restrictions = [
            QuarantineRestriction.from_dict(item)
            for item in block.get("restrictions", [])
        ]
        return self.publish_epoch(
            epoch_id=str(block["epoch_id"]),
            region_hierarchy=dict(block.get("region_hierarchy", {})),
            restrictions=restrictions,
            published_at=str(block.get("published_at", "")) or None,
        )

    def get_active_epoch(self) -> QuarantineEpoch:
        """Read currently active quarantine epoch from SQLite WAL."""
        with self._store.transaction() as conn:
            row = conn.execute(
                """
                SELECT epoch_id, published_at, content_hash, hierarchy_json, restrictions_json
                FROM quarantine_epochs
                WHERE is_active = 1
                ORDER BY published_at DESC
                LIMIT 1
                """
            ).fetchone()
        if row is None:
            empty_hash = build_epoch_fingerprint("EMPTY", {}, ())
            return QuarantineEpoch(
                epoch_id="EMPTY",
                published_at="",
                content_hash=empty_hash,
                region_hierarchy={},
                restrictions=(),
            )
        raw_restrictions = json.loads(str(row["restrictions_json"]))
        return QuarantineEpoch(
            epoch_id=str(row["epoch_id"]),
            published_at=str(row["published_at"]),
            content_hash=str(row["content_hash"]),
            region_hierarchy=dict(json.loads(str(row["hierarchy_json"]))),
            restrictions=tuple(QuarantineRestriction.from_dict(item) for item in raw_restrictions),
        )

    def evaluate_route(
        self,
        origin_region: str,
        destination_region: str,
        species: str,
        protein_sources: Sequence[str],
        eval_timestamp: str,
        epoch_override: QuarantineEpoch | None = None,
    ) -> QuarantineDecision:
        """Check whether an origin->destination diet dispatch is blocked by epidemic rules."""
        epoch = epoch_override if epoch_override is not None else self.get_active_epoch()
        return evaluate_quarantine_gate(
            epoch=epoch,
            origin_region=origin_region,
            destination_region=destination_region,
            species=species,
            protein_sources=protein_sources,
            eval_timestamp=eval_timestamp,
        )

    @staticmethod
    def build_cache_key(
        code_version: str,
        policy_hash: str,
        permit_epoch_hash: str,
        quarantine_epoch_hash: str,
        query_signature: str,
    ) -> str:
        """Compute  upstream dependency fingerprint for recall cache invalidation."""
        return compute_composite_cache_key(
            code_version=code_version,
            policy_hash=policy_hash,
            permit_epoch_hash=permit_epoch_hash,
            quarantine_epoch_hash=quarantine_epoch_hash,
            query_signature=query_signature,
        )
