"""淹没范围计算。

规则（严格按题面）：

* 每个有实测水位的小时 ``h``，水位为 ``L_h``（与底图同一高程基准）；
* 从入水格出发沿四邻扩展，路径上**每一格**高程都必须 ``<= L_h``；
* 堤线格边默认全部不可穿越；唯一闸口所在格边仅在该小时处于开放时段时可穿越。

实现上没有逐小时做 BFS（最坏 1000 小时 × 10 万格），而是利用"图只在唯一闸口
边上随时段变化"这一事实，预先算两组**瓶颈阈值** ``th[v]``：从任一入水格到
``v`` 的所有路径中，"路径最大格高程"的最小值（多源最大边权 Dijkstra，节点权
计入自身高程）。于是小时 ``h``、闸态 ``g`` 下格子 ``v`` 受淹 iff
``th_g[v] <= L_h``，与逐小时 BFS 完全等价（tests/test_engine.py 用朴素 BFS
做随机对拍验证）。
"""
from __future__ import annotations

from bisect import bisect_right
from collections import deque
from heapq import heappop, heappush
from typing import Iterable, Sequence

from .geo import BaseMap

Period = tuple[int, int]
INF = float("inf")


def gate_is_open(periods: Sequence[Period], hour: int) -> bool:
    """小时 ``hour`` 落在任一开放时段内即开放；端点含端点（整数小时）。"""
    return any(s <= hour <= e for s, e in periods)


def compress_intervals(
    hour_lo: int,
    hour_hi: int,
    wet: dict[int, bool],
    missing: set[int],
) -> list[dict[str, int]]:
    """把逐小时受淹标记压缩为连续小时段。

    缺测小时、实测为干的小时都会断开连续段；输出区间为闭区间
    ``[start_hour, end_hour]``。
    """
    intervals: list[dict[str, int]] = []
    run_start: int | None = None
    run_end: int | None = None
    for h in range(hour_lo, hour_hi + 1):
        is_wet = (h not in missing) and wet.get(h, False)
        if not is_wet:
            if run_start is not None:
                intervals.append(
                    {
                        "start_hour": run_start,
                        "end_hour": run_end,
                        "duration_hours": run_end - run_start + 1,  # type: ignore[operator]
                    }
                )
                run_start, run_end = None, None
        else:
            if run_start is None:
                run_start = h
            run_end = h
    if run_start is not None:
        intervals.append(
            {
                "start_hour": run_start,
                "end_hour": run_end,
                "duration_hours": run_end - run_start + 1,  # type: ignore[operator]
            }
        )
    return intervals


def minimax_thresholds(
    base_map: BaseMap,
    blocked_edges: set[int],
) -> list[float]:
    """多源瓶颈 Dijkstra：返回每个格子的最小可达水位阈值。"""
    rows, cols = base_map.rows, base_map.cols
    elev = base_map.elev
    n = base_map.n_cells
    dist: list[float] = [INF] * n
    heap: list[tuple[float, int]] = []
    for entry in base_map.entry_idx:
        start_level = float(elev[entry])
        if start_level < dist[entry]:
            dist[entry] = start_level
            heappush(heap, (start_level, entry))

    while heap:
        d, u = heappop(heap)
        if d != dist[u]:
            continue
        r, c = divmod(u, cols)

        # 左：u-1，共享边 eid = r*(cols-1) + (c-1)
        if c > 0:
            v = u - 1
            eid = r * (cols - 1) + (c - 1)
            if eid not in blocked_edges:
                nd = max(d, float(elev[v]))
                if nd < dist[v]:
                    dist[v] = nd
                    heappush(heap, (nd, v))
        # 右
        if c + 1 < cols:
            v = u + 1
            eid = r * (cols - 1) + c
            if eid not in blocked_edges:
                nd = max(d, float(elev[v]))
                if nd < dist[v]:
                    dist[v] = nd
                    heappush(heap, (nd, v))
        # 上：u-cols，共享边 eid = H + (r-1)*cols + c
        if r > 0:
            v = u - cols
            eid = rows * (cols - 1) + (r - 1) * cols + c
            if eid not in blocked_edges:
                nd = max(d, float(elev[v]))
                if nd < dist[v]:
                    dist[v] = nd
                    heappush(heap, (nd, v))
        # 下
        if r + 1 < rows:
            v = u + cols
            eid = rows * (cols - 1) + r * cols + c
            if eid not in blocked_edges:
                nd = max(d, float(elev[v]))
                if nd < dist[v]:
                    dist[v] = nd
                    heappush(heap, (nd, v))
    return dist


def _edge_id_for_pair(base_map: BaseMap, u: int, v: int) -> int:
    rows, cols = base_map.rows, base_map.cols
    r1, c1 = divmod(u, cols)
    r2, c2 = divmod(v, cols)
    if r1 == r2:
        return r1 * (cols - 1) + min(c1, c2)
    return rows * (cols - 1) + min(r1, r2) * cols + c1


def compute_threshold_pair(base_map: BaseMap) -> tuple[list[float], list[float]]:
    """返回 (闸口关闭时阈值, 闸口开放时阈值)。

    关闭态：全部堤线格边阻挡（含闸口）。
    开放态：仅把唯一闸口格边从阻挡集合中移除，其余堤线边仍阻挡。
    """
    all_levee = set(base_map.levee.keys())
    closed_blocked = set(all_levee)
    open_blocked = set(all_levee)
    if base_map.gate_eid is not None:
        open_blocked.discard(base_map.gate_eid)
    th_closed = minimax_thresholds(base_map, closed_blocked)
    th_open = minimax_thresholds(base_map, open_blocked)
    return th_closed, th_open


def build_report(
    base_map: BaseMap,
    levels: dict[int, float],
    periods: Sequence[Period],
) -> dict:
    """生成一份完整核算报告（结果为纯 JSON 可序列化 dict）。"""
    if not levels:
        raise ValueError("水位记录为空，无法核算")

    measured_hours = sorted(levels)
    hour_lo, hour_hi = measured_hours[0], measured_hours[-1]
    missing_hours = [h for h in range(hour_lo, hour_hi + 1) if h not in levels]
    missing_set = set(missing_hours)

    th_closed, th_open = compute_threshold_pair(base_map)
    sorted_closed = sorted(th_closed)
    sorted_open = sorted(th_open)

    # 每个路段：任一占格受淹即该路段受淹，阈值取占格最小阈值。
    segment_rows: list[dict] = []
    seg_thresholds: dict[str, tuple[float, float]] = {}
    for seg in base_map.segments:
        tc = min(th_closed[i] for i in seg.cells)
        to = min(th_open[i] for i in seg.cells)
        seg_thresholds[seg.segment_id] = (tc, to)
        wet: dict[int, bool] = {}
        wet_hours: list[int] = []
        for h in measured_hours:
            is_open = gate_is_open(periods, h)
            threshold = to if is_open else tc
            is_wet = threshold <= float(levels[h])
            wet[h] = is_wet
            if is_wet:
                wet_hours.append(h)
        intervals = compress_intervals(hour_lo, hour_hi, wet, missing_set)
        segment_rows.append(
            {
                "segment_id": seg.segment_id,
                "name": seg.name,
                "cell_count": len(seg.cells),
                "cells": [
                    {"row": base_map.coord(i)[0], "col": base_map.coord(i)[1]}
                    for i in seg.cells
                ],
                "wet_hours": wet_hours,
                "flood_intervals": intervals,
            }
        )

    hourly_rows: list[dict] = []
    for h in measured_hours:
        level = float(levels[h])
        is_open = gate_is_open(periods, h)
        th = th_open if is_open else th_closed
        ordered = sorted_open if is_open else sorted_closed
        flooded_count = bisect_right(ordered, level)
        wet_segment_ids = [
            sid
            for sid, (tc, to) in seg_thresholds.items()
            if (to if is_open else tc) <= level
        ]
        hourly_rows.append(
            {
                "hour": h,
                "level": level,
                "gate_open": is_open,
                "flooded_cell_count": flooded_count,
                "wet_segment_ids": wet_segment_ids,
            }
        )

    gate_edge = base_map.levee[base_map.gate_eid].as_dict() if base_map.gate_eid is not None else None
    open_measured_hours = [h for h in measured_hours if gate_is_open(periods, h)]

    return {
        "schema": "flood-report/v1",
        "hour_domain": {
            "start_hour": hour_lo,
            "end_hour": hour_hi,
            "measured_hour_count": len(measured_hours),
            "missing_hours": missing_hours,
        },
        "missing_hours": missing_hours,
        "gate": {
            "gate_edge": gate_edge,
            "periods": [{"start_hour": s, "end_hour": e} for s, e in periods],
            "open_measured_hours": open_measured_hours,
        },
        "segments": segment_rows,
        "hourly": hourly_rows,
        "engine": {
            "method": "minimax-bottleneck-multi-source-dijkstra",
            "equivalent_to": "four-neighbor-bfs-with-elevation-and-gate-rule",
            "cell_count": base_map.n_cells,
            "entry_count": len(base_map.entry_idx),
            "levee_edge_count": len(base_map.levee),
            "segment_count": len(base_map.segments),
        },
    }


def flooded_cells_at_hour(
    base_map: BaseMap,
    levels: dict[int, float],
    periods: Sequence[Period],
    hour: int,
) -> list[dict[str, int]]:
    """供单小时明细接口使用：返回某实测小时全部受淹格坐标。"""
    if hour not in levels:
        raise KeyError(hour)
    th_closed, th_open = compute_threshold_pair(base_map)
    is_open = gate_is_open(periods, hour)
    th = th_open if is_open else th_closed
    level = float(levels[hour])
    cells: list[dict[str, int]] = []
    for idx, threshold in enumerate(th):
        if threshold <= level:
            r, c = divmod(idx, base_map.cols)
            cells.append({"row": r, "col": c})
    return cells


def brute_force_flooded_set(
    base_map: BaseMap,
    level: float,
    is_gate_open: bool,
) -> set[int]:
    """朴素逐小时四邻 BFS 参照实现（仅测试用），规则与题面逐字一致。"""
    blocked: set[int] = set(base_map.levee.keys())
    if is_gate_open and base_map.gate_eid is not None:
        blocked.discard(base_map.gate_eid)

    seen: set[int] = set()
    queue: deque[int] = deque()
    for entry in base_map.entry_idx:
        if float(base_map.elev[entry]) <= level and entry not in seen:
            seen.add(entry)
            queue.append(entry)

    rows, cols = base_map.rows, base_map.cols
    while queue:
        u = queue.popleft()
        r, c = divmod(u, cols)
        neighbors: list[tuple[int, int]] = []
        if c > 0:
            neighbors.append((u - 1, r * (cols - 1) + (c - 1)))
        if c + 1 < cols:
            neighbors.append((u + 1, r * (cols - 1) + c))
        if r > 0:
            neighbors.append((u - cols, rows * (cols - 1) + (r - 1) * cols + c))
        if r + 1 < rows:
            neighbors.append((u + cols, rows * (cols - 1) + r * cols + c))
        for v, eid in neighbors:
            if eid in blocked or v in seen:
                continue
            if float(base_map.elev[v]) <= level:
                seen.add(v)
                queue.append(v)
    return seen
