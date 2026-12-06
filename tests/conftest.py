"""测试公共夹具：每个测试会话使用独立的临时 SQLite。"""
import os
import tempfile
from pathlib import Path

_tmp_dir = Path(tempfile.mkdtemp(prefix="flood-gsb-test-"))
os.environ["FLOOD_DB_PATH"] = str(_tmp_dir / "test_flood.db")

import pytest
from fastapi.testclient import TestClient

from app.db import init_db
from app.main import app


@pytest.fixture(scope="session")
def client():
    init_db()
    with TestClient(app) as c:
        yield c
