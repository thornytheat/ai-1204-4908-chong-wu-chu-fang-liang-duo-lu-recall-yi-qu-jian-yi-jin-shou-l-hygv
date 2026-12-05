"""SQLite WAL persistence store, atomic JSON export, and policy/hash helpers."""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
import sqlite3
import tempfile
import threading
from pathlib import Path
from typing import Any, Iterator

PROJECT_ROOT = Path(__file__).resolve().parents[3]
DEFAULT_POLICY_PATH = PROJECT_ROOT / "configs" / "vet_recall_policy.json"
DEFAULT_DATA_DIR = PROJECT_ROOT / "sample_data"


def parse_utc_iso(raw_ts: str) -> dt.datetime:
    """Parse an ISO-8601 timestamp into a timezone-aware UTC datetime."""
    cleaned = raw_ts.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    parsed = dt.datetime.fromisoformat(cleaned)
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def canonical_sha256(payload: Any) -> str:
    """Compute a deterministic SHA-256 hex digest for JSON-serializable state."""
    serialized = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def load_policy_config(policy_path: str | Path | None = None) -> dict[str, Any]:
    """Load the runtime veterinary recall and quarantine policy JSON."""
    target = Path(policy_path) if policy_path else Path(os.environ.get("PET_RX_POLICY_PATH", DEFAULT_POLICY_PATH))
    with target.open("r", encoding="utf-8") as handle:
        data = json.load(handle)
    data["_policy_hash"] = canonical_sha256(data)
    return data


def atomic_write_json(target_path: str | Path, payload: Any) -> str:
    """Atomically write formatted JSON via temp file + fsync + os.replace."""
    dest = Path(target_path)
    dest.parent.mkdir(parents=True, exist_ok=True)
    body = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_vet_", suffix=".json", dir=str(dest.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(body)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, dest)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


class VetStoreDB:
    """SQLite WAL state store shared across permit, quarantine, depot, cache, and audit tables."""

    SCHEMA_SQL = """
    CREATE TABLE IF NOT EXISTS vet_permit_records (
        permit_id TEXT PRIMARY KEY,
        sku_id TEXT NOT NULL,
        approval_code TEXT NOT NULL,
        allowed_species_json TEXT NOT NULL,
        rule_type TEXT NOT NULL,
        valid_from TEXT NOT NULL,
        valid_until TEXT NOT NULL,
        issuer TEXT NOT NULL,
        note TEXT NOT NULL,
        registry_epoch TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS vet_permit_epochs (
        epoch_id TEXT PRIMARY KEY,
        content_hash TEXT NOT NULL,
        record_count INTEGER NOT NULL,
        activated_at TEXT NOT NULL,
        is_active INTEGER NOT NULL DEFAULT 1
    );

    CREATE TABLE IF NOT EXISTS quarantine_epochs (
        epoch_id TEXT PRIMARY KEY,
        published_at TEXT NOT NULL,
        content_hash TEXT NOT NULL,
        hierarchy_json TEXT NOT NULL,
        restrictions_json TEXT NOT NULL,
        is_active INTEGER NOT NULL DEFAULT 1
    );

    CREATE TABLE IF NOT EXISTS warehouse_lot_allocations (
        allocation_id TEXT PRIMARY KEY,
        run_id TEXT NOT NULL,
        sku_id TEXT NOT NULL,
        quarantine_epoch_id TEXT NOT NULL,
        requested_units INTEGER NOT NULL,
        allocated_units INTEGER NOT NULL,
        plan_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS recall_offer_cache (
        query_signature TEXT PRIMARY KEY,
        composite_version_hash TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );

    CREATE TABLE IF NOT EXISTS vet_audit_ledger (
        run_id TEXT PRIMARY KEY,
        query_id TEXT NOT NULL,
        permit_epoch_hash TEXT NOT NULL,
        quarantine_epoch_hash TEXT NOT NULL,
        recalled_count INTEGER NOT NULL,
        compliant_count INTEGER NOT NULL,
        blocked_count INTEGER NOT NULL,
        conserved INTEGER NOT NULL,
        ledger_hash TEXT NOT NULL,
        summary_json TEXT NOT NULL,
        created_at TEXT NOT NULL
    );

    -- M5 并发占批台账：仓批实际可用件数的权威账本（total 为入库总量，reserved 为活跃占批/确认量）
    CREATE TABLE IF NOT EXISTS warehouse_lot_inventory (
        lot_key TEXT PRIMARY KEY,
        sku_id TEXT NOT NULL,
        depot_id TEXT NOT NULL,
        lot_code TEXT NOT NULL,
        region_code TEXT NOT NULL,
        total_units INTEGER NOT NULL CHECK (total_units >= 0),
        reserved_units INTEGER NOT NULL DEFAULT 0 CHECK (reserved_units >= 0),
        updated_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_warehouse_lot_inventory_sku
        ON warehouse_lot_inventory(sku_id);

    -- M5 处方单级配货订单：idempotency_key 为处方单幂等键，重试同处方单命中同一行，不重复扣减
    CREATE TABLE IF NOT EXISTS warehouse_order_allocations (
        idempotency_key TEXT PRIMARY KEY,
        order_id TEXT,
        prescription_id TEXT,
        clinic_id TEXT,
        sku_id TEXT NOT NULL,
        status TEXT NOT NULL,
        requested_units INTEGER NOT NULL,
        allocated_total INTEGER NOT NULL,
        shortfall_units INTEGER NOT NULL DEFAULT 0,
        request_fingerprint TEXT NOT NULL,
        plan_json TEXT NOT NULL,
        route_json TEXT NOT NULL,
        quarantine_epoch_id TEXT NOT NULL,
        quarantine_epoch_hash TEXT NOT NULL,
        eval_timestamp TEXT NOT NULL,
        hold_expires_at TEXT,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE INDEX IF NOT EXISTS idx_warehouse_order_rx
        ON warehouse_order_allocations(prescription_id);
    CREATE INDEX IF NOT EXISTS idx_warehouse_order_order
        ON warehouse_order_allocations(order_id);
    CREATE INDEX IF NOT EXISTS idx_warehouse_order_status
        ON warehouse_order_allocations(status);

    -- M5 仓批占批明细：一行对应一张处方单在一个仓批上的锁定件数
    CREATE TABLE IF NOT EXISTS warehouse_lot_reservations (
        reservation_id TEXT PRIMARY KEY,
        idempotency_key TEXT NOT NULL,
        order_id TEXT,
        prescription_id TEXT,
        clinic_id TEXT,
        lot_key TEXT NOT NULL,
        sku_id TEXT NOT NULL,
        depot_id TEXT NOT NULL,
        lot_code TEXT NOT NULL,
        region_code TEXT NOT NULL,
        units INTEGER NOT NULL CHECK (units > 0),
        status TEXT NOT NULL,
        quarantine_epoch_id TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT,
        released_at TEXT,
        release_reason TEXT,
        FOREIGN KEY (idempotency_key) REFERENCES warehouse_order_allocations(idempotency_key)
    );
    CREATE INDEX IF NOT EXISTS idx_warehouse_reservation_lot_status
        ON warehouse_lot_reservations(lot_key, status);
    CREATE INDEX IF NOT EXISTS idx_warehouse_reservation_idem
        ON warehouse_lot_reservations(idempotency_key);
    CREATE INDEX IF NOT EXISTS idx_warehouse_reservation_ttl
        ON warehouse_lot_reservations(status, expires_at);
    """

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        self._memory_conn: sqlite3.Connection | None = None
        # 共享内存连接会被 ThreadingHTTPServer 的工作线程与并发测试线程复用；
        # 用可重入锁把同一连接上的事务串行化，文件库则靠 SQLite WAL + busy_timeout 串行写。
        self._tx_lock = threading.RLock()
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        else:
            self._memory_conn = self._open_connection()
        self.initialize_schema()

    def _open_connection(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA busy_timeout = 15000")
        if self.db_path != ":memory:":
            conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA synchronous = NORMAL")
        return conn

    @contextlib.contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        if self._memory_conn is not None:
            conn = self._memory_conn
            with self._tx_lock:
                try:
                    yield conn
                    conn.commit()
                except Exception:
                    conn.rollback()
                    raise
            return

        conn = self._open_connection()
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def initialize_schema(self) -> None:
        with self.transaction() as conn:
            conn.executescript(self.SCHEMA_SQL)

    def journal_mode(self) -> str:
        with self.transaction() as conn:
            row = conn.execute("PRAGMA journal_mode").fetchone()
            return str(row[0]).lower() if row else "unknown"

    def close(self) -> None:
        if self._memory_conn is not None:
            self._memory_conn.close()
            self._memory_conn = None
