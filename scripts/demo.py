#!/usr/bin/env python3
"""换报全流程试跑脚本（仅用 Python 标准库）。

用法：
    python3 scripts/demo.py [BASE_URL]
默认 BASE_URL=http://127.0.0.1:8000

流程：健康检查 → 接入示例洪水（初始闸口时段 [5,6]）→ 打印换报前路段时段
→ 三次失败换报（越界 / 时段倒置 / 闸口不一致）并确认原报告不变
→ 一次合法整份换报 [2,7] → 打印换报后时段 → 回查旧报告与版本历史
→ 对比 h=4 单小时供数。任何断言失败以非零码退出。
"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SAMPLE = ROOT / "sample_data"

EXPECT_BEFORE = {
    "S01": [[0, 2], [4, 7], [9, 9]],
    "S02": [[1, 2], [4, 7], [9, 9]],
    "S03": [[5, 5]],
}
EXPECT_AFTER = {
    "S01": [[0, 2], [4, 7], [9, 9]],
    "S02": [[1, 2], [4, 7], [9, 9]],
    "S03": [[4, 5], [7, 7]],
}

PASS = 0
FAIL = 0


def line(char: str = "=", n: int = 78) -> None:
    print(char * n)


def check(name: str, condition: bool, detail: str = "") -> None:
    global PASS, FAIL
    if condition:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


def request(method: str, path: str, body: dict | None = None, base: str = ""):
    url = base + path
    data = None
    headers = {"Accept": "application/json"}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"raw": raw}


def load(name: str) -> dict:
    return json.loads((SAMPLE / name).read_text(encoding="utf-8"))


def intervals(report: dict, sid: str):
    seg = next(s for s in report["segments"] if s["segment_id"] == sid)
    return [[iv["start_hour"], iv["end_hour"]] for iv in seg["flood_intervals"]]


def print_intervals(title: str, report: dict) -> None:
    print(f"\n{title}（缺测小时：{report.get('missing_hours')}）")
    for seg in report["segments"]:
        ivs = ", ".join(
            f"[{iv['start_hour']}, {iv['end_hour']}]" for iv in seg["flood_intervals"]
        ) or "（无受淹时段）"
        print(f"  {seg['segment_id']} {seg['name']:<8} -> {ivs}")


def wait_health(base: str, tries: int = 60) -> None:
    for i in range(tries):
        try:
            status, data = request("GET", "/health", base=base)
            if status == 200 and data.get("status") == "ok":
                print(f"健康检查通过：{data}")
                return
        except Exception:
            pass
        time.sleep(1)
    raise SystemExit(f"服务在 {tries}s 内未就绪：{base}")


def main() -> int:
    base = (sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000").rstrip("/")
    print(f"目标服务：{base}")
    line()
    wait_health(base)

    # 1) 接入初始洪水
    line("-")
    print("步骤 1：POST /api/floods 接入示例洪水（初始闸口仅 h=5..6 开放）")
    payload = load("flood_initial.json")
    payload["name"] = payload["name"] + f"-demo-{int(time.time())}"
    status, created = request("POST", "/api/floods", payload, base)
    check("创建洪水返回 201", status == 201, f"status={status} body={created}")
    if status != 201:
        return 1
    fid = created["flood_id"]
    rid_before = created["report_id"]
    print(f"  flood_id={fid}")
    print(f"  初始报告 report_id={rid_before}")
    print_intervals("换报前报告", created["report"])
    for sid, expected in EXPECT_BEFORE.items():
        check(f"换报前 {sid} 时段 = {expected}", intervals(created["report"], sid) == expected,
              f"实际 {intervals(created['report'], sid)}")

    # 2) 三次失败换报
    for fname, code in (
        ("gate_replace_out_of_range.json", "PERIOD_OUT_OF_RANGE"),
        ("gate_replace_bad_order.json", "INVALID_PERIOD"),
        ("gate_replace_wrong_edge.json", "GATE_EDGE_MISMATCH"),
    ):
        line("-")
        print(f"步骤 2：尝试失败换报 {fname}（期望 {code}）")
        status, resp = request("POST", f"/api/floods/{fid}/gate-reports", load(fname), base)
        detail = resp.get("detail", {}) if isinstance(resp, dict) else {}
        check(f"HTTP 422 且 code={code}", status == 422 and detail.get("code") == code,
              f"status={status} resp={resp}")
        print(f"  原因：{detail.get('message')}")

        status, cur = request("GET", f"/api/floods/{fid}/report", base=base)
        check("原报告指针未移动", status == 200 and cur["report_id"] == rid_before,
              f"current={cur.get('report_id')}")
        check("原报告内容保持换报前", intervals(cur["result"], "S03") == EXPECT_BEFORE["S03"],
              f"S03={intervals(cur['result'], 'S03')}")

    # 3) 合法换报
    line("-")
    print("步骤 3：POST 合法整份换报 gate_replace_ok.json（新时段 h=2..7）")
    status, switched = request(
        "POST", f"/api/floods/{fid}/gate-reports", load("gate_replace_ok.json"), base
    )
    check("换报成功返回 201", status == 201, f"status={status} resp={switched}")
    if status != 201:
        return 1
    rid_after = switched["report_id"]
    print(f"  新闸口版本 gate_version_id={switched['gate_version_id']} version_no={switched['version_no']}")
    print(f"  新报告 report_id={rid_after}（旧报告 {rid_before} 仍保留）")
    print_intervals("换报后当前报告", switched["current_report"])
    for sid, expected in EXPECT_AFTER.items():
        check(f"换报后 {sid} 时段 = {expected}",
              intervals(switched["current_report"], sid) == expected,
              f"实际 {intervals(switched['current_report'], sid)}")

    # 4) 旧报告回查
    line("-")
    print("步骤 4：按旧报告 ID 回查换报前报告（原报告照常可查）")
    status, old = request("GET", f"/api/reports/{rid_before}", base=base)
    check("旧报告 GET 200", status == 200, f"status={status}")
    check("旧报告 S03 仍是 [[5,5]]", intervals(old["result"], "S03") == [[5, 5]],
          f"实际 {intervals(old['result'], 'S03')}")
    check("旧闸口版本状态为 superseded", old.get("gate_version_status") == "superseded",
          str(old.get("gate_version_status")))

    # 5) 版本历史
    line("-")
    print("步骤 5：闸口版本历史与报告列表")
    status, gv = request("GET", f"/api/floods/{fid}/gate-reports", base=base)
    versions = gv["gate_versions"]
    for v in versions:
        periods = ",".join(f"[{p['start_hour']},{p['end_hour']}]" for p in v["periods"])
        print(f"  v{v['version_no']} {v['status']:<10} current={v['is_current']!s:<5} "
              f"periods={periods} {v.get('error_code') or ''}")
    check("恰好一个 current 版本且为新换报",
          sum(1 for v in versions if v["is_current"]) == 1
          and next(v for v in versions if v["is_current"])["gate_version_id"] == switched["gate_version_id"])
    check("3 条 rejected 留痕", sum(1 for v in versions if v["status"] == "rejected") == 3)

    status, reps = request("GET", f"/api/floods/{fid}/reports", base=base)
    check("两个 ready 报告版本", sum(1 for r in reps["reports"] if r["status"] == "ready") == 2,
          str(reps))

    # 6) 单小时供数对比
    line("-")
    print("步骤 6：h=4 单小时供数对比（同一水位 3.0，闸态不同）")
    _, old_h4 = request("GET", f"/api/reports/{rid_before}/hours/4", base=base)
    _, new_h4 = request("GET", f"/api/reports/{rid_after}/hours/4", base=base)
    print(f"  旧报告 h4: gate_open={old_h4['gate_open']}, "
          f"受淹格数={old_h4['flooded_cell_count']}, "
          f"受淹路段={old_h4['hourly_summary']['wet_segment_ids']}")
    print(f"  新报告 h4: gate_open={new_h4['gate_open']}, "
          f"受淹格数={new_h4['flooded_cell_count']}, "
          f"受淹路段={new_h4['hourly_summary']['wet_segment_ids']}")
    check("旧报告 h4 闸关闭且 S03 未淹",
          old_h4["gate_open"] is False and "S03" not in old_h4["hourly_summary"]["wet_segment_ids"])
    check("新报告 h4 闸开放且 S03 受淹",
          new_h4["gate_open"] is True and "S03" in new_h4["hourly_summary"]["wet_segment_ids"])
    check("换报后 h4 受淹格数增加", new_h4["flooded_cell_count"] > old_h4["flooded_cell_count"])

    # 缺测小时
    status, missing = request("GET", f"/api/reports/{rid_after}/hours/3", base=base)
    check("缺测小时 h=3 返回 404 并列出缺测",
          status == 404 and missing["detail"]["code"] == "HOUR_NOT_MEASURED"
          and 3 in missing["detail"]["details"]["missing_hours"], str(missing)[:200])

    line("=")
    print(f"试跑结束：PASS={PASS}  FAIL={FAIL}")
    line("=")
    return 0 if FAIL == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
