"""Execution-plan parsing, statistics, visualization, and plan-based findings.

Supports PostgreSQL ``EXPLAIN (FORMAT JSON, ANALYZE, BUFFERS)`` and SQLite
``EXPLAIN QUERY PLAN``. Both are converted into the same :class:`PlanNode` tree
so downstream visualization and recommendation logic is backend-independent.
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass, field
from typing import Any

from .config import AnalysisConfig
from .models import Finding

SCAN_KEYWORDS = {"SEQ SCAN", "SCAN", "FULL SCAN", "TABLE SCAN"}
INDEX_KEYWORDS = {"INDEX SCAN", "INDEX ONLY SCAN", "INDEX RANGE SCAN", "BITMAP INDEX SCAN", "SEARCH"}
SORT_KEYWORDS = {"SORT", "TEMP B-TREE", "EXTERNAL MERGE SORT", " GROUP BY", "HASHAGGREGATE"}
JOIN_KEYWORDS = {"NESTED LOOP", "HASH JOIN", "MERGE JOIN"}


@dataclass
class PlanNode:
    """One operator in a query execution plan tree."""

    node_type: str
    relation: str | None = None
    index: str | None = None
    condition: str | None = None
    estimated_cost: float = 0.0
    estimated_rows: int = 0
    actual_rows: int | None = None
    actual_time_ms: float | None = None
    children: list["PlanNode"] = field(default_factory=list)
    extra: dict[str, Any] = field(default_factory=dict)

    def walk(self) -> list["PlanNode"]:
        nodes = [self]
        for child in self.children:
            nodes.extend(child.walk())
        return nodes

    @property
    def is_scan(self) -> bool:
        t = self.node_type.upper()
        return any(k in t for k in SCAN_KEYWORDS | INDEX_KEYWORDS)

    @property
    def is_index_scan(self) -> bool:
        return bool(self.index) or any(k in self.node_type.upper() for k in INDEX_KEYWORDS)

    @property
    def is_sequential_scan(self) -> bool:
        t = self.node_type.upper()
        return any(k in t for k in SCAN_KEYWORDS) and "INDEX" not in t and "SEARCH" not in t

    @property
    def is_sort(self) -> bool:
        return any(k in self.node_type.upper() for k in SORT_KEYWORDS)

    def label(self) -> str:
        parts = [self.node_type.upper()]
        if self.relation:
            parts.append(f"on {self.relation}")
        if self.index:
            parts.append(f"[{self.index}]")
        details = []
        if self.actual_rows is not None:
            details.append(f"rows={self.actual_rows:,}")
        elif self.estimated_rows:
            details.append(f"~rows={self.estimated_rows:,}")
        if self.actual_time_ms is not None:
            details.append(f"{self.actual_time_ms:.2f} ms")
        if details:
            parts.append("(" + ", ".join(details) + ")")
        return " ".join(parts)

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_type": self.node_type,
            "relation": self.relation,
            "index": self.index,
            "condition": self.condition,
            "estimated_cost": self.estimated_cost,
            "estimated_rows": self.estimated_rows,
            "actual_rows": self.actual_rows,
            "actual_time_ms": self.actual_time_ms,
            "extra": self.extra,
            "children": [c.to_dict() for c in self.children],
        }


@dataclass
class PlanStats:
    """Aggregated metrics extracted from a plan tree."""

    total_cost: float = 0.0
    actual_time_ms: float | None = None
    total_rows: int = 0
    scan_count: int = 0
    sequential_scan_count: int = 0
    index_scan_count: int = 0
    join_count: int = 0
    sort_count: int = 0
    spill_nodes: int = 0
    node_count: int = 0
    max_estimate_error: float = 1.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "total_cost": round(self.total_cost, 4),
            "actual_time_ms": round(self.actual_time_ms, 4) if self.actual_time_ms is not None else None,
            "total_rows": self.total_rows,
            "scan_count": self.scan_count,
            "sequential_scan_count": self.sequential_scan_count,
            "index_scan_count": self.index_scan_count,
            "join_count": self.join_count,
            "sort_count": self.sort_count,
            "spill_nodes": self.spill_nodes,
            "node_count": self.node_count,
            "max_estimate_error": round(self.max_estimate_error, 2),
        }


@dataclass
class ExecutionPlan:
    """Parsed execution plan plus raw text for auditability."""

    backend: str
    raw: str
    root: PlanNode
    stats: PlanStats

    def to_dict(self) -> dict[str, Any]:
        return {
            "backend": self.backend,
            "raw": self.raw,
            "root": self.root.to_dict(),
            "stats": self.stats.to_dict(),
        }


def compute_plan_stats(root: PlanNode, actual_time_ms: float | None = None) -> PlanStats:
    """Summarize a plan tree."""
    nodes = root.walk()
    stats = PlanStats(
        total_cost=max((n.estimated_cost for n in nodes), default=0.0),
        actual_time_ms=actual_time_ms,
        total_rows=root.actual_rows if root.actual_rows is not None else root.estimated_rows,
        node_count=len(nodes),
    )
    for node in nodes:
        if node.is_scan:
            stats.scan_count += 1
        if node.is_sequential_scan:
            stats.sequential_scan_count += 1
        if node.is_index_scan:
            stats.index_scan_count += 1
        if any(k in node.node_type.upper() for k in JOIN_KEYWORDS):
            stats.join_count += 1
        if node.is_sort:
            stats.sort_count += 1
        extra_text = " ".join(str(v) for v in node.extra.values()).lower()
        if "external merge" in extra_text or "temp" in extra_text or "spill" in extra_text:
            stats.spill_nodes += 1
        if node.estimated_rows and node.actual_rows is not None:
            ratio = max(
                node.actual_rows / max(node.estimated_rows, 1),
                node.estimated_rows / max(node.actual_rows, 1),
            )
            stats.max_estimate_error = max(stats.max_estimate_error, ratio)
    return stats


def parse_postgres_json_plan(raw_json: str, actual_time_ms: float | None = None) -> ExecutionPlan:
    """Parse PostgreSQL ``EXPLAIN (FORMAT JSON)`` output."""
    payload = json.loads(raw_json)
    if isinstance(payload, list):
        payload = payload[0] if payload else {}
    plan = payload.get("Plan", {})

    def build(node: dict) -> PlanNode:
        node_type = node.get("Node Type", "Unknown")
        relation = node.get("Relation Name")
        if relation and node.get("Schema"):
            relation = f"{node['Schema']}.{relation}"
        plans = node.get("Plans") or []
        return PlanNode(
            node_type=node_type,
            relation=relation,
            index=node.get("Index Name"),
            condition=node.get("Filter") or node.get("Index Cond") or node.get("Hash Cond"),
            estimated_cost=float(node.get("Total Cost", 0.0) or 0.0),
            estimated_rows=int(node.get("Plan Rows", 0) or 0),
            actual_rows=int(node["Actual Rows"]) if "Actual Rows" in node else None,
            actual_time_ms=(
                round(float(node["Actual Total Time"]), 4) if "Actual Total Time" in node else None
            ),
            children=[build(child) for child in plans],
            extra={k: v for k, v in node.items() if k not in {"Plans", "Node Type", "Relation Name"}},
        )

    root = build(plan)
    if actual_time_ms is None and "Execution Time" in payload:
        actual_time_ms = float(payload["Execution Time"])
    return ExecutionPlan(
        backend="postgres",
        raw=raw_json,
        root=root,
        stats=compute_plan_stats(root, actual_time_ms),
    )


SQLITE_DETAIL = re.compile(r"^(SCAN|SEARCH)\s+(\S+)(?:\s+USING\s+(?:COVERING\s+)?INDEX\s+(\S+))?")
SQLITE_INDEX_COND = re.compile(r"\(([^()]*)\)\s*$")


def parse_sqlite_plan(raw_text: str, actual_time_ms: float | None = None, opcode_cost: float = 0.0) -> ExecutionPlan:
    """Parse SQLite ``EXPLAIN QUERY PLAN`` rows into a plan tree."""
    nodes: dict[int, PlanNode] = {}
    parent_of: dict[int, int] = {}

    for line in raw_text.strip().splitlines():
        parts = line.split("|", 3)
        if len(parts) < 4:
            continue
        try:
            node_id, parent_id = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        detail = parts[3].strip()

        match = SQLITE_DETAIL.match(detail)
        if match:
            verb, table, index = match.groups()
            node_type = "SEARCH USING INDEX" if verb == "SEARCH" else "SCAN TABLE"
            cond_match = SQLITE_INDEX_COND.search(detail)
            node = PlanNode(
                node_type=node_type,
                relation=table,
                index=index,
                condition=cond_match.group(1) if cond_match else None,
                estimated_cost=round(opcode_cost / 10.0, 2),
                actual_time_ms=actual_time_ms,
            )
        elif "USE TEMP B-TREE" in detail.upper():
            node = PlanNode(
                node_type="USE TEMP B-TREE",
                condition=detail,
                estimated_cost=round(opcode_cost / 10.0, 2),
                extra={"spill": "temp b-tree"},
            )
        elif "MULTI-INDEX OR" in detail.upper():
            node = PlanNode(node_type="MULTI-INDEX OR", condition=detail)
        elif "CORRELATED SCALAR SUBQUERY" in detail.upper():
            node = PlanNode(node_type="CORRELATED SUBQUERY", condition=detail)
        else:
            node = PlanNode(node_type=detail.upper()[:60], condition=detail)

        nodes[node_id] = node
        parent_of[node_id] = parent_id

    if not nodes:
        root = PlanNode(node_type="UNKNOWN", condition=raw_text.strip())
    else:
        # SQLite roots reference parent id 0, which is not a real plan node.
        nodes[0] = PlanNode(node_type="QUERY PLAN")
        parent_of.setdefault(0, -1)
        root = nodes[0]
        for nid, pid in sorted(parent_of.items()):
            if nid == 0 or nid not in nodes:
                continue
            nodes.get(pid, root).children.append(nodes[nid])

    return ExecutionPlan(
        backend="sqlite",
        raw=raw_text,
        root=root,
        stats=compute_plan_stats(root, actual_time_ms),
    )


def render_ascii(node: PlanNode, indent: int = 0) -> str:
    """Render a plan tree as indented text."""
    prefix = "  " * indent + ("-> " if indent else "")
    lines = [f"{prefix}{node.label()}"]
    for child in node.children:
        lines.append(render_ascii(child, indent + 1))
    return "\n".join(lines)


def render_mermaid(node: PlanNode) -> str:
    """Render a plan tree as a Mermaid flowchart."""
    lines = ["flowchart TD"]
    counter = [0]

    def visit(current: PlanNode) -> str:
        idx = counter[0]
        counter[0] += 1
        node_id = f"N{idx}"
        label = html.escape(current.label()).replace('"', "'")
        shape = f'{"{{" if current.is_sequential_scan else "["}"{label}"{"}" if current.is_sequential_scan else "]"}'
        lines.append(f"  {node_id}{shape}")
        for child in current.children:
            child_id = visit(child)
            lines.append(f"  {node_id} --> {child_id}")
        return node_id

    visit(node)
    return "\n".join(lines)


def render_svg(root: PlanNode, width: int = 1100) -> str:
    """Render a self-contained SVG tree diagram (no external dependencies)."""
    box_w, box_h, h_gap, v_gap = 250, 58, 55, 32
    positions: dict[int, tuple[float, float]] = {}
    leaf_counter = [0]

    def layout(node: PlanNode, depth: int) -> float:
        if not node.children:
            y = leaf_counter[0] * (box_h + v_gap) + 20
            leaf_counter[0] += 1
        else:
            child_ys = [layout(c, depth + 1) for c in node.children]
            y = (min(child_ys) + max(child_ys)) / 2
        x = depth * (box_w + h_gap) + 20
        positions[id(node)] = (x, y)
        return y

    layout(root, 0)
    max_depth = max((x for x, _ in positions.values()), default=0)
    svg_width = max(width, int(max_depth + box_w + 40))
    svg_height = int(leaf_counter[0] * (box_h + v_gap) + 40)

    def colors(node: PlanNode) -> tuple[str, str]:
        if node.is_sequential_scan:
            return "#fee2e2", "#dc2626"
        if node.is_sort:
            return "#ede9fe", "#7c3aed"
        if node.is_index_scan:
            return "#dbeafe", "#2563eb"
        if any(k in node.node_type.upper() for k in JOIN_KEYWORDS):
            return "#dcfce7", "#16a34a"
        return "#f1f5f9", "#475569"

    def wrap(text: str, max_chars: int = 34) -> list[str]:
        words, lines, current = text.split(), [], ""
        for word in words:
            if len(current) + len(word) + 1 > max_chars and current:
                lines.append(current)
                current = word
            else:
                current = f"{current} {word}".strip()
        if current:
            lines.append(current)
        return lines[:2]

    parts = [
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{svg_width}" height="{svg_height}" '
        f'viewBox="0 0 {svg_width} {svg_height}" font-family="Segoe UI, Arial, sans-serif">'
    ]
    for node in root.walk():
        x, y = positions[id(node)]
        for child in node.children:
            cx, cy = positions[id(child)]
            parts.append(
                f'<path d="M {x + box_w:.1f} {y + box_h / 2:.1f} '
                f'C {x + box_w + h_gap / 2:.1f} {y + box_h / 2:.1f}, '
                f'{cx - h_gap / 2:.1f} {cy + box_h / 2:.1f}, '
                f'{cx:.1f} {cy + box_h / 2:.1f}" fill="none" stroke="#94a3b8" stroke-width="1.8"/>'
            )
    for node in root.walk():
        x, y = positions[id(node)]
        fill, stroke = colors(node)
        parts.append(
            f'<rect x="{x:.1f}" y="{y:.1f}" width="{box_w}" height="{box_h}" rx="8" '
            f'fill="{fill}" stroke="{stroke}" stroke-width="1.5"/>'
        )
        for i, line in enumerate(wrap(node.label())):
            parts.append(
                f'<text x="{x + 10:.1f}" y="{y + 24 + i * 17:.1f}" font-size="11.5" '
                f'fill="#0f172a">{html.escape(line)}</text>'
            )
    parts.append("</svg>")
    return "".join(parts)


class PlanAnalyzer:
    """Turn plan-tree anti-patterns into :class:`Finding` objects."""

    def __init__(self, config: AnalysisConfig | None = None):
        self.config = config or AnalysisConfig()

    def analyze(self, plan: ExecutionPlan, table_stats: dict[str, int] | None = None) -> list[Finding]:
        table_stats = table_stats or {}
        findings: list[Finding] = []
        nodes = plan.root.walk()

        for node in nodes:
            rows = table_stats.get(node.relation or "", node.actual_rows or node.estimated_rows)
            if node.is_sequential_scan and rows >= self.config.seq_scan_min_rows:
                findings.append(
                    Finding(
                        rule_id="PLAN001",
                        category="Execution Plan",
                        severity="HIGH",
                        title=f"Sequential scan on {node.relation or 'unknown'} (~{rows:,} rows)",
                        description="The planner chose a full table scan instead of an index lookup.",
                        recommendation="Add a selective index on the filter/join column or narrow the predicate.",
                        source="plan",
                        location=node.label(),
                        estimated_impact="High",
                        tags=["seq-scan", "index"],
                    )
                )
            if node.is_sort and (
                node.estimated_rows >= self.config.sort_min_rows or "temp" in str(node.extra).lower()
            ):
                findings.append(
                    Finding(
                        rule_id="PLAN002",
                        category="Execution Plan",
                        severity="MEDIUM",
                        title="Large or on-disk sort operation",
                        description="A sort/hash step over many rows increases CPU and may spill to disk.",
                        recommendation="Add an index matching ORDER BY / GROUP BY or reduce the sorted row count with a selective predicate.",
                        source="plan",
                        location=node.label(),
                        estimated_impact="Medium",
                        tags=["sort", "spill"],
                    )
                )
            if "NESTED LOOP" in node.node_type.upper() and len(node.children) >= 2:
                outer = node.children[0].actual_rows or node.children[0].estimated_rows
                inner = node.children[1].actual_rows or node.children[1].estimated_rows
                if outer * inner > self.config.nested_loop_row_product_threshold:
                    findings.append(
                        Finding(
                            rule_id="PLAN003",
                            category="Execution Plan",
                            severity="HIGH",
                            title=f"Nested loop with large row product ({outer:,} x {inner:,})",
                            description="Repeated inner lookups dominate runtime; a hash or merge join may be preferable.",
                            recommendation="Ensure the inner side has an index on the join key, or update stats to allow a hash join.",
                            source="plan",
                            location=node.label(),
                            estimated_impact="High",
                            tags=["nested-loop", "join"],
                        )
                    )
            if node.estimated_rows and node.actual_rows is not None:
                ratio = max(
                    node.actual_rows / max(node.estimated_rows, 1),
                    node.estimated_rows / max(node.actual_rows, 1),
                )
                if ratio >= self.config.estimate_mismatch_factor and (node.actual_rows or node.estimated_rows) >= 100:
                    findings.append(
                        Finding(
                            rule_id="PLAN004",
                            category="Execution Plan",
                            severity="MEDIUM",
                            title=f"Cardinality estimate off by {ratio:.1f}x",
                            description="Stale or missing statistics can cause the planner to pick a bad join order or join type.",
                            recommendation="Run ANALYZE (PostgreSQL) / ANALYZE (SQLite) and revisit multi-column statistics.",
                            source="plan",
                            location=node.label(),
                            estimated_impact="Medium",
                            tags=["statistics"],
                        )
                    )
            if "EXTERNAL MERGE" in str(node.extra).lower() or "spill" in str(node.extra).lower():
                findings.append(
                    Finding(
                        rule_id="PLAN005",
                        category="Execution Plan",
                        severity="HIGH",
                        title="Plan spills intermediate results to disk",
                        description="Disk spills turn an in-memory operation into slow random I/O.",
                        recommendation="Increase work_mem for PostgreSQL or reduce the intermediate row count.",
                        source="plan",
                        location=node.label(),
                        estimated_impact="High",
                        tags=["spill", "memory"],
                    )
                )

        actual_ms = plan.stats.actual_time_ms
        if actual_ms is not None and actual_ms >= self.config.expensive_query_ms:
            findings.append(
                Finding(
                    rule_id="PLAN006",
                    category="Execution Plan",
                    severity="HIGH" if actual_ms >= 500 else "MEDIUM",
                    title=f"Query took {actual_ms:.1f} ms to execute",
                    description=f"Measured wall-clock time exceeds the {self.config.expensive_query_ms:.0f} ms threshold.",
                    recommendation="Address the static and plan findings above, then re-measure with EXPLAIN ANALYZE.",
                    source="plan",
                    location="Root",
                    estimated_impact="High",
                    tags=["latency"],
                    metadata={"actual_time_ms": round(actual_ms, 3)},
                )
            )

        seen: set[tuple[str, str]] = set()
        unique = []
        for finding in findings:
            key = (finding.rule_id, finding.location)
            if key not in seen:
                seen.add(key)
                unique.append(finding)
        return sorted(unique, key=lambda f: f.severity_rank, reverse=True)
