#!/usr/bin/env python3
"""规模与性能自测：构造上限规模底图（100,000 格）与 1,000 小时水位，
分别测量引擎核算与完整 HTTP 接入/换报的耗时。

运行（本地依赖目标）：
    PYTHONPATH=/workspace/.pylibs python3 scripts/bench_scale.py
"""
from __future__ import annotations

import json
import os
import random
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

# 必须在导入 app 之前指定独立数据库，避免污染演示库
_tmp = Path(tempfile.mkdtemp(prefix="flood-bench-"))
os.environ["FLOOD_DB_PATH"] = str(_tmp / "bench.db")

from app.flooding import build_report  # noqa: E402
from app.geo import BaseMap, LeveeEdge, Segment, canonical_edge_key  # noqa: E402

ROWS, COLS = 250, 400  # 250 * 400 = 100,000 格
HOURS = 1000


def build_big_map() -> BaseMap:
    rng = random.Random(20261206)
    n = ROWS * COLS
    # 高程 1..5 的确定性起伏地形
    elev = [float(1 + ((r * 7 + c * 3 + r * c) % 5)) for r in range(ROWS) for c in range(COLS)]
    entries = [0]  # (0,0)
    # 堤线：c=199 与 c=200 之间的整条纵切格边（250 条），闸口在中间一条
    levee: dict[int, LeveeEdge] = {}
    gate_r = ROWS // 2
    for r in range(ROWS):
        a = (r, 199)
        b = (r, 200)
        eid = r * (COLS - 1) + 199
        levee[eid] = LeveeEdge(eid, canonical_edge_key(a, b), a, b, is_gate=(r == gate_r))
    gate_eid = gate_r * (COLS - 1) + 199

    segments = []
    for sid in range(10):
        # 每路段 200 个确定性占格（左右两侧各半）
        cells = []
        for k in range(200):
            r = (sid * 23 + k * 17) % ROWS
            c = (k * 31 + sid * 13) % COLS
            cells.append(r * COLS + c)
        segments.append(Segment(f"B{sid:02d}", f"大规模路段{sid}", sorted(set(cells))))
    return BaseMap(ROWS, COLS, elev, entries, segments, levee, gate_eid)


def main() -> int:
    bm = build_big_map()
    levels = {h: float(1 + (h % 6)) for h in range(HOURS)}  # 水位 1..6 循环
    periods = [(100, 199), (400, 520), (700, 900)]

    t0 = time.perf_counter()
    report = build_report(bm, levels, periods)
    t_engine = time.perf_counter() - t0
    print(f"[引擎] 格数={bm.n_cells} 小时数={len(levels)} 堤线边={len(bm.levee)} 路段={len(bm.segments)}")
    print(f"[引擎] build_report 总耗时 {t_engine:.3f}s "
          f"（含两组瓶颈 Dijkstra + {HOURS} 小时装配 + 区间压缩）")
    wet_counts = [h["flooded_cell_count"] for h in report["hourly"]]
    print(f"[引擎] 单小时受淹格数 min={min(wet_counts)} max={max(wet_counts)}")
    total_intervals = sum(len(s["flood_intervals"]) for s in report["segments"])
    print(f"[引擎] 10 个路段合计输出连续时段 {total_intervals} 段；缺测小时 {len(report['missing_hours'])}")

    # 完整 HTTP 路径（Pydantic 解析 + SQLite 写入 + 报告存储 + 换报）
    from fastapi.testclient import TestClient
    from app.db import init_db
    from app.main import app

    init_db()
    payload = {
        "name": "规模自测洪水",
        "grid": {"rows": ROWS, "cols": COLS, "elevations": bm.elev},
        "entry_cells": [{"row": 0, "col": 0}],
        "segments": [
            {"segment_id": s.segment_id, "name": s.name,
             "cells": [{"row": i // COLS, "col": i % COLS} for i in s.cells]}
            for s in bm.segments
        ],
        "levee_edges": [
            {"a": {"row": e.a[0], "col": e.a[1]}, "b": {"row": e.b[0], "col": e.b[1]},
             "gate": e.is_gate}
            for e in bm.levee.values()
        ],
        "gate_edge": {"a": {"row": ROWS // 2, "col": 199}, "b": {"row": ROWS // 2, "col": 200}},
        "gate_report": {"periods": [{"start_hour": s, "end_hour": e} for s, e in periods]},
        "water_levels": [{"hour": h, "level": lvl} for h, lvl in sorted(levels.items())],
    }
    with TestClient(app) as client:
        t0 = time.perf_counter()
        r = client.post("/api/floods", json=payload)
        t_create = time.perf_counter() - t0
        assert r.status_code == 201, r.text[:500]
        created = r.json()
        print(f"[HTTP] POST /api/floods（含 10 万格落库 + 首报）耗时 {t_create:.3f}s，"
              f"响应体 {len(json.dumps(created, ensure_ascii=False)) / 1024:.0f} KB")
        fid = created["flood_id"]

        t0 = time.perf_counter()
        r = client.post(
            f"/api/floods/{fid}/gate-reports",
            json={"periods": [{"start_hour": 0, "end_hour": 999}]},
        )
        t_replace = time.perf_counter() - t0
        assert r.status_code == 201, r.text[:500]
        print(f"[HTTP] POST 整份换报（重算 + 事务切换）耗时 {t_replace:.3f}s")

        t0 = time.perf_counter()
        r = client.get(f"/api/floods/{fid}/report")
        t_get = time.perf_counter() - t0
        assert r.status_code == 200
        print(f"[HTTP] GET 当前报告耗时 {t_get:.3f}s")

        r = client.get(f"/api/floods/{fid}")
        assert r.status_code == 200
        detail_size = len(r.content) / 1024
        print(f"[HTTP] GET 洪水全貌（含 10 万高程 + 完整报告）响应 {detail_size:.0f} KB")

    print("\n规模自测完成：全部在上限约束内成功。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
