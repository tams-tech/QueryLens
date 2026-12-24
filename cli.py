"""Command-line interface for QueryLens.

Examples:
    python -m querylens.cli init-demo
    python -m querylens.cli analyze --sql "SELECT * FROM orders;"
    python -m querylens.cli explain --sql "SELECT ..." --format svg
    python -m querylens.cli compare --baseline "..." --optimized "..."
    python -m querylens.cli demo --format markdown
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from .analyzer import AnalysisResult, QueryAnalyzer
from .comparator import ComparisonResult, QueryComparator
from .config import AnalysisConfig, DatabaseConfig
from .database import QueryExecutor
from .explain import PlanAnalyzer, render_ascii, render_mermaid, render_svg
from .models import Finding, Recommendation
from .parser import QueryParser
from .recommender import RecommendationEngine
from .sample_queries import OPTIMIZATION_PAIRS, SAMPLE_QUERIES


def add_connection_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--backend", choices=["sqlite", "postgres"], default=None, help="Database backend")
    parser.add_argument("--dsn", default=None, help="PostgreSQL DSN")
    parser.add_argument("--sqlite-path", default=None, help="Path to SQLite demo database")
    parser.add_argument("--dialect", default=None, help="SQL dialect for parsing (default from backend)")


def make_config(args: argparse.Namespace) -> DatabaseConfig:
    backend = args.backend or "sqlite"
    cfg = DatabaseConfig(backend=backend)
    if args.dsn:
        cfg.dsn = args.dsn
    if args.sqlite_path:
        cfg.sqlite_path = Path(args.sqlite_path)
    if args.dialect:
        cfg.dialect = args.dialect
    return cfg


def ensure_demo_ready(executor: QueryExecutor, force: bool = False) -> None:
    """Initialize the demo dataset if the target database has no tables."""
    stats = executor.table_stats()
    if force or "customers" not in stats or stats.get("customers", 0) == 0:
        executor.initialize_demo(force=force)


def full_analysis(sql: str, executor: QueryExecutor) -> tuple[AnalysisResult, list[Finding], object, list[Recommendation]]:
    """Run parsing, static analysis, EXPLAIN, plan analysis, and recommendations."""
    parser = QueryParser(executor.config.dialect or executor.backend)
    parsed = parser.parse(sql)
    index_meta = executor.index_metadata()
    table_stats = executor.table_stats()
    columns = executor.column_metadata()
    static = QueryAnalyzer().analyze(parsed, index_meta, table_stats)
    plan = executor.explain(sql, analyze=True)
    plan_findings = PlanAnalyzer().analyze(plan, table_stats)
    all_findings = static.findings + plan_findings
    recs = RecommendationEngine(executor.backend, columns).build(parsed, all_findings, plan)
    return static, plan_findings, plan, recs


def format_findings(findings: list[Finding]) -> str:
    if not findings:
        return "  No issues detected."
    lines = []
    for f in findings:
        lines.append(f"  [{f.rule_id}] {f.severity:<8} {f.title}")
        lines.append(f"      Why: {f.description}")
        lines.append(f"      Fix: {f.recommendation}")
    return "\n".join(lines)


def format_recommendations(recs: list[Recommendation]) -> str:
    if not recs:
        return "  No recommendations."
    lines = []
    for rec in recs:
        lines.append(f"  {rec.priority}. [{rec.estimated_impact} impact / {rec.effort} effort] {rec.title}")
        lines.append(f"     {rec.detail}")
        if rec.suggested_sql:
            lines.append(f"     Suggested SQL:\n       {rec.suggested_sql.replace(chr(10), chr(10) + '       ')}")
        if rec.suggested_ddl:
            lines.append(f"     Suggested DDL:\n       {rec.suggested_ddl.replace(chr(10), chr(10) + '       ')}")
    return "\n".join(lines)


def cmd_init_demo(args: argparse.Namespace) -> int:
    cfg = make_config(args)
    with QueryExecutor(cfg) as executor:
        stats = executor.initialize_demo(force=args.force)
    print(f"Demo database ready ({cfg.backend}):")
    for table, count in stats.items():
        print(f"  {table:<14} {count:>8,} rows")
    return 0


def cmd_analyze(args: argparse.Namespace) -> int:
    cfg = make_config(args)
    with QueryExecutor(cfg) as executor:
        ensure_demo_ready(executor)
        static, plan_findings, plan, recs = full_analysis(args.sql, executor)
    payload = {
        "query": args.sql,
        "backend": executor.backend,
        "grade": static.grade,
        "score": static.score,
        "structure": static.parsed.to_dict(),
        "plan_stats": plan.stats.to_dict(),
        "findings": [f.to_dict() for f in static.findings + plan_findings],
        "recommendations": [r.to_dict() for r in recs],
    }
    if args.format == "json":
        print(json.dumps(payload, indent=2, default=str))
        return 0
    if args.format == "markdown":
        print(f"# Query Analysis ({executor.backend})\n")
        print(f"**Grade:** {static.grade} ({static.score}/100) | "
              f"**Execution time:** {plan.stats.actual_time_ms or 0:.2f} ms | "
              f"**Planner cost:** {plan.stats.total_cost:.2f}\n")
        print("## Findings\n")
        for f in static.findings + plan_findings:
            print(f"- **[{f.rule_id}] {f.severity} — {f.title}**\n  {f.recommendation}")
        print("\n## Recommendations\n")
        for r in recs:
            print(f"{r.priority}. **{r.title}** ({r.estimated_impact} impact, {r.effort} effort): {r.detail}")
        return 0
    print(f"QueryLens Analysis [{executor.backend}] — Grade {static.grade} ({static.score}/100)")
    print(f"Execution: {(plan.stats.actual_time_ms or 0):.2f} ms | "
          f"cost {plan.stats.total_cost:.2f} | findings {len(static.findings) + len(plan_findings)}")
    print("\nStatic findings:")
    print(format_findings(static.findings))
    print("\nPlan findings:")
    print(format_findings(plan_findings))
    print("\nRecommendations:")
    print(format_recommendations(recs))
    return 0


def cmd_explain(args: argparse.Namespace) -> int:
    cfg = make_config(args)
    with QueryExecutor(cfg) as executor:
        ensure_demo_ready(executor)
        plan = executor.explain(args.sql, analyze=not args.no_analyze)
        findings = PlanAnalyzer().analyze(plan, executor.table_stats())
    if args.format == "json":
        print(json.dumps({"plan": plan.to_dict(), "findings": [f.to_dict() for f in findings]}, indent=2, default=str))
    elif args.format == "svg":
        print(render_svg(plan.root))
    elif args.format == "mermaid":
        print(render_mermaid(plan.root))
    else:
        print("Execution plan:")
        print(render_ascii(plan.root))
        print("\nPlan statistics:")
        for k, v in plan.stats.to_dict().items():
            print(f"  {k:<24} {v}")
        print("\nPlan findings:")
        print(format_findings(findings))
    return 0


def cmd_compare(args: argparse.Namespace) -> int:
    cfg = make_config(args)
    with QueryExecutor(cfg) as executor:
        ensure_demo_ready(executor)
        comparator = QueryComparator(executor, runs=args.runs, warmup=args.warmup)
        result = comparator.compare(args.baseline, args.optimized, name=args.name or "Comparison")
    if args.format == "json":
        print(json.dumps(result.to_dict(), indent=2, default=str))
    elif args.format == "markdown":
        print(result.to_markdown())
    else:
        print(f"=== {result.name} ===")
        print(f"Baseline median : {result.baseline_median_ms:>8.3f} ms  (cost {result.baseline_cost:,.2f})")
        print(f"Optimized median: {result.optimized_median_ms:>8.3f} ms  (cost {result.optimized_cost:,.2f})")
        print(f"Speedup         : {result.speedup:>8.2f}x   ({result.time_saved_pct:+.1f}% time, "
              f"{result.cost_reduction_pct:+.1f}% cost)")
        print(f"Outputs match   : {result.outputs_match}")
        print(f"Verdict         : {result.verdict}")
    return 0


def cmd_suggest(args: argparse.Namespace) -> int:
    cfg = make_config(args)
    with QueryExecutor(cfg) as executor:
        ensure_demo_ready(executor)
        static, plan_findings, plan, recs = full_analysis(args.sql, executor)
    if args.format == "json":
        print(json.dumps([r.to_dict() for r in recs], indent=2, default=str))
    else:
        print(format_recommendations(recs))
    return 0


def cmd_samples(_args: argparse.Namespace) -> int:
    print("Sample queries:")
    for name, sql in SAMPLE_QUERIES.items():
        print(f"\n  # {name}\n  {sql}")
    print("\nOptimization pairs:")
    for pair in OPTIMIZATION_PAIRS:
        print(f"  - {pair['name'].strip()}: {pair['description']}")
    return 0


def cmd_demo(args: argparse.Namespace) -> int:
    cfg = make_config(args)
    results = []
    with QueryExecutor(cfg) as executor:
        ensure_demo_ready(executor)
        for name, sql in SAMPLE_QUERIES.items():
            static, plan_findings, plan, recs = full_analysis(sql, executor)
            results.append({
                "sample": name,
                "sql": sql,
                "grade": static.grade,
                "score": static.score,
                "elapsed_ms": round(plan.stats.actual_time_ms or 0, 3),
                "cost": round(plan.stats.total_cost, 2),
                "findings": [f.rule_id for f in static.findings + plan_findings],
                "recommendations": [r.title for r in recs],
            })
        comparisons = []
        comparator = QueryComparator(executor, runs=args.runs)
        for pair in OPTIMIZATION_PAIRS:
            comparison = comparator.compare(pair["baseline"], pair["optimized"], name=pair["name"].strip())
            comparisons.append(comparison.to_dict())
    payload = {"backend": cfg.backend, "analyses": results, "comparisons": comparisons}
    if args.format == "json":
        print(json.dumps(payload, indent=2, default=str))
        return 0
    print(f"QueryLens Demo Report [{cfg.backend}]\n")
    print("Sample query analysis:")
    for r in results:
        print(f"  {r['grade']:<2} ({r['score']:>3}/100) {r['sample']:<38} "
              f"{r['elapsed_ms']:>7.2f} ms  rules={','.join(r['findings'][:5])}")
    print("\nPerformance comparisons:")
    for c in comparisons:
        print(f"  {c['name']:<44} {c['baseline_median_ms']:>7.2f} ms -> "
              f"{c['optimized_median_ms']:>7.2f} ms  ({c['speedup']:.2f}x, {c['verdict']})")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="querylens", description="Intelligent SQL Query Analyzer & Optimizer")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init-demo", help="Create and seed the demo database")
    add_connection_args(p)
    p.add_argument("--force", action="store_true", help="Drop and reseed demo rows")
    p.set_defaults(func=cmd_init_demo)

    p = sub.add_parser("analyze", help="Analyze a SQL query")
    add_connection_args(p)
    p.add_argument("--sql", required=True)
    p.add_argument("--format", choices=["text", "json", "markdown"], default="text")
    p.set_defaults(func=cmd_analyze)

    p = sub.add_parser("explain", help="Show and analyze the execution plan")
    add_connection_args(p)
    p.add_argument("--sql", required=True)
    p.add_argument("--format", choices=["text", "json", "svg", "mermaid"], default="text")
    p.add_argument("--no-analyze", action="store_true", help="Skip actual execution (PostgreSQL only)")
    p.set_defaults(func=cmd_explain)

    p = sub.add_parser("compare", help="Compare baseline vs optimized SQL")
    add_connection_args(p)
    p.add_argument("--baseline", required=True)
    p.add_argument("--optimized", required=True)
    p.add_argument("--name", default="Comparison")
    p.add_argument("--runs", type=int, default=5)
    p.add_argument("--warmup", type=int, default=1)
    p.add_argument("--format", choices=["text", "json", "markdown"], default="text")
    p.set_defaults(func=cmd_compare)

    p = sub.add_parser("suggest", help="Show prioritized optimization recommendations")
    add_connection_args(p)
    p.add_argument("--sql", required=True)
    p.add_argument("--format", choices=["text", "json"], default="text")
    p.set_defaults(func=cmd_suggest)

    p = sub.add_parser("samples", help="List built-in sample queries")
    p.set_defaults(func=cmd_samples)

    p = sub.add_parser("demo", help="Run full analysis and comparisons on built-in samples")
    add_connection_args(p)
    p.add_argument("--runs", type=int, default=3)
    p.add_argument("--format", choices=["text", "json"], default="text")
    p.set_defaults(func=cmd_demo)
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except Exception as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
