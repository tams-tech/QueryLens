"""Rule-based inefficient SQL pattern detection.

Each rule emits a :class:`Finding` containing the detected anti-pattern, its
severity, why it hurts performance, and an actionable fix. Rules operate on the
AST-derived :class:`ParsedQuery` plus optional schema/index metadata so the same
engine works for both PostgreSQL and SQLite.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp

from .config import AnalysisConfig
from .models import Finding
from .parser import ParsedQuery

LIKE_LEADING_WILDCARD = re.compile(r"\bLIKE\s+['\"]%", re.IGNORECASE)
IN_LIST = re.compile(r"\bIN\s*\(([^()]*)\)", re.IGNORECASE | re.DOTALL)
NOT_IN = re.compile(r"\bNOT\s+IN\s*\(", re.IGNORECASE)
ARITHMETIC_IN_WHERE = re.compile(r"\b\w+\.\w+\s*[+\-*/]\s*\d|\b\w+\s*[+\-*/]\s*\d+\s*=", re.IGNORECASE)
ORDINAL_FUNCTIONS = {"DATE", "YEAR", "MONTH", "EXTRACT", "LOWER", "UPPER", "TRIM", "CAST", "COALESCE", "TO_CHAR", "DATE_TRUNC", "SUBSTRING", "ABS"}


@dataclass
class AnalysisResult:
    """Static analysis outcome for one query."""

    parsed: ParsedQuery
    findings: list[Finding] = field(default_factory=list)

    @property
    def score(self) -> int:
        """0-100 inefficiency score (higher is worse)."""
        weights = {"CRITICAL": 25, "HIGH": 15, "MEDIUM": 8, "LOW": 3, "INFO": 1}
        return min(100, sum(weights.get(f.severity.upper(), 0) for f in self.findings))

    @property
    def grade(self) -> str:
        if self.score >= 60:
            return "D"
        if self.score >= 35:
            return "C"
        if self.score >= 15:
            return "B"
        return "A"

    def to_dict(self) -> dict:
        return {
            "query": self.parsed.raw_sql,
            "fingerprint": self.parsed.fingerprint,
            "grade": self.grade,
            "score": self.score,
            "structure": self.parsed.to_dict(),
            "findings": [f.to_dict() for f in self.findings],
        }


class QueryAnalyzer:
    """Apply static anti-pattern rules to a parsed query."""

    def __init__(self, config: AnalysisConfig | None = None):
        self.config = config or AnalysisConfig()

    def analyze(
        self,
        parsed: ParsedQuery,
        index_metadata: dict[str, list[list[str]]] | None = None,
        table_stats: dict[str, int] | None = None,
    ) -> AnalysisResult:
        findings: list[Finding] = []
        index_metadata = index_metadata or {}
        table_stats = table_stats or {}

        rules = [
            self._rule_select_star,
            self._rule_cartesian_join,
            self._rule_missing_where,
            self._rule_leading_wildcard,
            self._rule_function_on_column,
            self._rule_non_sargable_or,
            self._rule_correlated_subquery,
            self._rule_large_in_list,
            self._rule_not_in,
            self._rule_arithmetic_predicate,
            self._rule_large_offset,
            self._rule_order_without_limit,
            self._rule_distinct,
            self._rule_deep_nesting,
            self._rule_union_distinct,
            self._rule_missing_index,
        ]
        for rule in rules:
            findings.extend(rule(parsed, index_metadata, table_stats))

        findings = sorted(findings, key=lambda f: f.severity_rank, reverse=True)
        return AnalysisResult(parsed=parsed, findings=findings[: self.config.max_findings])

    @staticmethod
    def _make(rule_id: str, **kwargs) -> Finding:
        return Finding(rule_id=rule_id, **kwargs)

    def _rule_select_star(self, q: ParsedQuery, _idx, _stats) -> list[Finding]:
        if not q.has_select_star:
            return []
        return [
            self._make(
                "QL001",
                category="Projection",
                severity="MEDIUM",
                title="SELECT * fetches unnecessary columns",
                description=(
                    "Wildcard projection transfers every column (including large text/JSON fields), "
                    "prevents covering-index scans, and couples the application to schema changes."
                ),
                recommendation="List only the columns the caller needs; consider a covering index for hot queries.",
                location="SELECT list",
                estimated_impact="Medium",
                tags=["projection", "bandwidth"],
            )
        ]

    def _rule_cartesian_join(self, q: ParsedQuery, _idx, _stats) -> list[Finding]:
        bad = [j for j in q.joins if j.is_cartesian or "CROSS" in j.join_type]
        if not bad:
            return []
        return [
            self._make(
                "QL008",
                category="Join",
                severity="CRITICAL",
                title="Cartesian product / join without ON condition",
                description=(
                    f"Join {bad[0].join_type!r} on {bad[0].right or 'unknown'} produces the cross "
                    "product of both inputs, which grows multiplicatively with table size."
                ),
                recommendation="Add an explicit, indexed ON predicate linking the two relations.",
                location="JOIN clause",
                estimated_impact="High",
                tags=["join", "correctness"],
            )
        ]

    def _rule_missing_where(self, q: ParsedQuery, _idx, table_stats) -> list[Finding]:
        if q.statement_type != "SELECT" or q.predicates:
            return []
        large_tables = [t for t in q.tables if table_stats.get(t, 0) >= self.config.seq_scan_min_rows]
        if not large_tables:
            return []
        return [
            self._make(
                "QL002",
                category="Filtering",
                severity="HIGH" if q.has_limit else "CRITICAL",
                title="Unfiltered scan of large table",
                description=(
                    f"Query has no WHERE clause and reads from {', '.join(large_tables)} "
                    "without an indexed filter predicate."
                ),
                recommendation="Add a selective, sargable WHERE predicate that uses an index.",
                location="FROM clause",
                estimated_impact="High",
                tags=["scan", "filter"],
            )
        ]

    def _rule_leading_wildcard(self, q: ParsedQuery, _idx, _stats) -> list[Finding]:
        hits = [p for p in q.predicates if LIKE_LEADING_WILDCARD.search(p.sql)]
        if not hits:
            return []
        return [
            self._make(
                "QL003",
                category="Predicate",
                severity="HIGH",
                title="Leading wildcard LIKE prevents B-tree index usage",
                description=(
                    f"Predicate `{hits[0].sql}` starts with '%', so the database cannot perform "
                    "a range scan on a standard B-tree index and must inspect every row."
                ),
                recommendation=(
                    "Use prefix matching (LIKE 'term%'), a trigram GIN/GiST index "
                    "(pg_trgm on PostgreSQL), or full-text search for substring matching."
                ),
                location=hits[0].kind,
                snippet=hits[0].sql,
                estimated_impact="High",
                tags=["predicate", "index"],
            )
        ]

    def _rule_function_on_column(self, q: ParsedQuery, _idx, _stats) -> list[Finding]:
        hits = []
        for pred in q.predicates:
            try:
                node = sqlglot.parse_one(pred.sql, read=q.dialect)
            except Exception:  # pragma: no cover - defensive
                continue
            for call in node.find_all(exp.Func):
                name = call.sql_name().upper()
                if name in ORDINAL_FUNCTIONS and call.find(exp.Column) is not None:
                    hits.append((name, pred))
                    break
        if not hits:
            return []
        name, pred = hits[0]
        return [
            self._make(
                "QL004",
                category="Predicate",
                severity="HIGH",
                title=f"Function {name}() applied to filtered column",
                description=(
                    f"Wrapping a column in {name}() inside `{pred.sql}` makes the predicate "
                    "non-sargable: the planner cannot use a plain B-tree index on that column."
                ),
                recommendation=(
                    "Rewrite as a half-open range (e.g. col >= '2024-01-01' AND col < '2025-01-01') "
                    "or create a matching expression/functional index."
                ),
                location=pred.kind,
                snippet=pred.sql,
                estimated_impact="High",
                tags=["predicate", "sargability"],
            )
        ]

    def _rule_non_sargable_or(self, q: ParsedQuery, _idx, _stats) -> list[Finding]:
        for pred in q.predicates:
            try:
                node = sqlglot.parse_one(pred.sql, read=q.dialect)
            except Exception:
                continue
            if isinstance(node, exp.Or):
                left_cols = {c.sql().lower() for c in node.left.find_all(exp.Column)}
                right_cols = {c.sql().lower() for c in node.right.find_all(exp.Column)}
                if left_cols and right_cols and not (left_cols & right_cols):
                    return [
                        self._make(
                            "QL005",
                            category="Predicate",
                            severity="MEDIUM",
                            title="OR across different columns limits index choice",
                            description=(
                                f"`{pred.sql}` filters on {sorted(left_cols)} OR {sorted(right_cols)}; "
                                "a single B-tree index cannot satisfy both branches efficiently."
                            ),
                            recommendation=(
                                "Split into two indexed queries combined with UNION ALL, or add "
                                "separate indexes and let the planner use a BitmapOr."
                            ),
                            location=pred.kind,
                            snippet=pred.sql,
                            estimated_impact="Medium",
                            tags=["predicate", "index"],
                        )
                    ]
        return []

    def _rule_correlated_subquery(self, q: ParsedQuery, _idx, _stats) -> list[Finding]:
        correlated = [j for j in q.joins if j.is_correlated]
        if not correlated and q.subquery_count == 0:
            return []
        if not correlated:
            return []
        return [
            self._make(
                "QL006",
                category="Subquery",
                severity="HIGH",
                title="Correlated subquery may execute once per outer row",
                description=(
                    "A subquery references columns from the outer query, which can lead to "
                    "repeated execution (nested loop) proportional to the outer row count."
                ),
                recommendation="Rewrite as a JOIN or a CTE with GROUP BY / window function where semantics allow.",
                location="Subquery",
                snippet=correlated[0].condition or correlated[0].right,
                estimated_impact="High",
                tags=["subquery", "nested-loop"],
            )
        ]

    def _rule_large_in_list(self, q: ParsedQuery, _idx, _stats) -> list[Finding]:
        for pred in q.predicates:
            for match in IN_LIST.finditer(pred.sql):
                items = [x.strip() for x in match.group(1).split(",") if x.strip()]
                if len(items) >= self.config.large_in_list_threshold:
                    return [
                        self._make(
                            "QL007",
                            category="Predicate",
                            severity="MEDIUM",
                            title=f"Large literal IN list ({len(items)} values)",
                            description="Long IN lists bloat parse/planning time and cannot be parameterized cleanly.",
                            recommendation="Load values into a temporary table or VALUES CTE and JOIN against it.",
                            location=pred.kind,
                            snippet=pred.sql[:200],
                            estimated_impact="Medium",
                            tags=["predicate", "planning"],
                            metadata={"item_count": len(items)},
                        )
                    ]
        return []

    def _rule_not_in(self, q: ParsedQuery, _idx, _stats) -> list[Finding]:
        def is_not_in(pred_sql: str) -> bool:
            try:
                node = sqlglot.parse_one(pred_sql, read=q.dialect)
                return node.find(exp.Not) is not None and node.find(exp.In) is not None
            except Exception:
                return bool(NOT_IN.search(pred_sql))

        if any(is_not_in(p.sql) for p in q.predicates):
            return [
                self._make(
                    "QL015",
                    category="Predicate",
                    severity="MEDIUM",
                    title="NOT IN can return no rows when the subquery contains NULLs",
                    description="SQL three-valued logic turns `x NOT IN (..., NULL)` into UNKNOWN for every row.",
                    recommendation="Use NOT EXISTS (or add WHERE col IS NOT NULL inside the subquery).",
                    location="WHERE",
                    estimated_impact="Medium",
                    tags=["correctness", "anti-join"],
                )
            ]
        return []

    def _rule_arithmetic_predicate(self, q: ParsedQuery, _idx, _stats) -> list[Finding]:
        for pred in q.predicates:
            if pred.kind == "WHERE" and ARITHMETIC_IN_WHERE.search(pred.sql):
                return [
                    self._make(
                        "QL017",
                        category="Predicate",
                        severity="MEDIUM",
                        title="Arithmetic expression on column in WHERE",
                        description="Computing an expression on the column side of a predicate blocks direct index seeks.",
                        recommendation="Move the arithmetic to the constant side of the comparison.",
                        location="WHERE",
                        snippet=pred.sql,
                        estimated_impact="Medium",
                        tags=["predicate", "sargability"],
                    )
                ]
        return []

    def _rule_large_offset(self, q: ParsedQuery, _idx, _stats) -> list[Finding]:
        if q.offset_value >= self.config.large_offset_threshold:
            return [
                self._make(
                    "QL010",
                    category="Pagination",
                    severity="HIGH" if q.offset_value >= 1000 else "MEDIUM",
                    title=f"Large OFFSET ({q.offset_value}) forces discarded row reads",
                    description=(
                        "OFFSET must scan and discard all preceding rows; cost grows linearly with "
                        "the page number."
                    ),
                    recommendation="Use keyset (cursor) pagination: WHERE sort_key > :last_seen ORDER BY sort_key LIMIT n.",
                    location="OFFSET",
                    metadata={"offset": q.offset_value},
                    estimated_impact="High",
                    tags=["pagination"],
                )
            ]
        return []

    def _rule_order_without_limit(self, q: ParsedQuery, _idx, _stats) -> list[Finding]:
        if q.order_by and not q.has_limit:
            return [
                self._make(
                    "QL011",
                    category="Sorting",
                    severity="MEDIUM",
                    title="ORDER BY without LIMIT sorts the entire result set",
                    description="A full sort of all matching rows consumes CPU and may spill to disk (external merge sort).",
                    recommendation="Add a LIMIT or paginate with a keyset predicate and an index matching the ORDER BY.",
                    location="ORDER BY",
                    estimated_impact="Medium",
                    tags=["sort"],
                )
            ]
        return []

    def _rule_distinct(self, q: ParsedQuery, _idx, _stats) -> list[Finding]:
        if q.has_distinct:
            return [
                self._make(
                    "QL012",
                    category="Projection",
                    severity="LOW",
                    title="DISTINCT adds a full deduplication step",
                    description="DISTINCT requires hashing or sorting all output rows; it can also hide duplicate-producing joins.",
                    recommendation="Verify join cardinality, or use EXISTS instead of DISTINCT for existence checks.",
                    location="SELECT",
                    estimated_impact="Low",
                    tags=["distinct"],
                )
            ]
        return []

    def _rule_deep_nesting(self, q: ParsedQuery, _idx, _stats) -> list[Finding]:
        if q.subquery_count >= 3 or q.max_nesting_depth >= 6 or len(q.ctes) >= 4:
            return [
                self._make(
                    "QL013",
                    category="Complexity",
                    severity="MEDIUM",
                    title="Deeply nested query structure",
                    description=(
                        f"Query contains {q.subquery_count} subqueries, {len(q.ctes)} CTEs "
                        f"(max depth {q.max_nesting_depth}), making plan estimation harder."
                    ),
                    recommendation="Flatten into staged CTEs with explicit predicates and analyze intermediate cardinalities.",
                    location="Query structure",
                    estimated_impact="Medium",
                    tags=["complexity", "cte"],
                )
            ]
        return []

    def _rule_union_distinct(self, q: ParsedQuery, _idx, _stats) -> list[Finding]:
        if q.has_union and not q.has_union_all:
            return [
                self._make(
                    "QL014",
                    category="Set operation",
                    severity="LOW",
                    title="UNION performs implicit deduplication",
                    description="UNION sorts/hashes the combined result to remove duplicates, unlike UNION ALL.",
                    recommendation="Use UNION ALL when branches are known to be disjoint or duplicates are acceptable.",
                    location="UNION",
                    estimated_impact="Low",
                    tags=["union"],
                )
            ]
        return []

    def _rule_missing_index(self, q: ParsedQuery, index_metadata, table_stats) -> list[Finding]:
        if not index_metadata:
            return []
        # Build alias -> table map and collect (table, column) pairs used as filters/join keys.
        alias_map = {alias: table for alias, table in q.table_aliases.items()}
        alias_map.update({t.split(".")[-1]: t for t in q.tables})
        candidates: dict[tuple[str, str], str] = {}

        for pred in q.predicates:
            if pred.kind not in {"WHERE", "JOIN ON"} or not pred.column:
                continue
            try:
                node = sqlglot.parse_one(pred.sql, read=q.dialect)
            except Exception:
                continue
            for col in node.find_all(exp.Column):
                if col.table and col.table in alias_map and col.name:
                    candidates[(alias_map[col.table], col.name)] = pred.sql
                elif not col.table and len(q.tables) == 1 and col.name:
                    candidates[(q.tables[0], col.name)] = pred.sql

        for table, column in sorted(candidates):
            indexes = index_metadata.get(table, [])
            leading_cols = {idx[0].lower() for idx in indexes if idx}
            if column.lower() in leading_cols:
                continue
            rows = table_stats.get(table, 0)
            if rows < self.config.seq_scan_min_rows:
                continue
            return [
                self._make(
                    "QL009",
                    category="Indexing",
                    severity="HIGH",
                    title=f"No leading index on {table}.{column} ({rows:,} rows)",
                    description=(
                        f"Column {table}.{column} is used in a filter or join predicate but no "
                        "index starts with it, so the planner likely falls back to a sequential scan."
                    ),
                    recommendation=f"CREATE INDEX ON {table} ({column}); for PostgreSQL use CREATE INDEX CONCURRENTLY.",
                    location="Schema",
                    snippet=candidates[(table, column)],
                    estimated_impact="High",
                    confidence=0.75,
                    tags=["index", "schema"],
                    metadata={"table": table, "column": column, "estimated_rows": rows},
                )
            ]
        return []
