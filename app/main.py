"""FastAPI 应用入口。

本地运行（依赖装在 .pylibs 时）：
    PYTHONPATH=/workspace/.pylibs python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000
容器内：
    uvicorn app.main:app --host 0.0.0.0 --port 8000
"""
from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from . import db
from .config import API_TITLE, API_VERSION
from .errors import ApiError
from .routers import floods as floods_router

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_db()
    logging.getLogger("flood").info("SQLite 就绪：%s", db.DB_PATH)
    yield


def create_app() -> FastAPI:
    app = FastAPI(
        title=API_TITLE,
        version=API_VERSION,
        description=(
            "接收一场洪水的底图（高程/入水格/路段占格/堤线格边）、逐小时水位与闸口开放时段，"
            "存入 SQLite；按四邻淹没规则核算每个实测小时，输出各路段任一占格受淹的连续小时段，"
            "缺测小时断开连续段；闸口时段支持整份换报，成功时闸口记录与重算报告原子生效，"
            "失败或越界时说明原因并保留原报告。"
        ),
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=["*"],
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @app.exception_handler(ApiError)
    async def _api_error_handler(request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "detail": {
                    "code": exc.code,
                    "message": exc.message,
                    "details": exc.details,
                }
            },
        )

    app.include_router(floods_router.router)

    @app.get("/", tags=["meta"], summary="服务说明与入口")
    def root() -> dict:
        return {
            "service": API_TITLE,
            "version": API_VERSION,
            "docs": "/docs",
            "openapi": "/openapi.json",
            "health": "/health",
            "main_endpoints": [
                "POST /api/floods",
                "GET  /api/floods",
                "GET  /api/floods/{flood_id}",
                "POST /api/floods/{flood_id}/gate-reports",
                "PUT  /api/floods/{flood_id}/gate-periods",
                "GET  /api/floods/{flood_id}/report",
                "GET  /api/reports/{report_id}",
                "GET  /api/floods/{flood_id}/gate-reports",
                "GET  /api/floods/{flood_id}/reports",
            ],
        }

    @app.get("/health", tags=["meta"], summary="健康检查（含 SQLite 连通性）")
    def health() -> dict:
        try:
            with db.session() as conn:
                conn.execute("SELECT 1").fetchone()
            return {"status": "ok", "database": db.DB_PATH}
        except Exception as exc:  # noqa: BLE001
            return JSONResponse(
                status_code=503,
                content={"status": "error", "message": f"数据库不可用：{exc}"},
            )

    return app


app = create_app()
