"""SQLite 持久化：底图格网、水位档、闸口版本、报告版本。

换报采用"新版本行 + 当前指针在同一事务内切换"：旧闸口记录与旧报告行永不
更新、永不删除，因此重算期间及换报失败后原报告始终可查。
"""
from __future__ import annotations

import sqlite3
import threading
from contextlib import contextmanager
from typing import Iterator

from .config import DB_PATH

_init_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS flood_events (
    id                        TEXT PRIMARY KEY,
    name                      TEXT NOT NULL,
    created_at                TEXT NOT NULL,
    grid_rows                 INTEGER NOT NULL,
    grid_cols                 INTEGER NOT NULL,
    gate_edge_eid             INTEGER,
    gate_edge_key             TEXT,
    current_gate_version_id   TEXT,
    current_report_id         TEXT
);

CREATE TABLE IF NOT EXISTS map_cells (
    flood_id  TEXT NOT NULL REFERENCES flood_events(id) ON DELETE CASCADE,
    idx       INTEGER NOT NULL,
    row       INTEGER NOT NULL,
    col       INTEGER NOT NULL,
    elevation REAL NOT NULL,
    is_entry  INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (flood_id, idx)
);

CREATE TABLE IF NOT EXISTS levee_edges (
    flood_id  TEXT NOT NULL REFERENCES flood_events(id) ON DELETE CASCADE,
    eid       INTEGER NOT NULL,
    edge_key  TEXT NOT NULL,
    r1        INTEGER NOT NULL,
    c1        INTEGER NOT NULL,
    r2        INTEGER NOT NULL,
    c2        INTEGER NOT NULL,
    is_gate   INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (flood_id, eid)
);

CREATE TABLE IF NOT EXISTS road_segments (
    flood_id    TEXT NOT NULL REFERENCES flood_events(id) ON DELETE CASCADE,
    segment_id  TEXT NOT NULL,
    name        TEXT NOT NULL,
    ord         INTEGER NOT NULL,
    PRIMARY KEY (flood_id, segment_id)
);

CREATE TABLE IF NOT EXISTS segment_cells (
    flood_id    TEXT NOT NULL REFERENCES flood_events(id) ON DELETE CASCADE,
    segment_id  TEXT NOT NULL,
    idx         INTEGER NOT NULL,
    PRIMARY KEY (flood_id, segment_id, idx)
);

CREATE TABLE IF NOT EXISTS water_levels (
    flood_id   TEXT NOT NULL REFERENCES flood_events(id) ON DELETE CASCADE,
    hour       INTEGER NOT NULL,
    level      REAL NOT NULL,
    PRIMARY KEY (flood_id, hour)
);

CREATE TABLE IF NOT EXISTS gate_versions (
    id                TEXT PRIMARY KEY,
    flood_id           TEXT NOT NULL REFERENCES flood_events(id) ON DELETE CASCADE,
    version_no         INTEGER NOT NULL,
    gate_edge_eid      INTEGER NOT NULL,
    gate_edge_key      TEXT NOT NULL,
    periods_json       TEXT NOT NULL,
    status             TEXT NOT NULL,           -- active | superseded | rejected
    error_code         TEXT,
    error_message      TEXT,
    created_at         TEXT NOT NULL,
    UNIQUE (flood_id, version_no)
);

CREATE TABLE IF NOT EXISTS reports (
    id                TEXT PRIMARY KEY,
    flood_id          TEXT NOT NULL REFERENCES flood_events(id) ON DELETE CASCADE,
    gate_version_id   TEXT NOT NULL REFERENCES gate_versions(id),
    version_no        INTEGER NOT NULL,
    status            TEXT NOT NULL,           -- ready
    result_json       TEXT NOT NULL,
    created_at        TEXT NOT NULL,
    UNIQUE (flood_id, version_no)
);

CREATE INDEX IF NOT EXISTS idx_map_cells_flood ON map_cells(flood_id);
CREATE INDEX IF NOT EXISTS idx_water_levels_flood ON water_levels(flood_id);
CREATE INDEX IF NOT EXISTS idx_gate_versions_flood ON gate_versions(flood_id, version_no);
CREATE INDEX IF NOT EXISTS idx_reports_flood ON reports(flood_id, version_no);
"""


def connect() -> sqlite3.Connection:
    import os

    parent = os.path.dirname(os.path.abspath(DB_PATH))
    os.makedirs(parent, exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn


def init_db() -> None:
    with _init_lock:
        conn = connect()
        try:
            conn.executescript(SCHEMA)
            conn.commit()
        finally:
            conn.close()


@contextmanager
def session(write: bool = False) -> Iterator[sqlite3.Connection]:
    """请求级连接；write=True 时正常退出提交，异常回滚。"""
    conn = connect()
    try:
        yield conn
        if write:
            conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
