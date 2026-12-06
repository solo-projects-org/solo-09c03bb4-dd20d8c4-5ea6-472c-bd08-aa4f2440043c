"""运行配置。数据库路径可用环境变量 FLOOD_DB_PATH 覆盖（容器内为 /data/flood.db）。"""
from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

DB_PATH = os.environ.get("FLOOD_DB_PATH", str(BASE_DIR / "data" / "flood.db"))

# 任务约束：底图最多十万格，水位档最多一千小时。
MAX_GRID_CELLS = 100_000
MAX_WATER_HOURS = 1_000

API_TITLE = "防汛水位 · 封路路段回溯服务"
API_VERSION = "1.0.0"
