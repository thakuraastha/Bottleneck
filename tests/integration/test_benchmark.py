"""The scenario benchmark must keep meeting its pre-registered expectations."""

from __future__ import annotations

from app.evaluation.benchmark import BenchmarkRunner
from tests.support import ROOT


def test_benchmark_expectations_hold_for_deterministic_arms() -> None:
    report = BenchmarkRunner(ROOT / "benchmarks" / "scenarios.json").run()
    assert len(report["scenarios"]) == 12
    for row in report["scenarios"]:
        if row["kind"] == "planning":
            for arm in ("deterministic_baseline", "orchestrated_deterministic"):
                assert row[arm]["passed"], (row["id"], arm, row[arm])
                assert not row[arm]["failed"], (row["id"], arm, row[arm].get("error"))
            assert row["multi_agent_live"]["status"] == "NOT_RUN"  # never fabricated
        else:
            assert row["process"]["passed"], (row["id"], row["process"])
    assert report["summary"]["deterministic_baseline"]["constraint_violations_in_recommendations"] == 0
