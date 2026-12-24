"""Prioritized, concrete optimization recommendations.

Combines static findings and execution-plan findings, removes duplicates, and
produces ready-to-try SQL rewrites and index DDL where a safe transformation
can be inferred from the query structure.
"""

from __future__ import annotations

import re

import sqlglot
from sqlglot import exp

from .explain import ExecutionPlan
from .models import Finding, Recommendation
from .parser import ParsedQuery

INDEXABLE_COLUMN = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


class RecommendationEngine:
    """Build actionable recommendations from findings."""

    def __init__(self, backend: str = "sqlite", column_metadata: dict[str, list[str]] | None = None):
        self.backend = backend
        self.column_metadata = column_metadata or {}

    def build(self, parsed: ParsedQuery, findings: list[Finding], plan: ExecutionPlan | None = None) -> list[Recommendation]:
        groups: dict[str, list[Finding]] = {}
        for finding in findings:
            key = self._group_key(finding)
            groups.setdefault(key, []).append(finding)

        recommendations: list[Recommendation] = []
        for key, group in groups.items():
            rec = self._make_recommendation(key, group, parsed, plan)
            if rec is not None:
                recommendations.append(rec)

        recommendations.sort(key=lambda r: (r.priority, r.estimated_impact))
        for idx, rec in enumerate(recommendations, start=1):
            rec.priority = idx
        return recommendations

    @staticmethod
    def _group_key(finding: Finding) -> str:
        return {
            "QL001": "projection",
            "QL002": "scan",
            "QL003": "wildcard",
            "QL004": "sargability",
            "QL005": "sargability",
            "QL017": "sargability",
            "QL006": "subquery",
            "QL007": "in_list",
            "QL008": "join",
            "QL009": "indexing",
            "QL010": "pagination",
            "QL011": "sort",
            "QL012": "distinct",
            "QL013": "complexity",
            "QL014": "union",
            "QL015": "anti_join",
            "PLAN001": "indexing",
            "PLAN002": "sort",
            "PLAN003": "join",
            "PLAN004": "statistics",
            "PLAN005": "memory",
            "PLAN006": "latency",
        }.get(finding.rule_id, "general")

    def _make_recommendation(
        self,
        key: str,
        group: list[Finding],
        parsed: ParsedQuery,
        plan: ExecutionPlan | None,
    ) -> Recommendation | None:
        rule_ids = sorted({f.rule_id for f in group})
        highest = max(f.severity_rank for f in group)
        impact = "High" if highest >= 4 else "Medium" if highest >= 3 else "Low"
        detail = " ".join(dict.fromkeys(f.recommendation for f in group))
        suggested_sql = self._suggest_rewrite(key, parsed)
        suggested_ddl = self._suggest_index_ddl(group, parsed, plan)
        effort = "Low" if key in {"projection", "sort", "pagination", "union", "distinct"} else "Medium"

        titles = {
            "projection": "Restrict the SELECT projection",
            "scan": "Add a selective filter to avoid a full table scan",
            "wildcard": "Make the LIKE predicate index-friendly",
            "sargability": "Make WHERE predicates sargable",
            "subquery": "Decorrelate the subquery",
            "in_list": "Replace the large IN list with a joined relation",
            "join": "Fix join cardinality and join conditions",
            "indexing": "Add indexes for hot filter and join columns",
            "pagination": "Switch to keyset pagination",
            "sort": "Eliminate or narrow the expensive sort",
            "distinct": "Remove unnecessary DISTINCT",
            "complexity": "Simplify nested query structure",
            "union": "Use UNION ALL where deduplication is unnecessary",
            "anti_join": "Replace NOT IN with NOT EXISTS",
            "statistics": "Refresh planner statistics",
            "memory": "Reduce sort/hash memory pressure",
            "latency": "Re-measure after applying targeted fixes",
        }
        return Recommendation(
            priority=99,
            title=titles.get(key, "Optimize query"),
            detail=detail,
            estimated_impact=impact,
            effort=effort,
            category=key,
            rule_ids=rule_ids,
            suggested_sql=suggested_sql,
            suggested_ddl=suggested_ddl,
        )

    def _suggest_rewrite(self, key: str, parsed: ParsedQuery) -> str | None:
        if key == "pagination":
            order_col = (parsed.order_by[0] if parsed.order_by else "created_at").split()[0]
            order_col = order_col.split(".")[-1]
            table = parsed.tables[0] if parsed.tables else "your_table"
            return (
                f"SELECT ... FROM {table}\n"
                f"WHERE {order_col} > :last_seen_value\n"
                f"ORDER BY {order_col}\nLIMIT {parsed.limit_value or 50};"
            )
        if key == "projection" and parsed.has_select_star:
            return self._explicit_projection(parsed)
        if key == "subquery":
            return "-- Rewrite the correlated subquery as:\nSELECT ... FROM <outer> o\nLEFT JOIN (\n  SELECT <group_key>, COUNT(*) AS cnt FROM <inner> GROUP BY <group_key>\n) x ON x.<group_key> = o.<group_key>;"
        if key == "anti_join":
            return "-- Replace NOT IN with:\nSELECT ... FROM <outer> o\nWHERE NOT EXISTS (\n  SELECT 1 FROM <inner> i WHERE i.<key> = o.<key>\n);"
        return None

    def _explicit_projection(self, parsed: ParsedQuery) -> str | None:
        try:
            tree = sqlglot.parse_one(parsed.raw_sql, read=parsed.dialect)
        except Exception:
            return None
        selects = list(tree.find_all(exp.Select))
        if len(selects) != 1:
            return None
        sel = selects[0]
        tables = list(sel.find_all(exp.Table))
        if len(tables) != 1:
            return None
        table = tables[0].name
        columns = self.column_metadata.get(table)
        if not columns:
            return None
        col_list = ", ".join(columns[:8])
        return sel.sql(dialect=parsed.dialect).replace("SELECT *", f"SELECT {col_list}", 1)

    def _suggest_index_ddl(
        self,
        group: list[Finding],
        parsed: ParsedQuery,
        plan: ExecutionPlan | None,
    ) -> str | None:
        candidates: list[tuple[str, str]] = []
        for finding in group:
            meta = finding.metadata
            if "table" in meta and "column" in meta:
                candidates.append((meta["table"], meta["column"]))
            elif finding.rule_id == "PLAN001" and plan:
                for node in plan.root.walk():
                    if node.is_sequential_scan and node.relation and node.condition:
                        col = re.search(r"\b([a-z_][a-z0-9_]*)\s*(?:=|>=|<=|>|<|IN\b)", node.condition, re.I)
                        if col:
                            candidates.append((node.relation.split(".")[-1], col.group(1)))
            elif finding.rule_id == "QL003":
                for pred in parsed.predicates:
                    m = re.search(r"\b([a-z_][a-z0-9_\.]*)\s+LIKE\s+['\"]%", pred.sql, re.I)
                    if m:
                        table = parsed.tables[0].split(".")[-1] if parsed.tables else "your_table"
                        candidates.append((table, m.group(1).split(".")[-1]))
        if not candidates:
            return None

        unique = list(dict.fromkeys(candidates))
        statements = []
        concurrent = "CONCURRENTLY " if self.backend == "postgres" else ""
        for table, column in unique:
            if not INDEXABLE_COLUMN.match(table) or not INDEXABLE_COLUMN.match(column):
                continue
            index_name = f"idx_{table}_{column}"
            if any(f.rule_id == "QL003" for f in group):
                if self.backend == "postgres":
                    statements.append(
                        "CREATE EXTENSION IF NOT EXISTS pg_trgm;\n"
                        f"CREATE INDEX {concurrent}IF NOT EXISTS {index_name}_trgm "
                        f"ON {table} USING gin ({column} gin_trgm_ops);"
                    )
                continue
            statements.append(
                f"CREATE INDEX {concurrent}IF NOT EXISTS {index_name} ON {table} ({column});"
            )
        return "\n".join(statements) or None
