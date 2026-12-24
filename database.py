"""Database adapters, demo dataset seeding, and EXPLAIN collection.

PostgreSQL is the primary target (``psycopg`` 3). A SQLite adapter provides a
zero-setup demo backend that implements the exact same interface, including
execution-plan extraction and index metadata introspection.
"""

from __future__ import annotations

import json
import random
from contextlib import contextmanager
import re
import sqlite3
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import sqlglot
from sqlglot import exp

from .config import DatabaseConfig
from .explain import ExecutionPlan, parse_postgres_json_plan, parse_sqlite_plan
from .models import QueryResult

sqlite3.register_adapter(date, lambda value: value.isoformat())

DEMO_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS customers (
    customer_id INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    email       TEXT NOT NULL,
    country     TEXT NOT NULL,
    tier        TEXT NOT NULL,
    signup_date DATE NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_customers_email ON customers (email);

CREATE TABLE IF NOT EXISTS products (
    product_id INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    category   TEXT NOT NULL,
    unit_price REAL NOT NULL,
    active     INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_products_category ON products (category);

CREATE TABLE IF NOT EXISTS orders (
    order_id     INTEGER PRIMARY KEY,
    customer_id  INTEGER NOT NULL,
    order_date   DATE NOT NULL,
    status       TEXT NOT NULL,
    total_amount REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_orders_date ON orders (order_date);

CREATE TABLE IF NOT EXISTS order_items (
    item_id    INTEGER PRIMARY KEY,
    order_id   INTEGER NOT NULL,
    product_id INTEGER NOT NULL,
    quantity   INTEGER NOT NULL,
    unit_price REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS payments (
    payment_id INTEGER PRIMARY KEY,
    order_id   INTEGER NOT NULL,
    paid_at    DATE NOT NULL,
    method     TEXT NOT NULL,
    amount     REAL NOT NULL,
    success    INTEGER NOT NULL
);
"""

DEMO_TABLES = ("customers", "products", "orders", "order_items", "payments")


@contextmanager
def _cursor(conn: Any):
    """Yield a cursor compatible with both sqlite3 and psycopg."""
    cur = conn.cursor()
    try:
        yield cur
    finally:
        cur.close()


class UnsafeQueryError(ValueError):
    """Raised when a statement is not a read-only SELECT/WITH query."""


def ensure_read_only(sql: str, dialect: str = "postgres") -> None:
    """Reject anything that is not a single SELECT / UNION / WITH query."""
    if not sql or not sql.strip():
        raise UnsafeQueryError("Empty SQL statement")
    try:
        expressions = sqlglot.parse(sql, read=dialect)
    except sqlglot.errors.ParseError as exc:
        raise UnsafeQueryError(f"Cannot parse SQL: {exc}") from exc
    valid = [e for e in expressions if e is not None]
    if len(valid) != 1:
        raise UnsafeQueryError("Only a single statement is allowed")
    root = valid[0]
    if isinstance(root, exp.Command):
        raise UnsafeQueryError("Utility commands are not allowed")
    # Strip CTE wrappers to inspect the actual body.
    body = root
    while isinstance(body, exp.CTE) or (isinstance(body, (exp.Select, exp.Union)) and body.args.get("with")):
        if isinstance(body, exp.Union):
            body = body.this
        elif isinstance(body, exp.Select):
            body = body.this or body
        else:
            break
    if not isinstance(body, (exp.Select, exp.Union, exp.Subquery)):
        raise UnsafeQueryError("Only read-only SELECT / WITH queries are allowed")


def generate_demo_rows(seed: int = 42) -> dict[str, list[tuple[Any, ...]]]:
    """Produce deterministic, realistic sample rows for the demo database."""
    rng = random.Random(seed)
    start = date(2023, 1, 1)
    countries = ["US", "UK", "DE", "IN", "CA", "FR", "AU", "JP"]
    tiers = ["standard", "plus", "enterprise"]
    statuses = ["paid", "paid", "paid", "pending", "refunded", "shipped"]
    methods = ["card", "paypal", "bank_transfer", "wallet"]
    categories = ["Electronics", "Books", "Home", "Sports", "Office"]
    adjectives = ["Pro", "Basic", "Compact", "Deluxe", "Ultra", "Classic"]
    nouns = ["Keyboard", "Lamp", "Backpack", "Monitor", "Notebook", "Headphones", "Chair", "Speaker"]

    customers = [
        (
            i,
            f"Customer {i}",
            f"user{i}@example.com" if i % 7 else f"user{i}@example.org",
            rng.choice(countries),
            rng.choice(tiers),
            start + timedelta(days=rng.randint(0, 500)),
        )
        for i in range(1, 1201)
    ]
    products = [
        (
            i,
            f"{rng.choice(adjectives)} {rng.choice(nouns)} {i}",
            rng.choice(categories),
            round(rng.uniform(9.99, 499.99), 2),
            1 if i % 11 else 0,
        )
        for i in range(1, 121)
    ]
    orders = []
    for i in range(1, 4001):
        customer_id = rng.randint(1, 1200)
        orders.append(
            (
                i,
                customer_id,
                start + timedelta(days=rng.randint(0, 700)),
                rng.choice(statuses),
                round(rng.uniform(20, 1200), 2),
            )
        )
    order_items = []
    item_id = 1
    for order_id, _, _, _, _ in orders:
        for _ in range(rng.randint(1, 4)):
            product_id = rng.randint(1, 120)
            order_items.append(
                (item_id, order_id, product_id, rng.randint(1, 5), round(rng.uniform(9.99, 499.99), 2))
            )
            item_id += 1
    payments = [
        (
            i,
            i,
            orders[i - 1][2] + timedelta(days=rng.randint(0, 4)),
            rng.choice(methods),
            orders[i - 1][4],
            1 if orders[i - 1][3] != "pending" else 0,
        )
        for i in range(1, 3601)
    ]
    return {
        "customers": customers,
        "products": products,
        "orders": orders,
        "order_items": order_items,
        "payments": payments,
    }


class QueryExecutor:
    """Unified read-only execution and EXPLAIN interface."""

    def __init__(self, config: DatabaseConfig | None = None):
        self.config = config or DatabaseConfig.from_env()
        self._conn: Any = None

    def connect(self) -> "QueryExecutor":
        if self.config.is_postgres:
            import psycopg

            self._conn = psycopg.connect(self.config.dsn, connect_timeout=self.config.connect_timeout)
            self._conn.autocommit = True
            with _cursor(self._conn) as cur:
                cur.execute(f"SET statement_timeout = {int(self.config.statement_timeout_ms)}")
        else:
            self.config.sqlite_path.parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(str(self.config.sqlite_path))
            self._conn.row_factory = sqlite3.Row
        return self

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def __enter__(self) -> "QueryExecutor":
        return self.connect()

    def __exit__(self, *_exc) -> None:
        self.close()

    @property
    def backend(self) -> str:
        return "postgres" if self.config.is_postgres else "sqlite"

    def execute(self, sql: str, fetch: bool = True) -> QueryResult:
        if self._conn is None:
            self.connect()
        ensure_read_only(sql, self.config.dialect or self.backend)
        started = time.perf_counter()
        with _cursor(self._conn) as cur:
            cur.execute(sql)
            columns = [d[0] for d in cur.description] if cur.description else []
            rows = cur.fetchmany(self.config.max_result_rows) if fetch and cur.description else []
            truncated = fetch and len(rows) == self.config.max_result_rows and cur.fetchone() is not None
        elapsed_ms = (time.perf_counter() - started) * 1000
        return QueryResult(columns=columns, rows=[tuple(r) for r in rows], elapsed_ms=elapsed_ms, truncated=truncated)

    def explain(self, sql: str, analyze: bool = True) -> ExecutionPlan:
        if self._conn is None:
            self.connect()
        ensure_read_only(sql, self.config.dialect or self.backend)
        if self.config.is_postgres:
            options = "FORMAT JSON" + (", ANALYZE true, BUFFERS true, TIMING true" if analyze else "")
            with _cursor(self._conn) as cur:
                cur.execute(f"EXPLAIN ({options}) {sql}")
                raw = cur.fetchone()[0]
                if isinstance(raw, list):
                    raw = json.dumps(raw)
            return parse_postgres_json_plan(raw)
        return self._explain_sqlite(sql, analyze=analyze)

    def _explain_sqlite(self, sql: str, analyze: bool) -> ExecutionPlan:
        with _cursor(self._conn) as cur:
            cur.execute(f"EXPLAIN QUERY PLAN {sql}")
            raw = "\n".join("|".join(str(v) for v in row) for row in cur.fetchall())
            cur.execute(f"EXPLAIN {sql}")
            opcode_cost = float(len(cur.fetchall()))
        actual_ms = self.execute(sql, fetch=False).elapsed_ms if analyze else None
        return parse_sqlite_plan(raw, actual_time_ms=actual_ms, opcode_cost=opcode_cost)

    def index_metadata(self) -> dict[str, list[list[str]]]:
        """Return ``{table: [[leading_column, ...], ...]}`` for every index."""
        if self._conn is None:
            self.connect()
        result: dict[str, list[list[str]]] = {}
        if self.config.is_postgres:
            query = "SELECT tablename, indexdef FROM pg_indexes WHERE schemaname = 'public'"
            with _cursor(self._conn) as cur:
                cur.execute(query)
                for table, indexdef in cur.fetchall():
                    match = re.search(r"\(([^)]+)\)", indexdef)
                    if not match:
                        continue
                    cols = [c.strip().split()[0].strip('"') for c in match.group(1).split(",")]
                    result.setdefault(table, []).append(cols)
            return result

        with _cursor(self._conn) as cur:
            cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
            tables = [r[0] for r in cur.fetchall() if not r[0].startswith("sqlite_")]
            for table in tables:
                cur.execute(f"PRAGMA index_list('{table}')")
                for row in cur.fetchall():
                    idx_name = row[1]
                    cur.execute(f"PRAGMA index_info('{idx_name}')")
                    cols = [info[2] for info in cur.fetchall()]
                    if cols:
                        result.setdefault(table, []).append(cols)
        return result

    def table_stats(self) -> dict[str, int]:
        """Return approximate row counts per table."""
        if self._conn is None:
            self.connect()
        stats: dict[str, int] = {}
        if self.config.is_postgres:
            with _cursor(self._conn) as cur:
                cur.execute(
                    "SELECT relname, GREATEST(reltuples::bigint, 0) FROM pg_class "
                    "WHERE relkind = 'r' AND relnamespace = 'public'::regnamespace"
                )
                return {name: int(rows) for name, rows in cur.fetchall()}
        with _cursor(self._conn) as cur:
            cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
            tables = [r[0] for r in cur.fetchall() if not r[0].startswith("sqlite_")]
            for table in tables:
                cur.execute(f'SELECT COUNT(*) FROM "{table}"')
                stats[table] = int(cur.fetchone()[0])
        return stats

    def column_metadata(self) -> dict[str, list[str]]:
        """Return ``{table: [column, ...]}`` for schema-aware SQL rewrites."""
        if self._conn is None:
            self.connect()
        columns: dict[str, list[str]] = {}
        if self.config.is_postgres:
            with _cursor(self._conn) as cur:
                cur.execute(
                    "SELECT table_name, column_name FROM information_schema.columns "
                    "WHERE table_schema = 'public' ORDER BY ordinal_position"
                )
                for table, column in cur.fetchall():
                    columns.setdefault(table, []).append(column)
            return columns
        with _cursor(self._conn) as cur:
            cur.execute("SELECT name FROM sqlite_master WHERE type='table'")
            tables = [r[0] for r in cur.fetchall() if not r[0].startswith("sqlite_")]
            for table in tables:
                cur.execute(f'PRAGMA table_info("{table}")')
                columns[table] = [r[1] for r in cur.fetchall()]
        return columns

    def initialize_demo(self, force: bool = False) -> dict[str, int]:
        """Create the demo schema and seed deterministic sample data."""
        if self._conn is None:
            self.connect()
        if self.config.is_postgres:
            statements = [s.strip() for s in DEMO_SCHEMA_SQL.split(";") if s.strip()]
            with _cursor(self._conn) as cur:
                for stmt in statements:
                    cur.execute(stmt)
                existing = cur.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
                if force and existing:
                    for table in reversed(DEMO_TABLES):
                        cur.execute(f"TRUNCATE TABLE {table}")
                    existing = 0
                if not existing:
                    self._seed_postgres(cur)
                cur.execute("ANALYZE")
            return self.table_stats()

        with _cursor(self._conn) as cur:
            cur.executescript(DEMO_SCHEMA_SQL)
            existing = cur.execute("SELECT COUNT(*) FROM customers").fetchone()[0]
            if force and existing:
                for table in reversed(DEMO_TABLES):
                    cur.execute(f'DELETE FROM "{table}"')
                existing = 0
            if not existing:
                rows = generate_demo_rows()
                placeholders = {
                    "customers": "(?,?,?,?,?,?)",
                    "products": "(?,?,?,?,?)",
                    "orders": "(?,?,?,?,?)",
                    "order_items": "(?,?,?,?,?)",
                    "payments": "(?,?,?,?,?,?)",
                }
                for table, data in rows.items():
                    cur.executemany(f'INSERT INTO "{table}" VALUES {placeholders[table]}', data)
            cur.execute("ANALYZE")
        self._conn.commit()
        return self.table_stats()

    def _seed_postgres(self, cur: Any) -> None:
        rows = generate_demo_rows()
        cols = {
            "customers": "customer_id, name, email, country, tier, signup_date",
            "products": "product_id, name, category, unit_price, active",
            "orders": "order_id, customer_id, order_date, status, total_amount",
            "order_items": "item_id, order_id, product_id, quantity, unit_price",
            "payments": "payment_id, order_id, paid_at, method, amount, success",
        }
        for table, data in rows.items():
            ph = ",".join(["%s"] * len(data[0]))
            cur.executemany(f"INSERT INTO {table} ({cols[table]}) VALUES ({ph})", data)
