"""API 端到端测试：接入、换报前后供数、越界/失败时原报告继续可查、原子切换。"""
import json
from pathlib import Path

import pytest

from app.routers import floods as floods_router

SAMPLE_DIR = Path(__file__).resolve().parent.parent / "sample_data"


def _load(name: str) -> dict:
    return json.loads((SAMPLE_DIR / name).read_text(encoding="utf-8"))


def _intervals(report: dict, segment_id: str) -> list[list[int]]:
    seg = next(s for s in report["segments"] if s["segment_id"] == segment_id)
    return [[iv["start_hour"], iv["end_hour"]] for iv in seg["flood_intervals"]]


def _create_flood(client, name_suffix: str = "") -> dict:
    payload = _load("flood_initial.json")
    if name_suffix:
        payload["name"] = payload["name"] + name_suffix
    r = client.post("/api/floods", json=payload)
    assert r.status_code == 201, r.text
    return r.json()


def test_health_and_root(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"
    assert client.get("/").status_code == 200
    assert client.get("/api/floods").status_code == 200


def test_full_replacement_flow_before_and_after(client):
    created = _create_flood(client, "-api-flow")
    fid = created["flood_id"]
    rid_before = created["report_id"]
    assert _intervals(created["report"], "S03") == [[5, 5]]

    # 洪水详情与当前报告指针
    detail = client.get(f"/api/floods/{fid}").json()
    assert detail["current_report"]["report_id"] == rid_before
    assert detail["gate_edge"]["key"] == "2,3|2,4"

    # 1) 越界换报：422 + 原因；原报告原样提供
    r = client.post(
        f"/api/floods/{fid}/gate-reports",
        json=_load("gate_replace_out_of_range.json"),
    )
    assert r.status_code == 422
    body = r.json()["detail"]
    assert body["code"] == "PERIOD_OUT_OF_RANGE"
    assert body["details"]["hour_range"] == [0, 9]

    cur = client.get(f"/api/floods/{fid}/report").json()
    assert cur["report_id"] == rid_before
    assert _intervals(cur["result"], "S03") == [[5, 5]]

    # 2) 时段顺序错误
    r = client.post(
        f"/api/floods/{fid}/gate-reports",
        json=_load("gate_replace_bad_order.json"),
    )
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "INVALID_PERIOD"
    assert client.get(f"/api/floods/{fid}/report").json()["report_id"] == rid_before

    # 3) 闸口格边与底图登记不一致
    r = client.put(
        f"/api/floods/{fid}/gate-periods",
        json=_load("gate_replace_wrong_edge.json"),
    )
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "GATE_EDGE_MISMATCH"
    assert client.get(f"/api/floods/{fid}/report").json()["report_id"] == rid_before

    # 4) 合法整份换报：成功，新报告生效
    r = client.post(
        f"/api/floods/{fid}/gate-reports",
        json=_load("gate_replace_ok.json"),
    )
    assert r.status_code == 201, r.text
    switched = r.json()
    rid_after = switched["report_id"]
    gid_after = switched["gate_version_id"]
    assert rid_after != rid_before
    assert switched["previous_report_id"] == rid_before
    assert _intervals(switched["current_report"], "S03") == [[4, 5], [7, 7]]
    assert _intervals(switched["current_report"], "S01") == [[0, 2], [4, 7], [9, 9]]
    assert _intervals(switched["current_report"], "S02") == [[1, 2], [4, 7], [9, 9]]

    # 5) 旧报告按版本 ID 仍可查，内容是换报前的结果
    old_report = client.get(f"/api/reports/{rid_before}")
    assert old_report.status_code == 200
    old = old_report.json()
    assert _intervals(old["result"], "S03") == [[5, 5]]
    assert old["gate_version_status"] == "superseded"

    new_report = client.get(f"/api/reports/{rid_after}").json()
    assert _intervals(new_report["result"], "S03") == [[4, 5], [7, 7]]

    # 6) 版本历史：1 个初始 active→superseded、3 个 rejected、1 个新 active
    gv = client.get(f"/api/floods/{fid}/gate-reports").json()["gate_versions"]
    statuses = {v["status"] for v in gv}
    assert {"active", "superseded", "rejected"} <= statuses
    current = [v for v in gv if v["is_current"]]
    assert len(current) == 1 and current[0]["gate_version_id"] == gid_after
    rejected = [v for v in gv if v["status"] == "rejected"]
    assert len(rejected) == 3
    assert {v["error_code"] for v in rejected} == {
        "PERIOD_OUT_OF_RANGE",
        "INVALID_PERIOD",
        "GATE_EDGE_MISMATCH",
    }

    reports = client.get(f"/api/floods/{fid}/reports").json()["reports"]
    ready = [r for r in reports if r["status"] == "ready"]
    assert len(ready) == 2
    assert [r["report_id"] for r in reports if r["is_current"]] == [rid_after]

    # 7) 单小时供数对比：旧报告 h=4 闸关、S03 未淹；新报告 h=4 闸开、S03 受淹
    old_h4 = client.get(f"/api/reports/{rid_before}/hours/4").json()
    assert old_h4["gate_open"] is False
    assert "S03" not in old_h4["hourly_summary"]["wet_segment_ids"]
    assert old_h4["flooded_cell_count"] == len(old_h4["flooded_cells"])

    new_h4 = client.get(f"/api/reports/{rid_after}/hours/4").json()
    assert new_h4["gate_open"] is True
    assert "S03" in new_h4["hourly_summary"]["wet_segment_ids"]
    assert new_h4["flooded_cell_count"] == len(new_h4["flooded_cells"])
    assert new_h4["flooded_cell_count"] > old_h4["flooded_cell_count"]

    # 缺测小时明细返回 404 + 缺测清单
    r = client.get(f"/api/reports/{rid_after}/hours/3")
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "HOUR_NOT_MEASURED"
    assert 3 in r.json()["detail"]["details"]["missing_hours"]

    # 洪水级当前小时明细与新报告一致
    cur_h7 = client.get(f"/api/floods/{fid}/hours/7").json()
    assert cur_h7["report_id"] == rid_after
    assert "S03" in cur_h7["hourly_summary"]["wet_segment_ids"]

    # 404 路径
    assert client.get("/api/floods/does-not-exist").status_code == 404
    assert client.get("/api/reports/nope").status_code == 404


def test_computation_failure_keeps_original_report(client, monkeypatch):
    created = _create_flood(client, "-fail-inject")
    fid = created["flood_id"]
    rid_before = created["report_id"]

    def _boom(*args, **kwargs):
        raise RuntimeError("模拟核算引擎故障")

    monkeypatch.setattr(floods_router, "build_report", _boom)

    r = client.post(
        f"/api/floods/{fid}/gate-reports",
        json=_load("gate_replace_ok.json"),
    )
    assert r.status_code == 422
    detail = r.json()["detail"]
    assert detail["code"] == "COMPUTATION_FAILED"
    assert "模拟核算引擎故障" in detail["message"]
    assert detail["details"]["current_report_id"] == rid_before

    # 原报告照常可查且内容未变
    cur = client.get(f"/api/floods/{fid}/report").json()
    assert cur["report_id"] == rid_before
    assert _intervals(cur["result"], "S03") == [[5, 5]]

    versions = client.get(f"/api/floods/{fid}/gate-reports").json()["gate_versions"]
    failed = [v for v in versions if v["status"] == "rejected" and v["error_code"] == "COMPUTATION_FAILED"]
    assert len(failed) == 1
    # 当前生效版本仍是初始版本
    assert [v for v in versions if v["is_current"]][0]["version_no"] == 1


def test_create_validation_errors_persist_nothing(client):
    # 闸口不在堤线上
    payload = _load("flood_initial.json")
    payload["gate_edge"] = {"a": {"row": 0, "col": 0}, "b": {"row": 0, "col": 1}}
    payload["gate_report"]["gate_edge"] = payload["gate_edge"]
    r = client.post("/api/floods", json=payload)
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "GATE_NOT_ON_LEVEE"

    # 坐标越界
    payload = _load("flood_initial.json")
    payload["entry_cells"] = [{"row": 99, "col": 0}]
    r = client.post("/api/floods", json=payload)
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "OUT_OF_GRID"

    # 形态错误由 FastAPI 校验拦截
    r = client.post("/api/floods", json={"name": "bad"})
    assert r.status_code == 422
