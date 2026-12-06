"""SQLite 仓储：所有 SQL 与行→dict 组装。事务由调用方用 db.session(write=True) 管理。"""
from __future__ import annotations

import json
import sqlite3
import uuid
from datetime import datetime, timezone
from typing import Any

from .domain import PreparedFlood, PreparedGateReport
from .geo import BaseMap, LeveeEdge, Segment


def new_id() -> str:
    return uuid.uuid4().hex


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def periods_to_json(periods: list[tuple[int, int]]) -> str:
    return json.dumps(
        [{"start_hour": s, "end_hour": e} for s, e in periods],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def periods_from_json(raw: str) -> list[tuple[int, int]]:
    data = json.loads(raw)
    return [(int(p["start_hour"]), int(p["end_hour"])) for p in data]


def gate_version_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "gate_version_id": row["id"],
        "flood_id": row["flood_id"],
        "version_no": row["version_no"],
        "gate_edge_eid": row["gate_edge_eid"],
        "gate_edge_key": row["gate_edge_key"],
        "periods": [
            {"start_hour": s, "end_hour": e}
            for s, e in periods_from_json(row["periods_json"])
        ],
        "status": row["status"],
        "error_code": row["error_code"],
        "error_message": row["error_message"],
        "created_at": row["created_at"],
        "is_current": False,  # 由调用方按指针填充
    }


def insert_flood_with_report(
    conn: sqlite3.Connection,
    prepared: PreparedFlood,
    report: dict[str, Any],
) -> dict[str, str | int]:
    bm = prepared.base_map
    flood_id = new_id()
    gate_id = new_id()
    report_id = new_id()
    ts = now_iso()
    gate_key = bm.levee[bm.gate_eid].key if bm.gate_eid is not None else None
    entry_idx_set = set(bm.entry_idx)

    conn.execute(
        """INSERT INTO flood_events
           (id, name, created_at, grid_rows, grid_cols, gate_edge_eid, gate_edge_key,
            current_gate_version_id, current_report_id)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (
            flood_id,
            prepared.name,
            ts,
            bm.rows,
            bm.cols,
            bm.gate_eid,
            gate_key,
            gate_id,
            report_id,
        ),
    )

    cell_rows = [
        (
            flood_id,
            idx,
            r,
            c,
            float(bm.elev[idx]),
            1 if idx in entry_idx_set else 0,
        )
        for idx, (r, c) in enumerate(divmod(i, bm.cols) for i in range(bm.n_cells))
    ]
    conn.executemany(
        "INSERT INTO map_cells (flood_id, idx, row, col, elevation, is_entry) VALUES (?,?,?,?,?,?)",
        cell_rows,
    )

    for edge in bm.levee.values():
        conn.execute(
            """INSERT INTO levee_edges
               (flood_id, eid, edge_key, r1, c1, r2, c2, is_gate)
               VALUES (?,?,?,?,?,?,?,?)""",
            (
                flood_id,
                edge.eid,
                edge.key,
                edge.a[0],
                edge.a[1],
                edge.b[0],
                edge.b[1],
                1 if edge.is_gate else 0,
            ),
        )

    for ordinal, seg in enumerate(bm.segments):
        conn.execute(
            "INSERT INTO road_segments (flood_id, segment_id, name, ord) VALUES (?,?,?,?)",
            (flood_id, seg.segment_id, seg.name, ordinal),
        )
        conn.executemany(
            "INSERT OR IGNORE INTO segment_cells (flood_id, segment_id, idx) VALUES (?,?,?)",
            [(flood_id, seg.segment_id, idx) for idx in seg.cells],
        )

    conn.executemany(
        "INSERT INTO water_levels (flood_id, hour, level) VALUES (?,?,?)",
        [(flood_id, h, float(lvl)) for h, lvl in sorted(prepared.levels.items())],
    )

    conn.execute(
        """INSERT INTO gate_versions
           (id, flood_id, version_no, gate_edge_eid, gate_edge_key, periods_json,
            status, error_code, error_message, created_at)
           VALUES (?,?,?,?,?,?, 'active', NULL, NULL, ?)""",
        (
            gate_id,
            flood_id,
            1,
            bm.gate_eid,
            gate_key,
            periods_to_json(prepared.periods),
            ts,
        ),
    )
    conn.execute(
        """INSERT INTO reports
           (id, flood_id, gate_version_id, version_no, status, result_json, created_at)
           VALUES (?,?,?,1,'ready',?,?)""",
        (report_id, flood_id, gate_id, json.dumps(report, ensure_ascii=False), ts),
    )
    return {"flood_id": flood_id, "gate_version_id": gate_id, "report_id": report_id, "version_no": 1}


def insert_rejected_gate(
    conn: sqlite3.Connection,
    flood_id: str,
    bm: BaseMap,
    periods: list[tuple[int, int]],
    code: str,
    message: str,
) -> dict[str, Any]:
    """登记一次未生效的换报尝试（审计留痕），不触碰当前指针。"""
    row = conn.execute(
        "SELECT COALESCE(MAX(version_no), 0) + 1 AS next_no FROM gate_versions WHERE flood_id=?",
        (flood_id,),
    ).fetchone()
    version_no = int(row["next_no"])
    gid = new_id()
    ts = now_iso()
    gate_key = bm.levee[bm.gate_eid].key if bm.gate_eid is not None else None
    conn.execute(
        """INSERT INTO gate_versions
           (id, flood_id, version_no, gate_edge_eid, gate_edge_key, periods_json,
            status, error_code, error_message, created_at)
           VALUES (?,?,?,?,?,?,'rejected',?,?,?)""",
        (
            gid,
            flood_id,
            version_no,
            bm.gate_eid if bm.gate_eid is not None else -1,
            gate_key,
            periods_to_json(periods),
            code,
            message,
            ts,
        ),
    )
    return {"gate_version_id": gid, "version_no": version_no, "status": "rejected"}


def switch_gate_report(
    conn: sqlite3.Connection,
    flood_id: str,
    prepared: PreparedGateReport,
    report: dict[str, Any],
) -> dict[str, Any]:
    """原子切换：插入新闸口版本 + 新报告，旧 active 置 superseded，移动当前指针。"""
    row = conn.execute(
        "SELECT COALESCE(MAX(version_no), 0) + 1 AS next_no FROM gate_versions WHERE flood_id=?",
        (flood_id,),
    ).fetchone()
    version_no = int(row["next_no"])
    gid = new_id()
    rid = new_id()
    ts = now_iso()
    gate_key = None
    bm_gate = conn.execute(
        "SELECT gate_edge_key FROM flood_events WHERE id=?", (flood_id,)
    ).fetchone()
    if bm_gate is not None:
        gate_key = bm_gate["gate_edge_key"]

    conn.execute(
        """INSERT INTO gate_versions
           (id, flood_id, version_no, gate_edge_eid, gate_edge_key, periods_json,
            status, error_code, error_message, created_at)
           VALUES (?,?,?,?,?,?,'active',NULL,NULL,?)""",
        (
            gid,
            flood_id,
            version_no,
            prepared.gate_eid,
            gate_key,
            periods_to_json(prepared.periods),
            ts,
        ),
    )
    conn.execute(
        """INSERT INTO reports
           (id, flood_id, gate_version_id, version_no, status, result_json, created_at)
           VALUES (?,?,?,?, 'ready', ?, ?)""",
        (
            rid,
            flood_id,
            gid,
            version_no,
            json.dumps(report, ensure_ascii=False),
            ts,
        ),
    )
    # 旧的生效版本归档（同一事务内）
    conn.execute(
        "UPDATE gate_versions SET status='superseded' WHERE flood_id=? AND status='active' AND id<>?",
        (flood_id, gid),
    )
    conn.execute(
        """UPDATE flood_events
           SET current_gate_version_id=?, current_report_id=?
           WHERE id=?""",
        (gid, rid, flood_id),
    )
    return {"gate_version_id": gid, "report_id": rid, "version_no": version_no}


def list_floods(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT f.*,
               (SELECT COUNT(*) FROM water_levels w WHERE w.flood_id=f.id) AS level_count,
               (SELECT COUNT(*) FROM road_segments s WHERE s.flood_id=f.id) AS segment_count,
               (SELECT COUNT(*) FROM levee_edges l WHERE l.flood_id=f.id) AS levee_edge_count,
               (SELECT COUNT(*) FROM gate_versions g WHERE g.flood_id=f.id) AS gate_version_count,
               (SELECT COUNT(*) FROM reports r WHERE r.flood_id=f.id) AS report_count
        FROM flood_events f
        ORDER BY f.created_at DESC, f.rowid DESC
        """
    ).fetchall()
    return [
        {
            "flood_id": r["id"],
            "name": r["name"],
            "created_at": r["created_at"],
            "grid_rows": r["grid_rows"],
            "grid_cols": r["grid_cols"],
            "cell_count": r["grid_rows"] * r["grid_cols"],
            "gate_edge_key": r["gate_edge_key"],
            "current_gate_version_id": r["current_gate_version_id"],
            "current_report_id": r["current_report_id"],
            "water_level_count": r["level_count"],
            "segment_count": r["segment_count"],
            "levee_edge_count": r["levee_edge_count"],
            "gate_version_count": r["gate_version_count"],
            "report_count": r["report_count"],
        }
        for r in rows
    ]


def get_flood_row(conn: sqlite3.Connection, flood_id: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM flood_events WHERE id=?", (flood_id,)).fetchone()


def load_base_map(conn: sqlite3.Connection, flood_id: str) -> BaseMap | None:
    frow = get_flood_row(conn, flood_id)
    if frow is None:
        return None
    rows, cols = frow["grid_rows"], frow["grid_cols"]
    cell_rows = conn.execute(
        "SELECT idx, row, col, elevation, is_entry FROM map_cells WHERE flood_id=? ORDER BY idx",
        (flood_id,),
    ).fetchall()
    if len(cell_rows) != rows * cols:
        raise RuntimeError(f"底图格网数据不完整：{flood_id}")
    elev = [float(r["elevation"]) for r in cell_rows]
    entry_idx = [int(r["idx"]) for r in cell_rows if r["is_entry"]]

    levee: dict[int, LeveeEdge] = {}
    for r in conn.execute(
        "SELECT eid, edge_key, r1, c1, r2, c2, is_gate FROM levee_edges WHERE flood_id=?",
        (flood_id,),
    ).fetchall():
        levee[int(r["eid"])] = LeveeEdge(
            eid=int(r["eid"]),
            key=r["edge_key"],
            a=(int(r["r1"]), int(r["c1"])),
            b=(int(r["r2"]), int(r["c2"])),
            is_gate=bool(r["is_gate"]),
        )

    segments: list[Segment] = []
    for s in conn.execute(
        "SELECT segment_id, name, ord FROM road_segments WHERE flood_id=? ORDER BY ord",
        (flood_id,),
    ).fetchall():
        cell_idxs = [
            int(r["idx"])
            for r in conn.execute(
                "SELECT idx FROM segment_cells WHERE flood_id=? AND segment_id=? ORDER BY idx",
                (flood_id, s["segment_id"]),
            ).fetchall()
        ]
        segments.append(
            Segment(segment_id=s["segment_id"], name=s["name"], cells=cell_idxs)
        )

    gate_eid = frow["gate_edge_eid"]
    gate_eid = int(gate_eid) if gate_eid is not None else None
    return BaseMap(
        rows=rows,
        cols=cols,
        elev=elev,
        entry_idx=entry_idx,
        segments=segments,
        levee=levee,
        gate_eid=gate_eid,
    )


def load_levels(conn: sqlite3.Connection, flood_id: str) -> dict[int, float]:
    return {
        int(r["hour"]): float(r["level"])
        for r in conn.execute(
            "SELECT hour, level FROM water_levels WHERE flood_id=? ORDER BY hour", (flood_id,)
        ).fetchall()
    }


def list_gate_versions(conn: sqlite3.Connection, flood_id: str) -> list[dict[str, Any]]:
    frow = get_flood_row(conn, flood_id)
    current_gid = frow["current_gate_version_id"] if frow else None
    rows = conn.execute(
        "SELECT * FROM gate_versions WHERE flood_id=? ORDER BY version_no DESC", (flood_id,)
    ).fetchall()
    out = []
    for r in rows:
        d = gate_version_to_dict(r)
        d["is_current"] = r["id"] == current_gid
        out.append(d)
    return out


def get_gate_version(conn: sqlite3.Connection, gid: str) -> dict[str, Any] | None:
    r = conn.execute("SELECT * FROM gate_versions WHERE id=?", (gid,)).fetchone()
    if r is None:
        return None
    d = gate_version_to_dict(r)
    frow = get_flood_row(conn, r["flood_id"])
    d["is_current"] = bool(frow and frow["current_gate_version_id"] == gid)
    return d


def list_reports(conn: sqlite3.Connection, flood_id: str) -> list[dict[str, Any]]:
    frow = get_flood_row(conn, flood_id)
    current_rid = frow["current_report_id"] if frow else None
    rows = conn.execute(
        """SELECT r.id, r.flood_id, r.gate_version_id, r.version_no, r.status,
                  r.created_at, g.status AS gate_status
           FROM reports r JOIN gate_versions g ON g.id = r.gate_version_id
           WHERE r.flood_id=? ORDER BY r.version_no DESC""",
        (flood_id,),
    ).fetchall()
    return [
        {
            "report_id": r["id"],
            "flood_id": r["flood_id"],
            "gate_version_id": r["gate_version_id"],
            "version_no": r["version_no"],
            "status": r["status"],
            "gate_version_status": r["gate_status"],
            "created_at": r["created_at"],
            "is_current": r["id"] == current_rid,
        }
        for r in rows
    ]


def get_report(conn: sqlite3.Connection, rid: str) -> dict[str, Any] | None:
    r = conn.execute(
        """SELECT r.*, g.periods_json AS periods_json, g.status AS gate_status,
                  g.version_no AS gate_version_no, g.gate_edge_key AS gate_edge_key
           FROM reports r JOIN gate_versions g ON g.id = r.gate_version_id
           WHERE r.id=?""",
        (rid,),
    ).fetchone()
    if r is None:
        return None
    return {
        "report_id": r["id"],
        "flood_id": r["flood_id"],
        "gate_version_id": r["gate_version_id"],
        "version_no": r["version_no"],
        "status": r["status"],
        "gate_version_status": r["gate_status"],
        "created_at": r["created_at"],
        "result": json.loads(r["result_json"]),
    }


def get_current_report_ref(conn: sqlite3.Connection, flood_id: str) -> dict[str, Any] | None:
    frow = get_flood_row(conn, flood_id)
    if frow is None or not frow["current_report_id"]:
        return None
    return get_report(conn, frow["current_report_id"])


def get_flood_detail(conn: sqlite3.Connection, flood_id: str) -> dict[str, Any] | None:
    frow = get_flood_row(conn, flood_id)
    if frow is None:
        return None
    bm = load_base_map(conn, flood_id)
    assert bm is not None
    levels = load_levels(conn, flood_id)
    current_gate = (
        get_gate_version(conn, frow["current_gate_version_id"])
        if frow["current_gate_version_id"]
        else None
    )
    current_report = (
        get_report(conn, frow["current_report_id"]) if frow["current_report_id"] else None
    )
    return {
        "flood_id": frow["id"],
        "name": frow["name"],
        "created_at": frow["created_at"],
        "grid": {
            "rows": bm.rows,
            "cols": bm.cols,
            "cell_count": bm.n_cells,
            "elevations": bm.elev,
        },
        "entry_cells": [
            {"row": bm.coord(i)[0], "col": bm.coord(i)[1]} for i in bm.entry_idx
        ],
        "levee_edges": [e.as_dict() for e in sorted(bm.levee.values(), key=lambda x: x.eid)],
        "gate_edge": bm.levee[bm.gate_eid].as_dict() if bm.gate_eid is not None else None,
        "segments": [
            {
                "segment_id": s.segment_id,
                "name": s.name,
                "cells": [
                    {"row": bm.coord(i)[0], "col": bm.coord(i)[1]} for i in s.cells
                ],
            }
            for s in bm.segments
        ],
        "water_levels": [
            {"hour": h, "level": levels[h]} for h in sorted(levels)
        ],
        "current_gate_version": current_gate,
        "current_report": current_report,
        "gate_versions": list_gate_versions(conn, flood_id),
        "reports": list_reports(conn, flood_id),
    }
