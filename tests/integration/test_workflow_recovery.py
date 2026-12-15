"""Durable orchestration: interruption, recovery, and duplicate protection (spec section 4)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError, OperationalError

from app.api import create_app
from app.config import Settings
from app.database import build_engine, session_factory
from app.database.tables import (
    AgentRunRow,
    EvidenceRow,
    ExecutionPlanRow,
    HumanDecisionRow,
    IncidentRow,
    RecoveryStrategyRow,
    ReflectionRunRow,
    RiskAssessmentRow,
    SupplyChainEventRow,
    WorkflowRunRow,
    WorkflowStageRow,
)
from app.services.workflow_runs import (
    IncidentWorkflowService,
    WorkflowAlreadyRunningError,
    WorkflowStateError,
)
from tests.support import ROOT, create_incident, seeded_database


class SimulatedWorkerCrash(BaseException):
    """Escapes ``except Exception`` like a killed process would: nothing gets recorded."""


def _incident(sessions, incident_id="INC-R", event_type="SUPPLIER_DELAY"):
    now = datetime.now(timezone.utc)
    with sessions.begin() as session:
        session.add(IncidentRow(
            incident_id=incident_id, title="recovery", description="test", event_type=event_type, status="NEW",
            supplier_id="SUP-A", component_id="MOTOR-X7", order_id="PO-X7-1001",
            detected_at=now, created_at=now, updated_at=now,
        ))
    return incident_id


@pytest.fixture
def env(tmp_path):
    url, _ = seeded_database(tmp_path, "recovery.db")
    engine = build_engine(url)
    sessions = session_factory(engine)
    settings = Settings(database_url=url, data_dir=ROOT / "data", workflow_lease_seconds=60)
    yield url, sessions, settings
    engine.dispose()


def _counts(sessions, incident_id):
    with sessions() as session:
        def count(model, *where):
            return session.scalar(select(func.count()).select_from(model).where(*where))
        return {
            "evidence": count(EvidenceRow, EvidenceRow.incident_id == incident_id),
            "risk": count(RiskAssessmentRow, RiskAssessmentRow.incident_id == incident_id),
            "strategies": count(RecoveryStrategyRow, RecoveryStrategyRow.incident_id == incident_id),
            "reflections": count(ReflectionRunRow, ReflectionRunRow.incident_id == incident_id),
            "plans": count(ExecutionPlanRow, ExecutionPlanRow.incident_id == incident_id),
            "decisions": count(HumanDecisionRow, HumanDecisionRow.incident_id == incident_id),
        }


def _stages(sessions, run_id):
    with sessions() as session:
        return {row.stage_name: row for row in session.scalars(
            select(WorkflowStageRow).where(WorkflowStageRow.workflow_run_id == run_id)
        )}


def _expire_lease(sessions, run_id):
    with sessions() as session:
        session.get(WorkflowRunRow, run_id).lease_expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
        session.commit()


def test_clean_deterministic_run_checkpoints_every_stage(env) -> None:
    url, sessions, settings = env
    incident_id = _incident(sessions)
    run = asyncio.run(IncidentWorkflowService(sessions, settings=settings).run(incident_id, mode="deterministic"))
    assert run.status == "WAITING_FOR_REVIEW"
    stages = _stages(sessions, run.workflow_run_id)
    assert list(stages) and all(stage.status == "COMPLETED" and stage.attempts == 1 for stage in stages.values())
    kinds = {name: stage.output_kind for name, stage in stages.items()}
    assert kinds["evidence_and_risk"] == "TOOL_DERIVED"
    assert kinds["strategy_validation_r0"] == "DETERMINISTIC"
    assert kinds["recovery_planning_r0"] == "DETERMINISTIC"  # labeled baseline, not a model
    with sessions() as session:
        labels = {row.model_identifier for row in session.scalars(select(AgentRunRow))}
    assert labels == {"deterministic-baseline", "google-adk/session-state"}


def test_worker_crash_then_restart_resumes_without_duplicates(env) -> None:
    url, sessions, settings = env
    reference_id = _incident(sessions, "INC-REF")
    asyncio.run(IncidentWorkflowService(sessions, settings=settings).run(reference_id, mode="deterministic"))
    reference = _counts(sessions, reference_id)

    incident_id = _incident(sessions)

    def crash(stage, point):
        if stage == "strategy_validation_r0" and point == "before_commit":
            raise SimulatedWorkerCrash()

    crashing = IncidentWorkflowService(sessions, settings=settings, fault_hook=crash)
    run_id = crashing.start(incident_id, mode="deterministic").workflow_run_id
    with pytest.raises(SimulatedWorkerCrash):
        asyncio.run(crashing.execute(incident_id, run_id))

    with sessions() as session:
        assert session.get(WorkflowRunRow, run_id).status == "RUNNING"  # nothing recorded the crash
    partial = _counts(sessions, incident_id)
    assert partial["strategies"] == 0  # the crashed stage's writes rolled back with its checkpoint
    assert partial["evidence"] == reference["evidence"]  # earlier stages are durable

    # "Server restart": a fresh service and app start find the expired lease.
    _expire_lease(sessions, run_id)
    with TestClient(create_app(url)):
        pass  # lifespan runs recover_interrupted()
    with sessions() as session:
        recovered = session.get(WorkflowRunRow, run_id)
        assert recovered.status == "FAILED" and "resumable" in recovered.error

    fresh = IncidentWorkflowService(sessions, settings=settings)
    fresh.resume(run_id)
    asyncio.run(fresh.execute(incident_id, run_id))
    assert fresh.get_run(run_id).status == "WAITING_FOR_REVIEW"
    stages = _stages(sessions, run_id)
    assert stages["investigation"].attempts == 1           # replayed from checkpoint, not re-run
    assert stages["evidence_and_risk"].attempts == 1
    assert stages["strategy_validation_r0"].attempts == 2  # the interrupted stage ran again
    assert _counts(sessions, incident_id) == reference


def test_database_interruption_rolls_back_stage_and_is_resumable(env) -> None:
    url, sessions, settings = env
    incident_id = _incident(sessions)
    failures = {"left": 1}

    def db_down(stage, point):
        if stage == "evidence_and_risk" and point == "before_commit" and failures["left"]:
            failures["left"] -= 1
            raise OperationalError("COMMIT", {}, Exception("database is locked"))

    service = IncidentWorkflowService(sessions, settings=settings, fault_hook=db_down)
    run = asyncio.run(service.run(incident_id, mode="deterministic"))
    assert run.status == "FAILED" and run.state["resumable"] is True
    assert _stages(sessions, run.workflow_run_id)["evidence_and_risk"].status == "FAILED"
    assert _counts(sessions, incident_id)["evidence"] == 0  # no partial evidence survived
    with sessions() as session:
        assert session.get(IncidentRow, incident_id).status == "FAILED"

    service.resume(run.workflow_run_id)
    asyncio.run(service.execute(incident_id, run.workflow_run_id))
    assert service.get_run(run.workflow_run_id).status == "WAITING_FOR_REVIEW"
    assert _stages(sessions, run.workflow_run_id)["evidence_and_risk"].attempts == 2
    assert _counts(sessions, incident_id)["risk"] == 1


def test_duplicate_run_requests_are_idempotent_and_single_active(env) -> None:
    url, sessions, settings = env
    incident_id = _incident(sessions)
    service = IncidentWorkflowService(sessions, settings=settings)
    first = service.start_run(incident_id, mode="deterministic", idempotency_key="run-key-001")
    second = service.start_run(incident_id, mode="deterministic", idempotency_key="run-key-001")
    assert second.duplicate is True and second.run.workflow_run_id == first.run.workflow_run_id
    with pytest.raises(WorkflowAlreadyRunningError):
        service.start_run(incident_id, mode="deterministic")
    # the database itself refuses a second active run even if application checks are bypassed
    with sessions() as session:
        session.add(WorkflowRunRow(workflow_run_id="ROGUE", incident_id=incident_id, status="RUNNING", state={},
                                   started_at=datetime.now(timezone.utc)))
        with pytest.raises(IntegrityError):
            session.commit()
    with pytest.raises(WorkflowStateError):
        service.resume(first.run.workflow_run_id)  # active lease: not resumable


def test_agent_timeout_falls_back_with_explicit_labels(env, monkeypatch) -> None:
    url, sessions, settings = env
    incident_id = _incident(sessions)
    monkeypatch.setenv("GOOGLE_API_KEY", "test-key-not-used")

    async def timeout(*_args, **_kwargs):
        raise asyncio.TimeoutError("model stage exceeded its deadline")

    service = IncidentWorkflowService(sessions, settings=settings)
    monkeypatch.setattr(service, "_run_node", timeout)
    run = asyncio.run(service.run(incident_id, mode="agents"))
    assert run.status == "WAITING_FOR_REVIEW"
    stages = _stages(sessions, run.workflow_run_id)
    assert stages["investigation"].output_kind == "FALLBACK_GENERATED"
    assert stages["recovery_planning_r0"].output_kind == "FALLBACK_GENERATED"
    with sessions() as session:
        strategies = session.scalars(select(RecoveryStrategyRow)).all()
        assert {row.provenance["output_kind"] for row in strategies} <= {"FALLBACK_GENERATED", "DETERMINISTIC"}
        usage = [row.token_usage for row in session.scalars(select(AgentRunRow)) if row.token_usage]
        assert usage == []  # no fabricated model usage


def test_rerunning_a_workflow_does_not_duplicate_strategies_decisions_or_plans(env) -> None:
    url, sessions, settings = env
    incident_id = _incident(sessions)
    service = IncidentWorkflowService(sessions, settings=settings)
    first = asyncio.run(service.run(incident_id, mode="deterministic"))
    after_first = _counts(sessions, incident_id)
    second = asyncio.run(service.run(incident_id, mode="deterministic"))
    after_second = _counts(sessions, incident_id)
    assert first.workflow_run_id != second.workflow_run_id
    assert after_second["strategies"] == after_first["strategies"]  # identical content reuses revisions
    assert after_second["plans"] == after_second["decisions"] == 0
    with sessions() as session:
        assert session.get(WorkflowRunRow, first.workflow_run_id).status == "COMPLETED"  # superseded
        pending = session.scalars(select(RecoveryStrategyRow).where(RecoveryStrategyRow.approval_status == "PENDING_APPROVAL")).all()
        assert len({row.strategy_key for row in pending}) == len(pending)


def test_duplicate_alert_submission_creates_one_incident(tmp_path) -> None:
    url, accounts = seeded_database(tmp_path, "dup-alert.db")
    with TestClient(create_app(url)) as client:
        headers = accounts.login(client, "analyst")
        first = create_incident(client, headers, idempotency_key="alert-1")
        second = create_incident(client, headers, idempotency_key="alert-1", event_id="EV-different")
        assert first == second
    engine = build_engine(url)
    with session_factory(engine)() as session:
        assert session.scalar(select(func.count()).select_from(SupplyChainEventRow)) == 1
        assert session.scalar(select(func.count()).select_from(IncidentRow)) == 1
    engine.dispose()


def test_cancellation_stops_before_next_stage(env) -> None:
    url, sessions, settings = env
    incident_id = _incident(sessions)
    service = IncidentWorkflowService(sessions, settings=settings)

    queued = service.start(incident_id, mode="deterministic")
    assert service.cancel(queued.workflow_run_id).status == "CANCELLED"

    def request_cancel(stage, point):
        if stage == "evidence_and_risk" and point == "after_compute":
            service.cancel(running_id)

    service.fault_hook = request_cancel
    running_id = service.start(incident_id, mode="deterministic").workflow_run_id
    asyncio.run(service.execute(incident_id, running_id))
    run = service.get_run(running_id)
    assert run.status == "CANCELLED"
    stages = _stages(sessions, running_id)
    assert stages["evidence_and_risk"].status == "COMPLETED"
    assert "risk_interpretation" not in stages
    with pytest.raises(WorkflowStateError):
        service.resume(running_id)
