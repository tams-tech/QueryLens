"""Baseline vs. optimized query performance comparison."""

from __future__ import annotations

import hashlib
import statistics
from dataclasses import dataclass, field

from .database import QueryExecutor, ensure_read_only
from .explain import ExecutionPlan


@dataclass
class ComparisonResult:
    """Measured timing and plan deltas between two semantically equivalent queries."""

    name: str
    baseline_sql: str
    optimized_sql: str
    baseline_timings_ms: list[float]
    optimized_timings_ms: list[float]
    baseline_median_ms: float
    optimized_median_ms: float
    speedup: float
    time_saved_pct: float
    baseline_cost: float
    optimized_cost: float
    cost_reduction_pct: float
    baseline_plan: ExecutionPlan
    optimized_plan: ExecutionPlan
    outputs_match: bool | None = None
    baseline_rows: int = 0
    optimized_rows: int = 0
    verdict: str = ""
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "baseline_sql": self.baseline_sql,
            "optimized_sql": self.optimized_sql,
            "baseline_median_ms": round(self.baseline_median_ms, 4),
            "optimized_median_ms": round(self.optimized_median_ms, 4),
            "baseline_timings_ms": [round(t, 4) for t in self.baseline_timings_ms],
            "optimized_timings_ms": [round(t, 4) for t in self.optimized_timings_ms],
            "speedup": round(self.speedup, 2),
            "time_saved_pct": round(self.time_saved_pct, 1),
            "baseline_cost": round(self.baseline_cost, 2),
            "optimized_cost": round(self.optimized_cost, 2),
            "cost_reduction_pct": round(self.cost_reduction_pct, 1),
            "baseline_rows": self.baseline_rows,
            "optimized_rows": self.optimized_rows,
            "outputs_match": self.outputs_match,
            "verdict": self.verdict,
            "notes": self.notes,
            "baseline_plan_stats": self.baseline_plan.stats.to_dict(),
            "optimized_plan_stats": self.optimized_plan.stats.to_dict(),
        }

    def to_markdown(self) -> str:
        lines = [
            f"### {self.name}",
            "",
            f"- Baseline median: **{self.baseline_median_ms:.2f} ms** "
            f"(planner cost {self.baseline_cost:,.2f})",
            f"- Optimized median: **{self.optimized_median_ms:.2f} ms** "
            f"(planner cost {self.optimized_cost:,.2f})",
            f"- Speedup: **{self.speedup:.2f}x** ({self.time_saved_pct:.1f}% faster)",
            f"- Verdict: {self.verdict}",
        ]
        if self.outputs_match is False:
            lines.append("- ⚠️ Result sets differ — verify semantic equivalence before adopting the rewrite.")
        return "\n".join(lines)


class QueryComparator:
    """Execute two queries repeatedly and compare timings, plans, and results."""

    def __init__(self, executor: QueryExecutor, runs: int = 5, warmup: int = 1, check_outputs: bool = True):
        self.executor = executor
        self.runs = max(1, runs)
        self.warmup = max(0, warmup)
        self.check_outputs = check_outputs

    def compare(self, baseline_sql: str, optimized_sql: str, name: str = "Comparison") -> ComparisonResult:
        ensure_read_only(baseline_sql, self.executor.config.dialect or self.executor.backend)
        ensure_read_only(optimized_sql, self.executor.config.dialect or self.executor.backend)

        baseline_timings = self._measure(baseline_sql)
        optimized_timings = self._measure(optimized_sql)
        base_median = statistics.median(baseline_timings)
        opt_median = statistics.median(optimized_timings)
        speedup = base_median / opt_median if opt_median > 0 else float("inf")

        base_plan = self.executor.explain(baseline_sql, analyze=True)
        opt_plan = self.executor.explain(optimized_sql, analyze=True)
        base_cost = base_plan.stats.total_cost
        opt_cost = opt_plan.stats.total_cost
        cost_reduction = ((base_cost - opt_cost) / base_cost * 100) if base_cost > 0 else 0.0

        outputs_match: bool | None = None
        baseline_rows, optimized_rows = 0, 0
        if self.check_outputs:
            previous_limit = self.executor.config.max_result_rows
            self.executor.config.max_result_rows = 100_000
            try:
                base_res = self.executor.execute(baseline_sql, fetch=True)
                opt_res = self.executor.execute(optimized_sql, fetch=True)
            finally:
                self.executor.config.max_result_rows = previous_limit
            baseline_rows, optimized_rows = base_res.row_count, opt_res.row_count
            base_digest = hashlib.sha256(
                repr((base_res.columns, sorted(base_res.rows, key=repr))).encode()
            ).hexdigest()
            opt_digest = hashlib.sha256(
                repr((opt_res.columns, sorted(opt_res.rows, key=repr))).encode()
            ).hexdigest()
            outputs_match = base_digest == opt_digest

        verdict = self._verdict(speedup, cost_reduction, outputs_match)
        notes = []
        if outputs_match is False:
            notes.append("Result sets differ; the optimized query may not be semantically equivalent.")
        if base_median < 1.0:
            notes.append("Absolute timings are sub-millisecond; compare planner cost and repeat with larger data for confidence.")
        return ComparisonResult(
            name=name,
            baseline_sql=baseline_sql,
            optimized_sql=optimized_sql,
            baseline_timings_ms=baseline_timings,
            optimized_timings_ms=optimized_timings,
            baseline_median_ms=base_median,
            optimized_median_ms=opt_median,
            speedup=speedup,
            time_saved_pct=(1 - opt_median / base_median) * 100 if base_median > 0 else 0.0,
            baseline_cost=base_cost,
            optimized_cost=opt_cost,
            cost_reduction_pct=cost_reduction,
            baseline_plan=base_plan,
            optimized_plan=opt_plan,
            outputs_match=outputs_match,
            baseline_rows=baseline_rows,
            optimized_rows=optimized_rows,
            verdict=verdict,
            notes=notes,
        )

    def _measure(self, sql: str) -> list[float]:
        for _ in range(self.warmup):
            self.executor.execute(sql, fetch=False)
        return [self.executor.execute(sql, fetch=False).elapsed_ms for _ in range(self.runs)]

    @staticmethod
    def _verdict(speedup: float, cost_reduction: float, outputs_match: bool | None) -> str:
        if outputs_match is False:
            return "Not equivalent — do not adopt without reviewing results"
        if speedup >= 1.5 or cost_reduction >= 30:
            return "Significant improvement"
        if speedup >= 1.1 or cost_reduction >= 10:
            return "Modest improvement"
        return "No measurable gain on this dataset"
