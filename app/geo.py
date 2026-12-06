"""格网坐标 / 格边的归一化与领域模型。

坐标一律用 ``(row, col)``（行、列，从 0 开始）表示；HTTP 入参同时兼容
``[r, c]``、``{"row": r, "col": c}``、``{"r": r, "c": c}`` 等常见写法。
格边是两个四邻格子之间的共享边，用紧凑整数 ``eid`` 标识：

* 同行左右相邻（共享竖直边）：``eid = r * (cols - 1) + min(c1, c2)``
* 同列上下相邻（共享水平边）：``eid = rows * (cols - 1) + min(r1, r2) * cols + c``
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .config import MAX_GRID_CELLS
from .errors import ApiError

Cell = tuple[int, int]


def parse_cell_ref(ref: Any, *, what: str = "格坐标") -> Cell:
    """把多种坐标写法解析成 ``(row, col)``。"""
    if hasattr(ref, "model_dump"):  # Pydantic 模型
        ref = ref.model_dump()
    if isinstance(ref, (list, tuple)):
        if len(ref) != 2:
            raise ApiError(422, "MAP_INVALID", f"{what}必须是两个整数 [row, col]，收到 {ref!r}")
        try:
            return int(ref[0]), int(ref[1])
        except (TypeError, ValueError) as exc:
            raise ApiError(422, "MAP_INVALID", f"{what}坐标必须为整数：{ref!r}") from exc
    if isinstance(ref, dict):
        for rk, ck in (("row", "col"), ("r", "c"), ("row_index", "col_index"), ("rows", "cols")):
            if rk in ref and ck in ref:
                try:
                    return int(ref[rk]), int(ref[ck])
                except (TypeError, ValueError) as exc:
                    raise ApiError(
                        422, "MAP_INVALID", f"{what}坐标必须为整数：{ref!r}"
                    ) from exc
    raise ApiError(422, "MAP_INVALID", f"无法识别的{what}：{ref!r}")


def parse_edge_ref(ref: Any, *, what: str = "格边") -> tuple[Cell, Cell]:
    """把多种格边写法解析成两个端点格子坐标。"""
    if hasattr(ref, "model_dump"):  # Pydantic 模型
        ref = ref.model_dump(exclude_none=True)
    # 形如 [[r1,c1],[r2,c2]]
    if isinstance(ref, (list, tuple)) and len(ref) == 2:
        a, b = ref
        if isinstance(a, (list, tuple, dict)) and isinstance(b, (list, tuple, dict)):
            return parse_cell_ref(a, what=f"{what}起点"), parse_cell_ref(b, what=f"{what}终点")
    if isinstance(ref, dict):
        for ak, bk in (
            ("a", "b"),
            ("p1", "p2"),
            ("u", "v"),
            ("start", "end"),
            ("from", "to"),
            ("cell_a", "cell_b"),
            ("first", "second"),
        ):
            if ak in ref and bk in ref:
                return (
                    parse_cell_ref(ref[ak], what=f"{what}端点 {ak}"),
                    parse_cell_ref(ref[bk], what=f"{what}端点 {bk}"),
                )
        if all(k in ref for k in ("r1", "c1", "r2", "c2")):
            return (int(ref["r1"]), int(ref["c1"])), (int(ref["r2"]), int(ref["c2"]))
        if all(k in ref for k in ("row1", "col1", "row2", "col2")):
            return (int(ref["row1"]), int(ref["col1"])), (
                int(ref["row2"]),
                int(ref["col2"]),
            )
        if "edge" in ref:
            return parse_edge_ref(ref["edge"], what=what)
    raise ApiError(422, "MAP_INVALID", f"无法识别的{what}：{ref!r}")


def canonical_edge_key(a: Cell, b: Cell) -> str:
    """无向格边的规范字符串键，用于 SQLite 存储与去重。"""
    x, y = sorted((a, b))
    return f"{x[0]},{x[1]}|{y[0]},{y[1]}"


def edge_id(a: Cell, b: Cell, rows: int, cols: int) -> int:
    """计算格边的紧凑 ID；两端必须是网格内四邻格。"""
    (r1, c1), (r2, c2) = a, b
    if r1 == r2 and abs(c1 - c2) == 1:
        c0 = min(c1, c2)
        return r1 * (cols - 1) + c0
    if c1 == c2 and abs(r1 - r2) == 1:
        r0 = min(r1, r2)
        horizontal_edge_count = rows * (cols - 1)
        return horizontal_edge_count + r0 * cols + c1
    raise ApiError(
        422,
        "MAP_INVALID",
        f"格边两端必须是四邻格子：{a} 与 {b}",
        {"edge": [list(a), list(b)]},
    )


def in_grid(cell: Cell, rows: int, cols: int) -> bool:
    r, c = cell
    return 0 <= r < rows and 0 <= c < cols


@dataclass
class Segment:
    segment_id: str
    name: str
    cells: list[int] = field(default_factory=list)


@dataclass
class LeveeEdge:
    eid: int
    key: str
    a: Cell
    b: Cell
    is_gate: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "edge_id": self.eid,
            "key": self.key,
            "a": {"row": self.a[0], "col": self.a[1]},
            "b": {"row": self.b[0], "col": self.b[1]},
            "is_gate": self.is_gate,
        }


@dataclass
class BaseMap:
    rows: int
    cols: int
    elev: list[float]
    entry_idx: list[int]
    segments: list[Segment]
    levee: dict[int, LeveeEdge]
    gate_eid: int | None

    @property
    def n_cells(self) -> int:
        return self.rows * self.cols

    def idx(self, r: int, c: int) -> int:
        return r * self.cols + c

    def coord(self, idx: int) -> Cell:
        return divmod(idx, self.cols)

    def require_size(self) -> None:
        if self.n_cells > MAX_GRID_CELLS:
            raise ApiError(
                422,
                "GRID_LIMIT_EXCEEDED",
                f"底图格子数 {self.n_cells} 超过上限 {MAX_GRID_CELLS}",
                {"cells": self.n_cells, "limit": MAX_GRID_CELLS},
            )
