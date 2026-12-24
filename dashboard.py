"""Streamlit dashboard for QueryLens.

Run with:
    streamlit run querylens/dashboard.py
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import streamlit as st

# Streamlit executes dashboard.py as a top-level script, so bootstrap the
# package context to allow relative imports from the same core modules as the CLI.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "querylens"

from .analyzer import QueryAnalyzer
from .comparator import QueryComparator
from .config import AnalysisConfig, DatabaseConfig
from .database import QueryExecutor
from .explain import PlanAnalyzer, render_ascii, render_svg
from .parser import QueryParser
from .recommender import RecommendationEngine
from .sample_queries import OPTIMIZATION_PAIRS, SAMPLE_QUERIES

st.set_page_config(page_title="QueryLens", page_icon="🔍", layout="wide")
st.title("🔍 QueryLens — SQL Query Analyzer & Optimizer")
st.caption("Static anti-pattern detection • Execution-plan visualization • Measured performance comparison")


@st.cache_resource(show_spinner=False)
def get_executor(backend: str, dsn: str, sqlite_path: str) -> QueryExecutor:
    cfg = DatabaseConfig(backend=backend, dsn=dsn, sqlite_path=Path(sqlite_path))
    executor = QueryExecutor(cfg).connect()
    stats = executor.table_stats()
    if "customers" not in stats or stats.get("customers", 0) == 0:
        executor.initialize_demo()
    return executor


with st.sidebar:
    st.header("Connection")
    backend = st.selectbox("Backend", ["sqlite", "postgres"], help="SQLite is the zero-setup demo mode")
    dsn = st.text_input(
        "PostgreSQL DSN",
        value="postgresql://postgres:postgres@localhost:5432/querylens_demo",
        disabled=backend != "postgres",
    )
    sqlite_path = st.text_input("SQLite path", value=str(DatabaseConfig().sqlite_path), disabled=backend != "sqlite")
    threshold_ms = st.number_input("Slow query threshold (ms)", min_value=1, value=100)
    if st.button("Re-seed demo data", disabled=backend != "sqlite"):
        get_executor(backend, dsn, sqlite_path).initialize_demo(force=True)
        st.cache_resource.clear()
        st.rerun()

    st.divider()
    st.header("Sample queries")
    sample_name = st.selectbox("Load a sample", ["-- custom SQL --"] + list(SAMPLE_QUERIES))
    st.caption("Select a sample to populate the SQL editor below.")

try:
    executor = get_executor(backend, dsn, sqlite_path)
except Exception as exc:
    st.error(f"Could not connect to {backend}: {exc}")
    st.info("Try the SQLite demo backend, or start PostgreSQL and run `python -m querylens.cli init-demo --backend postgres`.")
    st.stop()

analysis_cfg = AnalysisConfig(expensive_query_ms=float(threshold_ms))
default_sql = SAMPLE_QUERIES[sample_name] if sample_name in SAMPLE_QUERIES else SAMPLE_QUERIES["Non-sargable date filter"]
sql = st.text_area("SQL query (read-only SELECT / WITH)", value=default_sql, height=150, key="sql_editor")

if st.button("Analyze query", type="primary") and sql.strip():
    try:
        parsed = QueryParser(executor.config.dialect or executor.backend).parse(sql)
        index_meta = executor.index_metadata()
        table_stats = executor.table_stats()
        columns = executor.column_metadata()
        static = QueryAnalyzer(analysis_cfg).analyze(parsed, index_meta, table_stats)
        plan = executor.explain(sql, analyze=True)
        plan_findings = PlanAnalyzer(analysis_cfg).analyze(plan, table_stats)
        findings = static.findings + plan_findings
        recommendations = RecommendationEngine(executor.backend, columns).build(parsed, findings, plan)

        st.session_state["analysis"] = {
            "static": static,
            "plan": plan,
            "plan_findings": plan_findings,
            "findings": findings,
            "recommendations": recommendations,
            "sql": sql,
        }
        st.session_state["comparison"] = None
    except Exception as exc:
        st.error(f"Analysis failed: {exc}")

state = st.session_state.get("analysis")
tabs = st.tabs(["SQL Analysis", "Execution Plan", "Recommendations", "Performance Comparison", "Export"])

with tabs[0]:
    if not state:
        st.info("Enter a query and click **Analyze query** to get started.")
    else:
        static = state["static"]
        plan = state["plan"]
        c1, c2, c3, c4, c5 = st.columns(5)
        c1.metric("Health grade", static.grade)
        c2.metric("Inefficiency score", f"{static.score}/100")
        c3.metric("Execution time", f"{plan.stats.actual_time_ms or 0:.2f} ms")
        c4.metric("Planner cost", f"{plan.stats.total_cost:.2f}")
        c5.metric("Findings", len(state["findings"]))

        st.subheader("Detected issues")
        if state["findings"]:
            import pandas as pd

            rows = [
                {
                    "Rule": f.rule_id,
                    "Severity": f.severity,
                    "Source": f.source,
                    "Category": f.category,
                    "Title": f.title,
                    "Impact": f.estimated_impact,
                }
                for f in state["findings"]
            ]
            st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
            for f in state["findings"]:
                with st.expander(f"[{f.rule_id}] {f.severity} — {f.title}"):
                    st.write(f.description)
                    st.success(f"**Fix:** {f.recommendation}")
                    if f.snippet:
                        st.code(f.snippet, language="sql")
        else:
            st.success("No anti-patterns detected.")

        with st.expander("Parsed query structure"):
            st.json(static.parsed.to_dict())

with tabs[1]:
    if not state:
        st.info("Analyze a query to see its execution plan.")
    else:
        plan = state["plan"]
        s = plan.stats
        c1, c2, c3, c4, c5 = st.columns(5)
        c1.metric("Nodes", s.node_count)
        c2.metric("Sequential scans", s.sequential_scan_count)
        c3.metric("Index scans", s.index_scan_count)
        c4.metric("Sorts / spills", f"{s.sort_count} / {s.spill_nodes}")
        c5.metric("Max estimate error", f"{s.max_estimate_error:.1f}x")
        st.subheader("Plan tree")
        st.html(f'<div style="overflow-x:auto">{render_svg(plan.root)}</div>')
        with st.expander("Text plan"):
            st.code(render_ascii(plan.root))
        st.subheader("Plan findings")
        if state["plan_findings"]:
            for f in state["plan_findings"]:
                st.warning(f"**[{f.rule_id}] {f.title}** — {f.recommendation}")
        else:
            st.success("No plan-level issues detected.")

with tabs[2]:
    if not state:
        st.info("Analyze a query to see optimization recommendations.")
    else:
        for rec in state["recommendations"]:
            with st.expander(f"{rec.priority}. {rec.title}  ·  {rec.estimated_impact} impact", expanded=rec.priority == 1):
                st.write(rec.detail)
                st.caption(f"Category: {rec.category} | Effort: {rec.effort} | Rules: {', '.join(rec.rule_ids)}")
                if rec.suggested_sql:
                    st.code(rec.suggested_sql, language="sql")
                if rec.suggested_ddl:
                    st.code(rec.suggested_ddl, language="sql")

with tabs[3]:
    st.subheader("Before / After performance comparison")
    pair_names = ["-- custom SQL --"] + [p["name"].strip() for p in OPTIMIZATION_PAIRS]
    chosen_pair = st.selectbox("Optimization scenario", pair_names)
    pair = next((p for p in OPTIMIZATION_PAIRS if p["name"].strip() == chosen_pair), None)
    baseline = st.text_area(
        "Baseline SQL",
        value=pair["baseline"] if pair else (state["sql"] if state else ""),
        height=120,
    )
    optimized = st.text_area("Optimized SQL", value=pair["optimized"] if pair else "", height=120)
    runs = st.slider("Measurement runs", 1, 15, 5)
    if pair and pair.get("suggested_ddl"):
        st.caption("Suggested index for production:")
        st.code(pair["suggested_ddl"], language="sql")
    if st.button("Run comparison", type="primary") and baseline.strip() and optimized.strip():
        try:
            comparator = QueryComparator(executor, runs=runs)
            result = comparator.compare(baseline, optimized, name=chosen_pair)
            st.session_state["comparison"] = result
        except Exception as exc:
            st.error(f"Comparison failed: {exc}")
    comparison = st.session_state.get("comparison")
    if comparison:
        m1, m2, m3, m4 = st.columns(4)
        m1.metric("Baseline median", f"{comparison.baseline_median_ms:.2f} ms")
        m2.metric("Optimized median", f"{comparison.optimized_median_ms:.2f} ms")
        m3.metric("Speedup", f"{comparison.speedup:.2f}x")
        m4.metric("Cost reduction", f"{comparison.cost_reduction_pct:.1f}%")
        st.info(comparison.verdict)
        if comparison.outputs_match is False:
            st.warning("Result sets differ — check semantic equivalence.")
        import pandas as pd

        chart_data = pd.DataFrame(
            {
                "Baseline": comparison.baseline_timings_ms,
                "Optimized": comparison.optimized_timings_ms,
            }
        )
        st.bar_chart(chart_data)
        col1, col2 = st.columns(2)
        with col1:
            st.caption("Baseline plan")
            st.html(f'<div style="overflow-x:auto">{render_svg(comparison.baseline_plan.root)}</div>')
        with col2:
            st.caption("Optimized plan")
            st.html(f'<div style="overflow-x:auto">{render_svg(comparison.optimized_plan.root)}</div>')

with tabs[4]:
    export_payload = {
        "backend": executor.backend,
        "analysis": (
            {
                "grade": state["static"].grade,
                "score": state["static"].score,
                "structure": state["static"].parsed.to_dict(),
                "plan": state["plan"].to_dict(),
                "findings": [f.to_dict() for f in state["findings"]],
                "recommendations": [r.to_dict() for r in state["recommendations"]],
            }
            if state
            else None
        ),
        "comparison": (
            st.session_state["comparison"].to_dict() if st.session_state.get("comparison") else None
        ),
    }
    st.download_button(
        "Download report (JSON)",
        data=json.dumps(export_payload, indent=2, default=str),
        file_name="querylens_report.json",
        mime="application/json",
    )
    st.json(export_payload)

st.caption("QueryLens executes read-only SELECT / WITH statements only.")
