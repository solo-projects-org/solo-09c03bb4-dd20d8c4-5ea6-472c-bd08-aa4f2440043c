#!/usr/bin/env bash
# 换报全流程试跑：自动等待服务就绪并执行 scripts/demo.py（纯标准库）。
# 用法：scripts/demo.sh [BASE_URL]
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BASE="${1:-${API_BASE:-http://127.0.0.1:8000}}"
exec python3 "$ROOT/scripts/demo.py" "$BASE"
