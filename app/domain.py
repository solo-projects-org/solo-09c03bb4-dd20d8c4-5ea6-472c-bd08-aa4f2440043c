"""把已通过 Pydantic 形态校验的请求转换为领域对象，并做业务校验。"""
from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from .config import MAX_WATER_HOURS
from .errors import ApiError
from .geo import (
    BaseMap,
    LeveeEdge,
    Segment,
    canonical_edge_key,
    edge_id,
    in_grid,
    parse_cell_ref,
    parse_edge_ref,
)
from .schemas import FloodCreateIn, GateReportIn

Period = tuple[int, int]


@dataclass
class PreparedFlood:
    name: str
    base_map: BaseMap
    levels: dict[int, float]
    periods: list[Period]


@dataclass
class PreparedGateReport:
    gate_eid: int
    periods: list[Period]


def _parse_elevations(grid) -> tuple[int, int, list[float]]:
    raw = grid.elevations
    if not isinstance(raw, list) or not raw:
        raise ApiError(422, "MAP_INVALID", "底图 grid.elevations 不能为空")

    nested = isinstance(raw[0], list)
    if nested:
        rows = len(raw)
        cols = len(raw[0])
        if cols == 0 or any(not isinstance(row, list) or len(row) != cols for row in raw):
            raise ApiError(422, "MAP_INVALID", "高程矩阵必须是行数一致的二维数组")
        if grid.rows is not None and grid.rows != rows:
            raise ApiError(422, "MAP_INVALID", "grid.rows 与高程矩阵行数不一致")
        if grid.cols is not None and grid.cols != cols:
            raise ApiError(422, "MAP_INVALID", "grid.cols 与高程矩阵列数不一致")
        flat: list[float] = []
        for r, row in enumerate(raw):
            for c, val in enumerate(row):
                flat.append(_finite_float(val, f"高程({r},{c})"))
        return rows, cols, flat

    flat = [_finite_float(v, f"高程[{i}]") for i, v in enumerate(raw)]
    n = len(flat)
    if grid.rows is not None and grid.cols is not None:
        rows, cols = grid.rows, grid.cols
        if rows * cols != n:
            raise ApiError(
                422,
                "MAP_INVALID",
                f"一维高程长度 {n} 与 rows*cols={rows * cols} 不一致",
            )
    elif grid.rows is not None:
        if n % grid.rows != 0:
            raise ApiError(422, "MAP_INVALID", "一维高程长度无法被 grid.rows 整除")
        rows = grid.rows
        cols = n // rows
    elif grid.cols is not None:
        if n % grid.cols != 0:
            raise ApiError(422, "MAP_INVALID", "一维高程长度无法被 grid.cols 整除")
        cols = grid.cols
        rows = n // cols
    else:
        # 无法推断行列：要求调用方给出 rows/cols 或使用二维矩阵。
        raise ApiError(
            422,
            "MAP_INVALID",
            "一维高程数组必须同时提供 grid.rows 与 grid.cols（或直接传二维高程矩阵）",
        )
    return rows, cols, flat


def _finite_float(value: Any, what: str) -> float:
    try:
        f = float(value)
    except (TypeError, ValueError) as exc:
        raise ApiError(422, "MAP_INVALID", f"{what}不是数值：{value!r}") from exc
    if not math.isfinite(f):
        raise ApiError(422, "MAP_INVALID", f"{what}必须是有限数值，收到 {value!r}")
    return f


def _normalize_periods(raw_periods: list, hour_lo: int, hour_hi: int) -> list[Period]:
    periods: list[Period] = []
    offending: list[dict] = []
    for p in raw_periods:
        s, e = int(p.start_hour), int(p.end_hour)
        if s > e:
            raise ApiError(
                422,
                "INVALID_PERIOD",
                f"闸口开放时段起点不能晚于终点：{s} > {e}",
                {"start_hour": s, "end_hour": e},
            )
        if s < hour_lo or e > hour_hi:
            offending.append({"start_hour": s, "end_hour": e})
        periods.append((s, e))
    if offending:
        raise ApiError(
            422,
            "PERIOD_OUT_OF_RANGE",
            "闸口开放时段超出水位档覆盖的小时范围，整份换报未生效，原报告继续提供",
            {
                "hour_range": [hour_lo, hour_hi],
                "offending_periods": offending,
            },
        )
    periods.sort(key=lambda x: (x[0], x[1]))
    return periods


def _resolve_gate(
    rows: int,
    cols: int,
    levee: dict[int, LeveeEdge],
    explicit_gate: Any,
    marked_gate_ids: set[int],
) -> int:
    """确定全场唯一闸口格边。"""
    if explicit_gate is not None:
        a, b = parse_edge_ref(explicit_gate, what="闸口格边")
        if not in_grid(a, rows, cols) or not in_grid(b, rows, cols):
            raise ApiError(422, "GATE_OUT_OF_GRID", "闸口格边超出底图范围", {"edge": [a, b]})
        eid = edge_id(a, b, rows, cols)
        if eid not in levee:
            raise ApiError(
                422,
                "GATE_NOT_ON_LEVEE",
                "指定的闸口格边不在底图标记的堤线格边上，换报未生效",
                {"gate_edge": [list(a), list(b)], "levee_edge_count": len(levee)},
            )
        conflict = marked_gate_ids - {eid}
        if conflict:
            raise ApiError(
                422,
                "GATE_AMBIGUOUS",
                "底图中另有标记为闸口的堤线格边，与提交的闸口不一致",
                {"conflicting_edge_ids": sorted(conflict)},
            )
        return eid

    if len(marked_gate_ids) == 1:
        return next(iter(marked_gate_ids))
    if len(marked_gate_ids) > 1:
        raise ApiError(
            422,
            "MULTIPLE_GATES",
            "堤线上只能有一处闸口，但底图标记了多个 gate=true 的格边",
            {"gate_edge_ids": sorted(marked_gate_ids)},
        )
    raise ApiError(
        422,
        "GATE_REQUIRED",
        "未能确定闸口格边：请在 gate_edge 中给出，或在 levee_edges 的唯一一条边上标记 gate=true",
    )


def build_base_map(payload: FloodCreateIn) -> BaseMap:
    rows, cols, elev = _parse_elevations(payload.grid)
    if rows <= 0 or cols <= 0:
        raise ApiError(422, "MAP_INVALID", "底图行列数必须为正整数")

    # 入水格
    entry_idx: list[int] = []
    seen_entries: set[int] = set()
    for ref in payload.entry_cells:
        cell = parse_cell_ref(ref.model_dump() if hasattr(ref, "model_dump") else ref, what="入水格")
        if not in_grid(cell, rows, cols):
            raise ApiError(422, "OUT_OF_GRID", f"入水格超出底图范围：{cell}", {"cell": list(cell)})
        idx = cell[0] * cols + cell[1]
        if idx not in seen_entries:
            seen_entries.add(idx)
            entry_idx.append(idx)
    if not entry_idx:
        raise ApiError(422, "NO_ENTRY_CELL", "至少需要一个入水格 entry_cells")

    # 路段占格
    segments: list[Segment] = []
    seen_seg_ids: set[str] = set()
    for seg_in in payload.segments:
        sid = str(seg_in.segment_id)
        if sid in seen_seg_ids:
            raise ApiError(422, "DUPLICATE_SEGMENT", f"路段编号重复：{sid}")
        seen_seg_ids.add(sid)
        cells: list[int] = []
        seen_cells: set[int] = set()
        for cref in seg_in.cells:
            cell = parse_cell_ref(
                cref.model_dump() if hasattr(cref, "model_dump") else cref, what=f"路段 {sid} 占格"
            )
            if not in_grid(cell, rows, cols):
                raise ApiError(
                    422,
                    "OUT_OF_GRID",
                    f"路段 {sid} 的占格超出底图范围：{cell}",
                    {"segment_id": sid, "cell": list(cell)},
                )
            idx = cell[0] * cols + cell[1]
            if idx not in seen_cells:
                seen_cells.add(idx)
                cells.append(idx)
        if not cells:
            raise ApiError(422, "EMPTY_SEGMENT", f"路段 {sid} 没有任何占格")
        segments.append(Segment(segment_id=sid, name=seg_in.name or sid, cells=cells))

    # 堤线格边
    levee: dict[int, LeveeEdge] = {}
    marked_gate_ids: set[int] = set()
    for edge_in in payload.levee_edges:
        if edge_in.a is not None and edge_in.b is not None:
            a = parse_cell_ref(edge_in.a.model_dump(), what="堤线格边端点")
            b = parse_cell_ref(edge_in.b.model_dump(), what="堤线格边端点")
        else:
            a, b = parse_edge_ref(edge_in.model_dump(exclude_none=True), what="堤线格边")
        if not in_grid(a, rows, cols) or not in_grid(b, rows, cols):
            raise ApiError(422, "OUT_OF_GRID", f"堤线格边超出底图范围：{a} / {b}")
        eid = edge_id(a, b, rows, cols)
        is_gate = bool(edge_in.gate or edge_in.is_gate)
        if eid in levee:
            if is_gate:
                levee[eid].is_gate = True
                marked_gate_ids.add(eid)
            continue
        levee[eid] = LeveeEdge(eid=eid, key=canonical_edge_key(a, b), a=a, b=b, is_gate=is_gate)
        if is_gate:
            marked_gate_ids.add(eid)

    explicit_gate = payload.gate_edge
    if explicit_gate is None and payload.gate_report is not None:
        explicit_gate = payload.gate_report.gate_edge
    gate_eid = _resolve_gate(rows, cols, levee, explicit_gate, marked_gate_ids)
    if gate_eid is not None and gate_eid in levee:
        levee[gate_eid].is_gate = True

    bm = BaseMap(
        rows=rows,
        cols=cols,
        elev=elev,
        entry_idx=entry_idx,
        segments=segments,
        levee=levee,
        gate_eid=gate_eid,
    )
    bm.require_size()
    return bm


def parse_levels(payload: FloodCreateIn) -> dict[int, float]:
    levels: dict[int, float] = {}
    for wl in payload.water_levels:
        h = int(wl.hour)
        lvl = _finite_float(wl.level, f"水位(hour={h})")
        if h in levels:
            raise ApiError(422, "DUPLICATE_HOUR", f"同一小时 {h} 出现了多条水位记录")
        levels[h] = lvl
    if not levels:
        raise ApiError(422, "WATER_LEVELS_REQUIRED", "至少需要一条逐小时水位记录 water_levels")
    if len(levels) > MAX_WATER_HOURS:
        raise ApiError(
            422,
            "HOUR_LIMIT_EXCEEDED",
            f"水位档记录数 {len(levels)} 超过上限 {MAX_WATER_HOURS}",
            {"count": len(levels), "limit": MAX_WATER_HOURS},
        )
    span_hours = max(levels) - min(levels) + 1
    if span_hours > MAX_WATER_HOURS:
        raise ApiError(
            422,
            "HOUR_LIMIT_EXCEEDED",
            f"水位档覆盖的小时跨度 {span_hours} 超过上限 {MAX_WATER_HOURS}（缺测小时也计入跨度）",
            {"span_hours": span_hours, "limit": MAX_WATER_HOURS},
        )
    return levels


def prepare_create(payload: FloodCreateIn) -> PreparedFlood:
    base_map = build_base_map(payload)
    levels = parse_levels(payload)
    hour_lo, hour_hi = min(levels), max(levels)

    if payload.gate_report is not None:
        raw_periods = payload.gate_report.periods
    else:
        raw_periods = payload.gate_periods
    periods = _normalize_periods(raw_periods, hour_lo, hour_hi)
    return PreparedFlood(name=payload.name or "未命名洪水", base_map=base_map, levels=levels, periods=periods)


def prepare_gate_replace(
    base_map: BaseMap,
    levels: dict[int, float],
    body: GateReportIn,
) -> PreparedGateReport:
    """整份换报的语义校验：闸口位置必须与底图唯一闸口一致，时段不得越界。"""
    if base_map.gate_eid is None:
        raise ApiError(422, "GATE_REQUIRED", "原底图未指定闸口格边，无法换报")

    if body.gate_edge is not None:
        a, b = parse_edge_ref(body.gate_edge.model_dump(exclude_none=True), what="换报闸口格边")
        if not in_grid(a, base_map.rows, base_map.cols) or not in_grid(b, base_map.rows, base_map.cols):
            raise ApiError(422, "GATE_OUT_OF_GRID", "换报闸口格边超出底图范围", {"edge": [a, b]})
        eid = edge_id(a, b, base_map.rows, base_map.cols)
        if eid != base_map.gate_eid:
            stored = base_map.levee[base_map.gate_eid].as_dict()
            raise ApiError(
                422,
                "GATE_EDGE_MISMATCH",
                "换报中的闸口格边与底图登记的唯一闸口不一致；闸口位置属于底图事实，不可随时段换报",
                {
                    "submitted_edge": [list(a), list(b)],
                    "registered_gate": stored,
                },
            )

    hour_lo, hour_hi = min(levels), max(levels)
    periods = _normalize_periods(body.periods, hour_lo, hour_hi)
    return PreparedGateReport(gate_eid=base_map.gate_eid, periods=periods)
