"""Shared data models used across QueryLens modules."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Finding:
    """A single detected anti-pattern or plan-level issue."""

    rule_id: str
    category: str
    severity: str  # CRITICAL | HIGH | MEDIUM | LOW | INFO
    title: str
    description: str
    recommendation: str
    source: str = "static"  # "static" | "plan"
    location: str = ""
    snippet: str = ""
    confidence: float = 1.0
    estimated_impact: str = "Medium"
    tags: list[str] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)

    @property
    def severity_rank(self) -> int:
        return {"CRITICAL": 5, "HIGH": 4, "MEDIUM": 3, "LOW": 2, "INFO": 1}.get(
            self.severity.upper(), 0
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_id": self.rule_id,
            "category": self.category,
            "severity": self.severity,
            "title": self.title,
            "description": self.description,
            "recommendation": self.recommendation,
            "source": self.source,
            "location": self.location,
            "snippet": self.snippet,
            "confidence": self.confidence,
            "estimated_impact": self.estimated_impact,
            "tags": self.tags,
            "metadata": self.metadata,
        }


@dataclass
class QueryResult:
    """Rows returned by an executed SELECT query."""

    columns: list[str]
    rows: list[tuple[Any, ...]]
    elapsed_ms: float
    truncated: bool = False

    @property
    def row_count(self) -> int:
        return len(self.rows)


@dataclass
class Recommendation:
    """An actionable optimization step derived from findings."""

    priority: int
    title: str
    detail: str
    estimated_impact: str
    effort: str
    category: str
    rule_ids: list[str] = field(default_factory=list)
    suggested_sql: str | None = None
    suggested_ddl: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "priority": self.priority,
            "title": self.title,
            "detail": self.detail,
            "estimated_impact": self.estimated_impact,
            "effort": self.effort,
            "category": self.category,
            "rule_ids": self.rule_ids,
            "suggested_sql": self.suggested_sql,
            "suggested_ddl": self.suggested_ddl,
        }
