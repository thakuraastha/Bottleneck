from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Awaitable, Callable
from uuid import NAMESPACE_URL, uuid4, uuid5

from fastapi.encoders import jsonable_encoder
from google.adk.agents import LlmAgent
from google.adk.events import Event, EventActions
from google.adk.runners import Runner
from google.adk.sessions import InMemorySessionService
from google.genai import types
from google.genai.errors import APIError
from pydantic import BaseModel
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from app.agents import AgentCatalog, build_agent_catalog
from app.config import Settings, get_settings
from app.database.tables import (
    AgentRunRow,
    EvidenceRow,
    IncidentRow,
    PurchaseOrderRow,
    ReflectionRunRow,
    RiskAssessmentRow,
    SupplierCandidateRow,
    WorkflowRunRow,
    WorkflowStageRow,
)
from app.engines import RiskEngine
from app.models.domain import IncidentStatus, RiskAssessment
from app.models.investigations import (
    InvestigationFact,
    InventoryInvestigation,
    LogisticsInvestigation,
    ProposedStrategy,
    ProductionInvestigation,
    RecoveryPlanningOutput,
    ReflectionReview,
    RiskInterpretation,
    SourceReference,
    SupplierInvestigation,
    TriageOutput,
)
from app.observability import AdkObservabilityCallbacks
from app.orchestration import (
    ConditionalRouter,
    build_investigation_workflow,
    run_adk_state_supervisor,
)
from app.services.evidence import EvidenceAggregator
from app.services.planner import DeterministicPlanner
from app.services.scenario_inputs import ScenarioInputLoader
from app.services.strategy_pipeline import StrategyPipeline, StrategyPipelineResult
from app.services.strategy_revisions import StrategyRevisionService
from app.simulation import SimulationResult, SupplySimulator
from app.tools import SupplyChainTools


logger = logging.getLogger(__name__)


class WorkflowAlreadyRunningError(RuntimeError):
    pass


class ModelCredentialMissingError(RuntimeError):
    pass


class WorkflowUpstreamUnavailableError(RuntimeError):
    pass


class WorkflowModelConfigurationError(RuntimeError):
    pass


class WorkflowStateError(RuntimeError):
    """An operation is not allowed in the run's current state."""


class WorkflowCancelledError(RuntimeError):
    pass


class RunStatus:
    QUEUED = "QUEUED"
    RUNNING = "RUNNING"
    WAITING_FOR_REVIEW = "WAITING_FOR_REVIEW"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


# Allowed run-state transitions. Anything else is rejected.
RUN_TRANSITIONS: dict[str, set[str]] = {
    RunStatus.QUEUED: {RunStatus.RUNNING, RunStatus.CANCELLED, RunStatus.FAILED},
    RunStatus.RUNNING: {RunStatus.WAITING_FOR_REVIEW, RunStatus.FAILED, RunStatus.CANCELLED, RunStatus.RUNNING},
    RunStatus.WAITING_FOR_REVIEW: {RunStatus.COMPLETED},
    RunStatus.FAILED: {RunStatus.QUEUED},  # resume
    RunStatus.COMPLETED: set(),
    RunStatus.CANCELLED: set(),
}


class OutputKind:
    MODEL = "MODEL_GENERATED"
    DETERMINISTIC = "DETERMINISTIC"
    TOOL = "TOOL_DERIVED"
    FALLBACK = "FALLBACK_GENERATED"
    HUMAN = "HUMAN_DECISION"
    SKIPPED = "SKIPPED"


FALLBACK_LABEL = "deterministic-continuity"
BASELINE_LABEL = "deterministic-baseline"


@dataclass
class StageOutcome:
    state_delta: dict[str, Any]
    result: dict[str, Any]
    kind: str
    persist: Callable[[Session], dict[str, Any]] | None = None
    inputs: dict[str, Any] | None = None


@dataclass
class RunContext:
    incident_id: str
    workflow_run_id: str
    mode: str
    adk_sessions: InMemorySessionService
    adk_session_id: str
    active_model: str
    sequence: int = 0
    replayed_stages: list[str] = field(default_factory=list)
    executed_stages: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class StartResult:
    run: WorkflowRunRow
    duplicate: bool


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


class IncidentWorkflowService:
    """Runs the agent workflow as durable, checkpointed stages.

    Each stage's output and any domain rows it writes are committed in a single
    transaction together with the stage checkpoint. A resumed run replays
    completed stages from their checkpoints instead of executing them again, so
    an interruption can never duplicate evidence, strategies, or reflections.
    """

    APP_NAME = "bottleneck"
    USER_ID = "bottleneck-system"
    MODES = ("agents", "deterministic")
    LIVE_OUTPUT_KEYS = (
        "triage_output",
        "investigation_supplier",
        "investigation_logistics",
        "investigation_inventory",
        "investigation_production",
        "adk_state_supervision",
        "risk_interpretation",
        "alternative_supplier_research",
        "recovery_proposals",
        "reflection_review",
    )
    INVESTIGATION_KEYS = (
        "triage_output",
        "investigation_supplier",
        "investigation_logistics",
        "investigation_inventory",
        "investigation_production",
    )

    def __init__(
        self,
        sessions: sessionmaker[Session],
        *,
        settings: Settings | None = None,
        model: str | None = None,
        simulation_date=None,
        horizon_days: int | None = None,
        fault_hook: Callable[[str, str], None] | None = None,
    ) -> None:
        self.sessions = sessions
        self.settings = settings or get_settings()
        self.model = model or self.settings.gemini_model
        self.simulation_date = simulation_date or self.settings.simulation_date
        self.horizon_days = horizon_days or self.settings.planning_horizon_days
        self.fault_hook = fault_hook
        self._fallback_label = FALLBACK_LABEL

    # ================================================================ lifecycle
    def start(self, incident_id: str, **kwargs: Any) -> WorkflowRunRow:
        return self.start_run(incident_id, **kwargs).run

    def start_run(
        self,
        incident_id: str,
        *,
        mode: str = "agents",
        idempotency_key: str | None = None,
        requested_by: str | None = None,
    ) -> StartResult:
        """Persist a QUEUED run. Never calls a model."""
        if mode not in self.MODES:
            raise ValueError(f"unknown workflow mode: {mode}")
        if mode == "agents" and not (os.getenv("GOOGLE_API_KEY") or os.getenv("GEMINI_API_KEY")):
            raise ModelCredentialMissingError(
                "GOOGLE_API_KEY or GEMINI_API_KEY is required for live ADK execution "
                "(use mode=deterministic for the labeled deterministic baseline)"
            )
        now = datetime.now(timezone.utc)
        with self.sessions() as session:
            if idempotency_key:
                existing = session.scalar(select(WorkflowRunRow).where(WorkflowRunRow.idempotency_key == idempotency_key))
                if existing is not None:
                    if existing.incident_id != incident_id:
                        raise WorkflowStateError("idempotency key already used for another incident")
                    session.expunge(existing)
                    return StartResult(existing, True)
            incident = session.get(IncidentRow, incident_id)
            if incident is None:
                raise LookupError(f"incident not found: {incident_id}")
            self._expire_stale_runs(session, incident_id, now)
            active = session.scalar(select(WorkflowRunRow).where(
                WorkflowRunRow.incident_id == incident_id,
                WorkflowRunRow.status.in_([RunStatus.QUEUED, RunStatus.RUNNING]),
            ))
            if active:
                raise WorkflowAlreadyRunningError(f"workflow already running: {active.workflow_run_id}")
            for waiting in session.scalars(select(WorkflowRunRow).where(
                WorkflowRunRow.incident_id == incident_id,
                WorkflowRunRow.status == RunStatus.WAITING_FOR_REVIEW,
            )):
                waiting.status = RunStatus.COMPLETED
                waiting.completed_at = now
                waiting.state = {**dict(waiting.state or {}), "closed_reason": "superseded by a new run"}
            workflow_run_id = str(uuid4())
            row = WorkflowRunRow(
                workflow_run_id=workflow_run_id,
                incident_id=incident_id,
                status=RunStatus.QUEUED,
                state={
                    "incident_id": incident_id,
                    "workflow_run_id": workflow_run_id,
                    "phase": "QUEUED",
                    "phase_label": "Queued",
                    "progress_percent": 2,
                    "mode": mode,
                },
                started_at=now,
                idempotency_key=idempotency_key,
                mode=mode,
                requested_by=requested_by,
                attempt=0,
                cancel_requested=False,
                lease_expires_at=now + timedelta(seconds=self.settings.workflow_lease_seconds),
            )
            incident.status = IncidentStatus.INVESTIGATING.value
            incident.updated_at = now
            session.add(row)
            try:
                session.commit()
            except IntegrityError as exc:
                session.rollback()
                if idempotency_key:
                    existing = session.scalar(select(WorkflowRunRow).where(WorkflowRunRow.idempotency_key == idempotency_key))
                    if existing is not None:
                        session.expunge(existing)
                        return StartResult(existing, True)
                raise WorkflowAlreadyRunningError("another run for this incident started concurrently") from exc
            session.refresh(row)
            session.expunge(row)
            return StartResult(row, False)

    def resume(self, workflow_run_id: str) -> WorkflowRunRow:
        """Re-queue a failed or interrupted run; completed stages are replayed, not re-executed."""
        now = datetime.now(timezone.utc)
        with self.sessions() as session:
            row = session.get(WorkflowRunRow, workflow_run_id)
            if row is None:
                raise LookupError(f"workflow run not found: {workflow_run_id}")
            lease = _aware(row.lease_expires_at)
            interrupted = row.status in {RunStatus.RUNNING, RunStatus.QUEUED} and (lease is None or lease <= now)
            if row.status != RunStatus.FAILED and not interrupted:
                raise WorkflowStateError(f"run in status {row.status} cannot be resumed")
            other = session.scalar(select(WorkflowRunRow).where(
                WorkflowRunRow.incident_id == row.incident_id,
                WorkflowRunRow.workflow_run_id != workflow_run_id,
                WorkflowRunRow.status.in_([RunStatus.QUEUED, RunStatus.RUNNING]),
            ))
            if other is not None:
                raise WorkflowAlreadyRunningError(f"another run is active: {other.workflow_run_id}")
            row.status = RunStatus.QUEUED
            row.error = None
            row.completed_at = None
            row.lease_expires_at = now + timedelta(seconds=self.settings.workflow_lease_seconds)
            row.state = {**dict(row.state or {}), "phase": "QUEUED", "phase_label": "Queued for resume"}
            incident = session.get(IncidentRow, row.incident_id)
            if incident is not None:
                incident.status = IncidentStatus.INVESTIGATING.value
                incident.updated_at = now
            session.commit()
            session.refresh(row)
            session.expunge(row)
            return row

    def cancel(self, workflow_run_id: str) -> WorkflowRunRow:
        now = datetime.now(timezone.utc)
        with self.sessions() as session:
            row = session.get(WorkflowRunRow, workflow_run_id)
            if row is None:
                raise LookupError(f"workflow run not found: {workflow_run_id}")
            if row.status == RunStatus.QUEUED or row.status == RunStatus.FAILED:
                self._set_cancelled(session, row, now)
            elif row.status == RunStatus.RUNNING:
                lease = _aware(row.lease_expires_at)
                if lease is not None and lease <= now:
                    self._set_cancelled(session, row, now)
                else:
                    row.cancel_requested = True  # the worker stops before its next stage
            else:
                raise WorkflowStateError(f"run in status {row.status} cannot be cancelled")
            session.commit()
            session.refresh(row)
            session.expunge(row)
            return row

    @staticmethod
    def _set_cancelled(session: Session, row: WorkflowRunRow, now: datetime) -> None:
        row.status = RunStatus.CANCELLED
        row.completed_at = now
        row.cancel_requested = True
        row.state = {**dict(row.state or {}), "phase": "CANCELLED", "phase_label": "Cancelled"}
        incident = session.get(IncidentRow, row.incident_id)
        if incident is not None and incident.status == IncidentStatus.INVESTIGATING.value:
            incident.status = IncidentStatus.NEW.value
            incident.updated_at = now

    def _expire_stale_runs(self, session: Session, incident_id: str | None, now: datetime) -> list[str]:
        statement = select(WorkflowRunRow).where(WorkflowRunRow.status.in_([RunStatus.QUEUED, RunStatus.RUNNING]))
        if incident_id:
            statement = statement.where(WorkflowRunRow.incident_id == incident_id)
        expired = []
        for row in session.scalars(statement):
            lease = _aware(row.lease_expires_at)
            if lease is not None and lease > now:
                continue
            row.status = RunStatus.FAILED
            row.error = "worker interrupted (lease expired); resumable"
            row.completed_at = now
            row.state = {**dict(row.state or {}), "phase": "FAILED", "phase_label": "Interrupted; resumable", "resumable": True}
            incident = session.get(IncidentRow, row.incident_id)
            if incident is not None and incident.status == IncidentStatus.INVESTIGATING.value:
                incident.status = IncidentStatus.FAILED.value
                incident.updated_at = now
            expired.append(row.workflow_run_id)
        session.flush()
        return expired

    def recover_interrupted(self) -> list[str]:
        """Mark runs whose worker lease expired as FAILED (resumable). Call at startup."""
        with self.sessions() as session:
            expired = self._expire_stale_runs(session, None, datetime.now(timezone.utc))
            session.commit()
        if expired:
            logger.warning("Recovered %d interrupted workflow run(s): %s", len(expired), expired)
        return expired

    async def run(self, incident_id: str, **kwargs: Any) -> WorkflowRunRow:
        """Start and execute synchronously (tests and non-HTTP callers)."""
        row = self.start(incident_id, **kwargs)
        await self.execute(incident_id, row.workflow_run_id)
        return self.get_run(row.workflow_run_id)

    def get_run(self, workflow_run_id: str) -> WorkflowRunRow:
        with self.sessions() as session:
            row = session.get(WorkflowRunRow, workflow_run_id)
            if row is None:
                raise LookupError(f"workflow run not found: {workflow_run_id}")
            session.expunge(row)
            return row

    def _claim(self, workflow_run_id: str) -> WorkflowRunRow | None:
        now = datetime.now(timezone.utc)
        lease = now + timedelta(seconds=self.settings.workflow_lease_seconds)
        with self.sessions() as session:
            result = session.execute(
                update(WorkflowRunRow)
                .where(WorkflowRunRow.workflow_run_id == workflow_run_id, WorkflowRunRow.status == RunStatus.QUEUED)
                .values(status=RunStatus.RUNNING, lease_expires_at=lease, heartbeat_at=now,
                        attempt=(WorkflowRunRow.attempt + 1))
            )
            session.commit()
            if result.rowcount != 1:
                return None
            row = session.get(WorkflowRunRow, workflow_run_id)
            session.expunge(row)
            return row

    def _heartbeat(self, workflow_run_id: str) -> None:
        now = datetime.now(timezone.utc)
        with self.sessions() as session:
            row = session.get(WorkflowRunRow, workflow_run_id)
            if row is None:
                return
            if row.cancel_requested:
                raise WorkflowCancelledError("cancellation requested")
            if row.status != RunStatus.RUNNING:
                raise WorkflowStateError(f"run is no longer RUNNING ({row.status})")
            row.heartbeat_at = now
            row.lease_expires_at = now + timedelta(seconds=self.settings.workflow_lease_seconds)
            session.commit()

    # ================================================================ stages
    async def _stage(
        self,
        ctx: RunContext,
        name: str,
        depends_on: list[str],
        compute: Callable[[], Awaitable[StageOutcome]],
    ) -> dict[str, Any]:
        ctx.sequence += 1
        with self.sessions() as session:
            row = session.scalar(select(WorkflowStageRow).where(
                WorkflowStageRow.workflow_run_id == ctx.workflow_run_id,
                WorkflowStageRow.stage_name == name,
            ))
            if row is not None and row.status == "COMPLETED":
                outputs = dict(row.outputs or {})
                ctx.replayed_stages.append(name)
                delta = outputs.get("state_delta") or {}
                if delta:
                    await self._inject_state(ctx.adk_sessions, ctx.adk_session_id, delta, author="checkpoint-replay")
                return outputs.get("result") or {}
        self._heartbeat(ctx.workflow_run_id)
        stage_id = str(uuid5(NAMESPACE_URL, f"{ctx.workflow_run_id}:{name}"))
        now = datetime.now(timezone.utc)
        with self.sessions() as session:
            row = session.get(WorkflowStageRow, stage_id)
            if row is None:
                row = WorkflowStageRow(
                    stage_id=stage_id, workflow_run_id=ctx.workflow_run_id, stage_name=name,
                    sequence=ctx.sequence, status="RUNNING", attempts=0, depends_on=depends_on,
                )
                session.add(row)
            row.status = "RUNNING"
            row.attempts = (row.attempts or 0) + 1
            row.started_at = now
            row.error = None
            session.commit()
        self._fault(name, "before")
        try:
            outcome = await compute()
            self._fault(name, "after_compute")
            with self.sessions() as session:
                result = dict(outcome.result)
                if outcome.persist is not None:
                    result.update(outcome.persist(session) or {})
                row = session.get(WorkflowStageRow, stage_id)
                row.status = "COMPLETED"
                row.output_kind = outcome.kind
                row.inputs = jsonable_encoder(outcome.inputs) if outcome.inputs else None
                row.input_hash = None
                row.outputs = jsonable_encoder({"state_delta": outcome.state_delta, "result": result})
                row.completed_at = datetime.now(timezone.utc)
                self._fault(name, "before_commit")
                session.commit()
        except BaseException as exc:
            if isinstance(exc, Exception):
                with self.sessions() as session:
                    row = session.get(WorkflowStageRow, stage_id)
                    if row is not None and row.status != "COMPLETED":
                        row.status = "FAILED"
                        row.error = str(exc)[:500]
                        session.commit()
            raise
        ctx.executed_stages.append(name)
        return result

    def _fault(self, stage: str, point: str) -> None:
        if self.fault_hook is not None:
            self.fault_hook(stage, point)

    def _kind_for(self, ctx: RunContext, model_used: str) -> str:
        if model_used in {FALLBACK_LABEL, BASELINE_LABEL}:
            return OutputKind.DETERMINISTIC if ctx.mode == "deterministic" else OutputKind.FALLBACK
        return OutputKind.MODEL

    async def _model_stage(
        self,
        ctx: RunContext,
        name: str,
        depends_on: list[str],
        *,
        selector: Callable[[AgentCatalog], LlmAgent],
        message: str,
        fallback_agent_name: str,
        output_key: str,
        fallback_value: Callable[[], Any],
        persist: Callable[[Session, Any], dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        async def compute() -> StageOutcome:
            _, model_used = await self._invoke_with_fallback(
                selector, ctx.adk_sessions, ctx.adk_session_id, ctx.active_model, message,
                fallback_agent_name=fallback_agent_name, fallback_output_key=output_key,
                fallback_value=fallback_value,
            )
            ctx.active_model = model_used
            state = await self._state(ctx.adk_sessions, ctx.adk_session_id)
            value = self._structured_value(state.get(output_key))
            return StageOutcome(
                state_delta={output_key: value},
                result={"active_model": model_used, "value": value},
                kind=self._kind_for(ctx, model_used),
                persist=(lambda session: persist(session, value)) if persist else None,
            )

        result = await self._stage(ctx, name, depends_on, compute)
        if "active_model" in result:
            ctx.active_model = result["active_model"]
        state = await self._state(ctx.adk_sessions, ctx.adk_session_id)
        self._publish_agent_outputs(ctx.workflow_run_id, state)
        return result

    # ================================================================ execute
    async def execute(self, incident_id: str, workflow_run_id: str) -> None:
        """Execute every stage; failures are recorded, never leaked from a task."""
        claimed = self._claim(workflow_run_id)
        if claimed is None:
            logger.warning("Run %s was not QUEUED; nothing to execute", workflow_run_id)
            return
        mode = claimed.mode or "agents"
        if mode == "deterministic":
            self._fallback_label = BASELINE_LABEL
        adk_sessions = InMemorySessionService()
        adk_session_id = f"incident-{incident_id}-{workflow_run_id}-{claimed.attempt}"
        ctx = RunContext(
            incident_id=incident_id, workflow_run_id=workflow_run_id, mode=mode,
            adk_sessions=adk_sessions, adk_session_id=adk_session_id,
            active_model=self._fallback_label if mode == "deterministic" else self.model,
        )
        try:
            payload = self._incident_payload(incident_id)
            await adk_sessions.create_session(
                app_name=self.APP_NAME, user_id=self.USER_ID, session_id=adk_session_id,
                state={"incident_id": incident_id, "workflow_run_id": workflow_run_id},
            )
            await self._execute_stages(ctx, payload)
        except WorkflowCancelledError:
            with self.sessions() as session:
                row = session.get(WorkflowRunRow, workflow_run_id)
                if row is not None:
                    self._set_cancelled(session, row, datetime.now(timezone.utc))
                    session.commit()
        except WorkflowStateError as exc:
            logger.warning("Run %s stopped: %s", workflow_run_id, exc)
        except Exception as exc:
            logger.exception("Workflow %s failed during execution", workflow_run_id)
            self._fail(incident_id, workflow_run_id, exc)

    async def _execute_stages(self, ctx: RunContext, payload: dict[str, Any]) -> None:
        incident_id, workflow_run_id = ctx.incident_id, ctx.workflow_run_id

        self._progress(workflow_run_id, "INVESTIGATION", "Triage and four specialist agents", 8)

        async def investigation() -> StageOutcome:
            if ctx.mode == "deterministic":
                fallback_state = self._deterministic_investigation(payload)
                await self._inject_state(ctx.adk_sessions, ctx.adk_session_id, fallback_state)
                for name in ("orchestrator_triage_agent", "supplier_intelligence_agent",
                             "logistics_intelligence_agent", "demand_inventory_agent", "production_impact_agent"):
                    self._record_fallback_agent(incident_id, workflow_run_id, name)
                model_used = BASELINE_LABEL
            else:
                _, model_used = await self._run_initial_investigation(ctx.adk_sessions, ctx.adk_session_id, payload)
            state = await self._state(ctx.adk_sessions, ctx.adk_session_id)
            delta = {key: state.get(key) for key in self.INVESTIGATION_KEYS if state.get(key) is not None}
            return StageOutcome(delta, {"active_model": model_used}, self._kind_for(ctx, model_used))

        result = await self._stage(ctx, "investigation", [], investigation)
        model_used = result.get("active_model", ctx.active_model)
        ctx.active_model = model_used if model_used in {FALLBACK_LABEL, BASELINE_LABEL} else self.settings.sequential_gemini_model
        state = await self._state(ctx.adk_sessions, ctx.adk_session_id)
        self._publish_agent_outputs(workflow_run_id, state)

        self._progress(workflow_run_id, "ADK_STATE_SUPERVISION", "Validating shared session state", 40)

        async def supervision() -> StageOutcome:
            state = await self._state(ctx.adk_sessions, ctx.adk_session_id)
            output = self._run_adk_supervision_stage(incident_id, workflow_run_id, state)
            return StageOutcome({"adk_state_supervision": output}, {}, OutputKind.DETERMINISTIC)

        await self._stage(ctx, "state_supervision", ["investigation"], supervision)
        state = await self._state(ctx.adk_sessions, ctx.adk_session_id)
        self._publish_agent_outputs(workflow_run_id, state)

        self._progress(workflow_run_id, "EVIDENCE", "Aggregating evidence and deterministic risk", 46)

        async def evidence_and_risk() -> StageOutcome:
            state = await self._state(ctx.adk_sessions, ctx.adk_session_id)
            return StageOutcome(
                {}, {}, OutputKind.TOOL,
                persist=lambda session: self._persist_investigation_results(session, incident_id, workflow_run_id, state),
            )

        facts = await self._stage(ctx, "evidence_and_risk", ["state_supervision"], evidence_and_risk)
        evidence_ids: list[str] = facts["evidence_ids"]
        required_quantity: int = facts["required_quantity"]
        routing: dict[str, Any] = facts["routing"]
        deterministic_context = {
            "incident": payload,
            "evidence_ids": evidence_ids,
            "risk_assessment": facts["risk_assessment"],
            "simulation_summary": facts["simulation_summary"],
            "conditional_routing": routing,
        }

        self._progress(workflow_run_id, "RISK_ANALYSIS", "Risk analyst interpreting scored impact", 56)
        risk = facts["risk_assessment"]
        await self._model_stage(
            ctx, "risk_interpretation", ["evidence_and_risk"],
            selector=lambda item: item.risk_analyst,
            message="Interpret this deterministic risk result without changing its score:\n"
            + json.dumps(jsonable_encoder(deterministic_context), sort_keys=True),
            fallback_agent_name="risk_analyst_agent",
            output_key="risk_interpretation",
            fallback_value=lambda: RiskInterpretation(
                incident_id=incident_id,
                primary_drivers=[
                    f"Deterministic severity is {risk['severity']}",
                    f"Projected shortage is {facts['simulation_summary']['total_shortage_quantity']} units",
                ] if risk else ["Risk could not be scored: mandatory data is missing"],
                secondary_consequences=[f"Modeled downtime is {facts['simulation_summary']['estimated_downtime_days']} days"] if risk else [],
                unresolved_uncertainties=list(facts.get("insufficient_data") or []),
                narrative="Deterministic risk results were preserved and routed to recovery planning.",
                evidence_ids=evidence_ids,
                deterministic_score_unchanged=True,
            ).model_dump(mode="json"),
        )

        if routing["should_run"]:
            self._progress(workflow_run_id, "SUPPLIER_RESEARCH", "Alternative supplier crew researching options", 65)
            research = await self._model_stage(
                ctx, "supplier_research", ["evidence_and_risk"],
                selector=lambda item: item.alternative_supplier,
                message=json.dumps({
                    "request": "Run the nested supplier research workflow and preserve its structured result.",
                    "component_id": payload.get("component_id"),
                    "requested_quantity": required_quantity,
                    "minimum_quality": self.settings.minimum_quality_score,
                    "routing": routing,
                }, sort_keys=True),
                fallback_agent_name="alternative_supplier_agent",
                output_key="alternative_supplier_research",
                fallback_value=lambda: self._deterministic_supplier_research(
                    incident_id, payload.get("component_id"), required_quantity
                ),
                persist=lambda session, value: self._persist_supplier_candidates(session, incident_id, workflow_run_id, value),
            )
            alternative_research = research.get("value")
            self._record_crewai_role_runs(incident_id, workflow_run_id, alternative_research)
        else:
            alternative_research = {"skipped": True, "reason": routing["reason"], "candidates": []}

            async def skipped() -> StageOutcome:
                return StageOutcome({"alternative_supplier_research": alternative_research}, {}, OutputKind.SKIPPED)

            await self._stage(ctx, "supplier_research", ["evidence_and_risk"], skipped)
        state = await self._state(ctx.adk_sessions, ctx.adk_session_id)
        self._publish_agent_outputs(workflow_run_id, state)

        validation: dict[str, Any] = {}
        review: dict[str, Any] = {}
        previous_review: dict[str, Any] | None = None
        for revision in range(self.settings.maximum_replanning_attempts + 1):
            planning_progress = 73 + min(revision * 7, 14)
            self._progress(workflow_run_id, "RECOVERY_PLANNING", f"Recovery planner building revision {revision}", planning_progress)
            state = await self._state(ctx.adk_sessions, ctx.adk_session_id)
            planning_context = {
                **deterministic_context,
                "risk_interpretation": state.get("risk_interpretation"),
                "alternative_supplier_research": alternative_research,
                "revision_number": revision,
                "previous_reflection": previous_review,
            }
            planned = await self._model_stage(
                ctx, f"recovery_planning_r{revision}", ["supplier_research"],
                selector=lambda item: item.recovery_planner,
                message="Propose recovery strategies from this evidence. Do not claim deterministic feasibility:\n"
                + json.dumps(jsonable_encoder(planning_context), sort_keys=True),
                fallback_agent_name="recovery_planning_agent",
                output_key="recovery_proposals",
                fallback_value=lambda: self._deterministic_recovery_plan(incident_id, payload.get("component_id"), required_quantity),
            )
            proposal_kind = OutputKind.MODEL if planned.get("active_model") not in {FALLBACK_LABEL, BASELINE_LABEL} else (
                OutputKind.DETERMINISTIC if ctx.mode == "deterministic" else OutputKind.FALLBACK
            )

            async def validate(planned=planned, revision=revision, proposal_kind=proposal_kind) -> StageOutcome:
                return StageOutcome(
                    {}, {}, OutputKind.DETERMINISTIC,
                    persist=lambda session: self._evaluate_and_persist(
                        session, incident_id, workflow_run_id, planned.get("value"), proposal_kind,
                        evidence_ids, revision, requested_by=None,
                    ),
                )

            validation = await self._stage(ctx, f"strategy_validation_r{revision}", [f"recovery_planning_r{revision}"], validate)

            self._progress(workflow_run_id, "REFLECTION", f"Reflection agent validating revision {revision}", min(planning_progress + 5, 94))
            reflection_context = {
                "incident_id": incident_id,
                "revision_number": revision,
                "planner_output": planned.get("value"),
                "deterministic_evaluation": validation.get("summary"),
                "must_fail_if_no_valid_recommendation": validation.get("recommended_strategy_id") is None,
            }
            recommended = validation.get("recommended_strategy_id")
            review = await self._model_stage(
                ctx, f"reflection_r{revision}", [f"strategy_validation_r{revision}"],
                selector=lambda item: item.reflection_quality,
                message="Review this plan and deterministic validation. Pass only a supported valid recommendation:\n"
                + json.dumps(jsonable_encoder(reflection_context), sort_keys=True),
                fallback_agent_name="reflection_quality_agent",
                output_key="reflection_review",
                fallback_value=lambda recommended=recommended, revision=revision: ReflectionReview(
                    incident_id=incident_id,
                    passed=recommended is not None,
                    issues=[] if recommended else ["No strategy passed deterministic constraints."],
                    revision_guidance=[] if recommended else ["Escalate for manual sourcing review."],
                    unsupported_assumptions=[],
                    contradictory_recommendations=[],
                    revision_number=revision,
                ).model_dump(mode="json"),
                persist=lambda session, value, recommended=recommended, revision=revision: self._persist_reflection(
                    session, incident_id, workflow_run_id, value, recommended, revision
                ),
            )
            previous_review = review.get("value")
            if review.get("passed") and recommended:
                break

        passed = bool(review.get("passed") and validation.get("recommended_strategy_id"))
        no_feasible = bool(validation.get("no_feasible_strategy"))
        final_state = await self._state(ctx.adk_sessions, ctx.adk_session_id)
        final_state.update({
            "phase": "WAITING_FOR_APPROVAL" if passed else "ESCALATED",
            "phase_label": "Human approval required" if passed else (
                "No feasible strategy: human review required" if no_feasible else "Human review required"
            ),
            "progress_percent": 100,
            "conditional_routing": routing,
            "recommended_strategy_id": validation.get("recommended_strategy_id"),
            "outcome": "RECOMMENDATION_READY" if passed else (
                "INSUFFICIENT_DATA" if facts.get("insufficient_data") else
                "NO_FEASIBLE_STRATEGY" if no_feasible else "REVIEW_FAILED"
            ),
            "insufficient_data": facts.get("insufficient_data") or [],
            "no_feasible_reason": validation.get("no_feasible_reason"),
            "input_version": validation.get("input_version"),
            "active_model": ctx.active_model,
            "mode": ctx.mode,
            "replayed_stages": ctx.replayed_stages,
        })
        self._complete(
            incident_id, workflow_run_id, final_state,
            IncidentStatus.WAITING_FOR_APPROVAL if passed else IncidentStatus.ESCALATED,
            input_version=validation.get("input_version"),
        )

    # ================================================================ persistence (inside stage transactions)
    def _persist_investigation_results(
        self, session: Session, incident_id: str, workflow_run_id: str, state: dict[str, Any]
    ) -> dict[str, Any]:
        specifications = (
            ("investigation_supplier", SupplierInvestigation),
            ("investigation_logistics", LogisticsInvestigation),
            ("investigation_inventory", InventoryInvestigation),
            ("investigation_production", ProductionInvestigation),
        )
        outputs = []
        for key, model in specifications:
            if not state.get(key):
                raise ValueError(f"required specialist output missing: {key}")
            outputs.append(model.model_validate(self._structured_value(state[key])))
        aggregation = EvidenceAggregator().aggregate(incident_id=incident_id, outputs=outputs, mandatory_fields=set())
        incident = session.get(IncidentRow, incident_id)
        if incident is None:
            raise LookupError(f"incident not found: {incident_id}")
        session.execute(delete(EvidenceRow).where(EvidenceRow.workflow_run_id == workflow_run_id))
        session.execute(delete(RiskAssessmentRow).where(RiskAssessmentRow.workflow_run_id == workflow_run_id))
        evidence_ids: list[str] = []
        for item in aggregation.evidence:
            evidence_id = str(uuid5(
                NAMESPACE_URL,
                f"{workflow_run_id}:{item.evidence_type.value}:{item.field}:{item.source_system}:{item.source_record_id}:{json.dumps(jsonable_encoder(item.value), sort_keys=True)}",
            ))
            evidence_ids.append(evidence_id)
            session.add(EvidenceRow(
                evidence_id=evidence_id,
                incident_id=item.incident_id,
                workflow_run_id=workflow_run_id,
                evidence_type=item.evidence_type.value,
                field=item.field,
                value=jsonable_encoder(item.value),
                unit=item.unit,
                source_system=item.source_system,
                source_record_id=item.source_record_id,
                observed_at=item.observed_at,
                created_at=item.created_at,
                confidence_if_inferred=item.confidence_if_inferred,
            ))
        simulation = self._simulate(session, incident)
        order = session.get(PurchaseOrderRow, incident.order_id) if incident.order_id else None
        required_quantity = max(0, order.ordered_quantity - order.received_quantity) if order else 0
        if simulation is None:
            # Mandatory inputs are missing: record that explicitly instead of guessing a risk.
            return {
                "evidence_ids": evidence_ids,
                "required_quantity": required_quantity,
                "risk_assessment": None,
                "simulation_summary": None,
                "insufficient_data": ["inventory or order data needed for the supply simulation"],
                "routing": {
                    "should_run": True, "branch": "ALTERNATIVE_RESEARCH",
                    "reason": "mandatory data missing; supplier research continues for manual review",
                    "evaluated_values": {},
                },
                "unresolved_conflicts": aggregation.unresolved_conflicts,
            }
        tools = SupplyChainTools(session)
        shipments = tools.get_shipments(incident.order_id)
        delay_days = max((tools.calculate_delay_days(row) for row in shipments), default=0)
        end = self.simulation_date + timedelta(days=self.horizon_days - 1)
        demand = tools.get_demand(incident.component_id, self.simulation_date, end)
        risk = RiskEngine().assess(
            incident_id=incident_id,
            delay_days=delay_days,
            simulation=simulation,
            total_required_demand=sum(row.demand_quantity for row in demand),
        )
        session.add(RiskAssessmentRow(**risk.model_dump(mode="python"), workflow_run_id=workflow_run_id))
        routing = ConditionalRouter(medium_risk_enabled=self.settings.medium_risk_alternative_research).decide(risk, simulation)
        return {
            "evidence_ids": evidence_ids,
            "required_quantity": required_quantity,
            "risk_assessment": risk.model_dump(mode="json"),
            "simulation_summary": simulation.model_dump(mode="json", exclude={"daily_projection"}),
            "routing": jsonable_encoder(routing.__dict__),
            "unresolved_conflicts": aggregation.unresolved_conflicts,
        }

    def _persist_supplier_candidates(self, session: Session, incident_id: str, workflow_run_id: str, research: Any) -> dict[str, Any]:
        session.execute(delete(SupplierCandidateRow).where(SupplierCandidateRow.workflow_run_id == workflow_run_id))
        count = 0
        if isinstance(research, dict):
            for candidate in research.get("candidates") or []:
                if not isinstance(candidate, dict) or not candidate.get("supplier_id"):
                    continue
                session.add(SupplierCandidateRow(
                    incident_id=incident_id,
                    workflow_run_id=workflow_run_id,
                    supplier_id=candidate["supplier_id"],
                    candidate_data=jsonable_encoder(candidate),
                    eligible=bool(candidate.get("eligible")),
                ))
                count += 1
        return {"candidate_count": count}

    def _evaluate_and_persist(
        self,
        session: Session,
        incident_id: str,
        workflow_run_id: str,
        proposals_value: Any,
        proposal_kind: str,
        evidence_ids: list[str],
        revision: int,
        *,
        requested_by: str | None,
    ) -> dict[str, Any]:
        incident = session.get(IncidentRow, incident_id)
        if incident is None:
            raise LookupError(f"incident not found: {incident_id}")
        inputs = ScenarioInputLoader(session, self.settings).load(incident_id)
        model_plan = RecoveryPlanningOutput.model_validate(proposals_value or {"incident_id": incident_id})
        deterministic_plan = DeterministicPlanner().plan(inputs)
        origin = {
            "MODEL_GENERATED": "model",
            "FALLBACK_GENERATED": "fallback",
            "DETERMINISTIC": "deterministic_planner",
        }.get(proposal_kind, "model")
        proposals, origins = self._merge_with_origins(model_plan, origin, deterministic_plan)
        result = StrategyPipeline(session, self.settings).evaluate(
            incident=incident, proposals=proposals, evidence_ids=evidence_ids, inputs=inputs, origins=origins,
        )
        mapping = StrategyRevisionService(session).persist(
            incident_id=incident_id,
            workflow_run_id=workflow_run_id,
            result=result,
            inputs=inputs,
            planning_round=revision,
            created_by=requested_by or f"system:workflow:{workflow_run_id}",
            evidence_ids=evidence_ids,
        )
        recommended = mapping.get(result.recommended_strategy_id or "")
        return {
            "recommended_strategy_id": recommended,
            "no_feasible_strategy": result.no_feasible_strategy,
            "no_feasible_reason": result.no_feasible_reason,
            "input_version": result.input_version,
            "constraint_version": result.constraint_version,
            "strategy_ids": [mapping[item.strategy.strategy_id] for item in result.evaluated],
            "summary": {
                "recommended_strategy_id": recommended,
                "no_feasible_strategy": result.no_feasible_strategy,
                "rejected_proposals": result.rejected_proposals,
                "strategies": [
                    {
                        "strategy_id": mapping[item.strategy.strategy_id],
                        "strategy_type": item.strategy.strategy_type.value,
                        "origin": item.origin,
                        "feasibility_status": item.feasibility.status.value,
                        "violations": [v.name for v in item.feasibility.violations],
                        "weighted_score": item.evaluation.weighted_score,
                        "additional_cost": item.strategy.estimated_additional_cost,
                        "disruption_shortage_units": item.feasibility.metrics.disruption_shortage_units if item.feasibility.metrics else None,
                    }
                    for item in result.evaluated
                ],
            },
        }

    def _persist_reflection(
        self, session: Session, incident_id: str, workflow_run_id: str, value: Any, recommended: str | None, revision: int
    ) -> dict[str, Any]:
        review = ReflectionReview.model_validate(value)
        if recommended is None and review.passed:
            # A model cannot pass a plan the deterministic validator rejected.
            review = review.model_copy(update={
                "passed": False, "issues": [*review.issues, "No strategy passed deterministic constraints."],
            })
        session.execute(delete(ReflectionRunRow).where(
            ReflectionRunRow.workflow_run_id == workflow_run_id, ReflectionRunRow.revision_number == revision,
        ))
        session.add(ReflectionRunRow(
            incident_id=incident_id, workflow_run_id=workflow_run_id, passed=review.passed,
            result_data=review.model_dump(mode="json"), revision_number=revision,
            created_at=datetime.now(timezone.utc),
        ))
        return {"passed": review.passed}

    # ================================================================ planning helpers
    def _deterministic_supplier_research(self, incident_id: str, component_id: str | None, requested_quantity: int) -> dict[str, Any]:
        if not component_id:
            return {"component_id": None, "requested_quantity": requested_quantity, "candidates": []}
        with self.sessions() as session:
            inputs = ScenarioInputLoader(session, self.settings).load(incident_id)
        candidates = []
        for supplier in sorted(inputs.suppliers.values(), key=lambda item: item.supplier_id):
            reasons = []
            if supplier.status != "ACTIVE":
                reasons.append(f"status is {supplier.status}")
            if supplier.quality_score < inputs.minimum_quality:
                reasons.append("quality is below the configured minimum")
            if supplier.available_capacity <= 0:
                reasons.append("no available capacity")
            if supplier.supplier_id in inputs.disallowed_supplier_ids:
                reasons.append("supplier has an open failure incident")
            candidates.append({
                **supplier.model_dump(mode="json"),
                "requested_quantity": requested_quantity,
                "feasible_quantity": min(requested_quantity, supplier.available_capacity),
                "eligible": not reasons,
                "rejection_reasons": reasons,
                "source_record_id": supplier.supplier_id,
            })
        label = self._fallback_label
        return {
            "component_id": component_id,
            "requested_quantity": requested_quantity,
            "candidates": candidates,
            "review_notes": ["Eligibility derived from persisted status, quality, capacity, and failure history."],
            "role_outputs": [
                {"role": "Supplier Researcher", "task_name": "retrieve_supplier_candidates", "status": "COMPLETED",
                 "output": f"Retrieved {len(candidates)} authorized persisted supplier records for {component_id} ({label}).",
                 "model_identifier": label},
                {"role": "Supplier Analyst", "task_name": "compare_supplier_candidates", "status": "COMPLETED",
                 "output": f"Compared persisted cost, lead-time, capacity, quality, and reliability fields ({label}).",
                 "model_identifier": label},
                {"role": "Supplier Reviewer", "task_name": "review_supplier_candidates", "status": "COMPLETED",
                 "output": f"Applied status, minimum-quality, capacity, and failure-history gates ({label}).",
                 "model_identifier": label},
            ],
            "source_system": "synthetic_supplier_database",
        }

    def _deterministic_recovery_plan(self, incident_id: str, component_id: str | None, required_quantity: int) -> dict[str, Any]:
        with self.sessions() as session:
            inputs = ScenarioInputLoader(session, self.settings).load(incident_id)
        return DeterministicPlanner().plan(inputs).model_dump(mode="json")

    @staticmethod
    def _merge_with_origins(
        model_plan: RecoveryPlanningOutput, model_origin: str, deterministic_plan: RecoveryPlanningOutput
    ) -> tuple[list[ProposedStrategy], list[str]]:
        """Union of proposals, model first. Nothing is silently dropped: proposals
        that reuse failed suppliers are kept so validation can reject them visibly."""
        proposals: list[ProposedStrategy] = []
        origins: list[str] = []
        seen: set[tuple] = set()
        for origin, plan in ((model_origin, model_plan), ("deterministic_planner", deterministic_plan)):
            for proposal in plan.proposals:
                signature = (
                    proposal.strategy_type,
                    tuple(sorted((a.supplier_id, a.quantity, a.expedite) for a in proposal.allocations)),
                )
                if signature in seen:
                    continue
                seen.add(signature)
                proposals.append(proposal)
                origins.append(origin)
        return proposals, origins

    @staticmethod
    def _merge_recovery_plans(
        model_plan: RecoveryPlanningOutput,
        deterministic_plan: RecoveryPlanningOutput,
        *,
        disallowed_supplier_ids: set[str] | None = None,
    ) -> RecoveryPlanningOutput:
        proposals, _ = IncidentWorkflowService._merge_with_origins(model_plan, "model", deterministic_plan)
        return RecoveryPlanningOutput(
            incident_id=model_plan.incident_id,
            proposals=proposals,
            escalation_required=not proposals,
            escalation_reason=(model_plan.escalation_reason or deterministic_plan.escalation_reason) if not proposals else None,
        )

    # ================================================================ terminal transitions
    def _complete(
        self,
        incident_id: str,
        workflow_run_id: str,
        state: dict[str, Any],
        incident_status: IncidentStatus,
        *,
        input_version: str | None = None,
    ) -> None:
        now = datetime.now(timezone.utc)
        with self.sessions() as session:
            row = session.get(WorkflowRunRow, workflow_run_id)
            if row:
                persisted = dict(row.state or {})
                row.status = RunStatus.WAITING_FOR_REVIEW
                row.state = {**persisted, **jsonable_encoder(state), "agent_outputs": persisted.get("agent_outputs", {})}
                row.completed_at = now
                row.input_version = input_version
                row.lease_expires_at = None
            incident = session.get(IncidentRow, incident_id)
            if incident:
                incident.status = incident_status.value
                incident.updated_at = now
            if input_version:
                inputs = ScenarioInputLoader(session, self.settings).load(incident_id)
                StrategyRevisionService(session).invalidate_stale(
                    incident_id, input_version=inputs.input_version(), constraint_version=inputs.constraint_version(),
                    reason="superseded by a newer workflow run under different inputs",
                )
            session.commit()

    def _fail(self, incident_id: str, workflow_run_id: str, error: Exception) -> None:
        now = datetime.now(timezone.utc)
        message = self._friendly_error(error)
        try:
            with self.sessions() as session:
                row = session.get(WorkflowRunRow, workflow_run_id)
                if row:
                    row.status = RunStatus.FAILED
                    row.error = message
                    row.lease_expires_at = None
                    row.state = {**dict(row.state or {}), "phase": "FAILED", "phase_label": "Workflow needs attention",
                                 "error": message, "resumable": True}
                    row.completed_at = now
                incident = session.get(IncidentRow, incident_id)
                if incident:
                    incident.status = IncidentStatus.FAILED.value
                    incident.updated_at = now
                session.commit()
        except Exception:  # database unavailable: the lease expiry path recovers the run later
            logger.exception("Could not record failure for run %s; lease expiry will recover it", workflow_run_id)

    # ================================================================ ADK execution helpers
    async def _run_initial_investigation(
        self,
        adk_sessions: InMemorySessionService,
        adk_session_id: str,
        payload: dict[str, Any],
    ) -> tuple[AgentCatalog, str]:
        last_error: Exception | None = None
        for model in self._model_candidates(self.model):
            callbacks = AdkObservabilityCallbacks(self.sessions, model_identifier=model)
            workflow = build_investigation_workflow(
                model,
                callbacks=callbacks,
                retry_attempts=self.settings.model_retry_attempts,
                timeout_seconds=self.settings.model_stage_timeout_seconds,
            )
            try:
                await self._run_node(
                    workflow.root,
                    adk_sessions,
                    adk_session_id,
                    "Investigate this persisted supply-chain incident with authorized tools. Incident JSON:\n"
                    + json.dumps(jsonable_encoder(payload), sort_keys=True),
                )
                return workflow.catalog, model
            except Exception as exc:
                callbacks.fail_open_runs(exc)
                last_error = exc
                if not self._is_transient(exc):
                    break
        logger.warning(
            "Live investigation models unavailable; using deterministic continuity mode: %s",
            self._friendly_error(last_error or RuntimeError("unknown provider error")),
        )
        fallback_state = self._deterministic_investigation(payload)
        session_state = await self._state(adk_sessions, adk_session_id)
        await self._inject_state(adk_sessions, adk_session_id, fallback_state)
        for name in (
            "orchestrator_triage_agent",
            "supplier_intelligence_agent",
            "logistics_intelligence_agent",
            "demand_inventory_agent",
            "production_impact_agent",
        ):
            self._record_fallback_agent(
                session_state["incident_id"], session_state["workflow_run_id"], name
            )
        return build_agent_catalog(self.model), FALLBACK_LABEL

    async def _invoke_with_fallback(
        self,
        selector: Callable[[AgentCatalog], LlmAgent],
        adk_sessions: InMemorySessionService,
        adk_session_id: str,
        preferred_model: str,
        message: str,
        *,
        fallback_agent_name: str,
        fallback_output_key: str,
        fallback_value: Callable[[], Any],
    ) -> tuple[AgentCatalog, str]:
        if preferred_model in {FALLBACK_LABEL, BASELINE_LABEL}:
            state = await self._state(adk_sessions, adk_session_id)
            await self._inject_state(
                adk_sessions, adk_session_id, {fallback_output_key: fallback_value()}
            )
            self._record_fallback_agent(
                state["incident_id"], state["workflow_run_id"], fallback_agent_name
            )
            return build_agent_catalog(self.model), self._fallback_label
        last_error: Exception | None = None
        for model in self._model_candidates(preferred_model):
            callbacks = AdkObservabilityCallbacks(self.sessions, model_identifier=model)
            catalog = build_agent_catalog(
                model,
                callbacks=callbacks,
                retry_attempts=self.settings.model_retry_attempts,
                timeout_seconds=self.settings.model_stage_timeout_seconds,
            )
            try:
                await self._run_node(
                    selector(catalog), adk_sessions, adk_session_id, message
                )
                return catalog, model
            except Exception as exc:
                callbacks.fail_open_runs(exc)
                last_error = exc
                if not self._is_transient(exc):
                    break
        logger.warning(
            "Live %s unavailable; using deterministic continuity mode: %s",
            fallback_agent_name,
            self._friendly_error(last_error or RuntimeError("unknown provider error")),
        )
        state = await self._state(adk_sessions, adk_session_id)
        await self._inject_state(
            adk_sessions, adk_session_id, {fallback_output_key: fallback_value()}
        )
        self._record_fallback_agent(
            state["incident_id"], state["workflow_run_id"], fallback_agent_name
        )
        return build_agent_catalog(self.model), FALLBACK_LABEL

    async def _run_node(
        self,
        node: Any,
        adk_sessions: InMemorySessionService,
        adk_session_id: str,
        message: str,
    ) -> None:
        runner = Runner(app_name=self.APP_NAME, node=node, session_service=adk_sessions)
        async for _ in runner.run_async(
            user_id=self.USER_ID,
            session_id=adk_session_id,
            new_message=types.Content(role="user", parts=[types.Part(text=message)]),
        ):
            pass

    async def _state(
        self, adk_sessions: InMemorySessionService, adk_session_id: str
    ) -> dict[str, Any]:
        adk_session = await adk_sessions.get_session(
            app_name=self.APP_NAME,
            user_id=self.USER_ID,
            session_id=adk_session_id,
        )
        return dict(adk_session.state if adk_session else {})

    async def _inject_state(
        self,
        adk_sessions: InMemorySessionService,
        adk_session_id: str,
        values: dict[str, Any],
        *,
        author: str | None = None,
    ) -> None:
        adk_session = await adk_sessions.get_session(
            app_name=self.APP_NAME,
            user_id=self.USER_ID,
            session_id=adk_session_id,
        )
        if adk_session is None:
            raise LookupError(f"ADK session not found: {adk_session_id}")
        await adk_sessions.append_event(
            adk_session,
            Event(
                author=author or self._fallback_label,
                actions=EventActions(state_delta=jsonable_encoder(values)),
            ),
        )

    def _deterministic_investigation(self, payload: dict[str, Any]) -> dict[str, Any]:
        incident_id = str(payload["incident_id"])
        supplier_id = str(payload["supplier_id"])
        component_id = str(payload["component_id"])
        order_id = str(payload["order_id"])
        with self.sessions() as session:
            tools = SupplyChainTools(session)
            supplier = tools.get_supplier(supplier_id)
            shipments = tools.get_shipments(order_id)
            try:
                inventory = tools.get_inventory(component_id)
            except LookupError:
                inventory = []
            production = tools.get_production_requirements(component_id)
            incident = session.get(IncidentRow, incident_id)
            if incident is None:
                raise LookupError(f"incident not found: {incident_id}")
            simulation = self._simulate(session, incident)
            missing = [] if simulation is not None else ["inventory records for " + component_id]
            source_supplier = SourceReference(
                source_system="synthetic_supplier_database",
                source_record_id=supplier_id,
                fields=["available_capacity", "quality_score", "reliability_score"],
            )
            source_order = SourceReference(
                source_system="synthetic_logistics_database",
                source_record_id=order_id,
                fields=["original_eta", "revised_eta"],
            )
            source_inventory = SourceReference(
                source_system="deterministic_supply_projection",
                source_record_id=component_id,
                fields=["available_quantity", "total_shortage_quantity"],
            )
            source_production = SourceReference(
                source_system="deterministic_supply_projection",
                source_record_id=component_id,
                fields=["estimated_downtime_days", "financial_exposure"],
            )
            available = sum(row.available_quantity for row in inventory)
            original_eta = min((row.original_eta for row in shipments), default=None)
            revised_eta = max((row.revised_eta for row in shipments), default=None)
            delay_days = max(
                (tools.calculate_delay_days(row) for row in shipments), default=0
            )
            remaining = sum(
                max(0, row.shipped_quantity - row.received_quantity)
                for row in shipments
            )
            safety_stock = sum(row.safety_stock for row in inventory)
            return {
                "triage_output": TriageOutput(
                    incident_id=incident_id,
                    affected_supplier_ids=[supplier_id],
                    affected_component_ids=[component_id],
                    affected_order_ids=[order_id],
                    investigation_scope=["supplier", "logistics", "inventory", "production"],
                    can_proceed=True,
                    rationale="All required persisted identifiers are present.",
                ).model_dump(mode="json"),
                "investigation_supplier": SupplierInvestigation(
                    summary="Authorized supplier record retrieved.",
                    supplier_id=supplier_id,
                    active=supplier.status == "ACTIVE",
                    available_capacity=supplier.available_capacity,
                    quality_score=supplier.quality_score,
                    reliability_score=supplier.reliability_score,
                    verified_facts=[
                        InvestigationFact(
                            field="available_capacity",
                            value=supplier.available_capacity,
                            unit="units",
                            source=source_supplier,
                        )
                    ],
                    tool_calls_used=["get_supplier_record"],
                ).model_dump(mode="json"),
                "investigation_logistics": LogisticsInvestigation(
                    summary="Authorized shipment records and deterministic delay retrieved.",
                    order_id=order_id,
                    original_eta=original_eta,
                    revised_eta=revised_eta,
                    delay_days=delay_days,
                    remaining_inbound_quantity=remaining,
                    calculated_facts=[
                        InvestigationFact(
                            field="delay_days",
                            value=delay_days,
                            unit="days",
                            source=source_order,
                        )
                    ],
                    tool_calls_used=["get_order_shipments"],
                ).model_dump(mode="json"),
                "investigation_inventory": InventoryInvestigation(
                    summary=(
                        "Inventory and supply projection calculated from persisted records."
                        if simulation is not None else
                        "Inventory records are missing; no supply projection was produced."
                    ),
                    component_id=component_id,
                    on_hand_quantity=sum(row.on_hand_quantity for row in inventory),
                    reserved_quantity=sum(row.reserved_quantity for row in inventory),
                    available_quantity=available,
                    safety_stock=safety_stock,
                    first_safety_stock_breach_date=simulation.first_safety_stock_breach_date if simulation else None,
                    first_shortage_date=simulation.first_actual_shortage_date if simulation else None,
                    total_shortage_quantity=simulation.total_shortage_quantity if simulation else 0,
                    calculated_facts=[
                        InvestigationFact(
                            field="total_shortage_quantity",
                            value=simulation.total_shortage_quantity,
                            unit="units",
                            source=source_inventory,
                        )
                    ] if simulation else [],
                    missing_data=missing,
                    tool_calls_used=["get_component_inventory", "project_component_supply"],
                ).model_dump(mode="json"),
                "investigation_production": ProductionInvestigation(
                    summary="Production impact calculated from persisted requirements.",
                    component_id=component_id,
                    affected_line_ids=[row.production_line_id for row in production],
                    planned_daily_component_requirement=sum(
                        row.planned_daily_output * row.component_units_per_product
                        for row in production
                    ),
                    estimated_downtime_days=simulation.estimated_downtime_days if simulation else 0.0,
                    estimated_financial_exposure=simulation.financial_exposure if simulation else 0.0,
                    calculated_facts=[
                        InvestigationFact(
                            field="financial_exposure",
                            value=simulation.financial_exposure,
                            unit="currency_units",
                            source=source_production,
                        )
                    ] if simulation else [],
                    missing_data=missing,
                    tool_calls_used=["get_production_requirements", "project_component_supply"],
                ).model_dump(mode="json"),
            }


    def _record_fallback_agent(
        self, incident_id: str, workflow_run_id: str, agent_name: str
    ) -> None:
        now = datetime.now(timezone.utc)
        with self.sessions() as session:
            prior_failures = session.scalars(
                select(AgentRunRow).where(
                    AgentRunRow.workflow_run_id == workflow_run_id,
                    AgentRunRow.agent_name == agent_name,
                    AgentRunRow.status == "FAILED",
                )
            ).all()
            for row in prior_failures:
                row.status = "RECOVERED"
            session.add(
                AgentRunRow(
                    execution_id=str(uuid4()),
                    incident_id=incident_id,
                    workflow_run_id=workflow_run_id,
                    agent_name=agent_name,
                    start_time=now,
                    end_time=now,
                    duration_ms=0.0,
                    status="COMPLETED",
                    retry_count=0,
                    model_identifier=self._fallback_label,
                    token_usage={},
                )
            )
            session.commit()

    def _run_adk_supervision_stage(
        self,
        incident_id: str,
        workflow_run_id: str,
        state: dict[str, Any],
    ) -> dict[str, Any]:
        started = datetime.now(timezone.utc)
        started_clock = time.perf_counter()
        execution_id = str(uuid4())
        with self.sessions() as session:
            session.add(
                AgentRunRow(
                    execution_id=execution_id,
                    incident_id=incident_id,
                    workflow_run_id=workflow_run_id,
                    agent_name="adk_state_supervisor",
                    start_time=started,
                    status="RUNNING",
                    retry_count=0,
                    model_identifier="google-adk/session-state",
                    token_usage={},
                )
            )
            session.commit()
        required = [
            "triage_output",
            "investigation_supplier",
            "investigation_logistics",
            "investigation_inventory",
            "investigation_production",
        ]
        try:
            result = run_adk_state_supervisor(
                incident_id=incident_id,
                shared_state=state,
                required_outputs=required,
            )
            if result.status != "READY":
                raise ValueError(result.summary)
            status = "COMPLETED"
            error = None
            return result.model_dump(mode="json")
        except Exception as exc:
            status = "FAILED"
            error = str(exc)[:500]
            raise
        finally:
            ended = datetime.now(timezone.utc)
            with self.sessions() as session:
                row = session.get(AgentRunRow, execution_id)
                if row:
                    row.status = status
                    row.error = error
                    row.end_time = ended
                    row.duration_ms = round(
                        (time.perf_counter() - started_clock) * 1000, 3
                    )
                session.commit()

    def _record_crewai_role_runs(
        self,
        incident_id: str,
        workflow_run_id: str,
        research: Any,
    ) -> None:
        if not isinstance(research, dict):
            return
        roles = research.get("role_outputs") or []
        name_map = {
            "Supplier Researcher": "crewai_supplier_researcher",
            "Supplier Analyst": "crewai_supplier_analyst",
            "Supplier Reviewer": "crewai_supplier_reviewer",
        }
        now = datetime.now(timezone.utc)
        with self.sessions() as session:
            for role in roles:
                if not isinstance(role, dict):
                    continue
                agent_name = name_map.get(str(role.get("role")))
                if not agent_name:
                    continue
                existing = session.scalar(
                    select(AgentRunRow).where(
                        AgentRunRow.workflow_run_id == workflow_run_id,
                        AgentRunRow.agent_name == agent_name,
                        AgentRunRow.tool_name.is_(None),
                    )
                )
                if existing:
                    existing.status = str(role.get("status") or "COMPLETED")
                    existing.error = None
                    existing.end_time = now
                    existing.model_identifier = str(
                        role.get("model_identifier") or "crewai/sequential-role"
                    )
                else:
                    session.add(AgentRunRow(
                        execution_id=str(uuid4()),
                        incident_id=incident_id,
                        workflow_run_id=workflow_run_id,
                        agent_name=agent_name,
                        start_time=now,
                        end_time=now,
                        duration_ms=None,
                        status=str(role.get("status") or "COMPLETED"),
                        retry_count=0,
                        model_identifier=str(
                            role.get("model_identifier") or "crewai/sequential-role"
                        ),
                        token_usage={},
                    ))
            session.commit()

    def _publish_agent_outputs(
        self, workflow_run_id: str, state: dict[str, Any]
    ) -> None:
        with self.sessions() as session:
            row = session.get(WorkflowRunRow, workflow_run_id)
            if row is None:
                return
            persisted = dict(row.state or {})
            outputs = dict(persisted.get("agent_outputs") or {})
            for key in self.LIVE_OUTPUT_KEYS:
                if state.get(key) is not None:
                    outputs[key] = jsonable_encoder(
                        self._structured_value(state.get(key))
                    )
            alternative = outputs.get("alternative_supplier_research")
            if isinstance(alternative, dict):
                role_key_map = {
                    "Supplier Researcher": "crewai_supplier_researcher",
                    "Supplier Analyst": "crewai_supplier_analyst",
                    "Supplier Reviewer": "crewai_supplier_reviewer",
                }
                for role in alternative.get("role_outputs") or []:
                    if not isinstance(role, dict):
                        continue
                    output_key = role_key_map.get(str(role.get("role")))
                    if output_key:
                        outputs[output_key] = jsonable_encoder(role)
            row.state = {**persisted, "agent_outputs": outputs}
            session.commit()

    def _simulate(self, session: Session, incident: IncidentRow) -> SimulationResult | None:
        """Return None (never a guess) when mandatory simulation inputs are missing."""
        if not incident.component_id or not incident.order_id:
            return None
        tools = SupplyChainTools(session)
        end = self.simulation_date + timedelta(days=self.horizon_days - 1)
        try:
            inventory = tools.get_inventory(incident.component_id)
        except LookupError:
            return None
        return SupplySimulator().simulate(
            start_date=self.simulation_date,
            horizon_days=self.horizon_days,
            inventory=inventory,
            demand=tools.get_demand(incident.component_id, self.simulation_date, end),
            shipments=tools.get_shipments(incident.order_id),
            production_requirements=tools.get_production_requirements(
                incident.component_id
            ),
        )

    def _incident_payload(self, incident_id: str) -> dict[str, Any]:
        with self.sessions() as session:
            incident = session.get(IncidentRow, incident_id)
            if incident is None:
                raise LookupError(f"incident not found: {incident_id}")
            return {
                column.name: getattr(incident, column.name)
                for column in incident.__table__.columns
            }

    def _progress(
        self, workflow_run_id: str, phase: str, phase_label: str, percent: int
    ) -> None:
        with self.sessions() as session:
            row = session.get(WorkflowRunRow, workflow_run_id)
            if row is None:
                return
            row.state = {
                **dict(row.state or {}),
                "phase": phase,
                "phase_label": phase_label,
                "progress_percent": percent,
            }
            session.commit()


    def _model_candidates(self, preferred: str) -> list[str]:
        configured = [
            item.strip()
            for item in self.settings.gemini_fallback_models.split(",")
            if item.strip()
        ]
        return list(dict.fromkeys([preferred, self.model, *configured]))

    @classmethod
    def _is_transient(cls, error: BaseException) -> bool:
        api_error = cls._find_api_error(error)
        return bool(api_error and getattr(api_error, "code", None) in {429, 500, 502, 503, 504})

    @staticmethod
    def _find_api_error(error: BaseException) -> APIError | None:
        current: BaseException | None = error
        visited: set[int] = set()
        while current is not None and id(current) not in visited:
            visited.add(id(current))
            if isinstance(current, APIError):
                return current
            current = current.__cause__ or current.__context__
        return None

    @classmethod
    def _friendly_error(cls, error: Exception) -> str:
        if isinstance(error, WorkflowUpstreamUnavailableError) or cls._is_transient(error):
            return "Gemini is temporarily busy. The incident is safe to retry."
        api_error = cls._find_api_error(error)
        if api_error:
            return f"Gemini rejected the configured model request (HTTP {getattr(api_error, 'code', 'unknown')})."
        return str(error)[:500]

    @staticmethod
    def _structured_value(value: Any) -> Any:
        if isinstance(value, BaseModel):
            return value.model_dump(mode="json")
        if not isinstance(value, str):
            return value
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            start, end = value.find("{"), value.rfind("}")
            if start >= 0 and end > start:
                try:
                    return json.loads(value[start : end + 1])
                except json.JSONDecodeError:
                    pass
        return {"summary": value}
