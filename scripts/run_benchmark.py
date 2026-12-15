"""Run the disruption-scenario benchmark and write JSON + Markdown results.

  PYTHONPATH=backend python scripts/run_benchmark.py                 # deterministic arms
  PYTHONPATH=backend python scripts/run_benchmark.py --live          # also live models, if a key is set
"""

from __future__ import annotations

import argparse
import json
import logging
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT)]

from app.evaluation.benchmark import BenchmarkRunner  # noqa: E402


def _fmt(value, digits=0):
    if value is None:
        return "—"
    if isinstance(value, float):
        return f"{value:,.{digits}f}"
    return f"{value:,}" if isinstance(value, int) else str(value)


def markdown(report: dict) -> str:
    lines = [f"# Benchmark results: {report['suite']}", "",
             f"Run: {report['started_at']} → {report['completed_at']}  ",
             f"Environment: Python {report['environment']['python']} on {report['environment']['platform']}  ",
             f"Live models available: {report['environment']['live_models_available']}", "",
             "## Planning scenarios", "",
             "| ID | Scenario | Arm | Expectation met | Recommended | Hard violations | Disruption shortage (units) | Additional cost | Total recovery cost | Recovery days | Latency ms | Model calls |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for row in report["scenarios"]:
        if row["kind"] != "planning":
            continue
        for arm in ("deterministic_baseline", "orchestrated_deterministic", "multi_agent_live"):
            result = row.get(arm, {})
            if result.get("status") == "NOT_RUN":
                lines.append(f"| {row['id']} | {row['name']} | {arm} | NOT RUN | — | — | — | — | — | — | — | — |")
                continue
            rec = result.get("recommended")
            label = "ABSTAIN (no feasible strategy)" if result.get("abstained") and not result.get("failed") else (
                "ERROR: " + result.get("error", "") if result.get("failed") else
                f"{rec['strategy_type']} {rec['suppliers']}")
            lines.append(
                f"| {row['id']} | {row['name']} | {arm} | {'yes' if result.get('passed') else 'NO'} | {label} | "
                f"{_fmt(rec['violations']) if rec else '—'} | {_fmt(rec['disruption_shortage_units']) if rec else '—'} | "
                f"{_fmt(rec['additional_cost'], 0) if rec else '—'} | {_fmt(rec['total_recovery_cost'], 0) if rec else '—'} | "
                f"{_fmt(rec['estimated_recovery_days']) if rec else '—'} | {_fmt(result.get('latency_ms'), 1)} | {_fmt(result.get('model_calls'))} |"
            )
    lines += ["", "## Process scenarios", "", "| ID | Scenario | Passed | Checks | Error |", "|---|---|---|---|---|"]
    for row in report["scenarios"]:
        if row["kind"] == "process":
            p = row["process"]
            checks = ", ".join(f"{k}={'✔' if v else '✘'}" for k, v in p["checks"].items())
            lines.append(f"| {row['id']} | {row['name']} | {'yes' if p['passed'] else 'NO'} | {checks} | {p['error'] or ''} |")
    lines += ["", "## Summary", "", "```json", json.dumps(report["summary"], indent=2), "```", ""]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--live", action="store_true", help="also run the live multi-agent arm when a key is set")
    parser.add_argument("--scenarios", default=str(ROOT / "benchmarks" / "scenarios.json"))
    parser.add_argument("--output", default=str(ROOT / "docs" / "benchmark"))
    args = parser.parse_args()
    logging.disable(logging.WARNING)
    report = BenchmarkRunner(Path(args.scenarios), live=args.live).run()
    out = Path(args.output)
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.json").write_text(json.dumps(report, indent=2, default=str))
    (out / "results.md").write_text(markdown(report))
    print(markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
