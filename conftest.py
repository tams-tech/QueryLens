"""Shared pytest fixtures for QueryLens tests."""

from __future__ import annotations

from pathlib import Path

import pytest

from querylens.config import DatabaseConfig
from querylens.database import QueryExecutor


@pytest.fixture(scope="session")
def demo_db_path(tmp_path_factory) -> Path:
    return tmp_path_factory.mktemp("querylens") / "demo.sqlite3"


@pytest.fixture(scope="session")
def executor(demo_db_path: Path) -> QueryExecutor:
    cfg = DatabaseConfig(backend="sqlite", sqlite_path=demo_db_path)
    ex = QueryExecutor(cfg).connect()
    ex.initialize_demo(force=True)
    yield ex
    ex.close()
