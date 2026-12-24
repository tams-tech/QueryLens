"""SQL parsing and structural feature extraction using sqlglot.

The parser turns raw SQL into a dialect-aware AST and then extracts the facts
that the analysis rules need: tables, join shapes, predicates, projections,
subqueries, CTEs, and a normalized fingerprint for query comparison.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

import sqlglot
from sqlglot import exp

from .config import DatabaseConfig


@dataclass
class JoinInfo:
    """One JOIN clause in a SELECT statement."""

    join_type: str
    left: str | None
    right: str | None
    condition: str | None
    has_on_clause: bool
    is_correlated: bool = False

    @property
    def is_cartesian(self) -> bool:
        return self.join_type in {"CROSS", "IMPLICIT"} and not self.has_on_clause


@dataclass
class PredicateInfo:
    """A WHERE / HAVING / JOIN-ON boolean expression."""

    sql: str
    kind: str
    column: str | None = None
    function: str | None = None


@dataclass
class ParsedQuery:
    """Structured representation of a SQL statement."""

    raw_sql: str
    dialect: str
    statement_type: str
    fingerprint: str
    tables: list[str] = field(default_factory=list)
    table_aliases: dict[str, str] = field(default_factory=dict)
    joins: list[JoinInfo] = field(default_factory=list)
    projections: list[str] = field(default_factory=list)
    predicates: list[PredicateInfo] = field(default_factory=list)
    group_by: list[str] = field(default_factory=list)
    order_by: list[str] = field(default_factory=list)
    ctes: list[str] = field(default_factory=list)
    subquery_count: int = 0
    max_nesting_depth: int = 0
    has_select_star: bool = False
    has_distinct: bool = False
    has_union: bool = False
    has_union_all: bool = False
    has_limit: bool = False
    limit_value: int | None = None
    offset_value: int = 0
    functions: list[str] = field(default_factory=list)
    complexity_score: int = 0

    def to_dict(self) -> dict:
        return {
            "dialect": self.dialect,
            "statement_type": self.statement_type,
            "fingerprint": self.fingerprint,
            "tables": self.tables,
            "joins": [
                {
                    "join_type": j.join_type,
                    "left": j.left,
                    "right": j.right,
                    "condition": j.condition,
                    "has_on_clause": j.has_on_clause,
                    "is_cartesian": j.is_cartesian,
                }
                for j in self.joins
            ],
            "projections": self.projections,
            "predicates": [
                {"sql": p.sql, "kind": p.kind, "column": p.column, "function": p.function}
                for p in self.predicates
            ],
            "group_by": self.group_by,
            "order_by": self.order_by,
            "ctes": self.ctes,
            "subquery_count": self.subquery_count,
            "max_nesting_depth": self.max_nesting_depth,
            "has_select_star": self.has_select_star,
            "has_distinct": self.has_distinct,
            "has_union": self.has_union,
            "has_limit": self.has_limit,
            "limit_value": self.limit_value,
            "offset_value": self.offset_value,
            "functions": sorted(set(self.functions)),
            "complexity_score": self.complexity_score,
        }


class QueryParseError(ValueError):
    """Raised when SQL cannot be parsed."""


class QueryParser:
    """Parse SQL and collect structural signals for the analyzer."""

    def __init__(self, dialect: str = "postgres"):
        self.dialect = dialect

    def parse(self, sql: str) -> ParsedQuery:
        if not sql or not sql.strip():
            raise QueryParseError("Empty SQL statement")
        try:
            expressions = sqlglot.parse(sql, read=self.dialect)
        except sqlglot.errors.ParseError as exc:  # pragma: no cover - defensive
            raise QueryParseError(f"Could not parse SQL ({self.dialect}): {exc}") from exc

        expressions = [e for e in expressions if e is not None]
        if not expressions:
            raise QueryParseError("No SQL statement found")
        root = expressions[0]
        statement_type = (root.key or type(root).__name__).upper()

        parsed = ParsedQuery(
            raw_sql=sql.strip(),
            dialect=self.dialect,
            statement_type=statement_type,
            fingerprint=self.fingerprint(sql),
        )

        self._collect_tables(root, parsed)
        self._collect_selects(root, parsed)
        self._collect_joins(root, parsed)
        self._collect_predicates(root, parsed)
        self._collect_ctes(root, parsed)
        self._collect_structural_flags(root, parsed)
        parsed.complexity_score = self._complexity(parsed)
        return parsed

    @staticmethod
    def fingerprint(sql: str) -> str:
        """Return a stable hash of SQL with literals normalized."""
        normalized = sqlglot.parse_one(sql, read=None) if sql.strip() else None
        if normalized is not None:
            for node in list(normalized.find_all(exp.Literal)):
                node.replace(exp.Placeholder())
            canonical = normalized.sql(dialect=None, normalize=True).strip().lower()
        else:
            canonical = re.sub(r"'[^']*'|\b\d+(\.\d+)?\b", "?", sql.strip().lower())
        canonical = re.sub(r"\s+", " ", canonical)
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]

    def _collect_tables(self, root: exp.Expression, parsed: ParsedQuery) -> None:
        for table in root.find_all(exp.Table):
            name = table.name
            if not name or name.startswith("sqlite_") or name in {"pragma", "sqlite_master"}:
                continue
            qualified = ".".join(p for p in (table.db, table.catalog, name) if p)
            if qualified not in parsed.tables:
                parsed.tables.append(qualified)
            alias = table.alias_or_name
            if alias and alias != name:
                parsed.table_aliases[alias] = qualified

    def _collect_selects(self, root: exp.Expression, parsed: ParsedQuery) -> None:
        for select in root.find_all(exp.Select):
            for projection in select.expressions:
                text = projection.sql(dialect=self.dialect)
                if text not in parsed.projections:
                    parsed.projections.append(text)
                if isinstance(projection, exp.Star) or (
                    isinstance(projection, exp.Column) and isinstance(projection.this, exp.Star)
                ):
                    parsed.has_select_star = True
            for group in select.args.get("group") or []:
                text = group.sql(dialect=self.dialect)
                if text not in parsed.group_by:
                    parsed.group_by.append(text)
            for order in select.args.get("order") or []:
                text = order.sql(dialect=self.dialect)
                if text not in parsed.order_by:
                    parsed.order_by.append(text)
            limit = select.args.get("limit")
            if limit is not None:
                limit_expr = limit.expression
                parsed.has_limit = True
                if isinstance(limit_expr, exp.Literal):
                    try:
                        parsed.limit_value = int(limit_expr.this)
                    except (TypeError, ValueError):
                        pass
            offset = select.args.get("offset")
            if offset is not None and isinstance(offset.expression, exp.Literal):
                try:
                    parsed.offset_value = int(offset.expression.this)
                except (TypeError, ValueError):
                    pass

    def _collect_joins(self, root: exp.Expression, parsed: ParsedQuery) -> None:
        for join in root.find_all(exp.Join):
            join_type = (join.args.get("kind") or "INNER").upper().replace(" ", "_")
            if join.args.get("side"):
                join_type = f"{join.args.get('side').upper()} {join_type}"
            right_expr = join.this
            right = None
            if isinstance(right_expr, exp.Table):
                right = right_expr.name
            elif right_expr is not None:
                right = right_expr.sql(dialect=self.dialect)[:80]
            on = join.args.get("on")
            condition = on.sql(dialect=self.dialect) if on else None
            parsed.joins.append(
                JoinInfo(
                    join_type=join_type,
                    left=None,
                    right=right,
                    condition=condition,
                    has_on_clause=on is not None,
                    is_correlated=False,
                )
            )

        # Detect implicit cartesian products: FROM a, b with no WHERE join link.
        for from_clause in root.find_all(exp.From):
            expressions = from_clause.args.get("expressions") or []
            if len(expressions) > 1:
                parsed.joins.append(
                    JoinInfo(
                        join_type="IMPLICIT",
                        left=expressions[0].sql(dialect=self.dialect),
                        right=expressions[1].sql(dialect=self.dialect),
                        condition=None,
                        has_on_clause=False,
                    )
                )

    def _collect_predicates(self, root: exp.Expression, parsed: ParsedQuery) -> None:
        for where in root.find_all(exp.Where):
            self._flatten_predicate(where.this, "WHERE", parsed)
        for having in root.find_all(exp.Having):
            self._flatten_predicate(having.this, "HAVING", parsed)
        for join in root.find_all(exp.Join):
            on = join.args.get("on")
            if on is not None:
                self._flatten_predicate(on, "JOIN ON", parsed)

    def _flatten_predicate(self, node: exp.Expression | None, kind: str, parsed: ParsedQuery) -> None:
        if node is None:
            return
        if isinstance(node, exp.And):
            self._flatten_predicate(node.left, kind, parsed)
            self._flatten_predicate(node.right, kind, parsed)
            return
        sql = node.sql(dialect=self.dialect)
        func = None
        column = None
        call = node.find(exp.Func)
        if call is not None:
            func = call.sql_name().upper()
        col = node.find(exp.Column)
        if col is not None:
            column = col.name
        if any(p.sql == sql and p.kind == kind for p in parsed.predicates):
            return
        parsed.predicates.append(PredicateInfo(sql=sql, kind=kind, column=column, function=func))

    def _collect_ctes(self, root: exp.Expression, parsed: ParsedQuery) -> None:
        for cte in root.find_all(exp.CTE):
            if cte.alias not in parsed.ctes:
                parsed.ctes.append(cte.alias)

    def _collect_structural_flags(self, root: exp.Expression, parsed: ParsedQuery) -> None:
        parsed.has_distinct = any(
            isinstance(n, exp.Distinct) for n in root.find_all(exp.Distinct)
        )
        parsed.has_union = any(isinstance(n, exp.Union) for n in root.find_all(exp.Union))
        parsed.has_union_all = any(
            isinstance(n, exp.Union) and bool(n.args.get("distinct") is False)
            for n in root.find_all(exp.Union)
        )
        subqueries = list(root.find_all(exp.Subquery))
        parsed.subquery_count = len(subqueries)
        def nesting_depth(node: exp.Expression) -> int:
            depth, parent = 0, node.parent
            while parent is not None:
                depth += 1
                parent = parent.parent
            return depth

        parsed.max_nesting_depth = max((nesting_depth(node) for node in subqueries), default=0)
        for func in root.find_all(exp.Func):
            parsed.functions.append(func.sql_name().upper())

        # Correlated subquery detection: a subquery that references a column
        # belonging to an outer SELECT's table alias.
        outer_aliases = set(parsed.table_aliases) | set(parsed.tables)
        for subquery in subqueries:
            inner_tables = {t.name for t in subquery.find_all(exp.Table)}
            for col in subquery.find_all(exp.Column):
                table_ref = col.table
                if table_ref and table_ref in outer_aliases and table_ref not in inner_tables:
                    parsed.joins.append(
                        JoinInfo(
                            join_type="CORRELATED_SUBQUERY",
                            left=table_ref,
                            right=subquery.sql(dialect=self.dialect)[:80],
                            condition=col.sql(dialect=self.dialect),
                            has_on_clause=False,
                            is_correlated=True,
                        )
                    )
                    break

    @staticmethod
    def _complexity(parsed: ParsedQuery) -> int:
        return (
            1
            + len(parsed.tables)
            + len(parsed.joins) * 2
            + len(parsed.predicates)
            + parsed.subquery_count * 3
            + len(parsed.ctes) * 2
            + (3 if parsed.has_distinct else 0)
            + (2 if parsed.has_union else 0)
        )


def parse_query(sql: str, dialect: str | None = None) -> ParsedQuery:
    """Convenience wrapper around :class:`QueryParser`."""
    return QueryParser(dialect or DatabaseConfig().dialect or "postgres").parse(sql)
