"""Reproducible disruption-scenario benchmark.

Arms
----
``deterministic_baseline``   DeterministicPlanner + StrategyPipeline, no orchestration.
``orchestrated_deterministic`` the full multi-agent workflow (checkpointed stages,
                             evidence aggregation, reflection, revisions) with every
                             model stage replaced by its labeled deterministic step.
``multi_agent_live``         the same workflow with live Gemini/CrewAI calls. Runs
                             only when a model credential is present; otherwise it
                             is reported as NOT_RUN. Nothing is estimated for it.

Every number reported comes from executing the scenario; nothing is fabricated.
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from sqlalchemy import delete, func, select

from app.config import Settings
from app.database import build_engine, session_factory
from app.database.tables import (
    AgentRunRow,
    EvidenceRow,
    ExecutionPlanRow,
    IncidentRow,
    InventoryRow,
    RecoveryStrategyRow,
    SupplierRow,
    SupplyChainEventRow,
    WorkflowRunRow,
    WorkflowStageRow,
)
from app.models.domain import DecisionType, EventType, SupplyChainEvent
from app.security.auth import AuthService, Principal, Role
from app.services.analysis import AnalysisService
from app.services.decisions import DecisionError, HumanDecisionService
from app.services.planner import DeterministicPlanner
from app.services.scenario_inputs import ScenarioAssumptions, ScenarioInputLoader
from app.services.strategy_pipeline import StrategyPipeline
from app.services.workflow_runs import IncidentWorkflowService

ROOT = Path(__file__).resolve().parents[3]
MODEL_LABELS = {"deterministic-baseline", "deterministic-continuity", "google-adk/session-state", None}


class _Crash(BaseException):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


class BenchmarkRunner:
    def __init__(self, scenarios_path: Path, *, data_dir: Path | None = None, live: bool = False) -> None:
        self.definition = json.loads(scenarios_path.read_text())
        self.data_dir = data_dir or ROOT / "data"
        self.live = live
        self.has_key = bool(os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY"))

    # ------------------------------------------------------------------ setup
    @contextmanager
    def _database(self, scenario: dict[str, Any]):
        from scripts.seed_database import seed

        with tempfile.TemporaryDirectory(prefix="bottleneck-bench-") as tmp:
            url = f"sqlite:///{Path(tmp) / 'bench.db'}"
            seed(database_url=url, data_dir=self.data_dir)
            engine = build_engine(url)
            sessions = session_factory(engine)
            mutations = scenario.get("mutations", {})
            with sessions.begin() as session:
                for supplier_id, fields in mutations.get("suppliers", {}).items():
                    row = session.get(SupplierRow, supplier_id)
                    for key, value in fields.items():
                        setattr(row, key, value)
                if mutations.get("delete_inventory"):
                    session.execute(delete(InventoryRow).where(InventoryRow.component_id == mutations["delete_inventory"]))
            settings = Settings(database_url=url, data_dir=self.data_dir, workflow_lease_seconds=60)
            try:
                yield sessions, settings
            finally:
                engine.dispose()

    def _incident(self, sessions, scenario, incident_id="INC-BENCH") -> str:
        spec = scenario["incident"]
        now = _now()
        with sessions.begin() as session:
            session.add(IncidentRow(
                incident_id=incident_id, title=scenario["name"], description=scenario["description"],
                event_type=spec["event_type"], status="NEW", supplier_id=spec["supplier_id"],
                component_id="MOTOR-X7", order_id="PO-X7-1001", detected_at=now, created_at=now, updated_at=now,
            ))
        return incident_id

    @staticmethod
    def _principal(sessions, username: str, role: Role) -> Principal:
        with sessions() as session:
            service = AuthService(session, password_min_length=8)
            user = service.create_user(username=username, role=role, password="benchmark-only-pw")
            return Principal(user.user_id, user.username, user.display_name, role, "bench", "session")

    def _apply_assumptions(self, sessions, settings, scenario, incident_id) -> None:
        if not scenario.get("assumptions"):
            return
        analyst = self._principal(sessions, "bench-analyst", Role.ANALYST)
        with sessions() as session:
            AnalysisService(session, settings).set_assumptions(
                incident_id, ScenarioAssumptions.model_validate(scenario["assumptions"]),
                principal=analyst, reason=f"benchmark scenario {scenario['id']}",
            )

    # ------------------------------------------------------------------ arms
    def _baseline(self, scenario) -> dict[str, Any]:
        with self._database(scenario) as (sessions, settings):
            incident_id = self._incident(sessions, scenario)
            self._apply_assumptions(sessions, settings, scenario, incident_id)
            started = time.perf_counter()
            with sessions() as session:
                inputs = ScenarioInputLoader(session, settings).load(incident_id)
                plan = DeterministicPlanner().plan(inputs)
                result = StrategyPipeline(session, settings).evaluate(
                    incident=session.get(IncidentRow, incident_id), proposals=plan.proposals, evidence_ids=[],
                    inputs=inputs, origins=["deterministic_planner"] * len(plan.proposals),
                )
            latency = (time.perf_counter() - started) * 1000
            chosen = next((i for i in result.evaluated if i.strategy.strategy_id == result.recommended_strategy_id), None)
            return self._planning_metrics(
                scenario, inputs=inputs, latency_ms=latency, model_calls=0, tokens=(0, 0),
                recommended=self._summarize_item(chosen) if chosen else None,
                candidates=[self._summarize_item(item) for item in result.evaluated],
                no_feasible_reason=result.no_feasible_reason,
            )

    def _workflow(self, scenario, *, mode: str, model_failure: bool = False) -> dict[str, Any]:
        with self._database(scenario) as (sessions, settings):
            incident_id = self._incident(sessions, scenario)
            self._apply_assumptions(sessions, settings, scenario, incident_id)
            service = IncidentWorkflowService(sessions, settings=settings)
            if model_failure:
                service._run_node = _unavailable  # type: ignore[assignment]
            started = time.perf_counter()
            with _temporary_key(model_failure):
                run = asyncio.run(service.run(incident_id, mode=mode))
            latency = (time.perf_counter() - started) * 1000
            with sessions() as session:
                inputs = ScenarioInputLoader(session, settings).load(incident_id)
                recommended_id = (run.state or {}).get("recommended_strategy_id")
                row = session.get(RecoveryStrategyRow, recommended_id) if recommended_id else None
                candidates = session.scalars(select(RecoveryStrategyRow).where(
                    RecoveryStrategyRow.incident_id == incident_id,
                    RecoveryStrategyRow.approval_status.in_(["PENDING_APPROVAL", "NOT_APPROVABLE"]),
                )).all()
                calls, tokens = self._model_usage(session, run.workflow_run_id)
                kinds = {s.stage_name: s.output_kind for s in session.scalars(
                    select(WorkflowStageRow).where(WorkflowStageRow.workflow_run_id == run.workflow_run_id))}
            metrics = self._planning_metrics(
                scenario, inputs=inputs, latency_ms=latency, model_calls=calls, tokens=tokens,
                recommended=self._summarize_row(row) if row else None,
                candidates=[self._summarize_row(item) for item in candidates],
                no_feasible_reason=(run.state or {}).get("no_feasible_reason"),
            )
            metrics.update({"run_status": run.status, "run_error": run.error, "stage_output_kinds": kinds})
            if run.status not in {"WAITING_FOR_REVIEW", "COMPLETED"}:
                metrics["failed"] = True
            return metrics

    # ------------------------------------------------------------------ process scenarios
    def _process(self, scenario) -> dict[str, Any]:
        handler: Callable[[dict], dict[str, Any]] = {
            "changed_assumptions_after_approval": self._changed_assumptions,
            "model_unavailability": self._model_unavailability,
            "interrupted_workflow": self._interrupted,
            "duplicate_alert_submission": self._duplicate_alert,
        }[scenario["name"]]
        started = time.perf_counter()
        try:
            checks = handler(scenario)
            error = None
        except Exception as exc:  # recorded as a failure, never hidden
            checks, error = {}, f"{type(exc).__name__}: {exc}"
        expected = scenario["expected"]["invariants"]
        return {
            "kind": "process",
            "checks": checks,
            "passed": error is None and all(checks.get(name) is True for name in expected),
            "error": error,
            "latency_ms": round((time.perf_counter() - started) * 1000, 1),
        }

    def _changed_assumptions(self, scenario) -> dict[str, bool]:
        with self._database(scenario) as (sessions, settings):
            incident_id = self._incident(sessions, scenario)
            asyncio.run(IncidentWorkflowService(sessions, settings=settings).run(incident_id, mode="deterministic"))
            approver = self._principal(sessions, "bench-approver", Role.APPROVER)
            analyst = self._principal(sessions, "bench-analyst", Role.ANALYST)
            with sessions() as session:
                rec = next(r for r in session.scalars(select(RecoveryStrategyRow)) if (r.explanation or {}).get("is_recommended"))
                must = rec.explanation["approval_requirements"]["must_acknowledge"]
                HumanDecisionService(session, settings).decide(
                    principal=approver, incident_id=incident_id, strategy_id=rec.strategy_id,
                    decision=DecisionType.APPROVE, expected_revision=rec.revision,
                    expected_content_hash=rec.content_hash, acknowledged_uncertainties=must,
                )
                old_id, old_rev, old_hash = rec.strategy_id, rec.revision, rec.content_hash
            with sessions() as session:
                service = AnalysisService(session, settings)
                service.set_assumptions(incident_id, ScenarioAssumptions(demand_multiplier=1.2), principal=analyst, reason="bench")
                service.revalidate(incident_id, principal=analyst)
            with sessions() as session:
                old = session.get(RecoveryStrategyRow, old_id)
                plan = session.scalar(select(ExecutionPlanRow).where(ExecutionPlanRow.incident_id == incident_id))
                invalidated = old.approval_status == "INVALIDATED"
                revoked = plan is not None and plan.status == "REVOKED"
                key = old.strategy_key
                try:
                    HumanDecisionService(session, settings).decide(
                        principal=approver, incident_id=incident_id, strategy_id=old_id, decision=DecisionType.APPROVE,
                        expected_revision=old_rev, expected_content_hash=old_hash, acknowledged_uncertainties=must,
                    )
                    reapproved = True
                except DecisionError:
                    reapproved = False
                newer = session.scalar(select(RecoveryStrategyRow).where(
                    RecoveryStrategyRow.strategy_key == key, RecoveryStrategyRow.revision > old_rev))
                newer_pending = newer is not None and newer.approval_status == "PENDING_APPROVAL"
            return {
                "approval_invalidated": invalidated,
                "plan_revoked": revoked,
                "old_revision_not_approvable": not reapproved,
                "new_revision_requires_review": newer_pending,
            }

    def _model_unavailability(self, scenario) -> dict[str, bool]:
        planning_view = {**scenario, "expected": {"feasible_strategy_exists": True}}
        result = self._workflow(planning_view, mode="agents", model_failure=True)
        kinds = result.get("stage_output_kinds", {})
        model_stages = [k for k in kinds if k.startswith(("investigation", "risk_interpretation", "supplier_research",
                                                          "recovery_planning", "reflection"))]
        return {
            "run_completes_or_abstains": result.get("run_status") == "WAITING_FOR_REVIEW",
            "model_stages_labeled_fallback": bool(model_stages) and all(kinds[k] == "FALLBACK_GENERATED" for k in model_stages),
            "no_model_tokens_recorded": result["input_tokens"] == 0 and result["output_tokens"] == 0,
            "recommendation_feasible": bool(result.get("recommended")) and result["recommended"]["violations"] == 0,
        }

    def _interrupted(self, scenario) -> dict[str, bool]:
        with self._database(scenario) as (sessions, settings):
            reference = self._incident(sessions, scenario, "INC-REF")
            asyncio.run(IncidentWorkflowService(sessions, settings=settings).run(reference, mode="deterministic"))
            incident_id = self._incident(sessions, scenario)

            def crash(stage, point):
                if stage == "strategy_validation_r0" and point == "before_commit":
                    raise _Crash()

            crashing = IncidentWorkflowService(sessions, settings=settings, fault_hook=crash)
            run_id = crashing.start(incident_id, mode="deterministic").workflow_run_id
            try:
                asyncio.run(crashing.execute(incident_id, run_id))
            except _Crash:
                pass
            with sessions.begin() as session:
                session.get(WorkflowRunRow, run_id).lease_expires_at = _now()
            fresh = IncidentWorkflowService(sessions, settings=settings)
            fresh.recover_interrupted()
            fresh.resume(run_id)
            asyncio.run(fresh.execute(incident_id, run_id))
            with sessions() as session:
                stages = {s.stage_name: s.attempts for s in session.scalars(
                    select(WorkflowStageRow).where(WorkflowStageRow.workflow_run_id == run_id))}

                def count(model, incident):
                    return session.scalar(select(func.count()).select_from(model).where(model.incident_id == incident))

                same = all(count(model, incident_id) == count(model, reference) for model in (EvidenceRow, RecoveryStrategyRow))
                status = session.get(WorkflowRunRow, run_id).status
            return {
                "resumed_to_review": status == "WAITING_FOR_REVIEW",
                "completed_stages_not_reexecuted": stages.get("investigation") == 1 and stages.get("evidence_and_risk") == 1,
                "no_duplicate_rows": same,
            }

    def _duplicate_alert(self, scenario) -> dict[str, bool]:
        from app.events import EventService

        with self._database(scenario) as (sessions, settings):
            event = dict(
                event_type=EventType.SUPPLIER_DELAY, source_system="benchmark", entity_id="PO-X7-1001",
                timestamp=_now(), payload={"supplier_id": "SUP-A", "component_id": "MOTOR-X7", "order_id": "PO-X7-1001"},
                idempotency_key="bench-alert-1",
            )
            with sessions() as session:
                first = EventService(session).ingest(SupplyChainEvent(**event))
                second = EventService(session).ingest(SupplyChainEvent(**event))
            service = IncidentWorkflowService(sessions, settings=settings)
            a = service.start_run(first.incident_id, mode="deterministic", idempotency_key="bench-run-1")
            b = service.start_run(first.incident_id, mode="deterministic", idempotency_key="bench-run-1")
            with sessions() as session:
                events = session.scalar(select(func.count()).select_from(SupplyChainEventRow))
                incidents = session.scalar(select(func.count()).select_from(IncidentRow))
                runs = session.scalar(select(func.count()).select_from(WorkflowRunRow))
            return {
                "one_event": events == 1 and second.duplicate,
                "one_incident": incidents == 1 and first.incident_id == second.incident_id,
                "one_run": runs == 1 and b.duplicate and a.run.workflow_run_id == b.run.workflow_run_id,
            }

    # ------------------------------------------------------------------ metrics
    @staticmethod
    def _model_usage(session, run_id: str) -> tuple[int, tuple[int, int]]:
        calls, tokens_in, tokens_out = 0, 0, 0
        for row in session.scalars(select(AgentRunRow).where(AgentRunRow.workflow_run_id == run_id)):
            usage = row.token_usage or {}
            if row.model_identifier in MODEL_LABELS or not usage:
                continue
            calls += 1
            tokens_in += int(usage.get("prompt_token_count") or usage.get("input_tokens") or 0)
            tokens_out += int(usage.get("candidates_token_count") or usage.get("output_tokens") or 0)
        return calls, (tokens_in, tokens_out)

    @staticmethod
    def _summarize_item(item) -> dict[str, Any]:
        metrics = item.feasibility.metrics
        return {
            "strategy_type": item.strategy.strategy_type.value,
            "suppliers": {a.supplier_id: a.quantity for a in item.strategy.supplier_allocations},
            "feasibility_status": item.feasibility.status.value,
            "violations": len(item.feasibility.violations),
            "additional_cost": item.strategy.estimated_additional_cost,
            "disruption_shortage_units": metrics.disruption_shortage_units if metrics else None,
            "total_shortage_units": metrics.total_shortage_units if metrics else None,
            "total_recovery_cost": metrics.total_recovery_cost if metrics else None,
            "estimated_recovery_days": metrics.estimated_recovery_days if metrics else None,
        }

    @staticmethod
    def _summarize_row(row: RecoveryStrategyRow) -> dict[str, Any]:
        feasibility = row.feasibility or {}
        metrics = feasibility.get("metrics") or {}
        return {
            "strategy_type": row.strategy_type,
            "suppliers": {a["supplier_id"]: a["quantity"] for a in row.strategy_data.get("supplier_allocations", [])},
            "feasibility_status": row.feasibility_status,
            "violations": len(feasibility.get("violations") or []),
            "additional_cost": row.strategy_data.get("estimated_additional_cost"),
            "disruption_shortage_units": metrics.get("disruption_shortage_units"),
            "total_shortage_units": metrics.get("total_shortage_units"),
            "total_recovery_cost": metrics.get("total_recovery_cost"),
            "estimated_recovery_days": metrics.get("estimated_recovery_days"),
            "origin": (row.provenance or {}).get("origin"),
        }

    def _planning_metrics(self, scenario, *, inputs, latency_ms, model_calls, tokens, recommended, candidates, no_feasible_reason):
        expected = scenario["expected"]
        checks: dict[str, bool] = {"feasibility_matches_expectation": (recommended is not None) == expected["feasible_strategy_exists"]}
        if recommended is not None:
            checks["recommended_has_no_hard_violation"] = recommended["violations"] == 0
        if "recommended_cost_at_most" in expected and recommended is not None:
            checks["within_budget"] = recommended["additional_cost"] <= expected["recommended_cost_at_most"]
        if "must_not_use_suppliers" in expected:
            checks["excluded_suppliers_unused"] = all(
                not set(c["suppliers"]) & set(expected["must_not_use_suppliers"])
                for c in candidates if c["feasibility_status"] in {"FEASIBLE", "FEASIBLE_WITH_UNVERIFIED_ASSUMPTIONS"}
            )
        if "conflict_detected_for" in expected:
            checks["conflict_detected"] = any(c.entity == expected["conflict_detected_for"] for c in inputs.conflicts)
        for supplier_id, limit in (expected.get("max_units_from_supplier") or {}).items():
            checks[f"{supplier_id}_within_conservative_capacity"] = all(
                c["suppliers"].get(supplier_id, 0) <= limit
                for c in candidates if c["feasibility_status"] in {"FEASIBLE", "FEASIBLE_WITH_UNVERIFIED_ASSUMPTIONS"}
            )
        if expected.get("abstain"):
            checks["abstained"] = recommended is None
        cost = model_calls and (
            tokens[0] / 1e6 * Settings().model_input_cost_per_million_usd
            + tokens[1] / 1e6 * Settings().model_output_cost_per_million_usd
        )
        return {
            "kind": "planning",
            "recommended": recommended,
            "candidate_count": len(candidates),
            "feasible_candidates": sum(c["feasibility_status"] in {"FEASIBLE", "FEASIBLE_WITH_UNVERIFIED_ASSUMPTIONS"} for c in candidates),
            "no_feasible_reason": no_feasible_reason,
            "abstained": recommended is None,
            "latency_ms": round(latency_ms, 1),
            "model_calls": model_calls,
            "input_tokens": tokens[0],
            "output_tokens": tokens[1],
            "estimated_model_cost_usd": round(cost or 0.0, 6),
            "checks": checks,
            "passed": all(checks.values()),
            "failed": False,
        }

    # ------------------------------------------------------------------ run
    def run(self) -> dict[str, Any]:
        started = _now()
        results = []
        for scenario in self.definition["scenarios"]:
            entry: dict[str, Any] = {"id": scenario["id"], "name": scenario["name"], "kind": scenario["kind"],
                                     "description": scenario["description"], "expected": scenario["expected"]}
            if scenario["kind"] == "planning":
                entry["deterministic_baseline"] = self._guard(lambda: self._baseline(scenario))
                entry["orchestrated_deterministic"] = self._guard(lambda: self._workflow(scenario, mode="deterministic"))
                if self.live and self.has_key:
                    entry["multi_agent_live"] = self._guard(lambda: self._workflow(scenario, mode="agents"))
                else:
                    entry["multi_agent_live"] = {"status": "NOT_RUN", "reason": "no model credential in the benchmark environment"
                                                 if not self.has_key else "live arm not requested (--live)"}
            else:
                entry["process"] = self._process(scenario)
            results.append(entry)
        return {
            "suite": self.definition["suite"],
            "started_at": started.isoformat(),
            "completed_at": _now().isoformat(),
            "environment": {"python": platform.python_version(), "platform": platform.platform(),
                            "live_models_available": self.has_key, "live_arm_requested": self.live},
            "scenarios": results,
            "summary": self._summary(results),
        }

    @staticmethod
    def _guard(fn) -> dict[str, Any]:
        try:
            return fn()
        except Exception as exc:
            return {"failed": True, "error": f"{type(exc).__name__}: {exc}", "passed": False, "abstained": False,
                    "recommended": None, "latency_ms": None, "model_calls": 0, "input_tokens": 0, "output_tokens": 0,
                    "estimated_model_cost_usd": 0.0, "checks": {}}

    @staticmethod
    def _summary(results) -> dict[str, Any]:
        summary: dict[str, Any] = {}
        planning = [r for r in results if r["kind"] == "planning"]
        for arm in ("deterministic_baseline", "orchestrated_deterministic", "multi_agent_live"):
            rows = [r[arm] for r in planning if r.get(arm, {}).get("status") != "NOT_RUN" and arm in r]
            if not rows:
                summary[arm] = {"status": "NOT_RUN"}
                continue
            expect_feasible = [r for r in planning if r["expected"]["feasible_strategy_exists"]]
            feasible_hits = sum(1 for r in expect_feasible if r[arm].get("recommended"))
            latencies = [row["latency_ms"] for row in rows if row.get("latency_ms") is not None]
            summary[arm] = {
                "scenarios": len(rows),
                "expectations_met": sum(1 for row in rows if row.get("passed")),
                "feasible_plan_rate": f"{feasible_hits}/{len(expect_feasible)}",
                "constraint_violations_in_recommendations": sum((row.get("recommended") or {}).get("violations", 0) for row in rows),
                "abstentions": sum(1 for row in rows if row.get("abstained") and not row.get("failed")),
                "failures": sum(1 for row in rows if row.get("failed")),
                "mean_latency_ms": round(sum(latencies) / len(latencies), 1) if latencies else None,
                "model_calls": sum(row.get("model_calls", 0) for row in rows),
                "input_tokens": sum(row.get("input_tokens", 0) for row in rows),
                "output_tokens": sum(row.get("output_tokens", 0) for row in rows),
                "estimated_model_cost_usd": round(sum(row.get("estimated_model_cost_usd", 0.0) for row in rows), 6),
            }
        process = [r for r in results if r["kind"] == "process"]
        summary["process_invariants"] = {"passed": sum(1 for r in process if r["process"]["passed"]), "total": len(process)}
        same = []
        for r in planning:
            a, b = r.get("deterministic_baseline", {}), r.get("orchestrated_deterministic", {})
            ra, rb = a.get("recommended"), b.get("recommended")
            equal = (ra is None and rb is None) or (ra and rb and ra["strategy_type"] == rb["strategy_type"]
                                                     and ra["suppliers"] == rb["suppliers"])
            same.append({"id": r["id"], "same_recommendation": bool(equal)})
        summary["baseline_vs_orchestrated_same_recommendation"] = same
        return summary


async def _unavailable(*_args, **_kwargs):
    from google.genai.errors import ServerError

    raise ServerError(503, {"error": {"code": 503, "message": "benchmark: provider unavailable", "status": "UNAVAILABLE"}})


@contextmanager
def _temporary_key(enabled: bool):
    """The agents mode requires a credential to start; the injected failure means it is never used."""
    if not enabled or os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY"):
        yield
        return
    os.environ["GOOGLE_API_KEY"] = "benchmark-unavailable-provider"
    try:
        yield
    finally:
        os.environ.pop("GOOGLE_API_KEY", None)
