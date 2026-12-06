"""洪水接入、报告查询与闸口时段整份换报 API。"""
from __future__ import annotations

import logging
import threading

from fastapi import APIRouter

from .. import db, repository as repo
from ..domain import prepare_create, prepare_gate_replace
from ..errors import ApiError
from ..flooding import build_report, flooded_cells_at_hour, gate_is_open
from ..schemas import FloodCreateIn, GateReportIn

logger = logging.getLogger("flood.api")

# 进程内串行化换报：校验+重算+版本切换整体有序，避免并发请求竞争 version_no；
# 只读查询与旧报告访问不经过此锁，重算期间原报告照常可查。
_replace_lock = threading.Lock()

router = APIRouter(prefix="/api", tags=["floods"])


def _record_rejected(
    flood_id: str,
    base_map,
    body: GateReportIn,
    exc: ApiError,
) -> None:
    """把未生效的换报尝试登记为 rejected 版本（审计留痕，失败不影响原报告）。"""
    try:
        raw_periods = [(int(p.start_hour), int(p.end_hour)) for p in body.periods]
        with db.session(write=True) as conn:
            rec = repo.insert_rejected_gate(
                conn, flood_id, base_map, raw_periods, exc.code, exc.message
            )
        logger.info("rejected gate replacement %s: %s %s", rec["gate_version_id"], exc.code, exc.message)
    except Exception:  # noqa: BLE001 - 审计失败不能掩盖原始业务错误
        logger.exception("登记 rejected 闸口版本失败 flood_id=%s", flood_id)


@router.post("/floods", status_code=201, summary="接入一场洪水（底图+逐小时水位+初始闸口时段）")
def create_flood(body: FloodCreateIn) -> dict:
    try:
        prepared = prepare_create(body)
        report = build_report(prepared.base_map, prepared.levels, prepared.periods)
    except ApiError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.exception("初始核算失败")
        raise ApiError(500, "COMPUTATION_FAILED", f"初始核算失败：{exc}") from exc

    with db.session(write=True) as conn:
        ids = repo.insert_flood_with_report(conn, prepared, report)

    return {
        "ok": True,
        "flood_id": ids["flood_id"],
        "name": prepared.name,
        "gate_version_id": ids["gate_version_id"],
        "report_id": ids["report_id"],
        "version_no": ids["version_no"],
        "report": report,
    }


@router.get("/floods", summary="列出已接入的洪水")
def list_floods() -> dict:
    with db.session() as conn:
        return {"floods": repo.list_floods(conn)}


@router.get("/floods/{flood_id}", summary="洪水全貌（底图、水位、当前闸口与当前报告、版本列表）")
def get_flood(flood_id: str) -> dict:
    with db.session() as conn:
        detail = repo.get_flood_detail(conn, flood_id)
    if detail is None:
        raise ApiError(404, "FLOOD_NOT_FOUND", f"找不到洪水：{flood_id}")
    return detail


@router.get("/floods/{flood_id}/gate-periods", summary="当前生效的闸口开放时段")
def current_gate_periods(flood_id: str) -> dict:
    with db.session() as conn:
        frow = repo.get_flood_row(conn, flood_id)
        if frow is None:
            raise ApiError(404, "FLOOD_NOT_FOUND", f"找不到洪水：{flood_id}")
        version = repo.get_gate_version(conn, frow["current_gate_version_id"])
    if version is None:
        raise ApiError(404, "GATE_VERSION_NOT_FOUND", "当前闸口记录不存在")
    return version


@router.get("/floods/{flood_id}/gate-reports", summary="闸口时段换报历史（含被拒尝试）")
def list_gate_reports(flood_id: str) -> dict:
    with db.session() as conn:
        if repo.get_flood_row(conn, flood_id) is None:
            raise ApiError(404, "FLOOD_NOT_FOUND", f"找不到洪水：{flood_id}")
        versions = repo.list_gate_versions(conn, flood_id)
    return {"flood_id": flood_id, "gate_versions": versions}


def _do_replace_gate_report(flood_id: str, body: GateReportIn) -> dict:
    with db.session() as conn:
        frow = repo.get_flood_row(conn, flood_id)
        if frow is None:
            raise ApiError(404, "FLOOD_NOT_FOUND", f"找不到洪水：{flood_id}")
        base_map = repo.load_base_map(conn, flood_id)
        levels = repo.load_levels(conn, flood_id)
        previous_gate_id = frow["current_gate_version_id"]
        previous_report_id = frow["current_report_id"]

    # 校验与重算在写事务之外完成；旧报告行此刻仍在库中且可查。
    try:
        prepared = prepare_gate_replace(base_map, levels, body)
        report = build_report(base_map, levels, prepared.periods)
    except ApiError as exc:
        _record_rejected(flood_id, base_map, body, exc)
        raise
    except Exception as exc:  # noqa: BLE001 - 核算失败：说明原因并保留原报告
        logger.exception("闸口换报重算失败 flood_id=%s", flood_id)
        failure = ApiError(
            422,
            "COMPUTATION_FAILED",
            f"换报核算失败，本次闸口时段未生效，原报告继续提供：{exc}",
            {
                "current_gate_version_id": previous_gate_id,
                "current_report_id": previous_report_id,
            },
        )
        _record_rejected(flood_id, base_map, body, failure)
        raise failure from exc

    # 成功后：闸口记录与重算报告在同一事务内一起生效。
    with db.session(write=True) as conn:
        switched = repo.switch_gate_report(conn, flood_id, prepared, report)

    return {
        "ok": True,
        "replaced": True,
        "flood_id": flood_id,
        "previous_gate_version_id": previous_gate_id,
        "previous_report_id": previous_report_id,
        "gate_version_id": switched["gate_version_id"],
        "report_id": switched["report_id"],
        "version_no": switched["version_no"],
        "current_report": report,
    }


def _replace_gate_report(flood_id: str, body: GateReportIn) -> dict:
    with _replace_lock:
        return _do_replace_gate_report(flood_id, body)


# 三种写法都指向同一套"整份换报"语义：POST 版本化资源、PUT/POST 时段资源。
router.add_api_route(
    "/floods/{flood_id}/gate-reports",
    _replace_gate_report,
    methods=["POST"],
    status_code=201,
    summary="整份换报闸口开放时段（推荐）",
)
router.add_api_route(
    "/floods/{flood_id}/gate-periods",
    _replace_gate_report,
    methods=["PUT"],
    status_code=200,
    summary="整份替换当前闸口开放时段（PUT 别名）",
)
router.add_api_route(
    "/floods/{flood_id}/gate-periods",
    _replace_gate_report,
    methods=["POST"],
    status_code=201,
    summary="整份换报闸口开放时段（POST 别名）",
)


@router.get("/floods/{flood_id}/reports", summary="报告版本列表（旧报告永久可查）")
def list_reports(flood_id: str) -> dict:
    with db.session() as conn:
        if repo.get_flood_row(conn, flood_id) is None:
            raise ApiError(404, "FLOOD_NOT_FOUND", f"找不到洪水：{flood_id}")
        reports = repo.list_reports(conn, flood_id)
    return {"flood_id": flood_id, "reports": reports}


@router.get("/floods/{flood_id}/report", summary="当前生效报告（路段连续受淹时段 + 缺测小时）")
def current_report(flood_id: str) -> dict:
    with db.session() as conn:
        report = repo.get_current_report_ref(conn, flood_id)
    if report is None:
        raise ApiError(404, "REPORT_NOT_FOUND", f"洪水 {flood_id} 尚无报告")
    return report


@router.get("/reports/{report_id}", summary="按报告版本 ID 取完整报告（换报前后均可查）")
def get_report(report_id: str) -> dict:
    with db.session() as conn:
        report = repo.get_report(conn, report_id)
    if report is None:
        raise ApiError(404, "REPORT_NOT_FOUND", f"找不到报告：{report_id}")
    return report


def _hour_detail(report: dict, hour: int) -> dict:
    flood_id = report["flood_id"]
    with db.session() as conn:
        base_map = repo.load_base_map(conn, flood_id)
        levels = repo.load_levels(conn, flood_id)
    if base_map is None:
        raise ApiError(404, "FLOOD_NOT_FOUND", f"报告所属洪水 {flood_id} 不存在")
    if hour not in levels:
        raise ApiError(
            404,
            "HOUR_NOT_MEASURED",
            f"小时 {hour} 为缺测小时，没有实测水位，不进行淹没核算",
            {"missing_hours": report["result"].get("missing_hours", [])},
        )
    periods = [
        (int(p["start_hour"]), int(p["end_hour"]))
        for p in report["result"]["gate"]["periods"]
    ]
    cells = flooded_cells_at_hour(base_map, levels, periods, hour)
    summary = next((h for h in report["result"]["hourly"] if h["hour"] == hour), None)
    return {
        "report_id": report["report_id"],
        "flood_id": flood_id,
        "hour": hour,
        "level": levels[hour],
        "gate_open": gate_is_open(periods, hour),
        "flooded_cell_count": len(cells),
        "flooded_cells": cells,
        "hourly_summary": summary,
    }


@router.get("/reports/{report_id}/hours/{hour}", summary="某报告版本下单个实测小时的受淹格明细")
def report_hour_detail(report_id: str, hour: int) -> dict:
    with db.session() as conn:
        report = repo.get_report(conn, report_id)
    if report is None:
        raise ApiError(404, "REPORT_NOT_FOUND", f"找不到报告：{report_id}")
    return _hour_detail(report, hour)


@router.get("/floods/{flood_id}/hours/{hour}", summary="当前报告下单个实测小时的受淹格明细")
def flood_hour_detail(flood_id: str, hour: int) -> dict:
    with db.session() as conn:
        report = repo.get_current_report_ref(conn, flood_id)
    if report is None:
        raise ApiError(404, "REPORT_NOT_FOUND", f"洪水 {flood_id} 尚无报告")
    return _hour_detail(report, hour)
