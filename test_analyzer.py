"""Tests for static anti-pattern detection rules."""

from querylens.analyzer import AnalysisConfig, QueryAnalyzer
from querylens.parser import parse_query


def rules_for(sql: str, index_metadata=None, table_stats=None) -> set[str]:
    parsed = parse_query(sql, "sqlite")
    result = QueryAnalyzer().analyze(parsed, index_metadata, table_stats)
    return {f.rule_id for f in result.findings}


def test_select_star_rule():
    assert "QL001" in rules_for("SELECT * FROM products")


def test_missing_index_and_seq_scan_rules():
    indexes = {"orders": [["order_date"]]}
    stats = {"orders": 4000, "customers": 1200}
    rules = rules_for("SELECT order_id FROM orders WHERE customer_id = 42", indexes, stats)
    assert "QL009" in rules


def test_no_missing_index_when_indexed():
    indexes = {"orders": [["customer_id"]]}
    stats = {"orders": 4000}
    rules = rules_for("SELECT order_id FROM orders WHERE customer_id = 42", indexes, stats)
    assert "QL009" not in rules


def test_leading_wildcard_rule():
    rules = rules_for("SELECT email FROM customers WHERE email LIKE '%@example.org'")
    assert "QL003" in rules


def test_function_on_column_rule():
    rules = rules_for("SELECT order_id FROM orders WHERE DATE(order_date) = '2024-01-01'")
    assert "QL004" in rules


def test_cartesian_product_rule():
    rules = rules_for("SELECT * FROM customers, products")
    assert "QL008" in rules
    assert "QL001" in rules


def test_large_offset_and_order_without_limit():
    rules = rules_for("SELECT order_id FROM orders ORDER BY order_date LIMIT 10 OFFSET 500")
    assert "QL010" in rules
    rules2 = rules_for("SELECT order_id FROM orders ORDER BY order_date")
    assert "QL011" in rules2


def test_not_in_and_correlated_subquery_rules():
    rules = rules_for(
        "SELECT c.customer_id FROM customers c WHERE c.customer_id NOT IN (SELECT customer_id FROM orders)"
    )
    assert "QL015" in rules
    rules2 = rules_for(
        "SELECT c.customer_id, (SELECT COUNT(*) FROM orders o WHERE o.customer_id = c.customer_id) "
        "FROM customers c"
    )
    assert "QL006" in rules2


def test_grade_and_score():
    parsed = parse_query("SELECT * FROM customers, products WHERE email LIKE '%x'", "sqlite")
    result = QueryAnalyzer(AnalysisConfig()).analyze(parsed)
    assert result.score >= 35
    assert result.grade in {"C", "D"}


def test_clean_query_has_few_findings():
    parsed = parse_query(
        "SELECT order_id, total_amount FROM orders WHERE order_date >= '2024-01-01' LIMIT 10",
        "sqlite",
    )
    result = QueryAnalyzer().analyze(parsed)
    assert result.score == 0
    assert result.grade == "A"
