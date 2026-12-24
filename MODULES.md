# QueryLens — Module Guide

This document explains every important module, its responsibilities, key classes/functions, and how data moves through the system.

## 1. `querylens/config.py`

| Symbol | Responsibility |
| --- | --- |
| `DatabaseConfig` | Backend (`sqlite` / `postgres`), DSN, SQLite path, sqlglot dialect, statement timeout, max result rows. Infers dialect from backend; `from_env()` reads `QUERYLENS_*` variables. |
| `AnalysisConfig` | Tunable thresholds: sequential-scan row minimum, slow-query ms, OFFSET threshold, IN-list size, nested-loop row product, estimate-mismatch factor, max findings. |

Configuration is injected into the executor and analyzers, so thresholds can be tightened in production without editing rule logic.

## 2. `querylens/models.py`

Shared, backend-agnostic data contracts:

- `Finding` — a single issue with `rule_id`, `category`, `severity`, `title`, `description`, `recommendation`, `source` (`static`/`plan`), `location`, `snippet`, `confidence`, `estimated_impact`, `tags`, `metadata`; `severity_rank` enables sorting.
- `QueryResult` — `columns`, `rows`, `elapsed_ms`, `truncated`.
- `Recommendation` — grouped action with `priority`, `estimated_impact`, `effort`, `suggested_sql`, `suggested_ddl`.

Using plain dataclasses with `to_dict()` keeps JSON export and Streamlit rendering trivial.

## 3. `querylens/parser.py`

`QueryParser.parse(sql)` calls `sqlglot.parse(sql, read=dialect)` and walks the AST to produce `ParsedQuery`:

- `_collect_tables`: table names and alias → qualified table map (also used to resolve which table a column belongs to).
- `_collect_selects`: projections, `SELECT *`, `GROUP BY`, `ORDER BY`, `LIMIT`, `OFFSET` (reads `Limit.expression` / `Offset.expression` in sqlglot 30+).
- `_collect_joins`: join kind, right-hand relation, `ON` condition, implicit comma joins.
- `_collect_predicates`: flattens `AND` trees into `PredicateInfo` with kind (`WHERE`, `HAVING`, `JOIN ON`), column, and top-level function name.
- `_collect_ctes` / `_collect_structural_flags`: CTE names, `DISTINCT`, `UNION`/`UNION ALL`, subquery count, nesting depth, and correlated subquery detection (an inner subquery referencing an outer alias).
- `fingerprint()`: replaces literals with placeholders, normalizes whitespace/case, and returns a 16-char SHA256 prefix — used to group equivalent query shapes.
- `complexity_score`: weighted sum of tables, joins, predicates, subqueries, CTEs, and set operations.

`QueryParseError` gives callers a clean error boundary.

## 4. `querylens/analyzer.py`

`QueryAnalyzer.analyze(parsed, index_metadata, table_stats)` runs 17 independent rule methods, each returning zero or more `Finding` objects. Rules fall into five families:

1. **Projection** — `QL001` (`SELECT *`), `QL012` (`DISTINCT`), `QL014` (`UNION`).
2. **Filtering / sargability** — `QL002` (no WHERE), `QL003` (leading `%`), `QL004` (function on column), `QL005` (OR across columns), `QL015` (`NOT IN` NULL hazard), `QL017` (arithmetic on column).
3. **Joins & subqueries** — `QL008` (cartesian/missing ON), `QL006` (correlated subquery), `QL013` (deep nesting), `QL007` (large IN list).
4. **Indexing** — `QL009` resolves `(table, column)` pairs from predicates using alias maps and checks `index_metadata` for a matching leading index column; only fires on tables with enough rows.
5. **Pagination / sorting** — `QL010` (large OFFSET), `QL011` (ORDER BY without LIMIT).

`AnalysisResult.score` sums severity weights (CRITICAL 25 … INFO 1, capped at 100) and maps to a letter grade A–D.

## 5. `querylens/database.py`

`QueryExecutor` is the single data-access layer with two adapters behind one interface:

- `ensure_read_only(sql, dialect)` parses with sqlglot and allows only a single `Select` / `Union` / `Subquery` body; rejects writes, `PRAGMA`, utility commands, and multi-statement strings.
- `execute(sql, fetch=True)` measures wall-clock ms, caps rows at `max_result_rows`, and reports truncation.
- `explain(sql, analyze=True)`:
  - **PostgreSQL**: `EXPLAIN (FORMAT JSON, ANALYZE true, BUFFERS true, TIMING true)` → `parse_postgres_json_plan`.
  - **SQLite**: `EXPLAIN QUERY PLAN` + `EXPLAIN` opcode count + timed execution → `parse_sqlite_plan`.
- `index_metadata()`: `pg_indexes` definition parsing on PostgreSQL; `PRAGMA index_list` + `PRAGMA index_info` on SQLite.
- `table_stats()` / `column_metadata()`: row counts and column lists for schema-aware rewrites.
- `initialize_demo(force=False)`: creates `customers`, `products`, `orders`, `order_items`, `payments` and seeds deterministic rows (`generate_demo_rows`, `random.Random(42)`), then runs `ANALYZE`. Indexes are intentionally sparse to make index recommendations meaningful.

`_cursor()` wraps both `psycopg` and `sqlite3` cursors in one context manager.

## 6. `querylens/explain.py`

- `PlanNode` — normalized operator node (`node_type`, `relation`, `index`, `condition`, estimated cost/rows, actual rows/time, children) with `walk()`, `label()`, classification properties (`is_scan`, `is_index_scan`, `is_sequential_scan`, `is_sort`), and `to_dict()`.
- `PlanStats` — aggregates total cost, measured time, row count, scan/index/join/sort counts, spill flags, node count, and worst cardinality estimate error.
- `parse_postgres_json_plan` — recursively converts PostgreSQL JSON plans, including `Execution Time` and `Buffers`/spill hints in `extra`.
- `parse_sqlite_plan` — builds the parent/child tree from `EXPLAIN QUERY PLAN` `(id, parent, notused, detail)` rows, synthesizing a `QUERY PLAN` root for parent 0 and parsing `SCAN`/`SEARCH ... USING INDEX ... (cond)` lines.
- Renderers: `render_ascii` (indented tree), `render_mermaid` (flowchart TD, sequential scans in rhombus nodes), `render_svg` (self-contained layered box-and-arrow SVG with color coding: red sequential scan, blue index scan, purple sort, green join).
- `PlanAnalyzer.analyze(plan, table_stats)` emits `PLAN001`–`PLAN006` for sequential scans on large tables, big/sorting-spill operations, high row-product nested loops, >10x estimate mismatches, disk spills, and measured latency above threshold.

## 7. `querylens/recommender.py`

`RecommendationEngine.build(parsed, findings, plan)` groups findings by theme (e.g., `indexing`, `sargability`, `pagination`), removes duplicate advice, sorts by impact/priority, and enriches groups with:

- `suggested_sql` — explicit projection using `column_metadata`, keyset pagination template, decorrelated JOIN template, `NOT EXISTS` template.
- `suggested_ddl` — `CREATE INDEX CONCURRENTLY IF NOT EXISTS ...` for PostgreSQL (plain `CREATE INDEX` for SQLite), plus `pg_trgm` GIN index DDL for leading-wildcard `LIKE`.

## 8. `querylens/comparator.py`

`QueryComparator.compare(baseline_sql, optimized_sql, name)`:

1. Guards both statements read-only and runs `warmup` executions.
2. Times both with `runs` repetitions and takes the **median** (robust against OS jitter).
3. Collects `EXPLAIN ANALYZE` plans for both to compare planner costs and scan counts.
4. Optionally executes both with an expanded row cap and computes sorted-row SHA256 digests to verify **result-set equivalence** (`outputs_match`).
5. Produces `ComparisonResult` with speedup, % time saved, % cost reduction, verdict, and human-readable `to_markdown()`.

## 9. `querylens/sample_queries.py`

Curated `SAMPLE_QUERIES` (9 anti-pattern showcases) and `OPTIMIZATION_PAIRS` (4 semantically equivalent baseline/optimized pairs covering sargable date ranges, correlated subqueries, keyset pagination, and correlated EXISTS → set-based JOIN, each with production DDL suggestions).

## 10. `querylens/cli.py` and `querylens/dashboard.py`

- CLI subcommands: `init-demo`, `analyze`, `explain`, `compare`, `suggest`, `samples`, `demo`; supports `--format text|json|markdown|svg|mermaid`, `--backend`, `--dsn`, `--sqlite-path`, `--runs`.
- Streamlit dashboard auto-initializes the demo DB, renders findings/plan SVG/recommendations/comparison charts, and exports a full JSON report. Both entry points reuse the exact same core modules.

---

## End-to-end data flow

```text
SQL text
  │
  ├─► QueryParser ──► ParsedQuery ──► QueryAnalyzer ──► static Findings ──┐
  │                                                                        │
  └─► QueryExecutor.explain ──► ExecutionPlan ──► PlanAnalyzer ──► plan Findings
                                      │                                    │
                                      └──────────────► RecommendationEngine ◄┘
                                                              │
                                                      Recommendations
                              (baseline, optimized) ──► QueryComparator ──► ComparisonResult
```
