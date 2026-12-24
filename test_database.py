"""Tests for database adapters, safety guards, and metadata introspection."""

import pytest

from querylens.database import UnsafeQueryError
from querylens.parser import parse_query


def test_demo_dataset_seeded(executor):
    stats = executor.table_stats()
    assert stats["customers"] == 1200
    assert stats["orders"] == 4000
    assert stats["order_items"] > 9000
    assert stats["payments"] == 3600


def test_execute_returns_rows(executor):
    result = executor.execute("SELECT COUNT(*) AS n FROM orders")
    assert result.columns == ["n"]
    assert result.rows == [(4000,)]
    assert result.elapsed_ms >= 0


def test_index_and_column_metadata(executor):
    indexes = executor.index_metadata()
    columns = executor.column_metadata()
    assert ["order_date"] in indexes["orders"]
    assert ["email"] in indexes["customers"]
    assert "total_amount" in columns["orders"]


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM orders",
        "DROP TABLE customers",
        "INSERT INTO customers VALUES (1,'a','a','US','plus','2024-01-01')",
        "SELECT 1; SELECT 2",
        "PRAGMA table_info(customers)",
    ],
)
def test_read_only_guard_rejects_writes(executor, sql):
    with pytest.raises(UnsafeQueryError):
        executor.execute(sql)


def test_parser_and_executor_agree_on_dialect(executor):
    parsed = parse_query("SELECT order_id FROM orders WHERE order_date >= '2024-01-01'", executor.config.dialect)
    assert parsed.tables == ["orders"]
    assert len(parsed.predicates) == 1
