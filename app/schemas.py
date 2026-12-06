"""HTTP 请求模型。

主契约字段使用英文 snake_case（与 README / 示例文件一致），同时在 before
校验器里兼容常见别名与 ``[r, c]`` 简写，降低对接成本。
"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class CellRefIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    row: int
    col: int

    @model_validator(mode="before")
    @classmethod
    def _coerce(cls, value: Any) -> Any:
        if isinstance(value, (list, tuple)) and len(value) == 2:
            return {"row": value[0], "col": value[1]}
        if isinstance(value, dict):
            if "row" in value and "col" in value:
                return value
            if "r" in value and "c" in value:
                return {"row": value["r"], "col": value["c"]}
            if "row_index" in value and "col_index" in value:
                return {"row": value["row_index"], "col": value["col_index"]}
        return value


class EdgeRefIn(BaseModel):
    model_config = ConfigDict(extra="allow")

    a: CellRefIn | None = None
    b: CellRefIn | None = None
    r1: int | None = None
    c1: int | None = None
    r2: int | None = None
    c2: int | None = None
    gate: bool = False
    is_gate: bool = False

    @model_validator(mode="before")
    @classmethod
    def _coerce(cls, value: Any) -> Any:
        if isinstance(value, (list, tuple)) and len(value) == 2 and not isinstance(
            value[0], (int, float)
        ):
            return {"a": value[0], "b": value[1]}
        if isinstance(value, dict):
            out = dict(value)
            if "a" not in out:
                for ak, bk in (
                    ("a", "b"),
                    ("p1", "p2"),
                    ("u", "v"),
                    ("start", "end"),
                    ("from", "to"),
                    ("cell_a", "cell_b"),
                ):
                    if ak in value and bk in value:
                        out["a"] = value[ak]
                        out["b"] = value[bk]
                        break
            if "r1" not in out and all(k in value for k in ("r1", "c1", "r2", "c2")):
                pass  # 显式四坐标，字段已能直接接收
            elif all(k in value for k in ("row1", "col1", "row2", "col2")):
                out["r1"] = value["row1"]
                out["c1"] = value["col1"]
                out["r2"] = value["row2"]
                out["c2"] = value["col2"]
            return out
        return value


class PeriodIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    start_hour: int
    end_hour: int

    @model_validator(mode="before")
    @classmethod
    def _coerce(cls, value: Any) -> Any:
        if isinstance(value, (list, tuple)) and len(value) == 2:
            return {"start_hour": value[0], "end_hour": value[1]}
        if isinstance(value, dict):
            out = dict(value)
            if "start_hour" not in out:
                for key in ("start", "start_h", "begin_hour", "begin", "from_hour", "from"):
                    if key in value:
                        out["start_hour"] = value[key]
                        break
            if "end_hour" not in out:
                for key in ("end", "end_h", "finish_hour", "finish", "to_hour", "to"):
                    if key in value:
                        out["end_hour"] = value[key]
                        break
            return out
        return value


class WaterLevelIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    hour: int
    level: float

    @model_validator(mode="before")
    @classmethod
    def _coerce(cls, value: Any) -> Any:
        if isinstance(value, (list, tuple)) and len(value) == 2:
            return {"hour": value[0], "level": value[1]}
        if isinstance(value, dict):
            out = dict(value)
            if "hour" not in out:
                for key in ("h", "hour_index", "time", "hour_id", "t"):
                    if key in value:
                        out["hour"] = value[key]
                        break
            if "level" not in out:
                for key in ("water_level", "waterlevel", "wl", "value", "stage", "elevation"):
                    if key in value:
                        out["level"] = value[key]
                        break
            return out
        return value


class SegmentIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    segment_id: str
    name: str | None = None
    cells: list[CellRefIn] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _coerce(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        out = dict(value)
        if "segment_id" not in out:
            for key in ("id", "segment", "segmentId", "road_segment_id", "code"):
                if key in value:
                    out["segment_id"] = str(value[key])
                    break
        if "name" not in out:
            for key in ("segment_name", "title", "label"):
                if key in value:
                    out["name"] = value[key]
                    break
        if "cells" not in out:
            for key in ("occupied_cells", "cell_list", "cell_ids", "occupied", "grid_cells"):
                if key in value:
                    out["cells"] = value[key]
                    break
        return out


class GridIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    rows: int | None = None
    cols: int | None = None
    elevations: list[Any]


class GateReportIn(BaseModel):
    """一份完整的闸口开放时段报告（整份换报时用同一结构提交）。"""

    model_config = ConfigDict(extra="ignore")

    gate_edge: EdgeRefIn | None = None
    periods: list[PeriodIn] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _coerce(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        out = dict(value)
        if "periods" not in out:
            for key in ("open_periods", "open_hours", "intervals", "open_intervals", "period"):
                if key in value:
                    out["periods"] = value[key]
                    break
        return out


class FloodCreateIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    name: str = "未命名洪水"
    grid: GridIn
    entry_cells: list[CellRefIn] = Field(default_factory=list)
    segments: list[SegmentIn] = Field(default_factory=list)
    levee_edges: list[EdgeRefIn] = Field(default_factory=list)
    gate_edge: EdgeRefIn | None = None
    gate_report: GateReportIn | None = None
    gate_periods: list[PeriodIn] = Field(default_factory=list)
    water_levels: list[WaterLevelIn] = Field(default_factory=list)

    @model_validator(mode="before")
    @classmethod
    def _normalize_top_level(cls, value: Any) -> Any:
        if not isinstance(value, dict):
            return value
        out = dict(value)
        alias_map = {
            "entries": "entry_cells",
            "water_entry_cells": "entry_cells",
            "entry": "entry_cells",
            "road_segments": "segments",
            "levee": "levee_edges",
            "levee_line_edges": "levee_edges",
            "levee_edges_list": "levee_edges",
            "gate": "gate_edge",
            "gate_edge_ref": "gate_edge",
            "levels": "water_levels",
            "hourly_levels": "water_levels",
            "water_level_table": "water_levels",
            "gate_open_periods": "gate_periods",
            "open_periods": "gate_periods",
        }
        for alias, target in alias_map.items():
            if alias in out and target not in out:
                out[target] = out[alias]
        # elevation 若直接与 rows/cols 同级，包成 grid
        if "grid" not in out and ("elevations" in out or "elevation" in out):
            elev = out.get("elevations", out.get("elevation"))
            out["grid"] = {
                "rows": out.get("rows"),
                "cols": out.get("cols"),
                "elevations": elev,
            }
            out.pop("elevations", None)
            out.pop("elevation", None)
        return out

    @field_validator("water_levels", mode="before")
    @classmethod
    def _normalize_water_levels(cls, value: Any) -> Any:
        # 允许 {"0": 1.2, "1": 1.5} 或 [1.0, 2.0, ...]（下标即小时）
        if isinstance(value, dict):
            items = []
            for key, lvl in value.items():
                try:
                    hour = int(key)
                except (TypeError, ValueError):
                    continue
                items.append({"hour": hour, "level": lvl})
            return sorted(items, key=lambda x: x["hour"])
        if isinstance(value, list):
            normalized = []
            for i, item in enumerate(value):
                if isinstance(item, bool):
                    normalized.append(item)
                elif isinstance(item, (int, float)):
                    normalized.append({"hour": i, "level": float(item)})
                else:
                    normalized.append(item)
            return normalized
        return value
