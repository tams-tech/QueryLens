"""Tests for execution-plan parsing, rendering, and plan findings."""

import json

from querylens.explain import (
    PlanAnalyzer,
    parse_postgres_json_plan,
    parse_sqlite_plan,
    render_ascii,
    render_mermaid,
    render_svg,
)


SAMPLE_PG_PLAN = {
    "Execution Time": 12.5,
    "Plan": {
        "Node Type": "Hash Join",
        "Total Cost": 245.6,
        "Plan Rows": 100,
        "Actual Rows": 100,
        "Actual Total Time": 12.3,
        "Hash Cond": "(o.customer_id = c.customer_id)",
        "Plans": [
            {
                "Node Type": "Seq Scan",
                "Relation Name": "orders",
                "Schema": "public",
                "Total Cost": 120.0,
                "Plan Rows": 4000,
                "Actual Rows": 4000,
                "Actual Total Time": 3.2,
                "Filter": "(total_amount > 100)",
            },
            {
                "Node Type": "Index Scan",
                "Relation Name": "customers",
                "Schema": "public",
                "Index Name": "idx_customers_email",
                "Total Cost": 80.0,
                "Plan Rows": 1200,
                "Actual Rows": 1200,
                "Actual Total Time": 2.1,
            },
        ],
    },
}


def test_sqlite_plan_parser_and_renderers():
    raw = "\n".join(
        [
            "1|0|0|SCAN orders",
            "2|0|0|SEARCH customers USING INDEX idx_customers_email (email=?)",
            "3|0|0|USE TEMP B-TREE FOR ORDER BY",
        ]
    )
    plan = parse_sqlite_plan(raw, actual_time_ms=4.2, opcode_cost=50)
    assert plan.backend == "sqlite"
    assert len(plan.root.children) == 3
    assert plan.stats.actual_time_ms == 4.2
    assert plan.stats.sequential_scan_count == 1
    assert plan.stats.index_scan_count == 1
    assert plan.stats.spill_nodes == 1
    assert "SCAN" in render_ascii(plan.root)
    assert render_mermaid(plan.root).startswith("flowchart TD")
    assert render_svg(plan.root).startswith("<svg")


def test_postgres_plan_parser_and_findings():
    plan = parse_postgres_json_plan(json.dumps([SAMPLE_PG_PLAN]))
    assert plan.backend == "postgres"
    assert plan.stats.total_cost == 245.6
    assert plan.stats.actual_time_ms == 12.5
    assert plan.stats.sequential_scan_count == 1
    assert plan.root.children[0].relation == "public.orders"
    findings = PlanAnalyzer().analyze(plan, table_stats={"public.orders": 4000})
    assert any(f.rule_id == "PLAN001" for f in findings)


def test_plan_analyzer_detects_estimate_mismatch():
    plan = parse_postgres_json_plan(
        json.dumps(
            [
                {
                    "Plan": {
                        "Node Type": "Seq Scan",
                        "Relation Name": "orders",
                        "Total Cost": 10.0,
                        "Plan Rows": 10,
                        "Actual Rows": 4000,
                    }
                }
            ]
        )
    )
    findings = PlanAnalyzer().analyze(plan)
    assert any(f.rule_id == "PLAN004" for f in findings)


def test_live_sqlite_plan_from_executor(executor):
    plan = executor.explain("SELECT * FROM orders WHERE order_date = '2024-03-15'", analyze=True)
    assert plan.root is not None
    assert plan.stats.actual_time_ms is not None
    assert plan.stats.node_count >= 1
