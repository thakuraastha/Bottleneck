"""Assumption management, deterministic re-validation, and sensitivity analysis."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any
from uuid import NAMESPACE_URL, uuid4, uuid5

from fastapi.encoders import jsonable_encoder
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.config import Settings
from app.database.tables import (
    AssumptionSetRow,
    IncidentRow,
    RecoveryStrategyRow,
    ReflectionRunRow,
    SensitivityRunRow,
    WorkflowRunRow,
    WorkflowStageRow,
)
from app.models.domain import IncidentStatus
from app.models.investigations import ProposedAllocation, ProposedStrategy
from app.security.auth import Principal, record_audit
from app.services.planner import DeterministicPlanner
from app.services.scenario_inputs import ScenarioAssumptions, ScenarioInputLoader, ScenarioInputs
from app.services.strategy_pipeline import StrategyPipeline, StrategyPipelineResult  # noqa: F401
from app.services.strategy_revisions import ApprovalStatus, StrategyRevisionService


class AnalysisConflictError(RuntimeError):
    pass


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def merge_assumptions(base: ScenarioAssumptions, overrides: ScenarioAssumptions) -> ScenarioAssumptions:
    """Apply explicitly-set override fields on top of ``base``; dict fields merge per key."""
    data = base.model_dump()
    for name in overrides.model_fields_set:
        value = getattr(overrides, name)
        if isinstance(value, dict):
            data[name] = {**data.get(name, {}), **value}
        else:
            data[name] = value
    return ScenarioAssumptions.model_validate(data)


def existing_proposals(session: Session, incident_id: str) -> tuple[list[ProposedStrategy], list[str]]:
    """Latest revision of every known strategy, rebuilt as proposals for re-evaluation."""
    rows = session.scalars(
        select(RecoveryStrategyRow)
        .where(RecoveryStrategyRow.incident_id == incident_id, RecoveryStrategyRow.strategy_key.is_not(None))
        .order_by(RecoveryStrategyRow.strategy_key, RecoveryStrategyRow.revision.desc())
    ).all()
    latest: dict[str, RecoveryStrategyRow] = {}
    for row in rows:
        latest.setdefault(row.strategy_key, row)
    proposals, origins = [], []
    for row in latest.values():
        data = row.strategy_data or {}
        proposals.append(ProposedStrategy(
            strategy_type=row.strategy_type,
            allocations=[
                ProposedAllocation(supplier_id=a["supplier_id"], quantity=a["quantity"], expedite=a.get("expedite", False))
                for a in data.get("supplier_allocations", [])
            ],
            rationale=(row.provenance or {}).get("rationale") or "re-evaluation of an existing strategy",
            assumptions=data.get("assumptions", []),
            supporting_evidence_ids=row.evidence_refs or [],
        ))
        origins.append((row.provenance or {}).get("origin", "unspecified"))
    return proposals, origins


class AnalysisService:
    def __init__(self, session: Session, settings: Settings) -> None:
        self.session = session
        self.settings = settings
        self.loader = ScenarioInputLoader(session, settings)

    # ------------------------------------------------------------- assumptions
    def current_assumptions(self, incident_id: str) -> dict[str, Any]:
        row = self.loader.active_assumption_set(incident_id)
        inputs = self.loader.load(incident_id)
        return {
            "incident_id": incident_id,
            "version": row.version if row else 0,
            "assumptions": (row.assumptions if row else ScenarioAssumptions().model_dump()),
            "created_by": row.created_by if row else None,
            "created_at": row.created_at if row else None,
            "input_version": inputs.input_version(),
            "constraint_version": inputs.constraint_version(),
            "basis": inputs.basis,
            "conflicts": [conflict.model_dump(mode="json") for conflict in inputs.conflicts],
            "missing_data": inputs.missing_data,
        }

    def set_assumptions(
        self, incident_id: str, assumptions: ScenarioAssumptions, *, principal: Principal, reason: str | None
    ) -> dict[str, Any]:
        if self.session.get(IncidentRow, incident_id) is None:
            raise LookupError(f"incident not found: {incident_id}")
        current = self.loader.active_assumption_set(incident_id)
        version = (current.version if current else 0) + 1
        self.session.execute(
            update(AssumptionSetRow)
            .where(AssumptionSetRow.incident_id == incident_id, AssumptionSetRow.active.is_(True))
            .values(active=False)
        )
        self.session.add(AssumptionSetRow(
            assumption_set_id=str(uuid4()), incident_id=incident_id, version=version,
            assumptions=assumptions.model_dump(mode="json"), active=True,
            created_by=principal.user_id, reason=reason, created_at=utc_now(),
        ))
        self.session.flush()
        inputs = self.loader.load(incident_id)
        invalidated = StrategyRevisionService(self.session).invalidate_stale(
            incident_id,
            input_version=inputs.input_version(),
            constraint_version=inputs.constraint_version(),
            reason=f"assumptions changed to version {version} by {principal.display_name}",
        )
        record_audit(
            self.session, user_id=principal.user_id, role=principal.role.value, action="assumptions.set",
            outcome="ALLOWED", target=incident_id,
            detail={"version": version, "invalidated_strategy_ids": invalidated, "reason": reason}, commit=False,
        )
        try:
            self.session.commit()
        except IntegrityError as exc:
            self.session.rollback()
            raise AnalysisConflictError("assumptions were changed concurrently; reload and retry") from exc
        return {"version": version, "invalidated_strategy_ids": invalidated, "input_version": inputs.input_version()}

    # ------------------------------------------------------------- re-validation
    def revalidate(
        self,
        incident_id: str,
        *,
        principal: Principal | None,
        extra_proposals: list[ProposedStrategy] | None = None,
        reason: str = "revalidation",
    ) -> dict[str, Any]:
        """Deterministically re-evaluate known strategies (plus any analyst proposal)
        under current inputs, producing new revisions where content changed."""
        incident = self.session.get(IncidentRow, incident_id)
        if incident is None:
            raise LookupError(f"incident not found: {incident_id}")
        if not incident.component_id or not incident.order_id or not incident.supplier_id:
            raise AnalysisConflictError("incident lacks the identifiers required for strategy evaluation")
        now = utc_now()
        run_id = str(uuid4())
        run = WorkflowRunRow(
            workflow_run_id=run_id, incident_id=incident_id, status="RUNNING",
            state={"phase": "REVALIDATION", "phase_label": reason, "progress_percent": 50, "mode": "revalidation"},
            started_at=now, mode="revalidation", requested_by=principal.user_id if principal else None, attempt=1,
        )
        self.session.add(run)
        try:
            self.session.flush()
        except IntegrityError as exc:
            self.session.rollback()
            raise AnalysisConflictError("another workflow run is active for this incident") from exc

        inputs = self.loader.load(incident_id)
        proposals, origins = existing_proposals(self.session, incident_id)
        planner = DeterministicPlanner().plan(inputs)
        proposals += planner.proposals
        origins += ["deterministic_planner"] * len(planner.proposals)
        authored: set[int] = set()
        for proposal in extra_proposals or []:
            authored.add(len(proposals))
            proposals.append(proposal)
            origins.append("analyst")
        # Analyst proposals first so de-duplication keeps their authorship.
        order = sorted(range(len(proposals)), key=lambda index: (index not in authored, index))
        proposals = [proposals[i] for i in order]
        origins = [origins[i] for i in order]

        result = StrategyPipeline(self.session, self.settings).evaluate(
            incident=incident, proposals=proposals, evidence_ids=[], inputs=inputs, origins=origins,
        )
        analyst_id = principal.user_id if principal else "analyst"
        mapping = StrategyRevisionService(self.session).persist(
            incident_id=incident_id, workflow_run_id=run_id, result=result, inputs=inputs,
            planning_round=0, created_by=f"system:revalidation:{run_id}",
            evidence_ids=sorted({e for item in result.evaluated for e in item.strategy.supporting_evidence}),
            authors={item.strategy.strategy_id: analyst_id for item in result.evaluated if item.origin == "analyst"},
        )
        recommended = mapping.get(result.recommended_strategy_id or "")
        passed = recommended is not None
        self.session.add(ReflectionRunRow(
            incident_id=incident_id, workflow_run_id=run_id, passed=passed, revision_number=0, created_at=now,
            result_data={
                "kind": "DETERMINISTIC_REVALIDATION", "passed": passed,
                "issues": [] if passed else [result.no_feasible_reason or "No feasible strategy."],
            },
        ))
        self.session.add(WorkflowStageRow(
            stage_id=str(uuid5(NAMESPACE_URL, f"{run_id}:strategy_revalidation")), workflow_run_id=run_id,
            stage_name="strategy_revalidation", sequence=1, status="COMPLETED", attempts=1,
            output_kind="DETERMINISTIC", depends_on=[], started_at=now, completed_at=utc_now(),
            outputs=jsonable_encoder({"result": {"recommended_strategy_id": recommended, "strategy_ids": list(mapping.values()),
                                                 "no_feasible_strategy": result.no_feasible_strategy}}),
        ))
        for waiting in self.session.scalars(select(WorkflowRunRow).where(
            WorkflowRunRow.incident_id == incident_id, WorkflowRunRow.status == "WAITING_FOR_REVIEW",
            WorkflowRunRow.workflow_run_id != run_id,
        )):
            waiting.status = "COMPLETED"
            waiting.completed_at = now
        run.status = "WAITING_FOR_REVIEW"
        run.completed_at = utc_now()
        run.input_version = result.input_version
        run.state = {
            **run.state, "progress_percent": 100, "recommended_strategy_id": recommended,
            "outcome": "RECOMMENDATION_READY" if passed else "NO_FEASIBLE_STRATEGY",
            "no_feasible_reason": result.no_feasible_reason,
        }
        if incident.status != IncidentStatus.APPROVED.value or not self._has_authorized_plan(incident_id):
            incident.status = (IncidentStatus.WAITING_FOR_APPROVAL if passed else IncidentStatus.ESCALATED).value
        incident.updated_at = utc_now()
        self.session.commit()
        return {
            "workflow_run_id": run_id,
            "recommended_strategy_id": recommended,
            "strategy_ids": list(mapping.values()),
            "no_feasible_strategy": result.no_feasible_strategy,
            "no_feasible_reason": result.no_feasible_reason,
            "rejected_proposals": result.rejected_proposals,
            "input_version": result.input_version,
        }

    def _has_authorized_plan(self, incident_id: str) -> bool:
        from app.database.tables import ExecutionPlanRow

        plan = self.session.scalar(select(ExecutionPlanRow).where(ExecutionPlanRow.incident_id == incident_id))
        return plan is not None and plan.status in (None, "AUTHORIZED")

    # ------------------------------------------------------------- sensitivity
    def sensitivity(self, incident_id: str, overrides: ScenarioAssumptions, *, principal: Principal) -> dict[str, Any]:
        incident = self.session.get(IncidentRow, incident_id)
        if incident is None:
            raise LookupError(f"incident not found: {incident_id}")
        base_inputs = self.loader.load(incident_id)
        merged = merge_assumptions(base_inputs.assumptions, overrides)
        modified_inputs = self.loader.load(incident_id, assumptions=merged, assumption_version=-1)
        proposals, origins = existing_proposals(self.session, incident_id)
        for inputs in (base_inputs, modified_inputs):
            plan = DeterministicPlanner().plan(inputs)
            proposals += plan.proposals
            origins += ["deterministic_planner"] * len(plan.proposals)
        pipeline = StrategyPipeline(self.session, self.settings)
        before = pipeline.evaluate(incident=incident, proposals=proposals, evidence_ids=[], inputs=base_inputs, origins=origins)
        after = pipeline.evaluate(incident=incident, proposals=proposals, evidence_ids=[], inputs=modified_inputs, origins=origins)
        comparison = self._compare(before, after)
        affected = [
            {"strategy_id": row.strategy_id, "strategy_type": row.strategy_type, "revision": row.revision,
             "approval_status": row.approval_status}
            for row in self.session.scalars(select(RecoveryStrategyRow).where(
                RecoveryStrategyRow.incident_id == incident_id,
                RecoveryStrategyRow.approval_status.in_([ApprovalStatus.PENDING_APPROVAL, ApprovalStatus.APPROVED]),
            ))
            if row.input_version != modified_inputs.input_version() or row.constraint_version != modified_inputs.constraint_version()
        ]
        engine = pipeline.feasibility
        result = jsonable_encoder({
            "incident_id": incident_id,
            "overrides": overrides.model_dump(mode="json", exclude_unset=True),
            "effective_assumptions": merged.model_dump(mode="json", exclude_defaults=True),
            "input_version": {"original": base_inputs.input_version(), "modified": modified_inputs.input_version()},
            "constraint_version": {"original": base_inputs.constraint_version(), "modified": modified_inputs.constraint_version()},
            "baseline": {
                "original": self._baseline_metrics(engine, base_inputs),
                "modified": self._baseline_metrics(engine, modified_inputs),
            },
            "recommended": {
                "original": comparison["recommended_before"],
                "modified": comparison["recommended_after"],
                "changed": comparison["recommended_before"] != comparison["recommended_after"],
            },
            "no_feasible_strategy": {"original": before.no_feasible_strategy, "modified": after.no_feasible_strategy,
                                     "modified_reason": after.no_feasible_reason},
            "strategies": comparison["strategies"],
            "approvals_that_would_be_invalidated": affected,
            "note": "Hypothetical analysis. Nothing is persisted as approved; applying requires renewed review.",
        })
        self.session.add(SensitivityRunRow(
            sensitivity_run_id=str(uuid4()), incident_id=incident_id, requested_by=principal.user_id,
            overrides=overrides.model_dump(mode="json", exclude_unset=True), result=result, applied=False,
            created_at=utc_now(),
        ))
        self.session.commit()
        return result

    @staticmethod
    def _baseline_metrics(engine, inputs: ScenarioInputs) -> dict[str, Any] | None:
        if not inputs.inventory or not inputs.demand:
            return None
        wait = engine.wait_baseline(inputs)
        planned = engine.planned_baseline(inputs)
        metrics = engine.outcome_metrics(inputs, wait, [], 0.0)
        return {
            "total_demand": sum(row.demand_quantity for row in inputs.demand),
            "available_inventory": sum(row.available_quantity for row in inputs.inventory),
            "planned_total_shortage_units": planned.total_shortage_quantity,
            "do_nothing_disruption_shortage_units": metrics.disruption_shortage_units,
            "do_nothing_disruption_downtime_cost": metrics.disruption_downtime_cost,
            "budget": inputs.budget,
            "transport_capacity_units": inputs.transport_capacity_units,
        }

    @staticmethod
    def _compare(before: StrategyPipelineResult, after: StrategyPipelineResult) -> dict[str, Any]:
        def by_key(result: StrategyPipelineResult):
            return {item.strategy_key: item for item in result.evaluated}

        def recommended_key(result: StrategyPipelineResult):
            for item in result.evaluated:
                if item.strategy.strategy_id == result.recommended_strategy_id:
                    return {"strategy_key": item.strategy_key, "strategy_type": item.strategy.strategy_type.value,
                            "suppliers": sorted({a.supplier_id for a in item.strategy.supplier_allocations})}
            return None

        old, new = by_key(before), by_key(after)
        rows = []
        for key in sorted(set(old) | set(new)):
            a, b = old.get(key), new.get(key)
            metric = lambda item, name: getattr(item.feasibility.metrics, name) if item and item.feasibility.metrics else None  # noqa: E731
            old_violations = {(v.name, v.entity) for v in a.feasibility.violations} if a else set()
            newly_violated = [
                {"constraint": v.name, "entity": v.entity, "expected": v.expected, "actual": v.actual, "explanation": v.explanation}
                for v in (b.feasibility.violations if b else []) if (v.name, v.entity) not in old_violations
            ]
            resolved = [
                {"constraint": name, "entity": entity}
                for name, entity in sorted(old_violations - {(v.name, v.entity) for v in (b.feasibility.violations if b else [])})
            ]
            sample = b or a
            rows.append({
                "strategy_key": key,
                "strategy_type": sample.strategy.strategy_type.value,
                "allocations": [
                    {"supplier_id": x.supplier_id, "quantity": x.quantity, "expedite": x.expedite}
                    for x in sample.strategy.supplier_allocations
                ],
                "feasibility": {"original": a.feasibility.status.value if a else None,
                                "modified": b.feasibility.status.value if b else None},
                "became_infeasible": bool(a and b and a.feasibility.approvable and not b.feasibility.approvable),
                "became_feasible": bool(a and b and not a.feasibility.approvable and b.feasibility.approvable),
                "why": newly_violated,
                "resolved_violations": resolved,
                "disruption_shortage_units": {"original": metric(a, "disruption_shortage_units"),
                                              "modified": metric(b, "disruption_shortage_units")},
                "total_recovery_cost": {"original": metric(a, "total_recovery_cost"),
                                        "modified": metric(b, "total_recovery_cost")},
                "additional_procurement_cost": {
                    "original": a.strategy.estimated_additional_cost if a else None,
                    "modified": b.strategy.estimated_additional_cost if b else None,
                },
                "weighted_score": {"original": a.evaluation.weighted_score if a else None,
                                   "modified": b.evaluation.weighted_score if b else None},
            })
        return {"strategies": rows, "recommended_before": recommended_key(before), "recommended_after": recommended_key(after)}
