"""Curated sample queries and baseline/optimized pairs for the demo database."""

from __future__ import annotations

SAMPLE_QUERIES: dict[str, str] = {
    "Full-table product dump (SELECT *)": "SELECT * FROM products;",
    "Non-sargable date filter": (
        "SELECT order_id, customer_id, total_amount FROM orders "
        "WHERE DATE(order_date) = '2024-03-15' ORDER BY order_date;"
    ),
    "Leading wildcard search": (
        "SELECT customer_id, name, email FROM customers WHERE email LIKE '%@example.org';"
    ),
    "Correlated revenue subquery": (
        "SELECT c.customer_id, c.name, "
        "(SELECT SUM(o.total_amount) FROM orders o WHERE o.customer_id = c.customer_id) AS revenue "
        "FROM customers c ORDER BY revenue DESC LIMIT 25;"
    ),
    "Deep OFFSET pagination": (
        "SELECT order_id, order_date, status, total_amount FROM orders "
        "ORDER BY order_date, order_id LIMIT 20 OFFSET 2000;"
    ),
    "Function-wrapped filter + OR": (
        "SELECT * FROM orders WHERE LOWER(status) = 'paid' OR total_amount > 1000;"
    ),
    "Unindexed join + wildcard": (
        "SELECT * FROM order_items oi JOIN products p ON oi.product_id = p.product_id "
        "WHERE p.category = 'Electronics' ORDER BY oi.unit_price DESC;"
    ),
    "NOT IN anti-join": (
        "SELECT c.customer_id, c.name FROM customers c "
        "WHERE c.customer_id NOT IN (SELECT customer_id FROM orders);"
    ),
    "Correlated EXISTS filter": (
        "SELECT c.customer_id, c.name FROM customers c "
        "WHERE EXISTS (SELECT 1 FROM orders o WHERE o.customer_id = c.customer_id);"
    ),
}

OPTIMIZATION_PAIRS: list[dict[str, str]] = [
    {
        "name": "Sargable date range + explicit projection",
        "description": "Replace DATE(order_date) = ... with a half-open range and remove SELECT *.",
        "baseline": (
            "SELECT * FROM orders WHERE DATE(order_date) = '2024-03-15' "
            "ORDER BY order_date, order_id;"
        ),
        "optimized": (
            "SELECT order_id, customer_id, order_date, status, total_amount "
            "FROM orders WHERE order_date >= '2024-03-15' AND order_date < '2024-03-16' "
            "ORDER BY order_date, order_id LIMIT 100;"
        ),
        "suggested_ddl": "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_orders_date_id ON orders (order_date, order_id);",
    },
    {
        "name": "Correlated revenue subquery -> grouped JOIN",
        "description": "Compute revenue once per customer with a grouped join instead of per outer row.",
        "baseline": (
            "SELECT c.customer_id, c.name, "
            "(SELECT SUM(o.total_amount) FROM orders o WHERE o.customer_id = c.customer_id) AS revenue "
            "FROM customers c ORDER BY revenue DESC LIMIT 25;"
        ),
        "optimized": (
            "SELECT c.customer_id, c.name, COALESCE(r.revenue, 0) AS revenue "
            "FROM customers c "
            "LEFT JOIN (SELECT customer_id, SUM(total_amount) AS revenue FROM orders GROUP BY customer_id) r "
            "ON r.customer_id = c.customer_id "
            "ORDER BY revenue DESC LIMIT 25;"
        ),
        "suggested_ddl": "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_orders_customer_id ON orders (customer_id);",
    },
    {
        "name": "OFFSET -> keyset pagination",
        "description": (
            "Avoid scanning and discarding 2,000 preceding rows; the cursor "
            "('2023-12-12', 2185) is the last row of page 100 in the seeded demo data."
        ),
        "baseline": (
            "SELECT order_id, order_date, status, total_amount FROM orders "
            "ORDER BY order_date, order_id LIMIT 20 OFFSET 2000;"
        ),
        "optimized": (
            "SELECT order_id, order_date, status, total_amount FROM orders "
            "WHERE (order_date, order_id) > ('2023-12-12', 2185) "
            "ORDER BY order_date, order_id LIMIT 20;"
        ),
        "suggested_ddl": "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_orders_date_id ON orders (order_date, order_id);",
    },
    {
        "name": "Correlated EXISTS -> set-based JOIN",
        "description": "Replace per-row EXISTS checks with a single hash/sort-based distinct join.",
        "baseline": (
            "SELECT c.customer_id, c.name FROM customers c "
            "WHERE EXISTS (SELECT 1 FROM orders o WHERE o.customer_id = c.customer_id);"
        ),
        "optimized": (
            "SELECT DISTINCT c.customer_id, c.name FROM customers c "
            "JOIN orders o ON o.customer_id = c.customer_id;"
        ),
        "suggested_ddl": "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_orders_customer_id ON orders (customer_id);",
    },
]
