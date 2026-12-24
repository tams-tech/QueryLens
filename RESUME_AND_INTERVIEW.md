# QueryLens — Resume Description & Technical Interview Q&A

## Resume-ready project description

**QueryLens — Intelligent SQL Query Analyzer & Optimizer** | Python, PostgreSQL, sqlglot, Streamlit

- Built an AST-based SQL analysis engine using `sqlglot` that parses dialect-specific queries, extracts joins, predicates, CTEs, and correlation, and generates a normalized 16-character fingerprint for query-shape grouping.
- Implemented 17 static anti-pattern rules (`SELECT *`, non-sargable predicates, leading-wildcard `LIKE`, cartesian joins, correlated subqueries, missing leading index columns, large `OFFSET`, `NOT IN` NULL hazards) plus 6 execution-plan rules, scoring queries 0–100 with A–D grades.
- Developed a dual-backend `EXPLAIN` pipeline for PostgreSQL (`EXPLAIN FORMAT JSON, ANALYZE, BUFFERS`) and SQLite (`EXPLAIN QUERY PLAN`), normalizing both into a common plan tree with cost/row/time statistics and ASCII, Mermaid, and self-contained SVG renderers.
- Built a benchmark comparator that runs warmed median timings, compares planner costs, and verifies result-set equivalence via sorted-row SHA256 digests before reporting speedups (20x+ on bundled benchmarks).
- Generated prioritized recommendations with concrete SQL rewrites and index DDL (`CREATE INDEX CONCURRENTLY`, `pg_trgm` GIN), delivered through a read-only CLI and Streamlit dashboard; backed by 34 pytest cases.

**Short version (one line for a skills section):** Built QueryLens, a Python/PostgreSQL SQL analyzer that parses SQL ASTs, detects 23 static and plan anti-patterns, visualizes execution plans, verifies equivalent-query speedups, and generates index/rewrite recommendations via CLI and Streamlit.

---

## Technical interview Q&A

### Q1. Why did you use `sqlglot` instead of regexes or a database-specific parser?
**A:** Regexes cannot distinguish a `DATE(order_date)` inside a `WHERE` clause from the same text in a string literal, alias, or comment, and they break on nested subqueries. `sqlglot` gives a proper AST for 20+ dialects from a single interface, so I can walk `exp.Select`, `exp.Join`, `exp.Predicate`, and `exp.Subquery` nodes, resolve table aliases, and detect correlated references by checking whether an inner subquery references an outer alias. Dialect-awareness matters because PostgreSQL and SQLite differ in date functions, quoting, and `EXPLAIN` output.

### Q2. What makes a predicate "sargable", and why does `WHERE DATE(order_date) = '2024-03-15'` hurt performance?
**A:** Sargable means "search argument able" — the predicate can be evaluated directly against indexed column values so the planner can perform an index seek. Wrapping `order_date` in `DATE()` forces the database to evaluate the function for every row before comparing, which prevents use of a plain B-tree index on `order_date` and usually forces a sequential scan. Rewriting it as a half-open range `order_date >= '2024-03-15' AND order_date < '2024-03-16'` preserves semantics while allowing an index range scan. QueryLens flags this as `QL004` and suggests the rewrite.

### Q3. How do you decide when to recommend an index?
**A:** I resolve every column referenced in `WHERE` / `JOIN ON` predicates back to its base table using the parser's alias map, then check `index_metadata()` (`pg_indexes` on PostgreSQL, `PRAGMA index_list`/`index_info` on SQLite) for an index whose **leading** column matches. Only the leading column matters for a standard B-tree equality/range seek. I also consult `table_stats()` so small tables (under the configured row threshold) don't trigger noisy index advice. For PostgreSQL the generated DDL uses `CREATE INDEX CONCURRENTLY IF NOT EXISTS` to avoid blocking writes; for leading-wildcard `LIKE`, I suggest a `pg_trgm` GIN index instead of a B-tree.

### Q4. How does your execution-plan visualization work for two very different backends?
**A:** Both outputs are normalized into the same `PlanNode` / `PlanStats` dataclasses. PostgreSQL returns nested JSON from `EXPLAIN (FORMAT JSON, ANALYZE true, BUFFERS true)`, so I recurse over `Plan` and `Plans`, reading `Node Type`, `Relation Name`, `Index Name`, `Total Cost`, `Plan Rows`, `Actual Rows`, `Actual Total Time`, and `Execution Time`. SQLite returns flat rows `(id, parent, notused, detail)` from `EXPLAIN QUERY PLAN`; I rebuild the parent-child tree (synthesizing a root for parent id 0), parse `SCAN`/`SEARCH ... USING INDEX` detail text, and combine it with a timed execution plus `EXPLAIN` opcode count as a cost proxy. Once normalized, one renderer produces ASCII, Mermaid, or layered SVG, and one `PlanAnalyzer` applies the same six rules to either backend.

### Q5. How do you ensure a "before vs after" comparison is fair and correct?
**A:** Three safeguards: (1) `ensure_read_only()` rejects all non-`SELECT`/`WITH` statements and multi-statement strings, plus PostgreSQL enforces `statement_timeout`; (2) each query gets warmup runs followed by N measured runs and we take the **median** elapsed time to reduce OS/GC jitter, alongside planner cost deltas; (3) we execute both queries with an expanded result cap and compare SHA256 digests of their sorted rows (`outputs_match`) so a faster query that returns different data is never reported as an optimization. Comparisons are only labeled an improvement when equivalence holds.

### Q6. What is a correlated subquery, and how do you rewrite it?
**A:** A correlated subquery references columns from the outer query, so conceptually it may be re-evaluated for each outer row (e.g., `SELECT c.id, (SELECT SUM(o.total) FROM orders o WHERE o.customer_id = c.id) FROM customers c`). Rewriting it as a `LEFT JOIN` to a grouped aggregate (`SELECT c.id, SUM(o.total) FROM customers c LEFT JOIN orders o ON ... GROUP BY c.id`) lets the database use hash/merge joins and scan the fact table once. For `WHERE EXISTS` patterns, a semi-join or `IN (SELECT ...)` often performs better. QueryLens detects correlation during AST walking (`QL006`) and provides grouped-JOIN and `NOT EXISTS` rewrite templates.

### Q7. What is the difference between `OFFSET` pagination and keyset pagination?
**A:** `OFFSET 5000 LIMIT 20` makes the database generate and discard the first 5,000 rows, so cost grows linearly with page depth and can drift if rows are inserted concurrently. Keyset pagination uses a deterministic ordering and a seek predicate on the last seen key — e.g., `WHERE order_date > :last_date AND order_id > :last_id ORDER BY order_date, order_id LIMIT 20` — which an index can jump straight to, giving near-constant cost per page. QueryLens flags large offsets (`QL010`) and generates a keyset template.

### Q8. How do you prevent the analyzer from executing dangerous SQL?
**A:** `ensure_read_only()` parses the SQL with `sqlglot` and requires exactly one top-level expression whose body is a `Select`, `Union`, or `Subquery`. That rejects `INSERT`, `UPDATE`, `DELETE`, `DROP`, `COPY`, `PRAGMA`, utility commands, and stacked statements like `SELECT 1; DROP TABLE ...`. Results are capped with a `LIMIT`-like fetch guard (with truncation flagged), and PostgreSQL connections set `statement_timeout` plus a read-only transaction. The demo database is a local SQLite file separate from any production data.

### Q9. Why is `NOT IN` with a nullable subquery column dangerous?
**A:** SQL three-valued logic: `x NOT IN (1, NULL)` evaluates to `UNKNOWN` for every `x`, so the query returns zero rows rather than the expected ones. `NOT EXISTS` (or `LEFT JOIN ... IS NULL`) is null-safe and often uses an anti-join plan. QueryLens flags this as `QL015` and suggests `NOT EXISTS`.

### Q10. How would you extend QueryLens to production workloads?
**A:** I'd add (1) ingestion of real `pg_stat_statements` / slow-query logs to analyze actual high-total-time queries instead of only user-pasted SQL; (2) historical plan storage and regression alerts using plan hashes; (3) a permissioned connection profile with secrets management and read-only roles; (4) ASGI service endpoints for CI checks that fail builds when new queries exceed a grade threshold; (5) dialect-specific cost models calibrated per environment, plus tenant-aware sampling so EXPLAIN ANALYZE on production never executes unbounded writes or expensive queries without guardrails.

### Q11. What do the quality score and grade mean?
**A:** Each finding carries a severity weight (CRITICAL 25, HIGH 15, MEDIUM 8, LOW 4, INFO 1), summed and capped at 100 to form a penalty score. The letter grade is A (0–14), B (15–34), C (35–59), D (60+) so a clean indexed query gets A/0 and a cartesian product with `SELECT *` and a leading wildcard gets D. Static and plan findings are merged by rule ID and de-duplicated so the same issue isn't double-counted.

### Q12. How did you test the project?
**A:** 34 pytest tests use a session-scoped seeded SQLite demo database (`random.Random(42)`, 1,200 customers, 4,000 orders, ~10,000 order_items) so assertions are deterministic. Tests cover AST parsing and fingerprint stability, individual rule families, index-awareness (rule fires only when the index is absent), plan parsing/rendering for both PostgreSQL-shaped JSON and SQLite text, read-only guards via parametrized malicious SQL, full CLI flows including equivalence-verified benchmark pairs, and a Streamlit dashboard smoke test.
