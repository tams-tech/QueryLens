# QueryLens

**Intelligent SQL Query Analyzer & Optimizer** — parse SQL, detect inefficient patterns, visualize execution plans, compare before/after performance, and get prioritized optimization recommendations.

Built with Python, PostgreSQL (with a zero-setup SQLite demo fallback), `sqlglot`, and Streamlit.

---

## Features

| # | Feature | Implementation |
| --- | --- | --- |
| 1 | SQL query analysis | Dialect-aware AST parsing (`sqlglot`), fingerprinting, structure & complexity scoring (grade A–D) |
| 2 | Inefficient query pattern detection | 17 static rules (`QL001`–`QL017`) + 6 execution-plan rules (`PLAN001`–`PLAN006`) |
| 3 | Execution-plan visualization | PostgreSQL `EXPLAIN (FORMAT JSON, ANALYZE, BUFFERS)` and SQLite `EXPLAIN QUERY PLAN`; ASCII, Mermaid, and self-contained SVG tree renderers |
| 4 | Query performance comparison | Warmed median timings over N runs, planner cost delta, speedup factor, and result-equivalence verification |
| 5 | Optimization recommendations | Grouped, prioritized fixes with generated SQL rewrites and index DDL (`CREATE INDEX CONCURRENTLY` for PostgreSQL) |

Safety: only single read-only `SELECT` / `WITH` statements are executed; PostgreSQL sessions enforce `statement_timeout` and results are capped.

---

## Architecture

```mermaid
flowchart LR
    U[SQL input / Streamlit UI] --> P[parser.py<br/>sqlglot AST + fingerprint]
    P --> A[analyzer.py<br/>17 static rules]
    D[(PostgreSQL / SQLite)] --> E[database.py<br/>read-only executor + index catalog]
    E --> X[explain.py<br/>plan tree + stats + SVG/Mermaid]
    X --> PA[PlanAnalyzer<br/>6 plan rules]
    A --> R[recommender.py<br/>prioritized fixes + rewrites + DDL]
    PA --> R
    E --> C[comparator.py<br/>baseline vs optimized]
    X --> C
    R --> UI[CLI / Streamlit dashboard / JSON report]
    C --> UI
```

Data flow: `raw SQL → ParsedQuery → (static Findings + ExecutionPlan → plan Findings) → Recommendations`; independently, `QueryComparator` measures baseline vs. optimized queries and verifies result-set equivalence.

---

## Folder structure

```text
QueryLens/
├── README.md
├── requirements.txt
├── .env.example
├── sql/
│   └── demo_schema.sql               # PostgreSQL-compatible DDL
├── querylens/
│   ├── __init__.py
│   ├── config.py                     # DatabaseConfig, AnalysisConfig
│   ├── models.py                     # Finding, QueryResult, Recommendation
│   ├── parser.py                     # QueryParser, ParsedQuery, QueryParseError
│   ├── analyzer.py                   # QueryAnalyzer, AnalysisResult (QL001–QL017)
│   ├── database.py                   # QueryExecutor (Postgres + SQLite), demo seeding
│   ├── explain.py                    # PlanNode, PlanStats, parsers, SVG/Mermaid/ASCII, PlanAnalyzer
│   ├── recommender.py                # RecommendationEngine (SQL rewrites + index DDL)
│   ├── comparator.py                 # QueryComparator, ComparisonResult
│   ├── sample_queries.py             # Showcase queries + equivalent optimization pairs
│   ├── cli.py                        # argparse CLI
│   └── dashboard.py                  # Streamlit app
├── tests/
│   ├── conftest.py
│   ├── test_parser.py
│   ├── test_analyzer.py
│   ├── test_explain.py
│   ├── test_database.py
│   └── test_comparator.py
└── docs/
    ├── MODULES.md
    └── RESUME_AND_INTERVIEW.md
```

---

## Installation

Requires Python 3.10+ (verified on Python 3.14).

```powershell
cd QueryLens
python -m venv .venv
.\.venv\Scripts\Activate.ps1        # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
```

### Option A — Zero-setup demo (SQLite, default)

```powershell
python -m querylens.cli init-demo
python -m querylens.cli demo
```

This seeds 1,200 customers, 120 products, 4,000 orders, ~10,000 order items, and 3,600 payments into `data/querylens_demo.sqlite3` with realistic sparse indexes.

### Option B — PostgreSQL

```powershell
# 1. Create the database (example using local PostgreSQL)
createdb -U postgres querylens_demo

# 2. Point QueryLens at it
$env:QUERYLENS_BACKEND = "postgres"
$env:QUERYLENS_DB_DSN  = "postgresql://postgres:postgres@localhost:5432/querylens_demo"

# 3. Create schema and seed data
python -m querylens.cli init-demo --backend postgres --dsn $env:QUERYLENS_DB_DSN
python -m querylens.cli demo --backend postgres --dsn $env:QUERYLENS_DB_DSN
```

PostgreSQL uses real `EXPLAIN (FORMAT JSON, ANALYZE, BUFFERS)` costs, `pg_indexes` introspection, and `ANALYZE` statistics; SQLite provides the same interface with `EXPLAIN QUERY PLAN` and opcode-based cost proxies.

---

## Usage

### CLI

```powershell
# Analyze a query (text / markdown / json)
python -m querylens.cli analyze --sql "SELECT * FROM orders WHERE DATE(order_date) = '2024-03-15'"
python -m querylens.cli analyze --sql "SELECT * FROM orders" --format markdown

# Visualize an execution plan
python -m querylens.cli explain --sql "SELECT * FROM orders WHERE customer_id = 42" --format text
python -m querylens.cli explain --sql "SELECT * FROM orders WHERE customer_id = 42" --format svg > plan.svg
python -m querylens.cli explain --sql "SELECT * FROM orders" --format mermaid

# Compare baseline vs optimized SQL
python -m querylens.cli compare `
  --baseline "SELECT * FROM orders WHERE DATE(order_date) = '2024-03-15'" `
  --optimized "SELECT order_id, customer_id, total_amount FROM orders WHERE order_date >= '2024-03-15' AND order_date < '2024-03-16' LIMIT 100"

# Show only recommendations, list samples, or run the full demo
python -m querylens.cli suggest --sql "SELECT * FROM customers WHERE email LIKE '%@example.org'"
python -m querylens.cli samples
python -m querylens.cli demo --format json
```

### Streamlit dashboard

```powershell
streamlit run querylens/dashboard.py
```

Tabs: **SQL Analysis** (grade, score, findings, parsed AST), **Execution Plan** (SVG tree, stats, plan findings), **Recommendations** (SQL/DDL snippets), **Performance Comparison** (before/after timings, plan trees, equivalence check), **Export** (JSON download).

---

## Sample output

```text
QueryLens Demo Report [sqlite]

Sample query analysis:
  A  (  8/100) Full-table product dump (SELECT *)        2.08 ms  rules=QL001
  B  ( 23/100) Non-sargable date filter                  1.40 ms  rules=QL004,QL011,PLAN001
  B  ( 15/100) Leading wildcard search                   0.41 ms  rules=QL003,PLAN001
  B  ( 30/100) Correlated revenue subquery              12.61 ms  rules=QL006,QL009,PLAN005,PLAN002
  B  ( 30/100) Deep OFFSET pagination                    0.48 ms  rules=QL002,QL010,PLAN001
  C  ( 46/100) Function-wrapped filter + OR              0.37 ms  rules=QL004,QL009,QL001,QL005,PLAN001
  B  ( 31/100) Unindexed join + wildcard                 5.34 ms  rules=QL009,QL001,QL011,PLAN005,PLAN002
  B  ( 23/100) NOT IN anti-join                          2.69 ms  rules=QL009,QL015,PLAN001
  B  ( 15/100) Correlated EXISTS filter                  7.19 ms  rules=QL009

Performance comparisons:
  Sargable date range + explicit projection       1.14 ms ->    0.34 ms  (3.31x, Significant improvement)
  Correlated revenue subquery -> grouped JOIN    10.34 ms ->    5.52 ms  (1.87x, Significant improvement)
  OFFSET -> keyset pagination                     0.46 ms ->    0.29 ms  (1.55x, Significant improvement)
  Correlated EXISTS -> set-based JOIN             6.08 ms ->    0.25 ms  (24.40x, Significant improvement)
```

Timings vary by machine; comparison pairs are verified for result-set equivalence before reporting a speedup.

---

## Rule catalog

**Static rules:** `QL001` SELECT *, `QL002` unfiltered scan, `QL003` leading-wildcard LIKE, `QL004` function on column, `QL005` non-sargable OR, `QL006` correlated subquery, `QL007` large IN list, `QL008` cartesian join, `QL009` missing leading index, `QL010` large OFFSET, `QL011` ORDER BY without LIMIT, `QL012` DISTINCT, `QL013` deep nesting, `QL014` UNION vs UNION ALL, `QL015` NOT IN null hazard, `QL017` arithmetic in WHERE.

**Plan rules:** `PLAN001` sequential scan, `PLAN002` large/on-disk sort, `PLAN003` high row-product nested loop, `PLAN004` cardinality estimate mismatch, `PLAN005` disk spill, `PLAN006` high measured latency.

---

## Testing

```powershell
python -m pytest -q
```

34 tests cover parsing, all rule families, plan parsing/rendering for both backends, read-only guards, metadata introspection, equivalence checking, CLI flows, and a Streamlit dashboard smoke test.

## Roadmap coverage

| Phase | Delivered |
| --- | --- |
| 1 — Environment and database setup | `config.py`, `database.py`, `sql/demo_schema.sql`, seeded demo |
| 2 — SQL parser | `parser.py` (sqlglot AST, fingerprint, structure extraction) |
| 3 — Query analysis engine | `analyzer.py`, `recommender.py` |
| 4 — Execution-plan comparison | `explain.py`, `comparator.py`, SVG/Mermaid/ASCII renderers |
| 5 — Dashboard | `dashboard.py` + `cli.py` |
| 6 — Testing and documentation | `tests/`, `docs/MODULES.md`, `docs/RESUME_AND_INTERVIEW.md`, this README |

See [docs/MODULES.md](docs/MODULES.md) for a module-by-module explanation and [docs/RESUME_AND_INTERVIEW.md](docs/RESUME_AND_INTERVIEW.md) for resume bullets and technical interview Q&A.
