"""Configuration for QueryLens.

All settings can be supplied through environment variables or constructor
arguments so the toolkit works both against a real PostgreSQL server and in a
zero-setup local demo mode backed by SQLite.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_DSN = "postgresql://postgres:postgres@localhost:5432/querylens_demo"
DEFAULT_SQLITE_PATH = Path(__file__).resolve().parent.parent / "data" / "querylens_demo.sqlite3"


@dataclass
class DatabaseConfig:
    """Connection and execution settings."""

    backend: str = "sqlite"  # "postgres" or "sqlite"
    dsn: str = field(default_factory=lambda: os.getenv("QUERYLENS_DB_DSN", DEFAULT_DSN))
    sqlite_path: Path = field(
        default_factory=lambda: Path(os.getenv("QUERYLENS_SQLITE_PATH", str(DEFAULT_SQLITE_PATH)))
    )
    dialect: str | None = None  # sqlglot dialect; inferred from backend when None
    statement_timeout_ms: int = 15_000
    max_result_rows: int = 200
    connect_timeout: int = 5

    def __post_init__(self) -> None:
        self.backend = self.backend.lower()
        if self.backend not in {"postgres", "postgresql", "sqlite"}:
            raise ValueError(f"Unsupported backend: {self.backend!r}")
        if self.dialect is None:
            self.dialect = "postgres" if self.backend.startswith("postgres") else "sqlite"

    @property
    def is_postgres(self) -> bool:
        return self.backend.startswith("postgres")

    @classmethod
    def from_env(cls) -> "DatabaseConfig":
        backend = os.getenv("QUERYLENS_BACKEND", "sqlite")
        return cls(backend=backend)


@dataclass
class AnalysisConfig:
    """Thresholds used by the static and plan-based analysis rules."""

    seq_scan_min_rows: int = 500
    expensive_query_ms: float = 100.0
    large_offset_threshold: int = 100
    large_in_list_threshold: int = 10
    nested_loop_row_product_threshold: int = 100_000
    estimate_mismatch_factor: float = 10.0
    sort_min_rows: int = 500
    max_findings: int = 50

    @classmethod
    def from_env(cls) -> "AnalysisConfig":
        return cls(
            seq_scan_min_rows=int(os.getenv("QUERYLENS_SEQ_SCAN_MIN_ROWS", "500")),
            expensive_query_ms=float(os.getenv("QUERYLENS_EXPENSIVE_QUERY_MS", "100")),
        )
