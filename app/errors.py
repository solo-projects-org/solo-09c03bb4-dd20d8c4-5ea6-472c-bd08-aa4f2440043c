"""领域错误：携带稳定错误码，便于调用方与自测脚本判断。"""
from __future__ import annotations

from typing import Any


class ApiError(Exception):
    """可预期的业务/校验错误，由全局异常处理器转成统一 JSON 响应。"""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message
        self.details = details or {}
