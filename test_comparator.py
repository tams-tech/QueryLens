"""Tests for performance comparison, recommendations, and CLI smoke flows."""

from querylens.cli import main as cli_main
from querylens.comparator import QueryComparator
from querylens.sample_queries import OPTIMIZATION_PAIRS


def test_comparator_verifies_equivalence_and_speedup(executor):
    pair = OPTIMIZATION_PAIRS[0]
    result = QueryComparator(executor, runs=3, warmup=1).compare(
        pair["baseline"], pair["optimized"], name=pair["name"]
    )
    assert result.outputs_match is True
    assert result.speedup > 1.0
    assert "improvement" in result.verdict.lower()
    assert result.baseline_plan.stats.sequential_scan_count >= result.optimized_plan.stats.sequential_scan_count
    payload = result.to_dict()
    assert payload["speedup"] > 1.0
    assert "Speedup" in result.to_markdown()


def test_all_sample_pairs_are_semantically_equivalent(executor):
    comparator = QueryComparator(executor, runs=2, warmup=0)
    for pair in OPTIMIZATION_PAIRS:
        result = comparator.compare(pair["baseline"], pair["optimized"], name=pair["name"])
        assert result.outputs_match is True, f"Non-equivalent pair: {pair['name']}"
        assert result.speedup > 1.0, f"No speedup for pair: {pair['name']}"


def test_cli_init_analyze_explain_compare_and_demo(capsys, demo_db_path):
    args = ["--backend", "sqlite", "--sqlite-path", str(demo_db_path)]
    assert cli_main(["init-demo"] + args) == 0
    assert cli_main(["analyze"] + args + ["--sql", "SELECT * FROM orders WHERE DATE(order_date) = '2024-01-01'"]) == 0
    out = capsys.readouterr().out
    assert "QL001" in out and "QL004" in out
    assert cli_main(["explain"] + args + ["--sql", "SELECT * FROM orders", "--format", "svg"]) == 0
    assert "<svg" in capsys.readouterr().out
    pair = OPTIMIZATION_PAIRS[0]
    assert cli_main(
        ["compare"] + args + ["--baseline", pair["baseline"], "--optimized", pair["optimized"], "--runs", "2"]
    ) == 0
    assert cli_main(["demo"] + args + ["--runs", "2", "--format", "json"]) == 0
    assert '"comparisons"' in capsys.readouterr().out
