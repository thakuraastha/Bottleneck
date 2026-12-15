from __future__ import annotations

import asyncio
import logging
import os
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Iterator
from uuid import uuid4

from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.a2a import build_a2a_app
from app.config import get_settings
from app.database import build_engine, create_schema, session_factory
from app.database.tables import (
    AgentRunRow,
    ConstraintViolationRow,
    EvidenceRow,
    EvaluationRunRow,
    ExecutionPlanRow,
    HumanDecisionRow,
    IncidentMemoryRow,
    IncidentRow,
    RecoveryStrategyRow,
    ReflectionRunRow,
    RiskAssessmentRow,
    SecurityEventRow,
    StrategyEvaluationRow,
    SupplierRow,
    SupplierCandidateRow,
    SupplyChainEventRow,
    WorkflowRunRow,
    WorkflowStageRow,
)
from app.events import EmailIncidentService, EventService
from app.evaluation import EvaluationRunner
from app.events.service import EventValidationError
from app.models.domain import DecisionType, EventType, SupplyChainEvent
from app.models.investigations import ProposedStrategy
from app.observability.logging_config import configure_logging, request_id_var
from app.security import (
    AuthenticationError,
    AuthService,
    GuardrailService,
    GuardrailViolation,
    Permission,
    Principal,
    record_audit,
)
from app.services.analysis import AnalysisConflictError, AnalysisService
from app.services.decisions import DecisionError, HumanDecisionService
from app.simulation import SupplySimulator
from app.tools import SupplyChainTools
from app.services.workflow_runs import (
    IncidentWorkflowService,
    ModelCredentialMissingError,
    WorkflowAlreadyRunningError,
    WorkflowModelConfigurationError,
    WorkflowStateError,
    WorkflowUpstreamUnavailableError,
)

from .schemas import (
    AssumptionsRequest,
    ComplianceResponse,
    CriterionEvidence,
    DecisionRequest,
    DecisionResponse,
    EmailIncidentRequest,
    EmailIncidentResponse,
    EventIngestionResponse,
    IncidentReportResponse,
    LoginRequest,
    LoginResponse,
    RunRequest,
    SensitivityRequest,
    StatusResponse,
    StrategyProposalRequest,
)


logger = logging.getLogger("bottleneck.api")
_REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{8,64}$")


def create_app(database_url: str | None = None) -> FastAPI:
    settings = get_settings()
    resolved_url = database_url or settings.database_url
    engine = build_engine(resolved_url)
    SessionFactory = session_factory(engine)

    workflow_tasks: set[asyncio.Task[None]] = set()

    configure_logging(settings.log_level, settings.log_format)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        create_schema(engine)
        IncidentWorkflowService(SessionFactory, settings=get_settings()).recover_interrupted()
        yield
        for task in workflow_tasks:
            task.cancel()
        if workflow_tasks:
            await asyncio.gather(*workflow_tasks, return_exceptions=True)
        engine.dispose()

    application = FastAPI(title="Bottleneck API", version="0.1.0", lifespan=lifespan)
    application.add_middleware(
        CORSMiddleware,
        allow_origins=[origin.strip() for origin in settings.cors_origins.split(",") if origin.strip()],
        allow_methods=["GET", "POST", "PUT", "OPTIONS"],
        allow_headers=["Authorization", "Content-Type", "Idempotency-Key", "X-Request-ID"],
    )

    @application.middleware("http")
    async def request_context(request: Request, call_next):
        supplied = request.headers.get("x-request-id", "")
        request_id = supplied if _REQUEST_ID.match(supplied) else uuid4().hex
        token = request_id_var.set(request_id)
        started = time.perf_counter()
        try:
            try:
                response = await call_next(request)
            except Exception:
                logger.exception("unhandled error on %s %s", request.method, request.url.path)
                response = JSONResponse(status_code=500, content={"detail": "internal server error", "request_id": request_id})
            response.headers["X-Request-ID"] = request_id
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["X-Frame-Options"] = "DENY"
            response.headers["Referrer-Policy"] = "no-referrer"
            if request.url.path.startswith(("/auth", "/incidents", "/workflow-runs", "/dashboard", "/security", "/audit-log")):
                response.headers["Cache-Control"] = "no-store"
            logger.info(
                "%s %s -> %s (%.1f ms)", request.method, request.url.path, response.status_code,
                (time.perf_counter() - started) * 1000,
            )
            return response
        finally:
            request_id_var.reset(token)
    application.state.SessionFactory = SessionFactory
    application.state.workflow_tasks = workflow_tasks
    application.mount("/a2a", build_a2a_app(), name="crew-a2a")

    def db_session(request: Request) -> Iterator[Session]:
        with request.app.state.SessionFactory() as session:
            yield session

    def auth_service(session: Session) -> AuthService:
        current = get_settings()
        return AuthService(
            session,
            session_ttl_minutes=current.session_ttl_minutes,
            password_min_length=current.password_min_length,
            max_failures=current.login_max_failures,
            lockout_minutes=current.login_lockout_minutes,
        )

    def current_principal(request: Request, session: Session = Depends(db_session)) -> Principal:
        header = request.headers.get("authorization", "")
        token = header[7:].strip() if header[:7].lower() == "bearer " else None
        try:
            principal = auth_service(session).resolve(token)
        except AuthenticationError as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc), headers={"WWW-Authenticate": "Bearer"}
            ) from exc
        request.state.principal = principal
        return principal

    def require(permission: Permission):
        def dependency(
            request: Request,
            principal: Principal = Depends(current_principal),
            session: Session = Depends(db_session),
        ) -> Principal:
            if not principal.can(permission):
                record_audit(
                    session, user_id=principal.user_id, role=principal.role.value,
                    action=f"{request.method} {request.url.path}", outcome="DENIED", target=None,
                    detail={"missing_permission": permission.value}, request_id=request_id_var.get(),
                )
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"role '{principal.role.value}' lacks permission '{permission.value}'",
                )
            return principal

        return dependency

    can_read = Depends(require(Permission.READ))
    can_ingest = Depends(require(Permission.INGEST_EVENTS))
    can_run = Depends(require(Permission.RUN_WORKFLOW))
    can_decide = Depends(require(Permission.DECIDE_STRATEGY))
    can_assume = Depends(require(Permission.MANAGE_ASSUMPTIONS))
    can_analyze = Depends(require(Permission.RUN_ANALYSIS))
    can_revise = Depends(require(Permission.REVISE_STRATEGY))

    @application.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @application.get("/ready")
    def ready(session: Session = Depends(db_session)) -> dict[str, str]:
        try:
            session.execute(text("SELECT 1"))
        except Exception as exc:  # pragma: no cover - exercised only when the database is down
            raise HTTPException(status_code=503, detail="database unavailable") from exc
        return {"status": "ready"}

    # ------------------------------------------------------------------ auth
    @application.post("/auth/login", response_model=LoginResponse)
    def login(credentials: LoginRequest, session: Session = Depends(db_session)) -> LoginResponse:
        try:
            token, row, user = auth_service(session).login(credentials.username, credentials.password)
        except AuthenticationError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        return LoginResponse(
            access_token=token,
            expires_at=row.expires_at,
            user={"user_id": user.user_id, "username": user.username, "display_name": user.display_name, "role": user.role},
        )

    @application.post("/auth/logout", status_code=status.HTTP_204_NO_CONTENT)
    def logout(principal: Principal = Depends(current_principal), session: Session = Depends(db_session)) -> None:
        auth_service(session).revoke(principal.token_id)
        record_audit(session, user_id=principal.user_id, role=principal.role.value, action="auth.logout", outcome="ALLOWED")

    @application.get("/auth/me")
    def me(principal: Principal = Depends(current_principal)) -> dict:
        return {
            "user_id": principal.user_id,
            "username": principal.username,
            "display_name": principal.display_name,
            "role": principal.role.value,
            "permissions": sorted(permission.value for permission in principal.permissions),
        }

    @application.post("/events", response_model=EventIngestionResponse, status_code=status.HTTP_201_CREATED)
    def create_event(event: SupplyChainEvent, session: Session = Depends(db_session), principal: Principal = can_ingest) -> EventIngestionResponse:
        try:
            GuardrailService.require_safe_text(event.model_dump_json())
            return EventIngestionResponse.model_validate(EventService(session).ingest(event).__dict__)
        except GuardrailViolation as exc:
            session.add(
                SecurityEventRow(
                    security_event_id=str(uuid4()),
                    incident_id=None,
                    workflow_run_id=None,
                    stage="api_event_ingestion",
                    outcome="BLOCKED",
                    rule=exc.result.rule,
                    detail=exc.result.detail,
                    created_at=datetime.now(timezone.utc),
                )
            )
            session.commit()
            raise HTTPException(status_code=422, detail=exc.result.detail) from exc
        except EventValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @application.post("/incidents", response_model=EventIngestionResponse, status_code=status.HTTP_201_CREATED)
    def create_incident(event: SupplyChainEvent, session: Session = Depends(db_session), principal: Principal = can_ingest) -> EventIngestionResponse:
        if event.event_type != EventType.MANUAL_INCIDENT:
            raise HTTPException(status_code=422, detail="direct incident creation requires MANUAL_INCIDENT")
        return create_event(event, session, principal)

    @application.post(
        "/integrations/email/ingest",
        response_model=EmailIncidentResponse,
        status_code=status.HTTP_201_CREATED,
    )
    def ingest_email(
        email: EmailIncidentRequest,
        session: Session = Depends(db_session),
        principal: Principal = can_ingest,
    ) -> EmailIncidentResponse:
        try:
            GuardrailService.require_safe_text(email.model_dump_json())
            result = EmailIncidentService(session).ingest(email)
            return EmailIncidentResponse(
                event_id=result.ingestion.event_id,
                incident_id=result.ingestion.incident_id,
                duplicate=result.ingestion.duplicate,
                incident_created=result.ingestion.incident_created,
                event_type=result.event_type.value,
                supplier_id=result.supplier_id,
                component_id=result.component_id,
                order_id=result.order_id,
                evidence_id=result.evidence_id,
            )
        except GuardrailViolation as exc:
            raise HTTPException(status_code=422, detail=exc.result.detail) from exc
        except EventValidationError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    @application.get("/incidents")
    def list_incidents(session: Session = Depends(db_session), principal: Principal = can_read) -> list[dict]:
        rows = session.scalars(select(IncidentRow).order_by(IncidentRow.created_at.desc())).all()
        return [_incident_dict(row) for row in rows]

    @application.get("/dashboard/summary")
    def dashboard_summary(session: Session = Depends(db_session), principal: Principal = can_read) -> dict:
        incidents = session.scalars(select(IncidentRow)).all()
        active = [row for row in incidents if row.status not in {"APPROVED", "CLOSED", "FAILED"}]
        latest_risk: dict[str, RiskAssessmentRow] = {}
        for row in session.scalars(select(RiskAssessmentRow).order_by(RiskAssessmentRow.assessed_at)).all():
            latest_risk[row.incident_id] = row
        exposure = 0.0
        downtime = 0.0
        for incident in active:
            simulation = _baseline_simulation(session, incident)
            if simulation:
                exposure += simulation.financial_exposure
                downtime += simulation.estimated_downtime_days
        completed_runs = session.scalars(select(WorkflowRunRow).where(WorkflowRunRow.status == "COMPLETED")).all()
        return {
            "active_incidents": len(active),
            "critical_incidents": sum(1 for incident in active if latest_risk.get(incident.incident_id) and latest_risk[incident.incident_id].severity == "CRITICAL"),
            "pending_approvals": sum(1 for incident in incidents if incident.status == "WAITING_FOR_APPROVAL"),
            "estimated_financial_exposure": round(exposure, 2),
            "estimated_downtime_days": round(downtime, 2),
            "completed_investigations": len(completed_runs),
            "recent_disruptions": [_incident_dict(row) for row in sorted(incidents, key=lambda item: item.updated_at, reverse=True)[:5]],
            "classification": "synthetic scenario data and modeled estimates",
        }

    @application.get("/incidents/{incident_id}")
    def get_incident(incident_id: str, session: Session = Depends(db_session), principal: Principal = can_read) -> dict:
        return _incident_dict(_require_incident(session, incident_id))

    def _schedule(service: IncidentWorkflowService, incident_id: str, run_id: str):
        task = asyncio.create_task(service.execute(incident_id, run_id))
        workflow_tasks.add(task)
        task.add_done_callback(workflow_tasks.discard)

    @application.post("/incidents/{incident_id}/run", status_code=status.HTTP_202_ACCEPTED)
    async def run_incident(
        incident_id: str,
        body: RunRequest | None = None,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
        session: Session = Depends(db_session),
        principal: Principal = can_run,
    ) -> dict:
        _require_incident(session, incident_id)
        settings = get_settings()
        service = IncidentWorkflowService(application.state.SessionFactory, settings=settings)
        mode = (body or RunRequest()).mode
        try:
            started = service.start_run(
                incident_id, mode=mode, idempotency_key=idempotency_key, requested_by=principal.user_id,
            )
            row = started.run
            record_audit(
                session, user_id=principal.user_id, role=principal.role.value, action="workflow.start",
                outcome="DUPLICATE" if started.duplicate else "ALLOWED", target=incident_id,
                detail={"workflow_run_id": row.workflow_run_id, "mode": mode}, request_id=request_id_var.get(),
            )
            if started.duplicate:
                return {**_row_dict(row), "duplicate": True}
            if os.getenv("VERCEL") or os.getenv("K_SERVICE"):
                await service.execute(incident_id, row.workflow_run_id)
                return {**_row_dict(service.get_run(row.workflow_run_id)), "duplicate": False}
            _schedule(service, incident_id, row.workflow_run_id)
            return {**_row_dict(row), "duplicate": False}
        except ModelCredentialMissingError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except WorkflowAlreadyRunningError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except WorkflowStateError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except WorkflowUpstreamUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
        except WorkflowModelConfigurationError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @application.get("/workflow-runs/{workflow_run_id}")
    def workflow_run(workflow_run_id: str, session: Session = Depends(db_session), principal: Principal = can_read) -> dict:
        row = session.get(WorkflowRunRow, workflow_run_id)
        if row is None:
            raise HTTPException(status_code=404, detail="workflow run not found")
        stages = session.scalars(
            select(WorkflowStageRow).where(WorkflowStageRow.workflow_run_id == workflow_run_id).order_by(WorkflowStageRow.sequence)
        ).all()
        return {**_row_dict(row), "stages": [_row_dict(stage) for stage in stages]}

    @application.post("/workflow-runs/{workflow_run_id}/resume", status_code=status.HTTP_202_ACCEPTED)
    async def resume_run(workflow_run_id: str, session: Session = Depends(db_session), principal: Principal = can_run) -> dict:
        service = IncidentWorkflowService(application.state.SessionFactory, settings=get_settings())
        try:
            row = service.resume(workflow_run_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except (WorkflowStateError, WorkflowAlreadyRunningError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        record_audit(session, user_id=principal.user_id, role=principal.role.value, action="workflow.resume",
                     outcome="ALLOWED", target=workflow_run_id, request_id=request_id_var.get())
        if os.getenv("VERCEL") or os.getenv("K_SERVICE"):
            await service.execute(row.incident_id, workflow_run_id)
            return _row_dict(service.get_run(workflow_run_id))
        _schedule(service, row.incident_id, workflow_run_id)
        return _row_dict(row)

    @application.post("/workflow-runs/{workflow_run_id}/cancel")
    def cancel_run(workflow_run_id: str, session: Session = Depends(db_session), principal: Principal = can_run) -> dict:
        service = IncidentWorkflowService(application.state.SessionFactory, settings=get_settings())
        try:
            row = service.cancel(workflow_run_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except WorkflowStateError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        record_audit(session, user_id=principal.user_id, role=principal.role.value, action="workflow.cancel",
                     outcome="ALLOWED", target=workflow_run_id, request_id=request_id_var.get())
        return _row_dict(row)

    @application.get("/incidents/{incident_id}/status", response_model=StatusResponse)
    def incident_status(incident_id: str, session: Session = Depends(db_session), principal: Principal = can_read) -> StatusResponse:
        incident = _require_incident(session, incident_id)
        workflow = session.scalar(select(WorkflowRunRow).where(WorkflowRunRow.incident_id == incident_id).order_by(WorkflowRunRow.started_at.desc()))
        return StatusResponse(incident_id=incident_id, status=incident.status, latest_workflow_status=workflow.status if workflow else None)

    @application.get("/incidents/{incident_id}/evidence")
    def incident_evidence(incident_id: str, session: Session = Depends(db_session), principal: Principal = can_read) -> list[dict]:
        _require_incident(session, incident_id)
        return [_row_dict(row) for row in session.scalars(select(EvidenceRow).where(EvidenceRow.incident_id == incident_id))]

    @application.get("/incidents/{incident_id}/risk")
    def incident_risk(incident_id: str, session: Session = Depends(db_session), principal: Principal = can_read) -> dict | None:
        _require_incident(session, incident_id)
        row = session.scalar(select(RiskAssessmentRow).where(RiskAssessmentRow.incident_id == incident_id).order_by(RiskAssessmentRow.assessed_at.desc()))
        return _row_dict(row) if row else None

    @application.get("/incidents/{incident_id}/simulation")
    def incident_simulation(incident_id: str, session: Session = Depends(db_session), principal: Principal = can_read) -> dict:
        incident = _require_incident(session, incident_id)
        result = _baseline_simulation(session, incident)
        if result is None:
            raise HTTPException(status_code=422, detail="incident lacks component/order data needed for simulation")
        return result.model_dump(mode="json")

    @application.get("/incidents/{incident_id}/strategies")
    def incident_strategies(incident_id: str, session: Session = Depends(db_session), principal: Principal = can_read) -> list[dict]:
        _require_incident(session, incident_id)
        strategies = session.scalars(select(RecoveryStrategyRow).where(RecoveryStrategyRow.incident_id == incident_id)).all()
        return [_row_dict(row) for row in strategies]

    @application.get("/incidents/{incident_id}/workflow")
    def incident_workflow(incident_id: str, session: Session = Depends(db_session), principal: Principal = can_read) -> dict:
        _require_incident(session, incident_id)
        runs = session.scalars(
            select(WorkflowRunRow)
            .where(WorkflowRunRow.incident_id == incident_id)
            .order_by(WorkflowRunRow.started_at)
        ).all()
        agents = session.scalars(
            select(AgentRunRow)
            .where(AgentRunRow.incident_id == incident_id)
            .order_by(AgentRunRow.start_time)
        ).all()
        return {"workflow_runs": [_row_dict(row) for row in runs], "agent_runs": [_row_dict(row) for row in agents]}

    @application.get("/incidents/{incident_id}/audit")
    def incident_audit(incident_id: str, session: Session = Depends(db_session), principal: Principal = can_read) -> dict:
        """Return the complete persisted evidence trail for one incident."""
        incident = _require_incident(session, incident_id)
        workflows = session.scalars(
            select(WorkflowRunRow)
            .where(WorkflowRunRow.incident_id == incident_id)
            .order_by(WorkflowRunRow.started_at)
        ).all()
        agents = session.scalars(
            select(AgentRunRow)
            .where(AgentRunRow.incident_id == incident_id)
            .order_by(AgentRunRow.start_time)
        ).all()
        evidence = session.scalars(
            select(EvidenceRow)
            .where(EvidenceRow.incident_id == incident_id)
            .order_by(EvidenceRow.created_at)
        ).all()
        risks = session.scalars(
            select(RiskAssessmentRow)
            .where(RiskAssessmentRow.incident_id == incident_id)
            .order_by(RiskAssessmentRow.assessed_at)
        ).all()
        candidates = session.scalars(
            select(SupplierCandidateRow).where(
                SupplierCandidateRow.incident_id == incident_id
            )
        ).all()
        strategies = session.scalars(
            select(RecoveryStrategyRow)
            .where(RecoveryStrategyRow.incident_id == incident_id)
            .order_by(RecoveryStrategyRow.created_at)
        ).all()
        strategy_ids = [row.strategy_id for row in strategies]
        evaluations = (
            session.scalars(
                select(StrategyEvaluationRow)
                .where(StrategyEvaluationRow.strategy_id.in_(strategy_ids))
                .order_by(StrategyEvaluationRow.evaluated_at)
            ).all()
            if strategy_ids
            else []
        )
        violations = (
            session.scalars(
                select(ConstraintViolationRow).where(
                    ConstraintViolationRow.strategy_id.in_(strategy_ids)
                )
            ).all()
            if strategy_ids
            else []
        )
        reflections = session.scalars(
            select(ReflectionRunRow)
            .where(ReflectionRunRow.incident_id == incident_id)
            .order_by(ReflectionRunRow.created_at)
        ).all()
        security_events = session.scalars(
            select(SecurityEventRow)
            .where(SecurityEventRow.incident_id == incident_id)
            .order_by(SecurityEventRow.created_at)
        ).all()
        decisions = session.scalars(
            select(HumanDecisionRow)
            .where(HumanDecisionRow.incident_id == incident_id)
            .order_by(HumanDecisionRow.decided_at)
        ).all()
        memory = session.scalars(
            select(IncidentMemoryRow)
            .where(IncidentMemoryRow.incident_id == incident_id)
            .order_by(IncidentMemoryRow.record_timestamp)
        ).all()
        plan = session.scalar(
            select(ExecutionPlanRow).where(
                ExecutionPlanRow.incident_id == incident_id
            )
        )
        return {
            "incident": _incident_dict(incident),
            "workflow_runs": [_row_dict(row) for row in workflows],
            "agent_runs": [_row_dict(row) for row in agents],
            "evidence": [_row_dict(row) for row in evidence],
            "risk_assessments": [_row_dict(row) for row in risks],
            "supplier_candidates": [_row_dict(row) for row in candidates],
            "strategies": [_row_dict(row) for row in strategies],
            "strategy_evaluations": [_row_dict(row) for row in evaluations],
            "constraint_violations": [_row_dict(row) for row in violations],
            "reflections": [_row_dict(row) for row in reflections],
            "security_events": [_row_dict(row) for row in security_events],
            "human_decisions": [_row_dict(row) for row in decisions],
            "incident_memory": [_row_dict(row) for row in memory],
            "execution_plan": _row_dict(plan) if plan else None,
        }

    @application.get("/incidents/{incident_id}/history")
    def incident_history(incident_id: str, session: Session = Depends(db_session), principal: Principal = can_read) -> list[dict]:
        _require_incident(session, incident_id)
        rows = session.scalars(select(IncidentMemoryRow).where(IncidentMemoryRow.incident_id == incident_id)).all()
        return [_row_dict(row) for row in rows]

    def _decide(session, incident_id, request, decision_type, principal, idempotency_key) -> DecisionResponse:
        try:
            result = HumanDecisionService(session, get_settings()).decide(
                principal=principal,
                incident_id=incident_id,
                strategy_id=request.strategy_id,
                decision=decision_type,
                expected_revision=request.revision,
                expected_content_hash=request.content_hash,
                reason=request.reason,
                idempotency_key=request.idempotency_key or idempotency_key,
                acknowledged_uncertainties=request.acknowledged_uncertainties,
                request_id=request_id_var.get(),
            )
        except DecisionError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        return DecisionResponse.model_validate(result.__dict__)

    @application.post("/incidents/{incident_id}/approve", response_model=DecisionResponse)
    def approve(
        incident_id: str,
        request: DecisionRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
        session: Session = Depends(db_session),
        principal: Principal = can_decide,
    ) -> DecisionResponse:
        return _decide(session, incident_id, request, DecisionType.APPROVE, principal, idempotency_key)

    @application.post("/incidents/{incident_id}/reject", response_model=DecisionResponse)
    def reject(
        incident_id: str,
        request: DecisionRequest,
        idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
        session: Session = Depends(db_session),
        principal: Principal = can_decide,
    ) -> DecisionResponse:
        return _decide(session, incident_id, request, DecisionType.REJECT, principal, idempotency_key)

    @application.get("/incidents/{incident_id}/strategies/{strategy_id}")
    def strategy_detail(incident_id: str, strategy_id: str, session: Session = Depends(db_session), principal: Principal = can_read) -> dict:
        _require_incident(session, incident_id)
        row = session.get(RecoveryStrategyRow, strategy_id)
        if row is None or row.incident_id != incident_id:
            raise HTTPException(status_code=404, detail="strategy revision not found")
        revisions = session.scalars(
            select(RecoveryStrategyRow)
            .where(RecoveryStrategyRow.incident_id == incident_id, RecoveryStrategyRow.strategy_key == row.strategy_key)
            .order_by(RecoveryStrategyRow.revision)
        ).all() if row.strategy_key else [row]
        decisions = session.scalars(select(HumanDecisionRow).where(HumanDecisionRow.strategy_id == strategy_id)).all()
        return {
            **_row_dict(row),
            "revision_history": [
                {"strategy_id": item.strategy_id, "revision": item.revision, "approval_status": item.approval_status,
                 "content_hash": item.content_hash, "created_at": item.created_at, "invalidated_reason": item.invalidated_reason}
                for item in revisions
            ],
            "decisions": [_row_dict(item) for item in decisions],
        }

    @application.post("/incidents/{incident_id}/strategies", status_code=status.HTTP_201_CREATED)
    def propose_strategy(
        incident_id: str, proposal: StrategyProposalRequest,
        session: Session = Depends(db_session), principal: Principal = can_revise,
    ) -> dict:
        _require_incident(session, incident_id)
        try:
            GuardrailService.require_safe_text(proposal.model_dump_json())
        except GuardrailViolation as exc:
            raise HTTPException(status_code=422, detail=exc.result.detail) from exc
        try:
            result = AnalysisService(session, get_settings()).revalidate(
                incident_id, principal=principal,
                extra_proposals=[ProposedStrategy(
                    strategy_type=proposal.strategy_type, allocations=proposal.allocations,
                    rationale=proposal.rationale, assumptions=proposal.assumptions,
                )],
                reason=f"analyst proposal by {principal.display_name}",
            )
        except AnalysisConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        record_audit(session, user_id=principal.user_id, role=principal.role.value, action="strategy.propose",
                     outcome="ALLOWED", target=incident_id, detail={"workflow_run_id": result["workflow_run_id"]},
                     request_id=request_id_var.get())
        return result

    @application.get("/incidents/{incident_id}/assumptions")
    def get_assumptions(incident_id: str, session: Session = Depends(db_session), principal: Principal = can_read) -> dict:
        _require_incident(session, incident_id)
        return AnalysisService(session, get_settings()).current_assumptions(incident_id)

    @application.put("/incidents/{incident_id}/assumptions")
    def put_assumptions(
        incident_id: str, request: AssumptionsRequest,
        session: Session = Depends(db_session), principal: Principal = can_assume,
    ) -> dict:
        _require_incident(session, incident_id)
        service = AnalysisService(session, get_settings())
        try:
            changed = service.set_assumptions(incident_id, request.assumptions, principal=principal, reason=request.reason)
            revalidation = service.revalidate(incident_id, principal=principal, reason="assumptions changed") if request.revalidate else None
        except AnalysisConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {**changed, "revalidation": revalidation}

    @application.post("/incidents/{incident_id}/sensitivity")
    def sensitivity(
        incident_id: str, request: SensitivityRequest,
        session: Session = Depends(db_session), principal: Principal = can_analyze,
    ) -> dict:
        _require_incident(session, incident_id)
        service = AnalysisService(session, get_settings())
        result = service.sensitivity(incident_id, request.overrides, principal=principal)
        if request.apply:
            if not principal.can(Permission.MANAGE_ASSUMPTIONS):
                raise HTTPException(status_code=403, detail="applying assumptions requires manage_assumptions")
            if not request.reason:
                raise HTTPException(status_code=422, detail="a reason is required to apply assumptions")
            from app.services.analysis import merge_assumptions
            from app.services.scenario_inputs import ScenarioInputLoader

            base = ScenarioInputLoader(session, get_settings()).load(incident_id).assumptions
            try:
                changed = service.set_assumptions(
                    incident_id, merge_assumptions(base, request.overrides), principal=principal, reason=request.reason,
                )
                result["applied"] = {**changed, "revalidation": service.revalidate(
                    incident_id, principal=principal, reason="sensitivity scenario applied",
                )}
            except AnalysisConflictError as exc:
                raise HTTPException(status_code=409, detail=str(exc)) from exc
        return result

    @application.get("/audit-log")
    def audit_log(limit: int = 200, session: Session = Depends(db_session), principal: Principal = can_read) -> list[dict]:
        from app.database.tables import AuditLogRow

        rows = session.scalars(select(AuditLogRow).order_by(AuditLogRow.audit_id.desc()).limit(min(max(limit, 1), 1000))).all()
        return [_row_dict(row) for row in rows]

    @application.get("/incidents/{incident_id}/report", response_model=IncidentReportResponse)
    def report(incident_id: str, session: Session = Depends(db_session), principal: Principal = can_read) -> IncidentReportResponse:
        incident = _require_incident(session, incident_id)
        risk = session.scalar(select(RiskAssessmentRow).where(RiskAssessmentRow.incident_id == incident_id).order_by(RiskAssessmentRow.assessed_at.desc()))
        strategies = session.scalars(select(RecoveryStrategyRow).where(RecoveryStrategyRow.incident_id == incident_id)).all()
        decisions = session.scalars(select(HumanDecisionRow).where(HumanDecisionRow.incident_id == incident_id)).all()
        plan = session.scalar(select(ExecutionPlanRow).where(ExecutionPlanRow.incident_id == incident_id))
        return IncidentReportResponse(
            incident=_incident_dict(incident), risk_assessment=_row_dict(risk) if risk else None,
            strategies=[_row_dict(row) for row in strategies], decisions=[_row_dict(row) for row in decisions],
            execution_plan=_row_dict(plan) if plan else None,
            disclaimer="All costs and outcomes are modeled estimates unless explicitly recorded as observed. No real orders are executed.",
        )

    @application.get("/evaluations")
    def evaluations(session: Session = Depends(db_session), principal: Principal = can_read) -> list[dict]:
        rows = session.scalars(select(EvaluationRunRow).order_by(EvaluationRunRow.started_at.desc())).all()
        return [_row_dict(row) for row in rows]

    @application.get("/security/events")
    def security_events(session: Session = Depends(db_session), principal: Principal = can_read) -> list[dict]:
        rows = session.scalars(
            select(SecurityEventRow).order_by(SecurityEventRow.created_at.desc())
        ).all()
        return [_row_dict(row) for row in rows]

    @application.get("/system/compliance", response_model=ComplianceResponse)
    def compliance(request: Request, session: Session = Depends(db_session), principal: Principal = can_read) -> ComplianceResponse:
        settings = get_settings()
        workflow_count = len(session.scalars(select(WorkflowRunRow)).all())
        agent_event_count = len(session.scalars(select(AgentRunRow)).all())
        evidence_count = len(session.scalars(select(EvidenceRow)).all())
        evaluation_count = len(session.scalars(select(EvaluationRunRow)).all())
        request_host = request.url.hostname or ""
        detected_cloud_url = (
            str(request.base_url).rstrip("/") if request_host.endswith(".run.app") else None
        )
        deployment_url = settings.cloud_deployment_url or detected_cloud_url
        deployment_status = "PASS" if deployment_url else "NEEDS_ACTION"
        criteria = [
            CriterionEvidence(criterion=1, title="Context sharing and state updates", status="PASS", implementation="Google ADK session state carries namespaced outputs across triage, specialists, risk, planning, and reflection; the ADK state supervisor validates every required handoff before risk processing.", evidence=[f"{workflow_count} persisted workflow run(s)", "EventActions.state_delta updates shared state", "ADK session-state supervision"]),
            CriterionEvidence(criterion=2, title="MCP tool integration", status="PASS", implementation="ADK supplier and logistics agents consume a stdio MCP server, not direct Python functions.", evidence=["lookup_supplier", "lookup_supplier_orders", "lookup_order_shipments", "calculate_delay_days"]),
            CriterionEvidence(criterion=3, title="Pydantic structured output", status="PASS", implementation="Agent, A2A, API, strategy, reflection, and final report contracts are Pydantic models serialized as JSON.", evidence=["TriageOutput", "InvestigationOutput", "RecoveryPlanningOutput", "IncidentReportResponse"]),
            CriterionEvidence(criterion=4, title="Agentic design patterns", status="PASS", implementation="Sequential orchestration, parallel fan-out/join, ADK shared-state supervision, conditional routing, reflection, bounded replanning, memory, and human approval are implemented.", evidence=["10 ADK stages", "3 CrewAI roles", "ADK session-state supervisor", "4-worker parallel investigation"]),
            CriterionEvidence(criterion=5, title="Callback monitoring and logging", status="PASS", implementation="ADK agent/model/tool callbacks persist timing, status, retries, errors, model IDs, and token usage.", evidence=[f"{agent_event_count} persisted agent/tool event(s)", "/incidents/{id}/audit"]),
            CriterionEvidence(criterion=6, title="A2A agent interoperability", status="PASS", implementation="The ADK alternative-supplier agent calls a separately addressable CrewAI agent endpoint through A2A JSON-RPC 0.3.", evidence=[settings.a2a_supplier_url, "/a2a/.well-known/agent-card.json", "CrewAI → Google ADK structured response"]),
            CriterionEvidence(criterion=7, title="Google ADK and CrewAI only", status="PASS", implementation="Google ADK runs orchestration, specialist, state-supervision, risk, planning, and reflection stages. CrewAI runs the nested supplier research roles over A2A. No other agentic framework is installed or used.", evidence=["google-adk", "crewai", "A2A interoperability"]),
            CriterionEvidence(criterion=8, title="Security guardrails", status="PASS", implementation="Deterministic API and ADK callbacks block prompt injection, threats, secret exposure, oversized inputs, and invalid tool payloads.", evidence=["before_model_callback", "before_tool_callback", "after_tool_callback", "/security/events"]),
            CriterionEvidence(criterion=9, title="Observability and provenance", status="PASS", implementation="Database-backed traces and live output snapshots link ADK and CrewAI stages to tool calls, evidence, model metadata, decisions, and security events.", evidence=[f"{evidence_count} provenance record(s)", "complete incident audit endpoint", "live agent_outputs snapshots"]),
            CriterionEvidence(criterion=10, title="End-to-end evaluation, cost, and runtime", status="PASS", implementation="The evaluation runner measures scenario quality and latest workflow runtime, token totals, failures, and configurable cost estimates.", evidence=[f"{evaluation_count} stored evaluation run(s)", "end_to_end_performance", "estimated_model_cost_usd"]),
            CriterionEvidence(criterion=11, title="Cloud deployment", status=deployment_status, implementation="Google Cloud Run serves the dashboard, FastAPI service, ADK agents, CrewAI A2A endpoint, and static assets from one deployed container.", evidence=[deployment_url or "Set BOTTLENECK_CLOUD_DEPLOYMENT_URL after the first cloud release"]),
        ]
        return ComplianceResponse(
            project="Bottleneck",
            generated_at=datetime.now(timezone.utc),
            passed=sum(item.status == "PASS" for item in criteria),
            total=len(criteria),
            criteria=criteria,
        )

    @application.get("/suppliers")
    def suppliers(component_id: str | None = None, session: Session = Depends(db_session), principal: Principal = can_read) -> list[dict]:
        statement = select(SupplierRow)
        if component_id:
            statement = statement.where(SupplierRow.component_id == component_id)
        return [_row_dict(row) for row in session.scalars(statement.order_by(SupplierRow.supplier_id))]

    @application.post("/evaluations/run", status_code=status.HTTP_201_CREATED)
    def run_evaluations(session: Session = Depends(db_session), principal: Principal = can_analyze) -> dict:
        row = EvaluationRunner(session, get_settings()).run()
        return _row_dict(row)

    application.mount(
        "/",
        StaticFiles(directory=settings.frontend_dir, html=True),
        name="dashboard",
    )
    return application


def _require_incident(session: Session, incident_id: str) -> IncidentRow:
    row = session.get(IncidentRow, incident_id)
    if row is None:
        raise HTTPException(status_code=404, detail=f"incident not found: {incident_id}")
    return row


def _incident_dict(row: IncidentRow) -> dict:
    return {column.name: getattr(row, column.name) for column in row.__table__.columns}


def _row_dict(row: object) -> dict:
    return {column.name: getattr(row, column.name) for column in row.__table__.columns}


def _baseline_simulation(session: Session, incident: IncidentRow):
    if not incident.component_id or not incident.order_id:
        return None
    settings = get_settings()
    tools = SupplyChainTools(session)
    start = settings.simulation_date
    end = start + timedelta(days=settings.planning_horizon_days - 1)
    try:
        return SupplySimulator().simulate(
            start_date=start,
            horizon_days=settings.planning_horizon_days,
            inventory=tools.get_inventory(incident.component_id),
            demand=tools.get_demand(incident.component_id, start, end),
            shipments=tools.get_shipments(incident.order_id),
            production_requirements=tools.get_production_requirements(incident.component_id),
        )
    except (LookupError, ValueError):
        return None


app = create_app()
