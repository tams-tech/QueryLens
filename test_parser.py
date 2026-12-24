"""Tests for SQL parsing and feature extraction."""

import pytest

from querylens.parser import QueryParseError, QueryParser, parse_query


def test_fingerprint_normalizes_literals():
    a = parse_query("SELECT * FROM orders WHERE customer_id = 12 AND order_date > '2024-01-01'")
    b = parse_query("SELECT * FROM orders WHERE customer_id = 99 AND order_date > '2025-06-01'")
    assert a.fingerprint == b.fingerprint
    assert len(a.fingerprint) == 16


def test_select_star_and_projection():
    q = parse_query("SELECT * FROM products")
    assert q.has_select_star is True
    assert q.tables == ["products"]
    assert q.statement_type == "SELECT"


def test_join_and_predicate_extraction():
    sql = """
    SELECT o.order_id, c.name
    FROM orders o
    JOIN customers c ON c.customer_id = o.customer_id
    WHERE DATE(o.order_date) = '2024-03-15' AND c.country = 'US'
    ORDER BY o.order_id LIMIT 10
    """
    q = parse_query(sql)
    assert q.tables == ["orders", "customers"]
    assert len(q.joins) == 1
    assert q.joins[0].join_type == "INNER"
    assert q.joins[0].has_on_clause is True
    assert any("DATE" in p.function for p in q.predicates if p.function)
    assert q.has_limit and q.limit_value == 10
    assert len(q.order_by) == 1


def test_correlated_subquery_detection():
    sql = (
        "SELECT c.customer_id, (SELECT SUM(o.total_amount) FROM orders o "
        "WHERE o.customer_id = c.customer_id) FROM customers c"
    )
    q = parse_query(sql)
    assert q.subquery_count >= 1
    assert any(j.is_correlated for j in q.joins)


def test_cte_and_distinct_flags():
    sql = "WITH recent AS (SELECT DISTINCT customer_id FROM orders) SELECT * FROM recent"
    q = parse_query(sql)
    assert q.ctes == ["recent"]
    assert q.has_distinct is True
    assert q.complexity_score > 3


def test_empty_and_invalid_sql():
    with pytest.raises(QueryParseError):
        parse_query("   ")
    with pytest.raises(QueryParseError):
        QueryParser("postgres").parse("SELECT FROM WHERE ???")


def test_to_dict_is_json_serializable():
    import json

    q = parse_query("SELECT customer_id FROM customers LIMIT 5")
    assert json.loads(json.dumps(q.to_dict()))["limit_value"] == 5
