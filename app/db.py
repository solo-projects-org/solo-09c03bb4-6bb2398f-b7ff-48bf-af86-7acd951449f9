"""SQLite access layer.

The database is the single source of truth for "the effective readings":
CSV imports are validated fully in Python and then applied in one transaction
as upserts keyed by (meter_id, hour_start).  A rejected batch never touches
the readings table.
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

from flask import current_app, g

from .config import default_db_path

SCHEMA = """
CREATE TABLE IF NOT EXISTS readings (
    meter_id    TEXT    NOT NULL,
    hour_start  TEXT    NOT NULL,          -- Beijing wall time 'YYYY-MM-DD HH:MM:SS'
    month       TEXT    NOT NULL,          -- 'YYYY-MM' (Beijing month)
    wh          INTEGER NOT NULL CHECK (wh >= 0),
    updated_at  TEXT    NOT NULL,
    PRIMARY KEY (meter_id, hour_start)
) WITHOUT ROWID;

CREATE INDEX IF NOT EXISTS idx_readings_month ON readings (month, meter_id);

CREATE TABLE IF NOT EXISTS import_batches (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    filename      TEXT    NOT NULL,
    month         TEXT,                     -- inferred / selected month (may be null on format failure)
    status        TEXT    NOT NULL,         -- 'success' | 'rejected'
    row_count     INTEGER NOT NULL DEFAULT 0,
    inserted      INTEGER NOT NULL DEFAULT 0,
    updated       INTEGER NOT NULL DEFAULT 0,
    unchanged     INTEGER NOT NULL DEFAULT 0,
    error_summary TEXT,
    created_at    TEXT    NOT NULL
);

CREATE TABLE IF NOT EXISTS schemes (
    role          TEXT PRIMARY KEY CHECK (role IN ('old', 'new')),
    prices_json   TEXT NOT NULL,            -- 24 decimal strings, index = hour of day
    threshold_kwh TEXT NOT NULL,
    surcharge     TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
"""


def connect(db_path: str | Path | None = None) -> sqlite3.Connection:
    path = Path(db_path) if db_path is not None else default_db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    # Multiple Gunicorn workers (or concurrent first requests) can initialize
    # a brand-new database at the same instant.  The WAL mode switch takes an
    # exclusive lock and may raise "database is locked" even with the busy
    # timeout set, so retry the mode switch with backoff instead of crashing
    # the worker during boot.
    for attempt in range(10):
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            break
        except sqlite3.OperationalError:
            if attempt == 9:
                raise
            time.sleep(0.1 * (attempt + 1))
    conn.execute("PRAGMA synchronous = NORMAL")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    conn.commit()


def get_db() -> sqlite3.Connection:
    """Connection scoped to the current Flask request/app context."""
    if "db" not in g:
        db_path = current_app.config.get("DB_PATH")
        conn = connect(db_path)
        init_db(conn)
        g.db = conn
    return g.db


def close_db(_exc: BaseException | None = None) -> None:
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_app(app: Any) -> None:
    app.teardown_appcontext(close_db)
    # Ensure the schema exists even for short-lived scripts / test clients.
    db_path = app.config.get("DB_PATH")
    conn = connect(db_path)
    try:
        init_db(conn)
    finally:
        conn.close()
