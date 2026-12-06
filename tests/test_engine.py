"""引擎测试：示例场景手工期望值 + 随机小地图与朴素 BFS 对拍。"""
import json
import random
from pathlib import Path

import pytest

from app.domain import prepare_create, prepare_gate_replace
from app.flooding import (
    brute_force_flooded_set,
    build_report,
    compress_intervals,
    gate_is_open,
)
from app.geo import BaseMap, LeveeEdge, Segment, canonical_edge_key
from app.schemas import FloodCreateIn, GateReportIn

SAMPLE_DIR = Path(__file__).resolve().parent.parent / "sample_data"


def _load_json(name: str) -> dict:
    return json.loads((SAMPLE_DIR / name).read_text(encoding="utf-8"))


def _intervals(report: dict, segment_id: str) -> list[list[int]]:
    seg = next(s for s in report["segments"] if s["segment_id"] == segment_id)
    return [[iv["start_hour"], iv["end_hour"]] for iv in seg["flood_intervals"]]


def test_sample_initial_report_matches_hand_calculation():
    payload = FloodCreateIn.model_validate(_load_json("flood_initial.json"))
    prepared = prepare_create(payload)
    report = build_report(prepared.base_map, prepared.levels, prepared.periods)

    assert report["missing_hours"] == [3, 8]
    # 左侧沿江路：最低占格高程 1，全部实测小时都受淹；缺测 3、8 断段
    assert _intervals(report, "S01") == [[0, 2], [4, 7], [9, 9]]
    # 闸口引道：阈值 2
    assert _intervals(report, "S02") == [[1, 2], [4, 7], [9, 9]]
    # 堤后环路：初始仅 5 点开放且水位 3.0 刚好越过闸口两侧高程 3
    assert _intervals(report, "S03") == [[5, 5]]

    h5 = next(h for h in report["hourly"] if h["hour"] == 5)
    assert h5["gate_open"] is True
    # h5：L=3.0 且闸开；全图 40 格中仅 8 个高程 4 的四角格超水位，
    # 其余 32 个高程 <=3 的格子经左右两侧与闸口全部连通。
    assert h5["flooded_cell_count"] == 32
    assert "S03" in h5["wet_segment_ids"]

    h4 = next(h for h in report["hourly"] if h["hour"] == 4)
    assert h4["gate_open"] is False
    assert "S03" not in h4["wet_segment_ids"]


def test_sample_replacement_changes_only_behind_levee_segment():
    initial = FloodCreateIn.model_validate(_load_json("flood_initial.json"))
    p0 = prepare_create(initial)
    report_before = build_report(p0.base_map, p0.levels, p0.periods)

    replace_body = GateReportIn.model_validate(_load_json("gate_replace_ok.json"))
    prepared = prepare_gate_replace(p0.base_map, p0.levels, replace_body)
    report_after = build_report(p0.base_map, p0.levels, prepared.periods)

    assert _intervals(report_after, "S01") == [[0, 2], [4, 7], [9, 9]]
    assert _intervals(report_after, "S02") == [[1, 2], [4, 7], [9, 9]]
    # 新时段 [2,7]：h4、h5 连续，h6 水位 2.5 不够，h7 重新受淹
    assert _intervals(report_after, "S03") == [[4, 5], [7, 7]]

    # 换报前后 h=4 的闸态与堤后路段供数
    h4_before = next(h for h in report_before["hourly"] if h["hour"] == 4)
    h4_after = next(h for h in report_after["hourly"] if h["hour"] == 4)
    assert h4_before["gate_open"] is False
    assert h4_after["gate_open"] is True
    assert "S03" not in h4_before["wet_segment_ids"]
    assert "S03" in h4_after["wet_segment_ids"]


def test_period_range_validation():
    payload = FloodCreateIn.model_validate(_load_json("flood_initial.json"))
    prepared = prepare_create(payload)
    bad = GateReportIn.model_validate(_load_json("gate_replace_out_of_range.json"))
    from app.errors import ApiError

    with pytest.raises(ApiError) as ei:
        prepare_gate_replace(prepared.base_map, prepared.levels, bad)
    assert ei.value.code == "PERIOD_OUT_OF_RANGE"
    assert ei.value.details["hour_range"] == [0, 9]

    bad_order = GateReportIn.model_validate(_load_json("gate_replace_bad_order.json"))
    with pytest.raises(ApiError) as ei2:
        prepare_gate_replace(prepared.base_map, prepared.levels, bad_order)
    assert ei2.value.code == "INVALID_PERIOD"

    wrong_edge = GateReportIn.model_validate(_load_json("gate_replace_wrong_edge.json"))
    with pytest.raises(ApiError) as ei3:
        prepare_gate_replace(prepared.base_map, prepared.levels, wrong_edge)
    assert ei3.value.code == "GATE_EDGE_MISMATCH"


def test_compress_intervals_breaks_on_missing_and_dry():
    wet = {0: True, 1: True, 2: False, 3: True, 4: True, 5: True}
    # hour 3 缺测；其余按 wet
    intervals = compress_intervals(0, 5, wet, missing={3})
    assert [[i["start_hour"], i["end_hour"]] for i in intervals] == [[0, 1], [4, 5]]
    # 无缺测但 h2 干，同样断开
    intervals2 = compress_intervals(0, 5, wet, missing=set())
    assert [[i["start_hour"], i["end_hour"]] for i in intervals2] == [
        [0, 1],
        [3, 5],
    ]


def _random_map(rng: random.Random) -> BaseMap:
    rows = rng.randint(2, 5)
    cols = rng.randint(2, 6)
    n = rows * cols
    elev = [float(rng.randint(1, 5)) for _ in range(n)]
    entries = rng.sample(range(n), rng.randint(1, min(2, n)))

    edges: list[tuple[int, tuple[int, int], tuple[int, int]]] = []
    for r in range(rows):
        for c in range(cols - 1):
            eid = r * (cols - 1) + c
            edges.append((eid, (r, c), (r, c + 1)))
    for r in range(rows - 1):
        for c in range(cols):
            eid = rows * (cols - 1) + r * cols + c
            edges.append((eid, (r, c), (r + 1, c)))

    chosen = rng.sample(edges, rng.randint(1, min(5, len(edges))))
    levee = {
        eid: LeveeEdge(eid=eid, key=canonical_edge_key(a, b), a=a, b=b)
        for eid, a, b in chosen
    }
    gate_eid = chosen[0][0]
    levee[gate_eid].is_gate = True

    segments = []
    for sid in range(rng.randint(1, 3)):
        cells = rng.sample(range(n), rng.randint(1, min(4, n)))
        segments.append(Segment(segment_id=f"R{sid}", name=f"路段{sid}", cells=cells))

    return BaseMap(rows, cols, elev, entries, segments, levee, gate_eid)


@pytest.mark.parametrize("seed", range(60))
def test_threshold_engine_matches_brute_bfs(seed: int):
    rng = random.Random(seed)
    bm = _random_map(rng)
    hours = list(range(rng.randint(1, 8)))
    levels = {h: float(rng.randint(0, 6)) for h in hours}
    periods: list[tuple[int, int]] = []
    for _ in range(rng.randint(0, 3)):
        s = rng.randint(0, len(hours) - 1)
        e = rng.randint(s, len(hours) - 1)
        periods.append((s, e))

    report = build_report(bm, levels, periods)
    assert len(report["hourly"]) == len(hours)

    for h in hours:
        is_open = gate_is_open(periods, h)
        brute = brute_force_flooded_set(bm, levels[h], is_open)
        hourly = next(x for x in report["hourly"] if x["hour"] == h)
        # 受淹格总数一致（阈值法 vs 逐小时 BFS）
        assert hourly["flooded_cell_count"] == len(brute), (seed, h, levels[h], is_open)
        # 每个路段"任一占格受淹"结论一致
        for seg_row in report["segments"]:
            seg = next(s for s in bm.segments if s.segment_id == seg_row["segment_id"])
            expected_wet = any(c in brute for c in seg.cells)
            assert (h in seg_row["wet_hours"]) is expected_wet, (
                seed, h, seg.segment_id
            )

    # 连续段压缩与逐小时朴素标记一致（随机场景小时连续、无缺测）
    for seg_row in report["segments"]:
        seg = next(s for s in bm.segments if s.segment_id == seg_row["segment_id"])
        wet = {}
        for h in hours:
            brute = brute_force_flooded_set(
                bm, levels[h], gate_is_open(periods, h)
            )
            wet[h] = any(c in brute for c in seg.cells)
        expected = compress_intervals(hours[0], hours[-1], wet, set())
        got = [
            {"start_hour": iv["start_hour"], "end_hour": iv["end_hour"]}
            for iv in seg_row["flood_intervals"]
        ]
        assert got == [
            {"start_hour": iv["start_hour"], "end_hour": iv["end_hour"]}
            for iv in expected
        ]
