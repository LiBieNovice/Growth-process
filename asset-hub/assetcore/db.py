"""SQLite access and schema for the asset platform."""

from __future__ import annotations

import sqlite3
from datetime import datetime
from pathlib import Path


SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS assets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    asset_code TEXT NOT NULL UNIQUE,
    sn TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    brand TEXT NOT NULL DEFAULT '',
    model TEXT NOT NULL DEFAULT '',
    config TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT '',
    holder TEXT NOT NULL DEFAULT '',
    employee_no TEXT NOT NULL DEFAULT '',
    department TEXT NOT NULL DEFAULT '',
    location TEXT NOT NULL DEFAULT '',
    acquisition_method TEXT NOT NULL DEFAULT '',
    acquire_date TEXT NOT NULL DEFAULT '',
    lease_start TEXT NOT NULL DEFAULT '',
    lease_end TEXT NOT NULL DEFAULT '',
    supplier TEXT NOT NULL DEFAULT '',
    purchase_order TEXT NOT NULL DEFAULT '',
    quantity REAL,
    notes TEXT NOT NULL DEFAULT '',
    attributes TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS batches (
    id TEXT PRIMARY KEY,
    created_by INTEGER,
    created_at TEXT NOT NULL,
    applied_at TEXT,
    status TEXT NOT NULL DEFAULT 'preview',
    sn_source TEXT NOT NULL DEFAULT '',
    code_source TEXT NOT NULL DEFAULT '资产编码'
);

CREATE TABLE IF NOT EXISTS batch_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id TEXT NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    original_name TEXT NOT NULL,
    current_name TEXT NOT NULL,
    new_name TEXT NOT NULL DEFAULT '',
    extension TEXT NOT NULL DEFAULT '',
    file_size INTEGER NOT NULL DEFAULT 0,
    qr_text TEXT NOT NULL DEFAULT '',
    sn TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'error',
    message TEXT NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_assets_category ON assets(category);
CREATE INDEX IF NOT EXISTS idx_assets_status ON assets(status);
CREATE INDEX IF NOT EXISTS idx_batch_items_batch ON batch_items(batch_id, seq);

-- Append-only history. The application never updates or deletes these rows;
-- deleting an asset, batch, or saved plan therefore cannot erase its history.
CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    occurred_at TEXT NOT NULL,
    actor_id INTEGER,
    actor_name TEXT NOT NULL DEFAULT '',
    category TEXT NOT NULL,
    action TEXT NOT NULL,
    status TEXT NOT NULL,
    title TEXT NOT NULL,
    summary TEXT NOT NULL DEFAULT '',
    detail_json TEXT NOT NULL DEFAULT '{}',
    entity_type TEXT NOT NULL DEFAULT '',
    entity_id TEXT NOT NULL DEFAULT '',
    related_task_id TEXT NOT NULL DEFAULT '',
    source TEXT NOT NULL DEFAULT 'manual',
    duration_ms INTEGER,
    search_text TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_audit_time ON audit_events(occurred_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_audit_category ON audit_events(category, status);
CREATE TRIGGER IF NOT EXISTS audit_events_no_update
BEFORE UPDATE ON audit_events BEGIN
    SELECT RAISE(ABORT, 'audit events are append-only');
END;
CREATE TRIGGER IF NOT EXISTS audit_events_no_delete
BEFORE DELETE ON audit_events BEGIN
    SELECT RAISE(ABORT, 'audit events are append-only');
END;

-- A directory task is one preview/execution of local image folders. It is kept
-- separate from uploaded batches so existing upload/report behaviour stays intact.
CREATE TABLE IF NOT EXISTS directory_tasks (
    id TEXT PRIMARY KEY,
    created_by INTEGER,
    created_at TEXT NOT NULL,
    executed_at TEXT,
    undone_at TEXT,
    status TEXT NOT NULL DEFAULT 'preview',
    mode TEXT NOT NULL CHECK (mode IN ('copy', 'inplace')),
    source_dir TEXT NOT NULL,
    output_dir TEXT NOT NULL,
    recursive INTEGER NOT NULL DEFAULT 0,
    preserve_structure INTEGER NOT NULL DEFAULT 1,
    match_col TEXT NOT NULL,
    name_col TEXT NOT NULL,
    name_template TEXT NOT NULL DEFAULT '{设备序列号}',
    mapping_source TEXT NOT NULL DEFAULT 'ledger',
    workbook_name TEXT NOT NULL DEFAULT '',
    workbook_rel TEXT NOT NULL DEFAULT '',
    trigger_source TEXT NOT NULL DEFAULT 'manual',
    plan_id INTEGER,
    plan_name TEXT NOT NULL DEFAULT '',
    duration_ms INTEGER,
    error TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS directory_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL REFERENCES directory_tasks(id) ON DELETE CASCADE,
    seq INTEGER NOT NULL,
    source_rel TEXT NOT NULL,
    target_rel TEXT NOT NULL DEFAULT '',
    original_name TEXT NOT NULL,
    target_name TEXT NOT NULL DEFAULT '',
    extension TEXT NOT NULL DEFAULT '',
    file_size INTEGER NOT NULL DEFAULT 0,
    mtime_ns INTEGER NOT NULL DEFAULT 0,
    qr_text TEXT NOT NULL DEFAULT '',
    match_value TEXT NOT NULL DEFAULT '',
    name_value TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'error',
    message TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_directory_items_task ON directory_items(task_id, seq);

CREATE TABLE IF NOT EXISTS directory_staging (
    token TEXT PRIMARY KEY,
    filename TEXT NOT NULL,
    path_rel TEXT NOT NULL,
    created_by INTEGER,
    created_at TEXT NOT NULL,
    settings_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rename_plans (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 0,
    source_dir TEXT NOT NULL,
    output_dir TEXT NOT NULL,
    mode TEXT NOT NULL CHECK (mode IN ('copy', 'inplace')),
    recursive INTEGER NOT NULL DEFAULT 0,
    preserve_structure INTEGER NOT NULL DEFAULT 1,
    match_col TEXT NOT NULL DEFAULT '资产编码',
    name_col TEXT NOT NULL DEFAULT '设备序列号',
    name_template TEXT NOT NULL DEFAULT '{设备序列号}',
    created_by INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    last_run_at TEXT,
    last_status TEXT NOT NULL DEFAULT '',
    last_task_id TEXT NOT NULL DEFAULT '',
    last_message TEXT NOT NULL DEFAULT ''
);
"""


def now_text() -> str:
    """Return local wall-clock time for display in the operator's timezone."""
    return datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S")


def connect(db_path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 10000")
    return conn


def init_db(db_path: str | Path) -> None:
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    conn = connect(db_path)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(SCHEMA)
        conn.commit()
    finally:
        conn.close()


def get_meta(conn: sqlite3.Connection, key: str, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES (?, ?) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )
